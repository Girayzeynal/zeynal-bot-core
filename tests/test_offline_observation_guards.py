"""Synthetic archive witnesses only; no external requests or live state."""
from copy import deepcopy
import json
import time
from pathlib import Path

import pytest

from core.team_identity import digest
from hybrid_engine.data import Abstain
from hybrid_engine.offline_observation_guards import (
    ArchiveReader, _row, calibration_admission, iddaa_rows, league_admission,
    movement_report, provider_review_rows, require_supported_league, WINDOWS)
from tests.test_provider_bridge import SNAPSHOT, NOW
from tests.test_provider_identity import discovery, detail
from hybrid_engine.provider_bridge import fixture_for, odds_observations


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value))
    return path


def wrap(p):
    return dict(payload=p, sha256=digest(p))


def row(lead, line=220.5, prices=None, **kw):
    fixture=fixture_for(SNAPSHOT)
    stamp=fixture["tipoff_utc"]-lead
    r=_row(fixture,"IDDAA","IDDAA","FULL","TOTAL","LABEL_OT",line,
           prices or dict(under=1.8,over=1.9),stamp,stamp,None,"a"*64)
    return dict(r,**kw)


def report(rows):
    return movement_report(rows,asof_utc=SNAPSHOT["fixture_start_utc"]+10)


def test_sparse_slots_no_fill_no_clv_no_postgame():
    r=report([row(90000),row(1800,222.5),row(0,240),row(-10,250)])
    g,=r["groups"]
    assert g["slots"]["-24h"]["offers"][0]["line"]==220.5
    assert g["slots"]["-30m"]["offers"][0]["line"]==222.5
    assert all(g["slots"][k] is None for k in ("-6h","-90m","-5m","MATCH_PRETIP"))
    assert g["changes"][0]["observed_line_delta"]==2
    assert g["changes"][0]["same_line_decimal_price_changes"]==[]
    assert r["closing_line_value"] is None and not r["opening_verified"] and not r["closing_verified"]
    assert r["source_requests"]==r["odds_api_requests"]==0


@pytest.mark.parametrize("name,low,high",WINDOWS)
def test_window_edges(name,low,high):
    r=report([row(max(low,1))])
    slots=r["groups"][0]["slots"]
    assert slots[name] is not None and sum(v is not None for v in slots.values())==1


def test_same_line_price_changes_not_cross_scope_or_book():
    r=report([row(90000),row(1800,prices=dict(under=1.9,over=1.8)),
              row(1800,scope="UNKNOWN"),row(1800,bookmaker="OTHER")])
    assert len(r["groups"])==3
    g=next(g for g in r["groups"] if g["scope"]=="LABEL_OT" and g["bookmaker"]=="IDDAA")
    assert g["changes"][0]["same_line_decimal_price_changes"][0]["decimal_price_delta"]["under"]==pytest.approx(.1)


def test_alternatives_and_conflicts_not_main_line():
    g=report([row(90000),row(90000,221.5),row(1800,223.5)])["groups"][0]
    assert len(g["slots"]["-24h"]["offers"])==2
    assert g["changes"][0]["observed_line_delta"] is None
    g=report([row(90000),row(90000,prices=dict(under=1.9,over=1.8)),row(1800)])["groups"][0]
    assert g["slots"]["-24h"]["status"]=="CONFLICT"
    assert g["changes"][0]["status"]=="ABSTAIN_CONFLICT"


def test_unverified_handicap_orientation_no_signed_line_delta():
    g=report([row(90000,2.5,market="HANDICAP",orientation="UNVERIFIED"),
              row(1800,3.5,market="HANDICAP",orientation="UNVERIFIED")])["groups"][0]
    assert g["changes"][0]["observed_line_delta"] is None


def test_future_ingest_not_prematch_and_empty():
    tip=SNAPSHOT["fixture_start_utc"]
    assert report([row(1800,available_at_utc=tip)])["groups"]==[]
    assert movement_report([row(1800)],asof_utc=tip-1801)["groups"]==[]
    assert report([])["status"]=="NO_ARCHIVED_OBSERVATIONS"


def test_real_archive_schema_iddaa_local_pin(tmp_path):
    s=deepcopy(SNAPSHOT); tip=s["fixture_start_utc"]
    doc=dict(platform="İddaa",league="NBA",fixture_id=s["fixture_id"],
             observed_at_utc=tip-1800,price_published_at_utc=None,opening_verified=False,
             source_sha256=dict(competitions="a"*64,market_definitions="b"*64,events="c"*64),
             events=[dict(id=1,home=s["home"]["official_name"],away=s["away"]["official_name"],
                          start=tip,quotes=[dict(period="FULL_OT",line=220.5,native_market_id=42,
                                                native_odd={"Alt":1.8,"Üst":1.9})])])
    path=write(tmp_path/("bulletin-"+digest(doc)+".json"),doc)
    before=path.read_bytes()
    rows=iddaa_rows(ArchiveReader(),path,s)
    assert len(rows)==1 and rows[0]["scope"]=="LABEL_OT"
    assert rows[0]["published_at_utc"] is None
    assert path.read_bytes()==before
    with pytest.raises(ValueError,match="BULLETIN_PIN"):
        write(path,dict(doc,observed_at_utc=tip-1900))
        iddaa_rows(ArchiveReader(),path,s)


def test_provider_review_locator_replays_raw_receipts(tmp_path,monkeypatch):
    monkeypatch.setattr(time,"time",lambda:NOW)
    d,r=discovery(),detail()
    obs,_=odds_observations(r,SNAPSHOT,discovery=d)
    assert obs
    root=tmp_path/"receipts"
    for p in (d,r):
        pin=digest(p)
        write(root/"segments"/pin[:2]/("provider-"+pin+".json"),wrap(p))
    p=dict(format="CURRENT_MARKET_REVIEW_BATCH_V1",native_price_context=SNAPSHOT,
           reviews=[dict(source=o["payload"]["source"]) for o in obs])
    path=write(tmp_path/"review.json",wrap(p))
    rows=provider_review_rows(ArchiveReader(),path,root,SNAPSHOT)
    assert rows and all(x["scope"]=="UNKNOWN" for x in rows)
    assert len(rows)==sum(len(o["payload"]["quotes"]) for o in obs)
    pin=digest(r)
    write(root/"segments"/pin[:2]/("provider-"+pin+".json"),dict(payload=dict(r,http_status=500),sha256=pin))
    with pytest.raises(ValueError,match="ARCHIVE_PIN"):
        provider_review_rows(ArchiveReader(),path,root,SNAPSHOT)


def test_new_league_always_abstains_no_fallback():
    for league in ("NBL","CBA","KBL","nba",None):
        assert league_admission(league)["score_authorized"] is False
        with pytest.raises(Abstain,match="NEW_LEAGUE"):
            require_supported_league(league)
    assert league_admission("NBA")["status"]=="EXISTING_LEAGUE_POLICY_UNCHANGED"


def records(n,start,*,prefix,probs=(.6,.1,.3)):
    out=[]
    for i in range(n):
        pred=start+i*86400
        out.append(dict(league="NBA",season="2026/2027",model_version="TEST",
            model_digest="b"*64,period="FULL",market="WINNER",line=0,settlement_scope="REGULATION",
            fixture_id=prefix+str(i),snapshot_sha256=digest([prefix,i]),probabilities=list(probs),outcome=0,
            inputs_available_max_utc=pred-10,prediction_utc=pred,tipoff_utc=pred+600,
            label_available_utc=pred+3600,model_fit_cutoff_utc=pred-20,model_training_ids=[],
            data_class="REAL_CAPTURED_PREMATCH"))
    return out


def gate(a,b):
    return calibration_admission(a,b,asof_utc=int(time.time()))


def pair(n=100):
    start=int(time.time())-300*86400
    return records(100,start,prefix="A"),records(n,start+150*86400,prefix="B")


@pytest.mark.parametrize("n",[0,1,99,100,101])
def test_calibration_minimum_no_automatic_write_even_at_100(n):
    a,b=pair(n)
    r=gate(a,b)
    assert r["status"]==("ABSTAIN_INSUFFICIENT_FUTURE_EVIDENCE" if n<100 else "MANUAL_REVIEW_ONLY")
    assert r["future_n"]==n and r["calibration_status"]=="NOT_CALIBRATED"
    assert not any(r[k] for k in ("automatic_coefficient_update","automatic_promotion","automatic_refit"))


def test_cell_and_duplicate_protection():
    a,b=pair()
    r=gate(a,b[:99]+[b[0]])
    assert r["future_n"]==99 and r["status"].startswith("ABSTAIN")
    for x in b:x["probabilities"]=[.2,.1,.7]
    assert gate(a,b)["status"]=="SHADOW_PROBABILITY_CELL_INSUFFICIENT"


def test_calibration_disjoint_and_mixed_cohorts():
    a,b=pair()
    assert gate(a,a)["status"]=="ABSTAIN_TRAIN_TEST_OVERLAP"
    b[0]["model_digest"]="c"*64
    assert gate(a,b)["status"]=="ABSTAIN_MIXED_OR_NON_NATIVE_COHORT"


def test_missing_training_and_future_label():
    a,b=pair()
    assert gate(a[:99],b)["status"]=="ABSTAIN_INSUFFICIENT_FUTURE_EVIDENCE"
    a[-1]["label_available_utc"]=b[0]["prediction_utc"]
    assert gate(a,b)["status"]=="ABSTAIN_FUTURE_LABEL_LEAKAGE"
