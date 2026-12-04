"""Changed-scope A1/A2 handoff regression with a synthetic shared ledger."""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from hybrid_engine import pipeline_orchestrator as pipeline
from tests.test_priority1_p0_runtime_reader import build_worker, insert_bad_row


def central_state(tmp_path,worker):
    return dict(nba_p0_background=worker,nba_p0_archive_root=tmp_path/"p0",
                _agents_data_root=str(tmp_path))


@pytest.mark.parametrize("foreign_league",["EUROLEAGUE","EUROCUP"])
def test_a1_preserves_nba_s0_when_other_league_rows_exist(tmp_path,monkeypatch,foreign_league):
    worker,ledger,target,sources,calculate=build_worker(tmp_path)
    insert_bad_row(ledger.path,foreign_league)
    state=central_state(tmp_path,worker)
    before=ledger.path.read_bytes()
    review=Mock(return_value=None)
    monkeypatch.setattr("hybrid_engine.p0_automatic_sources.fresh_review",review)
    row=pipeline.nba_cache(state,int(worker.clock()))
    assert row["fixture"]["fixture_id"]==target["canonical_id"]
    assert row["status"]=="COLLECTING_HISTORY"
    assert row["review"] is None and row["candidate"] is None
    original=review.call_args.args[1]
    # This legacy-shaped fixture has home/away but no stored total.
    # Keep exact original values and never manufacture an archived field.
    assert "total" not in original["prediction"]
    assert row["original_score"]=={"home":original["prediction"]["home"],
                                   "away":original["prediction"]["away"]}
    assert "total" not in row["original_score"]
    result=pipeline.RosterMinutesAuditorAgent().audit({"leagues":{"NBA":row}},int(worker.clock()))
    nba=result["data"]["leagues"]["NBA"]
    assert nba["S0"]=="ORIGINAL_UNCHANGED"
    assert nba["original_score"]==row["original_score"]
    assert nba["S1"] is None and nba["S2"] is None
    sources.prepare.assert_not_called()
    calculate.assert_not_called()
    assert ledger.path.read_bytes()==before


def test_a1_invalid_nba_row_refused_before_review(tmp_path,monkeypatch):
    worker,ledger,target,sources,calculate=build_worker(tmp_path)
    insert_bad_row(ledger.path,"NBA")
    state=central_state(tmp_path,worker)
    before=ledger.path.read_bytes()
    review=Mock(side_effect=AssertionError("invalid ledger must not reach review"))
    monkeypatch.setattr("hybrid_engine.p0_automatic_sources.fresh_review",review)
    with pytest.raises(ValueError):
        pipeline.nba_cache(state,int(worker.clock()))
    review.assert_not_called()
    sources.prepare.assert_not_called()
    calculate.assert_not_called()
    assert ledger.path.read_bytes()==before
