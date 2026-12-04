"""Audited task cleaning and real, split-isolated LeRobot v2.1 materialization."""

import uuid
import zipfile
from copy import deepcopy
from itertools import islice
from pathlib import Path

import av
import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq

from .dataset import Dataset, file_identity, scalar
from .lerobot_export import array_stats, combine_stats, video_stats, write_jsonl
from .media import encode_video, images, prepare_preview
from .projects import identity, source_group
from .service import annotation_hash
from .storage import ConflictError, atomic_json, load_json, locked, now
from .task_schema import ARMS, IDLE_SUBTASK

SPLITS = ("train", "validation", "test")


def interval_arms(item):
    arm = item.get("arm", "both")
    return ARMS if arm == "both" else (arm,)


def frame_segments(table, doc, horizon):
    """Closed intervals per arm lane; blockers win, ambiguous attempts block, no gap splicing.

    An arm without any interval at a frame counts as idle. A frame is trainable only when
    neither lane is blocked and at least one lane carries an approved, non-idle action.
    """
    n = table.num_rows
    acting = np.zeros(n, dtype=bool)
    blocked = np.zeros(n, dtype=bool)
    lane_attempts = {arm: np.zeros(n, dtype=np.int64) for arm in ARMS}
    reasons = []
    if not doc["reviewed"]:
        reasons.append("未明确人工审核")
    if doc["split"] not in SPLITS:
        reasons.append("review 分组禁止动作训练")
    if doc["outcome"] == "uncertain":
        reasons.append("录像整体结果 uncertain，需人工确认")
    for item in doc["intervals"]:
        span = slice(item["start"], item["end"] + 1)
        confirmed = item["outcome"] == "success" or (
            item["outcome"] == "failure" and item["allow_failure_learning"]
            and item["role"] == "recovery" and bool(item["note"].strip()))
        if item["usage"] != "keep" or item["quality"] != "valid" or not confirmed:
            blocked[span] = True
            reasons.append(f"区间 {item['id']} 阻断：usage={item['usage']}, quality={item['quality']}, "
                           f"outcome={item['outcome']}, failure_learning={item['allow_failure_learning']}")
            continue
        for arm in interval_arms(item):
            attempts = lane_attempts[arm]
            conflict = (attempts[span] != 0) & (attempts[span] != item["attempt"])
            if conflict.any():
                reasons.append(f"区间 {item['id']} 与同一手臂其他 attempt 重叠，冲突帧阻断")
            blocked[span] |= conflict
            attempts[span] = item["attempt"]
        if item["subtask_id"] != IDLE_SUBTASK:
            acting[span] = True
    mask = acting & ~blocked
    if not doc["reviewed"] or doc["split"] not in SPLITS or doc["outcome"] == "uncertain":
        mask[:] = False
    attempts = np.maximum(lane_attempts["left"], lane_attempts["right"])
    task_ids = [int(scalar(value)) for value in table["task_index"].to_pylist()]
    segments = []
    start = None
    for frame in range(n + 1):
        active = frame < n and mask[frame]
        changed = start is not None and active and (
            task_ids[frame] != task_ids[frame - 1] or attempts[frame] != attempts[frame - 1])
        if start is not None and (not active or changed):
            if frame - start >= horizon:
                segments.append({"start": start, "end": frame - 1, "split": doc["split"],
                                 "attempt": int(attempts[start]), "source_task_index": task_ids[start]})
            else:
                reasons.append(f"连续段 [{start},{frame - 1}] 短于 horizon={horizon}")
            start = None
        if active and start is None:
            start = frame
    if not acting.all():
        reasons.append("没有任何手臂获得显式有效 keep 动作覆盖的帧默认排除")
    if not segments:
        reasons.append("没有满足条件的连续训练段")
    return segments, list(dict.fromkeys(reasons))


def verify_media(service, key, episode, progress):
    """Full source decode once per signature plus verified cached CFR preview count."""
    source = service.dataset(key, fresh=True)
    source.table(episode)
    n = int(source.episode(episode)["length"])
    preview = prepare_preview(service, key, episode, progress)
    folder = service.storage / "播放缓存" / key / source.signature / str(episode)
    # A rewritten/missing preview invalidates the verification even with the same source.
    cache_identity = [(p.name, p.stat().st_size, p.stat().st_mtime_ns) for p in sorted(folder.glob("*.mp4"))]
    token = annotation_hash({"files": cache_identity, "source": source.signature})
    with locked(folder / ".task-validation.lock"):
        marker = folder / "任务视频核验.json"
        if marker.exists() and load_json(marker).get("token") == token:
            return preview
        for i, camera in enumerate(source.cameras):
            if source.info["features"][camera]["dtype"] == "video":
                values, offset = {}, 0.0
                if source.v3:
                    meta = source.episode(episode)
                    prefix = f"videos/{camera}"
                    values = {"chunk_index": int(meta[f"{prefix}/chunk_index"]),
                              "file_index": int(meta[f"{prefix}/file_index"])}
                    offset = float(meta[f"{prefix}/from_timestamp"])
                path = source.format_path(source.info["video_path"], episode, video_key=camera, **values)
                count, previous = 0, None
                with av.open(str(path)) as container:
                    for frame in container.decode(video=0):
                        if frame.time is None:
                            raise ValueError("源视频缺少时间戳")
                        timestamp = float(frame.time)
                        if previous is not None and timestamp <= previous:
                            raise ValueError("源视频时间戳重复或逆序")
                        previous = timestamp
                        if not source.v3 or offset - 1e-6 <= timestamp < offset + n / source.fps - 1e-6:
                            count += 1
                if count != n:
                    raise ValueError(f"源视频 {camera} 实际解码帧数 {count} 与数据帧数 {n} 不一致")
            with av.open(str(folder / f"{i}.mp4")) as container:
                count = sum(1 for _ in container.decode(video=0))
            if count != n:
                raise ValueError(f"缓存视频 {camera} 实际解码帧数与数据不一致")
            if preview["cameras"][i]["shape"] != source.info["features"][camera]["shape"]:
                raise ValueError("视频实际分辨率与元数据不一致")
        if file_identity(source.root) != source.signature:
            raise ConflictError("视频核验时源数据变化，请重新清理")
        atomic_json(marker, {"token": token, "frames": n})
    return preview


def freeze_record(projects, project, ref):
    key, episode = identity(ref)
    source = projects.service.dataset(key, fresh=True)
    doc = projects.load_annotation(project["id"], key, episode, project)
    return {**ref, "source_signature": source.signature, "source_group": source_group(source),
            "source_root": str(source.root), "annotation": deepcopy(doc), "annotation_hash": annotation_hash(doc)}


def clean(projects, project_id, request, progress):
    with projects.lock(project_id):
        project = projects.get(project_id)
        selected = projects.selection(project, request.recordings)
        frozen, rows = [], []
        for ref in selected:
            row = {**ref, "length": 0, "eligible_frames": 0, "excluded_frames": 0, "split": "review",
                   "outcome": "uncertain", "reviewed": False, "perturbations": 0, "segments": [], "reasons": [],
                   "errors": []}
            try:
                key, episode = identity(ref)
                source = projects.service.dataset(key, fresh=True)
                row["length"] = int(source.episode(episode)["length"])
                item = freeze_record(projects, project, ref)
                frozen.append(item)
                doc = item["annotation"]
                row.update({field: doc[field] for field in ("split", "outcome", "reviewed")})
                row["perturbations"] = sum(1 for interval in doc["intervals"] if interval.get("perturbation"))
                row["source_group"] = item["source_group"]
            except Exception as exc:  # noqa: BLE001 -- retain per-record failure in the report
                row["errors"].append(f"读取失败：{exc}")
            rows.append(row)
    snapshot = {"project_id": project_id, "project": project, "frozen": frozen, "selection": selected}
    by_identity = {identity(item): item for item in frozen}
    for index, row in enumerate(rows):
        if not row["errors"]:
            try:
                key, episode = identity(row)
                table = projects.service.dataset(key, fresh=True).table(episode)
                verify_media(projects.service, key, episode,
                             lambda value, message, index=index: progress((index + value / 100) * 90 / len(rows), message))
                row["segments"], row["reasons"] = frame_segments(
                    table, by_identity[identity(row)]["annotation"], request.horizon)
            except Exception as exc:  # noqa: BLE001 -- one broken recording must not hide others
                row["errors"].append(f"数据/视频核验失败：{exc}")
    groups = {}
    for row in rows:
        if row.get("source_group"):
            groups.setdefault(row["source_group"], []).append(row)
    for group in groups.values():
        splits = {row["split"] for row in group if row["split"] in SPLITS}
        duplicate = len({row["episode_index"] for row in group}) != len(group)
        if len(splits) > 1 or duplicate:
            message = "同源录像跨 split，禁止训练泄漏" if len(splits) > 1 else "重复同源 episode，禁止重复训练"
            for row in group:
                row["errors"].append(message)
                row["segments"] = []
    # All episodes within one physical split directory must share a LeRobot feature contract.
    # Catch this here (not only in the writer), so can_export is not a false promise.
    for split in SPLITS:
        candidates = [row for row in rows if row["split"] == split and row["segments"] and not row["errors"]]
        contracts = [source_contract(projects.service.dataset(row["dataset_id"])) for row in candidates]
        if contracts and any(contract != contracts[0] for contract in contracts[1:]):
            for row in candidates:
                row["errors"].append("同一 split 的机器人、关节布局、相机或帧率不兼容，不能合并")
    counts = dict.fromkeys(SPLITS, 0)
    for row in rows:
        if row["errors"]:
            row["segments"] = []
        row["reasons"].extend(row["errors"])
        row["eligible_frames"] = sum(s["end"] - s["start"] + 1 for s in row["segments"])
        row["excluded_frames"] = row["length"] - row["eligible_frames"]
        if row["split"] in counts:
            counts[row["split"]] += row["eligible_frames"]
    eligible = sum(row["eligible_frames"] for row in rows)
    warnings = ["初始任务标注为空白，不复制旧 v0.2 标签；人工 reviewed 必须显式确认。",
                "同源识别使用 MCAP SHA256，否则整个注册 dataset signature；不识别任意重编码副本。",
                "源签名为元数据SHA256及文件路径/大小/mtime_ns，不是全量视频内容哈希。",
                "by_split 统计可导出帧数；短于 horizon 的段排除，不拼接间隙。"]
    if not counts["validation"]:
        warnings.append("没有独立 validation 数据；导出不是模型训练验收。")
    report = {**snapshot, "id": uuid.uuid4().hex, "project_revision": project["revision"],
              "project_hash": annotation_hash(project), "created_at": now(), "horizon": request.horizon,
              "eligible_frames": eligible, "total_frames": sum(row["length"] for row in rows),
              "excluded_frames": sum(row["excluded_frames"] for row in rows),
              "segment_count": sum(len(row["segments"]) for row in rows), "by_split": counts,
              "perturbation_count": sum(row["perturbations"] for row in rows),
              "recordings": rows, "warnings": warnings,
              "can_export": eligible > 0 and not any(row["errors"] for row in rows)}
    with projects.lock(project_id):
        # Recheck good records too, including annotation changes during lengthy video work.
        projects.check_snapshot(snapshot)
        report["report_hash"] = annotation_hash(report)
        atomic_json(projects.folder(project_id) / "清理报告" / f"{report['id']}.json", report)
    return report


def export_snapshot(projects, project_id, request):
    """Caller holds project lock; also invoked again inside queued jobs."""
    if request.mode == "training":
        report = projects.report(project_id, request.report_id)
        projects.check_snapshot(report)
        if not report["can_export"]:
            raise ValueError("清理报告不允许训练导出，请核对原因并重新清理")
        if request.recordings is not None:
            selected = projects.selection(report["project"], request.recordings)
            if {identity(row) for row in selected} != {identity(row) for row in report["selection"]}:
                raise ConflictError("导出选集与清理报告不一致，请重新清理")
        return report
    project = projects.get(project_id)
    selected = projects.selection(project, request.recordings)
    return {"project_id": project_id, "project": project, "selection": selected,
            "frozen": [freeze_record(projects, project, ref) for ref in selected]}


def subtask_lanes(intervals, subtask_ids, begin, end):
    """Per-frame subtask index for each arm (-1 = none or ambiguous overlap).

    Uncovered frames of a lane become the idle subtask when the project defines one.
    `subtask_index` keeps one value per frame: the shared label, or the active arm's label
    when the other arm is idle; -1 when both arms do different things or nothing is labeled.
    """
    n = end - begin + 1
    idle = subtask_ids.index(IDLE_SUBTASK) if IDLE_SUBTASK in subtask_ids else -2
    values, counts = {}, {}
    for arm in ARMS:
        values[arm] = np.full(n, -1, dtype=np.int64)
        counts[arm] = np.zeros(n, dtype=np.int64)
    for interval in intervals:
        left, right = max(begin, interval["start"]), min(end, interval["end"])
        if left <= right:
            span = slice(left - begin, right - begin + 1)
            for arm in interval_arms(interval):
                values[arm][span] = subtask_ids.index(interval["subtask_id"])
                counts[arm][span] += 1
    passive = {}
    for arm in ARMS:
        values[arm][counts[arm] > 1] = -1
        if idle >= 0:
            values[arm][counts[arm] == 0] = idle
        passive[arm] = (counts[arm] == 0) | (values[arm] == idle)
    left, right = values["left"], values["right"]
    combined = np.where(left == right, left,
                        np.where(passive["left"], right, np.where(passive["right"], left, -1)))
    combined[(counts["left"] == 0) & (counts["right"] == 0)] = -1
    return {"subtask_index": combined, "subtask_index_left": left, "subtask_index_right": right}


def perturbation_edges(intervals, begin, end):
    """Whether the source frame just before / after an exported segment lies in a perturbation gap."""
    gaps = [item for item in intervals if item.get("perturbation")]

    def covered(frame):
        return any(item["start"] <= frame <= item["end"] for item in gaps)

    return {"after_perturbation": covered(begin - 1), "before_perturbation": covered(end + 1)}


def source_contract(source):
    return {"fps": source.fps, "robot_type": source.info.get("robot_type", "unknown"),
            "cameras": source.cameras,
            "numeric": {k: {"shape": source.info["features"][k]["shape"],
                            "names": source.info["features"][k].get("names")}
                        for k in ("observation.state", "action")},
            "shapes": {k: source.info["features"][k]["shape"] for k in source.cameras}}


def write_dataset(projects, root, segments, snapshot, name, split, mode, progress):
    project = snapshot["project"]
    records = {identity(item): item for item in snapshot["frozen"]}
    episodes, stats, mappings, tasks = [], [], [], []
    subtask_ids = [item["id"] for item in project["subtasks"]]
    contract, features, global_index = None, {}, 0
    for out_ep, segment in enumerate(segments):
        key, source_ep = identity(segment)
        item = records[(key, source_ep)]
        source = projects.service.dataset(key, fresh=True)
        if source.signature != item["source_signature"]:
            raise ConflictError("原数据发生变化，请重新清理")
        current = source_contract(source)
        if contract is not None and contract != current:
            raise ValueError("录像机器人、关节布局、相机或帧率不兼容，不能合并")
        if contract is None:
            contract = current
            features = {k: {**deepcopy(source.info["features"][k]), "dtype": "float32",
                            "names": source.info["features"][k].get("names")}
                        for k in ("observation.state", "action")}
            for k in ("timestamp", "frame_index", "episode_index", "index", "task_index", "subtask_index",
                      "subtask_index_left", "subtask_index_right"):
                features[k] = {"dtype": "float32" if k == "timestamp" else "int64", "shape": [1], "names": None}
        begin, end = segment["start"], segment["end"]
        n = end - begin + 1
        table = source.table(source_ep).slice(begin, n)
        if table.num_rows != n:
            raise ValueError("冻结段越过源数据边界")
        annotation = item["annotation"]
        prompt = annotation["prompt_override"].strip() or project["prompt"]
        if prompt not in tasks:
            tasks.append(prompt)
        lanes = subtask_lanes(annotation["intervals"], subtask_ids, begin, end)
        values = {"observation.state": np.asarray(table["observation.state"].to_pylist(), dtype=np.float32),
                  "action": np.asarray(table["action"].to_pylist(), dtype=np.float32),
                  "timestamp": np.arange(n, dtype=np.float32) / source.fps,
                  "frame_index": np.arange(n, dtype=np.int64),
                  "episode_index": np.full(n, out_ep, dtype=np.int64),
                  "index": np.arange(global_index, global_index + n, dtype=np.int64),
                  "task_index": np.full(n, tasks.index(prompt), dtype=np.int64), **lanes}
        columns = {k: pa.array(v.tolist(), type=pa.list_(pa.float32(), v.shape[1])) if v.ndim == 2 else pa.array(v)
                   for k, v in values.items()}
        dest = root / f"data/chunk-{out_ep // 1000:03d}/episode_{out_ep:06d}.parquet"
        dest.parent.mkdir(parents=True, exist_ok=True)
        pq.write_table(pa.table(columns), dest)
        ep_stats = {k: array_stats(v) for k, v in values.items()}
        # Archive is complete; training decodes actual closed intervals, never concat-splices.
        verify_media(projects.service, key, source_ep, lambda *_: None)
        for camera in source.cameras:
            path = root / f"videos/chunk-{out_ep // 1000:03d}/{camera}/episode_{out_ep:06d}.mp4"
            stream = images(source, source_ep, camera)
            try:
                info = encode_video(path, islice(stream, begin, end + 1), source.fps)
            finally:
                stream.close()
            ep_stats[camera] = video_stats(path)
            if info["frames"] != n or ep_stats[camera]["count"] != [n]:
                raise ValueError("导出视频实际解码帧数与动作段不一致")
            features[camera] = {"dtype": "video", "shape": info["shape"],
                                "names": ["height", "width", "channels"],
                                "info": {"video.fps": source.fps, "video.codec": "h264", "video.pix_fmt": "yuv420p",
                                         "video.is_depth_map": False, "has_audio": False}}
        stats.append(ep_stats)
        episodes.append({"episode_index": out_ep, "tasks": [prompt], "length": n})
        mappings.append({"episode_index": out_ep, "source_dataset_id": key,
                         "source_episode_index": source_ep, "source_signature": item["source_signature"],
                         "source_group": item["source_group"], "start": begin, "end": end,
                         "source_global_indices": [int(scalar(x)) for x in table["index"].to_pylist()],
                         "source_task_indices": [int(scalar(x)) for x in table["task_index"].to_pylist()],
                         "source_timestamps": [float(scalar(x)) for x in table["timestamp"].to_pylist()],
                         **perturbation_edges(annotation["intervals"], begin, end),
                         "annotation": annotation, "annotation_hash": item["annotation_hash"], "segment": segment})
        global_index += n
        progress(10 + 70 * (out_ep + 1) / len(segments), f"写入 {split or 'archive'} 独立 episode")
    write_jsonl(root / "meta/episodes.jsonl", episodes)
    write_jsonl(root / "meta/tasks.jsonl", [{"task_index": i, "task": task} for i, task in enumerate(tasks)])
    write_jsonl(root / "meta/subtasks.jsonl", [{"subtask_index": i, "subtask": item["label"], **item}
                                             for i, item in enumerate(project["subtasks"])])
    write_jsonl(root / "meta/episodes_stats.jsonl", [{"episode_index": i, "stats": s} for i, s in enumerate(stats)])
    atomic_json(root / "meta/stats.json", combine_stats(stats))
    atomic_json(root / "meta/info.json", {
        "codebase_version": "v2.1", "robot_type": contract["robot_type"], "fps": contract["fps"],
        "total_episodes": len(episodes), "total_frames": global_index, "total_tasks": len(tasks),
        "total_videos": len(episodes) * len(contract["cameras"]), "total_chunks": (len(episodes) + 999) // 1000,
        "chunks_size": 1000, "splits": {split or "train": f"0:{len(episodes)}"}, "features": features,
        "data_path": "data/chunk-{episode_chunk:03d}/episode_{episode_index:06d}.parquet",
        "video_path": "videos/chunk-{episode_chunk:03d}/{video_key}/episode_{episode_index:06d}.mp4"})
    atomic_json(root / "meta/datecollect_annotations.json", {
        "format": "datecollect-task-annotations-v1", "name": name, "mode": mode, "split": split,
        "project": project, "report_id": snapshot.get("id"), "report_hash": snapshot.get("report_hash"),
        "policy": "training仅清理通过的独立连续段；archive完整保留，不表示人工训练许可。",
        "subtask_policy": "仅一个区间覆盖时赋索引，重叠/未知为-1；原区间未裁剪保存在annotation。",
        "perturbation_policy": "扰动空档（perturbation=true）不进入训练；after_perturbation=true 的 episode "
                               "从操作员开始改道处开始，before_perturbation=true 的 episode 在目标被移动前结束。",
        "episodes": mappings})
    check = Dataset(root)
    for ep in check.episodes:
        check.table(ep)
    return len(episodes), global_index


def export_task(projects, project_id, request, progress):
    with projects.lock(project_id):
        snapshot = export_snapshot(projects, project_id, request)
    export_id = uuid.uuid4().hex
    parent = projects.service.storage / "LeRobot导出" / export_id
    root = parent / "dataset"
    root.mkdir(parents=True)
    outputs = {}
    if request.mode == "training":
        for split in SPLITS:
            segments = [{"dataset_id": row["dataset_id"], "episode_index": row["episode_index"], **seg}
                        for row in snapshot["recordings"] for seg in row["segments"] if seg["split"] == split]
            if segments:
                outputs[split] = (root / split, segments)
    else:
        segments = [{**ref, "start": 0,
                     "end": int(projects.service.dataset(ref["dataset_id"]).episode(ref["episode_index"])["length"]) - 1}
                    for ref in snapshot["selection"]]
        outputs["archive"] = (root, segments)
    episodes, frames = 0, 0
    for split, (directory, segments) in outputs.items():
        count, n = write_dataset(projects, directory, segments, snapshot, request.name,
                                 split if request.mode == "training" else None, request.mode, progress)
        episodes += count
        frames += n
    atomic_json(root / "任务冻结.json", snapshot)
    pending = parent / ".dataset.pending.zip"
    try:
        with zipfile.ZipFile(pending, "w", compression=zipfile.ZIP_STORED, allowZip64=True) as bundle:
            for path in sorted(root.rglob("*")):
                if path.is_file():
                    bundle.write(path, Path("dataset") / path.relative_to(root))
        # Publication is under the same lock as project and annotation updates.
        with projects.lock(project_id):
            projects.check_snapshot(snapshot)
            if request.mode == "training":
                current = projects.report(project_id, request.report_id)
                if current != snapshot:
                    raise ConflictError("清理报告已变化，请重新清理")
            pending.replace(parent / "dataset.zip")
            result = {"id": export_id, "name": request.name, "format": "LeRobot v2.1", "mode": request.mode,
                      "episodes": episodes, "frames": frames, "directory": str(root),
                      "download_url": f"/api/lerobot-exports/{export_id}/download",
                      "split_directories": {k: str(v[0]) for k, v in outputs.items() if k in SPLITS}}
            atomic_json(parent / "完成.json", result)
    finally:
        pending.unlink(missing_ok=True)
    return result