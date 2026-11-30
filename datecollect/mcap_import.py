"""Verified TRON2 claw profile: ROS2 CompressedImage and named JointState channels.

Not a generic robot converter. All synchronization uses sensor header stamps;
states/commands are causal previous samples; camera images use nearest timestamps.
"""

import hashlib
import http.client
import ipaddress
import json
import shutil
import socket
import uuid
from bisect import bisect_left, bisect_right
from itertools import pairwise
from pathlib import Path
from urllib.parse import parse_qs, urljoin, urlsplit

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq
from mcap.reader import make_reader
from mcap_ros2.decoder import DecoderFactory
from PIL import Image

from .media import encode_video
from .schema import RegisterRequest
from .storage import atomic_json

CAMERAS = {
    "observation.images.cam_high": "/camera/top/color/image_raw/compressed",
    "observation.images.cam_left_wrist": "/camera/left/color/image_resized/compressed",
    "observation.images.cam_right_wrist": "/camera/right/color/image_resized/compressed",
}
ARM_NAMES = [f"{name}_{side}_Joint" for side in ("L", "R")
             for name in ("abad", "hip", "yaw", "knee", "wrist_yaw", "wrist_pitch", "wrist_roll")]
HEAD_NAMES = ["head_pitch_Joint", "head_yaw_Joint"]
NAMES = ARM_NAMES[:7] + ["left_gripper"] + ARM_NAMES[7:] + ["right_gripper"] + HEAD_NAMES
JOINT_TOPICS = ("/joint_states", "/joint_command", "/gripper_state", "/gripper_command")


def public_addresses(host: str, port: int):
    addresses = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    if not addresses or any(not ipaddress.ip_address(item[4][0]).is_global for item in addresses):
        raise ValueError("云端下载仅允许公网HTTPS地址；内网文件请先下载后使用本地路径")
    return addresses


def download(source: str, destination: Path, progress, max_bytes=20 * 1024**3):
    """Pin validated public address, preserve TLS hostname, validate each redirect."""
    parsed = urlsplit(source)
    if parsed.path == "/studio":
        source = parse_qs(parsed.query).get("ds.url", [source])[0]
    for _ in range(4):
        parsed = urlsplit(source)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
            raise ValueError("请输入MCAP的HTTPS下载直链，不是登录页地址")
        port = parsed.port or 443
        addresses = public_addresses(parsed.hostname, port)
        address = addresses[0]
        connection = http.client.HTTPSConnection(parsed.hostname, port, timeout=60)
        def connect(_address, timeout=60, source_address=None, address=address):
            sock = socket.socket(address[0], address[1], address[2])
            sock.settimeout(timeout)
            try:
                sock.connect(address[4])
                return sock
            except Exception:
                sock.close()
                raise
        connection._create_connection = connect
        try:
            path = parsed.path or "/"
            if parsed.query:
                path += "?" + parsed.query
            connection.request("GET", path, headers={"User-Agent": "datecollect/0.2"})
            response = connection.getresponse()
            if response.status in (301, 302, 303, 307, 308):
                source = urljoin(source, response.getheader("Location", ""))
                continue
            if response.status != 200:
                raise ValueError(f"下载失败，HTTP {response.status}；请重新获取有效直链")
            size = int(response.getheader("Content-Length", "0"))
            if size > max_bytes:
                raise ValueError("单个MCAP超过20GB导入限制")
            count = 0
            with destination.open("wb") as stream:
                while block := response.read(1024 * 1024):
                    count += len(block)
                    if count > max_bytes:
                        raise ValueError("单个MCAP超过20GB导入限制")
                    stream.write(block)
                    progress(min(20, 20 * count / size) if size else 5, f"下载MCAP：{count // 1024**2} MB")
            if size and count != size:
                raise ValueError("下载不完整，请重试")
            return
        finally:
            connection.close()
    raise ValueError("下载重定向过多")


def stamp_ns(message):
    stamp = message.header.stamp
    value = int(stamp.sec) * 1_000_000_000 + int(stamp.nanosec)
    if value <= 0:
        raise ValueError("消息缺少有效header时间戳，拒绝混用不同时间源")
    return value


def nearest_index(times, target):
    i = bisect_left(times, target)
    candidates = [j for j in (i - 1, i) if 0 <= j < len(times)]
    return min(candidates, key=lambda j: abs(times[j] - target))


def convert_mcap(path: Path, output: Path, prompt: str, progress, fps=30):
    if not prompt.strip():
        raise ValueError("请填写整条任务描述，例如 pick the lichi")
    with path.open("rb") as stream:
        if stream.read(8) != b"\x89MCAP0\r\n":
            raise ValueError("不是MCAP文件；请提供实际下载直链")
        stream.seek(-8, 2)
        if stream.read(8) != b"\x89MCAP0\r\n":
            raise ValueError("MCAP文件尚未下载完成或已损坏")
    topics = {*CAMERAS.values(), *JOINT_TOPICS}
    events = {topic: [] for topic in topics}
    source_hash = hashlib.sha256()
    with path.open("rb") as stream:
        while block := stream.read(8 * 1024**2):
            source_hash.update(block)
    factory = DecoderFactory()
    scratch = output / "原始帧临时缓存"
    scratch.mkdir(parents=True)
    with path.open("rb") as stream:
        reader = make_reader(stream)
        summary = reader.get_summary()
        if summary:
            missing = topics - {c.topic for c in summary.channels.values()}
            if missing:
                raise ValueError("不匹配TRON2夹爪18D配置，缺少话题：" + ", ".join(sorted(missing)))
        for i, (schema, channel, message) in enumerate(reader.iter_messages(topics=sorted(topics))):
            if schema is None or channel.message_encoding != "cdr":
                raise ValueError("当前MCAP配置只支持ROS2 CDR消息")
            decoder = factory.decoder_for(channel.message_encoding, schema)
            if decoder is None:
                raise ValueError("MCAP消息schema无法解码")
            item = decoder(message.data)
            timestamp = stamp_ns(item)
            topic = channel.topic
            if topic in CAMERAS.values():
                if not schema.name.endswith("/CompressedImage"):
                    raise ValueError("相机不是CompressedImage，需增加对应解码配置")
                image_path = scratch / f"{i}.jpg"
                image_path.write_bytes(bytes(item.data))
                events[topic].append((timestamp, image_path))
            else:
                if not schema.name.endswith("/JointState") or len(item.name) != len(item.position):
                    raise ValueError("关节消息name/position不一致")
                if len(set(item.name)) != len(item.name):
                    raise ValueError("关节消息包含重复名称")
                events[topic].append((timestamp, dict(zip(item.name, item.position, strict=True))))
            if i % 1000 == 0:
                progress(25, f"读取MCAP消息：{i}")
    for topic, values in events.items():
        values.sort(key=lambda pair: pair[0])
        if not values:
            raise ValueError(f"话题没有数据：{topic}")
        if any(a[0] >= b[0] for a, b in pairwise(values)):
            raise ValueError(f"话题header时间重复/倒退：{topic}")
    start = max(values[0][0] for values in events.values())
    end = min(values[-1][0] for values in events.values())
    length = int((end - start) * fps // 1_000_000_000) + 1
    if length < 2:
        raise ValueError("相机/关节时间范围没有足够公共区间")
    grid = [start + round(i * 1_000_000_000 / fps) for i in range(length)]
    times = {topic: [x[0] for x in values] for topic, values in events.items()}
    rows = []
    max_age = {topic: 0 for topic in topics}
    for frame, target in enumerate(grid):
        joints = {}
        for topic in JOINT_TOPICS:
            index = bisect_right(times[topic], target) - 1
            age = target - times[topic][index]
            if index < 0 or age > 100_000_000:
                raise ValueError(f"关节消息间隙超过100ms：{topic}，帧{frame}；不补造动作")
            max_age[topic] = max(max_age[topic], age)
            joints[topic] = events[topic][index][1]
        def vector(arm_topic, gripper_topic, joints=joints):
            arm, grip = joints[arm_topic], joints[gripper_topic]
            if set(arm) != set(ARM_NAMES + HEAD_NAMES) or set(grip) != {"left_gripper", "right_gripper"}:
                raise ValueError("关节名称不匹配TRON2夹爪18D配置，拒绝按数组位置猜测")
            if not all(0 <= grip[key] <= 100 for key in grip):
                raise ValueError("夹爪值超出TRON2百分比0–100范围")
            combined = {**arm, **{key: value / 100 for key, value in grip.items()}}
            value = [float(combined[name]) for name in NAMES]
            if not np.isfinite(value).all():
                raise ValueError("关节值包含NaN/Inf")
            return value
        rows.append({"observation.state": vector("/joint_states", "/gripper_state"),
                     "action": vector("/joint_command", "/gripper_command"),
                     "timestamp": frame / fps, "frame_index": frame, "episode_index": 0,
                     "index": frame, "task_index": 0})
    features = {key: {"dtype": "float32", "shape": [18], "names": NAMES}
                for key in ("observation.state", "action")}
    for key in ("timestamp", "frame_index", "episode_index", "index", "task_index"):
        features[key] = {"dtype": "float32" if key == "timestamp" else "int64", "shape": [1], "names": None}
    for number, (camera, topic) in enumerate(CAMERAS.items()):
        selected = []
        for target in grid:
            index = nearest_index(times[topic], target)
            skew = abs(times[topic][index] - target)
            if skew > 50_000_000:
                raise ValueError(f"相机时间偏差超过50ms：{topic}；不跳过缺帧来拼接录像")
            max_age[topic] = max(max_age[topic], skew)
            selected.append(index)
        def frames(selected=selected, topic=topic):
            for index in selected:
                with Image.open(events[topic][index][1]) as image:
                    yield image.convert("RGB")
        video = output / f"videos/chunk-000/{camera}/episode_000000.mp4"
        video_info = encode_video(video, frames(), fps,
                                  lambda n, number=number: progress(30 + 60 * (number + n / length) / 3, "生成同步相机视频") if n % 30 == 0 else None)
        features[camera] = {"dtype": "video", "shape": video_info["shape"],
                            "names": ["height", "width", "channels"],
                            "info": {"video.fps": fps, "video.codec": "h264", "video.pix_fmt": "yuv420p",
                                     "video.is_depth_map": False, "has_audio": False}}
    table = pa.Table.from_pylist(rows)
    for key in ("observation.state", "action"):
        table = table.set_column(table.schema.get_field_index(key), key,
                                pa.array([r[key] for r in rows], type=pa.list_(pa.float32(), 18)))
    table = table.set_column(table.schema.get_field_index("timestamp"), "timestamp",
                            pa.array([r["timestamp"] for r in rows], type=pa.float32()))
    (output / "data/chunk-000").mkdir(parents=True)
    pq.write_table(table, output / "data/chunk-000/episode_000000.parquet")
    atomic_json(output / "meta/info.json", {
        "codebase_version": "v2.1", "robot_type": "tron2_v4_claw_v0", "fps": fps,
        "total_episodes": 1, "total_frames": length, "total_tasks": 1, "total_videos": 3,
        "total_chunks": 1, "chunks_size": 1000, "splits": {"train": "0:1"},
        "data_path": "data/chunk-{episode_chunk:03d}/episode_{episode_index:06d}.parquet",
        "video_path": "videos/chunk-{episode_chunk:03d}/{video_key}/episode_{episode_index:06d}.mp4",
        "features": features,
    })
    (output / "meta/episodes.jsonl").write_text(json.dumps({"episode_index": 0, "tasks": [prompt.strip()], "length": length}, ensure_ascii=False) + "\n", encoding="utf-8")
    (output / "meta/tasks.jsonl").write_text(json.dumps({"task_index": 0, "task": prompt.strip()}, ensure_ascii=False) + "\n", encoding="utf-8")
    atomic_json(output / "meta/datecollect_source.json", {
        "profile": "tron2-claw-18d-v1", "source_sha256": source_hash.hexdigest(),
        "time_source": "ROS2 header.stamp", "start_ns": start, "end_ns": grid[-1],
        "joint_sampling": "previous (causal), max age 100ms", "camera_sampling": "nearest, max skew 50ms",
        "gripper_scale": 0.01, "fps": fps, "length": length, "maximum_skew_ns": max_age,
        "warning": "仅取全部话题公共时间范围；不等同平台导出时间基准，不能复用平台帧号标注。",
    })
    for image_path in scratch.iterdir():
        image_path.unlink()
    scratch.rmdir()
    return length


def import_recording(service, source: str, name: str, prompt: str, progress):
    batch = service.storage / "导入录像" / uuid.uuid4().hex
    batch.mkdir(parents=True)
    try:
        if source.startswith(("https://", "http://")):
            path = batch / "原始录像.mcap"
            download(source, path, progress)
        else:
            path = Path(source).expanduser().resolve()
            if not path.is_file() or path.suffix.lower() != ".mcap":
                raise ValueError(f"找不到本地MCAP文件：{path}；请填写服务所在机器上的绝对路径，或云端HTTPS下载直链")
        output = batch / "同步数据"
        convert_mcap(path, output, prompt, progress)
        record = service.register(RegisterRequest(path=str(output), name=name.strip() or path.stem))
    except BaseException:
        # A failed batch is never registered; drop its partial frames instead of leaking hundreds of MB.
        shutil.rmtree(batch, ignore_errors=True)
        raise
    return {"dataset_id": record["id"], "episode_index": 0}
