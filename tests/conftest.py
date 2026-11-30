import io
import json
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from PIL import Image

from datecollect.app import create_app
from datecollect.schema import RegisterRequest


def make_dataset(root: Path, length=120, episodes=2) -> Path:
    """Synthetic, deliberately non-TRON2 dimensions; never register as real demonstrations."""
    (root / "meta").mkdir(parents=True)
    (root / "data/chunk-000").mkdir(parents=True)
    info = {
        "codebase_version": "v2.1", "fps": 10, "chunks_size": 1000,
        "data_path": "data/chunk-{episode_chunk:03d}/episode_{episode_index:06d}.parquet",
        "features": {"observation.state": {"shape": [3], "dtype": "float32"},
                     "action": {"shape": [2], "dtype": "float32"},
                     **{f"observation.images.{camera}": {"dtype": "image", "shape": [24, 32, 3]}
                        for camera in ("head", "left", "right")}},
    }
    (root / "meta/info.json").write_text(json.dumps(info), encoding="utf-8")
    (root / "meta/tasks.jsonl").write_text('{"task_index":0,"task":"测试任务_非真实采摘"}\n', encoding="utf-8")
    rows = [{"episode_index": ep, "length": length, "tasks": ["测试任务_非真实采摘"]}
            for ep in range(episodes)]
    (root / "meta/episodes.jsonl").write_text("\n".join(json.dumps(x) for x in rows), encoding="utf-8")
    for ep in range(episodes):
        data = []
        for frame in range(length):
            out = io.BytesIO()
            Image.new("RGB", (32, 24), (frame % 256, ep * 80, 50)).save(out, format="PNG")
            data.append({"episode_index": ep, "frame_index": frame, "index": ep * length + frame,
                         "timestamp": frame / 10, "task_index": 0,
                         "observation.state": [float(frame), float(ep), 1.0],
                         "action": [float(frame), -float(frame)],
                         **{f"observation.images.{camera}": {"bytes": out.getvalue(), "path": None}
                            for camera in ("head", "left", "right")}})
        pq.write_table(pa.Table.from_pylist(data), root / f"data/chunk-000/episode_{ep:06d}.parquet")
    return root


@pytest.fixture
def setup(tmp_path):
    root = make_dataset(tmp_path / "原数据")
    app = create_app(tmp_path / "工作数据")
    service = app.state.service
    record = service.register(RegisterRequest(path=str(root), name="自动化测试_非真实采摘"))
    return root, app, service, record["id"]


def interval(start=0, end=119, usage="keep", id="a", outcome="uncertain"):
    return {"id": id, "start": start, "end": end, "label": "测试阶段", "outcome": outcome,
            "usage": usage, "note": "自动化测试，不代表真实动作"}


def payload(intervals=None, revision=0, split="train"):
    return {"revision": revision, "split": split, "prompt_override": "",
            "intervals": intervals if intervals is not None else [interval()]}
