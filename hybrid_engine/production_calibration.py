"""P3: immutable-ledger error review and guarded raw-period bias correction."""
import asyncio
from collections import defaultdict
import time

import numpy as np
from hybrid_engine.time_policy import PREMATCH_MINIMUM_LEAD_SECONDS as LEAD

LEAGUES=('NBA','EUROLEAGUE','EUROCUP')
MIN_PAIRED=3  # operational regression safeguard, not statistical calibration


def first_rows(rows, cutoff):
    groups=defaultdict(list)
    for r in rows:
        key=tuple(r.get(k) for k in ('league','season','model_version','model_digest','fixture_id'))
        b=r.get('first_archived_at_utc');s=r.get('fixture_start_utc')
        if all(isinstance(k,str) and k for k in key) and type(b) is int and type(s) is int and 0<b<=cutoff and b<s:
            groups[key].append(r)
    selected=[]
    for group in groups.values():
        b=min(r['first_archived_at_utc'] for r in group)
        earliest=[r for r in group if r['first_archived_at_utc']==b]
        if len(earliest)!=1:continue
        r=earliest[0];g=r.get('prediction_generated_at_utc');s=r['fixture_start_utc'];l=r.get('label_available_utc')
        if r.get('eligible_for_live_performance',True) is not True or any(type(x) is not int for x in (g,l)) or not 0<g<=b<s-LEAD<s<l<cutoff:continue
        if r.get('actual') is not None:selected.append(r)
    return selected


def error_stats(errors):
    a=np.asarray(errors,dtype=float)
    if not a.size:return None
    return dict(mae=float(np.abs(a).mean()),rmse=float(np.sqrt(np.square(a).mean())),bias=float(a.mean()))


def score_stats(errors):
    a=np.asarray(errors,dtype=float)
    return dict(team=error_stats(a.sum(axis=1)),total=error_stats(a.sum(axis=(1,2))),quarters=error_stats(a)) if len(a) else None


def bias_review(rows,target,cutoff,model_digest):
    rows=[r for r in rows if r.get('league')==target['league'] and r.get('season')==target['season'] and r.get('model_digest')==model_digest and r.get('fixture_id')!=target['fixture_id']]
    clean=[]
    for r in first_rows(rows,cutoff):
        try:
            p=np.asarray(r['uncorrected_quarters'],dtype=float)
            raw=r['actual_periods'];a=np.asarray([raw[s][:4] for s in ('home','away')],dtype=float).T
            if p.shape!=(4,2) or a.shape!=(4,2) or not np.isfinite(p).all() or not np.isfinite(a).all() or min(p.min(),a.min())<0 or not np.array_equal(a.sum(axis=0),r['actual']):continue
            clean.append((r,p,a))
        except (KeyError,TypeError,ValueError):continue
    # Never pool two strategy versions even if an erroneous digest is reused.
    if len({r['model_version'] for r,_,_ in clean})>1:clean=[]
    raw_errors=[];adjusted_errors=[];shape_errors=[]
    def zero_sum(shift):
        # Preserve each team's regulation total, not merely the combined total.
        return shift-shift.mean(axis=0,keepdims=True)
    for r,p,a in clean:
        prior=[pp-aa for h,pp,aa in clean if h['label_available_utc']<r['prediction_generated_at_utc']]
        if not prior:continue
        shift=-np.sum(prior,axis=0)/(len(prior)+4.)
        corrected=p+shift
        shaped=p+zero_sum(shift)
        if np.any(corrected<0):corrected=p
        if np.any(shaped<0):shaped=p
        raw_errors.append(p-a);adjusted_errors.append(corrected-a);shape_errors.append(shaped-a)
    raw,adj,shape=map(score_stats,(raw_errors,adjusted_errors,shape_errors))
    n=len(clean);paired=len(raw_errors)
    candidate=-np.sum([p-a for _,p,a in clean],axis=0)/(n+4.) if n else np.zeros((4,2))
    passed=bool(paired>=MIN_PAIRED and all(adj[k][m]<=raw[k][m]+1e-9 for k in ('team','total','quarters') for m in ('mae','rmse')) and adj['total']['mae']<raw['total']['mae']-1e-9 and adj['team']['mae']<raw['team']['mae']-1e-9)
    shape_candidate=zero_sum(candidate)
    # Independently validate period allocation. Full-game accuracy must stay
    # unchanged; it need not improve when the correction only redistributes.
    shape_passed=bool(paired>=MIN_PAIRED
        and shape['quarters']['mae']<raw['quarters']['mae']-1e-9
        and shape['quarters']['rmse']<raw['quarters']['rmse']-1e-9
        and all(abs(shape[k][m]-raw[k][m])<=1e-9 for k in ('team','total') for m in ('mae','rmse','bias')))
    # Avoid double correction: choose full correction if admitted, else shape only.
    mode='FULL_BIAS' if passed else 'PERIOD_SHAPE_ONLY' if shape_passed else 'NONE'
    status='BIAS_GUARD_PASSED_UNCALIBRATED' if passed else 'PERIOD_SHAPE_GUARD_PASSED_UNCALIBRATED' if shape_passed else 'BIAS_HELD_SHADOW_ONLY'
    selected=candidate if passed else shape_candidate if shape_passed else np.zeros((4,2))
    info=dict(status=status,n=n,weight=n/(n+4.),paired=paired,minimum_paired=MIN_PAIRED,baseline=raw,candidate=adj,candidate_shift=candidate.tolist(),applied=False,guard_passed=passed or shape_passed,
        correction_mode=mode,full_bias_guard_passed=passed,period_shape_guard_passed=shape_passed,
        period_shape_candidate=shape,period_shape_shift=shape_candidate.tolist(),selected_shift=selected.tolist(),
        automatic_model_promotion=False,probability_calibrated=False)
    return selected,info


def review(report,now):
    from hybrid_engine.first_forecast_walkforward import review as census
    from hybrid_engine.causal_probability_trial import trial,frozen_review
    from hybrid_engine.live_metrics import metrics
    first=census(report,asof_utc=now)
    groups=defaultdict(list)
    for r in first_rows(report['forecasts'],now):
        groups[tuple(r[k] for k in ('league','season','model_version','model_digest'))].append(r)
    output=[]
    for (league,season,version,model),rows in sorted(groups.items()):
        _,bias=bias_review(rows,dict(league=league,season=season,fixture_id=None),now,model)
        d=metrics(rows);p=trial(rows)
        output.append(dict(league=league,season=season,model_version=version,model_digest=model,n=len(rows),team=d['team_scores'],total=d['total'],periods=d['period_totals'],halves=d['half_totals'],winner=d.get('winner'),bias=bias,probability_trial=p,frozen_probability_review=frozen_review(rows,now)))
    return dict(status='P3_REVIEW_OK',asof_utc=now,first_forecasts=first['first_forecasts'],verified_finals=first['matched_verified_finals'],pending=first['pending'],historical=first['league_season_descriptives'],cohorts=output,confidence_index=None,automatic_model_promotion=False)


def collect(reader):
    now=int(time.time());result={}
    for league in LEAGUES:
        try:
            from hybrid_engine.runtime_reports import RuntimeLedgerReports
            report=(RuntimeLedgerReports(reader.path).read(league,None,include_probability=True)
                    if getattr(reader,'path',None) is not None else reader.read(league,None))
            result[league]=review(report,now) if report.get('status')=='VERIFIED_LIVE_REPORT' else dict(status='ARCHIVE_UNAVAILABLE')
        except Exception as exc:result[league]=dict(status='REVIEW_UNAVAILABLE',error_type=type(exc).__name__)
    return dict(observed_at_utc=now,leagues=result)


def collect_with_history(reader, archives=()):
    """Measure old verified forecasts alongside current ones, never transfer
    old coefficients or count a duplicated fixture as independent evidence."""
    from pathlib import Path
    from hybrid_engine.runtime_reports import RuntimeLedgerReports
    result=collect(reader);history=[]
    seen=set()
    if getattr(reader,'path',None) is not None:seen.add(Path(reader.path).resolve())
    for path in archives:
        p=Path(path)
        if not p.is_absolute() or p.resolve()!=p or p in seen:continue
        seen.add(p)
        if not p.is_file():
            history.append(dict(status='HISTORICAL_ARCHIVE_NOT_FOUND'));continue
        entry=collect(RuntimeLedgerReports(p))
        history.append(dict(status='HISTORICAL_ARCHIVE_READ_ONLY',leagues=entry['leagues']))
    result['historical_archives']=history
    return result


def render(result):
    from telegram_delivery import tsi
    lines=['ZEYNAL | P3 HATA VE KALİBRASYON DENETİMİ',tsi(result['observed_at_utc']),'Normal süre · İlk arşiv korunur · Güven endeksi kalibre edilmedi.']
    for league,r in result['leagues'].items():
        lines.append(f"{league} | {r['status']}")
        if r['status']!='P3_REVIEW_OK':continue
        lines.append(f"İlk tahmin {r['first_forecasts']} | Sonuç {r['verified_finals']} | Bekleyen {r['pending']}")
        for h in r['historical']:
            m=h['metrics'];lines.append(f"{h['season']} ilk tahmin: n={m['n']} | Takım MAE {m['team_mae']:.2f} | Toplam MAE/RMSE {m['total_mae']:.2f}/{m['total_rmse']:.2f}")
        for g in r['cohorts']:
            b=g['bias'];w=g['winner'];lines.append(f"{g['model_version']} {g['model_digest'][:12]} | n={g['n']} | {b['status']} | eşleşmiş deney {b['paired']}")
            lines.append(f"Takım MAE/RMSE {g['team']['mae']:.2f}/{g['team']['rmse']:.2f} | Toplam MAE/RMSE {g['total']['mae']:.2f}/{g['total']['rmse']:.2f}")
            if b['baseline']:
                lines.append(f"Ham → aday toplam MAE {b['baseline']['total']['mae']:.2f} → {b['candidate']['total']['mae']:.2f} (geriye dönük)")
                shape=b['period_shape_candidate']
                lines.append(f"Çeyrek dağılımı MAE {b['baseline']['quarters']['mae']:.2f} → {shape['quarters']['mae']:.2f} | Toplam korunur | Mod {b['correction_mode']}")
            if w:lines.append(f"3 sınıf Brier {w['brier']:.4f} | Log loss {w['log_loss']:.4f} | n={w['n']}")
            for p in g['probability_trial']['cohorts']:lines.append(f"Sıcaklık deneyi Brier {p['baseline_brier']:.4f} → {p['candidate_brier']:.4f} | önceki etiketli n={p['with_prior']}")
            frozen=g.get('frozen_probability_review') or {}
            if frozen.get('n'):
                lines.append(f"Dondurulmuş aday n={frozen['n']} | Brier {frozen['baseline_brier']:.4f} → {frozen['candidate_brier']:.4f} | Log loss {frozen['baseline_log_loss']:.4f} → {frozen['candidate_log_loss']:.4f}")
            lines.append('Periyot toplam MAE: '+' | '.join(f"{k} {v['mae']:.2f}" for k,v in {**g['periods'],**g['halves']}.items()))
    for i,archive in enumerate(result.get('historical_archives',[]),1):
        lines.append(f"Geçmiş arşiv {i}: {archive['status']} (ayrı model kohortları)")
        for league,r in archive.get('leagues',{}).items():
            if r['status']!='P3_REVIEW_OK':
                lines.append(f"{league}: {r['status']}");continue
            lines.append(f"{league} | İlk {r['first_forecasts']} | Sonuç {r['verified_finals']}")
            for h in r['historical']:
                m=h['metrics']
                if m['n']:lines.append(f"{h['season']} | n={m['n']} | Takım MAE {m['team_mae']:.2f} | Toplam MAE {m['total_mae']:.2f}")
    lines.append('100 maç şartı yok. Olasılık adayı üretime alınmaz; piyasa kalibrasyonu değildir.')
    return '\n'.join(lines)


def european_player_review(reader,now):
    """Only pre-recorded candidates compared with identical native finals."""
    from hybrid_engine.runtime_reports import RuntimeLedgerReports
    from core.team_identity import digest
    out=[]
    if getattr(reader,'path',None) is None:return out
    for league in ('EUROLEAGUE','EUROCUP'):
        report=RuntimeLedgerReports(reader.path).read(league,summarize=False,include_shadow=True)
        if report.get('status')!='VERIFIED_LIVE_REPORT':continue
        groups=defaultdict(list)
        for row in first_rows(report['forecasts'],now):
            sh=row.get('europe_player_shadow') or {}
            try:
                a=np.asarray(row['actual'],dtype=float)
                recorded=np.asarray(row['prediction'],dtype=float)
                recorded_q=np.asarray(row['predicted_quarters'],dtype=float)
                if sh.get('active_for_primary_score') is True and sh.get('paired_same_seed') is True:
                    q=sh['selected_score'];control=sh['control_score']
                    p=np.asarray([control['home'],control['away']],dtype=float)
                    s=np.asarray([q['home'],q['away']],dtype=float)
                    pq=np.asarray([sh['control_quarters'][k] for k in ('home','away')],dtype=float).T
                    sq=np.asarray([sh['selected_quarters'][k] for k in ('home','away')],dtype=float).T
                    if not np.allclose(recorded,s,rtol=0,atol=1e-6) or not np.allclose(recorded_q,sq,rtol=0,atol=1e-6):continue
                    if abs(control['total']-p.sum())>1e-6:continue
                elif sh.get('primary_unchanged') is True and sh.get('active_for_primary_score') is False:
                    q=sh['shadow_score'];p=recorded;s=np.asarray([q['home'],q['away']],dtype=float)
                    if not np.allclose([sh['primary_score'][k] for k in ('home','away')],p,rtol=0,atol=1e-6):continue
                    sq=np.asarray([sh['shadow_quarters'][k] for k in ('home','away')],dtype=float).T
                    pq=recorded_q
                else:continue
                if not np.isfinite(np.r_[p,s,a]).all() or np.any(s<0) or np.any(p<0) or abs(q['total']-s.sum())>1e-6:continue
                aq=np.asarray([row['actual_periods'][k][:4] for k in ('home','away')],dtype=float).T
                if any(x.shape!=(4,2) or not np.isfinite(x).all() for x in (sq,pq,aq)):continue
                if np.any(sq<0) or np.any(pq<0) or not np.allclose(pq.sum(axis=0),p,atol=1e-6) or not np.allclose(sq.sum(axis=0),s,atol=1e-6) or not np.array_equal(aq.sum(axis=0),a):continue
                groups[(row['season'],row['model_digest'])].append((row,p-a,s-a,pq-aq,sq-aq))
            except (ValueError,KeyError,TypeError):continue
        for (season,model),rows in sorted(groups.items()):
            b=np.asarray([x[1] for x in rows]);s=np.asarray([x[2] for x in rows])
            bp=np.asarray([x[3] for x in rows]);sp=np.asarray([x[4] for x in rows])
            out.append(dict(league=league,season=season,model_digest=model,n=len(rows),
                baseline=dict(team=error_stats(b),total=error_stats(b.sum(axis=1)),quarter=error_stats(bp.sum(axis=2))),
                candidate=dict(team=error_stats(s),total=error_stats(s.sum(axis=1)),quarter=error_stats(sp.sum(axis=2))),
                snapshot_pins_sha256=digest([x[0]['snapshot_sha256'] for x in rows]),automatic_promotion=False))
    return out


async def refresh(state):
    lock=state.setdefault('_p3_calibration_lock',asyncio.Lock())
    async with lock:
        cached=state.get('last_p3_calibration')
        if cached and 0<=int(time.time())-cached['observed_at_utc']<15:return cached
        result=await asyncio.to_thread(collect_with_history,state.get('ledger_reports'),state.get('calibration_archives',()))
        reader=state.get('ledger_reports')
        if getattr(reader,'path',None) is not None:
            try:
                from verified_analysis import MODEL_DIGEST
                from hybrid_engine.adaptive_learning import memory_review
                result['adaptive_memory']=await asyncio.to_thread(memory_review,reader,state.get('calibration_archives',()),result['observed_at_utc'],MODEL_DIGEST)
            except (ValueError,KeyError,TypeError,OSError,RuntimeError):
                result['adaptive_memory_unavailable']=True
        try:result['europe_player_review']=await asyncio.to_thread(european_player_review,reader,result['observed_at_utc'])
        except (ValueError,KeyError,TypeError,OSError,RuntimeError):result['europe_player_review_unavailable']=True
        state['last_p3_calibration']=result
        return result


async def run(app):
    while True:
        await refresh(app.bot_data)
        await asyncio.sleep(300)


async def command(update,context):
    from hybrid_engine.elite_render import split_blocks
    value=render(await refresh(context.application.bot_data))
    for part in split_blocks(value.splitlines(),limit=3200):
        await update.effective_message.reply_text(part,disable_web_page_preview=True)
