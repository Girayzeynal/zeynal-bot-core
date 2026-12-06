from copy import deepcopy
from unittest.mock import Mock
import pytest

from core.team_identity import digest
from hybrid_engine.fail_closed_reason import (
    codes, exception_codes, background_notice, candidate_notices, calibration_notice, line)
from hybrid_engine.data import Abstain
from tests.test_p0_background import original, setup, NOW


def test_nested_reason_survives_general_report_failure():
    c="P0_PAIRED_SCENARIO_UNAVAILABLE:INSUFFICIENT_MATCHED_TEAM_PLAYER_HISTORY"
    w,s,calc=setup([original("near",3000)],
        prepare=Mock(return_value=dict(status="P0_AUTO_REVIEW_READY",actual_cycle_requests=3,review_sha256="a"*64)),
        calc=Mock(side_effect=Abstain(c)))
    r=w.tick()
    assert r["status"]=="ABSTAIN" and r["reason"]=="REPORT_VALIDATION_FAILED"
    assert r["diagnostic_exception_codes"]==c.split(":")
    assert "P0 | ABSTAIN | INSUFFICIENT_MATCHED_TEAM_PLAYER_HISTORY" in "\n".join(w.render())
    assert s.prepare.call_count==calc.call_count==1


@pytest.mark.parametrize("http",[401,403,429])
def test_http_source_blocker_no_guess(http):
    r=dict(status="P0_AUTO_SOURCE_FALLBACK",source_failure=dict(http_status=http,url="https://secret?api_key=never"),
           official_code="NO_MATCHING_OFFICIAL_ROWS")
    saved=deepcopy(r);n=background_notice(r)
    assert n["reason_code"]=="P0_AUTO_SOURCE_HTTP_"+str(http)
    assert n["selected_model"]=="NO_NEW_P0"
    assert "secret" not in line(n) and r==saved


def test_unknown_free_text_not_echoed_or_guessed():
    assert codes("secret=foo\nBAD_CODE")==()
    assert codes("ARBITRARY_SECRET_TOKEN")==()
    assert exception_codes(OSError("/secret/key"))==("REPORT_FILE_ACCESS_OR_IO",)
    assert background_notice(dict(status="ABSTAIN",reason="private"))["reason_code"]=="REASON_NOT_RECORDED_OR_UNRECOGNIZED"


def test_wait_and_reuse_not_failure_or_fresh_claim():
    assert background_notice(dict(status="P0_AUTO_CYCLE_COOLDOWN"))["status"]=="WAIT"
    assert background_notice(dict(status="SAME_REVIEW_ALREADY_COMPUTED"))["status"]=="ARCHIVE_REUSED"
    n=background_notice(dict(status="CANDIDATE_ARCHIVED",primary="S1",s2_conditional=True,minute_packet_present=False))
    assert n["reason_code"]=="S2_CONDITIONAL_CAUSE_NOT_RECORDED"


def test_manual_source_status_not_lost_in_combined_text():
    n=background_notice(dict(status="ABSTAIN",diagnostic_source_status="P0_AUTO_HISTORY_READY_WAITING_WINDOW",
                             reason="P0_AUTO_HISTORY_READY_WAITING_WINDOW · explanatory text"))
    assert n["reason_code"]=="P0_AUTO_HISTORY_READY_WAITING_WINDOW"


def wrap(p):return dict(payload=p,sha256=digest(p))


def payload():
    return dict(format="NBA_P0_CURRENT_ASSESSMENT_V1",status="ISOLATED_CURRENT_ASSESSMENT_NOT_ORIGINAL_FORECAST",
        production_changed=False,forecast_created=False,fixture_start_utc=NOW+3000,computed_at_utc=NOW,
        paired=dict(primary="S1",s2_conditional=True,gate=dict(eligible=False,reasons=["UNRESOLVED_OR_SINGLE_SOURCE_PARTICIPATION"]),
                    scenarios=dict(S0={},S1={},S2={}),source_valid_until_utc=NOW+300),
        gate_evidence=dict(full_minute_packet_present=False,minute_packet_blocker="INCOMPLETE_AVAILABILITY_PLAYER_IDENTITY"),
        primary_distribution=dict(intervals=dict(sample_sha256="b"*64)),
        p0_market=dict(status="NO_NATIVE_PRICE_RECEIPTS",scenario="S1",sample_sha256="b"*64,rows=[]))


def test_archived_candidate_distinct_market_reason_and_no_mutation():
    w=wrap(payload());before=deepcopy(w);a,b=candidate_notices(w,asof_utc=NOW+1)
    assert a["status"]=="ARCHIVED_S2_HELD" and a["selected_model"]=="S1_AT_CAPTURE"
    assert "INCOMPLETE_AVAILABILITY_PLAYER_IDENTITY" in a["reason_chain"]
    assert b["reason_code"]=="NO_FRESH_MATCHING_P0_PRICE" and "NO_NATIVE_PRICE_RECEIPTS" in b["reason_chain"]
    assert w==before


def test_expiry_and_tamper_never_pass():
    w=wrap(payload())
    assert candidate_notices(w,asof_utc=NOW+300)[0]["reason_code"]=="CANDIDATE_ARCHIVE_EXPIRED"
    w["payload"]["computed_at_utc"]-=1
    assert candidate_notices(w,asof_utc=NOW+1)[0]["reason_code"]=="CANDIDATE_PIN_UNVERIFIED"


def test_no_s2_if_gate_or_minutes_missing():
    p=payload();p["paired"]["primary"]="S2"
    assert candidate_notices(wrap(p),asof_utc=NOW+1)[0]["reason_code"]=="DIAGNOSTIC_RECORD_INCONSISTENT"
    p["paired"]["s2_conditional"]=False;p["paired"]["gate"]["eligible"]=True
    assert candidate_notices(wrap(p),asof_utc=NOW+1)[0]["reason_code"]=="DIAGNOSTIC_RECORD_INCONSISTENT"


def test_stale_or_wrong_market_binding():
    p=payload();p["p0_market"]["rows"]=[dict(valid_until_utc=NOW)]
    assert "PRICE_ROWS_EXPIRED" in candidate_notices(wrap(p),asof_utc=NOW+1)[1]["reason_chain"]
    p["p0_market"]["sample_sha256"]="c"*64
    assert "PRICE_ROWS_NOT_VERIFIED" in candidate_notices(wrap(p),asof_utc=NOW+1)[1]["reason_chain"]


@pytest.mark.parametrize("status",["ABSTAIN_INSUFFICIENT_FUTURE_EVIDENCE","SHADOW_PROBABILITY_CELL_INSUFFICIENT"])
def test_calibration_never_promoted(status):
    r=calibration_notice(dict(status=status))
    assert r["status"]=="NOT_CALIBRATED" and r["reason_code"]==status and r["selected_model"]=="UNCHANGED"


def test_review_only_not_promotion():
    assert calibration_notice(dict(status="CANDIDATE_FOR_MANUAL_REVIEW"))["status"]=="REVIEW_ONLY"


def test_archived_background_carries_exact_gate_reason_without_new_calculation():
    p=original("near",3000);review="c"*64
    source=Mock(return_value=dict(status="P0_AUTO_REVIEW_READY",actual_cycle_requests=5,review_sha256=review))
    body=dict(source_review_sha256=review,fixture_id="near",original_snapshot_sha256=digest(p),
        status="ISOLATED_CURRENT_ASSESSMENT_NOT_ORIGINAL_FORECAST",release_sha="a"*40,forecast_created=False,
        production_changed=False,computed_at_utc=NOW,
        paired=dict(scenarios={"S0":{},"S1":{},"S2":{}},primary="S1",s2_conditional=True,
                    gate=dict(reasons=["UNRESOLVED_OR_SINGLE_SOURCE_PARTICIPATION"])),
        gate_evidence=dict(full_minute_packet_present=False,minute_packet_blocker="INCOMPLETE_AVAILABILITY_PLAYER_IDENTITY"))
    calc=Mock(return_value=wrap(body));before=deepcopy(body)
    w,_,_=setup([p],prepare=source,calc=calc)
    r=w.tick()
    assert r["status"]=="CANDIDATE_ARCHIVED"
    assert "P0 | ARCHIVED_S2_HELD | INCOMPLETE_AVAILABILITY_PLAYER_IDENTITY" in "\n".join(w.render())
    assert "DETAIL=UNRESOLVED_OR_SINGLE_SOURCE_PARTICIPATION" in "\n".join(w.render())
    assert calc.call_count==1 and body==before


def test_market_no_receipts_cause_visible_in_single_line():
    n=candidate_notices(wrap(payload()),asof_utc=NOW+1)[1]
    assert "DETAIL=NO_NATIVE_PRICE_RECEIPTS" in line(n)
