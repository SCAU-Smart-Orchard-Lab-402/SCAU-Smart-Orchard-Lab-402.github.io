"""AI-assisted labelling: a written rule, a local script, human demonstrations as an exam, drafts, human decisions.

The script is examined on the demonstrations first; only a passing combination of rule revision, script content and
demonstration labels may write drafts. Drafts are ordinary task annotations saved with reviewed=False plus a
provenance record, and only a person's accept makes them reviewed. Drafts never replace human or reviewed labels.
Scripts are read from the bundled folder or <storage>/标注脚本, never sent by the browser.
"""

import ast
import hashlib
import json
import math
import re
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Literal

import numpy as np
from PIL import Image, ImageDraw, ImageFont
from pydantic import Field, ValidationError

from .projects import identity
from .schema import RecordingSelection, StrictModel
from .service import annotation_hash
from .storage import ConflictError, atomic_json, load_json, locked, now
from .task_export import interval_arms
from .task_schema import ARMS, IDLE_SUBTASK, TaskAnnotation

BUNDLED = Path(__file__).parent / "autolabel_scripts"
SCRIPT_ID = re.compile(r"^(bundled|local):([\w\-\u4e00-\u9fff]+\.py)$")
FONT = Path("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc")
SCRIPT_TIMEOUT_S = 600
BOUNDARY_CAP = 90  # frames; a boundary with no counterpart counts as this far off
GOLD_FIELDS = ("intervals", "outcome", "reviewed")


class Thresholds(StrictModel):
    frame_agreement: float = Field(default=0.9, ge=0, le=1)
    usage_agreement: float = Field(default=0.95, ge=0, le=1)
    boundary_frames: float = Field(default=15, ge=0, le=10000)
    outcome_match: bool = True


class Rule(StrictModel):
    revision: int = Field(ge=0, strict=True)
    text: str = Field(default="", max_length=20000)
    script: str = Field(default="", max_length=200)
    params: dict = Field(default_factory=dict)
    thresholds: Thresholds = Field(default_factory=Thresholds)
    # Every n-th drafted recording of a run (time-ordered by name) goes to validation, the rest to train; 0 keeps
    # the script's split.
    validation_every: int = Field(default=0, ge=0, le=100, strict=True)
    demos: list[RecordingSelection] = Field(default_factory=list, max_length=100)
    updated_at: str | None = None


class RunRequest(StrictModel):
    recordings: list[RecordingSelection] = Field(min_length=1, max_length=2000)


class Decision(StrictModel):
    dataset_id: str = Field(pattern=r"^[a-f0-9]{16}$")
    episode_index: int = Field(ge=0, strict=True)
    decision: Literal["accept", "reject"]
    revision: int = Field(ge=1, strict=True)


class DraftInterval(StrictModel):
    arm: Literal["left", "right", "both"]
    subtask_id: str = Field(min_length=1, max_length=100)
    start: int = Field(ge=0, strict=True)
    end: int = Field(ge=0, strict=True)
    outcome: Literal["success", "failure", "uncertain"] = "success"
    usage: Literal["keep", "analysis", "exclude", "review"] = "keep"
    quality: Literal["valid", "invalid", "review"] = "valid"
    attempt: int = Field(default=1, ge=1, strict=True)
    role: Literal["normal", "recovery"] = "normal"
    why: str = Field(default="", max_length=1000)


class Evidence(StrictModel):
    frame: int = Field(ge=0, strict=True)
    camera: str | None = Field(default=None, max_length=200)
    caption: str = Field(default="", max_length=200)


class Draft(StrictModel):
    """What a labelling script prints to stdout."""
    outcome: Literal["success", "failure", "uncertain"]
    intervals: list[DraftInterval] = Field(max_length=10000)
    split: Literal["train", "validation", "test", "review"] = "review"
    evidence: list[Evidence] = Field(default_factory=list, max_length=48)
    summary: str = Field(default="", max_length=1000)


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def gold_hash(doc) -> str:
    return annotation_hash({key: doc[key] for key in GOLD_FIELDS})


def gold_problem(doc) -> str:
    if not doc["reviewed"]:
        return "示范录像还没有人工审核"
    if not doc["intervals"]:
        return "示范录像没有标注"
    if doc["outcome"] == "uncertain":
        return "示范录像的整体结果还是不确定"
    return ""


def lanes(intervals, n):
    labels = {arm: np.full(n, IDLE_SUBTASK, dtype=object) for arm in ARMS}
    usage = {arm: np.full(n, "", dtype=object) for arm in ARMS}
    for item in sorted(intervals, key=lambda x: (x["start"], x["end"])):
        for arm in interval_arms(item):
            labels[arm][item["start"]:item["end"] + 1] = item["subtask_id"]
            usage[arm][item["start"]:item["end"] + 1] = item["usage"]
    return labels, usage


def nearest(a, b):
    """Distance from every boundary in a to the closest boundary in b, capped."""
    if not len(a):
        return []
    if not len(b):
        return [BOUNDARY_CAP] * len(a)
    return np.minimum(np.abs(a[:, None] - b[None, :]).min(axis=1), BOUNDARY_CAP).tolist()


def compare(gold, draft: Draft, n):
    gl, gu = lanes(gold["intervals"], n)
    dl, du = lanes([x.model_dump() for x in draft.intervals], n)
    errors = []
    for arm in ARMS:
        gb = np.flatnonzero(gl[arm][1:] != gl[arm][:-1]) + 1
        db = np.flatnonzero(dl[arm][1:] != dl[arm][:-1]) + 1
        errors += nearest(gb, db) + nearest(db, gb)  # both ways, so extra boundaries also count
    return {"frame_agreement": round(float(np.mean([np.mean(gl[a] == dl[a]) for a in ARMS])), 4),
            "usage_agreement": round(float(np.mean([np.mean(gu[a] == du[a]) for a in ARMS])), 4),
            "boundary_mean": round(float(np.mean(errors)), 1) if errors else 0.0,
            "boundary_max": round(float(np.max(errors)), 1) if errors else 0.0,
            "outcome_gold": gold["outcome"], "outcome_draft": draft.outcome}


def failures(metrics, thresholds):
    out = []
    if metrics["frame_agreement"] < thresholds["frame_agreement"]:
        out.append(f"逐帧阶段一致率 {metrics['frame_agreement']:.1%} 低于 {thresholds['frame_agreement']:.0%}")
    if metrics["usage_agreement"] < thresholds["usage_agreement"]:
        out.append(f"逐帧用途一致率 {metrics['usage_agreement']:.1%} 低于 {thresholds['usage_agreement']:.0%}")
    if metrics["boundary_mean"] > thresholds["boundary_frames"]:
        out.append(f"分段边界平均偏差 {metrics['boundary_mean']} 帧，超过 {thresholds['boundary_frames']:g} 帧")
    if thresholds["outcome_match"] and metrics["outcome_gold"] != metrics["outcome_draft"]:
        out.append(f"整体结果不一致：示范 {metrics['outcome_gold']}，脚本 {metrics['outcome_draft']}")
    return out


def draft_status(prov, doc):
    if prov["decision"] in ("accepted", "rejected"):
        return prov["decision"]
    if doc["revision"] == prov["written_revision"]:
        return "pending"
    return "edited_reviewed" if doc["reviewed"] else "edited"


class AutoLabel:
    def __init__(self, projects):
        self.projects = projects
        self.service = projects.service
        self.local = self.service.storage / "标注脚本"

    def folder(self, project_id):
        return self.projects.folder(project_id) / "AI标注"

    def lock(self, project_id):
        return locked(self.folder(project_id) / ".lock")

    def scripts(self):
        rows = []
        for kind, root in (("bundled", BUNDLED), ("local", self.local)):
            for path in sorted(root.glob("*.py")) if root.is_dir() else []:
                if not SCRIPT_ID.match(f"{kind}:{path.name}"):
                    continue
                try:
                    doc = ast.get_docstring(ast.parse(path.read_text(encoding="utf-8"))) or ""
                except (SyntaxError, UnicodeDecodeError):
                    doc = "（脚本无法解析）"
                rows.append({"id": f"{kind}:{path.name}", "name": path.name, "kind": kind,
                             "sha256": sha256(path), "description": doc.split("\n\n")[0]})
        return rows

    def script_path(self, script_id):
        match = SCRIPT_ID.match(script_id or "")
        if not match:
            raise ValueError("请先选择标注脚本")
        root = (BUNDLED if match[1] == "bundled" else self.local).resolve()
        path = (root / match[2]).resolve()
        if not path.is_relative_to(root) or not path.is_file():
            raise ValueError("标注脚本不存在")
        return path

    def rule(self, project_id):
        self.projects.get(project_id)
        path = self.folder(project_id) / "规则.json"
        return load_json(path) if path.exists() else Rule(revision=0).model_dump()

    def save_rule(self, project_id, body: Rule):
        project = self.projects.get(project_id)
        if body.script:
            self.script_path(body.script)
        if len(json.dumps(body.params, ensure_ascii=False)) > 20000:
            raise ValueError("脚本参数过大")
        demos = [row.model_dump() for row in body.demos]
        if demos:
            self.projects.selection(project, demos)
        with self.lock(project_id):
            old = self.rule(project_id)
            if old["revision"] != body.revision:
                raise ConflictError("规则已被修改，请重新载入")
            if old["revision"]:
                atomic_json(self.folder(project_id) / "规则历史" / f"{old['revision']:06d}.json", old)
            doc = {**body.model_dump(), "demos": demos, "revision": body.revision + 1, "updated_at": now()}
            atomic_json(self.folder(project_id) / "规则.json", doc)
            return doc

    def latest_exam(self, project_id):
        pointer = self.folder(project_id) / "最近考试.json"
        if not pointer.exists():
            return None
        exam_id = load_json(pointer)["id"]
        if not re.fullmatch(r"[a-f0-9]{32}", exam_id):
            raise ConflictError("考试记录损坏")
        return load_json(self.folder(project_id) / "考试" / f"{exam_id}.json")

    def ready(self, project_id, project, rule):
        """The latest exam if it still covers this rule revision, script content and demonstration labels.

        Callers hold the project lock (demonstration labels are read)."""
        if not rule["script"]:
            return None, "还没有选择标注脚本"
        exam = self.latest_exam(project_id)
        if not exam:
            return None, "还没有在示范录像上考试"
        if exam["rule_revision"] != rule["revision"]:
            return None, "规则改过，需要重新考试"
        if exam["script_sha256"] != sha256(self.script_path(rule["script"])):
            return None, "脚本内容变了，需要重新考试"
        if not exam["passed"]:
            return None, "最近一次考试没有通过"
        for row in exam["demos"]:
            gold = self.projects.load_annotation(project_id, row["dataset_id"], row["episode_index"], project)
            if gold_hash(gold) != row["gold_hash"]:
                return None, f"示范「{row['name']}」的标注改过，需要重新考试"
        return exam, ""

    def run_script(self, project, rule, key, episode):
        path = self.script_path(rule["script"])
        dataset = self.service.dataset(key, fresh=True)
        table = dataset.table(episode)
        n = table.num_rows
        features = dataset.info["features"]
        payload = {"format": "datecollect-autolabel-input-v1", "dataset_root": str(dataset.root),
                   "episode_index": episode, "length": n, "fps": dataset.fps, "cameras": dataset.cameras,
                   "state_names": features["observation.state"].get("names"),
                   "action_names": features["action"].get("names"),
                   "state": table["observation.state"].to_pylist(), "action": table["action"].to_pylist(),
                   "subtasks": [{key: s[key] for key in ("id", "label", "criterion")} for s in project["subtasks"]],
                   "prompt": project["prompt"], "rule": rule["text"], "params": rule["params"]}
        try:
            done = subprocess.run([sys.executable, str(path)], input=json.dumps(payload), capture_output=True,
                                  text=True, timeout=SCRIPT_TIMEOUT_S, cwd=path.parent, check=False)
        except subprocess.TimeoutExpired as exc:
            raise ValueError(f"标注脚本超过 {SCRIPT_TIMEOUT_S} 秒没有结束") from exc
        if done.returncode:
            raise ValueError(f"标注脚本出错：{(done.stderr or done.stdout).strip()[-400:]}")
        try:
            draft = Draft.model_validate_json(done.stdout)
        except ValidationError as exc:
            item = exc.errors()[0]
            raise ValueError(f"标注脚本输出格式不对：{'.'.join(map(str, item['loc']))} {item['msg']}") from exc
        subtasks = {s["id"] for s in project["subtasks"]}
        for item in draft.intervals:
            if item.end < item.start or item.end >= n:
                raise ValueError(f"标注脚本给出的区间 {item.start}–{item.end} 超出录像 0–{n - 1}")
            if item.subtask_id not in subtasks:
                raise ValueError(f"标注脚本用了任务里没有的子任务 {item.subtask_id}")
        for item in draft.evidence:
            if item.frame >= n or (item.camera is not None and item.camera not in dataset.cameras):
                raise ValueError(f"核对帧 {item.frame} / 相机 {item.camera} 不存在")
        return draft

    def exam(self, project_id, progress):
        project = self.projects.get(project_id)
        rule = self.rule(project_id)
        if not rule["demos"]:
            raise ValueError("请先设置至少一条示范录像")
        script_sha = sha256(self.script_path(rule["script"]))
        rows = []
        for i, ref in enumerate(rule["demos"]):
            key, episode = identity(ref)
            name = self.service.record(key)["name"]
            progress(100 * i / len(rule["demos"]), f"示范 {i + 1}/{len(rule['demos'])}：{name}")
            with self.projects.lock(project_id):
                gold = self.projects.load_annotation(project_id, key, episode, project)
            row = {"dataset_id": key, "episode_index": episode, "name": name, "gold_hash": gold_hash(gold)}
            problem = gold_problem(gold)
            if not problem:
                try:
                    draft = self.run_script(project, rule, key, episode)
                except (ValueError, OSError) as exc:
                    problem = str(exc)
            if problem:
                rows.append({**row, "passed": False, "failures": [problem]})
                continue
            metrics = compare(gold, draft, int(self.service.dataset(key).episode(episode)["length"]))
            missed = failures(metrics, rule["thresholds"])
            rows.append({**row, **metrics, "passed": not missed, "failures": missed})
        exam = {"id": uuid.uuid4().hex, "created_at": now(), "rule_revision": rule["revision"],
                "script": rule["script"], "script_sha256": script_sha, "thresholds": rule["thresholds"],
                "passed": all(row["passed"] for row in rows), "demos": rows}
        with self.lock(project_id):
            atomic_json(self.folder(project_id) / "考试" / f"{exam['id']}.json", exam)
            atomic_json(self.folder(project_id) / "最近考试.json", {"id": exam["id"]})
        return exam

    def provenance_path(self, project_id, key, episode):
        return self.folder(project_id) / "草稿记录" / key / f"episode_{episode:06d}.json"

    def sheet_path(self, project_id, key, episode):
        return self.folder(project_id) / "核对图" / key / f"episode_{episode:06d}.jpg"

    def provenance(self, project_id, key, episode):
        path = self.provenance_path(project_id, key, episode)
        return load_json(path) if path.exists() else None

    def run(self, project_id, recordings, progress):
        project = self.projects.get(project_id)
        rule = self.rule(project_id)
        with self.projects.lock(project_id):
            exam, why = self.ready(project_id, project, rule)
        if not exam:
            raise ValueError(why)
        rows = sorted(self.projects.selection(project, recordings),
                      key=lambda r: (self.service.record(r["dataset_id"])["name"], r["episode_index"]))
        demos = {identity(row) for row in rule["demos"]}
        labels = {s["id"]: s["label"] for s in project["subtasks"]}
        result = {"run_id": uuid.uuid4().hex, "created_at": now(), "rule_revision": rule["revision"],
                  "exam_id": exam["id"], "written": [], "skipped": [], "errors": []}
        drafted = 0
        for i, ref in enumerate(rows):
            key, episode = identity(ref)
            name = self.service.record(key)["name"]
            item = {"dataset_id": key, "episode_index": episode, "name": name}
            progress(100 * i / len(rows), f"{i + 1}/{len(rows)}：{name}")
            if (key, episode) in demos:
                result["skipped"].append({**item, "why": "示范录像不改动"})
                continue
            with self.projects.lock(project_id):
                old = self.projects.load_annotation(project_id, key, episode, project)
            prov = self.provenance(project_id, key, episode)
            redraft = (prov is not None and draft_status(prov, old) == "pending" and not old["reviewed"])
            if old["intervals"] and not redraft:
                result["skipped"].append({**item, "why": "已有人工标注或已审核，没有覆盖"})
                continue
            try:
                draft = self.run_script(project, rule, key, episode)
            except (ValueError, OSError) as exc:
                result["errors"].append({**item, "why": str(exc)})
                continue
            split = draft.split
            if rule["validation_every"]:
                every = rule["validation_every"]
                split = "validation" if drafted % every == every // 2 else "train"
            drafted += 1
            note = f"AI 草稿（规则 r{rule['revision']}）"
            intervals = [{"id": uuid.uuid4().hex, "start": x.start, "end": x.end, "label": labels[x.subtask_id],
                          "outcome": x.outcome, "usage": x.usage, "note": note + (f"：{x.why}" if x.why else ""),
                          "subtask_id": x.subtask_id, "arm": x.arm, "attempt": x.attempt, "role": x.role,
                          "quality": x.quality, "allow_failure_learning": False, "perturbation": False}
                         for x in draft.intervals]
            body = TaskAnnotation(revision=old["revision"], prompt_override=old["prompt_override"], split=split,
                                  intervals=intervals, outcome=draft.outcome, reviewed=False)
            try:
                saved = self.projects.save_annotation(project_id, key, episode, body)
            except ConflictError as exc:
                result["errors"].append({**item, "why": f"写入时标注被修改：{exc}"})
                continue
            try:
                self.render_sheet(project_id, key, episode, draft, rule)
                sheet = True
            except (ValueError, OSError) as exc:
                sheet, draft.summary = False, f"{draft.summary}（核对图生成失败：{exc}）"[:1000]
            with self.lock(project_id):
                atomic_json(self.provenance_path(project_id, key, episode), {
                    "run_id": result["run_id"], "created_at": now(), "name": name,
                    "rule_revision": rule["revision"], "script": rule["script"],
                    "script_sha256": exam["script_sha256"], "exam_id": exam["id"],
                    "written_revision": saved["revision"], "summary": draft.summary, "sheet": sheet,
                    "evidence": [x.model_dump() for x in draft.evidence], "decision": "pending"})
            result["written"].append({**item, "split": split, "outcome": draft.outcome, "summary": draft.summary})
        with self.lock(project_id):
            atomic_json(self.folder(project_id) / "运行记录" / f"{result['run_id']}.json", result)
        return result

    def render_sheet(self, project_id, key, episode, draft, rule):
        dataset = self.service.dataset(key)
        evidence = draft.evidence or [Evidence(frame=x.start, caption=f"{x.arm} {x.subtask_id} 开始")
                                      for x in draft.intervals if x.subtask_id != IDLE_SUBTASK][:12]
        if not evidence:
            raise ValueError("没有可截取的帧")
        preferred = rule["params"].get("evidence_camera")
        fallback = preferred if preferred in dataset.cameras else dataset.cameras[0]
        font = ImageFont.truetype(str(FONT), 18) if FONT.exists() else ImageFont.load_default()
        width, height, cols = 320, 240, min(4, len(evidence))
        sheet = Image.new("RGB", (width * cols, (height + 28) * math.ceil(len(evidence) / cols)), (32, 32, 32))
        for i, item in enumerate(evidence):
            image = dataset.image(episode, item.frame, item.camera or fallback)
            image.thumbnail((width, height))
            x, y = (i % cols) * width, (i // cols) * (height + 28)
            sheet.paste(image, (x + (width - image.width) // 2, y + 28))
            text = f"{item.frame / dataset.fps:.1f}s {item.caption}"
            ImageDraw.Draw(sheet).text((x + 6, y + 3), text[:28], fill=(255, 226, 120), font=font)
        path = self.sheet_path(project_id, key, episode)
        path.parent.mkdir(parents=True, exist_ok=True)
        pending = path.with_suffix(".pending.jpg")
        sheet.save(pending, format="JPEG", quality=82)
        pending.replace(path)

    def drafts(self, project_id, project):
        """Callers hold the project lock."""
        bound = {identity(row) for row in project["recordings"]}
        rows = []
        for path in sorted((self.folder(project_id) / "草稿记录").glob("*/episode_*.json")):
            key, episode = path.parent.name, int(path.stem.removeprefix("episode_"))
            if (key, episode) not in bound:
                continue
            prov = load_json(path)
            doc = self.projects.load_annotation(project_id, key, episode, project)
            rows.append({"dataset_id": key, "episode_index": episode, "name": prov["name"],
                         "summary": prov["summary"], "rule_revision": prov["rule_revision"],
                         "created_at": prov["created_at"], "status": draft_status(prov, doc),
                         "revision": doc["revision"], "reviewed": doc["reviewed"], "outcome": doc["outcome"],
                         "split": doc["split"], "intervals": len(doc["intervals"]),
                         "sheet": f"/api/projects/{project_id}/autolabel/sheets/{key}/{episode}?v={prov['run_id']}"
                         if prov["sheet"] else None})
        return sorted(rows, key=lambda row: (row["name"], row["episode_index"]))

    def status(self, project_id):
        project = self.projects.get(project_id)
        rule = self.rule(project_id)
        with self.projects.lock(project_id):
            exam, why = self.ready(project_id, project, rule)
            demos = []
            bound = {identity(row) for row in project["recordings"]}
            for ref in rule["demos"]:
                key, episode = identity(ref)
                if (key, episode) not in bound:
                    demos.append({**ref, "name": key, "problem": "录像已不在任务中"})
                    continue
                doc = self.projects.load_annotation(project_id, key, episode, project)
                demos.append({**ref, "name": self.service.record(key)["name"], "intervals": len(doc["intervals"]),
                              "outcome": doc["outcome"], "reviewed": doc["reviewed"], "problem": gold_problem(doc)})
            drafts = self.drafts(project_id, project)
        counts = {}
        for row in drafts:
            counts[row["status"]] = counts.get(row["status"], 0) + 1
        return {"rule": rule, "scripts": self.scripts(), "exam": self.latest_exam(project_id),
                "ready": exam is not None, "reason": why, "demos": demos, "drafts": drafts, "counts": counts}

    def decide(self, project_id, body: Decision):
        key, episode = body.dataset_id, body.episode_index
        project = self.projects.get(project_id)
        self.projects.selection(project, [{"dataset_id": key, "episode_index": episode}])
        with self.lock(project_id):
            prov = self.provenance(project_id, key, episode)
            if prov is None:
                raise ValueError("这条录像没有 AI 草稿")
            with self.projects.lock(project_id):
                doc = self.projects.load_annotation(project_id, key, episode, project)
            if doc["revision"] != body.revision:
                raise ConflictError("标注已变化，请刷新后再确认")
            keep = {field: doc[field] for field in ("revision", "prompt_override")}
            if body.decision == "accept":
                if not doc["intervals"] or doc["outcome"] == "uncertain":
                    raise ValueError("草稿没有标注或整体结果不确定，不能直接接受；请在编辑器里修改")
                if doc["split"] == "review":
                    raise ValueError("请先在编辑器里把数据划分改成训练 / 验证 / 测试，再接受")
                body_doc = TaskAnnotation(**keep, split=doc["split"], intervals=doc["intervals"],
                                          outcome=doc["outcome"], reviewed=True)
            else:
                body_doc = TaskAnnotation(**keep, split="review", intervals=[], outcome="uncertain", reviewed=False)
            saved = self.projects.save_annotation(project_id, key, episode, body_doc)
            prov.update(decision="accepted" if body.decision == "accept" else "rejected", decided_at=now(),
                        decided_revision=saved["revision"])
            atomic_json(self.provenance_path(project_id, key, episode), prov)
        return {"status": prov["decision"], "revision": saved["revision"]}
