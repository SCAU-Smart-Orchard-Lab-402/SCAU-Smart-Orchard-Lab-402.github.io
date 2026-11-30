import csv
import hashlib
import json
import re
import uuid
from pathlib import Path

from .dataset import Dataset, file_identity
from .schema import Annotation, RegisterRequest, WindowRequest
from .storage import ConflictError, atomic_json, load_json, locked, now
from .windows import episode_windows


def annotation_hash(document: dict) -> str:
    return hashlib.sha256(json.dumps(document, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def as_annotation(document: dict) -> Annotation:
    return Annotation.model_validate({key: document[key] for key in Annotation.model_fields})


class Service:
    def __init__(self, storage: Path):
        self.storage = storage.expanduser().resolve()
        self.storage.mkdir(parents=True, exist_ok=True)
        self.registry = self.storage / "数据集目录.json"
        self.cache: dict[str, Dataset] = {}

    def records(self) -> list[dict]:
        return load_json(self.registry) if self.registry.exists() else []

    def record(self, dataset_id: str) -> dict:
        if not re.fullmatch(r"[a-f0-9]{16}", dataset_id):
            raise ValueError("数据集 ID 格式错误")
        for row in self.records():
            if row["id"] == dataset_id:
                return row
        raise ValueError("数据集尚未注册")

    def register(self, request: RegisterRequest) -> dict:
        root = Path(request.path).expanduser().resolve()
        if self.storage.is_relative_to(root):
            raise ValueError("标注输出目录不能位于原始数据集内部")
        dataset = Dataset(root)
        dataset_id = hashlib.sha256(str(root).encode()).hexdigest()[:16]
        record = {"id": dataset_id, "name": request.name.strip() or root.name, "root": str(root)}
        with locked(self.storage / ".registry.lock"):
            records = self.records()
            if any(row["id"] == dataset_id for row in records):
                return next(row for row in records if row["id"] == dataset_id)
            atomic_json(self.registry, [*records, record])
        self.cache[dataset_id] = dataset
        return record

    def dataset(self, dataset_id: str, fresh: bool = False) -> Dataset:
        record = self.record(dataset_id)
        cached = self.cache.get(dataset_id)
        if cached is None or (fresh and cached.signature != file_identity(Path(record["root"]))):
            cached = Dataset(Path(record["root"]))
            self.cache[dataset_id] = cached
        return cached

    def annotation_path(self, dataset_id: str, episode: int) -> Path:
        self.record(dataset_id)
        if episode < 0:
            raise ValueError("episode 索引不能为负")
        return self.storage / "标注" / dataset_id / f"episode_{episode:06d}.json"

    def load_annotation(self, dataset_id: str, episode: int) -> dict:
        dataset = self.dataset(dataset_id)
        dataset.episode(episode)
        path = self.annotation_path(dataset_id, episode)
        if path.exists():
            doc = load_json(path)
            if doc["dataset_signature"] != dataset.signature:
                raise ConflictError("原数据文件发生变化；旧标注已保留，但需核对数据版本后迁移，拒绝自动套用")
            as_annotation(doc).check_length(int(dataset.episode(episode)["length"]))
            return doc
        return {"schema": "datecollect-annotations-v1", "revision": 0,
                "dataset_id": dataset_id, "dataset_signature": dataset.signature,
                "episode_index": episode, "prompt_override": "", "split": "review", "intervals": []}

    def save_annotation(self, dataset_id: str, episode: int, annotation: Annotation) -> dict:
        dataset = self.dataset(dataset_id, fresh=True)
        annotation.check_length(int(dataset.episode(episode)["length"]))
        with locked(self.storage / "标注" / dataset_id / ".lock"):
            old = self.load_annotation(dataset_id, episode)
            if old["revision"] != annotation.revision:
                raise ConflictError("标注已被另一个页面修改；请重新载入，不要覆盖新版本")
            updated = {**old, **annotation.model_dump(), "revision": annotation.revision + 1,
                       "updated_at": now()}
            if old["revision"]:
                history = self.storage / "标注历史" / dataset_id / f"episode_{episode:06d}"
                atomic_json(history / f"revision_{old['revision']:06d}.json", old)
            atomic_json(self.annotation_path(dataset_id, episode), updated)
        return updated

    def window_plan(self, dataset_id: str, request: WindowRequest) -> tuple[dict, list, dict]:
        dataset = self.dataset(dataset_id, fresh=True)
        rows, episodes, documents = [], [], {}
        for episode, meta in sorted(dataset.episodes.items()):
            doc = self.load_annotation(dataset_id, episode)
            documents[str(episode)] = doc
            annotation = as_annotation(doc)
            selected = episode_windows(dataset, episode, annotation, request.horizon, request.stride)
            rows.extend(selected)
            candidates = len(range(0, max(0, int(meta["length"]) - request.horizon + 1), request.stride))
            episodes.append({"episode_index": episode, "candidates": candidates,
                             "accepted": len(selected), "split": annotation.split})
        counts = {split: sum(row["split"] == split for row in rows) for split in ("train", "validation", "test")}
        summary = {"count": len(rows), "by_split": counts, "episodes": episodes, "preview": rows[:20],
                   "warnings": ["仅采样完整 keep 覆盖区间；review/exclude 优先阻断，未标注默认排除。",
                                "按 episode 指定分组，不自动检测不同 episode 的重复轨迹；同源采集必须放在同一组。",
                                "此清单不等于训练验收：未完成全量图像解码、归一化或模型训练。"]}
        if not counts["validation"]:
            summary["warnings"].append("当前没有验证集窗口，请用独立采集数据建立验证集。")
        return summary, rows, documents

    def export(self, dataset_id: str, request: WindowRequest) -> dict:
        self.record(dataset_id)
        with locked(self.storage / "标注" / dataset_id / ".lock"):
            summary, rows, documents = self.window_plan(dataset_id, request)
            if not rows:
                raise ValueError("没有可导出窗口：请保存 keep 区间并指定 train/validation/test 分组")
            dataset = self.dataset(dataset_id)
            export_id = uuid.uuid4().hex
            folder = self.storage / "训练清单" / export_id
            folder.mkdir(parents=True)
            manifest = {"format": "datecollect-windows-v1", "created_at": now(),
                        "dataset_root": str(dataset.root), "dataset_id": dataset_id,
                        "dataset_signature": dataset.signature,
                        "identity_method": "metadata-sha256+file-path-size-mtime_ns",
                        "horizon": request.horizon, "stride": request.stride,
                        "annotations": documents,
                        "annotation_hashes": {key: annotation_hash(doc) for key, doc in documents.items()},
                        "summary": summary, "windows": rows}
            atomic_json(folder / "训练窗口.json", manifest)
            with (folder / "训练窗口.csv").open("w", encoding="utf-8-sig", newline="") as stream:
                writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
                writer.writeheader()
                writer.writerows(rows)
        return {"count": len(rows), "id": export_id, "directory": str(folder),
                "manifest_url": f"/api/exports/{export_id}/manifest",
                "csv_url": f"/api/exports/{export_id}/csv"}
