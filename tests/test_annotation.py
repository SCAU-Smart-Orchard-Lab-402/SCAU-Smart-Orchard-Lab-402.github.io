import json
from concurrent.futures import ThreadPoolExecutor

import pytest
from conftest import interval, payload
from fastapi.testclient import TestClient

from datecollect.app import create_app
from datecollect.schema import Annotation, WindowRequest
from datecollect.storage import ConflictError, inside


def test_save_reload_history_and_conflict(setup):
    root, _, service, key = setup
    saved = service.save_annotation(key, 0, Annotation(**payload()))
    assert saved["revision"] == 1
    restarted = create_app(service.storage).state.service
    assert restarted.load_annotation(key, 0) == saved
    assert not list(root.rglob("*标注*"))
    with pytest.raises(ConflictError):
        restarted.save_annotation(key, 0, Annotation(**payload()))
    updated = restarted.save_annotation(key, 0, Annotation(**payload([], revision=1, split="review")))
    assert updated["revision"] == 2
    history = next((service.storage / "标注历史").rglob("*.json"))
    assert json.loads(history.read_text()) == saved


def test_concurrent_saves_only_one_wins(setup):
    _, _, service, key = setup
    def save(_):
        try:
            service.save_annotation(key, 0, Annotation(**payload()))
            return "saved"
        except ConflictError:
            return "conflict"
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(save, range(2))) == ["conflict", "saved"]


@pytest.mark.parametrize("item", [interval(-1, 2), interval(8, 2), interval(0, 120),
                                   {**interval(), "start": 0.5}])
def test_bad_intervals_rejected(setup, item):
    _, app, _, key = setup
    with TestClient(app, base_url="http://127.0.0.1") as client:
        response = client.put(f"/api/datasets/{key}/episodes/0/annotations", json=payload([item]))
        assert response.status_code in (400, 422)


def test_api_frame_save_export_and_local_security(setup):
    _, app, service, key = setup
    base = f"/api/datasets/{key}/episodes/0"
    with TestClient(app, base_url="http://127.0.0.1") as client:
        assert client.get("/").status_code == 200
        assert client.get("/static/app.js").status_code == 200
        assert client.get("/static/style.css").status_code == 200
        assert client.get("/api/health").json()["status"] == "ok"
        for camera in ("head", "left", "right"):
            response = client.get(base + "/frame", params={"frame": 42, "camera": f"observation.images.{camera}"})
            assert response.status_code == 200
            assert response.content.startswith(b"\xff\xd8")
        assert client.get(base + "/frame", params={"frame": 120, "camera": "head"}).status_code == 400
        assert client.get(base + "/sample?frame=42").json()["action"] == [42, -42]
        assert client.put(base + "/annotations", json=payload()).status_code == 200
        assert client.put(base + "/annotations", json=payload()).status_code == 409
        result = client.post(f"/api/datasets/{key}/exports", json={"horizon": 50, "stride": 1})
        assert result.status_code == 200, result.text
        assert client.get(result.json()["manifest_url"]).json()["format"] == "datecollect-windows-v1"
        assert client.get(result.json()["csv_url"]).content.startswith(b"\xef\xbb\xbf")
        assert client.get("/api/health", headers={"Origin": "https://evil.example"}).status_code == 403
        assert client.get("/api/health", headers={"Host": "evil.example"}).status_code == 400
        assert client.get("/api/health", headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
    with pytest.raises(ValueError):
        inside(service.storage, "../outside")


def test_source_change_invalidates_annotations(setup):
    root, _, service, key = setup
    service.save_annotation(key, 0, Annotation(**payload()))
    with (root / "meta/info.json").open("a") as stream:
        stream.write("\n")
    with pytest.raises(ConflictError):
        service.window_plan(key, WindowRequest())


def test_duplicate_ids(setup):
    _, _, service, key = setup
    with pytest.raises(ValueError, match="ID"):
        service.save_annotation(key, 0, Annotation(**payload([interval(), interval()])))
