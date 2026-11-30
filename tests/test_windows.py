import json
import pickle
from pathlib import Path

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from conftest import interval, payload

from datecollect.dataset import Dataset
from datecollect.schema import Annotation, WindowRequest
from datecollect.training import ReviewedWindowDataset
from datecollect.windows import episode_windows


def test_default_review_produces_no_windows(setup):
    _, _, service, key = setup
    assert service.window_plan(key, WindowRequest())[0]["count"] == 0
    with pytest.raises(ValueError, match="没有可导出"):
        service.export(key, WindowRequest())


def test_exclude_priority_exact_boundaries(setup):
    _, _, service, key = setup
    # n=120, h=10; blocked [40,49] eliminates starts31..49 inclusive.
    annotation = Annotation(**payload([interval(), interval(40, 49, "exclude", "bad")]))
    rows = episode_windows(service.dataset(key), 0, annotation, 10, 1)
    starts = [row["start"] for row in rows]
    assert starts == list(range(31)) + list(range(50, 111))
    assert all(row["end"] - row["start"] + 1 == 10 for row in rows)


@pytest.mark.parametrize("usage", ["exclude", "review"])
def test_filter_independent_of_overlay_order(setup, usage):
    _, _, service, key = setup
    marks = [interval(40, 49, usage, "block"), interval()]
    first = episode_windows(service.dataset(key), 0, Annotation(**payload(marks)), 50, 1)
    second = episode_windows(service.dataset(key), 0, Annotation(**payload(marks[::-1])), 50, 1)
    assert first == second
    assert [row["start"] for row in first] == list(range(50, 71))


def test_unlabelled_gap_not_stitched_and_failure_not_automatic_exclusion(setup):
    _, _, service, key = setup
    ann = Annotation(**payload([interval(0, 30, id="one", outcome="failure"),
                               interval(40, 90, id="two")]))
    rows = episode_windows(service.dataset(key), 0, ann, 20, 1)
    assert [row["start"] for row in rows] == list(range(12)) + list(range(40, 72))
    # A failure outcome doesn't override explicitly reviewed keep: recovery is possible.
    assert rows[0]["start"] == 0


def test_split_and_loader_exact_action_slice(setup):
    _, _, service, key = setup
    for episode, split in [(0, "train"), (1, "validation")]:
        service.save_annotation(key, episode, Annotation(**payload([interval(20, 100)], split=split)))
    exported = service.export(key, WindowRequest(horizon=50, stride=5))
    manifest = Path(exported["directory"]) / "训练窗口.json"
    train = ReviewedWindowDataset(manifest, "train")
    validation = ReviewedWindowDataset(manifest, "validation")
    assert len(train) == len(validation) == 7
    sample = train[0]
    np.testing.assert_array_equal(sample["action"][:, 0], np.arange(20, 70))
    assert sample["observation.state"].shape == (3,)
    assert sample["observation.images.head"].shape == (3, 24, 32)
    assert validation[0]["episode_index"] == 1
    assert pickle.loads(pickle.dumps(train))[0]["frame_index"] == 20
    doc = json.loads(manifest.read_text())
    doc["windows"][0]["start"] = 21
    manifest.write_text(json.dumps(doc))
    with pytest.raises(ValueError, match="不一致"):
        ReviewedWindowDataset(manifest)


def test_tampered_annotation_and_changed_source_rejected(setup):
    root, _, service, key = setup
    service.save_annotation(key, 0, Annotation(**payload()))
    exported = service.export(key, WindowRequest())
    manifest = Path(exported["directory"]) / "训练窗口.json"
    doc = json.loads(manifest.read_text())
    doc["annotations"]["0"]["intervals"][0]["end"] = 60
    manifest.write_text(json.dumps(doc))
    with pytest.raises(ValueError, match="校验失败"):
        ReviewedWindowDataset(manifest)
    (root / "meta/tasks.jsonl").write_text('{"task_index":0,"task":"changed"}')
    with pytest.raises(ValueError, match="原数据已变更"):
        ReviewedWindowDataset(manifest)


@pytest.mark.parametrize("kind", ["timestamp", "frame_index", "action"])
def test_invalid_source_continuity_or_actions_rejected(setup, kind):
    root, _, _, _ = setup
    path = root / "data/chunk-000/episode_000000.parquet"
    rows = pq.read_table(path).to_pylist()
    if kind == "action":
        rows[5][kind][0] = float("nan")
    else:
        rows[5][kind] = rows[4][kind]
    pq.write_table(pa.Table.from_pylist(rows), path)
    with pytest.raises(ValueError):
        Dataset(root).table(0)
