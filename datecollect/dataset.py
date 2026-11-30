"""Read-only LeRobot v2/v3 reader. No guessed dimensions or camera remapping."""

import hashlib
import io
import json
from functools import lru_cache
from pathlib import Path

import av
import numpy as np
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq
from PIL import Image

from .storage import inside, load_json


def json_lines(path: Path) -> list[dict]:
    with path.open(encoding="utf-8") as stream:
        return [json.loads(line) for line in stream if line.strip()]


def scalar(value):
    if isinstance(value, (list, tuple)) and len(value) == 1:
        return value[0]
    return value


def file_identity(root: Path) -> str:
    """Fast mutation identity: metadata hashes plus file sizes/mtime_ns (not full media SHA)."""
    digest = hashlib.sha256()
    for group in ("meta", "data", "videos"):
        for candidate in sorted((root / group).rglob("*")):
            if candidate.is_file():
                relative = candidate.relative_to(root).as_posix()
                path = inside(root, relative)
                stat = path.stat()
                digest.update(f"{relative}:{stat.st_size}:{stat.st_mtime_ns}\n".encode())
                if group == "meta":
                    digest.update(path.read_bytes())
    return digest.hexdigest()


class Dataset:
    def __init__(self, root: Path):
        self.root = root.expanduser().resolve()
        self.info = load_json(inside(self.root, "meta/info.json"))
        version = self.info.get("codebase_version", "")
        if not version.startswith(("v2", "v3")):
            raise ValueError(f"仅支持 LeRobot v2/v3，当前为 {version!r}")
        self.v3 = version.startswith("v3")
        self.fps = float(self.info["fps"])
        if not np.isfinite(self.fps) or self.fps <= 0:
            raise ValueError("fps 必须是正数")
        features = self.info["features"]
        self.cameras = sorted(k for k, v in features.items() if v.get("dtype") in ("video", "image"))
        if not self.cameras:
            raise ValueError("数据集没有 image/video 相机特征")
        for key in ("observation.state", "action"):
            if key not in features or len(features[key]["shape"]) != 1:
                raise ValueError(f"缺少一维 {key} 特征")
        self.state_dim = int(features["observation.state"]["shape"][0])
        self.action_dim = int(features["action"]["shape"][0])
        if self.v3:
            paths = sorted(inside(self.root, "meta/episodes").rglob("*.parquet"))
            episodes = [row for path in paths for row in pq.read_table(inside(self.root, str(path.relative_to(self.root)))).to_pylist()]
            tasks = pq.read_table(inside(self.root, "meta/tasks.parquet")).to_pylist()
        else:
            episodes = json_lines(inside(self.root, "meta/episodes.jsonl"))
            tasks = json_lines(inside(self.root, "meta/tasks.jsonl"))
        self.tasks = {}
        for row in tasks:
            text = row.get("task", row.get("__index_level_0__", row.get("task_name")))
            if not isinstance(text, str):
                # Invalid dataset contents, not a caller's Python argument type.
                raise ValueError("任务表缺少 task 文本（或 pandas 文本索引）")  # noqa: TRY004
            self.tasks[int(row["task_index"])] = text
        self.episodes = {int(row["episode_index"]): row for row in episodes}
        if not episodes or len(self.episodes) != len(episodes):
            raise ValueError("episode 元数据为空或有重复索引")
        for row in episodes:
            if int(row["length"]) <= 0:
                raise ValueError("episode 长度必须大于零")
        self.signature = file_identity(self.root)
        # Per-instance bounded caches, so opening datasets does not retain old instances globally.
        self.table = lru_cache(maxsize=3)(self._table)
        self.frame_jpeg = lru_cache(maxsize=128)(self._frame_jpeg)

    def episode(self, episode: int) -> dict:
        if episode not in self.episodes:
            raise ValueError("episode 不存在")
        return self.episodes[episode]

    def summary(self) -> dict:
        return {
            "signature": self.signature, "fps": self.fps, "cameras": self.cameras,
            "state_dim": self.state_dim, "action_dim": self.action_dim,
            "episodes": [{"episode_index": i, "length": int(row["length"]), "tasks": row.get("tasks", [])}
                         for i, row in sorted(self.episodes.items())],
        }

    def format_path(self, template: str, episode: int, **kwargs) -> Path:
        values = {"episode_index": episode,
                  "episode_chunk": episode // int(self.info.get("chunks_size", 1000)), **kwargs}
        return inside(self.root, template.format(**values))

    def _table(self, episode: int) -> pa.Table:
        row = self.episode(episode)
        template = self.info["data_path"]
        if self.v3:
            # A v3 episode may span more than one parquet shard: read the physical interval,
            # filter episode_index and verify the complete frame sequence, never truncate silently.
            shards = sorted(inside(self.root, "data").rglob("*.parquet"))
            tables = []
            for path in shards:
                table = pq.read_table(inside(self.root, str(path.relative_to(self.root))),
                                      filters=[("episode_index", "=", episode)])
                if table.num_rows:
                    tables.append(table)
            if not tables:
                raise ValueError("找不到 episode 的数据行")
            table = pa.concat_tables(tables)
        else:
            table = pq.read_table(self.format_path(template, episode))
        table = table.take(pc.sort_indices(table, sort_keys=[("frame_index", "ascending")]))
        n = int(row["length"])
        frame_ids = [int(scalar(x)) for x in table["frame_index"].to_pylist()]
        episode_ids = [int(scalar(x)) for x in table["episode_index"].to_pylist()]
        if table.num_rows != n or frame_ids != list(range(n)) or set(episode_ids) != {episode}:
            raise ValueError("帧缺失、重复或 episode 边界不一致，拒绝读取/导出")
        times = np.array([scalar(x) for x in table["timestamp"].to_pylist()], dtype=float)
        if not np.isfinite(times).all() or (np.diff(times) <= 0).any():
            raise ValueError("时间戳不是有限严格递增序列")
        # Missing temporal samples must not be hidden by consecutive frame_index values.
        if len(times) > 1 and np.max(np.abs(np.diff(times) - 1 / self.fps)) > 0.25 / self.fps:
            raise ValueError("时间戳间隔与 fps 不符，需先检查重采样/丢帧")
        indices = np.array([scalar(x) for x in table["index"].to_pylist()], dtype=np.int64)
        if len(indices) > 1 and not (np.diff(indices) == 1).all():
            raise ValueError("全局 index 不连续")
        if self.v3 and (indices[0] != row["dataset_from_index"] or indices[-1] + 1 != row["dataset_to_index"]):
            raise ValueError("episode 全局索引范围与帧表不一致")
        for key, dim in (("observation.state", self.state_dim), ("action", self.action_dim)):
            values = np.asarray(table[key].to_pylist(), dtype=np.float32)
            if values.shape != (n, dim) or not np.isfinite(values).all():
                raise ValueError(f"{key} 维度错误或存在 NaN/Inf")
        if any(int(scalar(x)) not in self.tasks for x in table["task_index"].to_pylist()):
            raise ValueError("帧引用了任务表中不存在的 task_index")
        return table

    def sample(self, episode: int, frame: int) -> dict:
        self.check_frame(episode, frame)
        row = self.table(episode).slice(frame, 1).to_pylist()[0]
        task = int(scalar(row["task_index"]))
        return {"frame_index": frame, "timestamp": float(scalar(row["timestamp"])),
                "state": row["observation.state"], "action": row["action"],
                "task_index": task, "prompt": self.tasks[task]}

    def check_frame(self, episode: int, frame: int):
        if frame < 0 or frame >= int(self.episode(episode)["length"]):
            raise ValueError("帧号超出 episode 边界")

    def image(self, episode: int, frame: int, camera: str) -> Image.Image:
        self.check_frame(episode, frame)
        if camera not in self.cameras:
            raise ValueError("相机不存在")
        table = self.table(episode)
        if self.info["features"][camera]["dtype"] == "image":
            item = table[camera][frame].as_py()
            if isinstance(item, dict):
                source = io.BytesIO(item["bytes"]) if item.get("bytes") else inside(self.root, item["path"])
            elif isinstance(item, bytes):
                source = io.BytesIO(item)
            else:
                raise ValueError("不支持的嵌入图像格式")
            with Image.open(source) as image:
                return image.convert("RGB")
        meta = self.episode(episode)
        prefix = f"videos/{camera}"
        values = {}
        offset = 0.0
        if self.v3:
            try:
                values = {"chunk_index": int(meta[f"{prefix}/chunk_index"]),
                          "file_index": int(meta[f"{prefix}/file_index"])}
                offset = float(meta[f"{prefix}/from_timestamp"])
            except (KeyError, TypeError) as exc:
                raise ValueError("v3 缺少该相机的视频分片/时间偏移元数据") from exc
        path = self.format_path(self.info["video_path"], episode, video_key=camera, **values)
        target = offset + float(scalar(table["timestamp"][frame].as_py())) - float(scalar(table["timestamp"][0].as_py()))
        tolerance = 0.55 / self.fps
        with av.open(str(path)) as container:
            stream = container.streams.video[0]
            stream.thread_type = "AUTO"
            container.seek(max(0, int(target / stream.time_base)), stream=stream, backward=True, any_frame=False)
            best, distance = None, float("inf")
            for decoded in container.decode(stream):
                if decoded.time is None:
                    continue
                delta = abs(float(decoded.time) - target)
                if delta < distance:
                    best, distance = decoded, delta
                if float(decoded.time) >= target:
                    break
            if best is None or distance > tolerance:
                raise ValueError(f"视频缺帧/时间不匹配：期望 {target:.6f}s，偏差 {distance:.6f}s")
            return best.to_image().convert("RGB")

    def _frame_jpeg(self, episode: int, frame: int, camera: str) -> bytes:
        image = self.image(episode, frame, camera)
        image.thumbnail((960, 720))
        output = io.BytesIO()
        image.save(output, format="JPEG", quality=88)
        return output.getvalue()
