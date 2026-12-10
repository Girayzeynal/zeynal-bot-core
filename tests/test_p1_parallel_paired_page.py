"""Changed-scope regression for ordered parallel paired archive reads."""
from threading import Barrier
from pathlib import Path
import time

from hybrid_engine import paired_archive_continuation as pac


def test_parallel_page_preserves_order_and_final_gate(monkeypatch):
    scan = pac.PairedArchiveContinuation.__new__(pac.PairedArchiveContinuation)
    scan.members = tuple(("nba-v3", Path(str(i))) for i in range(4))
    scan.cutoff = 100
    scan.labels = {}
    scan.archives = {"NBA": {"status": "READ", "eligible_fixtures": 1}}
    scan.membership_sha256 = "inventory"
    scan.labels_sha256 = "labels"
    scan.position = 0
    scan.reviews = []
    scan.comparisons = []
    scan.retained_pairs = 0
    barrier = Barrier(4)
    checks = []

    def report(family, folder, labels, cutoff):
        barrier.wait(timeout=5)
        return ({"family": family, "status": "PAIRED", "index": int(folder.name)}, {})

    monkeypatch.setattr(pac, "report_protocol", report)
    monkeypatch.setattr(scan, "check", lambda now: checks.append(now))
    pending = scan.advance(100, deadline=time.monotonic()-1)
    assert pending["coverage"]["state"] == "PENDING"
    assert scan.position == 0
    result = scan.advance(100, deadline=time.monotonic()+10)
    assert result["coverage"]["state"] == "COMPLETE"
    assert result["coverage"]["scanned"] == 4
    assert [r["index"] for r in result["protocols"]] == [0, 1, 2, 3]
    assert checks == [100]


def test_scan_cache_reuses_only_authenticated_identical_bytes(monkeypatch):
    import json
    import pytest
    from core.team_identity import digest
    from hybrid_engine import paired_archive_audit as audit

    cache = audit.PairedReadCache()
    body = {"value": [1, 2, 3]}
    raw = json.dumps(body).encode()
    pin = digest(body)
    real_loads = audit.json.loads
    calls = []

    def counted(value):
        calls.append(value)
        return real_loads(value)

    monkeypatch.setattr(audit.json, "loads", counted)
    assert cache.payload(raw, pin) == body
    assert cache.payload(raw, pin) == body
    assert len(calls) == 1
    with pytest.raises(ValueError, match="FORWARD_ASSET_PIN"):
        cache.payload(b'{"value": [9]}', pin)
    with pytest.raises(ValueError, match="FORWARD_ASSET_PIN"):
        cache.payload(raw, "0" * 64)
    assert len(calls) == 3


def test_four_protocol_pages_keep_four_workers_and_protocol_limit():
    assert pac.PAGE_SIZE == 4
    assert pac.MAX_PARALLEL_READERS == 4
    assert pac.PAGE_SIZE <= pac.MAX_PROTOCOLS


def test_scan_only_pages_resume_without_reopening_completed_protocols(monkeypatch):
    scan = pac.PairedArchiveContinuation.__new__(pac.PairedArchiveContinuation)
    scan.members = tuple(("nba-v3", Path(str(i))) for i in range(6))
    scan.cutoff = 100
    scan.labels = {}
    scan.archives = {"NBA": {"status": "READ", "eligible_fixtures": 1}}
    scan.membership_sha256 = "inventory"
    scan.labels_sha256 = "labels"
    scan.position = 0
    scan.reviews = []
    scan.comparisons = []
    scan.retained_pairs = 0
    reads = []
    checks = []

    def report(family, folder, labels, cutoff):
        reads.append(int(folder.name))
        return ({"family": family, "status": "PAIRED", "index": int(folder.name)}, {})

    monkeypatch.setattr(pac, "report_protocol", report)
    monkeypatch.setattr(scan, "check", lambda now: checks.append(now))
    one = scan.advance(100, page_size=4, finalize=False)
    assert one["coverage"]["scanned"] == 4
    assert one["coverage"]["state"] == "PENDING"
    two = scan.advance(100, page_size=4, finalize=False)
    assert two["coverage"]["scanned"] == 6
    assert two["coverage"]["state"] == "PENDING"
    assert checks == []
    three = scan.advance(100, page_size=4)
    assert three["coverage"]["state"] == "COMPLETE"
    assert sorted(reads) == list(range(6))
    assert [r["index"] for r in three["protocols"]] == list(range(6))
    assert checks == [100]


def test_pending_coverage_reports_actual_progress(monkeypatch):
    scan = pac.PairedArchiveContinuation.__new__(pac.PairedArchiveContinuation)
    scan.members = (("nba-v3", Path("a")),)
    scan.cutoff = 100
    scan.labels = {}
    scan.archives = {}
    scan.membership_sha256 = "inventory"
    scan.labels_sha256 = "labels"
    scan.position = 0
    scan.reviews = []
    scan.comparisons = []
    scan.retained_pairs = 0
    clock = [0.0]
    monkeypatch.setattr(pac.time, "monotonic", lambda: clock[0])

    def report(*args):
        clock[0] = 2.0
        return ({"family": "nba-v3", "status": "PAIRED"}, {})

    monkeypatch.setattr(pac, "report_protocol", report)
    result = scan.advance(100, deadline=1.0, finalize=False)
    assert result["coverage"]["state"] == "PENDING"
    assert result["coverage"]["scanned"] == 1
    assert result["coverage"]["page_scanned"] == 1
