"""Staging-only native EuroLeague model renewal, no market or NBA dependency.

Use the unchanged offline trainer and strict prepared model validator. Stage
and validate before exposing the new immutable model file. The old prepared
files, training receipts and forecast archives are never removed or rewritten.
"""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import fcntl
import json
import logging
import os
from pathlib import Path
import tempfile
import time
from zoneinfo import ZoneInfo

from core.team_identity import digest
from hybrid_engine.boxes import publish_json
from hybrid_engine.data import Abstain,local_path
from hybrid_engine.europe_models import PreparedEurope,prepare,season_url,pins,VERSION
from season_archive_collect import fetch_document

LEAGUE='EUROLEAGUE'
HOUR=3600
TRAIN_AT=48*HOUR
RETRY_AT=60*HOUR
EXPIRE_AT=72*HOUR
RECOVERY_INTERVAL=6*HOUR
POLL_SECONDS=300
LOG=logging.getLogger(__name__)


def require_current_model(prepared):
    """Do not widen the existing strict 72-hour gate; close at the boundary."""
    age=int(time.time())-prepared.wrapper['payload']['prepared_at_utc']
    if not 0<=age<EXPIRE_AT:
        raise Abstain('EUROPE_MODEL_SCOPE_SOURCE_OR_AGE')


def inventory(root,year):
    """Verify existing envelopes just as the loader does; never delete bad files."""
    choices=[]
    for path in sorted(root.glob(f'prepared-{LEAGUE}-{year}-*.json')):
        if len(choices)>=128:raise ValueError('EUROPE_MODEL_SCAN_BUDGET')
        path=local_path(path)
        if path.stat().st_size>2*1024*1024:raise ValueError('EUROPE_MODEL_SIZE_BUDGET')
        w=json.loads(path.read_text());p=w['payload']
        if digest(p)!=w['sha256'] or path.stem!=f'prepared-{LEAGUE}-{year}-'+w['sha256']:
            raise ValueError('EUROPE_PREPARED_MODEL_PIN')
        if (type(p['prepared_at_utc']) is not int or not 0<p['prepared_at_utc']<=int(time.time())
                or p['format']!=VERSION or p['league']!=LEAGUE or p['season']!=f'{year}/{year+1}'
                or p['production_enabled'] is not False or digest(p['model'])!=p['model_sha256']):
            raise ValueError('EUROPE_RENEWAL_INVENTORY_SCOPE')
        choices.append(w)
    latest=max(choices,key=lambda w:(w['payload']['prepared_at_utc'],w['sha256'])) if choices else None
    return latest,len(choices)


def due_phase(age,now):
    if age is None:return 'MISSING_RECOVERY_'+str(now//RECOVERY_INTERVAL)
    if age>=EXPIRE_AT:return 'EXPIRED_RECOVERY_'+str((age-EXPIRE_AT)//RECOVERY_INTERVAL)
    if age>=RETRY_AT:return 'RETRY_60H'
    if age>=TRAIN_AT:return 'TRAIN_48H'
    return None


def safe_failure(exc):
    allowed={'EUROPE_NATIVE_SOURCE_BINDING_OR_CLOCK','INSUFFICIENT_HIERARCHICAL_TRAINING_GAMES',
        'EUROPE_MODEL_SCAN_BUDGET','EUROPE_MODEL_SIZE_BUDGET','EUROPE_PREPARED_MODEL_PIN',
        'EUROPE_RENEWAL_INVENTORY_SCOPE','EUROPE_RENEWAL_HISTORY_REGRESSION',
        'EUROPE_RENEWAL_CONCURRENT_CHANGE','EUROPE_RENEWAL_CANDIDATE_BINDING',
        'EUROPE_RENEWAL_SOURCE_REFUSED','EUROPE_RENEWAL_JOURNAL_PIN',
        'EUROPE_MODEL_SCOPE_SOURCE_OR_AGE','EUROPE_TRAINING_SOURCE_PIN',
        'EUROPE_TRAINING_TRACE_CONFLICT','EUROPE_MODEL_COVARIANCE',
        'EUROPE_MODEL_PARAMETER_BUDGET','BOX_ARCHIVE_CONTENT_CONFLICT'}
    return str(exc) if str(exc) in allowed else 'EUROPE_RENEWAL_'+type(exc).__name__.upper()


class EuroLeagueModelRenewal:
    def __init__(self,directory):
        self.root=local_path(directory)
        self.last=None

    def tick(self):
        now=int(time.time())
        local=datetime.fromtimestamp(now,ZoneInfo('Europe/Istanbul'))
        year=local.year-(local.month<7)
        r=dict(status='CHECKING',league=LEAGUE,year=year,evaluated_at_utc=now,
            model_age_seconds=None,old_model_sha256=None,new_model_sha256=None,
            safety_gate='UNVERIFIED',native_requests=0,market_api_requests=0,
            forecast_written=False,production_changed=False)
        fd=None;claim=None;journal=None
        try:
            self.root.mkdir(parents=True,exist_ok=True)
            journal=local_path(self.root/'.euroleague-renewal')
            journal.mkdir(exist_ok=True)
            lock=local_path(journal/'renewal.lock')
            fd=os.open(lock,os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600)
            try:fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
            except BlockingIOError:
                r['status']='RENEWAL_BUSY';return r
            old,count=inventory(self.root,year)
            old_pin=old['sha256'] if old else 'MISSING'
            age=now-old['payload']['prepared_at_utc'] if old else None
            r.update(model_age_seconds=age,old_model_sha256=old_pin,prepared_models=count,
                safety_gate='CLOSED_72H' if age is not None and age>=EXPIRE_AT else 'MODEL_MISSING' if age is None else 'AGE_WITHIN_LIMIT_NOT_FULL_VALIDATION')
            phase=due_phase(age,now);r['phase']=phase
            if phase is None:
                r.update(status='NOT_DUE',next_due_utc=old['payload']['prepared_at_utc']+TRAIN_AT)
                return r
            # Loader scans at most 128 immutable models per league/season.
            # Preserve all existing files; do not publish an unusable 129th.
            if count>=128:raise ValueError('EUROPE_MODEL_SCAN_BUDGET')
            claim=journal/f'attempt-{year}-{old_pin}-{phase}.json'
            if claim.exists():
                w=json.loads(local_path(claim).read_text())
                p=w['payload']
                if (digest(p)!=w['sha256'] or p['year']!=year or p['old_model_sha256']!=old_pin
                        or p['phase']!=phase or not 0<p['attempted_at_utc']<=now):
                    raise ValueError('EUROPE_RENEWAL_JOURNAL_PIN')
                r.update(status='PHASE_ALREADY_ATTEMPTED',attempted_at_utc=p['attempted_at_utc'])
                result_path=journal/(claim.stem+'-result.json')
                if result_path.exists():
                    result=json.loads(local_path(result_path).read_text())
                    if digest(result['payload'])!=result['sha256'] or result['payload']['attempt_sha256']!=w['sha256']:
                        raise ValueError('EUROPE_RENEWAL_JOURNAL_PIN')
                    r['previous_result']=result['payload']['status']
                    r['previous_reason']=result['payload'].get('reason')
                return r
            # Durable exclusive attempt before touching native network. Crash
            # or restart cannot repeat the same phase; next threshold recovers.
            p=dict(year=year,old_model_sha256=old_pin,phase=phase,attempted_at_utc=now)
            claim_pin=digest(p)
            publish_json(claim,dict(payload=p,sha256=claim_pin))
            try:
                r['native_requests']=1
                receipt=fetch_document('EUROLEAGUE_LIVE',season_url(LEAGUE,year))
                r['http_status']=receipt.get('http_status') if type(receipt.get('http_status')) is int else None
                if receipt.get('status')!='DOCUMENT_RECEIVED':
                    raise ValueError('EUROPE_RENEWAL_SOURCE_REFUSED')
                # New model and source are invisible to the active loader until
                # the full existing strict validator passes in staging.
                with tempfile.TemporaryDirectory(prefix='.renewal-stage-',dir=self.root) as tmp:
                    stage=Path(tmp)
                    made=prepare(stage,LEAGUE,year,receipt)
                    candidate=PreparedEurope(stage,LEAGUE,year)
                    require_current_model(candidate)
                    body=candidate.wrapper['payload']
                    if (made['status']!='PREPARED' or candidate.sha256!=made['sha256']
                            or body['prepared_at_utc']<now or body['source_pins']!=pins()
                            or (old is not None and body['prepared_at_utc']<=old['payload']['prepared_at_utc'])):
                        raise ValueError('EUROPE_RENEWAL_CANDIDATE_BINDING')
                    if old is not None and not set(old['payload']['model']['training_ids'])<=set(body['model']['training_ids']):
                        raise ValueError('EUROPE_RENEWAL_HISTORY_REGRESSION')
                    latest,n=inventory(self.root,year)
                    if n!=count or (latest['sha256'] if latest else 'MISSING')!=old_pin:
                        raise ValueError('EUROPE_RENEWAL_CONCURRENT_CHANGE')
                    # Source first, model last: each published file is immutable
                    # and exclusive. Readers never see a missing training asset.
                    source=body['training_source']
                    publish_json(self.root/source['file'],candidate.receipt)
                    publish_json(self.root/f'prepared-{LEAGUE}-{year}-{candidate.sha256}.json',candidate.wrapper)
                    r.update(status='RENEWED',new_model_sha256=candidate.sha256,
                        training_games=body['training_games'],prepared_at_utc=body['prepared_at_utc'],
                        next_due_utc=body['prepared_at_utc']+TRAIN_AT,
                        safety_gate='NEW_MODEL_STRICTLY_VALIDATED',activation='NEXT_NEW_FORECAST_LOADS_LATEST')
            except (ValueError,KeyError,TypeError,OSError,ArithmeticError) as exc:
                r.update(status='RENEWAL_FAILED',reason=safe_failure(exc))
            # Never claim promotion when a failure occurred; old files remain.
            result=dict(attempt_sha256=claim_pin,status=r['status'],reason=r.get('reason'),
                new_model_sha256=r['new_model_sha256'],native_requests=r['native_requests'],
                completed_at_utc=int(time.time()))
            try:publish_json(journal/(claim.stem+'-result.json'),dict(payload=result,sha256=digest(result)))
            except (ValueError,OSError):r['journal_status']='RESULT_JOURNAL_UNAVAILABLE'
            return r
        except (ValueError,KeyError,TypeError,OSError,ArithmeticError) as exc:
            r.update(status='RENEWAL_BLOCKED',reason=safe_failure(exc))
            return r
        finally:
            if fd is not None:os.close(fd)
            self.last=r

    async def run(self):
        # A separate single lane avoids occupying the NBA research/P0 or
        # Telegram command executors. No per-match training, no concurrent fit.
        pool=ThreadPoolExecutor(max_workers=1,thread_name_prefix='euroleague-model-maintenance')
        try:
            while True:
                r=await asyncio.get_running_loop().run_in_executor(pool,self.tick)
                LOG.info('EuroLeague model renewal: %s phase=%s gate=%s native=%s',
                    r['status'],r.get('phase'),r['safety_gate'],r['native_requests'])
                await asyncio.sleep(POLL_SECONDS)
        finally:pool.shutdown(wait=False,cancel_futures=True)

    def render(self):
        r=self.last
        if not r:return ['EuroLeague otomatik model yenileme: İLK KONTROL BEKLENİYOR']
        lines=['EuroLeague otomatik model yenileme: '+r['status']+' · '+str(r.get('phase') or '48H BEKLENİYOR'),
            '72 saat kapısı: '+r['safety_gate']+' · Resmî kaynak istek '+str(r['native_requests'])+' · Piyasa API 0']
        if r.get('model_age_seconds') is not None:lines.append('Kontrol edilen model yaşı: '+format(r['model_age_seconds']/HOUR,'.2f')+' saat')
        for k,label in (('old_model_sha256','Önceki model'),('new_model_sha256','Yeni model'),('reason','Engel'),('previous_reason','Önceki engel')):
            if r.get(k):lines.append(label+': '+str(r[k]))
        if r.get('next_due_utc'):
            from telegram_delivery import tsi
            lines.append('Sonraki yenileme: '+tsi(r['next_due_utc']))
        return lines
