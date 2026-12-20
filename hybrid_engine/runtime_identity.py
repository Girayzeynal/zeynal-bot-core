"""Read-only loaded-service/report provenance; no source queries or model changes."""
import os
import re
import time
import sqlite3
from pathlib import Path

from core.team_identity import digest

SCORE_INPUTS=('team_efficiency','box_pace','opponent_form','periods','players','player_minutes',
              'news','rest_travel','coach','overtime','market')


def _pin(value,length):
    return value if type(value) is str and re.fullmatch('[0-9a-f]{'+str(length)+'}',value) else None


def _class(service):
    return type(service).__module__+'.'+type(service).__qualname__ if service is not None else None


def _label(value):
    return value if type(value) is str and re.fullmatch('[A-Za-z0-9_.:-]{1,200}',value) else None


def _failure(value):
    """Expose only allowlisted, bounded diagnostics; never source URLs or messages."""
    if not isinstance(value,dict):
        return None
    result={}
    for key in ('stage','provider','team_side','error_code','transport_error_type'):
        item=value.get(key)
        if key=='provider':
            if item in ('ESPN','EUROLEAGUE_LIVE'):result[key]=item
        elif key=='team_side':
            if item in ('HOME','AWAY'):result[key]=item
        elif key=='transport_error_type':
            if type(item) is str and re.fullmatch('[A-Za-z][A-Za-z0-9]{0,63}',item):result[key]=item
        elif key=='stage':
            if type(item) is str and re.fullmatch('[A-Z0-9_]{1,48}',item):result[key]=item
        elif key=='error_code':
            if type(item) is str and re.fullmatch('[A-Z0-9_]{1,80}',item):result[key]=item
    event_id=value.get('event_id')
    if type(event_id) is str and event_id.isascii() and event_id.isdigit():
        result['event_id']=event_id
    return result or None


class ObservedAnalysis:
    def __init__(self,base,state,*,research=False):self.base=base;self.state=state;self.research=research
    def __getattr__(self,name):return getattr(self.base,name)

    def mark_telegram_delivery(self,league,*,delivered):
        """Record only a completed Telegram Bot API send, never a prepared report."""
        code=str(league).upper()
        if code not in ('NBA','EUROLEAGUE','EUROCUP') or delivered is not True:return False
        identity=self.state.get('last_analysis_identity',{}).get(code)
        if not isinstance(identity,dict):return False
        identity['actual_telegram_delivery_verified']=True
        identity['evidence']='TELEGRAM_BOT_API_SEND_ACCEPTED'
        identity['telegram_delivery_observed_at_utc']=int(time.time())
        journal=self.state.get('operational_journal')
        if journal is not None and not self.research:
            try:journal.observe('last_analysis',dict(league=code,**identity))
            except (ValueError,OSError,sqlite3.Error):
                self.state['runtime_identity_capture_status']='OBSERVATION_WRITE_FAILED'
        return True

    async def analyze(self,league,*args,**kwargs):
        try:report=await self.base.analyze(league,*args,**kwargs)
        except Exception as exc:
            journal=self.state.get('operational_journal')
            if journal is not None and not self.research:
                try:journal.observe('last_analysis',dict(league=league.upper(),status='ANALYSIS_FAILED',error_type=type(exc).__name__,observed_at_utc=int(time.time()),actual_telegram_delivery_verified=False))
                except (ValueError,OSError,sqlite3.Error):self.state['runtime_identity_capture_status']='OBSERVATION_WRITE_FAILED'
            raise
        # Diagnostics must never turn an otherwise valid response into a failed
        # analysis, or affect the ledger / fallback / publication decisions.
        try:self._observe(league,report)
        except (KeyError,TypeError,ValueError,AttributeError):
            self.state['runtime_identity_capture_status']='UNAVAILABLE_REPORT_METADATA'
        return report

    def _observe(self,league,report):
        code=league.upper()
        if code not in ('NBA','EUROLEAGUE','EUROCUP'):return
        p=report.get('snapshot') or report.get('record') or {}
        version=p.get('model_version');model=p.get('model_digest');pin=digest(p) if p else report.get('forecast_sha256')
        if report.get('status')=='FROZEN_REPLAY_OK' and p:
            component=p['models']['BAYES_QMC'];version=component['prediction']['model'];model=component['model_digest']
        fixture=_label(p.get('fixture_id') or (p.get('fixture') or {}).get('canonical_id'))
        if not p and _pin(pin,64) and code in ('EUROLEAGUE','EUROCUP'):
            # Cache entries can coexist across matches and repeated commands.
            # Bind only to the exact original forecast AND league. Ambiguous
            # metadata must not be promoted into runtime provenance.
            matches=set()
            for entry in self.state.get('premium_reports',{}).values():
                ctx=entry.get('europe_context') or {}
                if ctx.get('original_forecast_sha256')==pin and ctx.get('league',code)==code:
                    version_value=_label(ctx.get('model_version'))
                    digest_value=_pin(ctx.get('model_digest'),64)
                    fixture_value=_label(ctx.get('fixture_id'))
                    if version_value and digest_value:
                        matches.add((version_value,digest_value,fixture_value))
            if len(matches)==1:
                version,model,fixture=next(iter(matches))
        failure=_failure(report.get('failure'))
        reason=report.get('reason') or (report.get('preflight') or {}).get('reason')
        if not reason and failure:
            reason=failure.get('error_code')
        identity=dict(
            observed_at_utc=int(time.time()),service_class=_class(self.base),status=_label(report.get('status')),
            model_version=_label(version),model_digest=_pin(model,64),snapshot_sha256=_pin(pin,64),
            reason=_label(reason),failure=failure,fixture_id=fixture,
            new_record=report.get('new_record') is True,
            evidence='LAST_REPORT_RETURNED_TO_HANDLER_NOT_TELEGRAM_DELIVERY',actual_telegram_delivery_verified=False)
        failures=self.state.setdefault('last_analysis_failure',{})
        if not isinstance(failures,dict):
            failures={}
            self.state['last_analysis_failure']=failures
        if failure:
            failures[code]=dict(failure,observed_at_utc=identity['observed_at_utc'])
        else:
            failures.pop(code,None)
        presented=report.get('presented_model')
        if isinstance(presented,dict) and _pin(presented.get('projection_sha256'),64):
            stamp=presented.get('generated_at_utc')
            if type(stamp) is not int or not 0<stamp<=identity['observed_at_utc']:
                stamp=None
            expiry=presented.get('valid_until_utc')
            inputs=presented.get('score_inputs')
            identity['presented_model']=dict(
                role=_label(presented.get('role')),version=_label(presented.get('version')),
                projection_sha256=presented['projection_sha256'],
                generated_at_utc=stamp,valid_until_utc=expiry if stamp and type(expiry) is int and expiry>stamp else None,
                score_inputs={k:value for k in SCORE_INPUTS if isinstance(inputs,dict)
                              and (value:=_label(inputs.get(k))) is not None})
        self.state.setdefault('last_research_identity' if self.research else 'last_analysis_identity',{})[code]=identity
        journal=self.state.get('operational_journal')
        if journal is not None and not self.research:
            try:journal.observe('last_analysis',dict(league=code,**identity))
            except (ValueError,OSError,sqlite3.Error):self.state['runtime_identity_capture_status']='OBSERVATION_WRITE_FAILED'


def observed_scores(state, now):
    """Summarize exactly what the handler last selected in each league."""
    result={}
    analyses=state.get('last_analysis_identity',{})
    for league in ('NBA','EUROLEAGUE','EUROCUP'):
        entry=analyses.get(league)
        if entry is None:
            result[league]=dict(status='NO_ANALYSIS_OBSERVED')
            continue
        p=entry.get('presented_model')
        if not p:
            result[league]=dict(status='NO_CURRENT_MODEL_PRESENTED',report_status=entry.get('status'),reason=entry.get('reason'))
            continue
        expiry=p.get('valid_until_utc')
        status='CLOCK_UNVERIFIED' if expiry is None else 'WINDOW_CLOSED' if now>=expiry else 'CURRENT_AT_INSPECTION'
        result[league]=dict(p,status=status)
    return result


def describe(state,*,private=False):
    service=state.get('verified_analysis_service')
    chain=[];current=service
    for _ in range(16):
        if current is None:break
        chain.append(_class(current));current=getattr(current,'base',None)
    baseline=state.get('baseline_store');folder=getattr(baseline,'base_dir',None)
    location='NOT_CONFIGURED'
    if folder is not None:
        path=Path(folder).absolute()
        location='DATA_VOLUME_PATH' if path==Path('/data') or Path('/data') in path.parents else 'APPLICATION_FILESYSTEM_PATH'
    scores=observed_scores(state,int(time.time()))
    analyses={league:dict(entry,presented_model=scores[league])
              if league in scores and 'presented_model' in entry else entry
              for league,entry in state.get('last_analysis_identity',{}).items()}
    result=dict(format='READ_ONLY_ANALYSIS_RUNTIME_IDENTITY_V1',reported_release_sha=_pin(os.getenv('ZEYNAL_RELEASE_SHA'),40),
        entry_profile=state.get('entry_profile'),
        research_service_class=_class(state.get('hybrid_nba_service')),
        last_research=state.get('last_research_identity',{}),last_shadow_status=state.get('last_shadow_status'),
        service_chain=chain,last_analysis=analyses,
        last_analysis_failure=state.get('last_analysis_failure',{}),
        identity_status='REPORT_OBSERVED' if state.get('last_analysis_identity') else 'SERVICE_LOADED_ANALYSIS_NOT_OBSERVED',
        legacy_baseline_location=location,data_mount_present=None if state.get('operational_identity') else os.path.ismount('/data'),
        europe_auto_scheduler_enabled=state.get('europe_auto_scheduler_enabled'),
        provider_queries_scope='THIS_DIAGNOSTIC_ONLY',
        data_mount_scope='CHECKS_LITERAL_/data_NOT_USERLAND_ARCHIVE',
        ledger_path_exposed=False,provider_queries=0,forecasts_recomputed=False,production_changed=False)
    if state.get('operational_identity'):
        from hybrid_engine.operational_identity import status
        extra=status(state)
        if not private and 'identity' in extra:
            extra['identity']={k:v for k,v in extra['identity'].items() if k not in ('workspace','application_data_root')}
        result.update(extra)
        i=state['operational_identity']
        result.update(reported_release_sha=i['release_sha'],research_service_class=i['research_service_class'],
                      p0_segment_mode=i['p0_segment_mode'],baseline_sha=i['baseline_sha'],
                      data_mount_present=None,data_mount_scope='NOT_APPLICABLE_USE_WORKSPACE',
                      workspace_verified=i['workspace_verified'])
    return result


def install(state):
    for key in ('verified_analysis_service','hybrid_nba_service'):
        service=state.get(key)
        if service is not None and not isinstance(service,ObservedAnalysis):state[key]=ObservedAnalysis(service,state,research=(key=='hybrid_nba_service'))
