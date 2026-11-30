import io
import json
import socket
import time
import zipfile
from pathlib import Path

import numpy as np
import pytest
from fastapi.testclient import TestClient
from mcap_ros2.writer import Writer
from PIL import Image

from datecollect.app import create_app
from datecollect.dataset import Dataset
from datecollect.lerobot_export import export_lerobot
from datecollect.mcap_import import ARM_NAMES, CAMERAS, HEAD_NAMES, convert_mcap, download, public_addresses
from datecollect.media import prepare_preview
from datecollect.schema import Annotation, RecordingSelection
from datecollect.storage import load_json

HEADER = """
================================================================================
MSG: std_msgs/Header
builtin_interfaces/Time stamp
string frame_id
================================================================================
MSG: builtin_interfaces/Time
int32 sec
uint32 nanosec
"""
JOINT = "std_msgs/Header header\nstring[] name\nfloat64[] position\nfloat64[] velocity\nfloat64[] effort\n" + HEADER
COMPRESSED = "std_msgs/Header header\nstring format\nuint8[] data\n" + HEADER


def fixture_mcap(path, missing=False):
    with Writer(str(path)) as writer:
        joint_schema = writer.register_msgdef("sensor_msgs/msg/JointState", JOINT)
        image_schema = writer.register_msgdef("sensor_msgs/msg/CompressedImage", COMPRESSED)
        for frame in range(61):
            ns = 1_000_000_000 + round(frame * 1e9 / 30)
            header = {"stamp": {"sec": ns // 1_000_000_000, "nanosec": ns % 1_000_000_000}, "frame_id": "test"}
            names = list(reversed(ARM_NAMES + HEAD_NAMES))
            for topic in ("/joint_states", "/joint_command", "/gripper_state", "/gripper_command"):
                if missing and topic == "/gripper_command":
                    continue
                grip = topic.startswith("/gripper")
                message = {"header": header, "name": ["right_gripper", "left_gripper"] if grip else names,
                           "position": [20.0, 94.0] if grip else [frame + names.index(name) / 100 for name in names],
                           "velocity": [], "effort": []}
                writer.write_message(topic, joint_schema, message, log_time=ns + 80_000_000)
            for index, topic in enumerate(CAMERAS.values()):
                data = io.BytesIO()
                Image.new("RGB", (32, 24), (frame * 3, index * 80, 30)).save(data, format="JPEG")
                writer.write_message(topic, image_schema, {"header": header, "format": "jpeg", "data": data.getvalue()},
                                     log_time=ns + 80_000_000)


def test_mcap_named_joints_sync_and_scale(tmp_path):
    path = tmp_path / "test.mcap"
    fixture_mcap(path)
    output = tmp_path / "同步数据"
    assert convert_mcap(path, output, "测试任务", lambda *_: None) == 61
    source = Dataset(output)
    sample = source.sample(0, 12)
    assert sample["timestamp"] == pytest.approx(.4)
    assert sample["state"][7] == pytest.approx(.94)
    assert sample["state"][15] == pytest.approx(.2)
    # Reversed input names are explicitly reordered, not blindly concatenated.
    assert sample["state"][0] == pytest.approx(12.15)
    meta = load_json(output / "meta/datecollect_source.json")
    assert meta["start_ns"] == 1_000_000_000  # header time, not log time.
    assert not (output / "原始帧临时缓存").exists()
    for camera in source.cameras:
        assert source.image(0, 60, camera).size == (32, 24)


def test_mcap_missing_topics_and_partial_download_rejected(tmp_path):
    path = tmp_path / "test.mcap"
    fixture_mcap(path, missing=True)
    with pytest.raises(ValueError, match="缺少话题"):
        convert_mcap(path, tmp_path / "bad", "task", lambda *_: None)
    path.write_bytes(path.read_bytes()[:-8])
    with pytest.raises(ValueError, match="下载完成"):
        convert_mcap(path, tmp_path / "partial", "task", lambda *_: None)


def test_preview_range_and_batch_export(setup):
    root, app, service, key = setup
    before = Dataset(root).signature
    for ep in (0, 1):
        service.save_annotation(key, ep, Annotation(revision=0, intervals=[{
            "id": f"test-{ep}", "start": 10, "end": 30, "label": "测试标签", "outcome": "failure", "usage": "exclude"
        }]))
    preview = prepare_preview(service, key, 0, lambda *_: None)
    with TestClient(app, base_url="http://127.0.0.1") as client:
        response = client.get(preview["cameras"][0]["url"], headers={"Range": "bytes=0-127"})
        assert response.status_code == 206
        assert len(response.content) == 128
        assert response.headers["content-range"].startswith("bytes 0-127/")
        assert response.headers["cache-control"] == "private, max-age=86400"
        assert client.get("/api/health").headers["cache-control"] == "no-store"
        assert len(client.get("/api/recordings").json()) == 2
    rows = [RecordingSelection(dataset_id=key, episode_index=ep) for ep in (0, 1)]
    result = export_lerobot(service, "合并测试", rows, lambda *_: None)
    output = Path(result["directory"])
    exported = Dataset(output)
    assert result["episodes"] == 2 and result["frames"] == 240
    assert exported.info["features"]["action"]["dtype"] == "float32"
    assert "names" in exported.info["features"]["action"]
    for episode in (0, 1):
        np.testing.assert_array_equal(exported.table(episode)["action"].to_pylist(),
                                      service.dataset(key).table(episode)["action"].to_pylist())
        # excluded/failed frames are intentionally retained in a complete recording export.
        assert exported.table(episode).num_rows == 120
    sidecar = load_json(output / "meta/datecollect_annotations.json")
    assert sidecar["episodes"][0]["annotation"]["intervals"][0]["outcome"] == "failure"
    assert load_json(output / "meta/stats.json")["action"]["count"] == [240]
    assert exported.table(0)["subtask_index"][9].as_py() == -1
    assert exported.table(0)["subtask_index"][10].as_py() == 0
    with zipfile.ZipFile(output.parent / "dataset.zip") as archive:
        assert "dataset/meta/info.json" in archive.namelist()
        assert sum(name.endswith(".mp4") for name in archive.namelist()) == 6
    assert Dataset(root).signature == before
    with pytest.raises(ValueError, match="重复"):
        export_lerobot(service, "bad", [rows[0], rows[0]], lambda *_: None)


def test_private_cloud_address_rejected(monkeypatch, tmp_path):
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443))])
    with pytest.raises(ValueError, match="公网"):
        public_addresses("test.example", 443)
    with pytest.raises(ValueError, match="HTTPS"):
        download("http://example.com/a.mcap", tmp_path / "a.mcap", lambda *_: None)
    with pytest.raises(ValueError, match="公网"):
        download("https://example.com/a.mcap", tmp_path / "a.mcap", lambda *_: None)


def test_job_import_api(tmp_path):
    path = tmp_path / "输入.mcap"
    fixture_mcap(path)
    app = create_app(tmp_path / "工作数据")
    with TestClient(app, base_url="http://127.0.0.1") as client:
        job = client.post("/api/imports", json={"source": str(path), "name": "API验收", "prompt": "test"}).json()
        for _ in range(100):
            status = client.get(f"/api/jobs/{job['id']}").json()
            if status["status"] in ("completed", "failed"):
                break
            time.sleep(.1)
        assert status["status"] == "completed", status
        assert client.get("/api/recordings").json()[0]["name"] == "API验收"
        assert "source" not in json.dumps(status)
    app.state.jobs.pool.shutdown(wait=True)
