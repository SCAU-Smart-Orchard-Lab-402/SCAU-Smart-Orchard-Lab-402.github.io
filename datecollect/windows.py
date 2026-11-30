"""Fail-closed, inclusive interval selection shared by export and training reader."""

import numpy as np

from .dataset import Dataset, scalar
from .schema import Annotation


def episode_windows(dataset: Dataset, episode: int, annotation: Annotation,
                    horizon: int, stride: int) -> list[dict]:
    n = int(dataset.episode(episode)["length"])
    annotation.check_length(n)
    if annotation.split == "review":
        return []
    table = dataset.table(episode)  # Validate source continuity before sampling.
    allowed = np.zeros(n, dtype=bool)
    blocked = np.zeros(n, dtype=bool)
    for item in annotation.intervals:
        mask = allowed if item.usage == "keep" else blocked
        mask[item.start:item.end + 1] = True
    allowed &= ~blocked  # Explicit review/exclude takes precedence over any keep overlay.
    bad_prefix = np.concatenate(([0], np.cumsum(~allowed)))
    tasks = [int(scalar(x)) for x in table["task_index"].to_pylist()]
    indices = [int(scalar(x)) for x in table["index"].to_pylist()]
    rows = []
    for start in range(0, max(0, n - horizon + 1), stride):
        stop = start + horizon
        if bad_prefix[stop] != bad_prefix[start] or len(set(tasks[start:stop])) != 1:
            continue
        prompt = annotation.prompt_override.strip() or dataset.tasks[tasks[start]]
        if not prompt.strip():
            raise ValueError("有效训练窗口缺少任务文本")
        rows.append({"episode_index": episode, "start": start, "end": stop - 1,
                     "global_index": indices[start], "task_index": tasks[start],
                     "split": annotation.split, "prompt": prompt})
    return rows
