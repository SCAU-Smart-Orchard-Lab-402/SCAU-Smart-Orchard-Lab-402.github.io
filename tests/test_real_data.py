"""Opt-in integration against real, read-only source. Test annotations live in tmp_path only."""

import os
from pathlib import Path

import av
import numpy as np
import pytest

from datecollect.dataset import Dataset
from datecollect.schema import Annotation, RegisterRequest, WindowRequest
from datecollect.service import Service
from datecollect.training import ReviewedWindowDataset


@pytest.mark.skipif(not os.environ.get("DATECOLLECT_REAL_DATA"), reason="未指定真实数据目录")
def test_real_three_camera_alignment_and_training_slice(tmp_path):
    root = Path(os.environ["DATECOLLECT_REAL_DATA"])
    dataset = Dataset(root)
    assert dataset.state_dim == dataset.action_dim == 18
    assert len(dataset.cameras) == 3
    for episode in dataset.episodes:
        n = dataset.table(episode).num_rows
        for camera in dataset.cameras:
            meta = dataset.episode(episode)
            prefix = f"videos/{camera}"
            path = dataset.format_path(dataset.info["video_path"], episode, video_key=camera,
                                       chunk_index=meta[f"{prefix}/chunk_index"],
                                       file_index=meta[f"{prefix}/file_index"])
            # Independent sequential decode vs reader's random-access seek.
            reference = {}
            selected = {0, n // 2, n - 1}
            with av.open(str(path)) as container:
                count = 0
                for index, frame in enumerate(container.decode(video=0)):
                    count += 1
                    if index in selected:
                        reference[index] = np.asarray(frame.to_image())
            assert count == n  # This fixture stores one episode per MP4.
            for index in sorted(selected, reverse=True):
                np.testing.assert_array_equal(np.asarray(dataset.image(episode, index, camera)), reference[index])
    service = Service(tmp_path / "测试标注")
    key = service.register(RegisterRequest(path=str(root)))["id"]
    n = int(dataset.episode(0)["length"])
    ann = Annotation(revision=0, split="train", intervals=[{
        "id": "synthetic-test", "start": 507, "end": n - 1,
        "label": "合成边界测试_非人工审核", "usage": "keep", "outcome": "uncertain", "note": "仅测试"
    }])
    service.save_annotation(key, 0, ann)
    exported = service.export(key, WindowRequest())
    reader = ReviewedWindowDataset(Path(exported["directory"]) / "训练窗口.json")
    sample = reader[0]
    assert sample["frame_index"] == 507
    assert sample["action"].shape == (50, 18)
    np.testing.assert_array_equal(sample["action"], np.asarray(
        dataset.table(0)["action"].slice(507, 50).to_pylist(), dtype=np.float32))
    assert sample["prompt"] == "pick the lichi"
    for camera in dataset.cameras:
        assert sample[camera].shape == (3, 480, 640)
    # No test label is ever written into source metadata or the live app's annotation store.
    assert Dataset(root).signature == dataset.signature
