"""Causal error memory and conservative dynamic score correction.

The immutable ledger is the memory. No future outcomes, cross-league or
cross-season pooling, or probability calibration claims. Donors influence
period shape only and never count as current-model validation observations.
"""
from pathlib import Path
import sqlite3
import numpy as np
from core.team_identity import digest
from hybrid_engine.production_calibration import first_rows,error_stats

VERSION='CAUSAL_SCORE_MEMORY_V1'
V5='INTEGRATED_SCORE_BAYES_TEMPO_PLAYER_MC_RQMC_V5'
V1='ELITE_HYBRID_NBA_BAYES_QMC_RESEARCH_V1'
COMPATIBLE_RELEASES=frozenset((
    '41ac400c3d1df8e630c83ab803cb003d71587170',
    'f0e4ff5bcb8f11d2e97e687f9ae78eea67fadbb5',
    '72a5555787c641214fb5ecbf400e9262117ccb8e',
))
DONOR_RELEASES=frozenset((
    '6e845541778f56bdb186a3b9a9c55abf2df339df',
    '2fe1888e1e247576c0447db6985ed6e990c80c4b',
    '85c2c030cb290f1d553fd362afdbf557cd3dafc8',
    '8104eb8c0d976562302a96d321d05bacba50c972',
    '2186a4d96bf9ebe29e1822f28ee04d984d59ad55',
))
MIN_PAIRED=3
NAMES=('NONE','SHAPE_LOCAL','FULL_ROBUST','FULL_SHRUNK','SHAPE_TRANSFER')


def read_memory(path,archives,league,cutoff):
    from hybrid_engine.runtime_reports import RuntimeLedgerReports
    seen=set();rows=[]
    for i,raw in enumerate((path,*archives)):
        p=Path(raw)
        if not p.is_absolute() or p.resolve()!=p or p in seen:continue
        seen.add(p)
        try:
            report=RuntimeLedgerReports(p).read(league,archived_by=cutoff,settled_only=True,summarize=False,include_release=True)
            if report.get('status')!='VERIFIED_LIVE_REPORT':continue
            rows.extend(dict(r,memory_origin='PRIMARY' if i==0 else 'DONOR') for r in report['forecasts'])
        except (ValueError,KeyError,TypeError,OSError,sqlite3.Error,RuntimeError):continue
    return rows


def shape(a):
    return a-a.mean(axis=0,keepdims=True)


def clean_rows(rows,target,cutoff,model_digest):
    from core.league_identity import resolve_league
    league=resolve_league(target['league']).code
    def matches(r):
        try:return resolve_league(r['league']).code==league
        except (ValueError,KeyError,TypeError):return False
    # The native European catalog uses mixed case; the ledger uses codes.
    # Normalize only for matching, never change the immutable row.
    selected=first_rows([r for r in rows if matches(r)
        and r.get('season')==target['season'] and r.get('fixture_id')!=target.get('fixture_id')],cutoff)
    primary={};donors={};conflicts=set();truth={}
    for r in selected:
        fid=r['fixture_id'];is_primary=r.get('memory_origin','PRIMARY')=='PRIMARY'
        same=is_primary and r['model_version']==V5 and (r['model_digest']==model_digest or r.get('release_sha') in COMPATIBLE_RELEASES)
        donor=(r['model_version']==V1 or (r['model_version']==V5 and r.get('release_sha') in DONOR_RELEASES))
        if not (same or donor):continue
        try:
            raw=r.get('uncorrected_quarters')
            if raw is None and donor:raw=r.get('predicted_quarters')
            p=np.asarray(raw,dtype=float)
            a=np.asarray([r['actual_periods'][s][:4] for s in ('home','away')],dtype=float).T
            if p.shape!=(4,2) or a.shape!=(4,2) or not np.isfinite(p).all() or not np.isfinite(a).all() or min(p.min(),a.min())<0 or not np.array_equal(a.sum(axis=0),r['actual']):continue
            if fid in truth and not np.array_equal(truth[fid],a):conflicts.add(fid)
            truth[fid]=a
            pool=primary if same else donors
            key=(r['first_archived_at_utc'],r['snapshot_sha256'])
            if fid not in pool or key<pool[fid][0]:pool[fid]=(key,r,p,a)
        except (TypeError,ValueError,KeyError):continue
    for fid in set(primary)|conflicts:donors.pop(fid,None)
    for fid in conflicts:primary.pop(fid,None)
    def ordered(pool):
        return sorted((x[1:] for x in pool.values()),key=lambda x:(x[0]['prediction_generated_at_utc'],x[0]['fixture_id']))
    return ordered(primary),ordered(donors),len(conflicts)


def candidates(local,donor):
    zero=np.zeros((4,2));out={name:zero.copy() for name in NAMES}
    n=len(local)
    if n:
        e=np.asarray([p-a for _,p,a in local][-60:]);k=len(e)
        out['FULL_ROBUST']=-np.median(e,axis=0)*k/(k+8.)
        out['FULL_SHRUNK']=-np.clip(e,-18.,18.).mean(axis=0)*k/(k+12.)
        out['SHAPE_LOCAL']=shape(out['FULL_ROBUST'])
    if donor:
        e=np.asarray([shape(p-a) for _,p,a in donor][-120:])
        d=-np.median(e,axis=0)*len(e)/(len(e)+16.)
        out['SHAPE_TRANSFER']=shape((16*d+n*out['SHAPE_LOCAL'])/(16+n))
    for name in NAMES:
        x=out[name]
        if name.startswith('SHAPE'):
            peak=float(np.abs(x).max())
            if peak>4.:x=x*4./peak
        else:x=np.clip(x,-4.,4.)
        out[name]=x
    return out


def scores(errors):
    if not errors:return None
    e=np.asarray(errors)
    return dict(team=error_stats(e.sum(axis=1)),total=error_stats(e.sum(axis=(1,2))),
        quarters=error_stats(e),period_total=error_stats(e.sum(axis=2)),
        margin=error_stats(e.sum(axis=1)[:,0]-e.sum(axis=1)[:,1]))


def safe(base,alt):
    if base is None or alt is None:return False
    keys=('team','total','quarters','period_total','margin')
    return (all(alt[k][m]<=base[k][m]+1e-8 for k in keys for m in ('mae','rmse'))
        and any(alt[k]['mae']<base[k]['mae']-1e-8 for k in keys))


def choose(evaluated):
    if len(evaluated)<MIN_PAIRED:return 'NONE'
    b=scores([x[1]['NONE'] for x in evaluated])
    eligible=[]
    for name in NAMES[1:]:
        alt=scores([x[1][name] for x in evaluated])
        if safe(b,alt):eligible.append((alt['total']['mae']+alt['team']['mae']+alt['period_total']['mae']+alt['quarters']['mae'],name))
    return min(eligible)[1] if eligible else 'NONE'


def learn(rows,target,cutoff,model_digest):
    primary,donor,conflicts=clean_rows(rows,target,cutoff,model_digest)
    evaluated=[];decisions=[]
    for r,p,a in primary:
        g=r['prediction_generated_at_utc']
        local=[x for x in primary if x[0]['label_available_utc']<g]
        past_donor=[x for x in donor if x[0]['label_available_utc']<g]
        if not local and not past_donor:continue
        opts=candidates(local,past_donor)
        past=[x for x in evaluated if x[0]['label_available_utc']<g]
        pick=choose(past)
        errs={k:(p+x-a if np.all(p+x>=0) else p-a) for k,x in opts.items()}
        if pick!='NONE':
            decisions.append((pick,errs['NONE'],errs[pick]))
        evaluated.append((r,errs))
    chosen=choose(evaluated)
    chosen_decisions=[(b,a) for pick,b,a in decisions if pick==chosen]
    policy_count=len(chosen_decisions)
    raw=scores([b for b,a in chosen_decisions]);adjusted=scores([a for b,a in chosen_decisions])
    recent=chosen_decisions[-10:]
    recent_raw=scores([b for b,a in recent]);recent_adjusted=scores([a for b,a in recent])
    guard=bool(chosen!='NONE' and policy_count>=MIN_PAIRED and safe(raw,adjusted) and safe(recent_raw,recent_adjusted))
    options=candidates(primary,donor)
    shift=options[chosen] if guard else options['NONE']
    info=dict(status='ADAPTIVE_CAUSAL_GUARD_PASSED' if guard else 'ADAPTIVE_MEMORY_SHADOW_HOLD',
        n=len(primary),paired=policy_count,candidate_pairs=len(evaluated),donor_n=len(donor),conflicting_fixtures=conflicts,
        selected_policy=chosen,guard_passed=guard,applied=False,probability_calibrated=False,
        automatic_model_promotion=False,baseline=raw,candidate=adjusted,
        error_memory=scores([p-a for _,p,a in primary]),selected_shift=shift.tolist(),candidate_shift=options[chosen].tolist(),
        correction_mode=chosen if guard else 'NONE',
        evidence_sha256=digest(dict(version=VERSION,primary=[r['snapshot_sha256'] for r,_,_ in primary],
            donor=[r['snapshot_sha256'] for r,_,_ in donor],cutoff=cutoff)),
        compatible_predecessor_n=sum(r['model_digest']!=model_digest for r,_,_ in primary),
        exact_digest_n=sum(r['model_digest']==model_digest for r,_,_ in primary),
        transfer_shape_only=True,latest_label_utc=max((r['label_available_utc'] for r,_,_ in primary+donor),default=None),
        recent_baseline=recent_raw,recent_candidate=recent_adjusted)
    return shift,info



def memory_review(reader,archives,now,model_digest):
    """Refresh a read-only status for each league/season on the existing worker.
    Forecast fitting independently re-reads the ledger at its exact cutoff.
    """
    from hybrid_engine.production_calibration import LEAGUES
    path=getattr(reader,'path',None)
    if path is None:return []
    results=[]
    for league in LEAGUES:
        rows=read_memory(path,archives,league,now)
        for season in sorted({r['season'] for r in rows}):
            _,info=learn(rows,dict(league=league,season=season,fixture_id=None),now,model_digest)
            results.append(dict(info,league=league,season=season))
    return results
