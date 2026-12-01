"""Bounded local evidence replay; exports counts, fixed codes and numeric evidence only.

No raw documents, player identifiers, bookmaker URLs or credentials leave this reader.
A successful replay means reproducibility, not prospective accuracy or eligibility.
"""
from collections import Counter
import hashlib
import json
from pathlib import Path
import tempfile
import time

from hybrid_engine.auto_audit_bridge import pin, number
from core.team_identity import digest

# Only these known, source-code-defined diagnostics may leave the process.
KNOWN = frozenset("""
CONFLICTING_PLAYER_STATUS_NO_MINUTE_GUESS UNCERTAIN_AVAILABILITY_NO_PLAYING_PROBABILITY_GUESS
ROSTER_SCAN_PARTIAL_BUDGET SOURCE_BODY_HASH_MISMATCH ROSTER_FIXTURE_OR_HASH_MISMATCH
PARSED_TABLE_ROWS_REQUIRE_ID_VERIFICATION PDF_DEPENDENCY_MISSING PDF_WORKER_RESOURCE_OR_PARSE_FAILURE
SOURCE_ROWS_MATCHED_NOT_MEDICALLY_VERIFIED NO_MATCHING_OFFICIAL_ROWS
PROVIDER_REPORTED_ERROR PROSPECTIVE_MINUTES_ARCHIVED EXISTING_MINUTES_REPLAY
PLAN_OR_SUBSCRIPTION_RESTRICTION_REPORTED SEASON_ERROR_REPORTED QUOTA_OR_RATE_LIMIT_REPORTED
CREDENTIAL_OR_AUTH_ERROR_REPORTED QUERY_PARAMETER_ERROR_REPORTED UNCLASSIFIED_PROVIDER_ERROR
VERIFIED_PROVIDER_SEASON EXACT_FIXTURE_MATCH_REQUIRED PREMATCH_FIXTURE_CROSSCHECKED
PRIMARY_PRICES_PRESENT_SECONDARY_DEFERRED FIXTURE_QUERY SEASON_DISCOVERY LEAGUE_DISCOVERY
NO_VERIFIED_OVERTIME_SIMULATION_PATHS NO_APPROVED_DISJOINT_CALIBRATION
SETTLEMENT_RULE_UNVERIFIED LEGACY_PRICE_CONTEXT_MISSING MARKET_DURABLE_COMMIT_MISSING
MARKET_PREMATCH_COMMIT_CLOCK VERIFIED_CONTRACT_PROBABILITIES_REQUIRED
CONTRACT_SAMPLE_EVIDENCE_MISSING CANDIDATE_PUBLICATION_NOT_VERIFIED
ORIGINAL_SAMPLE_NOT_VERIFIED STALE_OR_UNAVAILABLE_PRICE MARKET_ROW_VALIDATION_FAILED
OVERTIME_RESEARCH_SAMPLE_PIN_MISMATCH CONTRACT_PROBABILITY_REPLAY_MISMATCH
PRICE_CAPTURE_OBSERVATION_MISMATCH PRICE_CAPTURE_QUOTE_MISMATCH
CONFIGURED_SETTLEMENT_RULES_INVALID SETTLEMENT_RULE_SCOPE_OR_PIN_MISMATCH
NO_DISTINCT_DIRECTION NON_PREMATCH_REVIEW
BLOCKED UNAVAILABLE RESEARCH_SCENARIOS_ONLY UNWEIGHTED_CONDITIONAL_SCORE_SCENARIOS
UNCERTAIN_PLAYER_WITHOUT_POSITIVE_HISTORY CONDITIONAL_UNSEEN_PLAYER_HISTORY
CONDITIONAL_FITTED_ROTATION_NOT_READY CONDITIONAL_SCORE_BINDING_OR_CLOCK
CONDITIONAL_SCORE_WINDOW_CLOSED CONDITIONAL_SCENARIO_COUNT_LIMIT
NO_FEASIBLE_CONDITIONAL_SCORE_SCENARIO INSUFFICIENT_REPLACEMENT_HISTORY
CURRENT_PLAYER_WITHOUT_PRIOR_ROTATION_HISTORY INCOMPLETE_AVAILABILITY_PLAYER_IDENTITY
""".split())


def code(value):
    return value if isinstance(value, str) and value in KNOWN else "OTHER_OR_UNRECOGNIZED"


def read(root, path, maximum=2*1024*1024):
    if (path.is_symlink() or not path.is_file() or not path.resolve().is_relative_to(root)
            or path.stat().st_size>maximum):
        raise ValueError("ARCHIVE_PATH_OR_SIZE")
    return json.loads(path.read_text())


def wrapper(root,path,maximum=2*1024*1024):
    w=read(root,path,maximum)
    if digest(w["payload"])!=w["sha256"]:
        raise ValueError("ARCHIVE_PIN_MISMATCH")
    return w


def choose(rows,now):
    """One next game and one recent final; rotate across the nearest four of each."""
    # Deduplicate model rows so rotating the slot does not repeatedly select the same fixture.
    unique={}
    for row in sorted(rows,key=lambda r:(r.get("first_archived_at_utc") or 0,r.get("model_digest") or "")):
        unique.setdefault(row["fixture_id"],row)
    rows=list(unique.values())
    upcoming=sorted((r for r in rows if r["fixture_start_utc"]>now and r["actual"] is None),
                    key=lambda r:(r["fixture_start_utc"],r["fixture_id"]))[:4]
    final=sorted((r for r in rows if r["actual"] is not None),
                 key=lambda r:(-r["fixture_start_utc"],r["fixture_id"]))[:4]
    # Fixed half-hour slot avoids a manual choice and eventually visits all four.
    slot=now//1800
    return [pool[slot%len(pool)] for pool in (upcoming,final) if pool]


def scan_latest(root,folders,pattern,targets,identity,clock,*,limit=20000,budget=45,maximum=1024*1024):
    began=time.monotonic();count=0;bad=0;latest={}
    for folder in folders:
        for path in folder.glob(pattern):
            if count>=limit or time.monotonic()-began>=budget:
                return latest,dict(scanned=count,rejected=bad,complete=False)
            count+=1
            try:
                w=read(root,path,maximum);p=w["payload"];fid=identity(p)
                if fid not in targets:continue
                if digest(p)!=w["sha256"]:raise ValueError("ARCHIVE_PIN_MISMATCH")
                stamp=clock(p)
                if type(stamp) is not int or stamp<=0:raise ValueError("ARCHIVE_CLOCK")
                if fid not in latest or (stamp,w["sha256"])>latest[fid][:2]:
                    latest[fid]=(stamp,w["sha256"],path,p)
            except Exception:
                bad+=1
    return latest,dict(scanned=count,rejected=bad,complete=True)


def roster(root,entry,row):
    from hybrid_engine.current_roster import pdf_extract
    stamp,pin_value,path,p=entry
    if (path.stem!="review-"+pin_value or
        p.get("provider_fixture_ids")!=row["provider_fixture_ids"] or
        p.get("original_snapshot_sha256")!=row["snapshot_sha256"] or
        not 0<stamp<row["fixture_start_utc"]):
        raise ValueError("ROSTER_FIXTURE_OR_HASH_MISMATCH")
    out=dict(status="LOCAL_REVIEW_PIN_MATCHED",review_sha256=pin_value,
        observed_at_utc=stamp,official_code=code(p.get("official_code")),
        valid_until_utc=number(p.get("valid_until_utc")),raw_matched=0,raw_failed=0,
        pdf_replay=[],unmapped_observations=0,conflicting_status_players=0,
        uncertain_status_players=0)
    groups={}
    for r in p.get("records",[]):
        if not r.get("player_id"):
            out["unmapped_observations"]+=1;continue
        groups.setdefault((r.get("team_id"),r["player_id"]),set()).add(r.get("status"))
    out["conflicting_status_players"]=sum(len(s)>1 and bool(s&{"Out","Suspended"}) for s in groups.values())
    out["uncertain_status_players"]=sum(bool(s&{"Day-To-Day","Probable","Questionable","Doubtful"}) for s in groups.values())
    for s in p.get("sources",[]):
        try:
            raw=read(root,path.parent/("source-"+digest(s)+".json"),16*1024*1024)
            body=bytes.fromhex(raw["body_hex"])
            if (hashlib.sha256(body).hexdigest()!=s["body_sha256"] or
                {k:v for k,v in raw.items() if k!="body_hex"}!=s):
                raise ValueError("SOURCE_BODY_HASH_MISMATCH")
            out["raw_matched"]+=1
            if body.startswith(b"%PDF-"):
                with tempfile.TemporaryDirectory() as tmp:
                    pdf=Path(tmp)/"report.pdf";pdf.write_bytes(body)
                    parsed=pdf_extract(pdf,deadline=time.monotonic()+12)
                out["pdf_replay"].append(dict(sha256=pin(s["body_sha256"]),
                    status=code(parsed.get("status")),rows=len(parsed.get("rows",[]))))
        except Exception:
            out["raw_failed"]+=1
    return out


def minutes(root,entry,row):
    from hybrid_engine.player_minutes import MinutesArchive
    from hybrid_engine.player_inputs import validate_witness
    _,_,path,_=entry
    pub=MinutesArchive(path.parent).read(path)
    r=validate_witness(pub,root/"player-shadow")
    if r["fixture_id"]!=row["fixture_id"] or r["fixture_start_utc"]!=row["fixture_start_utc"]:
        raise ValueError("MINUTES_FIXTURE_CONFLICT")
    return dict(status="EXACT_WITNESS_REPLAY_MATCHED",sha256=pin(pub["projection"]["sha256"]),
        first_archived_at_utc=pub["first_archived_at_utc"],generated_at_utc=r["generated_at_utc"],
        home_minutes=sum(x["expected_minutes"] for x in r["home"]),
        away_minutes=sum(x["expected_minutes"] for x in r["away"]),
        home_players=len(r["home"]),away_players=len(r["away"]))


def rotation(root,entries,row):
    from hybrid_engine.rotation_premium import replay_paths,replay_full_with_overtime
    from hybrid_engine.player_inputs import load_snapshot
    if not entries:return dict(status="NOT_ARCHIVED")
    entry=max(entries,key=lambda e:e[:3]);p=entry[3]
    paths=replay_paths(root/"player-shadow",entry)
    out=dict(status="EXACT_SIMULATION_REPLAY_MATCHED",sha256=pin(entry[2]),
        scenarios=len(paths),mean_quarters=paths.mean(axis=0).tolist(),
        player_rotation_input=p.get("rotation_input_sha256") is not None,
        overtime_status="NOT_ARCHIVED")
    if row["actual"] is not None:
        out["total_error"]=float(paths.sum(axis=(1,2)).mean()-sum(row["actual"]))
    if p.get("overtime_research"):
        try:
            snapshot=load_snapshot(root/"live-nba/nba-hybrid.sqlite",row["fixture_id"],verified_row=row)
            full=replay_full_with_overtime(entry,snapshot,paths)
            if full is not None:
                out.update(overtime_status="EXACT_OVERTIME_REPLAY_MATCHED",full_score_mean=full.mean(axis=0).tolist())
        except Exception:
            out["overtime_status"]="OVERTIME_REPLAY_FAILED"
    return out


def assessment(registry,p,row):
    from hybrid_engine.assessment_storage import decode_paths
    from hybrid_engine.distributions import Forecast
    from hybrid_engine.intervals import prediction_intervals
    from hybrid_engine.overtime_market_input import replay
    import numpy as np
    if p["original_snapshot_sha256"]!=row["snapshot_sha256"]:
        raise ValueError("ASSESSMENT_ORIGINAL_PIN")
    ref=next(a for a in p["assets"] if a["file"].startswith("joint-paths-"))
    asset=registry.read_asset(ref);q=p["candidate"];samples=decode_paths(asset)
    forecast=Forecast(q["model"],np.asarray(q["quarters"]),samples=samples,metadata=q["metadata"])
    if asset["summary"]!=q or prediction_intervals(forecast)!=p["intervals"]:
        raise ValueError("ASSESSMENT_PATH_PIN")
    out=dict(status="ARCHIVED_PATH_INTERVAL_REPLAY_MATCHED",sha256=digest(p),
        generated_at_utc=p["prediction_generated_at_utc"],scenarios=len(samples),
        mean_quarters=samples.mean(axis=0).tolist(),overtime_status="NOT_ARCHIVED")
    if row["actual"] is not None:
        out["total_error"]=float(samples.sum(axis=(1,2)).mean()-sum(row["actual"]))
    if asset.get("overtime_research"):
        try:
            ot=replay(asset["overtime_research"],p["fixture"],samples,
                      regulation_issued_utc=p["prediction_generated_at_utc"])
            out.update(overtime_status="EXACT_OVERTIME_REPLAY_MATCHED",
                       full_score_mean=(samples.sum(axis=1)+ot).mean(axis=0).tolist())
        except Exception:
            out["overtime_status"]="OVERTIME_REPLAY_FAILED"
    return out


def native_quote_counts(observations):
    counts=Counter()
    for o in observations:
        for q in o["payload"]["quotes"]:
            part=q["period"];kind=q["market"]
            if part in ("FULL","1H","2H","1Q","2Q","3Q","4Q") and kind in ("TOTAL","WINNER","HOME_HANDICAP","HOME","AWAY"):
                counts[part+"/"+kind]+=1
    return counts


def market(root,row,bridge,now):
    from hybrid_engine.current_market_review import fixture_journal_directory
    from hybrid_engine.market_direction_results import audit_batch,candidate_checker
    from hybrid_engine.provider_bridge import odds_observations,requested_market_keys,CORE_MARKETS,EXTRA_MARKETS,native_market_coverage
    from hybrid_engine.provider_identity import archived_price_clock
    base=root/"current-market-reviews";fid=row["fixture_id"]
    files=set(base.glob("review-*.json"))|set(fixture_journal_directory(base,"NBA",fid).glob("review-*.json"))
    if len(files)>1024:return dict(status="MARKET_SCAN_BUDGET")
    latest=None;rejected=0
    for path in files:
        try:
            w=wrapper(root,path);p=w["payload"]
            if not p.get("reviews") or p["reviews"][0]["fixture"]["fixture_id"]!=fid:continue
            manifest={k:v for k,v in p.items() if k not in ("recorded_at_utc","record_class","eligible_for_current_prematch_metrics")}
            if digest(manifest)!=w["manifest_sha256"] or path.stem!="review-"+w["manifest_sha256"]:
                raise ValueError("MARKET_MANIFEST_PIN")
            if latest is None or (p["decision_utc"],w["sha256"])>latest[:2]:
                latest=(p["decision_utc"],w["sha256"],path,w)
        except Exception:rejected+=1
    if latest is None:return dict(status="NOT_ARCHIVED_OR_INVALID",rejected_files=rejected)
    stamp,sha,path,w=latest;p=w["payload"]
    out=dict(status="LOCAL_MARKET_BATCH_PIN_MATCHED",sha256=sha,decision_utc=stamp,
        native_observations_verified=0,contract_rows_verified=0,contract_exclusions={},rejected_files=rejected)
    # Coverage and native quote evidence remain independent of contract eligibility.
    requested=set();returned=set();seen={};counts=Counter()
    allowed=set(CORE_MARKETS)|set(EXTRA_MARKETS)
    try:
        for v in p["reviews"]:
            s=v["source"];pair=(s["event_clock_binding"]["payload"]["discovery_receipt_sha256"],s["receipt_sha256"])
            if pair not in seen:
                discovery,detail=(bridge.read_receipt(x) for x in pair)
                with archived_price_clock(stamp):
                    obs,_=odds_observations(detail,p["native_price_context"],discovery=discovery)
                coverage=native_market_coverage(detail["document"],sorted(requested_market_keys(detail)),obs)
                requested.update(set(coverage["requested"])&allowed);returned.update(set(coverage["returned"])&allowed)
                seen[pair]={o["sha256"] for o in obs}
                out["native_observations_verified"]+=len(obs)
                counts.update(native_quote_counts(obs))
            if v["observation_sha256"] not in seen[pair]:
                raise ValueError("PRICE_CAPTURE_OBSERVATION_MISMATCH")
        out.update(native_coverage_status="NATIVE_PRICE_RECEIPTS_REPARSED",
            requested=sorted(requested),returned=sorted(returned),not_returned=sorted(requested-returned),
            admitted_quote_counts=dict(counts))
    except Exception:
        out["native_coverage_status"]="NATIVE_PRICE_REPLAY_FAILED"
        out["native_observations_verified"]=0
    try:
        rows,excluded=audit_batch(path,bridge,[row],candidate_lookup=candidate_checker(None,root),
                                  now=now,allow_pending=True,packet=w)
        out["contract_rows_verified"]=len(rows)
        safe=Counter()
        for k,v in excluded.items():safe[code(k)]+=v
        out["contract_exclusions"]=dict(safe)
        out["contract_status"]="REPLAY_COMPLETED_WITH_EXCLUSIONS" if excluded else "REPLAY_COMPLETED"
    except Exception as e:
        out.update(contract_status="CONTRACT_REPLAY_BLOCKED",contract_reason=code(str(e)))
    return out


def secondary(entry,bridge):
    from hybrid_engine.provider_diagnostics import failure
    stamp,sha,path,p=entry
    if path.stem!="provider-"+sha or p.get("format")!="ISOLATED_PROVIDER_REVIEW_V1":
        raise ValueError("PROVIDER_REPORT_PIN")
    r=p.get("providers",{}).get("API_BASKETBALL") or {}
    out=dict(status=code(r.get("status")),operation=code(r.get("operation")),
             evaluated_at_utc=stamp,report_sha256=sha,receipt_verified=False,
             season_status=code((r.get("season_selection") or {}).get("status")))
    if r.get("source_pin"):
        receipt=bridge.read_receipt(r["source_pin"])
        out["receipt_verified"]=True
        if r.get("status")=="PROVIDER_REPORTED_ERROR":
            actual=failure(receipt,r.get("operation"))
            out["error_codes"]=sorted(set(code(c) for c in actual["error_codes"]))
            out["error_classification_matched"]=actual["error_codes"]==r.get("error_codes")
    if (r.get("season_selection") or {}).get("catalog_source_pin"):
        bridge.read_receipt(r["season_selection"]["catalog_source_pin"])
        out["season_catalog_receipt_verified"]=True
    return out


def collect(root):
    from hybrid_engine.runtime_reports import RuntimeLedgerReports
    from hybrid_engine.rotation_report import records
    from hybrid_engine.paired_archive_audit import protocols,ReadOnlyAssessments
    from hybrid_engine.provider_bridge import ProviderBridge
    now=int(time.time());ledger=root/"live-nba/nba-hybrid.sqlite";shadow=root/"player-shadow"
    native=RuntimeLedgerReports(ledger).read("NBA",summarize=False)
    if native["status"]!="VERIFIED_LIVE_REPORT":return dict(status="LEDGER_NOT_VERIFIED")
    selected=choose(native["forecasts"],now);targets={r["fixture_id"]:r for r in selected}
    out=dict(status="BOUNDED_LOCAL_REPLAY_WITH_EXPLICIT_GAPS",observed_at_utc=now,
             selection="ROTATING_ONE_UPCOMING_ONE_RECENT_FINAL",cases=[],scans={},
             calibrated=False,production_changed=False)
    if not targets:return out
    latest,out["scans"]["roster"]=scan_latest(root,[root/"current-roster",shadow/"current-roster"],
        "review-*.json",targets,lambda p:p.get("fixture_id"),lambda p:p["observed_at_utc"])
    mins,out["scans"]["minutes"]=scan_latest(root,[shadow/"minutes"],"minutes-*.json",targets,
        lambda p:p["projection"]["payload"]["fixture_id"],lambda p:p["first_archived_at_utc"])
    collections,out["scans"]["collection"]=scan_latest(root,[shadow],"collection-*.json",targets,
        lambda p:p.get("fixture_id"),lambda p:p["evaluated_at_utc"])
    conditional,out["scans"]["conditional_score"]=scan_latest(root,[shadow],
        "conditional-score-*.json",targets,lambda p:p.get("fixture_id"),lambda p:p["generated_at_utc"],
        maximum=8*1024*1024)
    providers={};provider_root=root/"provider-evidence"
    for pattern in ("provider-*.json","segments/??/provider-*.json"):
        found,scan=scan_latest(root,[provider_root],pattern,targets,
            lambda p:p.get("fixture_id") if p.get("format")=="ISOLATED_PROVIDER_REVIEW_V1" and p.get("providers",{}).get("API_BASKETBALL") else None,
            lambda p:p["evaluated_at_utc"],limit=8192,budget=12,maximum=3*1024*1024)
        out["scans"]["provider_"+("segmented" if pattern.startswith("segments") else "legacy")]=scan
        for fid,entry in found.items():
            if fid not in providers or entry[:2]>providers[fid][:2]:providers[fid]=entry
    try:
        rotations,excluded,_=records(shadow,ledger,now=now,include_minute_updates=True)
        out["rotation_reader_exclusions"]=sum(excluded.values())
    except Exception:
        rotations=None
    assessments={};assessment_failed=False
    try:
        for family,folder in protocols(root):
            if family!="current-assessment":continue
            registry=ReadOnlyAssessments(folder/"records")
            for item in registry.records():
                p=item["payload"];fid=p["fixture"]["canonical_id"]
                if fid not in targets:continue
                k=p["prediction_generated_at_utc"]
                if fid not in assessments or k>assessments[fid][0]:
                    assessments[fid]=(k,registry,p)
    except Exception:assessment_failed=True
    # Use the same archived public rule evidence as MAIN_STAGING, without
    # calling configured(public_directory=...), which may adopt/write a proof.
    from hybrid_engine.settlement_rules import RuleBook
    from hybrid_engine.public_nba_settlement import PublicNbaSettlement
    bridge=ProviderBridge(None,root/"provider-evidence",
        rule_book=RuleBook(public=PublicNbaSettlement(root/"public-nba-settlement")))
    for fid,row in targets.items():
        case=dict(fixture_id=fid,provider_numeric_ids=[x for x in row["provider_fixture_ids"] if x.isascii() and x.isdigit()],
                  original_snapshot_sha256=row["snapshot_sha256"],actual=row["actual"],prediction=row["prediction"])
        for name,fn,present in (
            ("roster",lambda:roster(root,latest[fid],row),fid in latest),
            ("minutes",lambda:minutes(root,mins[fid],row),fid in mins),
            ("rotation",lambda:rotation(root,[e for e in rotations if e[4]["fixture_id"]==fid],row),rotations is not None),
            ("assessment",lambda:assessment(assessments[fid][1],assessments[fid][2],row),fid in assessments),
            ("market",lambda:market(root,row,bridge,now),True),
            ("secondary_provider",lambda:secondary(providers[fid],bridge),fid in providers)):
            try:case[name]=fn() if present else dict(status="NOT_FOUND_OR_READER_INCOMPLETE")
            except Exception as e:case[name]=dict(status="REPLAY_FAILED",reason=code(str(e)))
        if fid in collections:
            p=collections[fid][3]
            case["collection"]=dict(status=code(p.get("status")),reason=code(p.get("reason")),
                                    evaluated_at_utc=number(p.get("evaluated_at_utc")),
                                    conditional_score_status=code((p.get("conditional_score") or {}).get("status")),
                                    conditional_score_reason=code((p.get("conditional_score") or {}).get("reason")),
                                    conditional_rotation_status=code((p.get("conditional_rotation") or {}).get("status")),
                                    conditional_rotation_unseen_players={
                                        side: number(((p.get("conditional_rotation") or {}).get("teams") or {}).get(side,{}).get("unseen_players"))
                                        for side in ("home","away")})
        else:case["collection"]=dict(status="NOT_FOUND_OR_READER_INCOMPLETE")
        if fid in conditional:
            try:
                stamp,sha,path,p=conditional[fid]
                if (path.stem!="conditional-score-"+sha or p["original_snapshot_sha256"]!=row["snapshot_sha256"]
                    or not stamp<=path.stat().st_mtime< p["valid_until_utc"]<=row["fixture_start_utc"]
                    or p.get("availability_probability") is not None or p.get("production_enabled") is not False):
                    raise ValueError("CONDITIONAL_SCORE_PIN_OR_CLOCK")
                scored=[v for v in p["cases"] if v["status"]=="SCORED"]
                values=[number(v["scores"]["total"]) for v in scored]
                if not values or None in values:raise ValueError("CONDITIONAL_SCORE_VALUES")
                case["conditional_score"]=dict(status="LOCAL_CONDITIONAL_RECEIPT_PIN_MATCHED_NOT_REPLAYED",
                    sha256=sha,scored=len(scored),blocked=len(p["cases"])-len(scored),
                    total_range=[min(values),max(values)],calibrated=False)
            except Exception:case["conditional_score"]=dict(status="CONDITIONAL_RECEIPT_INVALID")
        else:case["conditional_score"]=dict(status="NOT_FOUND_OR_READER_INCOMPLETE")
        out["cases"].append(case)
    out["assessment_scan_complete"]=not assessment_failed
    return out


def main():
    import argparse
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-directory",type=Path,required=True)
    a=parser.parse_args()
    print(json.dumps(collect(a.data_directory.resolve(strict=True)),allow_nan=False,separators=(",",":")))


if __name__=="__main__":
    main()
