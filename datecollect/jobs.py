"""Single-worker local jobs; signed source URLs never enter persisted status/errors."""

import re
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .storage import atomic_json, load_json

URL = re.compile(r"[a-z][a-z0-9+.-]*://\S+", re.IGNORECASE)
SIGNED = re.compile(r"\b(x-amz-[a-z-]+|signature|expires|ossaccesskeyid|security-token|token|access_?key)=[^&\s]+", re.IGNORECASE)


def redact(text: str) -> str:
    return SIGNED.sub(r"\1=<已隐藏>", URL.sub("<链接已隐藏>", text))


class Jobs:
    def __init__(self, root: Path):
        self.root = root
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="datecollect")
        self.lock = threading.Lock()
        self.active = {}
        # Aborted processes must not leave the UI polling a permanent running state.
        for path in root.glob("*.json"):
            data = load_json(path)
            if data["status"] in ("queued", "running"):
                data.update(status="failed", error="服务重启中断了任务，请重试。")
                atomic_json(path, data)

    def get(self, job_id: str):
        if len(job_id) != 32 or any(c not in "0123456789abcdef" for c in job_id):
            raise ValueError("无效任务ID")
        return load_json(self.root / f"{job_id}.json")

    def submit(self, work, key=None):
        with self.lock:
            if key in self.active:
                return self.get(self.active[key])
            job_id = uuid.uuid4().hex
            status = {"id": job_id, "status": "queued", "progress": 0, "message": "等待处理"}
            path = self.root / f"{job_id}.json"
            atomic_json(path, status)
            if key is not None:
                self.active[key] = job_id

        def progress(value, message):
            status.update(status="running", progress=max(0, min(99, int(value))), message=message)
            atomic_json(path, status)

        def execute():
            try:
                result = work(progress)
                status.update(status="completed", progress=100, message="处理完成", result=result)
            except Exception as exc:  # noqa: BLE001 -- background failures must reach the UI
                # Don't serialize URLs, signed query values or traceback locals.
                status.update(status="failed", error=redact(str(exc))[:500], message="处理失败")
            finally:
                atomic_json(path, status)
                with self.lock:
                    if key is not None:
                        self.active.pop(key, None)
        self.pool.submit(execute)
        return status.copy()
