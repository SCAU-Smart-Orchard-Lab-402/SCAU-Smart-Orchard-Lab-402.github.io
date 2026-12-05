"""AI-assisted labelling workflow. Synthetic data and a synthetic rule script; all writes use tmp_path."""

import time

import pytest
from fastapi.testclient import TestClient

SCRIPT = '''"""测试规则：左臂前半段接近，后半段抓取。"""
import json, sys
d = json.load(sys.stdin)
p = d["params"]
if p.get("fail"):
    sys.exit("故意出错")
if p.get("bad"):
    print("not json")
    sys.exit()
cut = d["length"] // 2 + p.get("shift", 0)
print(json.dumps({"outcome": "success", "split": p.get("split", "train"), "summary": "测试草稿",
                  "evidence": [{"frame": 10, "caption": "接近"}, {"frame": cut + 5, "caption": "抓取"}],
                  "intervals": [{"arm": "left", "subtask_id": "approach", "start": 0, "end": cut - 1},
                                {"arm": "left", "subtask_id": "grasp", "start": cut, "end": d["length"] - 1}]}))
'''


def gold(cut=60, n=120):
    def item(i, k, a, b):
        return {"id": i, "start": a, "end": b, "label": k, "outcome": "success", "usage": "keep",
                "note": "人工示范（测试）", "subtask_id": k, "arm": "left", "attempt": 1, "role": "normal",
                "quality": "valid", "allow_failure_learning": False}
    return [item("a", "approach", 0, cut - 1), item("b", "grasp", cut, n - 1)]


def wait(client, job):
    for _ in range(400):
        status = client.get(f"/api/jobs/{job['id']}").json()
        if status["status"] in ("completed", "failed"):
            return status
        time.sleep(.05)
    pytest.fail("后台任务超时")


@pytest.fixture
def lab(setup):
    _root, app, service, key = setup
    (service.storage / "标注脚本").mkdir()
    (service.storage / "标注脚本" / "test_rule.py").write_text(SCRIPT, encoding="utf-8")
    client = TestClient(app, base_url="http://127.0.0.1")
    p = client.post("/api/projects", json={"name": "荔枝总任务", "prompt": "摘下荔枝并放入篮子"}).json()
    p = client.post(f"/api/projects/{p['id']}/recordings", json={
        "revision": p["revision"], "recordings": [{"dataset_id": key, "episode_index": e} for e in (0, 1)]}).json()
    base = f"/api/projects/{p['id']}"
    return client, base, key, service


def ann_url(base, key, episode):
    return f"{base}/datasets/{key}/episodes/{episode}/annotations"


def save_rule(client, base, **changes):
    rule = client.get(f"{base}/autolabel").json()["rule"]
    body = {**{k: rule[k] for k in ("revision", "text", "script", "params", "thresholds", "validation_every",
                                     "demos")}, **changes}
    response = client.put(f"{base}/autolabel", json=body)
    assert response.status_code == 200, response.text
    return response.json()


def label_demo(client, base, key, cut=60, reviewed=True):
    doc = client.get(ann_url(base, key, 0)).json()
    response = client.put(ann_url(base, key, 0), json={**doc, "intervals": gold(cut), "outcome": "success",
                                                       "split": "train", "reviewed": reviewed})
    assert response.status_code == 200, response.text


def test_rule_exam_drafts_and_human_decisions(lab):
    client, base, key, service = lab
    status = client.get(f"{base}/autolabel").json()
    ids = {s["id"] for s in status["scripts"]}
    assert {"bundled:lychee_two_arm.py", "local:test_rule.py"} <= ids
    assert status["rule"]["revision"] == 0 and not status["ready"]

    for bad in ("local:../test_rule.py", "local:/etc/passwd.py", "other:test_rule.py", "local:missing.py"):
        assert client.put(f"{base}/autolabel", json={"revision": 0, "script": bad}).status_code == 400
    demo = [{"dataset_id": key, "episode_index": 0}]
    save_rule(client, base, text="左臂前半段接近，后半段抓取", script="local:test_rule.py", demos=demo)
    assert client.put(f"{base}/autolabel", json={"revision": 0, "script": "local:test_rule.py"}).status_code == 409

    # The demonstration is not reviewed yet: the exam fails and drafting stays locked.
    label_demo(client, base, key, reviewed=False)
    exam = wait(client, client.post(f"{base}/autolabel/exam").json())["result"]
    assert not exam["passed"] and "还没有人工审核" in exam["demos"][0]["failures"][0]
    run = client.post(f"{base}/autolabel/run", json={"recordings": demo})
    assert run.status_code == 400 and "没有通过" in run.json()["detail"]

    # A boundary 30 frames off fails the exam; the matching script passes.
    label_demo(client, base, key)
    save_rule(client, base, params={"shift": 30})
    exam = wait(client, client.post(f"{base}/autolabel/exam").json())["result"]
    assert not exam["passed"] and exam["demos"][0]["frame_agreement"] == pytest.approx(0.875)
    save_rule(client, base, params={})
    exam = wait(client, client.post(f"{base}/autolabel/exam").json())["result"]
    assert exam["passed"] and exam["demos"][0]["frame_agreement"] == 1.0
    status = client.get(f"{base}/autolabel").json()
    assert status["ready"] and status["demos"][0]["problem"] == ""

    both = [*demo, {"dataset_id": key, "episode_index": 1}]
    result = wait(client, client.post(f"{base}/autolabel/run", json={"recordings": both}).json())["result"]
    assert [x["why"] for x in result["skipped"]] == ["示范录像不改动"] and len(result["written"]) == 1
    doc = client.get(ann_url(base, key, 1)).json()
    assert not doc["reviewed"] and doc["split"] == "train" and doc["outcome"] == "success"
    assert [(x["subtask_id"], x["start"], x["end"]) for x in doc["intervals"]] == [("approach", 0, 59), ("grasp", 60, 119)]
    assert all(x["note"].startswith("AI 草稿（规则 r3）") for x in doc["intervals"])
    status = client.get(f"{base}/autolabel").json()
    assert status["counts"] == {"pending": 1}
    sheet = client.get(status["drafts"][0]["sheet"])
    assert sheet.status_code == 200 and sheet.content[:2] == b"\xff\xd8"

    # An untouched pending draft may be redrafted; a human edit is never overwritten.
    again = wait(client, client.post(f"{base}/autolabel/run", json={"recordings": both[1:]}).json())["result"]
    assert len(again["written"]) == 1
    doc = client.get(ann_url(base, key, 1)).json()
    edited = client.put(ann_url(base, key, 1), json={**doc, "intervals": doc["intervals"][:1]}).json()
    assert client.get(f"{base}/autolabel").json()["drafts"][0]["status"] == "edited"
    skip = wait(client, client.post(f"{base}/autolabel/run", json={"recordings": both[1:]}).json())["result"]
    assert skip["skipped"][0]["why"].startswith("已有人工标注")

    # Accepting checks the revision and makes the draft reviewed; then it is never redrafted.
    decide = {"dataset_id": key, "episode_index": 1, "decision": "accept"}
    assert client.post(f"{base}/autolabel/decisions", json={**decide, "revision": 1}).status_code == 409
    accepted = client.post(f"{base}/autolabel/decisions", json={**decide, "revision": edited["revision"]})
    assert accepted.json()["status"] == "accepted"
    assert client.get(ann_url(base, key, 1)).json()["reviewed"]
    assert client.get(f"{base}/autolabel").json()["counts"] == {"accepted": 1}

    # Changing a demonstration label or the script content requires a new exam.
    label_demo(client, base, key, cut=61)
    assert "需要重新考试" in client.get(f"{base}/autolabel").json()["reason"]
    label_demo(client, base, key, cut=60)
    assert client.get(f"{base}/autolabel").json()["ready"]
    path = service.storage / "标注脚本" / "test_rule.py"
    path.write_text(SCRIPT + "\n# 改动\n", encoding="utf-8")
    assert "脚本内容变了" in client.get(f"{base}/autolabel").json()["reason"]


def test_reject_review_split_and_script_errors(lab):
    client, base, key, _service = lab
    demo = [{"dataset_id": key, "episode_index": 0}]
    other = [{"dataset_id": key, "episode_index": 1}]
    label_demo(client, base, key)
    save_rule(client, base, script="local:test_rule.py", demos=demo, params={"split": "review"})
    assert wait(client, client.post(f"{base}/autolabel/exam").json())["result"]["passed"]
    wait(client, client.post(f"{base}/autolabel/run", json={"recordings": other}).json())
    doc = client.get(ann_url(base, key, 1)).json()
    decide = {"dataset_id": key, "episode_index": 1, "revision": doc["revision"]}
    refused = client.post(f"{base}/autolabel/decisions", json={**decide, "decision": "accept"})
    assert refused.status_code == 400 and "数据划分" in refused.json()["detail"]
    rejected = client.post(f"{base}/autolabel/decisions", json={**decide, "decision": "reject"}).json()
    doc = client.get(ann_url(base, key, 1)).json()
    assert rejected["status"] == "rejected" and doc["intervals"] == [] and not doc["reviewed"]

    # Every second drafted recording goes to validation when validation_every is set.
    save_rule(client, base, validation_every=2, params={})
    assert wait(client, client.post(f"{base}/autolabel/exam").json())["result"]["passed"]
    result = wait(client, client.post(f"{base}/autolabel/run", json={"recordings": other}).json())["result"]
    assert result["written"][0]["split"] == "train"

    for params, message in (({"fail": True}, "故意出错"), ({"bad": True}, "输出格式不对")):
        save_rule(client, base, params=params)
        exam = wait(client, client.post(f"{base}/autolabel/exam").json())["result"]
        assert not exam["passed"] and message in exam["demos"][0]["failures"][0]
