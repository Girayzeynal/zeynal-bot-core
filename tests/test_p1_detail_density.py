import json
from pathlib import Path
from collections import Counter

from hybrid_engine.paired_detail_policy import (
    collect_fixture_details, merge_fixture_details, summarize_details,
)
from hybrid_engine import paired_archive_continuation as pac


def row(fixture, **extra):
    return dict(league="NBA",season="2026/27",fixture_id=fixture,**extra)


def test_detail_density_is_not_an_admission_rule():
    complete = dict(predicted_quarters=[[1,1]]*4,predicted_halves=[[2,2]]*2,
                    winner=[.5,0,.5],intervals={"status":"OK"})
    a,b,c = row("a"),row("b",winner=[.5,0,.5]),row("c",**complete)
    pairs = {"one":[(a,a),(b,b),(c,c)],"two":[(a,a),(c,c)]}
    details = collect_fixture_details(pairs,{("NBA","2026/27","a"):{"publications":12,"evidence_refs":99}})
    merged = {}
    merge_fixture_details(merged, details)
    summary = summarize_details(merged,example_limit=2)
    assert summary["fixture_counts"] == {"MINIMAL_DETAIL":1,"PARTIAL":1,"DETAILED":1}
    assert summary["unique_fixtures"] == 3 and summary["omitted_examples"] == 1
    assert summary["limit_reasons"] == ["A3_DETAIL_DISPLAY_ROW_LIMIT"]
    assert summary["mandatory_evidence_skipped"] is False
    assert summary["examples"][0]["evidence_refs"] == 99
    assert summary["examples"][0]["paired_rows"] == 2
    assert summary["full_archive_acceptance"] is False
    assert len(pairs["one"]) + len(pairs["two"]) == 5


def test_dense_protocol_resumes_without_replaying_evidence(tmp_path, monkeypatch):
    scan = pac.PairedArchiveContinuation.__new__(pac.PairedArchiveContinuation)
    scan.root = tmp_path
    scan.members = (("nba-v3",tmp_path/"protocol-1"),)
    scan.index_dir = str(tmp_path/"index")
    scan.index_validator = "test"
    scan.labels = {}
    scan.cutoff = 100
    scan.detail_tasks = {}
    scan.read_cache = pac.PairedReadCache()
    clock = [0.0]
    reads = []
    saves = []
    monkeypatch.setattr(pac.time,"monotonic",lambda:clock[0])

    class Index:
        def __init__(self,*args):
            self.stats = {"hits":0}
        def save(self):
            saves.append(len(reads))

    def steps(*args,**kwargs):
        for i in range(6):
            yield
            reads.append(i)
            clock[0] += 1
        return ({"family":"nba-v3","status":"PAIRED"},{})

    monkeypatch.setattr(pac,"ProtocolIndex",Index)
    monkeypatch.setattr(pac,"report_protocol_steps",steps)
    assert scan._indexed_detail_step(0,4.0) is None
    assert reads == [0,1,2]
    assert scan.detail_tasks[0]["result"] is None
    result = scan._indexed_detail_step(0,20.0)
    assert result[0]["status"] == "PAIRED"
    assert reads == list(range(6))
    assert saves == [3,6]
    assert scan._indexed_detail_step(0,21.0) == result
    assert reads == list(range(6))


def test_missing_optional_fields_do_not_turn_verified_pairs_into_failure():
    p = row("a",intervals={"status":"UNSUPPORTED"})
    detail = collect_fixture_details({"group":[(p,p)]},{})
    report = summarize_details(detail,coverage_state="COMPLETE")
    assert report["fixture_counts"]["MINIMAL_DETAIL"] == 1
    assert report["coverage_state"] == "COMPLETE"
    assert report["limit_reasons"] == []


def test_pair_limit_preserves_pending_and_releases_uncommitted_tasks(tmp_path, monkeypatch):
    scan = pac.PairedArchiveContinuation.__new__(pac.PairedArchiveContinuation)
    scan.root = tmp_path
    scan.members = (("nba-v3",tmp_path/"p"),)
    scan.cutoff = 100
    scan.labels = {}
    scan.archives = {}
    scan.membership_sha256 = "inventory"
    scan.labels_sha256 = "labels"
    scan.position = 0
    scan.reviews = []
    scan.comparisons = []
    scan.retained_pairs = 0
    scan.index_dir = str(tmp_path/"index")
    scan.detail_tasks = {}
    scan.detail_hard_blocked = False
    scan.detail_budget_events = set()
    scan.detail_checkpoints = 0
    scan.detail_timings = []
    scan.fixture_details = {}
    scan.limit_reasons = set()
    p = row("a")

    def finished(i, deadline):
        scan.detail_tasks[i] = {"steps":3,"result":True}
        return ({"family":"nba-v3","status":"PAIRED"}, {"group":[(p,p),(p,p)]})

    monkeypatch.setattr(pac,"MAX_RETAINED_PAIRS",1)
    monkeypatch.setattr(scan,"_indexed_detail_step",finished)
    result = scan.advance(100)
    assert result["coverage"]["state"] == "PENDING"
    assert result["coverage"]["scanned"] == 0
    assert "PAIRED_CONTINUATION_PAIR_MEMORY_LIMIT" in result["limit_reasons"]
    assert result["detail_density"]["hard_blocked"] is True
    assert scan.retained_pairs == 0 and scan.detail_tasks == {}
    assert scan.advance(100)["coverage"]["state"] == "PENDING"
