"""生成网站数据看板用的公开快照 data/lab-stats.json.

只写汇总信息: 条数、时长、帧率、审核进度、训练摘要. 不写文件路径、下载链接、平台编号或机器人地址.

用法:
    python3 tools/build_lab_stats.py \
        --mcap-report /path/to/mcap_report.json \
        --training-runs tools/sources/training_runs.json \
        --task-name "荔枝采摘 · 标注任务 #333" \
        --out data/lab-stats.json
"""

import argparse
import json
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

CST = timezone(timedelta(hours=8))
CAMERAS = {
    "/camera/top/color/image_raw/compressed": "head",
    "/camera/left/color/image_resized/compressed": "left_wrist",
    "/camera/right/color/image_resized/compressed": "right_wrist",
}
SUBTASKS = [
    {"id": "approach", "label": "接近"},
    {"id": "grasp", "label": "抓取"},
    {"id": "detach", "label": "摘取"},
    {"id": "transfer", "label": "搬运"},
    {"id": "place", "label": "放置"},
    {"id": "recovery", "label": "调整恢复"},
]


def episode(row: dict) -> dict:
    cams = {name: row["topics"].get(topic, {}).get("hz", 0) for topic, name in CAMERAS.items()} if row.get("topics") else {}
    return {
        "name": row["name"].removesuffix("_0").removeprefix("Tron2_"),
        "recorded_at": row.get("recorded_at"),
        "duration_s": row.get("duration_s"),
        "size_mb": round(row["size_bytes"] / 1e6, 1),
        "camera_hz": cams,
        "verified": row["ok"],
        "outcome": None,
        "segments": [],
    }


def hourly(episodes: list[dict]) -> list[dict]:
    buckets: dict[str, dict] = {}
    for ep in episodes:
        if not ep["recorded_at"]:
            continue
        hour = datetime.fromisoformat(ep["recorded_at"]).astimezone(CST).strftime("%Y-%m-%dT%H:00")
        bucket = buckets.setdefault(hour, {"hour": hour, "count": 0, "duration_s": 0.0})
        bucket["count"] += 1
        bucket["duration_s"] += ep["duration_s"] or 0.0
    return [{**b, "duration_s": round(b["duration_s"], 1)} for _, b in sorted(buckets.items())]


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--mcap-report", type=Path, required=True)
    parser.add_argument("--training-runs", type=Path)
    parser.add_argument("--task-name", required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()

    report = json.loads(args.mcap_report.read_text())
    episodes = sorted((episode(r) for r in report["recordings"]), key=lambda e: e["recorded_at"] or "")
    verified = [e for e in episodes if e["verified"]]
    reviewed = [e for e in episodes if e["outcome"] is not None]
    trainable = [e for e in episodes if e["segments"]]
    durations = [e["duration_s"] for e in episodes if e["duration_s"]]

    runs = json.loads(args.training_runs.read_text()) if args.training_runs else {"runs": []}
    run_status = Counter(r["status"] for r in runs["runs"])

    snapshot = {
        "schema": "lab402-stats-v1",
        "generated_at": datetime.now(CST).isoformat(timespec="seconds"),
        "task": {"name": args.task_name, "robot": "TRON2", "policy": "π0.5"},
        "totals": {
            "recordings": len(episodes),
            "verified": len(verified),
            "reviewed": len(reviewed),
            "trainable": len(trainable),
            "duration_s": round(sum(durations), 1),
            "size_gb": round(sum(e["size_mb"] for e in episodes) / 1e3, 1),
            "duration_min_s": round(min(durations), 1) if durations else None,
            "duration_max_s": round(max(durations), 1) if durations else None,
            "cameras": 3,
        },
        "pipeline": [
            {"key": "collected", "label": "遥操作采集", "en": "COLLECTED", "value": len(episodes)},
            {"key": "verified", "label": "完整性校验", "en": "VERIFIED", "value": len(verified)},
            {"key": "reviewed", "label": "人工标注审核", "en": "REVIEWED", "value": len(reviewed)},
            {"key": "trainable", "label": "可训练片段", "en": "TRAINABLE", "value": len(trainable)},
            {"key": "trained", "label": "策略训练", "en": "TRAINED", "value": 0},
            {"key": "deployed", "label": "真机评测", "en": "EVALUATED", "value": 0},
        ],
        "subtasks": SUBTASKS,
        "episodes": episodes,
        "timeline": hourly(episodes),
        "training": {
            "note": runs.get("note"),
            "summary": {"total": len(runs["runs"]), **run_status},
            "runs": runs["runs"],
        },
        "evaluation": [],
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(snapshot, ensure_ascii=False, indent=1) + "\n")
    print(f"写入 {args.out}: {len(episodes)} 条录像, 校验通过 {len(verified)}, 训练记录 {len(runs['runs'])}")


if __name__ == "__main__":
    main()
