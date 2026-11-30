"""Failed imports leave no partial batch; job errors keep the cause but hide signed links."""

import time

import pytest
from fastapi.testclient import TestClient

from datecollect.app import create_app
from datecollect.jobs import redact
from datecollect.mcap_import import import_recording


def test_failed_local_import_removes_batch_and_reports_path(tmp_path):
    app = create_app(tmp_path / "存储")
    missing = tmp_path / "不存在.mcap"
    with pytest.raises(ValueError, match="找不到本地MCAP文件"):
        import_recording(app.state.service, str(missing), "x", "pick", lambda *_: None)
    assert not any((tmp_path / "存储" / "导入录像").iterdir())


def test_job_error_keeps_cause_and_redacts_signed_url(tmp_path):
    app = create_app(tmp_path / "存储")
    with TestClient(app, base_url="http://127.0.0.1") as client:
        job = client.post("/api/imports", json={"source": "relative/录像.mcap", "name": "x", "prompt": "pick"}).json()
        while (status := client.get(f"/api/jobs/{job['id']}").json())["status"] not in ("completed", "failed"):
            time.sleep(0.1)
    assert status["status"] == "failed"
    assert "找不到本地MCAP文件" in status["error"] and "HTTPS" in status["error"]
    text = redact("下载失败 https://oss.example.com/a.mcap?X-Amz-Signature=abc&Expires=9 token=secret")
    assert "oss.example.com" not in text and "abc" not in text and "secret" not in text
    assert text.startswith("下载失败 <链接已隐藏>")
