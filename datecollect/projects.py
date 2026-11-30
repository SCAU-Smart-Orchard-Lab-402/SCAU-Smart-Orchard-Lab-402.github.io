"""Locked project metadata and isolated annotations; legacy files are never written."""

import re
import uuid
from copy import deepcopy

from .dataset import Dataset
from .service import annotation_hash
from .storage import ConflictError, atomic_json, load_json, locked, now
from .task_schema import ProjectCreate, ProjectUpdate, TaskAnnotation


def identity(row):
    return row["dataset_id"], row["episode_index"]


def source_group(dataset: Dataset):
    path = dataset.root / "meta/datecollect_source.json"
    if path.exists():
        digest = load_json(path).get("source_sha256")
        if digest is not None:
            if not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest):
                raise ValueError("MCAP source_sha256 格式错误")
            return "mcap:" + digest
    return "dataset:" + dataset.signature


class Projects:
    def __init__(self, service):
        self.service = service
        self.root = service.storage / "任务项目"

    def folder(self, project_id):
        if not re.fullmatch(r"[a-f0-9]{32}", project_id):
            raise ValueError("无效项目 ID")
        return self.root / project_id

    def lock(self, project_id):
        return locked(self.folder(project_id) / ".lock")

    def get(self, project_id):
        path = self.folder(project_id) / "项目.json"
        if not path.exists():
            raise ValueError("项目不存在")
        doc = load_json(path)
        ProjectUpdate.model_validate({key: doc[key] for key in ProjectUpdate.model_fields})
        if doc["id"] != project_id:
            raise ConflictError("项目版本文件损坏")
        return doc

    def list(self):
        return sorted((self.get(path.parent.name) for path in self.root.glob("*/项目.json")),
                      key=lambda doc: (doc["created_at"], doc["id"]))

    def create(self, body: ProjectCreate):
        project_id = uuid.uuid4().hex
        doc = {**body.model_dump(), "id": project_id, "revision": 1, "recordings": [],
               "created_at": now(), "updated_at": now()}
        with self.lock(project_id):
            atomic_json(self.folder(project_id) / "项目.json", doc)
        return doc

    def commit(self, old, new):
        folder = self.folder(old["id"])
        atomic_json(folder / "项目历史" / f"{old['revision']:06d}.json", old)
        new = {**new, "revision": old["revision"] + 1, "updated_at": now()}
        atomic_json(folder / "项目.json", new)
        return new

    def update(self, project_id, body: ProjectUpdate):
        with self.lock(project_id):
            old = self.get(project_id)
            if body.revision != old["revision"]:
                raise ConflictError("项目已修改，请重新载入")
            available = {item.id for item in body.subtasks}
            # Include history: removing an ID must not orphan any saved annotation snapshot.
            for path in self.folder(project_id).glob("标注*/**/*.json"):
                doc = load_json(path)
                if any(item["subtask_id"] not in available for item in doc["intervals"]):
                    raise ValueError("不能删除已被标注引用的子任务（包括历史版本）")
            return self.commit(old, {**old, **body.model_dump(exclude={"revision"})})

    def selection(self, project, recordings=None):
        rows = deepcopy(project["recordings"] if recordings is None else [
            row.model_dump() if hasattr(row, "model_dump") else row for row in recordings])
        ids = [identity(row) for row in rows]
        if not ids:
            raise ValueError("请至少选择一条录像")
        if len(ids) != len(set(ids)):
            raise ValueError("同一录像不能重复选择/绑定")
        bound = {identity(row) for row in project["recordings"]}
        if any(key not in bound for key in ids):
            raise ValueError("录像尚未绑定当前项目")
        return rows

    def bind(self, project_id, recordings, revision=None):
        rows = [row.model_dump() if hasattr(row, "model_dump") else row for row in recordings]
        ids = [identity(row) for row in rows]
        if not rows or len(ids) != len(set(ids)):
            raise ValueError("同一录像不能重复绑定，选择不能为空")
        with self.lock(project_id):
            old = self.get(project_id)
            if revision is not None and revision != old["revision"]:
                raise ConflictError("项目已修改，请重新载入")
            bound = {identity(row) for row in old["recordings"]}
            for key, episode in ids:
                self.service.dataset(key, fresh=True).episode(episode)
                if (key, episode) in bound:
                    raise ValueError("同一项目不能重复绑定录像")
            return self.commit(old, {**old, "recordings": [*old["recordings"], *rows]})

    def annotation_path(self, project_id, key, episode):
        # Selection validates key and episode against server-owned bindings before use.
        return self.folder(project_id) / "标注" / key / f"episode_{episode:06d}.json"

    def load_annotation(self, project_id, key, episode, project=None):
        project = project or self.get(project_id)
        self.selection(project, [{"dataset_id": key, "episode_index": episode}])
        source = self.service.dataset(key, fresh=True)
        length = int(source.episode(episode)["length"])
        path = self.annotation_path(project_id, key, episode)
        if path.exists():
            doc = load_json(path)
            if (doc["dataset_signature"] != source.signature or doc["project_id"] != project_id
                    or doc["dataset_id"] != key or doc["episode_index"] != episode):
                raise ConflictError("原数据签名变化或任务标注身份损坏；拒绝自动迁移")
        else:
            # Deliberately blank, not an implicit approval or copy of legacy v0.2 labels.
            doc = {"revision": 0, "project_id": project_id, "dataset_id": key,
                   "episode_index": episode, "dataset_signature": source.signature,
                   "prompt_override": "", "split": "review", "intervals": [],
                   "outcome": "uncertain", "reviewed": False, "task_revision": project["revision"]}
        TaskAnnotation.model_validate(doc).check(length, {s["id"] for s in project["subtasks"]})
        if doc["reviewed"] and doc["task_revision"] != project["revision"]:
            historical = self.folder(project_id) / "项目历史" / f"{doc['task_revision']:06d}.json"
            previous = load_json(historical) if historical.exists() else {}
            # Adding bindings is not a semantic edit. Changing the task instruction or
            # subtask criteria, however, requires a fresh human approval; retain disk history.
            if any(previous.get(field) != project[field] for field in ("prompt", "subtasks")):
                doc = {**doc, "reviewed": False}
        return {**doc, "task_revision": project["revision"]}

    def save_annotation(self, project_id, key, episode, body: TaskAnnotation):
        with self.lock(project_id):
            project = self.get(project_id)
            old = self.load_annotation(project_id, key, episode, project)
            if old["revision"] != body.revision:
                raise ConflictError("标注已修改，请重新载入")
            for field in ("project_id", "dataset_id", "episode_index", "dataset_signature", "task_revision", "updated_at"):
                if field in body.model_fields_set and getattr(body, field) != old.get(field):
                    raise ConflictError(f"{field} 与当前版本不一致，请重新载入")
            body.check(int(self.service.dataset(key).episode(episode)["length"]),
                       {s["id"] for s in project["subtasks"]})
            fields = {key: value for key, value in body.model_dump().items()
                      if key not in {"project_id", "dataset_id", "episode_index", "dataset_signature", "task_revision", "updated_at"}}
            doc = {**old, **fields, "revision": body.revision + 1, "updated_at": now()}
            folder = self.folder(project_id)
            if old["revision"]:
                atomic_json(folder / "标注历史" / key / str(episode) / f"{old['revision']:06d}.json", old)
            atomic_json(self.annotation_path(project_id, key, episode), doc)
            return doc

    def recordings(self, project_id):
        with self.lock(project_id):
            project = self.get(project_id)
            rows = []
            for ref in project["recordings"]:
                key, episode = identity(ref)
                source = self.service.dataset(key, fresh=True)
                doc = self.load_annotation(project_id, key, episode, project)
                rows.append({**ref, "name": self.service.record(key)["name"],
                             "length": int(source.episode(episode)["length"]), "fps": source.fps,
                             "annotation_count": len(doc["intervals"]), "revision": doc["revision"],
                             "prompt": doc["prompt_override"] or project["prompt"],
                             "outcome": doc["outcome"], "reviewed": doc["reviewed"], "split": doc["split"],
                             "source_group": source_group(source)})
            return rows

    def report(self, project_id, report_id):
        self.get(project_id)
        if not re.fullmatch(r"[a-f0-9]{32}", report_id):
            raise ValueError("无效清理报告 ID")
        doc = load_json(self.folder(project_id) / "清理报告" / f"{report_id}.json")
        if (doc.get("project_id") != project_id or doc.get("id") != report_id
                or doc.get("report_hash") != annotation_hash({k: v for k, v in doc.items() if k != "report_hash"})):
            raise ConflictError("清理报告校验失败，请重新清理")
        return doc

    def check_snapshot(self, snapshot):
        current = self.get(snapshot["project_id"])
        if current != snapshot["project"]:
            raise ConflictError("项目版本已变化，请重新清理")
        for row in snapshot["frozen"]:
            key, episode = identity(row)
            doc = self.load_annotation(current["id"], key, episode, current)
            if (doc["dataset_signature"] != row["source_signature"]
                    or annotation_hash(doc) != row["annotation_hash"]
                    or annotation_hash(row["annotation"]) != row["annotation_hash"]):
                raise ConflictError("标注或源数据已变化，请重新清理")
        return current