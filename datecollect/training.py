"""Framework-neutral map-style dataset. No torch/JAX import or model execution required."""

from pathlib import Path

import numpy as np

from .dataset import Dataset
from .schema import WindowRequest
from .service import annotation_hash, as_annotation
from .storage import load_json
from .windows import episode_windows


class ReviewedWindowDataset:
    """Only reads frozen, reviewed windows; returns raw (unnormalized) physical channels.

    This object can be used as a PyTorch map-style dataset, or wrapped by a JAX data
    pipeline. Camera mapping, robot transforms and normalization remain explicit.
    Manifest source paths are local: export again after relocating the dataset.
    """

    def __init__(self, manifest: str | Path, split: str = "train"):
        if split not in ("train", "validation", "test"):
            raise ValueError("split 必须是 train/validation/test")
        self.manifest = Path(manifest).resolve()
        self.split = split
        doc = load_json(self.manifest)
        if doc.get("format") != "datecollect-windows-v1":
            raise ValueError("不是 datecollect 训练窗口清单")
        self.source = Dataset(Path(doc["dataset_root"]))
        if doc["dataset_signature"] != self.source.signature:
            raise ValueError("原数据已变更或移动，拒绝使用过期清单；请重新核验并导出")
        request = WindowRequest(horizon=doc["horizon"], stride=doc["stride"])
        expected = []
        if set(doc["annotations"]) != {str(x) for x in self.source.episodes}:
            raise ValueError("清单缺少 episode 标注快照")
        for episode in sorted(self.source.episodes):
            annotation = doc["annotations"][str(episode)]
            if annotation_hash(annotation) != doc["annotation_hashes"][str(episode)]:
                raise ValueError("标注快照校验失败")
            expected.extend(episode_windows(self.source, episode, as_annotation(annotation),
                                            request.horizon, request.stride))
        if doc["windows"] != expected:
            raise ValueError("窗口列表与标注快照不一致，拒绝绕过过滤规则")
        self.rows = [row for row in expected if row["split"] == split]
        self.horizon = request.horizon
        if not self.rows:
            raise ValueError(f"{split} 没有可训练窗口")

    def __len__(self):
        return len(self.rows)

    def __getstate__(self):
        return {"manifest": self.manifest, "split": self.split}

    def __setstate__(self, state):
        self.__init__(state["manifest"], state["split"])

    def __getitem__(self, index: int) -> dict:
        row = self.rows[index]
        episode, start = row["episode_index"], row["start"]
        table = self.source.table(episode)
        result = {
            "observation.state": np.asarray(table["observation.state"][start].as_py(), dtype=np.float32),
            "action": np.asarray(table["action"].slice(start, self.horizon).to_pylist(), dtype=np.float32),
            "prompt": row["prompt"], "episode_index": episode, "frame_index": start,
        }
        for camera in self.source.cameras:
            image = self.source.image(episode, start, camera)
            result[camera] = np.asarray(image, dtype=np.uint8).transpose(2, 0, 1).copy()
        return result
