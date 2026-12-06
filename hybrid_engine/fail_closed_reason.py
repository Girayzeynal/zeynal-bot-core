"""Presentation-only reason codes. Never admit data, run models or write archives."""
import argparse
import json
import re
import sys

# Only known protocol tokens are carried across an exception boundary.
KNOWN = frozenset("""
INCOMPLETE_AVAILABILITY_PLAYER_IDENTITY
ABSENCE_REQUIRES_BOTH_SOURCE_OBSERVATIONS
UNCERTAIN_AVAILABILITY_NO_PLAYING_PROBABILITY_GUESS
UNRESOLVED_OR_SINGLE_SOURCE_PARTICIPATION
VALIDATED_FULL_MINUTE_PACKET_UNAVAILABLE
CONFIRMED_ABSENCE_MINUTES_CONFLICT
AMBIGUOUS_PLAYER_DIRECTORY
INSUFFICIENT_NATIVE_ROTATION_HISTORY
INSUFFICIENT_VERIFIED_PLAYER_BOX_PAIRS
INSUFFICIENT_MATCHED_TEAM_PLAYER_HISTORY
CONDITIONAL_ROTATION_HISTORY_INCOMPLETE
CONDITIONAL_ROTATION_UNKNOWN_IDENTITY
CONDITIONAL_ROTATION_ROSTER_UNVERIFIED
CURRENT_ROSTER_SOURCE_REVIEW_UNAVAILABLE
CURRENT_NBA_ROTATION_REVIEW_REQUIRED
CURRENT_ROTATION_INPUT_EXPIRED
STALE_PREMATCH_ROTATION
NO_MATCHED_PREMATCH_ROTATION
NO_PROSPECTIVE_MINUTE_ARCHIVE
NO_IDENTIFIABLE_PAIRED_PLAYER_TRAINING
NO_PLAYER_COEFFICIENTS_FITTED
PLAYER_WITNESS_OR_FIT_UNAVAILABLE
P0_REVIEW_EXPIRED_OR_CLOCK_INVALID
P0_CURRENT_CANDIDATE_EXPIRED_BEFORE_PUBLICATION
P0_MOBILE_CANDIDATE_EXPIRED
P0_PAIRED_SCENARIO_UNAVAILABLE
P0_PRIMARY_DISTRIBUTION_BINDING_UNVERIFIED
P0_LIVE_FIXTURE_WITNESS_STALE
P0_ORIGINAL_LEDGER_BINDING
P0_BACKGROUND_CANDIDATE_BINDING
P0_BACKGROUND_REQUEST_BUDGET
P0_BACKGROUND_RELEASE_PIN_REQUIRED
P0_BACKGROUND_WINDOW_CLOSED
P0_LIVE_90_TO_15_MINUTE_WINDOW_REQUIRED
P0_TARGET_NOT_ARCHIVED
P0_AUTO_WINDOW_CLOSED_OR_TOO_EARLY
P0_AUTO_SOURCE_COOLDOWN
P0_AUTO_SOURCE_FALLBACK
P0_AUTO_SOURCE_OR_ARCHIVE_BLOCKED
P0_AUTO_ROSTER_EVIDENCE_INCOMPLETE
P0_AUTO_SOURCE_HTTP_401
P0_AUTO_SOURCE_HTTP_403
P0_AUTO_SOURCE_HTTP_429
P0_PDF_NOT_MODIFIED_STALE_RECEIPT
P0_AUTO_HISTORY_INCOMPLETE
P0_AUTO_HISTORY_READY_WAITING_WINDOW
P0_AUTO_CYCLE_BUSY
P0_AUTO_CYCLE_COOLDOWN
P0_AUTO_REVIEW_READY
P0_AUTO_FRESH_REVIEW_REUSED
P0_AUTO_ORIGINAL_FIXTURE_MISMATCH
P0_AUTO_EXACT_FIXTURE_REQUIRED
NBA_P0_STORAGE_LIMIT
NO_MATCHING_OFFICIAL_ROWS
NO_SOURCE_STATUS_RECORDS
SOURCE_OBSERVATIONS_STALE
SOURCE_TIMEOUT
SOURCE_NOT_MODIFIED
REPORT_TIMEOUT
REPORT_FILE_ACCESS_OR_IO
REPORT_VALIDATION_FAILED
SQLITE_BUSY SQLITE_LOCKED SQLITE_INTERRUPT SQLITE_INTEGRITY SQLITE_ACCESS SQLITE_IO SQLITE_OTHER
NO_DUE_FIXTURE IDLE P0_AUTO_NOT_STARTED
NO_NATIVE_PRICE_RECEIPTS NO_ADMITTED_NATIVE_LINES P0_NATIVE_PRICE_READMISSION_FAILED
NATIVE_RECEIPTS_READMITTED NO_FRESH_MATCHING_P0_PRICE
P0_RAW_REGULATION_PRICE_COMPARISON
ABSTAIN_INSUFFICIENT_FUTURE_EVIDENCE SHADOW_PROBABILITY_CELL_INSUFFICIENT
ABSTAIN_SEPARATE_CALIBRATION_COHORTS_REQUIRED REJECTED_NO_VERIFIED_IMPROVEMENT
CANDIDATE_FOR_MANUAL_REVIEW MANUAL_REVIEW_ONLY
ABSTAIN_TRAIN_TEST_OVERLAP ABSTAIN_FUTURE_LABEL_LEAKAGE ABSTAIN_MIXED_OR_NON_NATIVE_COHORT
OVERTIME_WARMUP_PENDING
""".split())
WAIT = frozenset(("IDLE","NO_DUE_FIXTURE","P0_AUTO_NOT_STARTED",
    "P0_AUTO_HISTORY_READY_WAITING_WINDOW","P0_AUTO_CYCLE_BUSY",
    "P0_AUTO_CYCLE_COOLDOWN","P0_AUTO_WINDOW_CLOSED_OR_TOO_EARLY",
    "P0_AUTO_REVIEW_READY","P0_AUTO_FRESH_REVIEW_REUSED"))
GENERIC = frozenset(("REPORT_VALIDATION_FAILED","P0_PAIRED_SCENARIO_UNAVAILABLE",
    "P0_AUTO_SOURCE_FALLBACK","P0_AUTO_SOURCE_OR_ARCHIVE_BLOCKED",
    "P0_AUTO_ROSTER_EVIDENCE_INCOMPLETE"))
MARKET = frozenset(("NO_NATIVE_PRICE_RECEIPTS","NO_ADMITTED_NATIVE_LINES",
    "P0_NATIVE_PRICE_READMISSION_FAILED","NATIVE_RECEIPTS_READMITTED",
    "NO_FRESH_MATCHING_P0_PRICE"))
EVIDENCE = {
    "INCOMPLETE_AVAILABILITY_PLAYER_IDENTITY":"PLAYER_ID",
    "CONDITIONAL_ROTATION_UNKNOWN_IDENTITY":"PLAYER_ID",
    "AMBIGUOUS_PLAYER_DIRECTORY":"PLAYER_ID",
    "P0_REVIEW_EXPIRED_OR_CLOCK_INVALID":"FRESH_ROSTER",
    "P0_CURRENT_CANDIDATE_EXPIRED_BEFORE_PUBLICATION":"FRESH_ROSTER",
    "CURRENT_ROTATION_INPUT_EXPIRED":"FRESH_ROSTER",
    "P0_MOBILE_CANDIDATE_EXPIRED":"FRESH_ROSTER",
    "VALIDATED_FULL_MINUTE_PACKET_UNAVAILABLE":"MINUTE_PACKET",
    "UNRESOLVED_OR_SINGLE_SOURCE_PARTICIPATION":"PARTICIPATION",
    "UNCERTAIN_AVAILABILITY_NO_PLAYING_PROBABILITY_GUESS":"PARTICIPATION",
    "ABSENCE_REQUIRES_BOTH_SOURCE_OBSERVATIONS":"PARTICIPATION",
    "INSUFFICIENT_MATCHED_TEAM_PLAYER_HISTORY":"PLAYER_HISTORY",
    "INSUFFICIENT_NATIVE_ROTATION_HISTORY":"PLAYER_HISTORY",
    "CONDITIONAL_ROTATION_HISTORY_INCOMPLETE":"PLAYER_HISTORY",
    "NO_FRESH_MATCHING_P0_PRICE":"FRESH_BOUND_QUOTE",
    "ABSTAIN_INSUFFICIENT_FUTURE_EVIDENCE":"PROSPECTIVE_SAMPLE",
    "SHADOW_PROBABILITY_CELL_INSUFFICIENT":"PROBABILITY_CELL",
    "OVERTIME_WARMUP_PENDING":"READY_OT_MODEL",
}
UNKNOWN="REASON_NOT_RECORDED_OR_UNRECOGNIZED"


def codes(value):
    """Accept exact tokens or known colon-delimited chains, never free text."""
    if not isinstance(value,str) or len(value)>512:
        return ()
    parts=tuple(p.strip() for p in value.split(":"))
    if len(parts)>4 or not all(re.fullmatch("[A-Z][A-Z0-9_]{1,100}",p) for p in parts):
        return ()
    # An unknown token is never echoed. Preserve known wrapper if leaf absent.
    return tuple(dict.fromkeys(p for p in parts if p in KNOWN))


def exception_codes(exc):
    # OSError text can contain paths/credentials. Never read it here.
    if isinstance(exc,TimeoutError):return ("REPORT_TIMEOUT",)
    if isinstance(exc,OSError):return ("REPORT_FILE_ACCESS_OR_IO",)
    if isinstance(exc,(ValueError,RuntimeError)):return codes(str(exc))
    return ()


def _notice(layer,status,reasons,model,*,primary=None):
    reasons=tuple(dict.fromkeys(c for c in reasons if c in KNOWN or c in (
        UNKNOWN,"ARCHIVED_CANDIDATE_OBSERVED","S2_CONDITIONAL_CAUSE_NOT_RECORDED",
        "IDENTITY_UNMATCHED_OBSERVED","DIAGNOSTIC_RECORD_INCONSISTENT",
        "CANDIDATE_PIN_UNVERIFIED","CANDIDATE_NOT_LIVE_RECORD","CANDIDATE_ARCHIVE_EXPIRED",
        "PRICE_ROWS_EXPIRED","PRICE_ROWS_NOT_VERIFIED","REVIEW_ONLY_NOT_PROMOTED")))
    reason=primary or next((c for c in reversed(reasons) if c not in GENERIC),None) or (reasons[-1] if reasons else UNKNOWN)
    return dict(layer=layer,status=status,reason_code=reason,
                evidence=EVIDENCE.get(reason),selected_model=model,
                reason_chain=list(reasons or (reason,)))


def line(n):
    fields=[n["layer"],n["status"],n["reason_code"],
        "EVIDENCE="+(n["evidence"] or "UNKNOWN_OR_NOT_APPLICABLE"),
        "MODEL="+n["selected_model"]]
    other=[v for v in n["reason_chain"] if v!=n["reason_code"]]
    if other:fields.append("DETAIL="+",".join(other[:6]))
    return " | ".join(fields)


def background_notice(report):
    """Read the worker's actual status; no claim of fresh delivery or fallback."""
    status=report.get("status")
    reasons=list(codes(report.get("diagnostic_source_status")))+list(codes(report.get("reason")))
    for v in report.get("diagnostic_exception_codes") or ():
        reasons.extend(codes(v))
    if status in ("CANDIDATE_ARCHIVED","SAME_REVIEW_ALREADY_COMPUTED"):
        primary=report.get("primary")
        if status=="CANDIDATE_ARCHIVED" and primary in ("S0","S1","S2"):
            if report.get("s2_conditional") is True:
                return _notice("P0","ARCHIVED_S2_HELD",
                    [c for v in (report.get("diagnostic_gate_codes") or ()) for c in codes(v)] or
                    ["S2_CONDITIONAL_CAUSE_NOT_RECORDED"],primary+"_AT_CAPTURE")
            return _notice("P0","ARCHIVED",["ARCHIVED_CANDIDATE_OBSERVED"],primary+"_AT_CAPTURE")
        return _notice("P0","ARCHIVE_REUSED",["ARCHIVED_CANDIDATE_OBSERVED"],"NOT_REPORTED")
    if isinstance(status,str) and status in WAIT:
        return _notice("P0","WAIT",list(codes(status))+reasons,"NO_NEW_P0")
    source=report.get("source_failure")
    if isinstance(source,dict):
        http=source.get("http_status")
        if type(http) is int and http in (401,403,429):
            reasons.append("P0_AUTO_SOURCE_HTTP_"+str(http))
        reasons.extend(codes(source.get("status")))
    if any(type(report.get(k)) is int and report[k]>0 for k in ("unmatched_official","unmatched_espn")):
        reasons.append("IDENTITY_UNMATCHED_OBSERVED")
    reasons.extend(codes(report.get("official_code")))
    # Explicit exception leaf takes precedence over secondary observations.
    explicit=[c for c in codes(report.get("reason"))+tuple(
        c for v in (report.get("diagnostic_exception_codes") or ()) for c in codes(v))
        if c not in GENERIC]
    return _notice("P0","ABSTAIN" if status=="ABSTAIN" else "NO_NEW_CANDIDATE",
        list(codes(status))+reasons,"NO_NEW_P0",primary=explicit[-1] if explicit else (("P0_AUTO_SOURCE_HTTP_"+str(source["http_status"])) if isinstance(source,dict) and type(source.get("http_status")) is int and source["http_status"] in (401,403,429) else None))


def candidate_notices(wrapper,*,asof_utc):
    """Historical observations only; verify content pin, not scientific admission."""
    from core.team_identity import digest
    def bad(reason):
        return [_notice("P0","ABSTAIN",[reason],"NO_NEW_P0")]
    try:
        p=wrapper["payload"]; pin=wrapper["sha256"]
        if not isinstance(pin,str) or not re.fullmatch("[0-9a-f]{64}",pin) or digest(p)!=pin:
            return bad("CANDIDATE_PIN_UNVERIFIED")
        if p["format"]!="NBA_P0_CURRENT_ASSESSMENT_V1" or p["status"]!="ISOLATED_CURRENT_ASSESSMENT_NOT_ORIGINAL_FORECAST":
            return bad("CANDIDATE_NOT_LIVE_RECORD")
        if p["production_changed"] is not False or p["forecast_created"] is not False:
            return bad("DIAGNOSTIC_RECORD_INCONSISTENT")
        paired=p["paired"];gate=paired["gate"];primary=paired["primary"]
        held=paired["s2_conditional"];eligible=gate["eligible"]
        if (primary not in ("S0","S1","S2") or type(held) is not bool or
            type(eligible) is not bool or held==eligible or (primary=="S2")!=eligible
            or set(paired["scenarios"])!={"S0","S1","S2"}):
            return bad("DIAGNOSTIC_RECORD_INCONSISTENT")
        if any(type(x) is not int for x in (asof_utc,p["computed_at_utc"],p["fixture_start_utc"],paired["source_valid_until_utc"])):
            return bad("DIAGNOSTIC_RECORD_INCONSISTENT")
        if asof_utc<p["computed_at_utc"]:
            return bad("DIAGNOSTIC_RECORD_INCONSISTENT")
        if asof_utc>=min(p["fixture_start_utc"]-900,paired["source_valid_until_utc"]):
            return bad("CANDIDATE_ARCHIVE_EXPIRED")
        evidence=p["gate_evidence"]
        if primary=="S2" and evidence.get("full_minute_packet_present") is not True:
            return bad("DIAGNOSTIC_RECORD_INCONSISTENT")
        r=[c for v in gate["reasons"] for c in codes(v)]
        r.extend(codes(evidence.get("minute_packet_blocker")))
        out=[_notice("P0","ARCHIVED_S2_HELD" if held else "ARCHIVED",
            r or ["S2_CONDITIONAL_CAUSE_NOT_RECORDED" if held else "ARCHIVED_CANDIDATE_OBSERVED"],
            primary+"_AT_CAPTURE")]
        m=p["p0_market"];rows=m["rows"]
        if (m["scenario"]!=primary or m["sample_sha256"]!=p["primary_distribution"]["intervals"]["sample_sha256"]):
            out.append(_notice("MARKET","NO_PRICE",["PRICE_ROWS_NOT_VERIFIED","NO_FRESH_MATCHING_P0_PRICE"],"UNCHANGED"))
        elif not rows or not any(type(x.get("valid_until_utc")) is int and asof_utc<x["valid_until_utc"] for x in rows):
            reasons=list(codes(m.get("status"))) if m.get("status") in MARKET else []
            if rows:reasons.append("PRICE_ROWS_EXPIRED")
            out.append(_notice("MARKET","NO_PRICE",reasons+["NO_FRESH_MATCHING_P0_PRICE"],"UNCHANGED"))
        # No successful market or probability admission claimed by this reader.
        return out
    except (ValueError,KeyError,TypeError,AttributeError,OverflowError):
        return bad("DIAGNOSTIC_RECORD_INCONSISTENT")


def calibration_notice(report):
    status=report.get("status")
    r=list(codes(status))
    if status in ("CANDIDATE_FOR_MANUAL_REVIEW","MANUAL_REVIEW_ONLY"):
        return _notice("CALIBRATION","REVIEW_ONLY",r+["REVIEW_ONLY_NOT_PROMOTED"],"UNCHANGED")
    return _notice("CALIBRATION","NOT_CALIBRATED",r,"UNCHANGED")


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("kind",choices=("background","candidate","calibration"))
    parser.add_argument("--asof-utc",type=int)
    parser.add_argument("--json",action="store_true")
    a=parser.parse_args()
    if a.kind=="candidate" and a.asof_utc is None:parser.error("candidate requires --asof-utc")
    # stdin only; no archive scan or provider access.
    raw=sys.stdin.buffer.read(4*1024*1024+1)
    if len(raw)>4*1024*1024:parser.error("input budget exceeded")
    p=json.loads(raw)
    notices=([background_notice(p)] if a.kind=="background" else
             [calibration_notice(p)] if a.kind=="calibration" else candidate_notices(p,asof_utc=a.asof_utc))
    for n in notices:print(json.dumps(n,ensure_ascii=True) if a.json else line(n))


if __name__=="__main__":
    main()
