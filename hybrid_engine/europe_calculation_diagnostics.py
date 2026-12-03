"""Isolated European calculation diagnostics; no market-provider calls.

Stage receipts distinguish model, source, inference and publication failures.
No changes to fitted parameters, NBA/P0, original forecasts, or time gates.
"""
import asyncio
from contextlib import contextmanager
from contextvars import ContextVar
import json
from pathlib import Path
import time
from urllib.parse import urlsplit

from core.team_identity import digest

_TRACE=ContextVar('europe_calculation_trace',default=None)
SAFE_CODES=frozenset((
    'EUROPE_OFFLINE_PREPARATION_REQUIRED','EUROPE_SAFE_PRETIPOFF_WINDOW_CLOSED',
    'EUROPE_TIPOFF_DURING_SIMULATION','INSUFFICIENT_PRE_CUTOFF_TEAM_HISTORY',
    'INSUFFICIENT_VERIFIED_HISTORY','RUNTIME_BUDGET_EXCEEDED','ARRAY_MEMORY_BUDGET_EXCEEDED',
    'HIERARCHICAL_SCORE_OUT_OF_RANGE','NO_HIERARCHICAL_MODEL',
    'PREMATCH_PLAYER_MINUTES_UNAVAILABLE','EUROPE_MODEL_SCOPE_SOURCE_OR_AGE',
    'EUROPE_PREPARED_MODEL_PIN','EUROPE_MODEL_SCAN_BUDGET','EUROPE_MODEL_SIZE_BUDGET',
    'EUROPE_TRAINING_ASSET_PATH','EUROPE_TRAINING_SOURCE_BUDGET','EUROPE_TRAINING_SOURCE_PIN',
    'EUROPE_TRAINING_TRACE_CONFLICT','EUROPE_MODEL_PARAMETER_BUDGET','EUROPE_MODEL_COVARIANCE',
    'EUROPE_NATIVE_SOURCE_BINDING_OR_CLOCK','EUROPE_FIXTURE_CHANGED_BEFORE_SIMULATION',
    'EUROPE_FIXTURE_CHANGED_DURING_SIMULATION','EUROPE_TARGET_IN_TRAINING',
    'MODEL_SEASON_OR_CUTOFF_CONFLICT','INVALID_GAUSSIAN_PARAMETERS',
    'PERIOD_ALLOCATION_INVARIANT_FAILED','EUROPE_PREMATCH_PUBLICATION_BUSY',
    'EUROPE_PRIOR_ARCHIVE_REPLAY_REQUIRED','EUROPE_SOURCE_FIXTURE_CHANGED',
    'EUROPE_SCHEDULED_STATUS_REQUIRED','EUROPE_NONZERO_LIVE_SCORE_REFUSED',
    'EUROPE_PREMATCH_PUBLICATION_REQUIRED','FORWARD_PRETIPOFF_CLOCK',
    'FORWARD_TARGET_LABEL_FORBIDDEN','FORWARD_ASSET_PIN','FORWARD_PUBLICATION_PIN',
    'EUROPE_UI_PUBLICATION_PIN','EUROPE_UI_PUBLICATION_CLOCK',
    'SOURCE_ACCESS_DENIED','SOURCE_RATE_LIMITED','SOURCE_HTTP_ERROR','SOURCE_COOLDOWN',
    'SOURCE_NETWORK_ERROR','SOURCE_TOTAL_TIMEOUT','SOURCE_BODY_LIMIT','SOURCE_INVALID_JSON',
    'SOURCE_REQUEST_ALREADY_RUNNING_OR_FAILED','INVALID_OR_STALE_SOURCE_REFUSED',
    'SOURCE_STALE_FOR_CURRENT_ANALYSIS','SOURCE_CLOCK_INVALID',
    'FIXTURE_SOURCE_BINDING_MISMATCH','PARTICIPANT_FIXTURE_ID_CONFLICT',
    'FIXTURE_NOT_UNIQUELY_VERIFIED','FIXTURE_ALREADY_STARTED_OR_COMPLETED',
    'HISTORICAL_PIT_SNAPSHOT_REQUIRED','TIPOFF_DURING_PREFLIGHT',
    'AMBIGUOUS_TEAM_ALIAS','UNKNOWN_TEAM_ALIAS','PARTICIPANT_SOURCE_SCHEMA_INVALID',
    'EUROPE_SERVICE_LEAGUE_MISMATCH','EUROPE_AMBIGUOUS_ARCHIVED_PAIR',
    'EUROPE_PREMATCH_INFERENCE_BUSY','EUROPE_MANUAL_PRIORITY','EUROPE_PREMATCH_LOCK_UNAVAILABLE',
    'EUROPE_ARCHIVED_FIXTURE_PIN','EUROPE_AUTO_DEADLINE','EUROPE_AUTO_VALIDATION_FAILED',
    'EUROPE_AUDIT_NATIVE_SOURCE_ONLY','EUROPE_AUDIT_NO_ELIGIBLE_FIXTURE',
    'EUROPE_AUDIT_SERVICE_BUSY','EUROPE_AUDIT_FIXTURE_NOT_UNIQUE',
    'EUROPE_AUDIT_ACTIVE_OWNER_DEADLINE'))
STAGES=frozenset(('IDENTITY','ARCHIVE_REPLAY','PREFLIGHT','MODEL_LOAD','NATIVE_HISTORY',
    'INFERENCE','FIXTURE_RECHECK','PUBLICATION','LOCK','FIXTURE_SELECTION'))


def safe_code(value):
    return value if isinstance(value,str) and value in SAFE_CODES else 'DETAIL_NOT_ALLOWLISTED'


@contextmanager
def trace_attempt():
    r=dict(stage='LOCK',started=time.monotonic(),stage_started=time.monotonic(),completed_stages={})
    token=_TRACE.set(r)
    try:yield r
    finally:_TRACE.reset(token)


def enter(stage):
    r=_TRACE.get()
    if r is None:return
    if stage not in STAGES:raise ValueError('EUROPE_DIAGNOSTIC_STAGE')
    now=time.monotonic()
    old=r['stage'];r['completed_stages'][old]=round(now-r['stage_started'],3)
    r.update(stage=stage,stage_started=now)


def details(r):
    if not r:return {}
    now=time.monotonic()
    return dict(stage=r['stage'],stage_seconds=round(now-r['stage_started'],3),
        elapsed_seconds=round(now-r['started'],3),completed_stages=dict(r['completed_stages']))


def model_scope_details(directory,league,year):
    """Explain a rejected prepared artifact without changing its strict loader."""
    from hybrid_engine.europe_models import pins,VERSION
    from hybrid_engine.data import STRICT,local_path
    try:
        root=local_path(directory);paths=list(root.glob(f'prepared-{league}-{year}-*.json'))
        if not paths:return dict(model_findings=['MODEL_FILE_MISSING'])
        if len(paths)>128:return dict(model_findings=['MODEL_SCAN_BUDGET'])
        choices=[]
        for path in paths:
            if path.is_symlink() or path.stat().st_size>2*1024*1024:
                return dict(model_findings=['MODEL_PATH_OR_SIZE_INVALID'])
            w=json.loads(path.read_text());p=w['payload']
            if digest(p)!=w['sha256'] or path.stem!=f'prepared-{league}-{year}-'+w['sha256']:
                return dict(model_findings=['MODEL_ARTIFACT_PIN_MISMATCH'])
            choices.append(w)
        w=max(choices,key=lambda x:(x['payload']['prepared_at_utc'],x['sha256']))
        p=w['payload'];a=p['model'];now=int(time.time());findings=[]
        age=now-p['prepared_at_utc']
        if age>3*86400:findings.append('MODEL_AGE_EXCEEDS_72_HOURS')
        elif league=='EUROLEAGUE' and age==3*86400:findings.append('MODEL_AGE_REACHES_72_HOUR_GATE')
        if p['source_pins']!=pins():findings.append('MODEL_IMPLEMENTATION_PIN_MISMATCH')
        if digest(a)!=p['model_sha256']:findings.append('MODEL_PARAMETERS_PIN_MISMATCH')
        if not 0<a['training_available_max']<=a['cutoff_utc']<=p['prepared_at_utc']<=now:
            findings.append('MODEL_TRAINING_CLOCK_INVALID')
        identity=('EuroLeague' if league=='EUROLEAGUE' else 'EuroCup',f'{year}/{year+1}')
        if (p['format']!=VERSION or p['league']!=league or p['season']!=identity[1]
            or tuple(a['identity'])!=identity or a['players'] or a['mode']!=STRICT or p['production_enabled'] is not False):
            findings.append('MODEL_SCOPE_OR_POLICY_MISMATCH')
        return dict(model_findings=findings or ['MODEL_SCOPE_FAILURE_UNRESOLVED'],model_age_seconds=age,
            prepared_sha256=w['sha256'],training_games=p.get('training_games'))
    except (ValueError,KeyError,TypeError,OSError):
        return dict(model_findings=['MODEL_DIAGNOSTIC_UNAVAILABLE'])


def rejection(stage,exc,*,service=None,year=None):
    code=safe_code(str(exc))
    d=dict(stage=stage,detail_code=code,error_type=type(exc).__name__)
    if code in ('EUROPE_MODEL_SCOPE_SOURCE_OR_AGE','EUROPE_OFFLINE_PREPARATION_REQUIRED') and service is not None and year is not None:
        d.update(model_scope_details(service.models,service.league,year))
    return d


def native_receipt_details(receipt):
    """Only bounded, non-secret receipt facts; never echo response bodies."""
    return dict(http_status=receipt.get('http_status') if type(receipt.get('http_status')) is int else None,
        source_status='DOCUMENT_RECEIVED' if receipt.get('status')=='DOCUMENT_RECEIVED' else safe_code(receipt.get('status')))


OWNER_DRAIN_SECONDS=46


def archived_target(service,fixture_id):
    """Find only an exact requested canonical/native ID; never choose by name."""
    matches=[item for item in service.registry.independent_records()
        if fixture_id==item['payload']['fixture']['canonical_id']
        or fixture_id in item['payload']['fixture']['provider_fixture_ids']]
    if len(matches)>1:raise ValueError('EUROPE_AUDIT_FIXTURE_NOT_UNIQUE')
    return matches[0] if matches else None


def result_witness(item):
    from telegram_delivery import tsi
    p=item['payload']
    return dict(forecast_sha256=digest(p),model_sha256=p['version'],
        generated_tsi=tsi(p['prediction_generated_at_utc']),
        published_tsi=tsi(item['publication']['first_archived_at_utc']),
        components={k:dict(home=v['prediction']['home'],away=v['prediction']['away'],
            total=v['prediction']['total'],quarters=v['prediction']['quarters'],
            scenarios=v['intervals'].get('scenarios')) for k,v in p['components'].items()},
        calibration_status='NOT_CALIBRATED')


async def probe(service,fixture_id=None):
    """Reserve manual priority BEFORE scanning; drain the active local owner.

    The already admitted automatic job is not cancelled. No second worker is
    launched while it owns the file lock. An explicit match already committed
    by that job is replayed with its original SHA and clocks, not regenerated.
    Cross-process flock and the original 12/45-second lock/inference limits,
    all source checks and T-5 admission remain unchanged.
    """
    from hybrid_engine.europe_prematch import candidates
    from hybrid_engine.europe_premium_ui import publication
    from hybrid_engine.source_policy import ControlledTransport
    from season_archive_collect import fetch_document
    from telegram_delivery import tsi
    if service.league!='EUROLEAGUE':
        raise ValueError('EUROPE_AUDIT_NATIVE_SOURCE_ONLY')
    if type(service.fetcher) is not ControlledTransport or service.fetcher.primary is not fetch_document:
        raise ValueError('EUROPE_AUDIT_NATIVE_SOURCE_ONLY')
    if service.manual_waiters:
        return dict(status='ABSTAIN',stage='LOCK',reason='EUROPE_AUDIT_SERVICE_BUSY',market_api_requests=0)
    service.manual_waiters+=1
    try:
        with trace_attempt() as trace:
            target=None;owner=service.owner_details() if not service.inference_idle.is_set() else None
            try:
                if owner:
                    try:await asyncio.wait_for(service.inference_idle.wait(),timeout=OWNER_DRAIN_SECONDS)
                    except (TimeoutError,asyncio.TimeoutError):
                        return dict(status='ABSTAIN',reason='EUROPE_AUDIT_ACTIVE_OWNER_DEADLINE',
                            owner=service.owner_details(),trace=details(trace),new_record=False,market_api_requests=0)
                enter('FIXTURE_SELECTION')
                if fixture_id is not None:
                    saved=await asyncio.to_thread(archived_target,service,fixture_id)
                    if saved:
                        p=saved['payload'];g=p['fixture']
                        h,a=await asyncio.to_thread(service.pair,p)
                        item=await asyncio.to_thread(publication,service.registry,digest(p))
                        if not item['publication']['eligible_for_prospective_audit']:
                            raise ValueError('EUROPE_PREMATCH_PUBLICATION_REQUIRED')
                        return dict(status='EUROPE_HYBRID_OK',reason='EXACT_ARCHIVE_REPLAY',
                            fixture=dict(fixture_id=g['canonical_id'],provider_fixture_ids=g['provider_fixture_ids'],
                                home=h,away=a,fixture_start_utc=g['start_ts_utc']),
                            tipoff_tsi=tsi(g['start_ts_utc']),new_record=False,
                            prior_local_owner=owner,trace=details(trace),market_api_requests=0,**result_witness(item))
                scan=await asyncio.to_thread(candidates,service,int(time.time()))
                rows=scan['selected']
                if fixture_id is not None:
                    rows=[r for r in rows if fixture_id==r['fixture_id'] or fixture_id in r['provider_fixture_ids']]
                if not rows:
                    return dict(status='ABSTAIN',reason='EUROPE_AUDIT_NO_ELIGIBLE_FIXTURE',stage='FIXTURE_SELECTION',
                        skipped=scan['skipped'],prior_local_owner=owner,trace=details(trace),market_api_requests=0)
                if fixture_id is not None and len(rows)!=1:
                    raise ValueError('EUROPE_AUDIT_FIXTURE_NOT_UNIQUE')
                target=rows[0]
                enter('LOCK')
                result=await asyncio.wait_for(service.analyze('EUROLEAGUE',target['day'],target['home'],target['away']),timeout=45)
                out=dict(status=result['status'],fixture=target,tipoff_tsi=tsi(target['fixture_start_utc']),
                    reason=safe_code(result.get('reason') or (result.get('preflight') or {}).get('reason')) if result['status']=='ABSTAIN' else None,
                    diagnostic=result.get('diagnostic'),trace=details(trace),prior_local_owner=owner,
                    new_record=bool(result.get('new_record')),market_api_requests=0)
                if result['status']=='EUROPE_HYBRID_OK':
                    item=await asyncio.to_thread(publication,service.registry,result['forecast_sha256'])
                    if item['payload']['fixture']['canonical_id']!=target['fixture_id']:
                        raise ValueError('EUROPE_PREMATCH_PUBLICATION_REQUIRED')
                    out.update(result_witness(item))
                return out
            except (TimeoutError,asyncio.TimeoutError):
                return dict(status='ABSTAIN',reason='EUROPE_AUTO_DEADLINE',fixture=target,
                    prior_local_owner=owner,trace=details(trace),market_api_requests=0)
            except (ValueError,KeyError,TypeError,OSError) as exc:
                return dict(status='ABSTAIN',reason=safe_code(str(exc)),fixture=target,
                    prior_local_owner=owner,trace=details(trace),error_type=type(exc).__name__,market_api_requests=0)
    finally:
        service.manual_waiters-=1


def render_probe(report):
    # Plain JSON retains the actual stage, source and publication witnesses.
    return json.dumps(report,ensure_ascii=False,indent=2,allow_nan=False)
