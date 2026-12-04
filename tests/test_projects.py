"""Task workflow regression. All labels are synthetic and all writes use tmp_path."""

import hashlib
import os
import shutil
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import av
import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from conftest import make_dataset, payload
from fastapi.testclient import TestClient
from test_mcap_workflow import fixture_mcap

from datecollect.app import create_app
from datecollect.dataset import Dataset
from datecollect.schema import Annotation, RegisterRequest
from datecollect.storage import ConflictError, atomic_json, load_json
from datecollect.task_export import clean, export_task, frame_segments, subtask_lanes
from datecollect.task_schema import (
    CleanRequest,
    ProjectCreate,
    ProjectUpdate,
    TaskAnnotation,
    TaskExportRequest,
)


def mark(start=0, end=119, **changes):
    return {"id": "one", "start": start, "end": end, "label": "合成测试阶段",
            "outcome": "success", "usage": "keep", "note": "测试，不代表真实审核",
            "subtask_id": "grasp", "attempt": 1, "role": "normal", "quality": "valid",
            "allow_failure_learning": False, **changes}


def annotation(intervals=None, **changes):
    return TaskAnnotation(revision=0, **{"split": "train", "outcome": "success", "reviewed": True,
                                        "intervals": [mark()] if intervals is None else intervals, **changes})


def new_project(projects, key=None, episode=0):
    p = projects.create(ProjectCreate(name="荔枝总任务", prompt="摘下荔枝并放入篮子"))
    if key is not None:
        p = projects.bind(p["id"], [{"dataset_id": key, "episode_index": episode}], p["revision"])
    return p


def selection(key, episode=0):
    return {"dataset_id": key, "episode_index": episode}


def clean_one(projects, p, key, horizon=10):
    return clean(projects, p["id"], CleanRequest(recordings=[selection(key)], horizon=horizon), lambda *_: None)


def wait_job(client, job):
    for _ in range(300):
        status = client.get(f"/api/jobs/{job['id']}").json()
        if status["status"] in ("completed", "failed"):
            return status
        time.sleep(.05)
    pytest.fail("后台任务超时")


def test_project_isolation_blank_initial_binding_and_history(setup):
    root, app, service, key = setup
    before = Dataset(root).signature
    legacy = service.save_annotation(key, 0, Annotation(**payload()))
    legacy_bytes = service.annotation_path(key, 0).read_bytes()
    projects = app.state.projects
    p = new_project(projects)
    q = new_project(projects, key)
    assert p["revision"] == 1 and not p["recordings"]
    assert len(p["id"]) == 32 and len(p["subtasks"]) == 10
    assert all(s["label_en"] for s in p["subtasks"])
    with pytest.raises(ValueError, match="尚未绑定"):
        projects.load_annotation(p["id"], key, 0)
    p = projects.bind(p["id"], [selection(key)], revision=1)
    with pytest.raises(ValueError, match="重复"):
        projects.bind(p["id"], [selection(key)], revision=2)
    with pytest.raises(ConflictError):
        projects.bind(p["id"], [selection(key, 1)], revision=1)
    initial = projects.load_annotation(p["id"], key, 0)
    assert initial["revision"] == 0 and not initial["reviewed"] and initial["intervals"] == []
    assert initial["split"] == "review" and not projects.annotation_path(p["id"], key, 0).exists()
    saved = projects.save_annotation(p["id"], key, 0, annotation())
    assert saved["revision"] == 1
    assert projects.load_annotation(q["id"], key, 0)["revision"] == 0
    assert service.load_annotation(key, 0) == legacy
    assert service.annotation_path(key, 0).read_bytes() == legacy_bytes
    saved["reviewed"] = False
    projects.save_annotation(p["id"], key, 0, TaskAnnotation(**saved))
    assert list(projects.folder(p["id"]).glob("标注历史/**/*.json"))
    assert Dataset(root).signature == before


def test_subtask_versions_unknown_fields_and_validation(setup):
    _, app, _, key = setup
    projects = app.state.projects
    p = new_project(projects, key)
    projects.save_annotation(p["id"], key, 0, annotation())
    update = {field: p[field] for field in ProjectUpdate.model_fields}
    update["subtasks"] = [s for s in update["subtasks"] if s["id"] != "grasp"]
    with pytest.raises(ValueError, match="引用"):
        projects.update(p["id"], ProjectUpdate(**update))
    update["subtasks"] = p["subtasks"]
    update["prompt"] = "更新总任务"
    stale = projects.load_annotation(p["id"], key, 0)
    changed = projects.update(p["id"], ProjectUpdate(**update))
    assert changed["revision"] == 3
    with pytest.raises(ConflictError):
        projects.update(p["id"], ProjectUpdate(**update))
    with pytest.raises(ConflictError):
        projects.save_annotation(p["id"], key, 0, TaskAnnotation(**stale))
    fresh = projects.load_annotation(p["id"], key, 0)
    projects.save_annotation(p["id"], key, 0, TaskAnnotation(**fresh))
    with TestClient(app, base_url="http://127.0.0.1") as client:
        url = f"/api/projects/{p['id']}/datasets/{key}/episodes/0/annotations"
        for bad in ([mark(end=120)], [mark(), mark()], [mark(subtask_id="foreign")],
                    [mark(attempt=0)], [mark(attempt=True)], [mark(new_unknown="do not drop")],
                    [mark(allow_failure_learning=True)]):
            body = {**client.get(url).json(), "intervals": bad}
            assert client.put(url, json=body).status_code in (400, 422)
        body = client.get(url).json()
        assert client.put(url, json={**body, "unknown": "retain or reject"}).status_code == 422
        assert client.put(url, json={**body, "dataset_signature": "tampered"}).status_code == 409
        assert client.put(url, json=body).status_code == 200


def test_changed_task_definition_requires_human_reapproval(setup):
    _, app, _, key = setup
    projects = app.state.projects
    project = new_project(projects, key)
    projects.save_annotation(project["id"], key, 0, annotation())
    before = projects.annotation_path(project["id"], key, 0).read_bytes()
    project = projects.bind(project["id"], [selection(key, 1)])
    assert projects.load_annotation(project["id"], key, 0)["reviewed"]
    update = {field: project[field] for field in ProjectUpdate.model_fields}
    update["prompt"] = "改变目标：只抓取，不放入容器"
    project = projects.update(project["id"], ProjectUpdate(**update))
    fresh = projects.load_annotation(project["id"], key, 0)
    assert fresh["reviewed"] is False
    assert projects.annotation_path(project["id"], key, 0).read_bytes() == before
    assert clean_one(projects, project, key)["eligible_frames"] == 0
    fresh["reviewed"] = True
    projects.save_annotation(project["id"], key, 0, TaskAnnotation(**fresh))
    assert clean_one(projects, project, key)["eligible_frames"] == 120


def test_concurrent_project_annotation_save(setup):
    _, app, _, key = setup
    projects = app.state.projects
    p = new_project(projects, key)

    def save(_):
        try:
            projects.save_annotation(p["id"], key, 0, annotation())
            return "saved"
        except ConflictError:
            return "conflict"

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(save, range(2))) == ["conflict", "saved"]


@pytest.mark.parametrize("block", [
    {"usage": "exclude"}, {"usage": "analysis"}, {"usage": "review"},
    {"quality": "invalid"}, {"quality": "review"}, {"outcome": "uncertain"},
    {"outcome": "failure"}, {"attempt": 2},
])
def test_mask_blockers_order_independent(setup, block):
    _, _, service, key = setup
    table = service.dataset(key).table(0)
    marks = [mark(), mark(40, 49, id="block", **block)]
    forward = frame_segments(table, annotation(marks).model_dump(), 10)[0]
    backward = frame_segments(table, annotation(marks[::-1]).model_dump(), 10)[0]
    assert forward == backward
    assert [(s["start"], s["end"]) for s in forward] == [(0, 39), (50, 119)]


def test_attempt_task_boundaries_and_horizon(setup):
    _, _, service, key = setup
    table = service.dataset(key).table(0)
    doc = annotation([mark(0, 49), mark(50, 59, id="two", attempt=2),
                      mark(60, 65, id="short", attempt=3)]).model_dump()
    rows = table.to_pylist()
    for row in rows[20:]:
        row["task_index"] = 1
    segments, _ = frame_segments(pa.Table.from_pylist(rows), doc, 10)
    assert [(s["start"], s["end"]) for s in segments] == [(0, 19), (20, 49), (50, 59)]


def test_two_arm_lanes_idle_blockers_and_columns(setup):
    _, _, service, key = setup
    table = service.dataset(key).table(0)
    spans = lambda intervals: [(s["start"], s["end"]) for s in
                               frame_segments(table, annotation(intervals).model_dump(), 10)[0]]
    both_arms = [mark(0, 59, arm="left"), mark(0, 119, id="hold", arm="right", subtask_id="hold_branch")]
    assert spans(both_arms) == [(0, 119)]
    assert spans([mark(0, 59, arm="left")]) == [(0, 59)]  # The unlabeled right arm counts as idle.
    assert spans([mark(0, 119, arm="left", subtask_id="idle"),
                  mark(0, 119, id="r", arm="right", subtask_id="idle")]) == []
    blocked = [mark(0, 119, arm="left"), mark(40, 79, id="bad", arm="right", usage="exclude")]
    assert spans(blocked) == [(0, 39), (80, 119)]
    assert spans([mark(0, 59, arm="left"), mark(30, 89, id="r", arm="right", attempt=2)]) == [(0, 29), (30, 89)]

    ids = [s.id for s in ProjectCreate(name="n", prompt="p").subtasks]
    lanes = subtask_lanes(both_arms[:1] + [mark(60, 119, id="r", arm="right", subtask_id="place")], ids, 0, 119)
    idle, grasp, place = ids.index("idle"), ids.index("grasp"), ids.index("place")
    assert lanes["subtask_index_left"][[0, 59, 60]].tolist() == [grasp, grasp, idle]
    assert lanes["subtask_index_right"][[0, 60]].tolist() == [idle, place]
    assert lanes["subtask_index"][[0, 60]].tolist() == [grasp, place]
    shared = subtask_lanes([mark(0, 9), mark(5, 14, id="x", arm="left", subtask_id="place")], ids, 0, 19)
    assert shared["subtask_index_left"][[0, 5, 12]].tolist() == [grasp, -1, place]
    assert shared["subtask_index_right"][[5, 12]].tolist() == [grasp, idle]
    assert shared["subtask_index"][[0, 5, 12, 18]].tolist() == [grasp, -1, place, -1]


def test_failure_recovery_requires_explicit_permission(setup):
    _, app, service, key = setup
    projects = app.state.projects
    p = new_project(projects, key)
    denied = annotation([mark(outcome="failure")], outcome="failure")
    saved = projects.save_annotation(p["id"], key, 0, denied)
    assert saved["intervals"][0]["usage"] == "keep"  # Never discard the annotation itself.
    assert not clean_one(projects, p, key)["can_export"]
    saved["intervals"][0].update(role="recovery", allow_failure_learning=True, note="明确允许学习恢复动作")
    projects.save_annotation(p["id"], key, 0, TaskAnnotation(**saved))
    assert clean_one(projects, p, key)["eligible_frames"] == 120
    for changes in ({"reviewed": False}, {"split": "review"}, {"outcome": "uncertain"}):
        doc = {**saved, **changes}
        assert frame_segments(service.dataset(key).table(0), doc, 10)[0] == []


def test_gap_training_exact_values_videos_sidecar_source_unchanged(setup):
    root, app, service, key = setup
    projects = app.state.projects
    before = {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest() for p in root.rglob("*") if p.is_file()}
    p = new_project(projects, key)
    saved = projects.save_annotation(p["id"], key, 0, annotation([
        mark(10, 39), mark(50, 89, id="two", attempt=2), mark(60, 69, id="overlap", attempt=2)]))
    report = clean_one(projects, p, key)
    assert report["can_export"] and report["eligible_frames"] == 70 and report["excluded_frames"] == 50
    assert report["segment_count"] == 2 and report["by_split"]["train"] == 70
    result = export_task(projects, p["id"], TaskExportRequest(name="切片验收", mode="training", report_id=report["id"]), lambda *_: None)
    output = Path(result["directory"])
    assert not (output / "meta/info.json").exists()
    assert set(result["split_directories"]) == {"train"}
    exported = Dataset(output / "train")
    assert result["episodes"] == 2 and result["frames"] == 70
    for ep, (start, end) in enumerate(((10, 39), (50, 89))):
        table = exported.table(ep)
        np.testing.assert_array_equal(table["action"].to_pylist(), service.dataset(key).table(0)["action"].slice(start, end - start + 1).to_pylist())
        assert table["action"].type.value_type == pa.float32()
        for camera in exported.cameras:
            video = exported.format_path(exported.info["video_path"], ep, video_key=camera)
            with av.open(str(video)) as container:
                frames = list(container.decode(video=0))
            assert len(frames) == end - start + 1
            assert [float(f.time) for f in frames] == pytest.approx(np.arange(len(frames)) / 10)
            # First/last video content follows source slice, not only matching frame count.
            assert abs(np.asarray(frames[0].to_image())[:, :, 0].mean() - start) < 5
            assert abs(np.asarray(frames[-1].to_image())[:, :, 0].mean() - end) < 5
    assert exported.table(1)["subtask_index"][10].as_py() == -1
    assert exported.tasks == {0: p["prompt"]}
    sidecar = load_json(output / "train/meta/datecollect_annotations.json")
    assert sidecar["episodes"][0]["annotation"] == saved
    assert sidecar["episodes"][1]["source_global_indices"] == list(range(50, 90))
    assert sidecar["project"] == p
    assert load_json(output / "train/meta/stats.json")["action"]["count"] == [70]
    with zipfile.ZipFile(output.parent / "dataset.zip") as bundle:
        assert "dataset/train/meta/info.json" in bundle.namelist()
        assert "dataset/meta/info.json" not in bundle.namelist()
    assert before == {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest() for p in root.rglob("*") if p.is_file()}
    assert not service.annotation_path(key, 0).exists()


def test_perturbation_gap_blocks_training_and_marks_neighbours(setup):
    _, app, _, key = setup
    projects = app.state.projects
    p = new_project(projects, key)
    for bad in (mark(perturbation=True), mark(perturbation=True, usage="review")):
        with pytest.raises(ValueError, match="扰动空档"):
            annotation([bad])
    gap = mark(40, 49, id="gap", label="扰动空档", usage="exclude", perturbation=True)
    projects.save_annotation(p["id"], key, 0, annotation([mark(0, 119), gap]))
    report = clean_one(projects, p, key)
    assert report["perturbation_count"] == 1 and report["recordings"][0]["perturbations"] == 1
    assert [(s["start"], s["end"]) for s in report["recordings"][0]["segments"]] == [(0, 39), (50, 119)]
    result = export_task(projects, p["id"], TaskExportRequest(name="扰动切段", mode="training", report_id=report["id"]),
                         lambda *_: None)
    sidecar = load_json(Path(result["directory"]) / "train/meta/datecollect_annotations.json")
    edges = [(item["before_perturbation"], item["after_perturbation"]) for item in sidecar["episodes"]]
    assert edges == [(True, False), (False, True)]


def test_split_isolation_and_same_source_leakage(setup, tmp_path):
    _, app, service, key = setup
    projects = app.state.projects
    p = new_project(projects, key)
    p = projects.bind(p["id"], [selection(key, 1)])
    projects.save_annotation(p["id"], key, 0, annotation())
    projects.save_annotation(p["id"], key, 1, annotation(split="validation"))
    report = clean(projects, p["id"], CleanRequest(recordings=p["recordings"], horizon=50), lambda *_: None)
    assert not report["can_export"] and report["eligible_frames"] == 0
    assert any("跨 split" in r for r in report["recordings"][0]["reasons"])
    other_root = make_dataset(tmp_path / "独立采集", length=60, episodes=1)
    other = service.register(RegisterRequest(path=str(other_root)))["id"]
    p = projects.bind(p["id"], [selection(other)])
    projects.save_annotation(p["id"], other, 0, annotation([mark(0, 59)], split="validation"))
    test_root = make_dataset(tmp_path / "独立测试采集", length=50, episodes=1)
    test_key = service.register(RegisterRequest(path=str(test_root)))["id"]
    p = projects.bind(p["id"], [selection(test_key)])
    projects.save_annotation(p["id"], test_key, 0, annotation([mark(0, 49)], split="test"))
    report = clean(projects, p["id"], CleanRequest(recordings=[selection(key), selection(other), selection(test_key)], horizon=50), lambda *_: None)
    assert report["can_export"]
    result = export_task(projects, p["id"], TaskExportRequest(name="分组", mode="training", report_id=report["id"]), lambda *_: None)
    assert set(result["split_directories"]) == {"train", "validation", "test"}
    for split, n in (("train", 120), ("validation", 60), ("test", 50)):
        dataset = Dataset(Path(result["split_directories"][split]))
        assert dataset.info["splits"] == {split: "0:1"} and dataset.table(0).num_rows == n


@pytest.mark.parametrize("mcap", [False, True])
def test_duplicate_source_copy_blocked(setup, tmp_path, mcap):
    root, app, service, key = setup
    if mcap:
        atomic_json(root / "meta/datecollect_source.json", {"source_sha256": "a" * 64})
    copied = tmp_path / "副本"
    shutil.copytree(root, copied)
    if mcap:
        (copied / "meta/tasks.jsonl").write_text('{"task_index":0,"task":"重导入"}\n')
    other = service.register(RegisterRequest(path=str(copied)))["id"]
    projects = app.state.projects
    p = new_project(projects, key)
    p = projects.bind(p["id"], [selection(other)])
    for dataset_id in (key, other):
        projects.save_annotation(p["id"], dataset_id, 0, annotation())
    report = clean(projects, p["id"], CleanRequest(recordings=p["recordings"]), lambda *_: None)
    assert not report["can_export"]
    assert any("重复同源" in reason for reason in report["recordings"][0]["reasons"])


@pytest.mark.parametrize("change", ["annotation", "project", "source", "report", "selection"])
def test_stale_report_refused(setup, change):
    root, app, _, key = setup
    projects = app.state.projects
    p = new_project(projects, key)
    saved = projects.save_annotation(p["id"], key, 0, annotation())
    report = clean_one(projects, p, key)
    request = {"name": "stale", "mode": "training", "report_id": report["id"]}
    if change == "annotation":
        projects.save_annotation(p["id"], key, 0, TaskAnnotation(**{**saved, "reviewed": False}))
    elif change == "project":
        projects.update(p["id"], ProjectUpdate(**{k: p[k] for k in ProjectUpdate.model_fields}))
    elif change == "source":
        with (root / "meta/info.json").open("a") as stream:
            stream.write("\n")
    elif change == "report":
        report["eligible_frames"] += 1
        atomic_json(projects.folder(p["id"]) / "清理报告" / f"{report['id']}.json", report)
    else:
        request["recordings"] = [selection(key, 1)]
    with pytest.raises(ValueError):
        export_task(projects, p["id"], TaskExportRequest(**request), lambda *_: None)
    assert not list((app.state.service.storage / "LeRobot导出").glob("*/完成.json"))


def test_mid_export_change_never_publishes_zip(setup, monkeypatch):
    _, app, _, key = setup
    projects = app.state.projects
    p = new_project(projects, key)
    saved = projects.save_annotation(p["id"], key, 0, annotation())
    report = clean_one(projects, p, key)
    from datecollect import task_export
    original = task_export.write_dataset

    def mutate(*args, **kwargs):
        result = original(*args, **kwargs)
        projects.save_annotation(p["id"], key, 0, TaskAnnotation(**{**saved, "reviewed": False}))
        return result

    monkeypatch.setattr(task_export, "write_dataset", mutate)
    with pytest.raises(ConflictError):
        export_task(projects, p["id"], TaskExportRequest(name="中途变更", mode="training", report_id=report["id"]), lambda *_: None)
    parent = app.state.service.storage / "LeRobot导出"
    assert not list(parent.glob("*/完成.json")) and not list(parent.glob("*/dataset.zip"))


def test_corrupt_recording_is_reported_not_whole_job_lost(setup):
    root, app, _, key = setup
    path = root / "data/chunk-000/episode_000001.parquet"
    rows = pq.read_table(path).to_pylist()
    rows[5]["action"][0] = float("nan")
    pq.write_table(pa.Table.from_pylist(rows), path)
    projects = app.state.projects
    p = new_project(projects, key)
    p = projects.bind(p["id"], [selection(key, 1)])
    for ep in (0, 1):
        projects.save_annotation(p["id"], key, ep, annotation())
    report = clean(projects, p["id"], CleanRequest(recordings=p["recordings"]), lambda *_: None)
    assert not report["can_export"] and report["eligible_frames"] == 120
    assert report["total_frames"] == 240
    assert any("NaN" in reason for reason in report["recordings"][1]["reasons"])


def test_archive_unlabelled_and_project_api_jobs(setup):
    _, app, service, key = setup
    # Even if global v0.2 labels exist, project archive must not pick them up.
    service.save_annotation(key, 0, Annotation(**payload()))
    original_legacy = service.annotation_path(key, 0).read_bytes()
    with TestClient(app, base_url="http://127.0.0.1") as client:
        p = client.post("/api/projects", json={"name": "项目API", "fruit": "荔枝", "prompt": "总任务"}).json()
        assert client.get("/api/projects").json() == [p]
        assert client.get(f"/api/projects/{p['id']}").json() == p
        assert client.get(f"/api/projects/{p['id']}/recordings").json() == []
        base = f"/api/projects/{p['id']}"
        p = client.post(base + "/recordings", json={"revision": 1, "recordings": [selection(key)]}).json()
        recording = client.get(base + "/recordings").json()[0]
        assert recording["outcome"] == "uncertain" and not recording["reviewed"]
        job = client.post(base + "/exports", json={"mode": "archive", "name": "未标注归档"}).json()
        result = wait_job(client, job)
        assert result["status"] == "completed", result
        result = result["result"]
        assert result["frames"] == 120 and result["mode"] == "archive"
        dataset = Dataset(Path(result["directory"]))
        assert dataset.tasks == {0: "总任务"}
        assert dataset.table(0).num_rows == 120
        assert client.get(result["download_url"]).status_code == 200
        sidecar = load_json(Path(result["directory"]) / "meta/datecollect_annotations.json")
        assert sidecar["episodes"][0]["annotation"]["reviewed"] is False
        assert sidecar["episodes"][0]["annotation"]["intervals"] == []
        assert client.post(base + "/exports", json={"mode": "training", "name": "拒绝"}).status_code == 422
        job = client.post(base + "/clean", json={"recordings": [selection(key)]}).json()
        status = wait_job(client, job)
        assert status["status"] == "completed", status
        report = status["result"]
        assert not report["can_export"]
        assert client.get(base + f"/reports/{report['id']}").json() == report
        assert client.post(base + "/exports", json={"mode": "training", "name": "拒绝", "report_id": report["id"]}).status_code == 400
        url = base + f"/datasets/{key}/episodes/0/annotations"
        assert client.put(url, json=annotation().model_dump(exclude_none=True)).status_code == 200
        status = wait_job(client, client.post(base + "/clean", json={"recordings": [selection(key)]}).json())
        report = status["result"]
        status = wait_job(client, client.post(base + "/exports", json={"mode": "training", "name": "训练API", "report_id": report["id"]}).json())
        assert status["status"] == "completed", status
        assert client.get(status["result"]["download_url"]).status_code == 200
    assert service.annotation_path(key, 0).read_bytes() == original_legacy
    app.state.jobs.pool.shutdown(wait=True)


def test_project_mcap_import_binding_uses_latest_revision_and_prompt(tmp_path):
    path = tmp_path / "输入.mcap"
    fixture_mcap(path)
    app = create_app(tmp_path / "项目工作数据")
    with TestClient(app, base_url="http://127.0.0.1") as client:
        p = client.post("/api/projects", json={"name": "荔枝", "prompt": "项目总任务"}).json()
        base = f"/api/projects/{p['id']}"
        job = client.post(base + "/imports", json={"source": str(path), "name": "采集", "prompt": "导入模板任务"}).json()
        updated = {k: p[k] for k in ProjectUpdate.model_fields}
        updated["name"] = "导入期间改名"
        # Import may already have committed, so use the actual current revision.
        updated["revision"] = client.get(base).json()["revision"]
        response = client.put(base, json=updated)
        assert response.status_code in (200, 409)
        status = wait_job(client, job)
        assert status["status"] == "completed", status
        result = status["result"]
        assert result["project_id"] == p["id"]
        assert len(client.get(base + "/recordings").json()) == 1
        source = app.state.service.dataset(result["dataset_id"])
        assert source.tasks == {0: "导入模板任务"}
        doc = client.get(base + f"/datasets/{result['dataset_id']}/episodes/0/annotations").json()
        assert doc["revision"] == 0 and not doc["reviewed"] and not doc["intervals"]
    app.state.jobs.pool.shutdown(wait=True)


def test_incompatible_contract_blocked_during_clean(setup, tmp_path):
    _, app, service, key = setup
    other_root = make_dataset(tmp_path / "不同关节名", episodes=1)
    info = load_json(other_root / "meta/info.json")
    info["features"]["action"]["names"] = ["different_joint_a", "different_joint_b"]
    atomic_json(other_root / "meta/info.json", info)
    other = service.register(RegisterRequest(path=str(other_root)))["id"]
    projects = app.state.projects
    p = new_project(projects, key)
    p = projects.bind(p["id"], [selection(other)])
    for dataset_id in (key, other):
        projects.save_annotation(p["id"], dataset_id, 0, annotation())
    report = clean(projects, p["id"], CleanRequest(recordings=p["recordings"]), lambda *_: None)
    assert not report["can_export"]
    assert all(any("不兼容" in r for r in row["reasons"]) for row in report["recordings"])


def test_source_extra_video_frame_and_bad_cached_video_blocked(setup, tmp_path):
    _, app, service, key = setup
    projects = app.state.projects
    p = new_project(projects, key)
    projects.save_annotation(p["id"], key, 0, annotation())
    assert clean_one(projects, p, key)["can_export"]
    from datecollect.media import encode_video, images
    source = service.dataset(key)
    cached = service.storage / "播放缓存" / key / source.signature / "0/0.mp4"
    cached.write_bytes(b"corrupt cache")
    report = clean_one(projects, p, key)
    assert not report["can_export"]
    assert report["recordings"][0]["errors"]

    # A valid n-frame preview must not hide an n+1-frame original video.
    converted = tmp_path / "视频源"
    shutil.copytree(source.root, converted)
    info = load_json(converted / "meta/info.json")
    info["video_path"] = "videos/{video_key}/episode_{episode_index:06d}.mp4"
    for ep in source.episodes:
        for camera in source.cameras:
            frames = list(images(source, ep, camera))
            frames.append(frames[-1])
            encode_video(converted / f"videos/{camera}/episode_{ep:06d}.mp4", iter(frames), source.fps)
            info["features"][camera]["dtype"] = "video"
    atomic_json(converted / "meta/info.json", info)
    video_key = service.register(RegisterRequest(path=str(converted)))["id"]
    q = new_project(projects, video_key)
    projects.save_annotation(q["id"], video_key, 0, annotation())
    report = clean_one(projects, q, video_key)
    assert not report["can_export"]
    assert any("实际解码帧数 121" in r for r in report["recordings"][0]["reasons"])


def test_stale_during_clean_rejected_and_historical_subtask_kept(setup, monkeypatch):
    _, app, _, key = setup
    projects = app.state.projects
    p = new_project(projects, key)
    saved = projects.save_annotation(p["id"], key, 0, annotation())
    from datecollect import task_export
    original = task_export.verify_media

    def mutate(*args, **kwargs):
        preview = original(*args, **kwargs)
        projects.save_annotation(p["id"], key, 0, TaskAnnotation(**{**saved, "intervals": []}))
        return preview

    monkeypatch.setattr(task_export, "verify_media", mutate)
    with pytest.raises(ConflictError):
        clean_one(projects, p, key)
    assert not list(projects.folder(p["id"]).glob("清理报告/*.json"))
    update = {k: p[k] for k in ProjectUpdate.model_fields}
    update["subtasks"] = [s for s in update["subtasks"] if s["id"] != "grasp"]
    with pytest.raises(ValueError, match="历史"):
        projects.update(p["id"], ProjectUpdate(**update))


@pytest.mark.skipif(not os.environ.get("DATECOLLECT_REAL_DATA"), reason="未指定只读真实数据")
def test_real_source_task_training_slice(tmp_path):
    root = Path(os.environ["DATECOLLECT_REAL_DATA"])
    source = Dataset(root)
    app = create_app(tmp_path / "真实数据隔离合成标注")
    service = app.state.service
    key = service.register(RegisterRequest(path=str(root)))["id"]
    projects = app.state.projects
    p = new_project(projects, key)
    projects.save_annotation(p["id"], key, 0, annotation([mark(507, 556)], prompt_override="合成导出测试，不是人工真实标签"))
    report = clean_one(projects, p, key, horizon=50)
    assert report["can_export"], report["recordings"]
    result = export_task(projects, p["id"], TaskExportRequest(name="真实文件合成边界测试", mode="training", report_id=report["id"]), lambda *_: None)
    dataset = Dataset(Path(result["split_directories"]["train"]))
    np.testing.assert_array_equal(np.asarray(dataset.table(0)["action"].to_pylist(), dtype=np.float32),
                                  np.asarray(source.table(0)["action"].slice(507, 50).to_pylist(), dtype=np.float32))
    assert dataset.action_dim == 18 and result["frames"] == 50
    for camera in dataset.cameras:
        path = dataset.format_path(dataset.info["video_path"], 0, video_key=camera)
        with av.open(str(path)) as container:
            assert sum(1 for _ in container.decode(video=0)) == 50
    assert Dataset(root).signature == source.signature