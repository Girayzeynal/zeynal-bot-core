"""Fresh research assessments with stored joint paths; originals are never rewritten.

No fitting in Telegram. No player, news, itinerary or OT effect is invented.
These periodically refreshed assessments have their own clock and descriptive result cohort.
"""
from collections import defaultdict
from copy import deepcopy
import hashlib
import sqlite3
import html
from pathlib import Path
import time

import numpy as np
from core.team_identity import digest
from hybrid_engine import adaptive_models,europe_current_team,nba_dynamic,nba_score_fallback
from hybrid_engine.adaptive_research import Registry,read_wrapper
from hybrid_engine.assessment_storage import encode_paths,decode_paths,native_asset,restore_native
from hybrid_engine.boxes import publish_json
from hybrid_engine.data import Abstain,local_path
from hybrid_engine.distributions import Forecast
from hybrid_engine.europe_prematch import publication_lock
from hybrid_engine.forward_validation import ForwardRegistry
from hybrid_engine.intervals import prediction_intervals
from hybrid_engine.issue90_research import pins,reason
from hybrid_engine.time_policy import (PREMATCH_MINIMUM_LEAD_SECONDS, V3_REFRESH_SECONDS,
    V3_FRESHNESS_SECONDS, MAXIMUM_V3_MODEL_AGE_SECONDS)
from telegram_delivery import tsi

VERSION='CURRENT_RESEARCH_ASSESSMENT_V1'
POLICY=dict(version=VERSION,refresh_seconds=V3_REFRESH_SECONDS,
    candidate_freshness_seconds=V3_FRESHNESS_SECONDS,
    maximum_model_age_seconds=MAXIMUM_V3_MODEL_AGE_SECONDS,
    minimum_lead_seconds=PREMATCH_MINIMUM_LEAD_SECONDS,maximum_records=512,maximum_bytes=256*1024*1024,
    automatic_promotion=False,original_performance_eligible=False)
EUROPE_TARGET_BOX_SHORTAGES=frozenset(('ADAPTIVE_SIX_BOX_GAMES_PER_TARGET_TEAM_REQUIRED',
    'ADAPTIVE_TARGET_TEAM_BOX_HISTORY_STALE'))


class AssessmentRegistry(Registry):
    """Verify publication metadata on scan; authenticate all selected assets on use.

    Avoid decoding every 10,000-path asset for every unrelated match command.
    No cross-request cache and no asset is used without its archived SHA check.
    """
    def _verified_slot(self,slot):
        """Authenticate one publication, its forecast and durable commit receipt."""
        if slot.stat().st_size>65536:raise ValueError('CURRENT_PUBLICATION_SIZE')
        publication=self.publication(slot);ref=publication['forecast']
        if Path(ref['file']).name!=ref['file'] or (self.root/ref['file']).stat().st_size>256*1024:
            raise ValueError('CURRENT_FORECAST_PATH_OR_SIZE')
        p=self.read_asset(ref);key=digest(dict(fixture=p['fixture']['canonical_id'],version=p['version']))
        if slot.stem!='first-'+key or ref['file']!='forecast-'+digest(p)+'.json':
            raise ValueError('CURRENT_PUBLICATION_PIN')
        clocks=[p['source_available_max_utc'],p['prediction_generated_at_utc'],p['snapshot_created_at_utc'],
            publication['first_archived_at_utc'],p['fixture']['start_ts_utc']]
        if (any(type(v) is not int for v in clocks) or p.get('actual') is not None or
                not 0<clocks[0]<=clocks[1]<=clocks[2]<=clocks[3]<=int(time.time()) or
                clocks[3]>=clocks[4] or publication['classification']!='PREMATCH' or
                publication['eligible_for_prospective_audit'] is not True):
            raise ValueError('CURRENT_PUBLICATION_CLOCK')
        receipt_path=self.root/('assessment-commit-'+key+'.json')
        if not receipt_path.is_file():raise Abstain('CURRENT_ASSESSMENT_COMMIT_UNCONFIRMED')
        receipt=read_wrapper(receipt_path,maximum=65536)['payload']
        if (receipt['forecast_sha256']!=ref['sha256'] or receipt['publication_sha256']!=digest(publication) or
                type(receipt['completed_at_utc']) is not int or
                not clocks[3]<=receipt['completed_at_utc']<=int(time.time()) or
                receipt['eligible']!=(receipt['completed_at_utc']<clocks[4]-POLICY['minimum_lead_seconds'])):
            raise ValueError('CURRENT_ASSESSMENT_COMMIT_BINDING')
        if not receipt['eligible']:return None
        return dict(payload=p,publication=publication)

    def records(self):
        slots=sorted(self.root.glob('first-*.json'))
        if len(slots)>POLICY['maximum_records']:raise ValueError('CURRENT_ASSESSMENT_SCAN_BUDGET')
        out=[]
        for slot in slots:
            row=self._verified_slot(slot)
            if row is not None:out.append(row)
        return out

    def recent_fixture(self,fixture_id,protocol_sha,*,now_utc):
        """Lookup only the exact published slots that can still be current.

        Forecast filenames are derived from fixture+study+hour; unrelated
        fixtures are never opened by the interactive Telegram command.
        The exact selected publication and commit receive the same validation
        as a full records() scan. All assets are checked by the caller.
        """
        if (type(fixture_id) is not str or not fixture_id or
                type(protocol_sha) is not str or not protocol_sha or type(now_utc) is not int):
            raise ValueError('CURRENT_RECENT_INDEX_ARGS')
        if len(list(self.root.glob('first-*.json')))>POLICY['maximum_records']:
            raise ValueError('CURRENT_ASSESSMENT_SCAN_BUDGET')
        out=[]
        first=(now_utc-POLICY['candidate_freshness_seconds'])//POLICY['refresh_seconds']
        last=now_utc//POLICY['refresh_seconds']
        for hour in range(first,last+1):
            version=protocol_sha+':'+str(hour)
            slot=self.root/('first-'+digest(dict(fixture=fixture_id,version=version))+'.json')
            if not slot.is_file():continue
            row=self._verified_slot(slot)
            if row is None:continue
            p=row['payload']
            if p['fixture']['canonical_id']!=fixture_id or p['version']!=version:
                raise ValueError('CURRENT_RECENT_INDEX_BINDING')
            out.append(row)
        return out

    def record(self,payload):
        # Per-fixture lookup keeps a slow/corrupt unrelated path asset out of
        # the publication's critical section. The inherited durable writer is
        # retained, with the current five-minute guard on both commit clocks.
        from hybrid_engine.europe_prematch import safe_lead
        with publication_lock(self.root):
            old=self.for_version(payload['fixture']['canonical_id'],payload['version'])
            if old:
                self.validate_assets(old['payload']);return old['payload'],False
            if len(list(self.root.glob('first-*.json')))>=POLICY['maximum_records']:
                raise Abstain('CURRENT_ASSESSMENT_STORAGE_BUDGET')
            safe_lead(payload)
            p,new=ForwardRegistry.record(self,payload)
            if not new:raise Abstain('CURRENT_ASSESSMENT_COMMIT_UNCONFIRMED')
            key=digest(dict(fixture=p['fixture']['canonical_id'],version=p['version']))
            publication=self.publication(self.root/('first-'+key+'.json'));completed=int(time.time())
            receipt=dict(forecast_sha256=publication['forecast']['sha256'],publication_sha256=digest(publication),
                completed_at_utc=completed,eligible=completed<p['fixture']['start_ts_utc']-POLICY['minimum_lead_seconds'])
            publish_json(self.root/('assessment-commit-'+key+'.json'),dict(payload=receipt,sha256=digest(receipt)))
            if not receipt['eligible']:raise Abstain('CURRENT_ASSESSMENT_LATE_COMMIT_EXCLUDED')
        return p,new

    def for_version(self,fid,version):
        slot=self.root/('first-'+digest(dict(fixture=fid,version=version))+'.json')
        return self._verified_slot(slot) if slot.is_file() else None

    def validate_assets(self,p):
        for ref in p['assets']:
            if Path(ref['file']).name!=ref['file'] or (self.root/ref['file']).stat().st_size>16*1024*1024:
                raise ValueError('CURRENT_ASSET_PATH_OR_SIZE')
            restore_native(self.read_asset(ref))


class CurrentAssessments:
    def __init__(self,directory,worker,study,*,overtime_research=False):
        self.root=local_path(directory);self.registry=AssessmentRegistry(self.root/'records')
        self.worker=worker;self.study=study;self.last_report=None;self.attempted={}
        self.score_fit=None
        self.europe_fits={}
        self.overtime_research=overtime_research
        self.overtime_fits={}

    def plan(self,create=False):
        path=self.root/'policy.json'
        with publication_lock(self.root):
            if not path.exists() and create:
                p=dict(policy=POLICY,source_pins=pins(),
                    registered_at_utc=int(time.time()),registration='LOCAL_RESEARCH_NOT_SUPERIORITY_PREREGISTRATION')
                publish_json(path,dict(payload=p,sha256=digest(p)))
        w=read_wrapper(path);p=w['payload']
        if (p['policy']!=POLICY or p['source_pins']!=pins() or
                not 0<p['registered_at_utc']<=int(time.time())):
            raise ValueError('CURRENT_ASSESSMENT_POLICY_CHANGED_NEW_STUDY_REQUIRED')
        return w

    def _fit_nba(self,season):
        try:
            return self.study.fit(season)[0],None
        except Abstain as exc:
            if str(exc) not in nba_score_fallback.BOX_SHORTAGE:
                raise
            return None,str(exc)

    def _score_model(self,season):
        cutoff=int(time.time())
        slot=cutoff//nba_dynamic.POLICY['refresh_seconds']
        cached=self.score_fit
        if cached is None or cached[:2]!=(season,slot):
            cohort=self.worker.store.cohort('NBA',int(season.split('/')[0]),cutoff)
            model=nba_score_fallback.fit(cohort,cutoff_utc=cutoff)
            self.score_fit=(season,slot,model)
        return self.score_fit[2]

    def _fit_europe(self,code,target):
        cutoff=int(time.time())
        league,season=target['league'],target['season']
        slot=cutoff//adaptive_models.REFRESH_SECONDS
        cached=self.europe_fits.get(code)
        if cached is not None and cached[:2]==(season,slot):
            return cached[2]
        cohort=self.worker.store.cohort(code,int(season.split('/')[0]),cutoff)
        if not cohort:
            raise Abstain('CURRENT_EUROPE_REGULATION_HISTORY_UNAVAILABLE')
        try:
            model=self.worker.research.fit(cohort,league,season)[0]
        except Abstain as exc:
            if str(exc)!='ADAPTIVE_THIRTY_NATIVE_BOX_GAMES_REQUIRED':
                raise
            model=europe_current_team.fit(cohort,league=league,season=season,cutoff_utc=cutoff)
        self.europe_fits[code]=(season,slot,model)
        return model

    def _capture(self,case,model,plan,*,box_shortage=None):
        target=case['target'];now=int(time.time());slot=now//POLICY['refresh_seconds']
        version=plan['sha256']+':'+str(slot)
        entry=self.registry.for_version(target['fixture_id'],version)
        old=None if entry is None else entry['payload']
        if old:
            if old['original_snapshot_sha256']!=case['original']:raise Abstain('CURRENT_ASSESSMENT_ORIGINAL_CONFLICT')
            self.registry.validate_assets(old);return old,False
        if model is not None and not 0<=now-model['payload']['cutoff_utc']<=POLICY['maximum_model_age_seconds']:
            raise Abstain('CURRENT_MODEL_TOO_OLD')
        if now>=target['fixture_start_utc']-POLICY['minimum_lead_seconds']:raise Abstain('CURRENT_ASSESSMENT_SAFE_WINDOW_CLOSED')
        first=self.worker.verify(target)
        europe_box_shortage=None
        if target['league']=='NBA':
            if model is None and box_shortage is None:
                raise ValueError('CURRENT_NBA_MODEL_REQUIRED')
            if model is not None:
                try:
                    forecast=nba_dynamic.predict(model,target,cutoff_utc=now)
                except Abstain as exc:
                    if str(exc) not in nba_score_fallback.BOX_SHORTAGE:
                        raise
                    box_shortage=str(exc)
            if box_shortage is not None:
                snapshot=case['snapshot']
                if (snapshot['fixture_id']!=target['fixture_id'] or digest(snapshot)!=case['original']
                        or snapshot['scope']!='REGULATION_ONLY'):
                    raise ValueError('SCORE_FALLBACK_ORIGINAL_BINDING')
                model=self._score_model(target['season'])
                now=int(time.time())
                scores=[snapshot['prediction'][side] for side in ('home','away')]
                forecast=nba_score_fallback.predict(model,target,scores,cutoff_utc=now,reason=box_shortage)
        else:
            if model['payload']['box_team'] is None:
                europe_box_shortage='ADAPTIVE_THIRTY_NATIVE_BOX_GAMES_REQUIRED'
            else:
                try:
                    forecasts,_,_=adaptive_models.predict(model,target,cutoff_utc=now)
                except Abstain as exc:
                    if str(exc) not in EUROPE_TARGET_BOX_SHORTAGES:
                        raise
                    europe_box_shortage=str(exc)
                else:
                    pace=forecasts['PACE_EFFICIENCY']
                    forecast=Forecast(pace.model,pace.samples.mean(axis=0),samples=pace.samples,
                        metadata=dict(pace.metadata,reported_distribution='JOINT_SAMPLES'))
            if europe_box_shortage is not None:
                forecast=europe_current_team.predict(model,target,cutoff_utc=now,box_reason=europe_box_shortage)
        cutoff=model['payload']['cutoff_utc']
        overtime=None
        overtime_status='NO_VERIFIED_PATHS'
        if self.overtime_research and forecast.model!=nba_score_fallback.VERSION:
            from hybrid_engine.overtime_market_input import prepare
            try:
                overtime=prepare(self.worker.store,target,forecast.samples,asof_utc=int(time.time()),
                                cache=self.overtime_fits)
                overtime_status='EMPIRICAL_RESEARCH_PATHS_NOT_CALIBRATED'
            except (ValueError,KeyError,TypeError,OSError,TimeoutError) as exc:
                overtime_status=reason(exc)
        final=self.worker.verify(target);generated=int(time.time())
        if generated>=target['fixture_start_utc']-POLICY['minimum_lead_seconds']:raise Abstain('CURRENT_ASSESSMENT_SAFE_WINDOW_CLOSED')
        files=[f for f in self.registry.root.iterdir() if f.is_file()]
        if len(list(self.registry.root.glob('first-*.json')))>=POLICY['maximum_records'] or sum(f.stat().st_size for f in files)>POLICY['maximum_bytes']-4*1024*1024:
            raise Abstain('CURRENT_ASSESSMENT_STORAGE_BUDGET')
        bands=prediction_intervals(forecast);q=forecast.summary()
        paths=dict(encode_paths(forecast.samples),summary=q,intervals=bands,
            model_artifact_sha256=model['sha256'],feature_cutoff_utc=now)
        if overtime is not None:paths['overtime_research']=overtime
        refs=[self.registry.asset('model',model),self.registry.asset('native-source',native_asset(first)),
              self.registry.asset('native-source',native_asset(final)),self.registry.asset('joint-paths',paths)]
        m=q['metadata'];features=dict(team_efficiency='APPLIED',
            box_pace='APPLIED_BOX_ESTIMATE_NOT_MEASURED_PBP',
            opponent_form='APPLIED' if m.get('opponent_adjusted') else 'TEAM_MODEL_ONLY',
            periods='STOCHASTIC_CORRELATED' if m.get('deterministic_period_allocation') is False else 'MODEL_PERIOD_PATHS',
            players='NOT_APPLIED_REQUIRES_VERIFIED_MINUTES_AND_FITTED_PLAYER_MODEL',
            news='OBSERVATION_ONLY_NOT_PLAYER_EFFECT',rest_travel='NOT_APPLIED',
            overtime=overtime_status,market='SEPARATE_CURRENT_PRICE_REVIEW')
        if box_shortage is not None:
            features.update(team_efficiency='ORIGINAL_MARGIN_AND_LEAGUE_TOTAL',
                box_pace='NOT_APPLIED_INSUFFICIENT_BOX_HISTORY',opponent_form='ORIGINAL_MARGIN_ONLY',
                market='NOT_APPLIED_SCORE_FALLBACK_ONLY')
        if europe_box_shortage is not None:
            features.update(team_efficiency='REGULATION_TEAM_ATTACK_DEFENSE',
                box_pace='NOT_APPLIED_INSUFFICIENT_BOX_HISTORY',opponent_form='TEAM_MODEL_ONLY',
                periods='STOCHASTIC_CORRELATED')
        body=dict(record_type=VERSION,version=version,protocol_sha256=plan['sha256'],
            runtime_implementation_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
            fixture=dict(target,canonical_id=target['fixture_id'],start_ts_utc=target['fixture_start_utc']),
            original_snapshot_sha256=case['original'],original_model_digest=case.get('snapshot',{}).get('model_digest'),
            source_available_max_utc=max(first['ingested_at_utc'],final['ingested_at_utc'],model['payload']['prepared_at_utc']),
            prediction_generated_at_utc=generated,feature_cutoff_utc=now,parameter_fit_cutoff_utc=cutoff,
            candidate=q,intervals=bands,features=features,assets=refs,actual=None,
            eligible_for_original_forecast_metrics=False,confidence_index=None,production_enabled=False)
        return self.registry.record(body)

    def refresh_fixture(self,snapshot):
        """Publish the currently requested NBA fixture, not arbitrary first two.

        Uses only prospective original snapshot and time-valid native data.
        Does not require a calibration threshold, replace the first ledger
        record, or introduce postgame player minutes.
        """
        if snapshot.get('league')!='NBA':raise Abstain('CURRENT_NBA_ONLY')
        now=int(time.time())
        if now>=snapshot['fixture_start_utc']-POLICY['minimum_lead_seconds']:
            raise Abstain('CURRENT_ASSESSMENT_SAFE_WINDOW_CLOSED')
        existing=self.latest(snapshot)
        if existing is not None and (0<=now-existing['prediction_generated_at_utc']<POLICY['refresh_seconds']
                and 0<=now-existing['parameter_fit_cutoff_utc']<=POLICY['maximum_model_age_seconds']):
            return dict(status='CURRENT_CANDIDATE_ALREADY_VALID',
                        fixture_id=snapshot['fixture_id'])
        pin=digest(snapshot)
        cases=self.worker.cases()
        found=[c for c in cases if c['target']['fixture_id']==snapshot['fixture_id']
               and c['original']==pin and c['target']['league']=='NBA']
        if len(found)!=1:raise Abstain('CURRENT_FIXTURE_OR_ORIGINAL_NOT_ELIGIBLE')
        plan=self.plan(create=True)
        model,box_shortage=self._fit_nba(snapshot['season'])
        p,new=self._capture(found[0],model,plan,box_shortage=box_shortage)
        return dict(status='CURRENT_CANDIDATE_PUBLISHED' if new else 'CURRENT_CANDIDATE_REPLAY',
                    fixture_id=p['fixture']['canonical_id'],sha256=digest(p))

    def tick(self,preferred_fixture_id=None):
        """Publish at most two eligible candidates, prioritizing a requested match."""
        if preferred_fixture_id is not None and (not isinstance(preferred_fixture_id,str)
                or not 0<len(preferred_fixture_id)<=160):
            raise ValueError('CURRENT_PREFERRED_FIXTURE_ID_INVALID')
        plan=self.plan(create=True);cases=self.worker.cases();captures=[];now=int(time.time())
        ready=[c for c in cases if self.registry.for_version(c['target']['fixture_id'],plan['sha256']+':'+str(now//POLICY['refresh_seconds'])) is None]
        active={c['target']['fixture_id'] for c in cases}
        self.attempted={k:v for k,v in self.attempted.items() if k in active}
        ready.sort(key=lambda c:(self.attempted.get(c['target']['fixture_id'],0),c['target']['fixture_start_utc'],c['target']['fixture_id']))
        if preferred_fixture_id:
            ready.sort(key=lambda c:c['target']['fixture_id']!=preferred_fixture_id)
            if not any(c['target']['fixture_id']==preferred_fixture_id for c in cases):
                captures.append(dict(status='ABSTAIN',reason='CURRENT_REQUESTED_FIXTURE_NOT_ELIGIBLE',
                    error_type='Abstain'))
        targeted='NOT_REQUESTED'
        if preferred_fixture_id:
            eligible=any(c['target']['fixture_id']==preferred_fixture_id for c in cases)
            in_ready=any(c['target']['fixture_id']==preferred_fixture_id for c in ready)
            targeted=('IN_PROCESSING_BATCH' if in_ready else
                      'NOT_ELIGIBLE' if not eligible else 'ALREADY_RECORDED_THIS_HOUR')
        for c in ready[:2]:
            self.attempted[c['target']['fixture_id']]=now
            try:
                t=c['target']
                box_shortage=None
                if t['league']=='NBA':model,box_shortage=self._fit_nba(t['season'])
                else:model=self._fit_europe(c['code'],t)
                p,new=self._capture(c,model,plan,box_shortage=box_shortage)
                captures.append(dict(status='ARCHIVED' if new else 'REPLAY',fixture_id=t['fixture_id'],sha256=digest(p)))
            except (ValueError,KeyError,TypeError,OSError,RuntimeError) as exc:
                captures.append(dict(status='ABSTAIN',fixture_id=c['target']['fixture_id'],
                    reason=reason(exc),error_type=type(exc).__name__))
        if preferred_fixture_id and targeted=='IN_PROCESSING_BATCH':
            matched=[r for r in captures if r.get('fixture_id')==preferred_fixture_id]
            targeted=('PUBLISHED_OR_REPLAYED' if any(r.get('status') in ('ARCHIVED','REPLAY') for r in matched)
                      else 'FAILED_OR_ABSTAIN' if any(r.get('status')=='ABSTAIN' for r in matched)
                      else 'NOT_PROCESSED')
        published=sum(r.get('status')=='ARCHIVED' for r in captures)
        # A completed cycle with no publication is not a newly published score.
        self.last_report=dict(status='PARTIAL_ABSTAIN' if any(r['status']=='ABSTAIN' for r in captures) else
            'CHECKED_NO_NEW_CANDIDATE' if published==0 else 'CHECKED',
            observed_at_utc=int(time.time()),captures=captures,originals_changed=False,
            candidate_published_count=published,capture_attempt_count=len(captures),
            eligible_not_yet_saved_count=len(ready),
            requested_fixture_id=preferred_fixture_id,requested_fixture_status=targeted)
        try:
            self.last_report['performance']=self.performance(self.worker.labels())
        except (ValueError, KeyError, TypeError, OSError, RuntimeError, sqlite3.Error) as exc:
            from hybrid_engine.runtime_reports import failure
            self.last_report['performance_issue']=failure(exc)
        return self.last_report

    def performance(self,labels):
        """Native-labelled prospective candidates, paired only to their first original.

        These are two descriptive views: all eligible current assessments and
        the stricter, same-fixture original/candidate pairs. No postgame fitting,
        automatic score correction, or retrospective selection is allowed.
        """
        from hybrid_engine.live_metrics import metrics
        mapped={}
        now=int(time.time())
        for r in labels:
            if (r.get('actual') is None or r.get('eligible_for_live_performance') is False
                    or r.get('legacy_publication_clock_unrecorded')):
                continue
            label_clock=r.get('label_available_utc')
            if type(label_clock) is not int or not r['fixture_start_utc']<label_clock<=now:
                continue
            # European components share the snapshot SHA. Pair against the
            # same Bayes QMC component as the archived Telegram score.
            if str(r.get('league','')).upper() in ('EUROLEAGUE','EUROCUP') and r.get('model_version')!='BAYES_QMC':
                continue
            key=(r['fixture_id'],r['snapshot_sha256'])
            if key in mapped and any(mapped[key][k]!=r[k] for k in ('actual','actual_periods','fixture_start_utc')):
                raise ValueError('CURRENT_ASSESSMENT_NATIVE_LABEL_CONFLICT')
            mapped[key]=r
        groups=defaultdict(list);paired=defaultdict(list);first={}
        for entry in self.registry.records():
            p=entry['payload'];t=p['fixture'];q=p['candidate']
            key=(t['league'],t['season'],q['model'],t['fixture_id'])
            # Choose the earliest durable original evaluation, not the latest
            # refresh or the assessment that happens to fit the actual score.
            rank=(entry['publication']['first_archived_at_utc'],p['prediction_generated_at_utc'])
            old=first.get(key)
            if old is None or rank<old[0]:first[key]=(rank,p)
        for key,(_,p) in first.items():
            r=mapped.get((p['fixture']['fixture_id'],p['original_snapshot_sha256']))
            if r is None:continue
            self.registry.validate_assets(p)
            if (r['fixture_start_utc']!=p['fixture']['fixture_start_utc'] or
                    p.get('original_model_digest') and r['model_digest']!=p['original_model_digest']):
                raise ValueError('CURRENT_ASSESSMENT_NATIVE_LABEL_BINDING')
            q=p['candidate']
            current=dict(fixture_id=r['fixture_id'],prediction=[q['home'],q['away']],actual=r['actual'],
                estimated_possessions=q.get('metadata',{}).get('box_pace'),
                parameter_age_seconds=p['prediction_generated_at_utc']-p['parameter_fit_cutoff_utc'],
                actual_periods=r['actual_periods'],predicted_quarters=q['quarters'],winner=q['winner'],
                intervals=p['intervals'],fixture_start_utc=r['fixture_start_utc'],
                prediction_generated_at_utc=p['prediction_generated_at_utc'],label_available_utc=r['label_available_utc'])
            group=key[:3]
            groups[group].append(current)
            original=r.get('prediction');issued=r.get('prediction_generated_at_utc')
            archived=r.get('first_archived_at_utc')
            # A match is paired only when the first score was genuinely issued,
            # persisted before the current candidate, and independently settled.
            # Missing publication clocks or original numbers are NOT backfilled.
            if (type(issued) is int and type(archived) is int and
                    0<issued<=archived<=p['prediction_generated_at_utc']<r['fixture_start_utc']-POLICY['minimum_lead_seconds'] and
                    isinstance(original,(list,tuple)) and len(original)==2 and
                    all(type(v) in (int,float) and np.isfinite(v) and v>=0 for v in original)):
                baseline=dict(prediction=list(original),actual=r['actual'],
                    actual_periods=r['actual_periods'],fixture_start_utc=r['fixture_start_utc'],
                    predicted_quarters=r.get('predicted_quarters'),prediction_generated_at_utc=issued,label_available_utc=r['label_available_utc'])
                paired[group].append((current,baseline))
        results=[]
        for group,values in sorted(groups.items()):
            pairs=paired[group]
            candidate_pair=metrics([v[0] for v in pairs]) if pairs else None
            baseline_pair=metrics([v[1] for v in pairs]) if pairs else None
            from hybrid_engine.paired_error_axes import summarize
            results.append(dict(league=group[0],season=group[1],model=group[2],
                paired_error_axes=summarize(pairs),
                metrics=metrics(values),paired_n=len(pairs),
                paired=dict(status='PAIRED_DESCRIPTIVE_ONLY' if pairs else 'NO_VERIFIED_FIRST_FORECAST_PAIR',
                    first_forecast_total_mae=None if not pairs else baseline_pair['total']['mae'],
                    candidate_total_mae=None if not pairs else candidate_pair['total']['mae'],
                    total_mae_delta=None if not pairs else
                        baseline_pair['total']['mae']-candidate_pair['total']['mae'],
                    first_forecast_team_mae=None if not pairs else baseline_pair['team_scores']['mae'],
                    candidate_team_mae=None if not pairs else candidate_pair['team_scores']['mae'],
                    paired_fixture_count=len(pairs),automatic_promotion=False)))
        return dict(groups=results,unit='FIRST_CURRENT_ASSESSMENT_PER_FIXTURE_AND_STRATEGY',
            paired_unit='SAME_NATIVE_SETTLED_FIXTURE_FIRST_ORIGINAL_VS_FIRST_PROSPECTIVE_CANDIDATE',
            cohort='CHRONOLOGICAL_REFRESH_STRATEGY_NOT_SINGLE_FIT',original_metrics_changed=False,
            superiority_claim=False,automatic_promotion=False)

    def render_performance(self):
        lines=['GÜNCEL DEĞERLENDİRMELER | AYRI BETİMSEL PERFORMANS',
            'Her maç/strateji için ilk değerlendirme; sonraki güncellemeler örnek sayısını artırmaz.']
        if not self.last_report or 'performance' not in self.last_report:
            issue=(self.last_report or {}).get('performance_issue')
            lines.append('Aday sonuçları okunamadı · '+issue if issue else
                         'Bu süreçte doğrulanmış rapor henüz hazırlanmadı.')
            return '\n'.join(lines)
        groups=self.last_report['performance']['groups']
        for g in groups:
            m=g['metrics'];lines.append(g['league']+' '+g['model']+
                f" · n={m['n']} · Takım MAE {m['team_scores']['mae']:.2f} · Toplam MAE {m['total']['mae']:.2f}")
            pair=g.get('paired') or {}
            if pair.get('paired_fixture_count',0)>0:
                lines.append('Aynı maçların ilk tahmini ile eşleştirme: '+
                    str(pair['paired_fixture_count'])+' maç · İlk toplam MAE '+
                    f"{pair['first_forecast_total_mae']:.2f}"+' · Güncel aday toplam MAE '+
                    f"{pair['candidate_total_mae']:.2f}"+' · Hata azalması (pozitif=aday iyi) '+
                    f"{pair['total_mae_delta']:+.2f}")
                axes=g.get('paired_error_axes')
                if axes:
                    lines.append(f"Toplam bias ilk → aday {axes['original_total_bias']:+.2f} → "
                                 f"{axes['candidate_total_bias']:+.2f} · Aday ortalama skor değişimi "
                                 f"{axes['mean_total_revision']:+.2f}")
            else:
                lines.append('İlk tahminle yayın saati doğrulanmış karşılaştırma: 0 eşleşen maç.')
        if not groups:lines.append('Henüz doğrulanmış sonuçla eşleşme yok.')
        lines.append('Sonuçlar yalnız kayıtlı ileri tarihli adaylara aittir; eski 54 maça sonradan tahmin yazılmaz.')
        lines.append('Önceki araştırma kayıtları /test modelaudit komutunda.')
        return '\n'.join(lines+['İlk tahmin performansına eklenmez; üstünlük veya kalibrasyon kanıtı değildir.'])

    def render_rows(self,rows):
        rendered=[];seen=set()
        for row in rows:
            key=(row['fixture_id'],row['snapshot_sha256'])
            if key in seen:continue
            seen.add(key)
            matches=[r['payload'] for r in self.registry.records() if r['payload']['fixture']['fixture_id']==row['fixture_id']]
            if not matches:continue
            p=matches[-1];t=p['fixture']
            ctx=dict(league=t['league'],season=t['season'],fixture_id=t['fixture_id'],
                fixture_start_utc=t['fixture_start_utc'],original_forecast_sha256=row['snapshot_sha256'],
                home=dict(provider_id=t['home_team_id']),away=dict(provider_id=t['away_team_id']))
            rendered.append(self.render(ctx))
        return '\n\n'.join(rendered)

    def latest_display(self,context):
        """Read recent V3 for Telegram without scanning every unrelated game.

        Only the last two hour slots can contain a candidate still within
        the configured headline freshness contract. Older V3 remains in its
        durable archive but cannot become a live score.
        """
        if not (self.root/'policy.json').is_file():return None
        plan=self.plan()
        rows=self.registry.recent_fixture(
            context['fixture_id'],plan['sha256'],now_utc=int(time.time()))
        if not rows:return None
        p=max((r['payload'] for r in rows),key=lambda r:r['prediction_generated_at_utc'])
        self.registry.validate_assets(p)
        self._verify_context_pin(context,p)
        return p

    @staticmethod
    def _verify_context_pin(context,p):
        pin=context.get('original_forecast_sha256') or digest(context)
        if p['original_snapshot_sha256']!=pin:
            raise ValueError('CURRENT_ASSESSMENT_ORIGINAL_PIN')
        t=p['fixture']
        if (t['league'].upper()!=context['league'].upper() or
                t['season']!=context['season'] or
                t['fixture_start_utc']!=context['fixture_start_utc'] or
                any(t[s+'_team_id']!=context[s]['provider_id'] for s in ('home','away'))):
            raise ValueError('CURRENT_ASSESSMENT_FIXTURE_BINDING')

    def latest(self,context):
        if not (self.root/'policy.json').is_file():return None
        self.plan()
        fid=context['fixture_id']
        rows=[r['payload'] for r in self.registry.records()
              if r['payload']['fixture']['canonical_id']==fid]
        if not rows:return None
        p=max(rows,key=lambda r:r['prediction_generated_at_utc'])
        self.registry.validate_assets(p)
        self._verify_context_pin(context,p)
        return p

    def market_context(self,context):
        p=self.latest(context)
        if p is None or p['candidate']['model']==nba_score_fallback.VERSION:return None
        now=int(time.time());age=now-p['prediction_generated_at_utc']
        if not 0<=age<=POLICY['candidate_freshness_seconds'] or now>=p['fixture']['fixture_start_utc']:raise Abstain('CURRENT_ASSESSMENT_STALE_OR_STARTED')
        if now-p['parameter_fit_cutoff_utc']>POLICY['maximum_model_age_seconds']:raise Abstain('CURRENT_MODEL_TOO_OLD')
        ref=next(r for r in p['assets'] if r['file'].startswith('joint-paths-'))
        asset=self.registry.read_asset(ref);q=p['candidate']
        samples=decode_paths(asset)
        forecast=Forecast(q['model'],np.asarray(q['quarters']),samples=samples,metadata=q['metadata'])
        if asset['summary']!=q or prediction_intervals(forecast)!=p['intervals']:
            raise ValueError('CURRENT_JOINT_PATH_PIN')
        snap=dict(league=context['league'],season=context['season'],fixture_id=context['fixture_id'],
            fixture_start_utc=context['fixture_start_utc'],home=deepcopy(context['home']),away=deepcopy(context['away']),
            model_version=q['model'],model_digest=asset['model_artifact_sha256'],
            prediction_generated_at_utc=p['prediction_generated_at_utc'],intervals=p['intervals'],
            parameter_fit_cutoff_utc=p['parameter_fit_cutoff_utc'],
            input_clocks=[dict(ingested_at_utc=p['source_available_max_utc'])],record_type=VERSION,
            linked_original_snapshot_sha256=p['original_snapshot_sha256'],current_assessment_sha256=digest(p))
        from hybrid_engine.decision_audit import trace_for
        from hybrid_engine.decision_layer import DecisionDistribution
        overtime=None
        if 'overtime_research' in asset:
            from hybrid_engine.overtime_market_input import replay
            evidence=asset['overtime_research']
            overtime=replay(evidence,p['fixture'],samples,
                            regulation_issued_utc=p['prediction_generated_at_utc'])
            snap['overtime_research_sample_sha256']=evidence['overtime_sample_sha256']
            snap['overtime_research_model_sha256']=evidence['model']['sha256']
        return snap,DecisionDistribution(forecast,trace_for(snap),overtime_paths=overtime)

    def available_market_context(self,context):
        try:return self.market_context(context)
        except Abstain as exc:
            if str(exc) not in ('CURRENT_ASSESSMENT_STALE_OR_STARTED','CURRENT_MODEL_TOO_OLD'):raise
            return None  # A stale assessment is never presented as current.

    def render(self,context):
        p=self.latest(context)
        if p is None:
            cutoff=context.get('parameter_fit_cutoff_utc')
            age='bilinmiyor' if type(cutoff) is not int else str(max(0,int(time.time())-cutoff)//3600)+' saat'
            return 'Güncel araştırma değerlendirmesi: kayıt henüz yok; ilk tahmin gösteriliyor.\nİlk modelin parametre yaşı: '+age
        q=p['candidate'];now=int(time.time())
        fresh=0<=now-p['prediction_generated_at_utc']<=POLICY['candidate_freshness_seconds'] and now<context['fixture_start_utc'] and now-p['parameter_fit_cutoff_utc']<=POLICY['maximum_model_age_seconds']
        if q['model']==nba_score_fallback.VERSION:
            detail=['İlk tahminin beklenen farkı korundu. Toplam doğrulanmış NBA skorlarıyla dengelendi.',
                    'Box-score geçmişi yetersiz; piyasa yönü bu adaydan üretilmez.']
        elif q['metadata'].get('box_shortage'):
            detail=['Takım hücumu, savunması ve normal süre çeyrekleri kullanıldı.',
                    'Box-score temposu için geçmiş veri yetersiz.']
        else:
            detail=['Tempo/verimlilik hesaba uygulandı; oyuncu, haber ve seyahat etkisi uygulanmadı.',
                    'Tam ortak simülasyon yolları kayıtlı; piyasa aynı değerlendirmeyle karşılaştırılır.']
        return '\n'.join(['🧪 '+('GÜNCEL' if fresh else 'ARŞİV')+' ARAŞTIRMA DEĞERLENDİRMESİ',
            q['model'],f"Ev {q['home']:.2f} · Dep {q['away']:.2f} · Toplam {q['total']:.2f}",
            'Hesap: '+tsi(p['prediction_generated_at_utc'])+' · Model kesiti: '+tsi(p['parameter_fit_cutoff_utc']),
            *detail,
            'NOT_CALIBRATED · İlk tahmin ve eski deney değiştirilmedi.',
            'Değerlendirme SHA: '+digest(p)[:16]])


def install_display(state,assessments):
    """Read existing assessment only; no fit/source calls in handlers or callbacks."""
    base=state['verified_analysis_service']
    class Display:
        ledger=getattr(base,'ledger',None)
        def __init__(self):
            # Expose the read-only wrapper chain to /test runtime diagnostics.
            self.base=base
        async def analyze(self,league,*args):
            import asyncio
            response=await base.analyze(league,*args)
            context=response.get('snapshot');entry=None
            keyboard=response.get('reply_markup')
            if keyboard:
                try:
                    token=keyboard.inline_keyboard[0][0].callback_data.split(':')[1]
                    entry=state.get('premium_reports',{}).get(token)
                    if context is None and entry:context=entry.get('europe_context')
                except (AttributeError,IndexError,TypeError):pass
            if context is None:return response
            try:value=await asyncio.wait_for(asyncio.to_thread(assessments.render,context),timeout=10)
            except (ValueError,KeyError,TypeError,OSError,TimeoutError):
                value='Güncel araştırma değerlendirmesi doğrulanamadı; ilk tahmin korunuyor.'
            prefix=html.escape(value)+'\n\n'
            result=dict(response)
            parts=list(response.get('html_parts') or [response['html']])
            if len((prefix+parts[0]).encode('utf-16-le'))//2<=3500:parts[0]=prefix+parts[0]
            else:parts.insert(0,prefix)
            result['html_parts']=parts;result['html']=parts[0]
            if entry:
                from hybrid_engine.elite_render import split_blocks
                original=entry.get('summary','')
                if len((prefix+original).encode('utf-16-le'))//2<=3500:entry['summary']=prefix+original
                audit=entry['sections'].get('audit','')
                entry['sections']['audit']=prefix+audit
                entry['section_pages']['audit']=split_blocks(entry['sections']['audit'].splitlines(),limit=3200)
            return result
    state['verified_analysis_service']=Display()


def nba_p0_archive_assessment(root, review_sha256, *, original=None, live=False, release_sha=None, output=None, quotes=(), price_status='NO_NATIVE_PRICE_RECEIPTS'):
    """Read actual wave-one receipts; offline replay never creates a forecast.

    Live isolated publication is a separate immutable current assessment,
    never an update to the original ledger or its performance cohort.
    """
    import json,re
    from hybrid_engine.boxes import normalize_box,url_for
    from hybrid_engine.conditional_rotation import conditional_rotation
    from hybrid_engine.player_minutes import projection
    from hybrid_engine.rotation_efficiency import training_rows
    from historical_research import historical_rows
    from season_archive_inventory import validate_catalog
    from verified_analysis import project_live_scores,MODEL_DIGEST,MODEL_VERSION
    root=local_path(root)
    def read(path,limit=8*1024*1024):
        if path.is_symlink() or not path.is_file() or path.stat().st_size>limit:
            raise ValueError('P0_ARCHIVE_FILE_REFUSED')
        return json.loads(path.read_text())
    def pin(value):
        if not isinstance(value,str) or not re.fullmatch('[0-9a-f]{64}',value):
            raise ValueError('P0_ARCHIVE_PIN_REQUIRED')
        return value
    def content(folder,kind,p):
        p=pin(p);v=read(folder/(kind+'-'+p+'.json'))
        if digest(v)!=p:raise ValueError('P0_ARCHIVE_CONTENT_PIN')
        return v
    raw=root/'receipts';roster=root/'roster'
    review_sha256=pin(review_sha256)
    w=read(roster/('review-'+review_sha256+'.json'),1024*1024)
    review=w['payload']
    if w['sha256']!=review_sha256 or digest(review)!=review_sha256:
        raise ValueError('P0_REVIEW_PIN')
    now=int(time.time());cutoff=now if live else review['observed_at_utc']
    if not 0<review['observed_at_utc']<=cutoff<=now or cutoff>=review['valid_until_utc']:
        raise Abstain('P0_REVIEW_EXPIRED_OR_CLOCK_INVALID')
    if live and not 900<review['fixture_start_utc']-cutoff<=5400:
        raise Abstain('P0_LIVE_90_TO_15_MINUTE_WINDOW_REQUIRED')
    if not live and original is not None:raise ValueError('P0_OFFLINE_ORIGINAL_NOT_REQUIRED')
    pdf_pin=pin(review['official_pdf_sha256'])
    pdf=roster/('pdf-'+pdf_pin+'.pdf')
    if pdf.is_symlink() or not pdf.is_file() or not 8<=pdf.stat().st_size<=8*1024*1024:
        raise ValueError('P0_PDF_FILE_REFUSED')
    body=pdf.read_bytes()
    if not body.startswith(b'%PDF-') or hashlib.sha256(body).hexdigest()!=pdf_pin:
        raise ValueError('P0_PDF_PIN')
    extraction=content(roster,'pdf-extraction',review['official_extraction_receipt_sha256'])
    if (extraction.get('source_pdf_sha256')!=pdf_pin or
            extraction.get('rows_sha256')!=review['official_rows_sha256'] or
            digest(extraction['rows'])!=review['official_rows_sha256'] or
            extraction.get('worker_row_schema_verified') is not True or
            review.get('official_pdf_http_status')!=200 or
            review.get('official_pdf_clock_verified') is not True or
            review.get('official_code')!='SOURCE_ROWS_MATCHED_NOT_MEDICALLY_VERIFIED' or
            any(review.get(k)!=0 for k in ('official_target_identity_unmatched',
                'official_fixture_rejected_rows','espn_directory_unmatched'))):
        raise Abstain('P0_PDF_EXTRACTION_OR_IDENTITY_REFUSED')
    def bounded(folder,pattern):
        paths=sorted(folder.glob(pattern))
        if len(paths)>4096:raise ValueError('P0_ARCHIVE_SCAN_BUDGET')
        return paths
    # Replay exact raw directory sources, not just the witness player list.
    directories={}
    from hybrid_engine.current_roster import roster_ids,bind_summary,nba_rows,espn_rows
    for tid,d in review['directory_witnesses'].items():
        if d.get('complete') is not True or d.get('http_status')!=200 or not 0<=cutoff-d['observed_at_utc']<=300:
            raise Abstain('P0_DIRECTORY_INCOMPLETE_OR_STALE')
        sources=[v for v in review['sources'] if v.get('url')==d['source_url'] and v.get('body_sha256')==d['body_sha256']]
        if len(sources)!=1:raise ValueError('P0_DIRECTORY_SOURCE_BINDING')
        meta=sources[0]
        doc=read(roster/('source-'+digest(meta)+'.json'),17*1024*1024)
        raw_body=bytes.fromhex(doc.pop('body_hex'))
        if doc!=meta or hashlib.sha256(raw_body).hexdigest()!=d['body_sha256']:
            raise ValueError('P0_DIRECTORY_RAW_PIN')
        parsed=json.loads(raw_body)
        # Native team name is checked again against target below.
        directories[tid]=(d,parsed)
    # Recover exact native summary envelopes and catalog raw documents.
    receipts={}
    for path in bounded(raw,'source-*.json'):
        e=read(path,32768)
        if path.stem!='source-'+digest(e):raise ValueError('P0_SOURCE_ENVELOPE_PIN')
        if e.get('format')!='AGENT_SOURCE_ENVELOPE_V1':continue
        meta=e['receipt'];url=meta.get('source_url','')
        if meta.get('provider')!='ESPN' or '/summary?event=' not in url or meta.get('ingested_at_utc',cutoff+1)>cutoff:continue
        doc=content(raw,'document',e['document_sha256']);rr=dict(meta,document=doc)
        if (digest(rr)!=e['original_sha256'] or rr.get('document_sha256')!=e['document_sha256'] or
                rr.get('status')!='DOCUMENT_RECEIVED' or rr.get('http_status')!=200 or rr.get('transport_fallback') or
                not 0<rr['observed_at_utc']<=rr['ingested_at_utc']<=cutoff):
            raise ValueError('P0_SUMMARY_SOURCE_REFUSED')
        receipts.setdefault(url,[]).append(rr)
    target=None;target_catalogs=[];candidates={}
    for path in bounded(raw,'catalog-*.json'):
        e=read(path)
        if path.stem!='catalog-'+digest(e):raise ValueError('P0_CATALOG_ENVELOPE_PIN')
        if e.get('format')!='AGENT_CATALOG_ENVELOPE_V1':continue
        p=e['payload']
        if p.get('provider')!='ESPN' or p.get('ingested_at_utc',cutoff+1)>cutoff:continue
        b=dict(payload=dict(p,raw=content(raw,'document',e['raw_sha256'])),sha256=e['catalog_sha256'])
        if digest(b)!=e['original_sha256']:raise ValueError('P0_CATALOG_ORIGINAL_PIN')
        p=validate_catalog(b,trusted_sha256=b['sha256'])
        for g in p['fixtures']:
            if g['canonical_id']==review['fixture_id']:
                if g['completed'] or g['start_ts_utc']!=review['fixture_start_utc'] or g['provider_fixture_ids']!=review['provider_fixture_ids']:
                    raise ValueError('P0_TARGET_FIXTURE_CONFLICT')
                if target is not None and target!=g:raise ValueError('P0_TARGET_IDENTITY_CONFLICT')
                target=g;target_catalogs.append(b)
        # P0 admitted boxes were written from single-game summary catalogs.
        if len(p['fixtures'])!=1 or not p['fixtures'][0]['completed']:continue
        g=p['fixtures'][0]
        if g['start_ts_utc']>=cutoff or g['canonical_id']==review['fixture_id']:continue
        row=historical_rows([(b,b['sha256'])])[0][-1]
        if row['season']!=review['season']:continue
        for rr in receipts.get(url_for(row),[]):
            if (rr['observed_at_utc'],rr['ingested_at_utc'])!=(p['observed_at_utc'],p['ingested_at_utc']):continue
            try:
                box=normalize_box(row,rr)
                if not box.get('regulation_eligible'):continue
                pathbox=raw/('box-'+digest(box)+'.json')
                if not pathbox.is_file():continue
                if content(raw,'box',digest(box))!=box:raise ValueError('P0_BOX_CONTENT')
                accepted,_=training_rows([[dict(row,box=box)]],cutoff)
                if len(accepted)!=1:continue
            except (ValueError,KeyError,TypeError):continue
            prev=candidates.get(row['fixture_id'])
            if prev is None or (rr['ingested_at_utc'],digest(box))>(prev[2]['ingested_at_utc'],digest(prev[3])):
                candidates[row['fixture_id']]=(g,b,rr,box)
    if target is None:raise Abstain('P0_TARGET_NOT_ARCHIVED')
    if live and not any(0<=cutoff-c['payload']['observed_at_utc']<=300 for c in target_catalogs):
        raise Abstain('P0_LIVE_FIXTURE_WITNESS_STALE')
    ids={target[s+'_team_id'] for s in ('home','away')}
    if set(directories)!=ids:raise ValueError('P0_TARGET_DIRECTORY_TEAM_MISMATCH')
    ctx=dict(league='NBA',season=review['season'],fixture_id=review['fixture_id'],
        provider_fixture_ids=review['provider_fixture_ids'],fixture_start_utc=review['fixture_start_utc'],
        original_snapshot_sha256=review['original_snapshot_sha256'],prediction_generated_at_utc=review['prediction_utc'])
    rosters={}
    # Use archived exact target scoreboard names and validate roster IDs again.
    from hybrid_engine.current_roster import player_key
    tc=max(target_catalogs,key=lambda c:c['payload']['observed_at_utc'])
    event=next(e for e in tc['payload']['raw']['events'] if e['id'] in target['provider_fixture_ids'])
    if event['competitions'][0]['status']['type']['name']!='STATUS_SCHEDULED':
        raise Abstain('P0_TARGET_NOT_SCHEDULED')
    for side in ('home','away'):
        tid=target[side+'_team_id'];d,parsed=directories[tid]
        name=next(t['team']['displayName'] for t in event['competitions'][0]['competitors'] if t['homeAway']==side)
        ctx[side]=dict(provider_id=tid,official_name=name)
        mapping=roster_ids(parsed,dict(id=tid,name=name),review['season'])
        if mapping!=d['name_to_id'] or sorted(mapping.values())!=d['players']:
            raise ValueError('P0_DIRECTORY_REPLAY_MISMATCH')
        rosters[side]=dict(team_id=tid,season=d['season'],players=d['players'],
            observed_at_utc=d['observed_at_utc'],source_sha256=d['body_sha256'])
    # Rebind the source summary and the already archived PDF extraction to
    # the native fixture and directory. No provider calls or fresh parser run.
    source_url='https://site.api.espn.com/apis/site/v2/sports/basketball/nba/summary?event='+target['provider_fixture_ids'][0]
    refs=[v for v in review['sources'] if v.get('url')==source_url]
    if len(refs)!=1:raise ValueError('P0_TARGET_SUMMARY_SOURCE_BINDING')
    meta=refs[0];doc=read(roster/('source-'+digest(meta)+'.json'),17*1024*1024)
    native_bytes=bytes.fromhex(doc.pop('body_hex'))
    if doc!=meta or hashlib.sha256(native_bytes).hexdigest()!=meta['body_sha256']:
        raise ValueError('P0_TARGET_SUMMARY_RAW_PIN')
    native=json.loads(native_bytes);teams=bind_summary(native,ctx,review['observed_at_utc'])
    official_rows,rejected=nba_rows(extraction,teams,{tid:d[0]['name_to_id'] for tid,d in directories.items()},ctx,
        review['official_report']['report_timestamp_utc'])
    if rejected or official_rows!=[v for v in review['records'] if v['source']=='NBA_OFFICIAL_PDF']:
        raise ValueError('P0_PDF_FIXTURE_ROW_REPLAY_MISMATCH')
    espn,_=espn_rows(native,teams,review['observed_at_utc'])
    if espn!=[v for v in review['records'] if v['source']=='ESPN']:
        raise ValueError('P0_ESPN_STATUS_ROW_REPLAY_MISMATCH')
    if live:
        if not isinstance(original,dict) or original.get('fixture_id')!=target['canonical_id'] or original.get('league')!='NBA':
            raise Abstain('P0_IMMUTABLE_ORIGINAL_REQUIRED')
        if (original.get('fixture_start_utc')!=target['start_ts_utc'] or original.get('season')!=review['season'] or
                any(original[s]['provider_id']!=ctx[s]['provider_id'] for s in ('home','away')) or
                original.get('prediction_generated_at_utc',cutoff+1)>cutoff):
            raise ValueError('P0_ORIGINAL_FIXTURE_CLOCK_MISMATCH')
    items=list(candidates.values());boxes=[i[3] for i in items]
    scenarios=conditional_rotation(ctx,review,rosters,boxes,now=cutoff)
    minutes=None;why=None
    try:minutes=projection(ctx,review,rosters,boxes,generated_at_utc=cutoff)
    except (ValueError,KeyError,TypeError) as exc:why=str(exc)
    inputs=dict(context=ctx,review=review,rosters=rosters,scenarios=scenarios,minutes=minutes,
        minute_reason=why,generated_at_utc=cutoff,valid_until_utc=review['valid_until_utc'],
        box_pins=sorted(digest(b) for b in boxes))
    t=dict(league='NBA',season=review['season'],fixture_id=target['canonical_id'],
        fixture_start_utc=target['start_ts_utc'],home_team_id=target['home_team_id'],away_team_id=target['away_team_id'])
    # Only live, independently re-admitted native prices from this fixture,
    # available at the actual cutoff. No synthetic lines or borrowed V3 mass.
    accepted=[]
    if live:
        for wq in quotes:
            q=wq['payload']
            if (digest(q)!=wq['sha256'] or q.get('source_provider')!='THE_ODDS_API'
                    or q.get('publisher_price_time_verified') is not True
                    or q.get('settlement_scope')!='UNKNOWN'
                    or any(q.get(k)!=t[k] for k in ('league','season','fixture_id','fixture_start_utc','home_team_id','away_team_id'))
                    or not 0<q['published_at_utc']<=q['observed_at_utc']<=q['ingested_at_utc']<=cutoff
                    or cutoff-q['published_at_utc']>300):continue
            accepted.append(wq)
    prediction,_=project_live_scores([i[0] for i in items],t['home_team_id'],t['away_team_id'],
        [i[1] for i in items],t,cutoff,quotes=accepted,box_receipts=[i[2] for i in items],rotation_inputs=inputs)
    paired=prediction['components'].get('nba_p0_scenarios')
    if not paired:raise Abstain('P0_PAIRED_SCENARIO_UNAVAILABLE:'+str(prediction['components'].get('player_reason')))
    player=prediction['components']['player']
    for side in ('home','away'):
        for rotation in (player['historical_expected_minutes'][side],player['conditional_expected_minutes'][side]):
            if abs(sum(rotation.values())-240)>1e-6 or any(not 0<=v<=48+1e-8 for v in rotation.values()):
                raise ValueError('P0_ROTATION_CONSERVATION')
        if any(player['conditional_expected_minutes'][side].get(pid,0)!=0 for pid in player['confirmed_absences'][side]):
            raise ValueError('P0_OUT_NOT_ZERO')
    # The selected scenario's QMC paths already produced these distributions
    # inside the unchanged score engine. Persist them rather than simulate
    # again or borrow a V3 interval. Clock, seed and selected score must agree.
    import math
    qmc=prediction.get('qmc') or {}
    winner=prediction.get('winner')
    bands=prediction.get('intervals') or {}
    selected=paired['scenarios'][paired['primary']]['qmc']
    if (qmc.get('seed')!=paired['scenarios'][paired['primary']]['seed']
            or any(abs(prediction[k]-selected[k])>1e-8 for k in ('home','away','total'))
            or not isinstance(winner,(list,tuple)) or len(winner)!=3
            or any(type(v) not in (int,float) or not math.isfinite(v) or not 0<=v<=1 for v in winner)
            or abs(sum(winner)-1)>1e-6
            or bands.get('status')!='RAW_MODEL_QUANTILES_NOT_CALIBRATED'
            or bands.get('scope')!='REGULATION_ONLY'
            or bands.get('scenarios')!=qmc.get('simulations')
            or not re.fullmatch('[0-9a-f]{64}',str(bands.get('sample_sha256')))):
        raise Abstain('P0_PRIMARY_DISTRIBUTION_BINDING_UNVERIFIED')
    rows=prediction.get('market') or []
    native_by_pin={q['sha256']:q['payload'] for q in accepted}
    market_rows=[]
    for row in rows:
        quote=native_by_pin.get(row.get('quote_sha256'))
        if quote is None or row.get('probability_scope')!='REGULATION_ONLY' or row.get('conditional_only') is not True:
            continue
        probs=row.get('probabilities')
        if not isinstance(probs,dict) or set(probs)!={'under','push','over'} or any(
                type(v) not in (int,float) or not math.isfinite(v) or not 0<=v<=1 for v in probs.values()
                ) or abs(sum(probs.values())-1)>1e-6:
            continue
        expiry=min(quote['published_at_utc']+300,quote['observed_at_utc']+300,
                   review['valid_until_utc'],t['fixture_start_utc']-900)
        if expiry<=cutoff:continue
        market_rows.append(dict(row,published_at_utc=quote['published_at_utc'],valid_until_utc=expiry,
            observation_sha256=quote['observation_sha256'],native_quote_evidence_sha256=quote['native_quote_evidence_sha256']))
    market_status=('P0_RAW_REGULATION_PRICE_COMPARISON' if market_rows else
        'NO_FRESH_MATCHING_P0_PRICE' if accepted else price_status)
    # No changes to role weights here: flag implausible extrapolation using
    # the same six admitted team boxes; avoid a new model identity mid-release.
    from hybrid_engine.player_minutes import historical_minutes
    from hybrid_engine.p0_rotation_capacity import bounded_minutes
    minute_audit={};capacity_scenarios={};player_labels={}
    for side in ('home','away'):
        tid=t[side+'_team_id']
        recent=sorted((b for b in boxes if tid in (b['home_team_id'],b['away_team_id'])),
                      key=lambda b:(b['fixture_start_utc'],b['fixture_id']))[-6:]
        maxima={}
        for b in recent:
            for row in b['players']:
                if row['team_id']==tid:
                    pid=row['player_id'];maxima[pid]=max(maxima.get(pid,0.),historical_minutes(row))
        base=player['historical_expected_minutes'][side]
        excluded=set(player['confirmed_absences'][side]) | (set(base)&set(player['conditional_official_only_out_player_ids']))
        capacity_scenarios[side]=dict(S1=bounded_minutes(base,maxima),
            S2=bounded_minutes(base,maxima,excluded))
        # Names from the same pinned native roster, not a separate lookup.
        d,parsed=directories[tid]
        player_labels[side]={a['id']:a['displayName'] for a in parsed['athletes']
            if a['id'] in d['players']}
        if set(player_labels[side])!=set(d['players']):
            raise ValueError('P0_DISPLAY_DIRECTORY_NAME_BINDING')
        minute_audit[side]=[
            dict(player_id=pid,historical_max=maxima.get(pid),conditional_minutes=v,
                 reason='FULL_GAME_MINUTES' if v>=48-1e-8 else 'ABOVE_OBSERVED_SIX_GAME_MAX')
            for pid,v in player['conditional_expected_minutes'][side].items()
            if v>0 and (v>=48-1e-8 or (pid in maxima and v>maxima[pid]+1e-8))]
    result=dict(format='NBA_P0_CURRENT_ASSESSMENT_V1',status='OFFLINE_ARCHIVE_REPLAY_NOT_LIVE',
        fixture_id=t['fixture_id'],fixture_start_utc=t['fixture_start_utc'],season=t['season'],
        source_cutoff_utc=cutoff,computed_at_utc=int(time.time()),source_review_sha256=review_sha256,
        model_digest=MODEL_DIGEST,model_version=MODEL_VERSION,release_sha=release_sha,
        pdf_sha256=pdf_pin,extraction_sha256=review['official_extraction_receipt_sha256'],
        original_snapshot_sha256=digest(original) if original is not None else None,
        historical_box_count=len(boxes),historical_box_sha256=inputs['box_pins'],
        historical_team_coverage={s:sum(t[s+'_team_id'] in (b['home_team_id'],b['away_team_id']) for b in boxes) for s in ('home','away')},
        directory_player_counts={s:len(rosters[s]['players']) for s in ('home','away')},
        unseen_current_roster_players={s:scenarios['teams'][s]['unseen_current_roster_players'] for s in ('home','away')},
        paired=paired,primary_distribution=dict(scenario=paired['primary'],seed=qmc['seed'],
            winner=list(winner),intervals=bands,scope='REGULATION_ONLY',calibration_status='NOT_CALIBRATED'),
        p0_market=dict(status=market_status,rows=market_rows,accepted_quote_count=len(accepted),
            quote_evidence=accepted,scope='REGULATION_ONLY',settlement_verified=False,
            sample_sha256=bands['sample_sha256'],scenario=paired['primary'],calibration_status='NOT_CALIBRATED'),
        # Technical replay witnesses are separate from the original acceptance
        # flags. No inference of full participation, explicit meridiem or
        # independent medical confirmation from matching rows.
        gate_evidence=dict(pdf_body_and_extraction_pin_replayed=True,
            exact_native_fixture_and_ordered_team_pair_replayed=True,
            native_tipoff_utc=target['start_ts_utc'],
            official_target_rows=len(official_rows),official_rejected_rows=rejected,
            exact_official_and_espn_row_replay=True,
            full_report_completeness_verified=review.get('full_report_completeness_verified') is True,
            official_extraction_flag_verified=review['official_report'].get('extraction_verified') is True,
            pdf_clock_precisions=sorted({r['source_clock_precision'] for r in official_rows}),
            independent_status_verified_count=sum(r.get('independent_status_verified') is True for r in official_rows),
            unresolved_player_ids=player.get('unresolved_player_ids',[]),
            conditional_official_only_ids=player['conditional_official_only_out_player_ids'],
            full_minute_packet_present=minutes is not None,minute_packet_blocker=why,
            original_participation_gate_unchanged=True),
        rotation_extrapolation_audit=minute_audit,rotation_capacity_research=capacity_scenarios,
        directory_player_labels=player_labels,
        historical_minutes=player['historical_expected_minutes'],
        conditional_minutes=player['conditional_expected_minutes'],confirmed_absences=player['confirmed_absences'],
        official_only_out=player['conditional_official_only_out_player_ids'],
        eligible_for_original_forecast_metrics=False,forecast_created=False,production_changed=False,
        calibration_status='NOT_CALIBRATED',api_requests=0)
    if live:
        if output is None or not re.fullmatch('[0-9a-f]{40}',str(release_sha)):
            raise ValueError('P0_LIVE_RELEASE_OR_DIRECTORY_REQUIRED')
        if int(time.time())>=min(review['valid_until_utc'],t['fixture_start_utc']-900):
            raise Abstain('P0_CURRENT_CANDIDATE_EXPIRED_BEFORE_PUBLICATION')
        result['status']='ISOLATED_CURRENT_ASSESSMENT_NOT_ORIGINAL_FORECAST'
        folder=local_path(output);folder.mkdir(parents=True,exist_ok=True)
        p=digest(result)
        publish_json(folder/('nba-p0-assessment-'+p+'.json'),dict(payload=result,sha256=p))
        return dict(payload=result,sha256=p)
    return dict(payload=result,sha256=digest(result))


def nba_p0_offline_main():
    import argparse,json
    p=argparse.ArgumentParser(description='Read-only P0 wave-two archived evidence replay')
    p.add_argument('--root',required=True);p.add_argument('--review-sha',required=True,action='append')
    p.add_argument('--expect-boxes',type=int);p.add_argument('--summary',action='store_true')
    a=p.parse_args();results=[]
    for sha in a.review_sha:
        try:
            result=nba_p0_archive_assessment(a.root,sha)
            if a.expect_boxes is not None and result['payload']['historical_box_count']!=a.expect_boxes:
                raise ValueError('P0_EXPECTED_ARCHIVE_BOX_COUNT_MISMATCH')
            if a.summary:
                v=result['payload'];paired=v['paired']
                summary={k:v[k] for k in ('status','fixture_id','source_cutoff_utc','computed_at_utc',
                    'historical_box_count','historical_team_coverage','directory_player_counts',
                    'source_review_sha256','pdf_sha256','extraction_sha256','model_digest',
                    'confirmed_absences','official_only_out','unseen_current_roster_players',
                    'forecast_created','production_changed','api_requests')}
                summary.update(primary=paired['primary'],s2_conditional=paired['s2_conditional'],gate=paired['gate'],
                    scenario_scores=paired['scenarios'],
                    S1_minutes={k:sum(x.values()) for k,x in v['historical_minutes'].items()},
                    S2_minutes={k:sum(x.values()) for k,x in v['conditional_minutes'].items()},
                    S2_out_minutes={k:{pid:v['conditional_minutes'][k].get(pid) for pid in ids} for k,ids in v['confirmed_absences'].items()})
                result=dict(payload=v,sha256=result['sha256'],summary=summary)
            results.append(result)
        except (ValueError,KeyError,TypeError,OSError,RuntimeError,np.linalg.LinAlgError) as exc:
            results.append(dict(status='BLOCKED',review_sha256=sha,reason=str(exc),production_changed=False))
    print(json.dumps([dict(r['summary'],diagnostic_sha256=r['sha256']) if a.summary and 'summary' in r else r for r in results],indent=2,allow_nan=False))
    return 0 if all('payload' in r for r in results) else 2


if __name__=='__main__':
    raise SystemExit(nba_p0_offline_main())
