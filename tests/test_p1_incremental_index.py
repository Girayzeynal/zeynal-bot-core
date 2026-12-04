import errno
import json
import os
from pathlib import Path

import pytest

from hybrid_engine.paired_incremental_index import ProtocolIndex, digest, select_window, window_summary


def make_paths(tmp_path):
    root = tmp_path / "archive"
    folder = root / "protocol-1"
    folder.mkdir(parents=True)
    return root, folder, tmp_path / "derived"


def test_persistent_reuse_changes_new_and_pin(tmp_path):
    root, folder, derived = make_paths(tmp_path)
    path = folder / "forecast.json"
    path.write_text('{"x":1}')
    calls = []

    def validate(raw):
        calls.append(raw)
        value = json.loads(raw)
        return digest(value), value

    def read(index, p=path, expected=None):
        return index.read(p, purpose="payload", maximum=4096, expected=expected, validate=validate)

    first = ProtocolIndex(derived, root, folder, "validator")
    assert read(first) == {"x": 1}
    first.save()
    second = ProtocolIndex(derived, root, folder, "validator")
    assert read(second) == {"x": 1}
    assert len(calls) == 1 and second.stats["hits"] == 1
    path.write_text('{"x":2}')
    assert read(second) == {"x": 2}
    assert second.stats["changed"] == 1
    other = folder / "new.json"
    other.write_text('{"x":3}')
    assert read(second, other) == {"x": 3}
    assert second.stats["new"] == 1
    assert read(second, expected="new-pin") == {"x": 2}
    assert len(calls) == 4
    second.save()
    third = ProtocolIndex(derived, root, folder, "changed-validator")
    assert third.stats["invalidated"] == 1
    assert read(third) == {"x": 2}
    assert len(calls) == 5


def test_proof_only_inaccessible_and_atomic_replace(tmp_path, monkeypatch):
    root, folder, derived = make_paths(tmp_path)
    path = folder / "asset.json"
    path.write_text('{"x":1}')
    index = ProtocolIndex(derived, root, folder, "v")
    calls = []

    def validate(raw):
        calls.append(raw)
        value = json.loads(raw)
        return digest(value), value

    def proof(cache):
        return cache.read(path, purpose="proof", maximum=4096, expected=None, validate=validate, retain=False)

    assert proof(index) is None
    index.save()
    original = index.path.read_bytes()
    next_index = ProtocolIndex(derived, root, folder, "v")
    assert proof(next_index) is None and len(calls) == 1
    open_file = type(path).open

    def blocked(self, *args, **kwargs):
        if self == path:
            raise PermissionError(errno.EPERM, "blocked")
        return open_file(self, *args, **kwargs)

    monkeypatch.setattr(type(path), "open", blocked)
    with pytest.raises(PermissionError):
        proof(next_index)
    assert next_index.stats["inaccessible"] == 1
    assert path.exists()
    monkeypatch.setattr(type(path), "open", open_file)

    def failed_replace(*args):
        raise OSError(errno.EIO, "replace failed")

    monkeypatch.setattr(os, "replace", failed_replace)
    with pytest.raises(OSError):
        next_index.save()
    assert index.path.read_bytes() == original
    assert list(derived.glob("*.tmp")) == []
    assert path.read_text() == '{"x":1}'


def test_rolling_100_distinct_and_separate():
    labels = {}
    for i in range(150):
        row = dict(league="NBA", season="2026/27", fixture_id=str(i),
                   fixture_start_utc=i+1, label_available_utc=i+2)
        labels[("NBA","2026/27",str(i),"sha")] = row
    window = select_window(labels, 200)
    assert len(window) == 100
    assert ("NBA","2026/27","49") not in window
    assert ("NBA","2026/27","50") in window
    rows = [(row,row) for row in labels.values()]
    summary = window_summary(window, [({}, {"a": rows}), ({}, {"b": rows})],
                             scanned=2, total=3, state="PENDING", limit_reasons=["REPORT_SCAN_LIMIT"])
    assert summary["eligible_fixtures"] == summary["matched_unique_fixtures"] == 100
    assert summary["paired_groups"] == 2 and summary["paired_group_fixtures"] == 200
    assert summary["full_archive_acceptance"] is False
    assert summary["coverage_state"] == "PENDING"
    assert summary["limit_reasons"] == ["REPORT_SCAN_LIMIT"]


def test_reject_index_inside_archive_and_tampered_shard(tmp_path):
    root, folder, derived = make_paths(tmp_path)
    with pytest.raises(ValueError, match="A3_INDEX_MUST_BE_OUTSIDE_ARCHIVE"):
        ProtocolIndex(root / "index", root, folder, "v")
    path = folder / "record.json"
    path.write_text('{"a":1}')
    cache = ProtocolIndex(derived, root, folder, "v")

    def validate(raw):
        value = json.loads(raw)
        return digest(value), value

    cache.read(path,purpose="payload",maximum=4096,expected=None,validate=validate)
    cache.save()
    body = json.loads(cache.path.read_bytes())
    next(iter(body["payload"]["entries"].values()))["value"] = {"a": 99}
    cache.path.write_text(json.dumps(body))
    fresh = ProtocolIndex(derived, root, folder, "v")
    assert fresh.stats["invalidated"] == 1
    assert fresh.read(path,purpose="payload",maximum=4096,expected=None,validate=validate) == {"a":1}
