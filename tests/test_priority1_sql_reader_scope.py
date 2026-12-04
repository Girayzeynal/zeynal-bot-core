"""Changed-scope tests: NBA runtime SQL scope and pinned-reader origin."""
import sqlite3

import pytest

from hybrid_engine import confirmed_nba, runtime_confirmed_nba
from hybrid_engine.nba_overnight import sqlite_reader_origin, stage_failure
from tests.test_phase91 import ten_game_ledger


def insert_synthetic_foreign_row(path, league, fixture):
    # Deliberately undecodable payload: the NBA-only reader must never read it
    # for another league, but must fail closed for the same row in NBA.
    with sqlite3.connect(path) as db:
        db.execute("INSERT INTO live_analysis_snapshots VALUES (?,?,?,?,?,?)",
                   (league,fixture,"b"*64,100,"invalid-json","c"*64))
        db.execute("INSERT INTO live_analysis_commit_receipts VALUES (?,?,?,?,?)",
                   (league,fixture,"b"*64,"c"*64,101))


def test_runtime_nba_reader_excludes_other_leagues_before_validation(tmp_path):
    ledger,_=ten_game_ledger(tmp_path/"shared.sqlite",2)
    expected=runtime_confirmed_nba.read_confirmed_runtime(ledger.path)
    assert len(expected)==2
    insert_synthetic_foreign_row(ledger.path,"EUROLEAGUE","foreign-1")
    insert_synthetic_foreign_row(ledger.path,"EUROCUP","foreign-2")
    before=ledger.path.read_bytes()
    assert runtime_confirmed_nba.read_confirmed_runtime(ledger.path)==expected
    assert ledger.path.read_bytes()==before


def test_runtime_reader_does_not_ignore_invalid_nba_record(tmp_path):
    ledger,_=ten_game_ledger(tmp_path/"shared.sqlite",1)
    insert_synthetic_foreign_row(ledger.path,"NBA","invalid-nba")
    before=ledger.path.read_bytes()
    with pytest.raises(ValueError):
        runtime_confirmed_nba.read_confirmed_runtime(ledger.path)
    assert ledger.path.read_bytes()==before


@pytest.mark.parametrize("reader,expected", [
    (confirmed_nba.read_confirmed_nba,"PINNED_NBA_CONFIRMED_READ"),
    (runtime_confirmed_nba.read_confirmed_runtime,"RUNTIME_CONFIRMED_READ"),
])
def test_sqlite_reader_origin_identifies_real_traceback(tmp_path,monkeypatch,reader,expected):
    path=tmp_path/"test.sqlite"
    path.touch()
    def interrupted(*args,**kwargs):
        raise sqlite3.OperationalError("interrupted")
    monkeypatch.setattr(sqlite3,"connect",interrupted)
    with pytest.raises(sqlite3.OperationalError) as caught:
        reader(path)
    assert sqlite_reader_origin(caught.value)==expected
    report={"stage_errors":[]}
    assert stage_failure(report,"RESEARCH_CAPTURE",caught.value)=="SQLITE_INTERRUPT"
    assert report["stage_errors"][0]["reader_origin"]==expected
