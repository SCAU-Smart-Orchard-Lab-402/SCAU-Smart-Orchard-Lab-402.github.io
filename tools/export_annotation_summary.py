"""从本机 datecollect 服务导出公开用的标注汇总（只含结果与阶段时长，不含路径、编号或地址）.

用法:
    python3 tools/export_annotation_summary.py --project <项目ID> --out tools/sources/annotations_333.json
"""

import argparse
import json
import urllib.request
from pathlib import Path

HIDDEN = {"idle", "other"}


def get(url: str):
    with urllib.request.urlopen(url, timeout=30) as response:
        return json.load(response)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--project", required=True)
    parser.add_argument("--server", default="http://127.0.0.1:8765")
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()

    base = f"{args.server}/api/projects/{args.project}"
    project = get(base)
    recordings = []
    for row in get(f"{base}/recordings"):
        doc = get(f"{base}/datasets/{row['dataset_id']}/episodes/{row['episode_index']}/annotations")
        lanes = {"left": [], "right": []}
        for item in sorted(doc["intervals"], key=lambda i: i["start"]):
            for arm in (("left", "right") if item.get("arm", "both") == "both" else (item["arm"],)):
                lanes[arm].append({"subtask": item["subtask_id"], "start": item["start"], "end": item["end"],
                                   "outcome": item["outcome"], "usage": item["usage"]})
        recordings.append({
            "name": row["name"].split("Tron2_")[-1].removesuffix("_0"),
            "frames": row["length"],
            "outcome": doc["outcome"],
            "reviewed": doc["reviewed"],
            "split": doc["split"],
            "lanes": lanes,
        })
    subtasks = [{"id": s["id"], "label": s["label"], "label_en": s.get("label_en", "")}
                for s in project["subtasks"] if s["id"] not in HIDDEN]
    args.out.write_text(json.dumps({"subtasks": subtasks, "recordings": recordings}, ensure_ascii=False, indent=1) + "\n")
    print(f"写入 {args.out}: {len(recordings)} 条录像, {len(subtasks)} 个子任务")


if __name__ == "__main__":
    main()
