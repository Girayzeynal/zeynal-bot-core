"""Changed-scope P0 background reader integration using a synthetic ledger."""
import sqlite3
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from hybrid_engine.p0_background import P0Background
from hybrid_engine.runtime_confirmed_nba import read_confirmed_runtime
from tests.test_phase91 import ten_game_ledger


def insert_bad_row(path,league):
    with sqlite3.connect(path) as db:
        db.execute("INSERT INTO live_analysis_snapshots VALUES (?,?,?,?,?,?)",
                   (league,"synthetic-bad","b"*64,100,"invalid-json","c"*64))
        db.execute("INSERT INTO live_analysis_commit_receipts VALUES (?,?,?,?,?)",
                   (league,"synthetic-bad","b"*64,"c"*64,101))


def build_worker(tmp_path):
    ledger,games=ten_game_ledger(tmp_path/"shared.sqlite",2)
    target=games[1]
    now=target["start_ts_utc"]-3000
    source=SimpleNamespace(prepare=Mock(return_value=dict(
        status="P0_AUTO_SOURCE_FALLBACK",actual_cycle_requests=0,review_sha256=None)))
    calculate=Mock(side_effect=AssertionError("no admitted review"))
    worker=P0Background(ledger,source,calculate,lambda:"a"*40,clock=lambda:now)
    return worker,ledger,target,source,calculate


@pytest.mark.parametrize("foreign_league",["EUROLEAGUE","EUROCUP"])
def test_default_p0_reader_isolates_foreign_league(tmp_path,foreign_league):
    worker,ledger,target,source,calculate=build_worker(tmp_path)
    insert_bad_row(ledger.path,foreign_league)
    before=ledger.path.read_bytes()
    assert worker.loader is read_confirmed_runtime
    report=worker.tick()
    assert report["status"]=="P0_AUTO_SOURCE_FALLBACK"
    assert report["fixture_id"]==target["canonical_id"]
    assert report["eligible"]==1 and report["phase"]=="NEAR"
    assert report["actual_cycle_requests"]==0 and report["request_limit"]==16
    source.prepare.assert_called_once()
    calculate.assert_not_called()
    assert ledger.path.read_bytes()==before


def test_default_p0_reader_refuses_invalid_nba_before_source(tmp_path):
    worker,ledger,target,source,calculate=build_worker(tmp_path)
    insert_bad_row(ledger.path,"NBA")
    before=ledger.path.read_bytes()
    report=worker.tick()
    assert report["status"]=="ABSTAIN"
    assert report["actual_cycle_requests"]==0 and report["original_changed"] is False
    source.prepare.assert_not_called()
    calculate.assert_not_called()
    assert ledger.path.read_bytes()==before
