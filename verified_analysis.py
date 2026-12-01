"""Shared NBA/EuroLeague score analysis from current, pinned native sources."""
import asyncio
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import asdict,replace
from datetime import datetime,timedelta,timezone
import hashlib
import html
import json
import math
import os
import platform
import re
import sqlite3
from pathlib import Path
from statistics import mean,pstdev
import time
from zoneinfo import ZoneInfo

from core.team_identity import digest
from core.league_identity import resolve_league
from live_analysis_ledger import LiveAnalysisLedger
from prematch_monte_carlo import PrematchMonteCarloEngine,PrematchSimulationInput
from season_archive_collect import fetch_document
from season_archive_inventory import archive_catalog
from universal_analysis import UniversalAnalyzeService,render_preflight,require_fresh_source
from verified_history import checked_fetch,nba_history


IST=ZoneInfo('Europe/Istanbul')
MODEL_VERSION='INTEGRATED_HIERARCHICAL_POSSESSION_MC_RQMC_V2'
MODEL_DIGEST=digest({f:hashlib.sha256(Path(__file__).with_name(f).read_bytes()).hexdigest()
    for f in ('verified_analysis.py','verified_history.py','prematch_monte_carlo.py','historical_research.py')})
MODEL_DIGEST=digest({'core':MODEL_DIGEST,**{f:hashlib.sha256((Path(__file__).parent/f).read_bytes()).hexdigest() for f in ('hybrid_engine/models.py','hybrid_engine/data.py','hybrid_engine/distributions.py','hybrid_engine/intervals.py','hybrid_engine/observed_markets.py','hybrid_engine/integrated_possession.py','hybrid_engine/integrated_player.py','hybrid_engine/player_minutes.py','hybrid_engine/player_inputs.py','hybrid_engine/possession.py','hybrid_engine/boxes.py','projection_integrity.py')}})
_receipts=ContextVar('analysis_receipts',default=None)


def project_scores(history,home_id,away_id,*,simulate=True):
    """Original FAZ13 formula retained for historical replay compatibility."""
    series={}
    for side,tid in [('home',home_id),('away',away_id)]:
        games=[g for g in history if tid in (g['home_team_id'],g['away_team_id'])]
        games=sorted(games,key=lambda g:(g['start_ts_utc'],g['canonical_id']))[-10:]
        if len(games)<6:raise ValueError('INSUFFICIENT_VERIFIED_HISTORY')
        pf=[g['periods']['home' if g['home_team_id']==tid else 'away'][:4] for g in games]
        pa=[g['periods']['away' if g['home_team_id']==tid else 'home'][:4] for g in games]
        series[side]=dict(n_games=len(games),game_ids=[g['canonical_id'] for g in games],
            provider_game_ids=[g['provider_fixture_ids'] for g in games],
            points_for=mean(sum(p) for p in pf),points_against=mean(sum(p) for p in pa),
            points_for_std=pstdev(sum(p) for p in pf),
            quarters_for=[mean(p[q] for p in pf) for q in range(4)],
            quarters_against=[mean(p[q] for p in pa) for q in range(4)])
    h=(series['home']['points_for']+series['away']['points_against'])/2
    a=(series['away']['points_for']+series['home']['points_against'])/2
    quarters={s:[(series[s]['quarters_for'][q]+series['away' if s=='home' else 'home']['quarters_against'][q])/2
        for q in range(4)] for s in ('home','away')}
    halves={s:[sum(quarters[s][:2]),sum(quarters[s][2:])] for s in ('home','away')}
    simulation=None
    if simulate and min(series[s]['points_for_std'] for s in series)>0:
        simulation=asdict(PrematchMonteCarloEngine().simulate(PrematchSimulationInput(
            home_mean=h,away_mean=a,home_std=series['home']['points_for_std'],away_std=series['away']['points_for_std'],
            score_correlation=0.0,shared_pace_std=0.0,simulations=10000,seed=20261108)))
    return dict(home=h,away=a,total=h+a,margin=h-a,home_handicap=-h+a,quarters=quarters,halves=halves,
        simulation=simulation,home_win_probability=None if simulation is None else simulation['home_regulation_win_probability']),series


def compare_observed_quotes(quotes, target, forecast, cutoff):
    """Use only this fixture's observed quotes. Unknown settlement is conditional."""
    result=[];seen=set()
    for wrapped in quotes:
        p=wrapped['payload']
        if digest(p)!=wrapped['sha256'] or wrapped['sha256'] in seen:
            continue
        seen.add(wrapped['sha256'])
        if (p.get('fixture_id')!=target['fixture_id'] or p.get('league')!=target['league']
            or p.get('season')!=target['season'] or p.get('fixture_start_utc')!=target['fixture_start_utc']
            or p.get('home_team_id')!=target['home_team_id'] or p.get('away_team_id')!=target['away_team_id']
            or not 0<p['observed_at_utc']<=p['ingested_at_utc']<=cutoff<target['fixture_start_utc']):
            continue
        kind=p['market']; line=float(p['line'])
        if kind not in ('TOTAL','HOME_HANDICAP') or not math.isfinite(line):
            continue
        # Home + L covers iff home minus away > -L.
        model_kind='MARGIN' if kind=='HOME_HANDICAP' else kind
        threshold=-line if kind=='HOME_HANDICAP' else line
        raw=forecast.market(model_kind,threshold)
        h,a=map(float,forecast.scores)
        value=a-h if kind=='HOME_HANDICAP' else h+a
        # Positive edge in score units favors home cover or over respectively.
        delta=h-a+line if kind=='HOME_HANDICAP' else value-line
        result.append(dict(market=kind,line=line,model=value,delta=delta,
            probabilities=raw,bookmaker=p['bookmaker'],quote_sha256=wrapped['sha256'],
            observed_at_utc=p['observed_at_utc'],settlement_scope=p.get('settlement_scope','UNKNOWN'),
            probability_scope='REGULATION_ONLY',
            direction=('HOME_COVER' if raw['over']>raw['under'] else 'AWAY_COVER') if kind=='HOME_HANDICAP' and raw['over']!=raw['under'] else
                ('OVER' if raw['over']>raw['under'] else 'UNDER') if kind=='TOTAL' and raw['over']!=raw['under'] else 'EQUAL',
            conditional_only=p.get('settlement_scope')!='REGULATION_ONLY'))
    return sorted(result,key=lambda x:(x['bookmaker'],x['market'],x['observed_at_utc'],x['quote_sha256']))


def project_live_scores(history,home_id,away_id,catalogs,target,cutoff,quotes=(),box_receipts=(),player_directory=None):
    """One live score path: verified team posterior, then shared MC/RQMC.
    No external LLM, arbitrary tempo multiplier or unsigned player boost.
    """
    from historical_research import historical_rows
    from hybrid_engine.data import STRICT,Abstain,available_at,feature_cut
    from hybrid_engine.models import HierarchicalStrength
    from hybrid_engine.intervals import prediction_intervals
    from hybrid_engine.integrated_possession import paired_possession
    from hybrid_engine.boxes import normalize_box,url_for
    from projection_integrity import assert_projection
    import numpy as np

    # Reject later and target rows even on the point-only fallback path.
    history=[g for g in history if g['start_ts_utc']<cutoff and g['canonical_id']!=target['fixture_id']]
    baseline,series=project_scores(history,home_id,away_id,simulate=False)
    missing=['pace','injuries','lineups','rotation','player_impact','overtime','independent_period_dynamics']
    components=dict(baseline={k:baseline[k] for k in ('home','away','total')},
        team_model='FAZ13_POINT_FALLBACK',player_effect='NOT_APPLIED',tempo_effect='NOT_APPLIED')
    prediction=baseline
    try:
        cohort=historical_rows([(c,c['sha256']) for c in catalogs])
        # Collect only records actually received before this prediction, not future labels.
        cohort=[[row for row in versions if available_at(row,STRICT)<=cutoff and
            row['fixture_start_utc']<cutoff and row['fixture_id']!=target['fixture_id']]
            for versions in cohort]
        cohort=[versions for versions in cohort if versions]
        box_sources={r['source_url']:r for r in box_receipts if r.get('status')=='DOCUMENT_RECEIVED' and r.get('ingested_at_utc',cutoff+1)<=cutoff}
        accepted_boxes=0;rejected_boxes=0
        for versions in cohort:
            for row in versions:
                if not row.get('periods') or any(len(row['periods'][s])!=4 for s in ('home','away')):continue
                try:
                    receipt=box_sources.get(url_for(row))
                    if receipt is None:continue
                    row['box']=normalize_box(row,receipt);accepted_boxes+=1
                except (ValueError,KeyError,TypeError,AttributeError):rejected_boxes+=1
        components.update(box_rows_accepted=accepted_boxes,box_rows_rejected=rejected_boxes)
        cut=replace(feature_cut(cohort,target,mode=STRICT),cutoff_utc=cutoff)
        # Mathematical minimum, not an arbitrary live activation threshold.
        model=HierarchicalStrength(minimum_games=2).fit(list(cut.history),cutoff_utc=cutoff,mode=STRICT)
        mc=model.predict(cut,method='MC',bounded_workspace=True)
        qmc=model.predict(cut,method='RQMC_HALTON',bounded_workspace=True)
        components['hierarchical_reference']=qmc.summary()
        # Possession law is a distinct structural candidate; do not silently
        # replace the score model without chronological evidence of improvement.
        try:
            pace_mc,pace_qmc=paired_possession(cut)
            components['possession_candidate']=dict(prediction=pace_qmc.summary(),
                mc=pace_mc.summary(),intervals=prediction_intervals(pace_qmc),
                active_for_primary_score=False,
                status='COMPUTED_FROM_VERIFIED_BOXES_NOT_EMPIRICALLY_SELECTED')
            components['tempo_effect']='COMPUTED_IN_POSSESSION_CANDIDATE'
        except (Abstain,ValueError,KeyError,TypeError) as exc:
            components['possession_reason']=str(exc) if isinstance(exc,Abstain) else 'INVALID_POSSESSION_INPUT'
        if player_directory:
            try:
                from hybrid_engine.integrated_player import paired_player
                components['player_candidate']=paired_player(cut,cohort,Path(player_directory))
                components['player_effect']='COMPUTED_IN_PAIRED_CANDIDATE'
            except (Abstain,ValueError,KeyError,TypeError,OSError,np.linalg.LinAlgError) as exc:
                components['player_reason']=str(exc) if isinstance(exc,Abstain) else 'PLAYER_WITNESS_OR_FIT_UNAVAILABLE'
        else:components['player_reason']='PLAYER_INPUT_DIRECTORY_NOT_CONFIGURED'
        sm=qmc.summary(); mp=mc.probabilities(); qp=qmc.probabilities()
        bands=prediction_intervals(qmc)
        mc_bands=prediction_intervals(mc)
        h,a=sm['home'],sm['away']
        prediction=dict(home=h,away=a,total=h+a,margin=h-a,home_handicap=a-h,
            quarters={side:[q[i] for q in sm['quarters']] for i,side in enumerate(('home','away'))},
            halves={side:[q[i] for q in sm['halves']] for i,side in enumerate(('home','away'))},
            simulation=dict(simulations=len(mc.samples),seed=mc.metadata['seed'],
                home_regulation_win_probability=mp[0],regulation_tie_probability=mp[1],
                away_regulation_win_probability=mp[2],total_quantiles=mc_bands['markets']['TOTAL']),
            qmc=dict(simulations=len(qmc.samples),seed=qmc.metadata['seed'],
                home_regulation_win_probability=qp[0],regulation_tie_probability=qp[1],
                away_regulation_win_probability=qp[2]),
            home_win_probability=qp[0],intervals=bands)
        components.update(team_model=sm['model'],training_games=len(cut.history),
            training_scope='AVAILABLE_MATCH_HISTORY_NOT_NECESSARILY_FULL_LEAGUE',
            training_digest=model.training_digest,posterior_digest=model.artifact_digest,
            margin_sd=float(np.std(qmc.samples.sum(axis=1)[:,0]-qmc.samples.sum(axis=1)[:,1])),
            score_correlation=qmc.metadata['correlation_assumption'],
            mc_qmc_home_gap=abs(mp[0]-qp[0]))
        try:
            prediction['market']=compare_observed_quotes(quotes,target,qmc,cutoff)
        except (ValueError,KeyError,TypeError):
            missing.append('market_quote_invalid')
    except (Abstain,np.linalg.LinAlgError) as exc:
        components['fallback_reason']=str(exc)
        missing.append('posterior_distribution')
    if not prediction.get('market'):
        missing.append('market')
    prediction['components']=components
    prediction['missing_data']=sorted(set(missing))
    assert_projection(prediction)
    return prediction,series


class VerifiedAnalyzeService:
    def __init__(self,ledger,fetcher=fetch_document,*,release_sha='UNKNOWN',ledger_factory=None,configuration_error=None):
        self.ledger=ledger;self.transport=fetcher;self.release_sha=release_sha;self.cache={}
        self.ledger_factory=ledger_factory
        self.configuration_error=configuration_error
        self.cache_sizes={}
        self.identity=UniversalAnalyzeService(fetcher=self.fetch)

    def fetch(self,provider,url):
        now=int(time.time())
        for key,value in list(self.cache.items()):
            if not 0<=now-value['observed_at_utc']<240:
                self.cache.pop(key,None);self.cache_sizes.pop(key,None)
        cached=self.cache.get((provider,url))
        if cached and 0<=now-cached['observed_at_utc']<240:r=deepcopy(cached)
        else:
            r=self.transport(provider,url)
            if r.get('status')=='DOCUMENT_RECEIVED':
                size=len(json.dumps(r['document']).encode())
                while self.cache and (len(self.cache)>=32 or sum(self.cache_sizes.values())+size>16*1024*1024):
                    oldest=min(self.cache,key=lambda k:self.cache[k]['observed_at_utc'])
                    self.cache.pop(oldest);self.cache_sizes.pop(oldest,None)
                if size<=16*1024*1024:
                    self.cache[(provider,url)]=deepcopy(r);self.cache_sizes[(provider,url)]=size
        receipts=_receipts.get()
        if receipts is not None and r.get('status')=='DOCUMENT_RECEIVED':receipts.append({k:v for k,v in r.items() if k!='document'})
        return r

    async def list_nba_games(self,day):
        from nba_command import parse_espn_scoreboard,utc_dates_for_turkey_day
        games={}
        for date in utc_dates_for_turkey_day(day):
            u='https://site.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard?dates='+date.replace('-','')+'&limit=1000'
            r=await asyncio.to_thread(checked_fetch,self.fetch,'ESPN',u)
            statuses={e['id']:e.get('status',{}).get('type',{}) for e in r['document']['events']}
            for g in parse_espn_scoreboard(r['document'],day):
                status=statuses[g['id']]
                g['status']=('Tamamlandı' if status.get('completed') is True else 'Canlı' if status.get('state')=='in' else
                    'Başlamadı' if status.get('name')=='STATUS_SCHEDULED' else 'Ertelendi / durum doğrulanmalı')
                games[g['id']]=g
        return sorted(games.values(),key=lambda g:g['start'])

    async def analyze(self,league,day,home,away):
        token=_receipts.set([])
        try:
            if self.configuration_error:return dict(status='ABSTAIN',html=html.escape(self.configuration_error))
            if resolve_league(league).code not in ('NBA','EUROLEAGUE','EUROCUP'):
                return dict(status='ABSTAIN',html='Bu lig için doğrulanmış analiz motoru henüz bağlı değil. LEAGUE_MODEL_NOT_CONFIGURED')
            report=await self.identity.preflight(league,day,home,away)
            ready=(report['status']=='VERIFIED_NBA_FIXTURE' or report.get('reason')=='VERIFIED_PACE_AND_PROSPECTIVE_MODEL_ARCHIVE_NOT_CONFIGURED')
            if not ready:return dict(status='ABSTAIN',html=html.escape(render_preflight(report)),preflight=report)
            if self.ledger is None and self.ledger_factory is not None:self.ledger=await asyncio.to_thread(self.ledger_factory)
            if self.ledger is None:return dict(status='ABSTAIN',html='Kalıcı tahmin arşivi kullanılamıyor; tahmin kaydedilmedi. ARCHIVE_UNAVAILABLE')
            g=report['fixture'];code=report['league'];year=int(report['season_id'].split('/')[0])
            old=await asyncio.to_thread(self.ledger.get,code,g['canonical_id'],MODEL_DIGEST)
            if old:
                if int(time.time())>=g['start_ts_utc']:raise ValueError('TIPOFF_BEFORE_CACHED_RESPONSE')
                return dict(status='ANALYSIS_OK',snapshot=old,new_record=False,html=render_analysis(old))
            market_receipts=[deepcopy(v) for (provider,url),v in list(self.cache.items()) if provider=='ESPN' and '/scoreboard?' in url]
            catalogs=[];box_receipts={}
            def history_fetch(provider,url):
                receipt=self.fetch(provider,url)
                if receipt.get('status')=='DOCUMENT_RECEIVED' and '/summary?event=' in url:
                    box_receipts[url]=receipt
                return receipt
            def collect_catalog(b):
                self.ledger.reconcile(b,trusted_sha256=b['sha256']);catalogs.append(b)
            snapshot=await asyncio.to_thread(self.identity.participants.load,code,year)
            inputs=list(snapshot['payload']['source_pins'].values())
            if code=='NBA':
                games=[]
                for team in (report['home'],report['away']):
                    rows,pins=await asyncio.to_thread(nba_history,history_fetch,team['provider_id'],year,int(time.time()),
                        result_sink=collect_catalog)
                    games.extend(rows);inputs.extend(pins)
                unique={}
                for row in games:
                    cid=row['canonical_id']
                    if cid in unique and unique[cid]!=row:raise ValueError('CONFLICTING_TEAM_HISTORY_SOURCES')
                    unique[cid]=row
                games=list(unique.values())
            else:
                competition=resolve_league(code).competition_code
                url=f'https://api-live.euroleague.net/v2/competitions/{competition}/seasons/{competition}{year}/games'
                r=await asyncio.to_thread(checked_fetch,self.fetch,'EUROLEAGUE_LIVE',url)
                cat=archive_catalog(r['document'],provider='EUROLEAGUE_LIVE',season_start_year=year,
                    competition_code=competition,observed_at_utc=r['observed_at_utc'],ingested_at_utc=r['ingested_at_utc'])
                await asyncio.to_thread(self.ledger.reconcile,cat,trusted_sha256=cat['sha256'])
                catalogs.append(cat)
                games=[v for v in cat['payload']['fixtures'] if v['completed'] and v['periods'] is not None and v['start_ts_utc']<int(time.time())]
            cutoff=int(time.time())
            target=dict(league=g['league'],season=report['season_id'],fixture_id=g['canonical_id'],
                fixture_start_utc=g['start_ts_utc'],home_team_id=g['home_team_id'],away_team_id=g['away_team_id'])
            quotes=[]
            if code=='NBA':
                from hybrid_engine.observed_markets import observe_espn
                for receipt in market_receipts:
                    try: quotes.extend(observe_espn(receipt,now_utc=cutoff)['quotes'])
                    except (ValueError,KeyError,TypeError): continue
            prediction,series=await asyncio.to_thread(project_live_scores,games,report['home']['provider_id'],
                report['away']['provider_id'],catalogs,target,cutoff,quotes,list(box_receipts.values()),os.getenv('ZEYNAL_PLAYER_INPUT_DIR'))
            # Fresh authoritative fixture recheck before the short SQLite transaction.
            for key in list(self.cache):
                if '/scoreboard?' in key[1] or key[1].endswith('/games'):
                    self.cache.pop(key,None);self.cache_sizes.pop(key,None)
            checked=await self.identity.preflight(code,day,home,away)
            if checked.get('fixture')!=g or checked.get('reason') not in (None,'VERIFIED_PACE_AND_PROSPECTIVE_MODEL_ARCHIVE_NOT_CONFIGURED'):
                raise ValueError('FIXTURE_CHANGED_DURING_ANALYSIS')
            inputs.extend(_receipts.get())
            pins=sorted({digest(p):p for p in inputs}.values(),key=digest)
            for pin in pins:require_fresh_source(pin)
            payload=dict(record_type='LIVE_PREMATCH_PREDICTION',evaluation_class='LIVE_RECORDED',actual=None,
                league=code,season=report['season_id'],fixture_id=g['canonical_id'],provider_fixture_ids=g['provider_fixture_ids'],
                fixture_start_utc=g['start_ts_utc'],home=report['home'],away=report['away'],scope='REGULATION_ONLY',
                record_deadline_utc=g['start_ts_utc'],
                model_version=MODEL_VERSION,model_digest=MODEL_DIGEST,release_sha=self.release_sha,
                runtime_python=platform.python_version(),
                prediction=prediction,history=series,input_clocks=pins,source_digest=digest(pins),provider=report['provider'],
                missing_data=prediction['missing_data'],calibration_status='NOT_CALIBRATED')
            saved,created=await asyncio.to_thread(self.ledger.commit,payload)
            return dict(status='ANALYSIS_OK',snapshot=saved,new_record=created,html=render_analysis(saved))
        except (ValueError,KeyError,TypeError,OSError) as exc:
            return dict(status='ABSTAIN',html='Analiz kaydedilmedi: '+html.escape(str(exc) if isinstance(exc,ValueError) else 'SOURCE_OR_ARCHIVE_ERROR'))
        except sqlite3.Error:
            return dict(status='ABSTAIN',html='Analiz kaydedilmedi: ARCHIVE_LOCKED_OR_UNAVAILABLE')
        finally:_receipts.reset(token)


def render_analysis(p):
    esc=html.escape;x=p['prediction'];h=esc(p['home']['official_name']);a=esc(p['away']['official_name'])
    start=datetime.fromtimestamp(p['fixture_start_utc'],IST);created=datetime.fromtimestamp(p['created_at_utc'],IST)
    lines=[f"<b>🏀 {esc(p['league'])} | MAÇ ÖNCESİ ANALİZ</b>",f'{h} – {a}',
        f"Başlangıç: {start:%d.%m.%Y %H:%M} TSİ | Normal süre: {'48' if p['league']=='NBA' else '40'} dk",
        f"<b>Skor: {x['home']:.2f} – {x['away']:.2f} | Toplam: {x['total']:.2f}</b>",
        f"Ev sahibi farkı: {x['margin']:+.2f} | Model handikabı (ev): {x['home_handicap']:+.2f}",
        f"1H: {x['halves']['home'][0]:.2f} – {x['halves']['away'][0]:.2f}",
        f"2H: {x['halves']['home'][1]:.2f} – {x['halves']['away'][1]:.2f}"]
    lines.extend(f"{q+1}Q: {x['quarters']['home'][q]:.2f} – {x['quarters']['away'][q]:.2f}" for q in range(4))
    sim=x.get('simulation')
    if sim:
        lines.extend([f"Monte Carlo: {sim['simulations']:,} senaryo | seed {sim['seed']}",
            f"Normal süre: Ev %{100*sim['home_regulation_win_probability']:.1f} | Dep %{100*sim['away_regulation_win_probability']:.1f} | Eşitlik %{100*sim['regulation_tie_probability']:.1f}",
            f"Toplam P05–P95: {sim['total_quantiles']['p05']:.1f}–{sim['total_quantiles']['p95']:.1f}"])
    else:lines.append('Olasılık dağılımı hesaplanamadı; nokta tahmini gösteriliyor.')
    qmc=x.get('qmc')
    if qmc:
        lines.append(f"RQMC: {qmc['simulations']:,} senaryo | Ev %{100*qmc['home_regulation_win_probability']:.1f} | Dep %{100*qmc['away_regulation_win_probability']:.1f} | Eşitlik %{100*qmc['regulation_tie_probability']:.1f}")
    c=x.get('components') or {}
    if c:lines.append(f"Aktif skor modeli: {esc(c['team_model'])} | Eğitim maçı: {c.get('training_games',0)} | Fark SS: {c.get('margin_sd',0):.2f}")
    pace=c.get('possession_candidate')
    if pace:
        pscore=pace['prediction'];meta=pscore['metadata']
        lines.append(f"Tempo/verimlilik modeli (aday): {pscore['home']:.2f} – {pscore['away']:.2f} | toplam {pscore['total']:.2f} | tahmini pozisyon {meta['pace_mean']:.2f} | {meta['box_games']} box")
        lines.append('Ana skora uygulanmadı; geçmiş sonuçlarla model seçimi doğrulanmadı.')
    player=c.get('player_candidate')
    if player:
        pscore=player['prediction'];delta=player['player_delta']
        lines.append(f"Oyuncu/rotasyon modeli (aday): {pscore['home']:.2f} – {pscore['away']:.2f} | aynı eğitim kümesine göre fark {delta['home']:+.2f} / {delta['away']:+.2f}")
        lines.append('Ana skora uygulanmadı; dakika paketi tahmindir, kadro teyidi değildir.')
    quotes=x.get('market') or []
    for quote in quotes[:6]:
        probs=quote['probabilities'];scope='normal süre koşullu' if quote['conditional_only'] else 'normal süre'
        lines.append(f"{esc(quote['bookmaker'])} {quote['market']}: barem {quote['line']:+.1f} | model {quote['model']:+.1f} | {quote['direction']} %{100*max(probs['over'],probs['under']):.1f} ({scope})")
    if len(quotes)>6:lines.append(f'{len(quotes)-6} ek barem arşivde kayıtlı.')
    if not quotes:lines.append('Hedef maça ait gözlemlenmiş barem yok.')
    lines.extend([f"Geçmiş maç: Ev {p['history']['home']['n_games']} | Dep {p['history']['away']['n_games']}",
        f"Kaynak: {esc(p['provider'])} | Tempo, kadro ve diğer ana model eksikleri: {esc(', '.join(p.get('missing_data') or []))}",
        'Olasılıklar kalibre edilmedi; normal süre. Piyasa kapsamı bilinmiyorsa koşullu karşılaştırmadır.',
        f"Kayıt: {created:%d.%m.%Y %H:%M:%S} TSİ | LIVE_PREMATCH_PREDICTION",
        f"Model: {esc(p['model_version'])} | SHA {p['model_digest'][:12]}",
        f"Kaynak SHA: {p['source_digest'][:12]} | Kayıt SHA: {digest(p)[:12]}"])
    return '\n'.join(lines)


def production_service():
    path=os.getenv('PREDICTION_LEDGER_DB','/data/prediction_ledger.sqlite')
    p=Path(path).absolute()
    sha=os.getenv('ZEYNAL_RELEASE_SHA','UNKNOWN')
    if re.fullmatch('[0-9a-f]{40}',sha) is None:
        return VerifiedAnalyzeService(None,release_sha=sha,configuration_error='RELEASE_SHA_NOT_CONFIGURED')
    def existing_ledger():
        if os.path.ismount('/data') and Path('/data') in p.parents and p.resolve()==p and p.is_file():
            return LiveAnalysisLedger(p,require_legacy=True)
        return None
    # /nba and startup stay available during a transient database lock; analysis
    # retries this factory and still refuses to send an unarchived prediction.
    return VerifiedAnalyzeService(None,release_sha=sha,ledger_factory=existing_ledger)
