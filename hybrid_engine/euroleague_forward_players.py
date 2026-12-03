"""Separate prospective EuroLeague player/rotation and calibration candidates.

Never writes the first-forecast registry, NBA/P0, or a market-provider call.
S0 = immutable original QMC mean; S1 = same mean + paired historical player
delta; S2 = same mean + independently admitted official OUT joint delta.
S1/S2 are point-score hypotheses, NOT calibrated probabilities or lineups.
"""
import asyncio
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime
import fcntl
import hashlib
import json
import logging
import os
from pathlib import Path
import time
from zoneinfo import ZoneInfo

import numpy as np
from core.team_identity import digest
from historical_research import historical_rows
from hybrid_engine.boxes import normalize_box,publish_json,url_for
from hybrid_engine.data import Abstain,STRICT,available_at,feature_cut,local_path
from hybrid_engine.data_agent_live import LiveDataAgent,PER_CYCLE,ERRORS
from hybrid_engine.europe_models import catalog,season_url,pins
from hybrid_engine.europe_prematch import assert_unstarted
from hybrid_engine.europe_player_shadow import candidate
from hybrid_engine.europe_report_assets import EuropeanReportAssets
from hybrid_engine.evaluation import point_metrics,probability_metrics
from hybrid_engine.calibration_guard import read_or_register_plan,shadow_walk_forward
from verified_analysis import replay_euro_participation,euro_out_evidence_unchanged

VERSION='EUROLEAGUE_FORWARD_PLAYER_CALIBRATION_V1'
POLICY=dict(format=VERSION,lookahead_seconds=36*3600,collect_interval_seconds=300,
    candidate_max_lead=5400,candidate_min_lead=900,publication_min_lead=300,
    per_cycle_native_limit=PER_CYCLE,minimum_bias_fit=6,minimum_bias_days=3,
    bias_prior_games=20,maximum_bias_points_per_team=2.,automatic_promotion=False,
    candidate_probability_calibration=False)
LOG=logging.getLogger(__name__)
SIDES=('home','away')


def policy_pin():
    base=Path(__file__).parent
    return digest(dict(policy=POLICY,implementation=hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        model_sources=pins(),player_sources={n:hashlib.sha256((base/n).read_bytes()).hexdigest() for n in
        ('europe_player_shadow.py','data_agent_live.py','europe_injury_public_sources.py','europe_native_roster_source.py','rotation_efficiency.py')}))


def target_for(g):
    return dict(league='EuroLeague',season=f"{g['season_start_year']}/{g['season_start_year']+1}",
        fixture_id=g['canonical_id'],fixture_start_utc=g['start_ts_utc'],
        home_team_id=g['home_team_id'],away_team_id=g['away_team_id'])


def exact_quarters(q):
    a=np.asarray(q['quarters'],dtype=float)
    if (a.shape!=(4,2) or not np.isfinite(a).all() or np.any(a<0)
            or not np.allclose(a.sum(axis=0),[q['home'],q['away']],atol=.025,rtol=0)):
        raise ValueError('EURO_FORWARD_QUARTER_BINDING')
    return a


def summary(q):
    a=np.asarray(q,dtype=float)
    if a.shape!=(4,2) or not np.isfinite(a).all() or np.any(a<0):
        raise ValueError('EURO_FORWARD_SCORE_INVALID')
    scores=a.sum(axis=0)
    return dict(home=float(scores[0]),away=float(scores[1]),total=float(scores.sum()),
        quarters=a.tolist(),halves=[a[:2].sum(axis=0).tolist(),a[2:].sum(axis=0).tolist()])


def shifted(base,delta):
    q=exact_quarters(base)
    if np.any(q.sum(axis=0)<=0):raise ValueError('EURO_FORWARD_ZERO_BASE')
    d=np.asarray(delta,dtype=float)
    if d.shape!=(2,) or not np.isfinite(d).all():raise ValueError('EURO_FORWARD_DELTA_INVALID')
    return summary(q+q/q.sum(axis=0)*d)


def fit_bias(rows,cutoff,target_id):
    """Prequential residual correction; no current label or future label."""
    past=[r for r in rows if r['fixture_id']!=target_id
        and r['prediction_utc']<r['tipoff_utc']<r['label_available_utc']<cutoff]
    ids={r['fixture_id'] for r in past}
    if len(ids)!=len(past):raise ValueError('EURO_FORWARD_DUPLICATE_BIAS_LABEL')
    days=len({(r['tipoff_utc']+10800)//86400 for r in past})
    out=dict(status='INSUFFICIENT_PAST_LABELS',n=len(past),day_clusters=days,
        fit_ids=sorted(ids),fit_label_available_max_utc=max((r['label_available_utc'] for r in past),default=None),
        correction=[0.,0.],applied=False)
    if len(past)<POLICY['minimum_bias_fit'] or days<POLICY['minimum_bias_days']:return out
    errors=np.asarray([np.asarray(r['actual'])-np.asarray(r['prediction']) for r in past],dtype=float)
    if errors.shape!=(len(past),2) or not np.isfinite(errors).all():raise ValueError('EURO_FORWARD_BIAS_INPUT')
    d=errors.mean(axis=0)*len(past)/(len(past)+POLICY['bias_prior_games'])
    cap=POLICY['maximum_bias_points_per_team']
    out.update(status='PREQUENTIAL_SCORE_BIAS_CANDIDATE_NOT_CALIBRATED',
        correction=np.clip(d,-cap,cap).tolist(),applied=True)
    return out


def score_candidates(base,player):
    """Signed paired changes applied once; unknown/conflict never selects S2."""
    paired=player['paired_score_models'];s0=paired['S0_team_control'];s1=paired['S1_historical_rotation']
    result={'S0':summary(exact_quarters(base)),
        'S1':shifted(base,[s1[s]-s0[s] for s in SIDES])}
    s2=paired.get('S2_official_out_rotation')
    if s2 is not None:
        if (player.get('official_out_status')!='OFFICIAL_OUT_JOINT_SHADOW_READY'
                or not player.get('verified_report_gate_required')
                or player.get('participation_changes_primary')
                or not (player.get('official_out_joint') or {}).get('evidence')):
            raise ValueError('EURO_FORWARD_S2_GATE')
        result['S2']=shifted(base,[s2[s]-s0[s] for s in SIDES])
    return result


def original_rows(service):
    """Strict first publication assets; exact current service registry only."""
    assets=EuropeanReportAssets(service.registry)
    rows=assets.registry.independent_records()
    return assets,rows


def calibration_inputs(assets,items,now):
    """Official normal-time labels and exact original fit provenance."""
    result=[]
    for item in items:
        p=item['payload'];g=p['fixture'];pub=item['publication'];tip=g['start_ts_utc']
        if (g['league']!='EuroLeague' or not pub['eligible_for_prospective_audit']
                or not 0<p['source_available_max_utc']<=p['prediction_generated_at_utc']<=pub['first_archived_at_utc']<tip-300
                or tip>=now):continue
        outcome,label=assets.outcome(p)
        if outcome is None:continue
        if not tip<label<=now:raise ValueError('EURO_FORWARD_RESULT_CLOCK')
        refs=[a for a in p['assets'] if a['file'].startswith('prepared-')]
        if len(refs)!=1:continue # legacy components without a prepared fit witness
        w=assets.read_asset(refs[0]);body=w['payload'];model=body['model']
        if (digest(body)!=w['sha256'] or p['version']!=w['sha256']
                or body['league']!='EUROLEAGUE' or body['season']!=target_for(g)['season']
                or body['source_pins']!=pins() or digest(model)!=body['model_sha256']
                or g['canonical_id'] in model['training_ids']
                or not 0<model['training_available_max']<=model['cutoff_utc']<=body['prepared_at_utc']<=p['prediction_generated_at_utc']):
            raise ValueError('EURO_FORWARD_CALIBRATION_MODEL_PROVENANCE')
        q=p['components']['BAYES_QMC']['prediction'];exact_quarters(q)
        actual=[sum(outcome['periods'][s][:4]) for s in SIDES]
        result.append(dict(fixture_id=g['canonical_id'],snapshot_sha256=digest(p),
            league='EUROLEAGUE',season=body['season'],model_version=body['format']+':'+digest(body['source_pins'])+':'+body['season'],
            model_digest=w['sha256'],outcome_sha256=digest(outcome),period='FULL',market='WINNER',line=0.,
            settlement_scope='REGULATION_ONLY',data_class='REAL_CAPTURED_PREMATCH',
            prediction=[q['home'],q['away']],probabilities=q['winner'],
            actual=actual,actual_quarters=np.asarray([outcome['periods'][s][:4] for s in SIDES]).T.tolist(),
            outcome=0 if actual[0]>actual[1] else 1 if actual[0]==actual[1] else 2,
            prediction_utc=p['prediction_generated_at_utc'],tipoff_utc=tip,label_available_utc=label,
            inputs_available_max_utc=p['source_available_max_utc'],model_fit_cutoff_utc=model['cutoff_utc'],
            model_training_ids=model['training_ids']))
    return result


def paired_metrics(rows,keys):
    """Identical fixtures for every column; no mix of conditional cohorts."""
    out={}
    if not rows:return {k:dict(n=0) for k in keys}
    for key in keys:
        q=np.asarray([r[key]['quarters'] for r in rows],dtype=float)
        a=np.asarray([r['actual_quarters'] for r in rows],dtype=float)
        e=q-a;team=e.sum(axis=1)
        out[key]=dict(n=len(rows),team=point_metrics(team),total=point_metrics(team.sum(axis=1)),
            quarter_total_mae=np.mean(abs(e.sum(axis=2)),axis=0).tolist(),
            half_total_mae=np.mean(abs(e.reshape(len(e),2,2,2).sum(axis=(2,3))),axis=0).tolist())
    return out


class EuroLeagueForwardPlayers:
    def __init__(self,service,directory):
        if service.league!='EUROLEAGUE':raise ValueError('EURO_FORWARD_LEAGUE_SCOPE')
        self.service=service;self.root=local_path(directory);self.root.mkdir(parents=True,exist_ok=True)
        self.policy=policy_pin()
        self.protocol=self.root/'protocols'/self.policy;self.protocol.mkdir(parents=True,exist_ok=True)
        self.records=self.protocol/'records';self.records.mkdir(exist_ok=True)
        self.assets=self.protocol/'assets';self.assets.mkdir(exist_ok=True)
        self.agent=LiveDataAgent(self.root/'native')
        self.last=None;self.visits={}

    def _read(self,path):
        path=local_path(path)
        if path.stat().st_size>2*1024*1024:raise ValueError('EURO_FORWARD_RECORD_SIZE')
        w=json.loads(path.read_text());p=w['payload']
        if (digest(p)!=w['sha256'] or p['policy_sha256']!=self.policy
                or path.name!=p['kind']+'-'+p['fixture']['fixture_id']+'.json'
                or p['production_changed'] or p['original_changed']
                or not 0<p['cutoff_utc']<=p['generated_at_utc']<=p['published_at_utc']<p['fixture']['fixture_start_utc']-300):
            raise ValueError('EURO_FORWARD_RECORD_PIN_OR_CLOCK')
        for ref in p['assets']:
            if ref['file']!=ref['sha256']+'.json':raise ValueError('EURO_FORWARD_ASSET_PATH')
            a=local_path(self.assets/ref['file'])
            if a.stat().st_size>40*1024*1024 or digest(json.loads(a.read_text()))!=ref['sha256']:
                raise ValueError('EURO_FORWARD_ASSET_PIN')
        return p

    def _store(self,kind,target,original,cutoff,scenarios,player,bias,witness):
        if kind not in ('S1','S2','CAL'):raise ValueError('EURO_FORWARD_SCENARIO_KIND')
        path=self.records/(kind+'-'+target['fixture_id']+'.json')
        if path.exists():return False
        if int(time.time())>=target['fixture_start_utc']-300:raise Abstain('EURO_FORWARD_PUBLICATION_WINDOW_CLOSED')
        if len(list(self.records.glob('*.json')))>=2048:raise ValueError('EURO_FORWARD_RECORD_BUDGET')
        # All raw clocks and receipts are frozen separately from the forecasts.
        raw_pin=digest(witness);ref=dict(file=raw_pin+'.json',sha256=raw_pin)
        if len(json.dumps(witness,allow_nan=False).encode())>40*1024*1024:
            raise ValueError('EURO_FORWARD_WITNESS_BUDGET')
        if sum(p.stat().st_size for p in self.assets.glob('*.json'))>256*1024*1024:
            raise ValueError('EURO_FORWARD_WITNESS_STORAGE_LIMIT')
        publish_json(self.assets/ref['file'],witness)
        now=int(time.time())
        if now>=target['fixture_start_utc']-300:raise Abstain('EURO_FORWARD_PUBLICATION_WINDOW_CLOSED')
        if kind=='S2' and now>=(player.get('official_out_joint') or {}).get('valid_until_utc',0):
            raise Abstain('EURO_FORWARD_OUT_EXPIRED')
        p=dict(format=VERSION,kind=kind,policy_sha256=self.policy,fixture=target,
            original_sha256=digest(original),original_model_sha256=original['version'],
            cutoff_utc=cutoff,generated_at_utc=now,published_at_utc=now,
            scenarios=scenarios,player=player,bias=bias,assets=[ref],
            original_changed=False,production_changed=False,calibration_status='NOT_CALIBRATED',
            probabilities=None,confidence_index=None,automatic_promotion=False)
        publish_json(path,dict(payload=p,sha256=digest(p)))
        return True

    def tick(self):
        now=int(time.time());r=dict(status='CHECKING',evaluated_at_utc=now,native_requests=0,
            native_request_limit=PER_CYCLE,market_api_requests=0,original_changed=False,
            new_candidates=[],calibration_status='NOT_CALIBRATED')
        fd=None;native_started=False
        try:
            fd=os.open(local_path(self.root/'cycle.lock'),os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600)
            try:fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
            except BlockingIOError:r['status']='CYCLE_BUSY';return r
            last=os.read(fd,64).decode().strip()
            if last and (not last.isdigit() or not 0<int(last)<=now):raise ValueError('EURO_FORWARD_CYCLE_CLOCK')
            if last and now-int(last)<POLICY['collect_interval_seconds']:
                r['status']='CYCLE_COOLDOWN';return r
            read_or_register_plan(self.protocol/'probability-plan')
            assets,items=original_rows(self.service)
            upcoming=[]
            for item in items:
                p=item['payload'];g=p['fixture'];lead=g['start_ts_utc']-now
                if (g['league']!='EuroLeague' or not item['publication']['eligible_for_prospective_audit']
                    or not 0<p['prediction_generated_at_utc']<=item['publication']['first_archived_at_utc']<g['start_ts_utc']-300
                    or not 900<lead<=POLICY['lookahead_seconds']):continue
                fid=g['canonical_id']
                if all((self.records/(k+'-'+fid+'.json')).exists() for k in ('S1','S2','CAL')):continue
                upcoming.append(item)
            r['eligible']=len(upcoming)
            if not upcoming:r['status']='NO_ELIGIBLE_ORIGINAL';return r
            item=min(upcoming,key=lambda x:(x['payload']['fixture']['start_ts_utc']-now>5400,
                self.visits.get(x['payload']['fixture']['canonical_id'],0),x['payload']['fixture']['start_ts_utc']))
            p=item['payload'];g=p['fixture'];target=target_for(g);fid=target['fixture_id'];year=g['season_start_year']
            r['fixture_id']=fid;r['provider_fixture_ids']=g['provider_fixture_ids'];r['teams']=list(assets.pair(p))
            self.visits[fid]=now
            os.lseek(fd,0,os.SEEK_SET);os.ftruncate(fd,0);os.write(fd,str(now).encode());os.fsync(fd)
            a=self.agent;a.calls=0;a.counts=Counter();native_started=True;a._disk();a._index_archive()
            if a.storage_limited:raise Abstain('EURO_FORWARD_NATIVE_STORAGE_LIMIT')
            receipt=a.fetch('EUROLEAGUE_LIVE',season_url('EUROLEAGUE',year))
            r['source_status']=receipt.get('status');r['source_http']=receipt.get('http_status')
            if receipt.get('transport_fallback'):raise Abstain('EURO_FORWARD_FRESH_NATIVE_REQUIRED')
            cat=catalog(receipt,'EUROLEAGUE',year)
            if g not in cat['payload']['fixtures']:raise Abstain('EURO_FORWARD_FIXTURE_CHANGED')
            assert_unstarted(receipt,g)
            cutoff=int(time.time());base=p['components']['BAYES_QMC']['prediction']
            bias=dict(status='WAITING_NEAR_WINDOW',applied=False)
            if 900<g['start_ts_utc']-cutoff<=5400:
                try:
                    labels=calibration_inputs(assets,items,cutoff)
                    labels=[x for x in labels if x['season']==target['season']]
                    bias=fit_bias(labels,cutoff,fid)
                    if bias['applied']:
                        fit_labels=[x for x in labels if x['fixture_id'] in bias['fit_ids']]
                        if self._store('CAL',target,p,cutoff,{'S0':summary(exact_quarters(base)),
                            'S0_CAL':shifted(base,bias['correction'])},{},bias,
                            dict(native_catalog=receipt,fit_labels=fit_labels)):
                            r['new_candidates'].append('CAL')
                except ERRORS as exc:
                    bias=dict(status='CALIBRATION_INPUT_OR_PUBLICATION_REFUSED',error_type=type(exc).__name__,applied=False)
                r['bias']=bias
            # Calibration does not depend on roster/box availability.
            if all((self.records/(k+'-'+fid+'.json')).exists() for k in ('S1','S2')):
                r['status']='CANDIDATE_READY' if r['new_candidates'] else 'FIRST_CANDIDATE_PRESERVED';return r
            raw=[x for x in receipt['document']['data'] if x['identifier'] in g['provider_fixture_ids']]
            if len(raw)!=1:raise ValueError('EURO_FORWARD_NATIVE_ID')
            native_round=raw[0].get('round')
            rows=[v[-1] for v in historical_rows([(cat,cat['sha256'])])]
            names=dict(zip(SIDES,r['teams']))
            gtask=dict(g,names=names,native_round=native_round)
            r['collection']=a._euro_task(gtask,rows,year,int(time.time()))
            cutoff=int(time.time())
            if not 900<g['start_ts_utc']-cutoff<=5400:
                r['status']='COLLECTING_HISTORY_WAITING_NEAR_WINDOW';return r
            registration=a.archived_euro_registration(target,cutoff)
            if registration is None:raise Abstain('EURO_REGISTRATION_UNAVAILABLE')
            boxes=a.archived_euro_boxes(cat,target,cutoff)
            r['admitted_boxes']=len(boxes)
            by_url={x['source_url']:x for x in boxes}
            history=[]
            for row in rows:
                if not row['fixture_start_utc']<available_at(row,STRICT)<=cutoff:continue
                b=by_url.get(url_for(row))
                history.append([dict(row,box=normalize_box(row,b)) if b is not None else row])
            cut=replace(feature_cut(history,target,mode=STRICT),cutoff_utc=cutoff)
            ctx=dict(target,league='EUROLEAGUE',native_round=native_round,
                home=dict(official_name=names['home']),away=dict(official_name=names['away']))
            raw_packet=None;packet=None
            try:
                raw_packet=a.archived_euro_participation(ctx,registration,cutoff)
                packet=replay_euro_participation(raw_packet,ctx,target,registration,cutoff)
                r['participation_status']=packet['status']
                r['official_reports']=packet.get('official_report_verified_count',0)
            except ERRORS:
                r['participation_status']='RAW_WITNESS_REFUSED_HISTORICAL_ONLY'
            player=candidate(cut,registration,packet,allow_official_out=False,require_verified_reports=True)
            r['history_games']=player['history_games'];r['rotation_minutes']=player['minutes_total']
            r['official_out_status']=player['official_out_status']
            scenarios=score_candidates(base,player)
            reg_receipts=[]
            for side in SIDES:
                x=registration['teams'][side];entry=a.euro_history_index[x['source_url']]
                reg_receipt=a._historical_receipt(entry[1],x['source_url'],cutoff,registration=True)
                if digest(reg_receipt)!=x['receipt_sha256']:raise ValueError('EURO_FORWARD_REGISTRATION_PIN')
                reg_receipts.append(reg_receipt)
            witness=dict(native_catalog=receipt,registration_receipts=reg_receipts,boxes=boxes,
                participation_receipts=raw_packet.get('raw_receipts',[]) if packet is not None else [],
                context=ctx,registration=registration)
            # Recheck source and tipoff before writing the candidate; budgeted
            # native agent may reuse a fresh receipt without changing its clock.
            final=a.fetch('EUROLEAGUE_LIVE',season_url('EUROLEAGUE',year))
            if final.get('transport_fallback') or g not in catalog(final,'EUROLEAGUE',year)['payload']['fixtures']:
                raise Abstain('EURO_FORWARD_FINAL_FIXTURE_REFUSED')
            assert_unstarted(final,g);witness['final_catalog']=final
            if 'S2' in scenarios:
                try:
                    at=int(time.time())
                    latest=a.archived_euro_participation(ctx,registration,at)
                    latest=replay_euro_participation(latest,ctx,target,registration,at)
                    if not euro_out_evidence_unchanged(player,latest) or at>=player['official_out_joint']['valid_until_utc']:
                        raise ValueError('EURO_FORWARD_OUT_CHANGED')
                    witness['out_recheck_receipts']=a._participation_receipts(ctx,at)
                except ERRORS:
                    scenarios.pop('S2');r['official_out_status']='OUT_RECHECK_REFUSED'
                    player=dict(player,official_out_status='OUT_RECHECK_REFUSED',official_out_joint=None,
                        paired_score_models=dict(player['paired_score_models'],S2_official_out_rotation=None,delta_injury=None,delta_total=None))
            if self._store('S1',target,p,cutoff,{k:v for k,v in scenarios.items() if k!='S2'},player,bias,witness):
                r['new_candidates'].append('S1')
            if 'S2' in scenarios and self._store('S2',target,p,cutoff,scenarios,player,bias,witness):
                r['new_candidates'].append('S2')
            r['status']='CANDIDATE_READY' if r['new_candidates'] else 'FIRST_CANDIDATE_PRESERVED'
            r['scenarios']=scenarios
            return r
        except ERRORS as exc:
            s=str(exc)
            r.update(status='PARTIAL_CANDIDATE_READY' if r['new_candidates'] else 'ABSTAIN',reason=s if isinstance(exc,Abstain) and len(s)<100 and s.replace('_','').isalnum() else type(exc).__name__)
            return r
        finally:
            if fd is not None:os.close(fd)
            # Only agent native/news calls are counted; no paid market route.
            if native_started:r['native_requests']=self.agent.calls
            self.last=r

    def report(self,*,probability=False):
        now=int(time.time());assets,items=original_rows(self.service)
        labels=calibration_inputs(assets,items,now)
        by_id={x['fixture_id']:x for x in labels}
        originals={x['payload']['fixture']['canonical_id']:x['payload'] for x in items}
        all_candidates=[];pairs={'S1':[],'S2':[],'CAL':[]}
        for path in sorted(self.records.glob('*.json')):
            p=self._read(path);fid=p['fixture']['fixture_id'];o=originals.get(fid)
            if o is None or digest(o)!=p['original_sha256'] or o['version']!=p['original_model_sha256']:
                raise ValueError('EURO_FORWARD_ORIGINAL_BINDING')
            all_candidates.append(p)
            label=by_id.get(fid)
            if label is None:continue
            row=dict(p['scenarios'],actual_quarters=label['actual_quarters'])
            pairs[p['kind']].append(row)
        r=dict(status='DESCRIPTIVE_NOT_CALIBRATED',policy_sha256=self.policy,
            original_settled=len(labels),original_pending=len(items)-len(labels),
            registered_candidates=len(all_candidates),paired={
                'historical':paired_metrics(pairs['S1'],('S0','S1')),
                'official_out':paired_metrics(pairs['S2'],('S0','S1','S2')),
                'score_calibration':paired_metrics(pairs['CAL'],('S0','S0_CAL'))},
            market_api_requests=0,automatic_promotion=False,confidence_index=None)
        if labels:
            actual=np.asarray([x['actual'] for x in labels]);pred=np.asarray([x['prediction'] for x in labels])
            r['original']=dict(team=point_metrics(pred-actual),total=point_metrics((pred-actual).sum(axis=1)),
                winner=probability_metrics([x['probabilities'] for x in labels],[x['outcome'] for x in labels]),
                scope='ROLLING_PREPARED_MODEL_POLICY_DESCRIPTIVE_NOT_SINGLE_FIT')
        if probability:
            plan=read_or_register_plan(self.protocol/'probability-plan')
            r['probability_shadow']=shadow_walk_forward(labels,plan,asof_utc=now)
        r['last_candidates']=[dict(fixture_id=x['fixture']['fixture_id'],kind=x['kind'],
            cutoff_utc=x['cutoff_utc'],scenarios=x['scenarios'],history_games=x['player'].get('history_games'),
            minutes=x['player'].get('expected_minutes'),official_out_status=x['player'].get('official_out_status'),bias=x['bias'],
            participation_status=(x['player'].get('participation') or {}).get('status'))
            for x in sorted(all_candidates,key=lambda x:x['published_at_utc'],reverse=True)[:2]]
        return r

    async def run(self):
        pool=ThreadPoolExecutor(max_workers=1,thread_name_prefix='euroleague-player-forward')
        try:
            while True:
                r=await asyncio.get_running_loop().run_in_executor(pool,self.tick)
                LOG.info('EuroLeague player forward: %s fixture=%s reason=%s native=%s/16',
                    r['status'],r.get('fixture_id'),r.get('reason'),r['native_requests'])
                await asyncio.sleep(POLICY['collect_interval_seconds'])
        finally:pool.shutdown(wait=False,cancel_futures=True)

    def render(self):
        r=self.last
        if not r:return ['EuroLeague oyuncu/rotasyon adayı: İLK KONTROL BEKLENİYOR']
        lines=['EuroLeague oyuncu/rotasyon adayı: '+r['status']+' · '+str(r.get('reason') or ''),
            'EuroLeague ücretsiz kaynak: '+str(r['native_requests'])+'/16 · Piyasa API 0']
        if r.get('fixture_id'):lines.append('Maç: '+r['fixture_id'])
        if r.get('history_games'):lines.append('Gerçek dakika geçmişi: '+str(r['history_games']))
        if r.get('participation_status'):lines.append('Katılım kanıtı: '+r['participation_status'])
        if r.get('official_out_status'):lines.append('Resmî OUT: '+r['official_out_status'])
        lines.append('Ayrı aday ve kalibrasyon: /test europlayer · /test eurocalibration')
        return lines
