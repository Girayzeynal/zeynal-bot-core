"""Changed-scope A3 preflight regression: no provider calls or real archive."""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from hybrid_engine import pipeline_orchestrator as pipeline
from hybrid_engine import v3_shrink_experiment as shrink
from hybrid_engine import v3_rate_cap_experiment as rate


@pytest.mark.parametrize("mismatch,suffix", [
    ("policy","POLICY"), ("source_pins","SOURCE"), ("registered_at_utc","CLOCK"),
])
def test_a3_refuses_fixed_protocol_before_record_metadata(tmp_path,monkeypatch,mismatch,suffix):
    folder=tmp_path/"assessment"
    folder.mkdir()
    (folder/"records").mkdir()
    db=tmp_path/"ledger.sqlite"
    db.touch()
    payload=dict(policy=shrink.CURRENT_POLICY,source_pins={"pin":"same"},
                 registered_at_utc=shrink.DEVELOPMENT_ASOF)
    payload[mismatch]=shrink.DEVELOPMENT_ASOF+1 if mismatch=="registered_at_utc" else {}
    monkeypatch.setattr(shrink,"read_wrapper",lambda path:{"payload":payload})
    monkeypatch.setattr(shrink,"current_pins",lambda:{"pin":"same"})
    evaluator=Mock(side_effect=AssertionError("invalid protocol reached evaluator"))
    monkeypatch.setattr(rate,"evaluate",evaluator)
    monkeypatch.setattr(pipeline,"RuntimeLedgerReports",lambda path:SimpleNamespace(
        read=lambda *a,**kw:dict(status="VERIFIED_LIVE_REPORT",unique_fixtures=1)))
    state=dict(nba_p0_background=SimpleNamespace(ledger=SimpleNamespace(path=db)),
               current_assessments=SimpleNamespace(root=folder))
    agent=pipeline.QuantCalibrationCriticAgent(state,tmp_path)
    original=pipeline.quant_input_pin
    seen=[]
    def guard(paths,**kwargs):
        seen.extend(paths)
        assert folder/"records" not in paths
        return original(paths,**kwargs)
    monkeypatch.setattr(pipeline,"quant_input_pin",guard)
    report=agent.audit(shrink.DEVELOPMENT_ASOF+1)["data"]
    assert report["errors"]["fixed_v3_experiments"]=="SHRINK_ACTIVE_PROTOCOL_PIN_"+suffix
    assert report["performance"]["fixed_v3_experiments"]["mode"]=="REFUSED"
    assert "fixed_v3_experiments" not in report["reports"]
    assert "fixed_v3_experiments" not in agent.cache.entries
    assert db in seen
    evaluator.assert_not_called()


def test_valid_protocol_still_enters_cache_and_evaluator(tmp_path,monkeypatch):
    folder=tmp_path/"assessment";folder.mkdir()
    (folder/"records").mkdir()
    (folder/"policy.json").write_text("{}")
    db=tmp_path/"ledger.sqlite";db.touch()
    plan={"payload":dict(policy=shrink.CURRENT_POLICY,source_pins={"pin":"same"},
                         registered_at_utc=shrink.DEVELOPMENT_ASOF)}
    monkeypatch.setattr(shrink,"read_wrapper",lambda path:plan)
    monkeypatch.setattr(shrink,"current_pins",lambda:{"pin":"same"})
    evaluator=Mock(return_value=dict(status="DEVELOPMENT_COHORT_MATCHED",metrics={}))
    monkeypatch.setattr(rate,"evaluate",evaluator)
    monkeypatch.setattr(pipeline,"RuntimeLedgerReports",lambda path:SimpleNamespace(
        read=lambda *a,**kw:dict(status="VERIFIED_LIVE_REPORT",unique_fixtures=1)))
    agent=pipeline.QuantCalibrationCriticAgent(dict(
        nba_p0_background=SimpleNamespace(ledger=SimpleNamespace(path=db)),
        current_assessments=SimpleNamespace(root=folder)),tmp_path)
    result=agent.audit(shrink.DEVELOPMENT_ASOF+1)["data"]
    evaluator.assert_called_once_with(folder,db)
    assert result["reports"]["fixed_v3_experiments"]["status"]=="DEVELOPMENT_COHORT_MATCHED"
    assert "fixed_v3_experiments" in agent.cache.entries
    # A now-incompatible policy must evict even an otherwise unchanged cache.
    plan["payload"]["source_pins"]={}
    result=agent.audit(shrink.DEVELOPMENT_ASOF+2)["data"]
    assert result["errors"]["fixed_v3_experiments"]=="SHRINK_ACTIVE_PROTOCOL_PIN_SOURCE"
    assert "fixed_v3_experiments" not in agent.cache.entries
    assert evaluator.call_count==1
