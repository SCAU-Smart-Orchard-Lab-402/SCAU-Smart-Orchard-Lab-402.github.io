"""Prepare H.264/CFR previews once; browser serves cached MP4 with HTTP Range."""

import os
import uuid
from fractions import Fraction
from pathlib import Path

import av
import numpy as np

from .dataset import Dataset, scalar
from .storage import atomic_json, load_json, locked


def images(dataset: Dataset, episode: int, camera: str):
    """Sequential decode, matched to the same nearest timestamp rule as frame inspection."""
    table = dataset.table(episode)
    if dataset.info["features"][camera]["dtype"] == "image":
        for index in range(table.num_rows):
            yield dataset.image(episode, index, camera)
        return
    meta = dataset.episode(episode)
    values, offset = {}, 0.0
    if dataset.v3:
        prefix = f"videos/{camera}"
        values = {"chunk_index": int(meta[f"{prefix}/chunk_index"]),
                  "file_index": int(meta[f"{prefix}/file_index"])}
        offset = float(meta[f"{prefix}/from_timestamp"])
    path = dataset.format_path(dataset.info["video_path"], episode, video_key=camera, **values)
    with av.open(str(path)) as container:
        stream = container.streams.video[0]
        stream.thread_count = 2
        decoded = (frame for frame in container.decode(stream) if frame.time is not None)
        after = next(decoded, None)
        before = None
        first = float(scalar(table["timestamp"][0].as_py()))
        for index in range(table.num_rows):
            target = offset + float(scalar(table["timestamp"][index].as_py())) - first
            while after is not None and float(after.time) < target:
                before, after = after, next(decoded, None)
            candidates = [frame for frame in (before, after) if frame is not None]
            if not candidates:
                raise ValueError("视频为空或缺少目标帧")
            best = min(candidates, key=lambda frame: abs(float(frame.time) - target))
            if abs(float(best.time) - target) > 0.55 / dataset.fps:
                raise ValueError(f"视频时间与帧表不匹配，episode={episode}, frame={index}")
            yield best.to_image().convert("RGB")


def encode_video(path: Path, frames, fps: float, on_frame=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{uuid.uuid4().hex}.mp4")
    count, shape = 0, None
    try:
        with av.open(str(temporary), "w", options={"movflags": "+faststart"}) as container:
            stream = None
            for image in frames:
                rgb = np.asarray(image.convert("RGB"))
                if stream is None:
                    shape = list(rgb.shape)
                    if rgb.shape[0] % 2 or rgb.shape[1] % 2:
                        raise ValueError("H264预览要求偶数图像宽高；请检查相机配置")
                    stream = container.add_stream("libx264", rate=Fraction(str(fps)))
                    stream.width, stream.height = rgb.shape[1], rgb.shape[0]
                    stream.pix_fmt = "yuv420p"
                    stream.options = {"preset": "veryfast", "crf": "18", "g": str(round(fps)), "bf": "0"}
                    stream.thread_count = 2
                if list(rgb.shape) != shape:
                    raise ValueError("同一路视频分辨率中途变化")
                frame = av.VideoFrame.from_ndarray(rgb, format="rgb24")
                frame.pts = count
                frame.time_base = 1 / Fraction(str(fps))
                for packet in stream.encode(frame):
                    container.mux(packet)
                count += 1
                if on_frame:
                    on_frame(count)
            if stream is None:
                raise ValueError("无法生成空视频")
            for packet in stream.encode():
                container.mux(packet)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
    return {"frames": count, "shape": shape}


def prepare_preview(service, dataset_id: str, episode: int, progress):
    dataset = service.dataset(dataset_id, fresh=True)
    length = int(dataset.episode(episode)["length"])
    folder = service.storage / "播放缓存" / dataset_id / dataset.signature / str(episode)
    with locked(folder / ".lock"):
        index = folder / "index.json"
        if index.exists():
            return load_json(index)
        cameras = []
        for i, camera in enumerate(dataset.cameras):
            dest = folder / f"{i}.mp4"
            def report(n, i=i):
                if n % 15 == 0 or n == length:
                    progress(100 * (i + n / length) / len(dataset.cameras), "生成流畅播放缓存（首次需要等待）")
            info = encode_video(dest, images(dataset, episode, camera), dataset.fps, report)
            if info["frames"] != length:
                raise ValueError("播放缓存帧数不匹配")
            cameras.append({"key": camera, "shape": info["shape"],
                            "url": f"/api/media/{dataset_id}/{dataset.signature}/{episode}/{i}"})
        result = {"fps": dataset.fps, "length": length, "duration": length / dataset.fps,
                  "cameras": cameras}
        atomic_json(index, result)
        return result
