import json

import av
import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from datecollect.dataset import Dataset


def test_v3_shared_video_offsets_and_split_parquet(tmp_path):
    root = tmp_path / "v3"
    for directory in ("meta/episodes/chunk-000", "data/chunk-000", "videos/cam/chunk-000"):
        (root / directory).mkdir(parents=True)
    camera = "observation.images.head"
    info = {"codebase_version": "v3.0", "fps": 10,
            "data_path": "data/chunk-{chunk_index:03d}/file-{file_index:03d}.parquet",
            "video_path": "videos/cam/chunk-{chunk_index:03d}/file-{file_index:03d}.mp4",
            "features": {"observation.state": {"shape": [1], "dtype": "float32"},
                         "action": {"shape": [1], "dtype": "float32"},
                         camera: {"shape": [24, 32, 3], "dtype": "video"}}}
    (root / "meta/info.json").write_text(json.dumps(info))
    pq.write_table(pa.Table.from_pylist([{"task_index": 0, "__index_level_0__": "test"}]),
                   root / "meta/tasks.parquet")
    episodes = []
    data = []
    for ep in range(2):
        episodes.append({"episode_index": ep, "length": 10, "tasks": ["test"],
                         "dataset_from_index": ep * 10, "dataset_to_index": (ep + 1) * 10,
                         "data/chunk_index": 0, "data/file_index": 0,
                         f"videos/{camera}/chunk_index": 0, f"videos/{camera}/file_index": 0,
                         f"videos/{camera}/from_timestamp": float(ep)})
        for i in range(10):
            data.append({"episode_index": ep, "frame_index": i, "index": ep * 10 + i,
                         "timestamp": i / 10, "task_index": 0,
                         "observation.state": [float(i)], "action": [float(i)]})
    pq.write_table(pa.Table.from_pylist(episodes), root / "meta/episodes/chunk-000/file-000.parquet")
    for i, rows in enumerate((data[:7], data[7:14], data[14:])):
        pq.write_table(pa.Table.from_pylist(rows), root / f"data/chunk-000/file-{i:03d}.parquet")
    with av.open(str(root / "videos/cam/chunk-000/file-000.mp4"), "w") as container:
        stream = container.add_stream("mpeg4", rate=10)
        stream.width, stream.height, stream.pix_fmt = 32, 24, "yuv420p"
        for i in range(20):
            array = np.full((24, 32, 3), i * 10, dtype=np.uint8)
            frame = av.VideoFrame.from_ndarray(array, format="rgb24")
            for packet in stream.encode(frame):
                container.mux(packet)
        for packet in stream.encode():
            container.mux(packet)
    dataset = Dataset(root)
    assert dataset.table(0).num_rows == dataset.table(1).num_rows == 10
    for ep, frame in ((0, 0), (0, 9), (1, 0), (1, 9), (0, 3)):
        decoded = np.asarray(dataset.image(ep, frame, camera))
        assert abs(float(decoded.mean()) - (ep * 10 + frame) * 10) < 5
    with pytest.raises(ValueError):
        dataset.image(1, 10, camera)
