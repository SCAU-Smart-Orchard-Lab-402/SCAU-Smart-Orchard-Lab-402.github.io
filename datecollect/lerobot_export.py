"""Batch complete recordings into LeRobot v2.1, with lossless annotation sidecars.

Selection means selected recordings, NOT a whitelist of training windows. Failed
and unlabelled frames are retained. Consumers must explicitly apply review policy.
"""

import json
import shutil
import uuid
import zipfile
from copy import deepcopy
from pathlib import Path

import av
import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq

from .dataset import Dataset, scalar
from .media import prepare_preview
from .storage import atomic_json, locked


def write_jsonl(path: Path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as stream:
        for row in rows:
            stream.write(json.dumps(row, ensure_ascii=False, allow_nan=False) + "\n")


def array_stats(values):
    array = np.asarray(values, dtype=np.float64)
    if array.ndim == 1:
        array = array[:, None]
    return {"min": array.min(axis=0).tolist(), "max": array.max(axis=0).tolist(),
            "mean": array.mean(axis=0).tolist(), "std": array.std(axis=0).tolist(),
            "count": [len(array)]}


def video_stats(path):
    total = np.zeros(3, dtype=np.float64)
    square = total.copy()
    low, high = np.ones(3), np.zeros(3)
    pixels, frames = 0, 0
    with av.open(str(path)) as container:
        for frame in container.decode(video=0):
            array = frame.to_ndarray(format="rgb24").astype(np.float64).reshape(-1, 3) / 255
            total += array.sum(axis=0)
            square += np.square(array).sum(axis=0)
            low, high = np.minimum(low, array.min(axis=0)), np.maximum(high, array.max(axis=0))
            pixels += len(array)
            frames += 1
    if not frames:
        raise ValueError("导出的视频没有有效帧")
    mean = total / pixels
    shape = lambda x: np.asarray(x).reshape(3, 1, 1).tolist()
    return {"min": shape(low), "max": shape(high), "mean": shape(mean),
            "std": shape(np.sqrt(np.maximum(square / pixels - mean**2, 0))), "count": [frames]}


def combine_stats(all_stats):
    combined = {}
    for key in all_stats[0]:
        parts = [row[key] for row in all_stats]
        counts = np.asarray([x["count"][0] for x in parts], dtype=float)
        weights = counts / counts.sum()
        mean = sum(w * np.asarray(x["mean"]) for w, x in zip(weights, parts, strict=True))
        variance = sum(w * (np.asarray(x["std"])**2 + (np.asarray(x["mean"]) - mean)**2)
                       for w, x in zip(weights, parts, strict=True))
        combined[key] = {"min": np.minimum.reduce([x["min"] for x in parts]).tolist(),
                         "max": np.maximum.reduce([x["max"] for x in parts]).tolist(),
                         "mean": mean.tolist(), "std": np.sqrt(variance).tolist(),
                         "count": [int(counts.sum())]}
    return combined


def export_lerobot(service, name: str, recordings: list, progress):
    if not recordings:
        raise ValueError("请至少勾选一条已标注录像")
    identities = [(x.dataset_id, x.episode_index) for x in recordings]
    if len(set(identities)) != len(identities):
        raise ValueError("同一录像不能重复勾选")
    frozen, contract = [], None
    for key, episode in identities:
        source = service.dataset(key, fresh=True)
        with locked(service.storage / "标注" / key / ".lock"):
            doc = service.load_annotation(key, episode)
        if not doc["intervals"]:
            raise ValueError("所选录像还没有标注，请先标注并保存后再生成")
        current = {"fps": source.fps, "robot_type": source.info.get("robot_type", "unknown"),
                   "cameras": source.cameras,
                   "features": {k: source.info["features"][k] for k in ("observation.state", "action")},
                   "shapes": {k: source.info["features"][k]["shape"] for k in source.cameras}}
        if contract is not None and current != contract:
            raise ValueError("所选录像的机器人、关节布局、相机、分辨率或帧率不同，不能直接合并")
        contract = current
        frozen.append((key, episode, source, deepcopy(doc)))
    export_id = uuid.uuid4().hex
    parent = service.storage / "LeRobot导出" / export_id
    root = parent / "dataset"
    root.mkdir(parents=True)
    episodes, tasks, labels, annotations, stats = [], [], [], [], []
    global_index = 0
    features = {k: deepcopy(contract["features"][k]) for k in ("observation.state", "action")}
    for feature in features.values():
        feature["dtype"] = "float32"  # Match the exported Parquet arrays, not the source dtype.
        feature.setdefault("names", None)
    for key in ("timestamp", "frame_index", "episode_index", "index", "task_index", "subtask_index"):
        features[key] = {"dtype": "float32" if key == "timestamp" else "int64", "shape": [1], "names": None}
    for out_ep, (key, source_ep, source, annotation) in enumerate(frozen):
        progress(5 + 70 * out_ep / len(frozen), f"导出录像 {out_ep + 1}/{len(frozen)}")
        table = source.table(source_ep)
        n = table.num_rows
        preview = prepare_preview(service, key, source_ep,
                                  lambda value, message, out_ep=out_ep: progress(5 + 65 * (out_ep + value / 100) / len(frozen), message))
        if service.dataset(key, fresh=True).signature != source.signature:
            raise ValueError("导出过程中原始数据发生变化，请停止修改源数据后重试")
        output_tasks = []
        for value in table["task_index"].to_pylist():
            prompt = annotation["prompt_override"].strip() or source.tasks[int(scalar(value))]
            if prompt not in tasks:
                tasks.append(prompt)
            output_tasks.append(tasks.index(prompt))
        subtasks = np.full(n, -1, dtype=np.int64)
        overlap = np.zeros(n, dtype=np.int64)
        for item in annotation["intervals"]:
            if item["label"] not in labels:
                labels.append(item["label"])
            begin, end = item["start"], item["end"] + 1
            subtasks[begin:end] = labels.index(item["label"])
            overlap[begin:end] += 1
        subtasks[overlap != 1] = -1  # Preserve overlapping labels in sidecar, never arbitrarily pick one.
        values = {
            "observation.state": np.asarray(table["observation.state"].to_pylist(), dtype=np.float32),
            "action": np.asarray(table["action"].to_pylist(), dtype=np.float32),
            "timestamp": np.arange(n, dtype=np.float32) / source.fps,
            "frame_index": np.arange(n, dtype=np.int64), "episode_index": np.full(n, out_ep, dtype=np.int64),
            "index": np.arange(global_index, global_index + n, dtype=np.int64),
            "task_index": np.asarray(output_tasks, dtype=np.int64), "subtask_index": subtasks,
        }
        columns = {}
        for column, value in values.items():
            if value.ndim == 2:
                columns[column] = pa.array(value.tolist(), type=pa.list_(pa.float32(), value.shape[1]))
            else:
                columns[column] = pa.array(value)
        folder = root / f"data/chunk-{out_ep // 1000:03d}"
        folder.mkdir(parents=True, exist_ok=True)
        pq.write_table(pa.table(columns), folder / f"episode_{out_ep:06d}.parquet")
        ep_stats = {column: array_stats(value) for column, value in values.items()}
        for index, camera in enumerate(preview["cameras"]):
            camera_key = camera["key"]
            src = service.storage / "播放缓存" / key / source.signature / str(source_ep) / f"{index}.mp4"
            dest = root / f"videos/chunk-{out_ep // 1000:03d}/{camera_key}/episode_{out_ep:06d}.mp4"
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, dest)
            ep_stats[camera_key] = video_stats(dest)
            if ep_stats[camera_key]["count"] != [n]:
                raise ValueError("导出视频与动作帧数不一致")
            features[camera_key] = {"dtype": "video", "shape": camera["shape"],
                "names": ["height", "width", "channels"],
                "info": {"video.fps": source.fps, "video.codec": "h264", "video.pix_fmt": "yuv420p",
                         "video.is_depth_map": False, "has_audio": False}}
        stats.append(ep_stats)
        episodes.append({"episode_index": out_ep, "tasks": list(dict.fromkeys(tasks[i] for i in output_tasks)), "length": n})
        annotations.append({"episode_index": out_ep, "source_dataset_id": key,
                            "source_episode_index": source_ep, "source_signature": source.signature,
                            "annotation": annotation})
        global_index += n
    write_jsonl(root / "meta/episodes.jsonl", episodes)
    write_jsonl(root / "meta/tasks.jsonl", [{"task_index": i, "task": task} for i, task in enumerate(tasks)])
    write_jsonl(root / "meta/subtasks.jsonl", [{"subtask_index": i, "subtask": label} for i, label in enumerate(labels)])
    write_jsonl(root / "meta/episodes_stats.jsonl", [{"episode_index": i, "stats": row} for i, row in enumerate(stats)])
    atomic_json(root / "meta/stats.json", combine_stats(stats))
    atomic_json(root / "meta/info.json", {
        "codebase_version": "v2.1", "robot_type": contract["robot_type"], "fps": contract["fps"],
        "total_episodes": len(episodes), "total_frames": global_index, "total_tasks": len(tasks),
        "total_videos": len(episodes) * len(contract["cameras"]), "total_chunks": (len(episodes) + 999) // 1000,
        "chunks_size": 1000, "splits": {"train": f"0:{len(episodes)}"}, "features": features,
        "data_path": "data/chunk-{episode_chunk:03d}/episode_{episode_index:06d}.parquet",
        "video_path": "videos/chunk-{episode_chunk:03d}/{video_key}/episode_{episode_index:06d}.mp4",
    })
    atomic_json(root / "meta/datecollect_annotations.json", {
        "format": "datecollect-lerobot-annotations-v1", "name": name,
        "policy": "完整录像导出，保留失败和未标注帧；不代表训练筛选通过。",
        "subtask_policy": "仅单一区间覆盖帧提供subtask_index；重叠/无标注=-1，完整多标签见episodes。",
        "episodes": annotations,
    })
    # The same reader must accept the newly generated dataset and each complete frame table.
    verification = Dataset(root)
    for episode in verification.episodes:
        verification.table(episode)
    progress(90, "核对完成，打包LeRobot文件")
    archive = parent / "dataset.zip"
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_STORED, allowZip64=True) as bundle:
        for path in sorted(root.rglob("*")):
            if path.is_file():
                bundle.write(path, Path("dataset") / path.relative_to(root))
    result = {"id": export_id, "name": name, "format": "LeRobot v2.1", "episodes": len(episodes),
              "frames": global_index, "directory": str(root), "download_url": f"/api/lerobot-exports/{export_id}/download"}
    atomic_json(parent / "完成.json", result)
    return result
