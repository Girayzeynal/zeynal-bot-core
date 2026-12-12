"""Explicit offline collection of prospective NBA player inputs; ledger is read-only."""
import argparse
from collections import Counter,defaultdict
import hashlib
import json
import math
from pathlib import Path
import sqlite3
import time

from core.team_identity import digest
from hybrid_engine.boxes import collect_boxes,publish_json
from hybrid_engine.current_roster import CurrentRosterReview,context_for,PREFIX,roster_ids,review_diagnostics
from hybrid_engine.data import Abstain,local_path
from hybrid_engine.player_minutes import MinutesArchive,projection
from hybrid_engine.prediction_audit import audit_snapshot
from ledger_reports import LedgerReports
from live_analysis_ledger import LiveAnalysisLedger


def assess_player_input_eligibility(records, *, fixture_id, prediction_generated_at_utc,
                                    fixture_start_utc, home_team_id, away_team_id):
    """Fail-closed admission gate for live model inputs.

    Only source-attributed official OUT/DOUBTFUL observations with matching
    fixture/team identity, pre-prediction clocks, and explicit rotation/minute
    evidence are admitted. Headlines and registration-only evidence are never
    model inputs.
    """
    rejected = []
    accepted = {"home": [], "away": []}
    s2_evidence = False
    valid_clock = (type(prediction_generated_at_utc) is int and
                   type(fixture_start_utc) is int and
                   0 < prediction_generated_at_utc < fixture_start_utc)
    if not valid_clock:
        return dict(eligible=False, status="UNVERIFIED_NO_PLAYER_INPUTS",
                    reason="INVALID_FIXTURE_OR_PREDICTION_CLOCK", players=accepted,
                    signals={"S1": False, "S2": False, "S0_CAL": False})
    team_sides = {str(home_team_id): "home", str(away_team_id): "away"}
    for index, row in enumerate(records or []):
        reason = None
        if isinstance(row, dict):
            status_hash = row.get("status_source_sha256")
            s2_evidence = s2_evidence or (
                row.get("model_input") is True and row.get("source_verified") is True
                and row.get("source_type") == "OFFICIAL"
                and row.get("fixture_id") == fixture_id
                and str(row.get("team_id")) in team_sides
                and str(row.get("status", "")).upper() in ("OUT", "DOUBTFUL")
                and type(row.get("published_at_utc")) is int
                and type(row.get("observed_at_utc")) is int
                and 0 < row["published_at_utc"] <= row["observed_at_utc"] <= prediction_generated_at_utc
                and isinstance(status_hash, str) and len(status_hash) == 64
                and all(c in "0123456789abcdef" for c in status_hash.lower())
                and isinstance(row.get("status_source_url"), str)
                and row["status_source_url"].startswith("https://")
            )
        if not isinstance(row, dict):
            reason = "RECORD_NOT_OBJECT"
        elif row.get("model_input") is not True:
            reason = "MODEL_INPUT_NOT_EXPLICITLY_ENABLED"
        elif row.get("source_verified") is not True or row.get("source_type") != "OFFICIAL":
            reason = "OFFICIAL_SOURCE_NOT_VERIFIED"
        elif row.get("fixture_id") != fixture_id:
            reason = "FIXTURE_ID_MISMATCH"
        elif str(row.get("team_id")) not in team_sides:
            reason = "TEAM_ID_MISMATCH"
        elif str(row.get("status", "")).upper() not in ("OUT", "DOUBTFUL"):
            reason = "STATUS_NOT_ADMISSIBLE"
        elif any(type(row.get(k)) is not int for k in
                 ("published_at_utc", "observed_at_utc", "rotation_observed_at_utc")):
            reason = "EVIDENCE_CLOCK_MISSING"
        elif not (0 < row["published_at_utc"] <= row["observed_at_utc"] <=
                  row["rotation_observed_at_utc"] <= prediction_generated_at_utc):
            reason = "EVIDENCE_AFTER_PREDICTION_OR_CLOCK_ORDER_INVALID"
        elif row.get("rotation_verified") is not True:
            reason = "ROTATION_NOT_VERIFIED"
        elif not isinstance(row.get("status_source_sha256"), str) or len(row["status_source_sha256"]) != 64 or any(c not in "0123456789abcdef" for c in row["status_source_sha256"].lower()):
            reason = "STATUS_SOURCE_PIN_MISSING"
        elif not isinstance(row.get("status_source_url"), str) or not row["status_source_url"].startswith("https://"):
            reason = "OFFICIAL_STATUS_SOURCE_URL_MISSING"
        elif type(row.get("minutes")) not in (int, float) or not math.isfinite(row["minutes"]) or not 0 < row["minutes"] <= 48:
            reason = "EXPECTED_MINUTES_MISSING_OR_INVALID"
        elif type(row.get("points_per_minute")) not in (int, float) or not math.isfinite(row["points_per_minute"]) or row["points_per_minute"] < 0:
            reason = "POINTS_PER_MINUTE_MISSING_OR_INVALID"
        elif type(row.get("replacement_rate")) not in (int, float) or not math.isfinite(row["replacement_rate"]) or not 0 <= row["replacement_rate"] <= 1:
            reason = "REPLACEMENT_RATE_MISSING_OR_INVALID"
        elif row.get("replacement_rate_method") != "SIX_GAME_NONSTARTER_POINTS_PER_MINUTE_RATIO_PROXY":
            reason = "REPLACEMENT_RATE_METHOD_UNVERIFIED"
        elif not isinstance(row.get("rotation_source_sha256"), str) or len(row["rotation_source_sha256"]) != 64 or any(c not in "0123456789abcdef" for c in row["rotation_source_sha256"].lower()):
            reason = "ROTATION_SOURCE_PIN_MISSING"
        elif row.get("status", "").upper() == "DOUBTFUL" and (
                type(row.get("availability_probability")) not in (int, float) or
                not math.isfinite(row["availability_probability"]) or
                not 0 <= row["availability_probability"] <= 1):
            reason = "DOUBTFUL_PROBABILITY_MISSING"
        if reason:
            rejected.append(dict(index=index, reason=reason))
            continue
        if any(k in row and (type(row[k]) not in (int, float) or not math.isfinite(row[k]) or not 0 <= row[k] <= 1)
               for k in ("usage_share", "assist_load_share", "replacement_rate", "q2_bench_factor", "q4_fatigue_factor")):
            rejected.append(dict(index=index, reason="ROTATION_FEATURE_OUT_OF_RANGE"))
            continue
        side = team_sides[str(row["team_id"])]
        accepted[side].append({k: row[k] for k in (
            "status", "minutes", "points_per_minute", "usage_share",
            "assist_load_share", "availability_probability", "replacement_rate",
            "q2_bench_factor", "q4_fatigue_factor", "player"
        ) if k in row})
    eligible = bool(accepted["home"] or accepted["away"])
    return dict(eligible=eligible,
                status="VERIFIED_PLAYER_INPUTS_ELIGIBLE" if eligible else "UNVERIFIED_NO_PLAYER_INPUTS",
                reason=None if eligible else (rejected[0]["reason"] if rejected else "NO_PLAYER_RECORDS"),
                players=accepted, rejected=rejected,
                signals={"S1": eligible, "S2": s2_evidence, "S0_CAL": False})




def load_snapshot(ledger,fixture_id):
    path=local_path(ledger)
    report=LedgerReports(path).read('NBA',fixture_id)
    rows=report.get('forecasts',[])
    if len(rows)!=1: raise ValueError('EXACTLY_ONE_ARCHIVED_NBA_MODEL_REQUIRED')
    row=rows[0]
    with sqlite3.connect(path.as_uri()+'?mode=ro',uri=True,timeout=.2) as db:
        db.execute('PRAGMA query_only=ON')
        raw,pin=db.execute('SELECT payload,sha256 FROM live_analysis_snapshots WHERE league=? AND fixture_id=? AND model_digest=?',
            ('NBA',row['fixture_id'],row['model_digest'])).fetchone()
    return LiveAnalysisLedger._decode(raw,pin,expected=('NBA',row['fixture_id'],row['model_digest']))


def collect(snapshot,assets,directory,*,reviewer=None,box_collector=collect_boxes):
    root=local_path(directory); root.mkdir(parents=True,exist_ok=True)
    now=int(time.time()); before=digest(snapshot)
    result=dict(format='PLAYER_INPUT_COLLECTION_V1',fixture_id=snapshot['fixture_id'],
        provider_fixture_ids=snapshot['provider_fixture_ids'],evaluated_at_utc=now,status='BLOCKED',reason=None,
        original_snapshot_sha256=before,projection=None,forecast_changed=False,online_training=False,
        actual_telegram_delivery_verified=False,production_changed=False)
    try:
        prior=[p for p in MinutesArchive(root/'minutes').first() if p['projection']['payload']['fixture_id']==snapshot['fixture_id']]
        if prior:
            old=prior[0]
            if old['projection']['payload']['original_snapshot_sha256']!=before:
                raise ValueError('PLAYER_MINUTES_LINKED_TO_DIFFERENT_ORIGINAL_FORECAST')
            result.update(status='EXISTING_MINUTES_REPLAY',projection=old['projection']['sha256'],
                first_archived_at_utc=old['first_archived_at_utc'],new_record=False)
            return result
        if now>=snapshot['fixture_start_utc']: raise Abstain('MATCH_STARTED_NO_PLAYER_INPUT_BACKFILL')
        audit_snapshot(snapshot,assets)
        ref=snapshot['input_asset']; path=local_path(Path(assets)/ref['file'])
        if path.parent!=local_path(assets): raise ValueError('PLAYER_INPUT_ASSET_PATH')
        cut=json.loads(path.read_text())
        if digest(cut)!=ref['sha256']: raise ValueError('PLAYER_INPUT_ASSET_PIN')
        context=context_for(snapshot)
        service=reviewer or CurrentRosterReview(root/'current-roster',report_archive=root.parent/'official-reports')
        review=service.review(context)
        result['roster_diagnostics']=review_diagnostics(review)
        if review['status']!='CURRENT_SOURCE_OBSERVATIONS': raise Abstain('CURRENT_ROSTER_SOURCE_REVIEW_REQUIRED')
        rosters={}; deadline=time.monotonic()+30
        for side in ('home','away'):
            team=context[side]['provider_id']
            r=service._get(PREFIX+'teams/'+team+'/roster?season='+context['season'][-4:],deadline)
            document=json.loads(r['body'])
            ids=roster_ids(document,dict(id=team,name=context[side]['official_name']),context['season'])
            if len(ids)!=len(document['athletes']): raise Abstain('AMBIGUOUS_ROSTER_DIRECTORY')
            rosters[side]=dict(team_id=team,season=context['season'],players=sorted(ids.values()),
                observed_at_utc=r['observed_at_utc'],source_sha256=r['body_sha256'])
        targets={}
        for side in ('home','away'):
            team=context[side]['provider_id']
            history=[r for r in cut['history'] if team in (r['home_team_id'],r['away_team_id']) and
                r['fixture_id']!=context['fixture_id'] and r['fixture_start_utc']<now and
                r['periods'] and len(r['periods']['home'])==len(r['periods']['away'])==4]
            history=sorted(history,key=lambda r:(r['fixture_start_utc'],r['fixture_id']))[-6:]
            if len(history)<6: raise Abstain('SIX_PREVIOUS_REGULATION_GAMES_REQUIRED')
            for row in history: targets[row['fixture_id']]=row
        box_dir=root/'past-boxes'; box_dir.mkdir(exist_ok=True)
        _,collected=box_collector([[r] for r in targets.values()],box_dir,workers=1,interval=.1)
        boxes,failures=collected['games'],collected['failures']
        if failures or len(boxes)!=len(targets): raise Abstain('INCOMPLETE_NATIVE_PAST_PLAYER_BOXES')
        generated=int(time.time())
        packet=projection(context,review,rosters,boxes,generated_at_utc=generated)
        bundle=dict(format='PLAYER_MINUTES_INPUT_WITNESSES_V1',context=context,review=review,rosters=rosters,
            boxes=boxes,original_cut_sha256=ref['sha256'],projection_sha256=packet['sha256'])
        witness=root/('inputs-'+packet['sha256']+'.json')
        publish_json(witness,dict(payload=bundle,sha256=digest(bundle)))
        publication,created=MinutesArchive(root/'minutes').record(packet)
        result.update(status='PROSPECTIVE_MINUTES_ARCHIVED',reason=None,projection=packet['sha256'],
            first_archived_at_utc=publication['first_archived_at_utc'],new_record=created,
            source_input_sha256=digest(bundle))
    except (ValueError,KeyError,TypeError,OSError,sqlite3.Error) as exc:
        reason=str(exc)
        result['reason']=reason if reason.replace('_','').isalnum() and len(reason)<=100 else 'PLAYER_INPUT_SOURCE_OR_ARCHIVE_UNAVAILABLE'
    if digest(snapshot)!=before: raise ValueError('ORIGINAL_FORECAST_MUTATED')
    result['completed_at_utc']=int(time.time())
    publish_json(root/('collection-'+digest(result)+'.json'),dict(payload=result,sha256=digest(result)))
    return result


def validate_witness(publication,directory):
    p=publication['projection']; path=local_path(directory)/('inputs-'+p['sha256']+'.json')
    if path.stat().st_size>16*1024*1024: raise ValueError('PLAYER_WITNESS_SIZE_BUDGET')
    w=json.loads(path.read_text()); b=w['payload']
    if digest(b)!=w['sha256'] or b['format']!='PLAYER_MINUTES_INPUT_WITNESSES_V1' or b['projection_sha256']!=p['sha256']:
        raise ValueError('PLAYER_INPUT_WITNESS_PIN')
    replay=projection(b['context'],b['review'],b['rosters'],b['boxes'],generated_at_utc=p['payload']['generated_at_utc'])
    if replay!=p: raise ValueError('PLAYER_MINUTES_REPLAY_CONFLICT')
    return p['payload']



def file_sha256(path):
    """Bounded memory, even when the private ledger grows."""
    h=hashlib.sha256()
    with Path(path).open('rb') as stream:
        for block in iter(lambda:stream.read(512*1024),b''): h.update(block)
    return h.hexdigest()


def collect_batch(ledger,assets,directory,*,maximum=4,minimum_lead_seconds=900,
                  window_seconds=48*3600,maximum_seconds=180,failure_limit=2,
                  dry_run=False,collect_one=collect,loader=load_snapshot):
    """One bounded offline pass over existing future forecasts, never predictions.

    The elapsed budget is checked between fixtures, not a hard process deadline.
    In-flight native requests retain the existing adapter timeouts. Already
    archived inputs do not consume the limit or starve later fixtures.
    """
    for value,low,high in ((maximum,1,8),(minimum_lead_seconds,900,7200),
            (window_seconds,3600,48*3600),(maximum_seconds,10,600),(failure_limit,1,4)):
        if type(value) is not int or not low<=value<=high:
            raise ValueError('PLAYER_BATCH_BOUNDED_POLICY_REQUIRED')
    if type(dry_run) is not bool: raise ValueError('PLAYER_BATCH_DRY_RUN_BOOLEAN_REQUIRED')
    path=local_path(ledger); root=local_path(directory); now=int(time.time()); began=time.monotonic()
    result=dict(format='PLAYER_INPUT_BATCH_V1',evaluated_at_utc=now,status='BLOCKED',reason=None,
        dry_run=dry_run,maximum=maximum,minimum_lead_seconds=minimum_lead_seconds,
        window_seconds=window_seconds,admission_budget_seconds=maximum_seconds,
        budget_scope='CHECKED_BETWEEN_FIXTURES_NOT_HARD_PROCESS_DEADLINE',failure_limit=failure_limit,
        selected=[],results=[],skipped={},eligible_total=0,remaining_eligible=0,
        database_bytes_unchanged=None,forecast_changed=False,online_training=False,
        actual_telegram_delivery_verified=False,production_changed=False)
    before=None
    try:
        if not path.is_file(): raise ValueError('PLAYER_BATCH_LEDGER_UNAVAILABLE')
        before=file_sha256(path)
        report=LedgerReports(path).read('NBA')
        if report['status']!='VERIFIED_LIVE_REPORT': raise ValueError('PLAYER_BATCH_VERIFIED_LEDGER_REQUIRED')
        grouped=defaultdict(list)
        for row in report['forecasts']: grouped[row['fixture_id']].append(row)
        folder=root/'minutes'
        publications=MinutesArchive(folder).first() if folder.is_dir() else []
        existing={p['projection']['payload']['fixture_id']:p for p in publications}
        skipped=Counter(); eligible=[]
        for fid,versions in grouped.items():
            if len(versions)!=1:
                skipped['AMBIGUOUS_ARCHIVED_MODELS']+=1; continue
            row=versions[0]; start=row['fixture_start_utc']
            if row['actual'] is not None:
                skipped['ALREADY_HAS_FINAL_RESULT']+=1; continue
            if start<=now:
                skipped['MATCH_ALREADY_STARTED']+=1; continue
            if start-now<minimum_lead_seconds:
                skipped['INSUFFICIENT_PRETIPOFF_COLLECTION_WINDOW']+=1; continue
            if start-now>window_seconds:
                skipped['OUTSIDE_PROSPECTIVE_WINDOW']+=1; continue
            if fid in existing:
                p=validate_witness(existing[fid],root)
                if p['original_snapshot_sha256']!=row['snapshot_sha256']:
                    skipped['ORIGINAL_SNAPSHOT_LINK_CONFLICT']+=1; continue
                skipped['ALREADY_ARCHIVED_MINUTES']+=1; continue
            eligible.append(row)
        eligible.sort(key=lambda r:(r['fixture_start_utc'],r['fixture_id']))
        selected=eligible[:maximum]
        result.update(skipped=dict(skipped),eligible_total=len(eligible),remaining_eligible=len(eligible),
            selected=[{k:r[k] for k in ('fixture_id','provider_fixture_ids','fixture_start_utc','home','away')}
                      for r in selected])
        if dry_run:
            result['status']='DRY_RUN'; return result
        consecutive=0
        for row in selected:
            if time.monotonic()-began>=maximum_seconds:
                result.update(status='PARTIAL',reason='ADMISSION_TIME_BUDGET_EXHAUSTED'); break
            if row['fixture_start_utc']-int(time.time())<minimum_lead_seconds:
                result['results'].append(dict(fixture_id=row['fixture_id'],status='SKIPPED',
                    reason='COLLECTION_WINDOW_CLOSED_DURING_BATCH'))
                continue
            try:
                snapshot=loader(path,row['fixture_id'])
                if digest(snapshot)!=row['snapshot_sha256']:
                    raise ValueError('PLAYER_BATCH_SNAPSHOT_CHANGED_DURING_READ')
                one=collect_one(snapshot,assets,root)
                item={k:one.get(k) for k in ('fixture_id','status','reason','projection','new_record','roster_diagnostics')}
            except (ValueError,KeyError,TypeError,OSError,sqlite3.Error):
                item=dict(fixture_id=row['fixture_id'],status='BLOCKED',reason='PLAYER_BATCH_ARCHIVE_OR_SOURCE_UNAVAILABLE')
            result['results'].append(item)
            consecutive=consecutive+1 if item['status']=='BLOCKED' else 0
            if consecutive>=failure_limit:
                result.update(status='PARTIAL',reason='CONSECUTIVE_SOURCE_OR_INPUT_BLOCKS'); break
        if result['status']!='PARTIAL':
            result['status']='COMPLETED_WITH_BLOCKS' if any(r['status']=='BLOCKED' for r in result['results']) else 'COMPLETED'
        result['remaining_eligible']=len(eligible)-sum(r['status'] in ('PROSPECTIVE_MINUTES_ARCHIVED','EXISTING_MINUTES_REPLAY')
                                                    for r in result['results'])
    except (ValueError,KeyError,TypeError,OSError,sqlite3.Error):
        result.update(status='BLOCKED',reason='PLAYER_BATCH_ARCHIVE_UNAVAILABLE_OR_INVALID')
    finally:
        if before is not None:
            try: result['database_bytes_unchanged']=path.is_file() and file_sha256(path)==before
            except OSError: result['database_bytes_unchanged']=False
            if not result['database_bytes_unchanged']:
                result.update(status='BLOCKED',reason='CONCURRENT_LEDGER_CHANGE_DETECTED_NO_RESTORE_ATTEMPT')
    if not dry_run:
        root.mkdir(parents=True,exist_ok=True)
        publish_json(root/('batch-'+digest(result)+'.json'),dict(payload=result,sha256=digest(result)))
    return result


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--ledger',required=True); parser.add_argument('--assets-directory',required=True)
    group=parser.add_mutually_exclusive_group(required=True)
    group.add_argument('--fixture-id'); group.add_argument('--all-pending',action='store_true')
    parser.add_argument('--dry-run',action='store_true'); parser.add_argument('--maximum',type=int,default=4)
    parser.add_argument('--output-directory',required=True)
    args=parser.parse_args(); ledger=local_path(args.ledger)
    if args.dry_run and not args.all_pending: parser.error('--dry-run requires --all-pending')
    if args.all_pending:
        report=collect_batch(ledger,local_path(args.assets_directory),args.output_directory,
                             maximum=args.maximum,dry_run=args.dry_run)
        print(json.dumps(report,sort_keys=True)); return
    before=file_sha256(ledger)
    snapshot=load_snapshot(ledger,args.fixture_id)
    report=collect(snapshot,local_path(args.assets_directory),args.output_directory)
    report['database_bytes_unchanged']=file_sha256(ledger)==before
    print(json.dumps(report,sort_keys=True))


if __name__=='__main__': main()
