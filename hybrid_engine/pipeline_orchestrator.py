"""Central cache-only audit pipeline for isolated staging.
Existing prediction, collection, settlement and maintenance owners are NOT
migrated. Four serial agents own only the new immutable audit generations.
"""
import asyncio
from contextlib import contextmanager
import errno
from collections import Counter,defaultdict,deque
from itertools import islice
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from datetime import datetime
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import re
import stat
import threading
import time
import uuid
from zoneinfo import ZoneInfo
from core.team_identity import digest
from hybrid_engine.boxes import normalize_box,url_for
from hybrid_engine.data import local_path
from hybrid_engine.data_agent_live import LiveDataAgent,allowed,MAX_FILES
from hybrid_engine.runtime_reports import RuntimeLedgerReports,REPORT_ERRORS,failure

VERSION='CENTRAL_AUDIT_PIPELINE_V1'
TTL=300
PER_CYCLE=16
POLL=900
MAX_BUNDLE=24*1024*1024
MAX_CYCLES=8192
MAX_ARCHIVE_BYTES=256*1024*1024
STAGES=('CollectorGatekeeperAgent','RosterMinutesAuditorAgent','QuantCalibrationCriticAgent','TelegramPresenterAgent')
FILES=('verified_input_bundle.json','verified_roster_bundle.json','quant_audit_report.json','telegram_card.json')
LIMITS=(35,15,90,5)
ERRORS=REPORT_ERRORS+(AttributeError,OverflowError)
SIDES=('home','away')

class CentralIOError(OSError):
    def __init__(self,operation,path,exc):
        super().__init__(exc.errno,exc.strerror or type(exc).__name__,str(path))
        self.operation=operation;self.path=Path(path);self.cause_type=type(exc).__name__

    def report(self):
        details=['İşlem: '+self.operation,
            'Yol: '+json.dumps(str(self.path),ensure_ascii=False),
            'Neden: '+self.cause_type+' · errno='+str(self.errno)+' · '+str(self.strerror),
            'EUID: '+str(os.geteuid())]
        for label,p in (('Nesne',self.path),('Üst dizin',self.path.parent)):
            try:
                s=p.lstat()
                details.append(label+' · UID '+str(s.st_uid)+' · GID '+str(s.st_gid)+' · mode '+oct(stat.S_IMODE(s.st_mode)))
            except OSError:details.append(label+' · metadata okunamadı')
        # Diagnostic only: distinguish absolute pathname failure from a
        # directory-relative metadata call. Never admit or modify the object
        # based on this probe; the original denial remains authoritative.
        if self.operation=='ENTRY_LSTAT' and self.errno in (errno.EPERM,errno.EACCES):
            fd=None
            try:
                if not hasattr(os,'O_NOFOLLOW') or not hasattr(os,'O_DIRECTORY'):
                    details.append('DIRFD_METADATA_PROBE_UNSUPPORTED')
                else:
                    fd=os.open(self.path.parent,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
                    s=os.stat(self.path.name,dir_fd=fd,follow_symlinks=False)
                    details.append('DIRFD_METADATA_OBSERVED_NOT_ADMITTED · UID '+str(s.st_uid)+
                        ' · GID '+str(s.st_gid)+' · mode '+oct(stat.S_IMODE(s.st_mode)))
            except (OSError,NotImplementedError,TypeError) as exc:
                details.append('DIRFD_METADATA_UNAVAILABLE · '+type(exc).__name__+
                    ' · errno='+str(getattr(exc,'errno',None)))
            finally:
                if fd is not None:os.close(fd)
        return '\n'.join(details)


@contextmanager
def central_io(operation,path):
    try:yield
    except CentralIOError:raise
    except OSError as exc:raise CentralIOError(operation,path,exc) from exc


def require_owner(path,info,operation):
    if info.st_uid!=os.geteuid():
        with central_io(operation,path):
            raise PermissionError(errno.EACCES,'OWNER_MISMATCH_NO_CHMOD',str(path))


def denied_access(exc):
    return isinstance(exc,CentralIOError) and exc.errno in (errno.EPERM,errno.EACCES)


def owned_access(path,bits,kind,repairs):
    """Add ONLY necessary owner bits on a known central object, never chown.

    The archive writer invokes this for owned directories and known evidence
    files. A reader never repairs permissions. No symlink or foreign owner
    is modified, and no existing byte content is rewritten.
    """
    with central_io('LSTAT_'+kind,path):info=path.lstat()
    expected=stat.S_ISDIR if kind=='DIRECTORY' else stat.S_ISREG
    if not expected(info.st_mode):raise ValueError('AGENT_ARCHIVE_ENTRY_REFUSED')
    mode=stat.S_IMODE(info.st_mode)
    require_owner(path,info,'OWNER_PERMISSION_'+kind)
    if mode&bits==bits:return
    with central_io('OWNER_PERMISSION_'+kind,path):
        if path.resolve()!=path.absolute():raise ValueError('AGENT_ARCHIVE_ENTRY_REFUSED')
        path.chmod(mode|bits,follow_symlinks=False)
        after=path.lstat()
        if (after.st_uid,after.st_ino,after.st_dev)!=(info.st_uid,info.st_ino,info.st_dev) or stat.S_IMODE(after.st_mode)&bits!=bits:
            raise PermissionError(errno.EACCES,'OWNER_PERMISSION_REPAIR_NOT_EFFECTIVE',str(path))
    repairs.append(dict(path=str(path),before=oct(mode),after=oct(stat.S_IMODE(after.st_mode))))


def ensure_directory(path,repairs,*,new=False):
    with central_io('MKDIR',path):
        # Only the central root or its generation, never an external parent.
        os.makedirs(path,mode=0o700,exist_ok=not new)
    owned_access(path,0o700,'DIRECTORY',repairs)


def open_writer_lock(path,repairs):
    # The lock is never truncated, deleted or replaced. Existing owner-only
    # repair may be necessary before opening it under a restrictive umask.
    with central_io('LOCK_LSTAT',path):
        try:info=path.lstat()
        except FileNotFoundError:info=None
    if info is not None:owned_access(path,0o600,'LOCK',repairs)
    with central_io('LOCK_OPEN',path):
        fd=os.open(path,os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600)
        try:
            info=os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):raise ValueError('AGENT_LOCK_NOT_REGULAR')
            if info.st_uid!=os.geteuid():raise PermissionError(errno.EACCES,'LOCK_OWNER_MISMATCH',str(path))
            if stat.S_IMODE(info.st_mode)&0o600!=0o600:
                os.fchmod(fd,stat.S_IMODE(info.st_mode)|0o600)
                if stat.S_IMODE(os.fstat(fd).st_mode)&0o600!=0o600:
                    raise PermissionError(errno.EACCES,'LOCK_MODE_NOT_EFFECTIVE',str(path))
                repairs.append(dict(path=str(path),before=oct(stat.S_IMODE(info.st_mode)),after=oct(stat.S_IMODE(os.fstat(fd).st_mode))))
            return fd
        except BaseException:
            os.close(fd);raise


def publish_json(path,value):
    """Single-writer atomic JSON seal in the final generation directory.

    Never replace an existing immutable archive entry. The temporary file is
    owner-only and remains in place on failure for forensic inspection.
    """
    path=Path(path)
    body=(json.dumps(value,sort_keys=True,allow_nan=False)+'\n').encode()
    tmp=path.parent/('.tmp.'+str(os.getpid())+'.'+uuid.uuid4().hex+'.json')
    with central_io('EXCLUSIVE_JSON_CREATE',path):
        if os.path.lexists(path):raise FileExistsError(errno.EEXIST,'IMMUTABLE_SEAL_EXISTS',str(path))
    with central_io('ATOMIC_JSON_TEMP_CREATE',tmp):
        fd=os.open(tmp,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
    try:
        # os.open mode is filtered by the caller's umask (including 0o777).
        # Set the required owner-only mode explicitly on this newly-created
        # inode before writing; never chmod or replace a pre-existing archive.
        os.fchmod(fd,0o600)
        with os.fdopen(fd,'wb') as stream:
            stream.write(body)
            stream.flush()
            os.fsync(stream.fileno())
        with central_io('ATOMIC_JSON_REPLACE',path):
            if os.path.lexists(path):raise FileExistsError(errno.EEXIST,'IMMUTABLE_SEAL_EXISTS',str(path))
            os.replace(tmp,path)
        sync_directory(path.parent)
        with central_io('ATOMIC_JSON_READBACK',path):
            info=os.stat(path,follow_symlinks=False)
            if not stat.S_ISREG(info.st_mode) or info.st_uid!=os.geteuid() or stat.S_IMODE(info.st_mode)!=0o600:
                raise PermissionError(errno.EACCES,'ATOMIC_JSON_MODE_REFUSED',str(path))
            with open(path,'rb') as stream:
                if json.load(stream)!=value:raise ValueError('ATOMIC_JSON_READBACK_MISMATCH')
    except BaseException:
        # No unlink: failed evidence and pre-existing archives remain untouched.
        raise


def sync_directory(path):
    with central_io('DIRECTORY_FSYNC',path):
        fd=os.open(path,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
        try:os.fsync(fd)
        finally:os.close(fd)


def read_json(path,limit=MAX_BUNDLE):
    path=local_path(path)
    if not path.is_file() or path.stat().st_size>limit:raise ValueError('AGENT_FILE_OR_SIZE_REFUSED')
    return json.loads(path.read_text())

def pinned(path,prefix,limit=MAX_BUNDLE,wrapped=False):
    value=read_json(path,limit)
    p=value['payload'] if wrapped else value
    pin=digest(p)
    if path.stem!=prefix+pin or (wrapped and value['sha256']!=pin):raise ValueError('AGENT_SOURCE_PIN_REFUSED')
    return p,pin

def bounded(root,pattern,limit=MAX_FILES):
    paths=sorted(root.glob(pattern))
    if len(paths)>limit:raise ValueError('AGENT_SCAN_LIMIT')
    return paths

def time_ok(value,now,ttl):
    return type(value) is int and 0<value<=now and now-value<ttl

def code(value):
    return value if isinstance(value,str) and re.fullmatch('[A-Z][A-Z0-9_]{1,120}',value) else 'UNVERIFIED'

def outcome(status,reason,data,count):
    return dict(status=status,reason=reason,data=data,records=count)

def native_receipt(raw,path,now):
    env,_=pinned(path,'source-',32768)
    if env['format']!='AGENT_SOURCE_ENVELOPE_V1':raise ValueError('AGENT_ENVELOPE_FORMAT')
    pin=env['document_sha256']
    if not re.fullmatch('[0-9a-f]{64}',pin):raise ValueError('AGENT_DOCUMENT_PIN')
    doc,_=pinned(raw/('document-'+pin+'.json'),'document-',8*1024*1024)
    r=dict(env['receipt'],document=doc)
    if (digest(r)!=env['original_sha256'] or r['document_sha256']!=pin
        or not allowed(r['provider'],r['source_url']) or r['status']!='DOCUMENT_RECEIVED'
        or r['http_status']!=200 or r.get('transport_fallback')
        or not 0<r['observed_at_utc']<=r['ingested_at_utc']<=now):
        raise ValueError('AGENT_NATIVE_RECEIPT_REFUSED')
    return r

class NativeCacheReader:
    """Reuse existing archive read methods, without a live agent constructor."""
    _index_archive=LiveDataAgent._index_archive
    _remember_euro=LiveDataAgent._remember_euro
    _historical_receipt=LiveDataAgent._historical_receipt
    archived_euro_registration=LiveDataAgent.archived_euro_registration
    archived_euro_boxes=LiveDataAgent.archived_euro_boxes
    _participation_receipts=LiveDataAgent._participation_receipts
    def __init__(self,root):
        self.raw=local_path(root/'receipts')
        self.admission_lock=threading.Lock()
        self.euro_history_index={};self.nba_history_index={}
        self.history_index_ready=False;self.euro_handoff_hits=0
        self._index_archive()

def source_failure(rows,now):
    return [dict(http_status=r['http_status'],next_attempt_utc=r['next_attempt_utc'],status='COOL_DOWN')
        for r in rows if r.get('http_status') in (403,429) and type(r.get('next_attempt_utc')) is int and now<r['next_attempt_utc']]

def worker_inventory(state,now):
    base=Path(__file__).parent
    cycle=state.get('research_cycle')
    specs=(('adaptive_v2','adaptive_worker.py','AdaptiveWorker.tick','adaptive_v2_worker','serial ResearchCycle'),
           ('player_shadow','player_shadow.py','readiness',None,'readiness only; no live player fit claim'),
           ('current_assessment','current_assessment.py','CurrentAssessments.tick','current_assessments','serial + refresh'),
           ('player_history','player_history_review.py','HistoricalPlayerReview.tick','historical_player_review','historical fit'),
           ('issue90','issue90_research.py','Research.tick','issue90_research','serial research'),
           ('data_collector','data_agent_live.py','LiveDataAgent._native / _euro_task','nba_p0_background','P0 and Europe native adapters'))
    out=[]
    for name,module,entry,key,scope in specs:
        obj=state.get(key) if key else None
        stage=(getattr(cycle,'stages',{}) or {}).get(name) or {}
        report=state.get('last_'+name+'_poll')
        if name=='data_collector':report=getattr(obj,'last',None)
        report=report if isinstance(report,dict) else {}
        stamp=stage.get('completed_at_utc') or report.get('evaluated_at_utc') or report.get('observed_at_utc')
        out.append(dict(name=name,module='hybrid_engine/'+module,entry=entry,
            implementation_sha256=hashlib.sha256((base/module).read_bytes()).hexdigest(),
            configured=bool(obj or (name=='player_shadow' and cycle)),
            execution=code(stage.get('status') or report.get('status') or 'NOT_OBSERVED'),
            last_at_utc=stamp if type(stamp) is int and 0<stamp<=now else None,
            scope=scope,observed_report=bool(report),
            record_count=next((report[k] for k in ('prospective_minutes_games','verified_player_box_games','candidate_published_count','eligible') if type(report.get(k)) is int),None)))
    return out

def nba_cache(state,now):
    from hybrid_engine.runtime_confirmed_nba import read_confirmed_runtime as read_confirmed
    from hybrid_engine.p0_automatic_sources import fresh_review
    p0=state.get('nba_p0_background');root=state.get('nba_p0_archive_root')
    out=dict(league='NBA',fixture=None,history_coverage=None,review=None,candidate=None,market=None,failures=[],status='UNVERIFIED')
    if p0 is None or not root:return dict(out,reason='NBA_P0_CACHE_OWNER_UNAVAILABLE')
    root=local_path(root);last=getattr(p0,'last',None) or {}
    out['failures']=source_failure([last.get(k) or {} for k in ('source_failure','index_failure','alternate_index_failure')],now)
    rows=[x for x in read_confirmed(p0.ledger.path) if 900<x['snapshot']['fixture_start_utc']-now<=36*3600]
    counts=Counter(x['snapshot']['fixture_id'] for x in rows)
    rows=[x for x in rows if counts[x['snapshot']['fixture_id']]==1]
    if not rows:return dict(out,status='NO_ELIGIBLE_ORIGINAL')
    item=min(rows,key=lambda x:(x['snapshot']['fixture_id']!=last.get('fixture_id'),x['snapshot']['fixture_start_utc']))
    p=item['snapshot'];fid=p['fixture_id']
    out['fixture']=dict(fixture_id=fid,tipoff_utc=p['fixture_start_utc'],season=p['season'],
        teams=[p[s]['official_name'] for s in SIDES],original_sha256=item['snapshot_sha256'])
    out['original_score']={k:p['prediction'][k] for k in ('home','away','total') if k in p['prediction']}
    pin=fresh_review(root,p,now)
    if pin:
        review,_=pinned(root/'roster'/('review-'+pin+'.json'),'review-',1024*1024,wrapped=True)
        pdfpin=review['official_pdf_sha256']
        if not re.fullmatch('[0-9a-f]{64}',pdfpin):raise ValueError('AGENT_PDF_PIN')
        pdf=local_path(root/'roster'/('pdf-'+pdfpin+'.pdf'))
        if pdf.stat().st_size>8*1024*1024:raise ValueError('AGENT_PDF_SIZE')
        if hashlib.sha256(pdf.read_bytes()).hexdigest()!=pdfpin:raise ValueError('AGENT_PDF_PIN')
        ex,_=pinned(root/'roster'/('pdf-extraction-'+review['official_extraction_receipt_sha256']+'.json'),'pdf-extraction-')
        if ex['source_pdf_sha256']!=pdfpin or digest(ex['rows'])!=review['official_rows_sha256']:raise ValueError('AGENT_PDF_EXTRACTION_PIN')
        out['review']=dict(sha256=pin,pdf_sha256=pdfpin,records=review['records'],
            valid_until_utc=review['valid_until_utc'],full_report_completeness_verified=review.get('full_report_completeness_verified'),
            scope='SOURCE_OBSERVATION_NOT_MEDICAL_CONFIRMATION')
    # Read a currently valid candidate from its immutable owner archive, not
    # only the last in-memory tick (an idle tick can hide a prior publication).
    folder=local_path(state['_agents_data_root'])/'nba-p0-current-assessments'
    candidates=[]
    for path in bounded(folder,'nba-p0-assessment-*.json'):
        if path.stat().st_mtime<now-TTL:continue
        c,cpin=pinned(path,'nba-p0-assessment-',wrapped=True)
        if c.get('fixture_id')==fid and time_ok(c.get('source_cutoff_utc'),now,TTL):
            candidates.append((c['source_cutoff_utc'],cpin,c))
    if candidates:
        _,cpin,c=max(candidates,key=lambda x:x[:2])
        if (c['fixture_id']==fid and c['original_snapshot_sha256']==item['snapshot_sha256']
                and c['source_review_sha256']==pin and c['forecast_created'] is False
                and c['production_changed'] is False and c['status']=='ISOLATED_CURRENT_ASSESSMENT_NOT_ORIGINAL_FORECAST'
                and time_ok(c['source_cutoff_utc'],now,TTL)):
            out['history_coverage']=c['historical_team_coverage']
            out['candidate']=dict(sha256=cpin,paired=c['paired'],gates=c['gate_evidence'],
                historical_minutes=c['historical_minutes'],conditional_minutes=c['conditional_minutes'])
            fresh=[r for r in c['p0_market']['rows'] if now<r['valid_until_utc']]
            out['market']=dict(rows=fresh,settlement_verified=False,scope='EXISTING_ADMITTED_QUOTE_OBSERVATIONS') if fresh else None
    out['status']='VERIFIED_CACHE' if out['review'] and out['candidate'] else 'COOL_DOWN' if out['failures'] else 'COLLECTING_HISTORY'
    return out

def euro_cache(state,now):
    from hybrid_engine.europe_models import catalog
    from hybrid_engine.europe_prematch import assert_unstarted
    from hybrid_engine.euroleague_forward_players import target_for
    from historical_research import historical_rows
    from hybrid_engine.europe_player_shadow import exact_minutes
    owner=state.get('euroleague_forward_players')
    out=dict(league='EUROLEAGUE',fixture=None,registration=None,history=[],participation_receipts=[],failures=[],market=None,status='UNVERIFIED')
    if owner is None:return dict(out,reason='EUROLEAGUE_CACHE_OWNER_UNAVAILABLE')
    last=getattr(owner,'last',None) or {};fid=last.get('fixture_id')
    # Cooldown is a scheduler state, not a new fixture observation. Keep
    # owner status separate; never refresh an old receipt's source clock.
    cooldown=last.get('status') in ('CYCLE_COOLDOWN','CYCLE_BUSY')
    if cooldown:out['owner_status']=code(last.get('status'))
    if not fid and not cooldown:return dict(out,status='NO_OBSERVED_TARGET',owner_status=code(last.get('status')))
    raw=local_path(owner.agent.raw)
    out['failures']=source_failure((last.get('collection') or {}).get('news',[]),now)
    choices=[]
    for path in bounded(raw,'source-*.json'):
        e,_=pinned(path,'source-',32768);r=e.get('receipt') or {}
        if (r.get('provider')=='EUROLEAGUE_LIVE' and re.fullmatch(
            r'https://api-live.euroleague.net/v2/competitions/E/seasons/E20\d{2}/games',r.get('source_url',''))
            and time_ok(r.get('observed_at_utc'),now,240)):
            choices.append((r['observed_at_utc'],path))
    if not choices:return dict(out,status='COOL_DOWN' if out['failures'] else 'FIXTURE_CACHE_STALE')
    receipt=native_receipt(raw,max(choices)[1],now)
    year=int(receipt['source_url'].split('/')[-2][1:])
    cat=catalog(receipt,'EUROLEAGUE',year)
    if not fid and cooldown:
        # Recover a target from the fresh official catalog and exact existing
        # candidate filenames. The original/SHA/clock gates below still apply.
        eligible=[g for g in cat['payload']['fixtures']
            if 900<g['start_ts_utc']-now<=5400
            and any((owner.records/(k+'-'+g['canonical_id']+'.json')).is_file() for k in ('S1','S2'))]
        if not eligible:return dict(out,status='NO_OBSERVED_TARGET',reason='COOLDOWN_NO_MATCHED_CANDIDATE')
        fid=min(eligible,key=lambda g:(g['start_ts_utc'],g['canonical_id']))['canonical_id']
        out['target_selection']='CATALOG_MATCHED_ARCHIVED_CANDIDATE'
    matches=[g for g in cat['payload']['fixtures'] if g['canonical_id']==fid]
    if len(matches)!=1:raise ValueError('AGENT_EURO_FIXTURE_BINDING')
    g=matches[0];assert_unstarted(receipt,g)
    if not 900<g['start_ts_utc']-now<=36*3600:return dict(out,status='WINDOW_LOCKED')
    target=target_for(g)
    row=next(x for x in receipt['document']['data'] if x['identifier'] in g['provider_fixture_ids'])
    ctx=dict(target,league='EUROLEAGUE',native_round=row.get('round'),
        home=dict(official_name=row['local']['club']['name']),away=dict(official_name=row['road']['club']['name']))
    out['fixture']=dict(fixture_id=fid,tipoff_utc=g['start_ts_utc'],season=target['season'],
        teams=[ctx[s]['official_name'] for s in SIDES],source_sha256=digest(receipt),
        source_observed_at_utc=receipt['observed_at_utc'],
        source_valid_until_utc=receipt['observed_at_utc']+240,
        team_ids={s:target[s+'_team_id'] for s in SIDES})
    cache=NativeCacheReader(raw.parent)
    # A validated fixture is independent of roster admission. Preserve its
    # original witness even when one club's registration is refused.
    try:
        registration=cache.archived_euro_registration(target,now)
    except ERRORS as exc:
        out['reason']=failure(exc)
        out['registration_diagnostics']=euro_registration_diagnostics(cache,target,now)
        return out
    out['registration']=registration;out['context']=ctx
    boxes=cache.archived_euro_boxes(cat,target,now)
    by_url={r['source_url']:r for r in boxes}
    for versions in historical_rows([(cat,cat['sha256'])]):
        r=versions[-1];rr=by_url.get(url_for(r))
        if rr is None:continue
        box=normalize_box(r,rr)
        try:mins={s:exact_minutes(box,s) for s in SIDES}
        except ERRORS:continue
        out['history'].append(dict(fixture_id=r['fixture_id'],start_utc=r['fixture_start_utc'],
            team_ids={s:r[s+'_team_id'] for s in SIDES},minutes=mins,source_sha256=digest(rr),box_sha256=digest(box)))
    if registration:out['participation_receipts']=cache._participation_receipts(ctx,now)
    # Existing separate S1/S2 candidates are read, not regenerated. The
    # exact original publication must also be pinned to this same fixture.
    from hybrid_engine.europe_premium_ui import publication
    out['candidates']={}
    for kind in ('S1','S2'):
        path=owner.records/(kind+'-'+fid+'.json')
        if not path.is_file():continue
        c=owner._read(path)
        original=publication(owner.service.registry,c['original_sha256'])
        if (c['fixture']!=target or original['payload']['fixture']!=g
                or not original['publication']['eligible_for_prospective_audit']
                or c['original_model_sha256']!=original['payload']['version']):
            raise ValueError('AGENT_EURO_CANDIDATE_BINDING')
        out['candidates'][kind]=dict(sha256=digest(c),cutoff_utc=c['cutoff_utc'],
            player=c['player'],scenarios=c['scenarios'])
        q=original['payload']['components']['BAYES_QMC']['prediction']
        out['original_score']={k:q[k] for k in ('home','away','total')}
    out['status']='VERIFIED_CACHE' if registration and out['history'] else 'COOL_DOWN' if out['failures'] else 'COLLECTING_HISTORY'
    return out

def euro_registration_diagnostics(cache,target,now):
    """Inspect only the two existing pinned receipts; never relax admission."""
    from hybrid_engine.europe_native_roster_source import endpoint,parse_native
    out={}
    for side in SIDES:
        detail=dict(status='UNVERIFIED')
        try:
            url=endpoint(target['league'].upper(),target['season'],target[side+'_team_id'])
            entry=cache.euro_history_index.get(url)
            if entry is None:
                detail['reason']='REGISTRATION_RECEIPT_MISSING'
            else:
                r=cache._historical_receipt(entry[1],url,now,registration=True)
                doc=r['document']
                detail.update(document_sha256=r['document_sha256'],
                    source_observed_at_utc=r['observed_at_utc'],
                    payload_type=type(doc).__name__,
                    payload_count=len(doc) if isinstance(doc,(list,dict)) else None)
                parsed=parse_native(dict(status='RECEIVED',
                    body=json.dumps(doc,sort_keys=True,allow_nan=False).encode(),
                    observed_at_utc=r['observed_at_utc']),target['league'].upper(),
                    target['season'],target[side+'_team_id'],now=r['observed_at_utc'])
                detail['status']=parsed['status']
        except ERRORS as exc:
            detail['reason']=failure(exc)
        out[side]=detail
    return out

def eurocup_cache(state,now):
    """Archive-only EuroCup admission. No new source or player model claim."""
    from hybrid_engine.europe_report_assets import EuropeanReportAssets
    service=(state.get('europe_services') or {}).get('EUROCUP')
    out=dict(league='EUROCUP',fixture=None,registration=None,history=[],
        participation_receipts=[],failures=[],market=None,status='UNVERIFIED')
    if service is None:return dict(out,reason='EUROCUP_SERVICE_UNAVAILABLE')
    if service.league!='EUROCUP':raise ValueError('AGENT_EUROCUP_LEAGUE_BINDING')
    assets=EuropeanReportAssets(service.registry)
    rows=assets.registry.independent_records()
    if not rows:return dict(out,status='NO_OBSERVED_TARGET')
    eligible=[item for item in rows if item['publication']['eligible_for_prospective_audit']
        and item['publication']['first_archived_at_utc']<item['payload']['fixture']['start_ts_utc']-300
        and item['publication']['first_archived_at_utc']<=now]
    if not eligible:return dict(out,reason='EUROCUP_NO_ELIGIBLE_ORIGINAL')
    future=[item for item in eligible if now<item['payload']['fixture']['start_ts_utc']<=now+36*3600]
    item=min(future,key=lambda item:item['payload']['fixture']['start_ts_utc']) if future else max(
        eligible,key=lambda item:item['payload']['fixture']['start_ts_utc'])
    p=item['payload'];g=p['fixture']
    pair=assets.pair(p)
    receipt,_=assets.source_index(p['fixture_source'],g['season_start_year'])
    if not 0<receipt['observed_at_utc']<=receipt['ingested_at_utc']<=p['prediction_generated_at_utc']<=now:
        raise ValueError('AGENT_EUROCUP_SOURCE_CLOCK')
    fixture=dict(fixture_id=g['canonical_id'],tipoff_utc=g['start_ts_utc'],
        season=str(g['season_start_year'])+'/'+str(g['season_start_year']+1),
        teams=list(pair),team_ids={side:g[side+'_team_id'] for side in SIDES},
        source_sha256=digest(receipt),source_observed_at_utc=receipt['observed_at_utc'],
        original_sha256=digest(p),model_sha256=p['version'])
    # Never mark a historical source current or call the EuroLeague S1/S2 owner.
    return dict(out,fixture=fixture,status='ARCHIVED_ORIGINAL_ONLY',
        reason='EUROCUP_CURRENT_PLAYER_EVIDENCE_NOT_BOUND',archive_only=True,
        original_score={k:p['components']['BAYES_QMC']['prediction'][k] for k in ('home','away','total')})

def collector_diagnostic(league,row):
    """Only report missing evidence observed in this sealed input."""
    items=[row['status']]
    if row.get('reason') and row['reason']!=row['status']:items.append(row['reason'])
    if row.get('owner_status'):items.append('OWNER_'+row['owner_status'])
    if row.get('fixture'):
        if league=='NBA':
            for field,name in (('review','PDF_REVIEW'),('candidate','P0_CANDIDATE'),('market','MARKET_CACHE')):
                if row.get(field) is None:items.append(name+'_UNAVAILABLE')
        else:
            if row.get('registration') is None:items.append('REGISTRATION_UNAVAILABLE')
            if not row.get('history'):items.append('BOX_HISTORY_UNAVAILABLE')
            if not row.get('participation_receipts'):items.append('PARTICIPATION_UNAVAILABLE')
    for h in sorted({v['http_status'] for v in row.get('failures',[])}):
        items.append('HTTP_'+str(h)+'_COOL_DOWN')
    return ' · '.join(dict.fromkeys(items))


def roster_diagnostic(row,source,now):
    status=row['status'];fixture=row.get('fixture')
    if not fixture:return 'UNVERIFIED · '+source.get('diagnostic',source.get('reason',source.get('status','NO_FIXTURE')))
    lead=fixture['tipoff_utc']-now
    if status=='WINDOW_LOCKED':
        if lead>5400:return 'WINDOW_LOCKED · Açılış '+stamp(fixture['tipoff_utc']-5400)
        return 'WINDOW_LOCKED · Giriş sınırı '+stamp(fixture['tipoff_utc']-900)
    coverage=row.get('history_coverage') or {}
    items=[status]
    if status=='CONFLICT':items.append(str(len(row.get('conflicts',[])))+' çelişki')
    if row.get('S1') is None:
        items.append('Geçmiş '+str(coverage.get('home','?'))+'/6 – '+str(coverage.get('away','?'))+'/6')
        if not source.get('review') and 'review' in source:items.append('PDF_REVIEW_UNAVAILABLE')
        if not source.get('registration') and 'registration' in source:items.append('REGISTRATION_UNAVAILABLE')
        if all(coverage.get(s,0)>=6 for s in SIDES):items.append('ROTATION_OR_CANDIDATE_GATE')
    if row.get('S2') is None:
        items.append('S2_KOŞULLU_KANIT_YOK')
        if row.get('participation_status'):items.append(code(row['participation_status']))
    return ' · '.join(dict.fromkeys(items))


class CollectorGatekeeperAgent:
    def __init__(self,state):
        self.state=state;self.last_verified_euro_fixture=None
    def collect(self,now):
        rows={}
        for league,fn in (('NBA',nba_cache),('EUROLEAGUE',euro_cache),('EUROCUP',eurocup_cache)):
            try:rows[league]=fn(self.state,now)
            except ERRORS as exc:rows[league]=dict(status='UNVERIFIED',reason=failure(exc),fixture=None,failures=[])
        euro=rows['EUROLEAGUE'];fixture=euro.get('fixture')
        if fixture and type(fixture.get('source_observed_at_utc')) is int:
            self.last_verified_euro_fixture=dict(fixture)
        # Historical provenance is never assigned to the active fixture slot.
        # In particular cooldown does not renew a source timestamp.
        if not fixture and self.last_verified_euro_fixture is not None:
            euro['last_verified_fixture']=dict(self.last_verified_euro_fixture)
            euro['last_verified_fixture_scope']='HISTORICAL_IDENTITY_ONLY'
        for league,row in rows.items():row['diagnostic']=collector_diagnostic(league,row)
        ok=all(x['status']=='VERIFIED_CACHE' and not x.get('failures') for x in rows.values())
        reason='COOL_DOWN' if any(x.get('failures') for x in rows.values()) else 'CACHE_PARTIAL_OR_STALE' if not ok else None
        return outcome('PASS' if ok else 'FALLBACK',reason,dict(leagues=rows,legacy=worker_inventory(self.state,now),
            native_requests=0,request_limit=PER_CYCLE,market_api_requests=0,
            source_policy='EXISTING_PINNED_CACHE_ONLY_NO_NEW_NETWORK'),sum(x.get('fixture') is not None for x in rows.values()))

def conflict_rows(rows):
    from hybrid_engine.current_roster import status_relationship,STATUS
    grouped=defaultdict(list)
    for r in rows:
        if r.get('player_id') and r.get('status') in STATUS:grouped[(str(r.get('team_id')),r['player_id'])].append(r)
    return [dict(team_id=k[0],player_id=k[1],status='CONFLICT') for k,v in sorted(grouped.items())
        if len({x.get('source') for x in v})>1 and status_relationship(v)=='CONFLICTING_STATUS_DESIGNATIONS']

def rotation_valid(rot,total,cap):
    return (isinstance(rot,dict) and 6<=len(rot)<=30 and all(type(x) in (int,float) and math.isfinite(x) and 0<=x<=cap+1e-8 for x in rot.values())
        and sum(x>0 for x in rot.values())>=6 and abs(sum(rot.values())-total)<1e-6)

class RosterMinutesAuditorAgent:
    def audit(self,bundle,now):
        from hybrid_engine.europe_injury_public_sources import bind_participation
        from hybrid_engine.europe_player_shadow import euro_rotation,MIN_RETAINED
        from verified_analysis import euro_out_evidence_unchanged
        rows={}
        for league,source in bundle.get('leagues',{}).items():
            fixture=source.get('fixture')
            result=dict(fixture=fixture,status='COLLECTING_HISTORY',history_coverage=None,conflicts=[],
                S0='ORIGINAL_UNCHANGED',original_score=source.get('original_score'),S1=None,S2=None)
            if not fixture:rows[league]=dict(result,status='UNVERIFIED');continue
            if source.get('archive_only') is True:
                rows[league]=dict(result,status='ARCHIVED_ORIGINAL_ONLY');continue
            near=900<fixture['tipoff_utc']-now<=5400
            if league=='NBA':
                review=source.get('review') or {};candidate=source.get('candidate') or {}
                if now<review.get('valid_until_utc',0):result['conflicts']=conflict_rows(review.get('records',[]))
                coverage=source.get('history_coverage');result['history_coverage']=coverage
                if near and coverage and all(coverage.get(s,0)>=6 for s in SIDES) and candidate and now<review.get('valid_until_utc',0):
                    if all(rotation_valid(candidate['historical_minutes'][s],240,48) for s in SIDES):
                        result['S1']=dict(status='ARCHIVED_HISTORICAL_ROTATION',minutes=candidate['historical_minutes'],sha256=candidate['sha256'],
                            score=candidate['paired']['scenarios']['S1']['qmc'])
                    if (not result['conflicts'] and result['S1'] and candidate['gates']['full_minute_packet_present']
                            and all(rotation_valid(candidate['conditional_minutes'][s],240,48) for s in SIDES)):
                        result['S2']=dict(status='EXISTING_CONDITIONAL_SCENARIO_ONLY',minutes=candidate['conditional_minutes'],
                            score=candidate['paired']['scenarios']['S2']['qmc'])
            else:
                registration=source.get('registration');history=source.get('history') or []
                coverage={};rot={}
                if registration:
                    packet=bind_participation(source['context'],registration,source.get('participation_receipts',[]),now)
                    result['participation_status']=packet['status']
                    result['conflicts']=[dict(player_id=p['player_id'],side=p['side'],status='CONFLICT')
                        for p in packet['players'] if p['resolved_status']=='CONFLICT']
                    result['official_out_count']=sum(p.get('official_match_out_candidate') is True and p.get('official_report_verified') is True
                        and p['resolved_status']=='OUT' for p in packet['players'])
                    for s in SIDES:
                        directory=registration['teams'][s];team=directory['team_id']
                        recent=sorted((r for r in history if team in r['team_ids'].values() and r['start_utc']<now),key=lambda r:r['start_utc'])[-6:]
                        coverage[s]=len({r['fixture_id'] for r in recent})
                        if coverage[s]<6 or now-recent[-1]['start_utc']>21*86400 or not time_ok(directory['observed_at_utc'],now,3600):continue
                        sums=defaultdict(float)
                        for row in recent:
                            side=next(k for k,v in row['team_ids'].items() if v==team)
                            for pid,m in row['minutes'][side].items():sums[pid]+=m/6
                        ids=sorted(p for p in directory['players'] if sums[p]>0)
                        if len(ids)>=6 and sum(sums[p] for p in ids)>=MIN_RETAINED*sum(sums.values()):
                            rot[s]=dict(zip(ids,euro_rotation([sums[p] for p in ids])))
                    result['history_coverage']=coverage
                    if near and set(rot)==set(SIDES) and all(rotation_valid(rot[s],200,40) for s in SIDES):
                        result['S1']=dict(status='HISTORICAL_MINUTES_PRIOR_NOT_SCORE',minutes=rot)
                    saved=source.get('candidates') or {}
                    s1=saved.get('S1') or {}
                    if result['S1'] and s1 and time_ok(s1['cutoff_utc'],now,3600):
                        player=s1['player'];mins=player['historical_expected_minutes']
                        if all(rotation_valid(mins[s],200,40) for s in SIDES):
                            result['S1']=dict(status='EXISTING_ARCHIVED_PLAYER_SCORE',minutes=mins,
                                score=s1['scenarios']['S1'],sha256=s1['sha256'])
                    s2=saved.get('S2') or {}
                    if near and result['S1'] and not result['conflicts'] and s2:
                        player=s2['player'];joint=player.get('official_out_joint') or {}
                        if (now<joint.get('valid_until_utc',0) and player.get('verified_report_gate_required') is True
                                and euro_out_evidence_unchanged(player,packet)
                                and all(rotation_valid(joint['expected_minutes'][s],200,40) for s in SIDES)
                                and all(joint['expected_minutes'][s].get(pid,0)==0 for s in SIDES for pid in joint['excluded_player_ids'][s])):
                            result['S2']=dict(status='EXISTING_OFFICIAL_OUT_CONDITIONAL_SCORE',minutes=joint['expected_minutes'],
                                score=s2['scenarios']['S2'],sha256=s2['sha256'])
            result['status']='CONFLICT' if result['conflicts'] else 'WINDOW_LOCKED' if not near else 'HISTORICAL_READY' if result['S1'] else 'COLLECTING_HISTORY'
            rows[league]=result
        for league,row in rows.items():row['diagnostic']=roster_diagnostic(row,bundle['leagues'][league],now)
        ok=bool(rows) and all(r['status']=='HISTORICAL_READY' and r['S2'] is not None for r in rows.values())
        return outcome('PASS' if ok else 'FALLBACK',None if ok else 'ROSTER_OR_WINDOW_INCOMPLETE',
            dict(leagues=rows,network_requests=0,availability_probability=None,production_changed=False),len(rows))

# In-process, report-only cache. No external provider, persistent cache,
# model fit or archive mutation. Stat signatures are change indicators, not
# substitute cryptographic verification of a new file.
QUANT_CACHE_TTL=3600
QUANT_CACHE_MAX_BYTES=2*1024*1024
QUANT_SIGNATURE_MAX_ENTRIES=8192
QUANT_SIGNATURE_MAX_SECONDS=3


def quant_input_pin(paths,*,diagnostic=None):
    """Bounded metadata manifest including WAL, file identity and ctime.

    Missing optional paths are represented explicitly; symlink, permission,
    size/time budget or unstable directory disables reuse. No content is read.
    """
    started=time.monotonic();entries=[]
    def visit(path,optional=False):
        if len(entries)>=QUANT_SIGNATURE_MAX_ENTRIES or time.monotonic()-started>QUANT_SIGNATURE_MAX_SECONDS:
            raise ValueError('QUANT_SIGNATURE_BUDGET')
        try:s=path.lstat()
        except FileNotFoundError:
            if not optional:raise
            entries.append((str(path),None));return
        if not (stat.S_ISDIR(s.st_mode) or stat.S_ISREG(s.st_mode)):
            raise ValueError('QUANT_SIGNATURE_TYPE')
        signature=(s.st_dev,s.st_ino,s.st_mode,s.st_uid,s.st_size,s.st_mtime_ns,s.st_ctime_ns)
        entries.append((str(path),signature))
        if stat.S_ISDIR(s.st_mode):
            with os.scandir(path) as it:
                children=[]
                for child in it:
                    if len(entries)+len(children)>=QUANT_SIGNATURE_MAX_ENTRIES or time.monotonic()-started>QUANT_SIGNATURE_MAX_SECONDS:
                        raise ValueError('QUANT_SIGNATURE_BUDGET')
                    children.append(Path(child.path))
            for child in sorted(children):visit(child)
            end=path.lstat()
            if (end.st_dev,end.st_ino,end.st_mode,end.st_uid,end.st_size,end.st_mtime_ns,end.st_ctime_ns)!=signature:
                raise ValueError('QUANT_SIGNATURE_CHANGED')
    if not paths:
        if diagnostic is not None:diagnostic['reason']='NO_CACHE_INPUTS'
        return None
    try:
        for path in sorted(set(Path(p).absolute() for p in paths)):
            visit(local_path(path),optional=True)
        return digest(entries)
    except (ValueError,OSError,TypeError,RuntimeError) as exc:
        if diagnostic is not None:diagnostic['reason']=failure(exc)
        return None


def ledger_inputs(path):
    p=Path(path)
    # SHM changes on SQLite reads; WAL changes on writes. Include DB and WAL,
    # plus rollback journal for non-WAL mode, not a read-generated SHM file.
    return [p,Path(str(p)+'-wal'),Path(str(p)+'-journal')]


class QuantReportCache:
    def __init__(self):self.entries={}

    def run(self,name,fn,paths,now,accepted):
        started=time.monotonic();before_diagnostic={}
        before=quant_input_pin(paths,diagnostic=before_diagnostic)
        old=self.entries.get(name)
        if (before and old and before==old['input_sha256'] and
                0<=now-old['verified_at_utc']<QUANT_CACHE_TTL and
                digest(old['report'])==old['report_sha256']):
            # Copy to prevent accidental mutation of the memory cache.
            return json.loads(json.dumps(old['report'])),dict(mode='UNCHANGED_CACHE',
                verified_at_utc=old['verified_at_utc'],input_sha256=before,
                report_sha256=old['report_sha256'],age_seconds=now-old['verified_at_utc'],
                seconds=round(time.monotonic()-started,3))
        self.entries.pop(name,None)
        value=fn()
        # If the input set was changed during the read, do not cache it.
        # The existing validators still decide whether the live report is usable.
        after_diagnostic={}
        after=quant_input_pin(paths,diagnostic=after_diagnostic) if before else None
        meta=dict(mode='FRESH_READ',verified_at_utc=now,age_seconds=0,
            input_sha256=before if before==after else None,report_sha256=digest(value),
            seconds=round(time.monotonic()-started,3))
        raw=json.dumps(value,allow_nan=False)
        if before and before==after and accepted(value) and len(raw.encode())<=QUANT_CACHE_MAX_BYTES:
            self.entries[name]=dict(input_sha256=before,verified_at_utc=now,
                report_sha256=meta['report_sha256'],report=json.loads(raw))
        else:
            meta['mode']='FRESH_READ_NOT_CACHED'
            meta['cache_refusal_reason']=(before_diagnostic.get('reason') if not before else
                after_diagnostic.get('reason') if not after else
                'QUANT_SIGNATURE_CHANGED' if before!=after else
                'QUANT_REPORT_NOT_ADMITTED' if not accepted(value) else
                'QUANT_REPORT_CACHE_BYTES_LIMIT') or 'QUANT_SIGNATURE_UNAVAILABLE'
        return value,meta


class PairedBudgetWitness:
    """Cache only a proven lower bound of over-budget protocol membership.

    A witness is not a result cache and never grants archive admission. If
    one directory/plan disappears, a fresh bounded discovery is required.
    """
    def __init__(self):self.members=()

    @staticmethod
    def plan_marker(folder):
        for path in (folder/'plan.json',folder/'policy.json'):
            if path.is_file() and not path.is_symlink():return path
        return next((p for p in folder.glob('plan-*.json') if p.is_file() and not p.is_symlink()),None)

    def count(self,root,protocols,limit):
        if len(self.members)==limit+1:
            try:
                if all(folder.is_dir() and not folder.is_symlink() and local_path(folder)==folder
                       and marker.is_file() and not marker.is_symlink() for folder,marker in self.members):
                    return limit+1,True
            except (ValueError,OSError):pass
        self.members=()
        found=list(islice(protocols(root),limit+1))
        if len(found)>limit:
            witness=[]
            for family,folder in found:
                marker=self.plan_marker(folder)
                if marker is None:break
                witness.append((folder,marker))
            if len(witness)==limit+1 and len({folder for folder,_ in witness})==limit+1:self.members=tuple(witness)
        return len(found),False


class QuantCalibrationCriticAgent:
    def __init__(self,state,root):
        self.state=state;self.root=root;self.cache=QuantReportCache();self.active_job=None;self.paired_budget=PairedBudgetWitness()
        self.paired_continuation=None
        self.paired_continuation_requested=False
        self.paired_continuation_cutoff=None
        self.deadline=None

    def _advance_paired(self,reader,now):
        from hybrid_engine.paired_archive_continuation import PairedArchiveContinuation
        try:
            if self.paired_continuation is None:
                self.paired_continuation=PairedArchiveContinuation(self.root,reader,
                    self.paired_continuation_cutoff if self.paired_continuation_cutoff is not None else now+POLL,
                    index_dir=self.state.get('a3_index_dir'),window_only=self.state.get('a3_rolling_only',False))
            return self.paired_continuation.advance(now,deadline=self.deadline)
        except ERRORS:
            self.paired_continuation=None
            raise

    def acknowledge_committed(self,result):
        # The cursor is retired only after the complete generation has been
        # reopened and committed, never merely because a late job returned.
        scan=self.paired_continuation
        coverage=((result or {}).get('data',{}).get('reports',{}).get('paired_archive') or {}).get('coverage',{})
        terminal_states = ('WINDOW_COMPLETE','WINDOW_COMPLETE_WITH_FAILURES') if getattr(scan,'window_only',False) else ('COMPLETE','COMPLETE_WITH_FAILURES')
        bound=(scan is not None and coverage.get('total')==len(scan.members)
                and coverage.get('cutoff_utc')==scan.cutoff
                and coverage.get('inventory_sha256')==scan.membership_sha256
                and coverage.get('labels_sha256')==scan.labels_sha256)
        terminal=bound and coverage.get('state') in terminal_states and coverage.get('scanned')==len(scan.members)
        checkpoint=getattr(scan,'checkpoint',None)
        if checkpoint is not None and bound and coverage.get('scanned')==scan.position and (
                terminal or coverage.get('state')=='PENDING'):
            # Only an already reopened central commit marker authorizes a
            # restart prefix. Unaccepted worker results remain derived hints.
            checkpoint.commit(scan,terminal)
        if terminal:
            self.paired_continuation=None
            self.paired_continuation_requested=False
            self.paired_continuation_cutoff=None

    def audit(self,now):
        # Never extend a caller's earlier deadline; cap each A3 invocation.
        local_soft_deadline=time.monotonic()+25.0
        self.deadline=min(self.deadline,local_soft_deadline) if self.deadline is not None else local_soft_deadline
        from hybrid_engine.paired_archive_audit import audit,protocols,MAX_PROTOCOLS,archive_failure
        from hybrid_engine.v3_rate_cap_experiment import evaluate
        from hybrid_engine.v3_shrink_experiment import validate_fixed_protocol
        reports={};errors={};jobs=[];performance={}
        reader=self.state.get('ledger_reports')
        worker=self.state.get('nba_p0_background')
        assessments=self.state.get('current_assessments')
        europe=self.state.get('euroleague_forward_players')
        if reader:
            # The original audit reads all three label archives BEFORE this
            # same limit. Refuse an over-budget inventory first. Never enlarge
            # the protected MAX_PROTOCOLS or silently evaluate a partial cohort.
            started=time.monotonic()
            try:
                if self.paired_continuation is not None:
                    # The frozen inventory is already admitted. Finalization
                    # rechecks membership and plan pins; don't rescan the
                    # witness's 33 paths for every four-protocol page.
                    count,reused=len(self.paired_continuation.members),True
                else:
                    count,reused=self.paired_budget.count(self.root,protocols,MAX_PROTOCOLS)
                continuation_enabled=bool(self.state.get('a3_index_dir') or
                    os.environ.get('ZEYNAL_A3_INDEX_DIR') or self.state.get('a3_rolling_only') or
                    self.paired_continuation_requested)
                if count>MAX_PROTOCOLS and not continuation_enabled:
                    # First pass is a cheap inventory-only preflight. Mark the
                    # next cycle for bounded continuation, but do not read any
                    # expensive label archive in this invocation.
                    self.paired_continuation_requested=True
                    if self.paired_continuation_cutoff is None:self.paired_continuation_cutoff=now+POLL
                    raise ValueError('PAIRED_AUDIT_PROTOCOL_SCAN_BUDGET')
                if count>MAX_PROTOCOLS or continuation_enabled:
                    # The explicitly enabled continuation reads at most PAGE_SIZE
                    # protocols per advance and never publishes partial cohorts
                    # as a complete result.
                    self.paired_continuation_requested=True
                    performance['paired_preflight']=dict(mode='BOUNDED_CONTINUATION',
                        observed_at_least=count,limit=MAX_PROTOCOLS,seconds=round(time.monotonic()-started,3))
                    jobs.append(('paired_archive',lambda:self._advance_paired(reader,now),[],lambda v:False))
                else:
                    self.paired_continuation=None
                    self.paired_continuation_requested=False
                    performance['paired_preflight']=dict(mode='PROTOCOL_COUNT',observed=count,limit=MAX_PROTOCOLS,
                    seconds=round(time.monotonic()-started,3))
                    jobs.append(('paired_archive',lambda:audit(self.root,reader,now=now),[],lambda v:False))
            except ERRORS as exc:
                errors['paired_archive']=archive_failure(exc)
                performance['paired_preflight']=dict(mode='REFUSED_BEFORE_LABEL_SCAN',observed_at_least=MAX_PROTOCOLS+1 if errors['paired_archive']=='PAIRED_AUDIT_PROTOCOL_SCAN_BUDGET' else None,
                    limit=MAX_PROTOCOLS,seconds=round(time.monotonic()-started,3))
        if worker:
            db=ledger_inputs(worker.ledger.path)
            jobs.append(('nba_original',lambda:RuntimeLedgerReports(worker.ledger.path).read('NBA',settled_only=True),db,
                lambda v:v.get('status')=='VERIFIED_LIVE_REPORT'))
        if worker and assessments:
            jobs.append(('fixed_v3_experiments',lambda:evaluate(assessments.root,worker.ledger.path),
                db+[assessments.root/'policy.json',assessments.root/'records'],lambda v:v.get('status')=='DEVELOPMENT_COHORT_MATCHED'))
        if europe:
            jobs.append(('euroleague',lambda:europe.report(probability=False),
                [europe.service.registry.root,europe.records,europe.assets],lambda v:v.get('status')=='DESCRIPTIVE_NOT_CALIBRATED'))
        cup=(self.state.get('europe_services') or {}).get('EUROCUP')
        cup_reader=(self.state.get('europe_prediction_reports') or {}).get('EUROCUP')
        if cup is not None and cup_reader is not None:
            jobs.append(('eurocup_original',lambda:cup_reader.read('EUROCUP'),
                [cup.registry.root],lambda v:v.get('status')=='VERIFIED_LIVE_REPORT' and v.get('league')=='EUROCUP'))
        for name,fn,paths,accepted in jobs:
            if self.deadline is not None and time.monotonic()>=self.deadline:
                errors[name]='A3_JOB_DEFERRED_DEADLINE'
                performance[name]=dict(mode='DEFERRED_DEADLINE',seconds=0)
                continue
            self.active_job=name;started=time.monotonic()
            try:
                if name=='fixed_v3_experiments':
                    # Refuse an incompatible immutable policy before recursively
                    # walking record metadata. The evaluator revalidates on read.
                    validate_fixed_protocol(assessments.root)
                def compact():
                    value=fn()
                    if name in ('nba_original','eurocup_original'):value={k:value[k] for k in ('status','league','groups','unique_fixtures','pending') if k in value}
                    elif name=='fixed_v3_experiments':value={k:value[k] for k in ('status','metrics','cohort_sha256','policy_sha256','prospective_validation') if k in value}
                    elif name=='euroleague':value={k:v for k,v in value.items() if k!='last_candidates'}
                    return value
                value,meta=self.cache.run(name,compact,paths,now,accepted)
                reports[name]=value;performance[name]=meta
            except ERRORS as exc:
                self.cache.entries.pop(name,None)
                errors[name]=(archive_failure(exc) if name=='paired_archive' else failure(exc));performance[name]=dict(mode='REFUSED',seconds=round(time.monotonic()-started,3))
        self.active_job=None
        paired=reports.get('paired_archive') or {}
        if any(v.get('status')=='FAILED' for v in paired.get('archives',{}).values()) or any(v.get('status')=='FAILED' for v in paired.get('protocols',[])):
            errors['paired_archive']='PARTIAL_ARCHIVE_READ'
        elif paired.get('coverage',{}).get('state','').startswith('WINDOW_'):
            errors['paired_archive']='ROLLING_WINDOW_NOT_FULL_ACCEPTANCE'
        elif paired.get('coverage',{}).get('state')=='PENDING':
            errors['paired_archive']='PAIRED_CONTINUATION_PENDING'
        # Limits remain explicit, including failures before a report could be constructed.
        limits=sorted(set(paired.get('limit_reasons',[])) | {v for v in errors.values() if any(k in v for k in ('LIMIT','BUDGET','DEADLINE','TIMEOUT','INTERRUPT'))})
        eu=reports.get('euroleague') or {}
        n=eu.get('original_settled',0)+(reports.get('nba_original') or {}).get('unique_fixtures',0)
        n+=(reports.get('eurocup_original') or {}).get('unique_fixtures',0)
        ok=bool(reports) and not errors and n>0
        return outcome('PASS' if ok else 'FALLBACK',None if ok else 'ARCHIVE_PARTIAL_OR_UNAVAILABLE',
            dict(reports=reports,errors=errors,limit_reasons=limits,performance=performance,cache_hits=sum(x.get('mode')=='UNCHANGED_CACHE' for x in performance.values()),network_requests=0,automatic_promotion=False,
                calibration_status='NOT_CALIBRATED',read_only=True),n)


class StageSealError(ValueError):
    """Safe structured diagnosis: no raw payload, secret or arbitrary path."""
    def __init__(self,idx,detail,*,expected=None,observed=None,cycle=None):
        super().__init__('AGENT_STAGE_SEAL_REFUSED')
        self.idx=idx;self.detail=detail;self.expected=expected;self.observed=observed;self.cycle=cycle

    def render(self):
        lines=[STAGES[self.idx]+' · '+FILES[self.idx]+' · '+self.detail]
        if self.cycle is not None:lines.append('Çevrim: '+self.cycle)
        if self.expected is not None:lines.append('Beklenen SHA: '+self.expected)
        if self.observed is not None:lines.append('Okunan SHA: '+self.observed)
        return '\n'.join(lines)


def read_seal(path,idx,cycle,parents):
    def refuse(detail,**kw):raise StageSealError(idx,detail,cycle=cycle,**kw)
    try:
        with central_io('SEAL_LOCAL_PATH',path):path=local_path(path)
        with central_io('SEAL_LSTAT',path):
            try:info=path.lstat()
            except FileNotFoundError:refuse('FILE_MISSING_OR_NOT_REGULAR')
        if not stat.S_ISREG(info.st_mode):refuse('FILE_MISSING_OR_NOT_REGULAR')
        if info.st_size>MAX_BUNDLE:refuse('FILE_SIZE_LIMIT')
        with central_io('SEAL_READ',path):w=json.loads(path.read_text())
    except (StageSealError,CentralIOError):raise
    except (UnicodeError,json.JSONDecodeError):refuse('JSON_DECODE_FAILED')
    except ValueError:refuse('LOCAL_PATH_REFUSED')
    return validate_seal(w,idx,cycle,parents)

def validate_seal(w,idx,cycle,parents):
    def refuse(detail,**kw):raise StageSealError(idx,detail,cycle=cycle,**kw)
    if not isinstance(w,dict) or not isinstance(w.get('payload'),dict):refuse('ENVELOPE_SCHEMA')
    p=w['payload'];pin=w.get('sha256')
    if not isinstance(pin,str) or not re.fullmatch('[0-9a-f]{64}',pin):refuse('SHA_FORMAT')
    try:actual=digest(p)
    except (TypeError,ValueError,OverflowError):refuse('CANONICAL_JSON_INVALID')
    if actual!=pin:refuse('SHA_MISMATCH',expected=pin[:12],observed=actual[:12])
    for key,expected in (('agent',STAGES[idx]),('cycle',cycle),('format',VERSION),
            ('module','hybrid_engine/pipeline_orchestrator.py'),('upstream_sha256',parents)):
        if p.get(key)!=expected:refuse('FIELD_'+key.upper())
    if type(p.get('records')) is not int or p['records']<0:refuse('FIELD_RECORDS')
    if p.get('status') not in ('PASS','FALLBACK'):refuse('FIELD_STATUS')
    if not isinstance(p.get('data'),dict):refuse('FIELD_DATA')
    if (type(p.get('completed_at_utc')) is not int or p['completed_at_utc']<=0
            or type(p.get('seconds')) not in (int,float) or not math.isfinite(p['seconds'])
            or p['seconds']<0):refuse('FIELD_TIMING')
    return w


def stamp(t):
    return datetime.fromtimestamp(t,ZoneInfo('Europe/Istanbul')).strftime('%d.%m %H:%M:%S TSİ') if type(t) is int else '—'

class TelegramPresenterAgent:
    def present(self,seals):
        lines=['ZEYNAL | 4 AJAN | İZOLE MERKEZİ DENETİM']
        for w in seals:
            p=w['payload']
            lines.extend([p['agent']+' · '+p['status']+' · '+str(p['records'])+' kayıt',
                '  '+stamp(p['completed_at_utc'])+' · '+str(p['seconds'])+' sn · '+w['sha256'][:12],
                '  '+p['module']+(' · '+p['reason'] if p['reason'] else '')])
        a,b,c=[w['payload']['data'] for w in seals]
        source_rows=a.get('leagues',{});roster_rows=b.get('leagues',{})
        for league in dict.fromkeys((*source_rows,*roster_rows)):
            source=source_rows.get(league,{})
            row=roster_rows.get(league) or dict(fixture=source.get('fixture'),
                status='UNVERIFIED',diagnostic='A2_RESULT_UNAVAILABLE',
                original_score=source.get('original_score'))
            fixture=row.get('fixture') or {}
            lines.append(league+(' · '+' – '.join(fixture['teams']) if fixture.get('teams') else ''))
            first=source.get('diagnostic',source.get('status','UNVERIFIED'))
            second=row.get('diagnostic',row['status'])
            prior=source.get('last_verified_fixture') or {}
            if prior:
                lines.append('  Son doğrulanmış fikstür (arşiv kimliği): '+prior['fixture_id']+
                    ' · '+stamp(prior['source_observed_at_utc']))
            for side,d in source.get('registration_diagnostics',{}).items():
                lines.append('  Kadro '+side+' · '+d['status']+' · '+d.get('reason','-')+
                    ' · '+str(d.get('payload_type','?'))+' / '+str(d.get('payload_count','?'))+
                    ' · SHA '+str(d.get('document_sha256','-'))[:12])
            if second=='UNVERIFIED · '+first:lines.append('  A1/A2: '+first+' · kadro doğrulanmadı')
            else:lines.extend(['  A1: '+first,'  A2: '+second])
            missing=[]
            for key,q in (('S0',row.get('original_score')),('S1',(row.get('S1') or {}).get('score')),('S2',(row.get('S2') or {}).get('score'))):
                if q and all(k in q for k in ('home','away','total')):
                    lines.append('  '+key+' · '+format(q['home'],'.2f')+' – '+format(q['away'],'.2f')+' · Σ '+format(q['total'],'.2f')+(' · KOŞULLU' if key=='S2' else ' · ARŞİV' if source.get('archive_only') and key=='S0' else ''))
                else:missing.append(key)
            if missing:lines.append('  '+', '.join(missing)+' · SAYISAL ADAY YOK')
        eu=c.get('reports',{}).get('euroleague',{})
        original=eu.get('original') or {}
        if original:
            lines.append('EuroLeague n='+str(eu['original_settled'])+' · MAE '+format(original['total']['mae'],'.2f')+
                ' · Brier '+format(original['winner']['brier'],'.4f')+' · ECE '+format(original['winner']['home_or_under_calibration']['ece'],'.4f'))
        cup=c.get('reports',{}).get('eurocup_original') or {}
        if cup:
            lines.append('EuroCup · arşiv denetimi · '+str(cup.get('unique_fixtures',0))+' maç · '+str(cup.get('status')))
            for group in cup.get('groups',[])[:12]:
                lines.append('  '+group['model_version']+' · n='+str(group['n'])+
                    ' · toplam MAE '+format(group['total_mae'],'.2f'))
        fixed=c.get('reports',{}).get('fixed_v3_experiments',{})
        if fixed.get('status')=='DEVELOPMENT_COHORT_MATCHED':
            lines.append('NBA sabit geliştirme kohortu (ileriye dönük kanıt değil):')
            for k,v in fixed['metrics'].items():
                lines.append('  '+k+' · n='+str(v['n'])+' · MAE '+format(v['total_mae'],'.2f')+' · bias '+format(v['total_bias'],'+.2f'))
        quarantine=c.get('central_archive_quarantine') or {}
        if quarantine:
            lines.append('Merkezi arşiv · '+quarantine['status']+' · '+str(quarantine['inaccessible_cycles'])+
                ' INACCESSIBLE · Korundu; kullanılmadı · A3 erişilebilir kapsam ayrı.')
        paired=c.get('reports',{}).get('paired_archive') or {}
        coverage=paired.get('coverage') or {}
        if coverage:
            lines.append('Eşleştirilmiş arşiv · '+str(coverage['scanned'])+'/'+str(coverage['total'])+
                ' protokol · '+coverage['state']+' · kesit '+stamp(coverage['cutoff_utc']))
            lines.append('  Kalan protokol: '+str(coverage['total']-coverage['scanned']))
        restart=paired.get('restart_checkpoint') or {}
        if restart:
            lines.append('A3 kalıcı devam · '+str(restart.get('state','UNKNOWN'))+
                ' · önceki mühürlü hedef '+str(restart.get('saved_position',0))+
                ' · yeniden doğrulanan '+str(restart.get('revalidated_protocols',0))+
                ' · metadata doğrulaması; soğuk içerik denetimi değil.')
        for code in ('NBA','EUROLEAGUE','EUROCUP'):
            archive=paired.get('archives',{}).get(code)
            if archive is not None:
                eligible=archive.get('eligible_fixtures')
                lines.append('  '+code+' · '+str(archive.get('status','UNKNOWN'))+
                    ' · uygun maç: '+(str(eligible) if eligible is not None else 'doğrulanmadı')+
                    (' · '+str(archive['reason']) if archive.get('reason') else ''))
        perf=c.get('performance',{})
        for k,v in c.get('errors',{}).items():
            budget=perf.get('paired_preflight',{}) if k=='paired_archive' else {}
            suffix=' · ≥'+str(budget['observed_at_least'])+'/'+str(budget['limit'])+' protokol; etiket taraması yapılmadı' if budget.get('observed_at_least') is not None and budget.get('mode')!='BOUNDED_CONTINUATION' else ''
            if budget.get('mode')=='BUDGET_WITNESS_REUSED':suffix+=' · bütçe kanıtı tekrar kullanıldı'
            lines.append('Arşiv engeli: '+k+' · '+v+suffix)
        for k,m in perf.items():
            if k=='paired_preflight':continue
            lines.append('  '+k+' · '+m['mode']+' · '+str(m['seconds'])+' sn'+(' · veri kontrolü '+stamp(m['verified_at_utc']) if m.get('verified_at_utc') else '')+(' · '+m['cache_refusal_reason'] if m.get('cache_refusal_reason') else ''))
        if perf:lines.append('Quant önbellek: '+str(c.get('cache_hits',0))+' isabet')
        legacy=a.get('legacy',[])
        unseen=[x['name'] for x in legacy if x['execution']=='NOT_OBSERVED']
        if unseen:lines.append('İşçiler henüz gözlenmedi: '+', '.join(unseen))
        for x in legacy:
            if x['execution']!='NOT_OBSERVED':lines.append(x['name']+' · '+x['execution']+' · '+stamp(x['last_at_utc'])+' · n='+str(x['record_count']))
        lines.append('Sıfır yeni kaynak/piyasa isteği. Arşiv gözlemi; kalibre edilmedi. Korunan üreticiler ayrı çalışır.')
        return outcome('PASS',None,dict(text='\n'.join(lines)),len(seals))


COMMIT_FILE='commit.json'
COMMIT_FORMAT='CENTRAL_AUDIT_COMMIT_V1'


# Unknown physical size is not treated as zero. Reserve a full maximum
# four-bundle generation plus commit allowance against the logical budget.
BLOCKED_CYCLE_RESERVE=4*MAX_BUNDLE+32768


def read_generation_relative(folder):
    """Recovery only for an already listed, complete central generation.
    OS access checks still apply. No symlink, mode changes, copying or writes.
    Every seal and (where applicable) commit marker must validate.
    """
    if not re.fullmatch(r'(?:cycle|generation)-[0-9]{19}',folder.name):
        raise ValueError('AGENT_ARCHIVE_CYCLE_ID')
    root=local_path(folder.parent)
    cycle=folder.name.split('-',1)[1]
    parents=[];seals=[];size=0
    with central_io('DIRFD_GENERATION_READ',folder):
        rootfd=os.open(root,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
        try:
            require_owner(root,os.fstat(rootfd),'DIRFD_ROOT_OWNER')
            fd=os.open(folder.name,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW,dir_fd=rootfd)
            try:
                require_owner(folder,os.fstat(fd),'DIRFD_GENERATION_OWNER')
                names=set(os.listdir(fd))
                expected=set(FILES)|({COMMIT_FILE} if folder.name.startswith('generation-') else set())
                if not expected<=names or len(names)>16:
                    raise ValueError('AGENT_DIRFD_COMPLETE_GENERATION_REQUIRED')
                def load(name,limit):
                    nonlocal size
                    with central_io('DIRFD_ENTRY_STAT',folder/name):
                        info=os.stat(name,dir_fd=fd,follow_symlinks=False)
                    if not stat.S_ISREG(info.st_mode):raise ValueError('AGENT_ARCHIVE_ENTRY_REFUSED')
                    require_owner(folder/name,info,'DIRFD_ENTRY_OWNER')
                    if info.st_size>limit:raise ValueError('AGENT_FILE_OR_SIZE_REFUSED')
                    with central_io('DIRFD_ENTRY_OPEN',folder/name):
                        child=os.open(name,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK,dir_fd=fd)
                    try:
                        opened=os.fstat(child)
                        sig=lambda v:(v.st_dev,v.st_ino,v.st_uid,v.st_mode,v.st_size,v.st_mtime_ns,v.st_ctime_ns)
                        if sig(opened)!=sig(info):raise ValueError('AGENT_DIRFD_ENTRY_CHANGED')
                        with os.fdopen(child,'rb',closefd=False) as stream:raw=stream.read(limit+1)
                        if len(raw)!=info.st_size or sig(os.fstat(child))!=sig(info):
                            raise ValueError('AGENT_DIRFD_ENTRY_CHANGED')
                        size+=len(raw)
                        return json.loads(raw)
                    finally:os.close(child)
                for idx,name in enumerate(FILES):
                    w=validate_seal(load(name,MAX_BUNDLE),idx,cycle,parents)
                    parents.append(w['sha256']);seals.append(w)
                if COMMIT_FILE in expected:
                    marker=load(COMMIT_FILE,32768)
                    body=dict(format=COMMIT_FORMAT,cycle=cycle,stage_sha256=parents)
                    if marker!={'payload':body,'sha256':digest(body)}:raise ValueError('AGENT_COMMIT_MARKER_PIN')
                for name in names-expected:
                    info=os.stat(name,dir_fd=fd,follow_symlinks=False)
                    if not stat.S_ISREG(info.st_mode):raise ValueError('AGENT_ARCHIVE_ENTRY_REFUSED')
                    require_owner(folder/name,info,'DIRFD_ENTRY_OWNER');size+=info.st_size
                if set(os.listdir(fd))!=names:raise ValueError('AGENT_DIRFD_GENERATION_CHANGED')
            finally:os.close(fd)
        finally:os.close(rootfd)
    return cycle,seals,size

def archive_inventory(root,*,repairs=None,blocked=None,recovered=None):
    """Isolate access-denied generations, without deleting or moving evidence.

    Root and lock remain mandatory and owner-bound. Denied generations count
    toward the cycle limit and a conservative logical byte reservation.
    Other I/O or structural errors still fail closed. No symlink following.
    """
    folders=[];used=0;incomplete=[];ready=[]
    if blocked is None:blocked=[]
    with central_io('ARCHIVE_ROOT_LSTAT',root):root_info=root.lstat()
    if not stat.S_ISDIR(root_info.st_mode):raise ValueError('AGENT_ARCHIVE_ENTRY_REFUSED')
    require_owner(root,root_info,'ARCHIVE_ROOT_OWNER')
    with central_io('ARCHIVE_LIST',root):entries=sorted(root.iterdir())
    for folder in entries:
        if not folder.name.startswith(('cycle-','generation-','.pending-')):continue
        if len(folders)>=MAX_CYCLES:raise ValueError('AGENT_ARCHIVE_LIMIT')
        folders.append(folder)
        legacy=folder.name.startswith('cycle-')
        new=folder.name.startswith('generation-')
        if (legacy or new) and re.fullmatch(r'[0-9]{19}',folder.name.split('-',1)[1]) is None:
            raise ValueError('AGENT_ARCHIVE_CYCLE_ID')
        names=set();size=0;known=[]
        try:
            with central_io('GENERATION_LSTAT',folder):info=folder.lstat()
            if not stat.S_ISDIR(info.st_mode):raise ValueError('AGENT_ARCHIVE_ENTRY_REFUSED')
            require_owner(folder,info,'GENERATION_OWNER')
            if repairs is not None:owned_access(folder,0o500,'DIRECTORY',repairs)
            with central_io('GENERATION_LOCAL_PATH',folder):folder=local_path(folder)
            with central_io('GENERATION_LIST',folder):children=list(folder.iterdir())
            for child in children:
                if len(names)>=16:raise ValueError('AGENT_ARCHIVE_ENTRY_LIMIT')
                with central_io('ENTRY_LSTAT',child):child_info=child.lstat()
                if not stat.S_ISREG(child_info.st_mode):raise ValueError('AGENT_ARCHIVE_ENTRY_REFUSED')
                require_owner(child,child_info,'ENTRY_OWNER')
                size+=child_info.st_size;names.add(child.name)
                if child.name in (*FILES,COMMIT_FILE):known.append(child)
            # Inspect all entries before adding any missing known file bits.
            if repairs is not None:
                for child in known:owned_access(child,0o400,'FILE',repairs)
        except CentralIOError as exc:
            if exc.errno not in (errno.EPERM,errno.EACCES,errno.ENOENT):raise
            # EPERM from pathname metadata is distinct from a genuine owner
            # denial. A complete independently verified dirfd read may recover
            # the generation, but incomplete or corrupt archives stay blocked.
            recovery=None
            if exc.operation=='ENTRY_LSTAT' and exc.errno==errno.EPERM and (legacy or new):
                try:
                    _,_,verified_size=read_generation_relative(folder)
                except ERRORS as secondary:
                    # Retain only fixed operation/category and errno, never raw
                    # exception text. No change to admission or quota reserve.
                    recovery=dict(operation=secondary.operation if isinstance(secondary,CentralIOError)
                        else 'DIRFD_GENERATION_VALIDATION',error_type=type(secondary).__name__,
                        errno=getattr(secondary,'errno',None))
                else:
                    used+=verified_size;ready.append(folder)
                    if recovered is not None:recovered.append(folder)
                    continue
            charge=max(size,BLOCKED_CYCLE_RESERVE)
            used+=charge
            blocked.append(dict(folder=folder,error=exc,charged_bytes=charge,relative_refusal=recovery))
            continue
        used+=size
        if legacy and set(FILES)<=names or new and COMMIT_FILE in names:
            ready.append(folder)
        else:incomplete.append(folder)
    ready.sort(key=lambda p:p.name.split('-',1)[1])
    return folders,used,ready,incomplete


def blocked_report(blocked):
    if not blocked:return ''
    lines=['4 ajan · FALLBACK · AGENT_ARCHIVE_ACCESS_PARTIAL',
        'INACCESSIBLE · inaccessible_cycles='+str(len(blocked))+' · Korundu; kullanılmadı.',
        'Arşiv boyutu tam ölçülemedi; erişilemeyen kayıtlar için kota rezervi uygulanır.']
    for item in blocked[:3]:
        lines.append(item['error'].report())
        recovery=item.get('relative_refusal')
        if recovery:
            lines.append('DIRFD_RECOVERY_REFUSED · '+recovery['operation']+' · '+
                recovery['error_type']+' · errno='+str(recovery['errno']))
    if len(blocked)>3:lines.append('Diğer erişim engelleri: '+str(len(blocked)-3))
    return '\n'.join(lines)



def read_generation(folder):
    cycle=folder.name.split('-',1)[1];parents=[];seals=[]
    for idx in range(4):
        w=read_seal(folder/FILES[idx],idx,cycle,parents)
        parents.append(w['sha256']);seals.append(w)
    if folder.name.startswith('generation-'):
        try:
            with central_io('COMMIT_READ',folder/COMMIT_FILE):marker=read_json(folder/COMMIT_FILE,32768)
            expected=dict(format=COMMIT_FORMAT,cycle=cycle,stage_sha256=parents)
            if marker!={'payload':expected,'sha256':digest(expected)}:
                raise ValueError('AGENT_COMMIT_MARKER_PIN')
        except CentralIOError:raise
        except (ValueError,KeyError,TypeError,OSError) as exc:
            raise StageSealError(3,'COMMIT_MARKER_REFUSED',cycle=cycle) from exc
    return cycle,seals


class PipelineOrchestrator:
    def __init__(self,root,state,*,clock=time.time,monotonic=time.monotonic,limits=LIMITS):
        self.root=Path(root).absolute()/'central-agents'
        self.state=state;self.clock=clock;self.monotonic=monotonic;self.limits=limits
        self.collector=CollectorGatekeeperAgent(state);self.roster=RosterMinutesAuditorAgent()
        self.quant=QuantCalibrationCriticAgent(state,root);self.presenter=TelegramPresenterAgent()
        self.running=False;self.last_status='WAITING';self.active_stage=None;self._lock=threading.Lock()
        self.last_failure=None;self.last_verified_stages=();self.permission_repairs=[];self.blocked_cycles=[]
        self._delivery_ids=deque(maxlen=128);self._delivery_lock=threading.Lock()
        self._roster_pool=ThreadPoolExecutor(max_workers=1,thread_name_prefix='central-roster-readonly')
        self._roster_future=None
        self._quant_pool=ThreadPoolExecutor(max_workers=1,thread_name_prefix='central-quant-readonly')
        self._quant_future=None
        self._stop_requested=threading.Event()
        # Do not let an audit-directory access error crash the protected bot.
        try:
            with central_io('ROOT_LOCAL_PATH',self.root):self.root=local_path(self.root)
            ensure_directory(self.root,self.permission_repairs)
        except (OSError,ValueError) as exc:
            self.last_status=failure(exc);self.last_failure=exc.report() if isinstance(exc,CentralIOError) else failure(exc)

    def claim_delivery(self,update_id):
        # Only duplicate deliveries of the same Telegram update are suppressed.
        # A new manual command always receives its own current report.
        if type(update_id) is not int:return True
        with self._delivery_lock:
            if update_id in self._delivery_ids:return False
            self._delivery_ids.append(update_id);return True

    def _seal(self,folder,cycle,idx,parents,result,start):
        if result['status'] not in ('PASS','FALLBACK'):raise ValueError('AGENT_INVALID_TERMINAL_STATE')
        p=dict(format=VERSION,agent=STAGES[idx],module='hybrid_engine/pipeline_orchestrator.py',
            implementation_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
            cycle=cycle,upstream_sha256=list(parents),completed_at_utc=int(self.clock()),
            seconds=round(self.monotonic()-start,3),**result)
        w=dict(payload=p,sha256=digest(p))
        if len(json.dumps(w,allow_nan=False).encode())>MAX_BUNDLE:raise ValueError('AGENT_BUNDLE_SIZE')
        publish_json(folder/FILES[idx],w)

    def _bounded_roster(self,bundle,now,remaining):
        # Read-only worker. Python cannot kill a running thread: discard late
        # output and never submit a second A2 job until the first has drained.
        if self._roster_future is not None and not self._roster_future.done():
            return outcome('FALLBACK','ROSTER_PREVIOUS_DEADLINE_DRAIN',{},0)
        if remaining<=0:return outcome('FALLBACK','STAGE_DEADLINE_EXCEEDED',{},0)
        self._roster_future=self._roster_pool.submit(self.roster.audit,bundle,now)
        try:return self._roster_future.result(timeout=remaining)
        except FutureTimeout:
            self._roster_future.cancel()
            return outcome('FALLBACK','STAGE_DEADLINE_EXCEEDED',{},0)

    def _quant_quarantine_context(self,result):
        # The blocked generations are already excluded by archive_inventory.
        # Keep the central archive's partial state separate from A3's own
        # authenticated accessible-scope result, including its continuation
        # pins. Do not promote a partial report or admit a blocked generation.
        if not self.blocked_cycles:return result
        data=dict(result['data'])
        data['inaccessible_cycles']=len(self.blocked_cycles)
        data['central_archive_quarantine']=dict(
            status='AGENT_ARCHIVE_ACCESS_PARTIAL',
            state='INACCESSIBLE_PRESERVED_EXCLUDED',
            blocked_cycles=[v['folder'].name for v in self.blocked_cycles],
            inaccessible_cycles=len(self.blocked_cycles),
            reserved_bytes=sum(v['charged_bytes'] for v in self.blocked_cycles),
            overall_archive_complete=False,
            physical_repair_performed=False)
        return dict(result,data=data)

    def _bounded_quant(self,now,remaining):
        # A timed-out Python thread cannot be killed. Never overlap audits:
        # discard its late result, and defer new work until it has drained.
        if self._quant_future is not None and not self._quant_future.done():
            return self._quant_quarantine_context(outcome('FALLBACK','A3_PREVIOUS_DEADLINE_DRAIN',
                dict(time_budget_exceeded=True,inaccessible_cycles=len(self.blocked_cycles)),0))
        if remaining<=0:
            return self._quant_quarantine_context(outcome('FALLBACK','A3_TIME_BUDGET_EXCEEDED',
                dict(time_budget_exceeded=True,inaccessible_cycles=len(self.blocked_cycles)),0))
        def work():
            self.quant.deadline=time.monotonic()+remaining
            try:return self.quant.audit(now)
            finally:self.quant.deadline=None
        self._quant_future=self._quant_pool.submit(work)
        try:
            result=self._quant_future.result(timeout=remaining)
        except FutureTimeout:
            self._quant_future.cancel()
            return self._quant_quarantine_context(outcome('FALLBACK','A3_TIME_BUDGET_EXCEEDED',
                dict(time_budget_exceeded=True,inaccessible_cycles=len(self.blocked_cycles)),0))
        return self._quant_quarantine_context(result)

    def tick(self):
        if self._stop_requested.is_set():return 'STOP_REQUESTED_UNCOMMITTED'
        if not self._lock.acquire(False):return 'WAITING_SINGLE_WRITER'
        fd=None;self.running=True
        self.last_failure=None;self.last_verified_stages=();self.permission_repairs=[];self.blocked_cycles=[]
        try:
            with central_io('ROOT_LOCAL_PATH',self.root):self.root=local_path(self.root)
            ensure_directory(self.root,self.permission_repairs)
            lock=self.root/'writer.lock';fd=open_writer_lock(lock,self.permission_repairs)
            with central_io('WRITER_FLOCK',lock):
                try:fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
                except BlockingIOError:return 'WAITING_SINGLE_WRITER'
            cycles,used,_,_=archive_inventory(self.root,repairs=self.permission_repairs,blocked=self.blocked_cycles)
            if len(cycles)>=MAX_CYCLES:raise ValueError('AGENT_ARCHIVE_LIMIT')
            if used>=MAX_ARCHIVE_BYTES:raise ValueError('AGENT_ARCHIVE_BYTE_LIMIT')
            if self._stop_requested.is_set():
                self.last_status='STOP_REQUESTED_UNCOMMITTED';return self.last_status
            cycle=str(time.time_ns());pending=self.root/('generation-'+cycle)
            # Write in the final directory; no directory rename. Only the last
            # immutable commit marker makes this generation visible to readers.
            ensure_directory(pending,self.permission_repairs,new=True)
            parents=[];quant_result=None
            for idx in range(4):
                if self._stop_requested.is_set():
                    self.last_status='STOP_REQUESTED_UNCOMMITTED';return self.last_status
                self.active_stage=STAGES[idx];started=self.monotonic()
                try:
                    prior=[read_seal(pending/FILES[j],j,cycle,parents[:j]) for j in range(idx)]
                    if idx==0:r=self.collector.collect(int(self.clock()))
                    elif idx==1:r=self._bounded_roster(prior[0]['payload']['data'],int(self.clock()),self.limits[idx]-(self.monotonic()-started))
                    elif idx==2:
                        # 80s cooperative/worker budget, leaving 10s for
                        # sealing and readback. Never admit late worker output.
                        remaining=(80 if self.limits[idx]<0 else max(0,min(80,self.limits[idx]-10-(self.monotonic()-started))))
                        r=self._bounded_quant(int(self.clock()),remaining)
                    else:r=self.presenter.present(prior)
                    if self.monotonic()-started>self.limits[idx]:
                        # Late results remain inadmissible. Retain only fixed
                        # per-job timings as diagnosis, never score/coverage.
                        diagnostic={}
                        if idx==2:
                            timings={}
                            for name in ('paired_preflight','paired_archive','nba_original','fixed_v3_experiments','euroleague','eurocup_original'):
                                seconds=(r.get('data',{}).get('performance',{}).get(name) or {}).get('seconds')
                                if type(seconds) in (int,float) and math.isfinite(seconds) and 0<=seconds<=86400:
                                    timings[name]=dict(mode='DISCARDED_DEADLINE',seconds=seconds)
                            diagnostic=dict(performance=timings)
                        r=outcome('FALLBACK','STAGE_DEADLINE_EXCEEDED',diagnostic,0)
                except ERRORS as exc:r=outcome('FALLBACK',failure(exc),{},0)
                if idx==2:quant_result=r
                # Bound even a failed/incomplete generation's disk footprint.
                with central_io('STAGE_PUBLISH',pending/FILES[idx]):self._seal(pending,cycle,idx,parents,r,started)
                with central_io('GENERATION_BYTE_ACCOUNTING',pending):size=sum(q.stat().st_size for q in pending.iterdir())
                if used+size>MAX_ARCHIVE_BYTES:
                    raise ValueError('AGENT_ARCHIVE_BYTE_LIMIT')
                w=read_seal(pending/FILES[idx],idx,cycle,parents);parents.append(w['sha256'])
                self.last_verified_stages=(*self.last_verified_stages,(STAGES[idx],w['payload']['status'],w['sha256'][:12]))
            if self._stop_requested.is_set():
                self.last_status='STOP_REQUESTED_UNCOMMITTED';return self.last_status
            # Reopen every file in its final location before committing.
            checked=[]
            for idx in range(4):
                checked.append(read_seal(pending/FILES[idx],idx,cycle,checked)['sha256'])
            if checked!=parents:raise ValueError('AGENT_COMMIT_STAGE_PIN')
            body=dict(format=COMMIT_FORMAT,cycle=cycle,stage_sha256=checked)
            marker=dict(payload=body,sha256=digest(body))
            marker_size=len((json.dumps(marker,sort_keys=True,allow_nan=False)+'\n').encode())
            with central_io('FINAL_BYTE_ACCOUNTING',pending):size=sum((pending/name).stat().st_size for name in FILES)
            if used+size+marker_size>MAX_ARCHIVE_BYTES:
                raise ValueError('AGENT_ARCHIVE_BYTE_LIMIT')
            if self._stop_requested.is_set():
                self.last_status='STOP_REQUESTED_UNCOMMITTED';return self.last_status
            with central_io('COMMIT_PUBLISH',pending/COMMIT_FILE):publish_json(pending/COMMIT_FILE,marker)
            read_generation(pending)
            sync_directory(self.root)
            self.quant.acknowledge_committed(quant_result)
            self.last_status='COMPLETE';return self.last_status
        except ERRORS as exc:
            self.last_status=failure(exc)
            self.last_failure=exc.render() if isinstance(exc,StageSealError) else exc.report() if isinstance(exc,CentralIOError) else type(exc).__name__+' · '+self.last_status
            return self.last_status
        finally:
            # Failed generations are retained, not silently cleaned up.
            if fd is not None:os.close(fd)
            self.running=False;self.active_stage=None;self._lock.release()

    async def run(self):
        # Python threads cannot be killed safely. Observe timeout, discard late
        # stage output, drain before another cycle. No replacement worker.
        pool=ThreadPoolExecutor(max_workers=1,thread_name_prefix='central-audit-agents')
        f=None
        try:
            while True:
                f=asyncio.get_running_loop().run_in_executor(pool,self.tick)
                try:await asyncio.wait_for(asyncio.shield(f),timeout=sum(self.limits)+5)
                except asyncio.TimeoutError:
                    self.last_status='WAITING_TIMEOUT_DRAIN'
                    await asyncio.shield(f)
                await asyncio.sleep(POLL)
        finally:
            # Stop admitting new stages, drain the actual writer before its
            # dependent roster executor closes. Never claim a running thread
            # has stopped merely because its asyncio waiter was cancelled.
            self._stop_requested.set()
            if f is not None and not f.done():
                await asyncio.gather(asyncio.shield(f),return_exceptions=True)
            pool.shutdown(wait=False,cancel_futures=True)
            if self._roster_future is not None and not self._roster_future.done():
                await asyncio.gather(asyncio.shield(asyncio.wrap_future(self._roster_future)),return_exceptions=True)
            self._roster_pool.shutdown(wait=False,cancel_futures=True)

    def render(self):
        # Readers must not enumerate a directory while a writer is creating
        # files or committing a generation. No file is created by /test agents.
        lock=self.root/'writer.lock';fd=None
        try:
            with central_io('READER_LOCK_OPEN',lock):
                try:fd=os.open(lock,os.O_RDONLY|os.O_NOFOLLOW)
                except FileNotFoundError:pass
            if fd is not None:
                with central_io('READER_FLOCK',lock):
                    info=os.fstat(fd)
                    if not stat.S_ISREG(info.st_mode):raise ValueError('AGENT_LOCK_NOT_REGULAR')
                    require_owner(lock,info,'READER_LOCK_OWNER')
                    try:fcntl.flock(fd,fcntl.LOCK_SH|fcntl.LOCK_NB)
                    except BlockingIOError:
                        job=self.quant.active_job if self.active_stage==STAGES[2] else None
                        return '4 ajan · WAITING · SINGLE_WRITER_ACTIVE · '+str(self.active_stage or 'Başka süreç')+(' / '+job if job else '')+'\nKaynak/piyasa isteği 0.'
            return self._render_locked()
        finally:
            if fd is not None:os.close(fd)

    def _render_locked(self):
        blocked=[];recovered=[]
        _,_,paths,incomplete=archive_inventory(self.root,blocked=blocked,recovered=recovered)
        # Skip only access-denied generations, never bypass SHA corruption.
        selected=None
        for folder in reversed(paths):
            try:
                if folder in recovered:selected=read_generation_relative(folder)[:2]
                else:selected=read_generation(folder)
                break
            except CentralIOError as exc:
                if not denied_access(exc):raise
                blocked.append(dict(folder=folder,error=exc,charged_bytes=0))
        if selected is None:
            if blocked:
                text=blocked_report(blocked)+'\nGeçerli erişilebilir çevrim yok.'
                if self.last_failure:text+='\nSon yazıcı hatası: '+self.last_failure
                return text+'\nKaynak/piyasa isteği 0.'
            if incomplete and not self.running:
                old=next((p for p in reversed(incomplete) if p.name.startswith('cycle-')),None)
                if old is not None:
                    for idx,name in enumerate(FILES):
                        if not (old/name).is_file():raise StageSealError(idx,'FILE_MISSING_OR_NOT_REGULAR',cycle=old.name.split('-',1)[1])
            status='WAITING' if self.running or self.last_status=='WAITING' else 'FALLBACK'
            lines=['4 ajan · '+status+' · '+self.last_status+' · '+str(self.active_stage or 'İlk kayıt bekleniyor')]
            for agent,seal,pin in self.last_verified_stages:lines.append(agent+' · '+seal+' · '+pin+' · HENÜZ YAYIMLANMADI')
            if self.last_failure:lines.append(self.last_failure)
            if incomplete:lines.append('Yayımlanmamış/eksik çevrim: '+str(len(incomplete))+' · Korundu; kullanılmadı.')
            return '\n'.join(lines)+'\nKaynak/piyasa isteği 0.'
        cycle,seals=selected
        p=seals[3]['payload'];txt=p['data'].get('text','Sunum FALLBACK')
        if not isinstance(txt,str):raise StageSealError(3,'PRESENTATION_TEXT_SCHEMA')
        # Never interpret an absent or failed Presenter as a successful card.
        if p['status']=='FALLBACK':
            txt='ZEYNAL | 4 AJAN | Sunum FALLBACK'
            for w in seals[:3]:
                q=w['payload'];txt+='\n'+q['agent']+' · '+q['status']+' · '+str(q['records'])+' kayıt · '+w['sha256'][:12]+' · '+str(q.get('reason') or '')
        if blocked:txt=blocked_report(blocked)+'\nSon erişilebilir mühürlü çevrim (güncel engel ayrı):\n'+txt
        if recovered:txt+='\nDIRFD_RECOVERED_VERIFIED_GENERATION · '+str(len(recovered))+' çevrim · erişilemeyen '+str(len(blocked))+' · arşiv baytları değişmedi.'
        if incomplete:txt+='\nYayımlanmamış/eksik çevrim: '+str(len(incomplete))+' · Korundu; kullanılmadı.'
        if self.last_failure:txt+='\nSon çevrim hatası: '+self.last_failure+' · Gösterilen kayıt önceki çevrim olabilir.'
        for repair in self.permission_repairs[:6]:txt+='\nİzin onarımı: '+repair['path']+' · '+repair['before']+' → '+repair['after']
        return txt+'\n'+p['agent']+' · '+p['status']+' · '+stamp(p['completed_at_utc'])+' · '+str(p['seconds'])+' sn · '+seals[3]['sha256'][:12]+' · '+str(p['records'])+' kayıt · '+str(p.get('reason') or '')+'\n  '+p['module']+'\nÇevrim '+cycle+' · '+self.last_status+(' · '+self.active_stage if self.active_stage else '')


    def render_safe(self):
        """Report precise refusal without opening unverified downstream data."""
        try:return self.render()
        except StageSealError as exc:
            return '4 ajan · FALLBACK · AGENT_STAGE_SEAL_REFUSED\n'+exc.render()+'\nGeçersiz çevrim kullanılmadı. Arşiv değişmedi. Kaynak/piyasa isteği 0.'
        except CentralIOError as exc:
            return '4 ajan · FALLBACK · AGENT_READ_FAILED\n'+exc.cause_type+' · '+failure(exc)+'\n'+exc.report()+'\nArşiv içerikleri değişmedi. Kaynak/piyasa isteği 0.'
        except ERRORS as exc:
            return '4 ajan · FALLBACK · AGENT_READ_FAILED\n'+type(exc).__name__+' · '+failure(exc)+'\nArşiv değişmedi. Kaynak/piyasa isteği 0.'
