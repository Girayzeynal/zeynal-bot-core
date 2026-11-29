"""Opt-in presentation of the verified NBA rotation receipt, not model promotion."""
import asyncio
import html
import logging
import math
import re
from pathlib import Path
import time

from core.team_identity import digest
from hybrid_engine.rotation_report import records
from hybrid_engine.time_policy import PREMATCH_MINIMUM_LEAD_SECONDS
from hybrid_engine.elite_render import split_blocks
from hybrid_engine.isolated_execution import optional_source_thread
from hybrid_engine.telegram_premium_ui import cache_report
from telegram_delivery import tsi

LABELS=(('1Q','1. çeyrek'),('2Q','2. çeyrek'),('3Q','3. çeyrek'),('4Q','4. çeyrek'),
        ('1H','İlk yarı'),('2H','İkinci yarı'),('FULL','Maç'))
READ_TIMEOUT_SECONDS=15

def lookup(root,ledger,snapshot,now):
    from hybrid_engine.fixture_rotation_input import SOURCE
    entries,_,_=records(root,ledger,now=now,selector=snapshot['fixture_id'],include_minute_updates=True)
    bound=[e for e in entries if e[4]['fixture_id']==snapshot['fixture_id']
        and e[4]['snapshot_sha256']==digest(snapshot)
        and e[3]['original_snapshot_sha256']==digest(snapshot)
        and e[3]['fixture_start_utc']==snapshot['fixture_start_utc']
        and now<e[3].get('rotation_valid_until_utc',snapshot['fixture_start_utc'])]
    return max(bound,key=lambda e:(e[3].get('rotation_source')==SOURCE,e[:3]),default=None)

def lookup_refresh(root,ledger,snapshot,raw,now):
    # Refresh replay needs every earlier settled raw receipt, not just the
    # requested fixture. Only consider an existing separately published file.
    if not any(Path(root).glob('refresh-score-*.json')):return None
    from hybrid_engine.rotation_refresh import review
    entries,_,_=records(root,ledger,now=now)
    result=review(root,entries,now)
    choices=[e for seq in result['entries'].values() for e in seq
        if e[4][2]==raw[2] and e[4][4]['fixture_id']==snapshot['fixture_id']
        and e[3]['original_snapshot_sha256']==digest(snapshot)]
    return max(choices,key=lambda e:e[:3]) if choices else None

def number(v):
    return f'{v:.2f}'.replace('.',',')

def replay_paths(root,receipt):
    """Read the exact immutable simulation, not an independently re-seeded model."""
    from hybrid_engine.rotation_periods import read
    from hybrid_engine.rotation_joint import SEED,SCENARIOS,draw_paths
    p=receipt[3];sim=p['simulation']
    pool=read(Path(root),'joint-pool-',p['residual_pool_sha256'])
    if sim['seed']!=SEED or sim['scenarios']!=SCENARIOS:
        raise ValueError('ROTATION_PRESENTATION_PATH_SCHEMA')
    _,paths,_,_=draw_paths(sim['point_quarters'],pool)
    if digest(paths.tolist())!=sim['scenario_sha256']:
        raise ValueError('ROTATION_PRESENTATION_PATH_PIN')
    return paths


def raw_frequency(paths,part,kind,boundary):
    if paths is None:return ''
    import numpy as np
    from hybrid_engine.rotation_joint import MARKETS
    score=paths[:,MARKETS[part],:].sum(axis=1)
    v=(score.sum(axis=1) if kind=='TOTAL' else score[:,0] if kind=='HOME'
       else score[:,1] if kind=='AWAY' else score[:,0]-score[:,1])
    a,b,c=[100*float(np.mean(x)) for x in (v<boundary,v==boundary,v>boundary)]
    left,right=('DEP','EV') if kind in ('HOME_HANDICAP','WINNER') else ('ALT','ÜST')
    return f'Ham normal süre simülasyonu: {left} %{number(a)} · Eşit %{number(b)} · {right} %{number(c)}'


def replay_full_with_overtime(receipt,snapshot,paths):
    """Reuse the archived OT attachment, never invent a second set of scores."""
    if paths is None or not receipt[3].get('overtime_research'):return None
    from hybrid_engine.overtime_market_input import replay
    ot=replay(receipt[3]['overtime_research'],snapshot,paths,regulation_issued_utc=receipt[0])
    return paths.sum(axis=1)+ot


def score_frequency(scores,kind,boundary):
    if scores is None:return ''
    import numpy as np
    values=(scores.sum(axis=1) if kind=='TOTAL' else scores[:,0] if kind=='HOME'
            else scores[:,1] if kind=='AWAY' else scores[:,0]-scores[:,1])
    a,b,c=[100*float(np.mean(x)) for x in (values<boundary,values==boundary,values>boundary)]
    left,right=('DEP','EV') if kind=='WINNER' else ('ALT','ÜST')
    return f'Ham uzatma dahil simülasyon: {left} %{number(a)} · Eşit %{number(b)} · {right} %{number(c)}'


def iddaa_summary(snapshot,receipt,observation,now,paths=None,full_scores=None):
    """Display the same rotation's point comparison, never a betting probability."""
    if not isinstance(observation,dict) or observation.get('platform')!='İddaa':
        return None
    stamp=observation.get('observed_at_utc')
    tip=snapshot['fixture_start_utc']
    if (observation.get('league')!='NBA' or observation.get('fixture_id')!=snapshot['fixture_id']
        or type(stamp) is not int or not 0<=now-stamp<60
        or now>=tip-PREMATCH_MINIMUM_LEAD_SECONDS):
        return None
    from hybrid_engine.iddaa_bulletin import matching
    events=observation.get('events')
    if not isinstance(events,list) or len(events)!=1:return None
    event=events[0]
    if not matching(dict(d=event['start'],hn=event['home'],an=event['away']),
                    dict(snapshot,league='NBA')):return None
    markets=receipt[3]['simulation']['markets']
    parts=['📈 <b>MODEL / İDDAA BAREMİ</b>',
           'İddaa · Son okuma '+tsi(stamp)+' · Yayın saati bilinmiyor.']
    for key,label in (('1H','İlk yarı'),('FULL_OT','Maç toplamı')):
        quotes=[q for q in event['quotes'] if q.get('period')==key]
        if len(quotes)!=1:continue
        line=quotes[0]['line']
        if type(line) not in (int,float) or not math.isfinite(line) or not 0<line<1000:continue
        if key=='FULL_OT':
            if full_scores is None:
                parts.append(f'{label}: {number(line)} (uzatma dahil) · Model normal süre; yön hesaplanmadı.')
            else:
                mean=float(full_scores.sum(axis=1).mean())
                gap=mean-line
                side='ÜST' if gap>0 else 'ALT' if gap<0 else 'EŞİT'
                parts.append(f'{label} (uzatma dahil): Model {number(mean)} | Barem {number(line)}')
                parts.append(f'Sayısal model yönü: {side} · Fark {number(gap)} sayı')
                parts.append(score_frequency(full_scores,'TOTAL',line))
        else:
            mean=markets['1H']['total']['mean']
            if type(mean) not in (int,float) or not math.isfinite(mean):continue
            gap=mean-line
            side='ÜST' if gap>0 else 'ALT' if gap<0 else 'EŞİT'
            parts.append(f'{label}: Model {number(mean)} | Barem {number(line)}')
            parts.append(f'<b>Sayısal model yönü: {side}</b> · Fark {gap:+.2f} sayı'.replace('.',','))
            frequency=raw_frequency(paths,'1H','TOTAL',line)
            if frequency:parts.append(frequency)
    if len(parts)==2 and not event.get('raw_markets'):return None
    if len(parts)==2:parts.append('Eşlenmiş toplam baremi yok; ek ham kaynak baremleri Piyasa düğmesinde.')
    parts.extend(['Güven endeksi: Kalibrasyon kanıtı yok; hesaplanmadı.',
                  'Sayısal yön, doğrulanmış ödeme olasılığı veya bahis önerisi değildir.'])
    return '\n'.join(parts),min(stamp+60,tip-PREMATCH_MINIMUM_LEAD_SECONDS)


MARKET_LABELS=(('TOTAL','Toplam'),('HOME','Ev toplamı'),('AWAY','Dep toplamı'),
               ('HOME_HANDICAP','Handikap (ev)'),('WINNER','Kazanan'))
MARKET_AXES=dict(TOTAL='total',HOME='home',AWAY='away',HOME_HANDICAP='margin',WINNER='margin')

def iddaa_model_reference(receipt,offer,paths,full_scores=None):
    """Descriptive comparison for witnessed native scopes; no settlement or calibrated claim."""
    part,kind=offer['period'],offer['market']
    if kind=='HANDICAP':
        from hybrid_engine.current_market_lookup import iddaa_handicap_reference
        ot=offer['include_overtime']
        if part=='FULL' and ot is True and full_scores is not None:
            score=full_scores
        elif part=='1H' and ot is False and paths is not None:
            score=paths[:,:2,:].sum(axis=1)
        else:return ''
        return iddaa_handicap_reference(offer,score[:,0]-score[:,1])
    if kind not in ('TOTAL','HOME','AWAY','WINNER','WINNER_TOTAL'):return ''
    if part not in receipt[3]['simulation']['markets']:return ''
    ot=offer['include_overtime']
    if ot is True:
        if part!='FULL' or full_scores is None:return ''
        scores=full_scores
        scope='Uzatma dahil'
    elif ot is False:
        scores=None
        scope=dict(LABELS)[part]+' · Normal süre'
    else:return ''
    if kind=='WINNER_TOTAL':
        if scores is None:return ''
        import numpy as np
        line=offer['line']
        if type(line) not in (int,float) or not math.isfinite(line):return ''
        margin=scores[:,0]-scores[:,1];total=scores.sum(axis=1)
        outcomes=[('EV+ALT',(margin>0)&(total<line)),('EV+ÜST',(margin>0)&(total>line)),
                  ('DEP+ALT',(margin<0)&(total<line)),('DEP+ÜST',(margin<0)&(total>line))]
        return scope+' · Ham ortak senaryo: '+' / '.join(label+' %'+number(100*float(np.mean(mask))) for label,mask in outcomes)+            ' · Diğer/eşit %'+number(100*(1-sum(float(np.mean(mask)) for _,mask in outcomes)))
    if scores is not None:
        values=(scores.sum(axis=1) if kind=='TOTAL' else scores[:,0] if kind=='HOME'
                else scores[:,1] if kind=='AWAY' else scores[:,0]-scores[:,1])
        mean=float(values.mean())
    else:
        mean=receipt[3]['simulation']['markets'][part][MARKET_AXES[kind]]['mean']
    if kind=='WINNER':
        boundary=0
        text=scope+' · Model ev farkı '+number(mean)
    else:
        boundary=offer['line']
        if type(boundary) not in (int,float) or not math.isfinite(boundary):return ''
        gap=mean-boundary
        side='ÜST' if gap>0 else 'ALT' if gap<0 else 'EŞİT'
        text=f'{scope} · Model {number(mean)} | Barem {number(boundary)} | Fark {number(gap)} | {side}'
    prob=score_frequency(scores,kind,boundary) if ot else raw_frequency(paths,part,kind,boundary)
    return text+('\n'+prob if prob else '')


def secondary_reference_pages(bridge,pin,snapshot,paths,full_scores,now):
    if paths is None:return []
    from hybrid_engine.api_basketball_odds import model_reference_pages
    from hybrid_engine.rotation_joint import MARKETS
    from hybrid_engine.data import Abstain
    class Distribution:
        def values(self,part,kind,*,include_overtime=False):
            if include_overtime:
                if part!='FULL' or full_scores is None:raise Abstain('NO_VERIFIED_OVERTIME_SIMULATION_PATHS')
                scores=full_scores
            else:scores=paths[:,MARKETS[part],:].sum(axis=1)
            if kind=='TOTAL':return scores.sum(axis=1)
            if kind=='HOME':return scores[:,0]
            if kind=='AWAY':return scores[:,1]
            return scores[:,0]-scores[:,1]
    return model_reference_pages(bridge,pin,snapshot,Distribution(),now=now)


def native_comparison(receipt,rows,now,paths=None):
    """One model's all-period reference grid. No calibrated odds or picks."""
    markets=receipt[3]['simulation']['markets']
    groups={}
    expiry=None
    for row in rows or []:
        part=row['period'];kind=row['market'];line=row['line']
        if part not in markets or kind not in MARKET_AXES:continue
        until=row['valid_until_utc']
        contract=row.get('raw_contract_probabilities')
        with_ot=contract is not None
        if with_ot:
            evidence=receipt[3].get('overtime_research',{})
            if (part!='FULL' or not evidence or row.get('overtime_sample_sha256')!=evidence['overtime_sample_sha256']
                    or row['status'] not in ('VERIFIED_OVERTIME_POINT_DIRECTION','NO_DISTINCT_POINT_DIRECTION')):
                continue
        mean=row['point_mean'] if with_ot else markets[part][MARKET_AXES[kind]]['mean']
        if (type(until) is not int or now>=until or
            not math.isfinite(line) or not math.isfinite(mean) or
            abs(row['point_mean']-mean)>1e-8):continue
        boundary=-line if kind=='HOME_HANDICAP' else line
        gap=mean-boundary
        direction='EŞİT' if gap==0 else (
            ('EV' if gap>0 else 'DEP') if kind in ('HOME_HANDICAP','WINNER')
            else ('ÜST' if gap>0 else 'ALT'))
        status=row['status']
        if status=='OVERTIME_MODEL_UNAVAILABLE':direction='— (uzatma uyumsuz)'
        elif status not in ('VERIFIED_REGULATION_POINT_DIRECTION','VERIFIED_OVERTIME_POINT_DIRECTION','NO_DISTINCT_POINT_DIRECTION'):
            direction+=' (normal süre; ödeme teyitsiz)'
        book=html.escape(str(row['bookmaker_name'])[:80])
        bar=f'{line:+.2f}'.replace('.',',') if kind=='HOME_HANDICAP' else number(line)
        if kind=='WINNER':bar='—'
        scope=' (uzatma dahil)' if with_ot else ''
        line_text=f'{book} · Barem {bar} | Model{scope} {number(mean)} | Fark {gap:+.2f}'.replace('.',',')
        # A point difference is not a settlement direction when overtime applies.
        detail=line_text+' · Sayısal yön: '+direction
        prices=row.get('prices',{})
        if set(prices)=={'under','over'}:
            labels=('DEP','EV') if kind in ('HOME_HANDICAP','WINNER') else ('ALT','ÜST')
            detail+=f" · {labels[0]} {number(prices['under'])} / {labels[1]} {number(prices['over'])}"
        detail+=' · Yayın '+tsi(row['published_at_utc'])
        if with_ot:
            lower,upper=('DEP','EV') if kind in ('HOME_HANDICAP','WINNER') else ('ALT','ÜST')
            detail+=f" · Ham simülasyon {lower} %{number(100*contract['under'])} / {upper} %{number(100*contract['over'])} / İade %{number(100*contract['push'])}"
        elif status!='OVERTIME_MODEL_UNAVAILABLE':
            frequency=raw_frequency(paths,part,kind,boundary)
            if frequency:detail+=' · '+frequency
        short=f'{bar} / {direction}{scope} / {book}'
        groups.setdefault((part,kind),[]).append((book,line,detail,short))
        expiry=until if expiry is None else min(expiry,until)
    heading='📈 <b>ROTASYON / PİYASA</b>'
    summary=[heading,'The Odds API · Uzatma dahil satırlar işaretli · Güven endeksi kalibre edilmedi.']
    pages=[]
    for part,label in LABELS:
        m=markets[part]
        lines=[heading+' · '+label,
            f"Skor {number(m['home']['mean'])} – {number(m['away']['mean'])} | Toplam {number(m['total']['mean'])}",
            f"Model ev farkı {number(m['margin']['mean'])}",
            'The Odds API · Handikap farkı = model ev farkı + ev handikabı.',
            'Sayısal yön ≠ doğrulanmış bahis kazanma olasılığı. Güven endeksi: hesaplanmadı.']
        for kind,name in MARKET_LABELS:
            values=sorted(groups.get((part,kind),[]))
            lines.append('<b>'+name+'</b>')
            if values:
                lines.extend(v[2] for v in values)
            else:lines.append('Eşleşen güncel piyasa baremi yok.')
        # Compact representative observation, not a best-line recommendation.
        total=sorted(groups.get((part,'TOTAL'),[]))
        handicap=sorted(groups.get((part,'HOME_HANDICAP'),[]))
        summary.append(f"{label} · Model {number(m['total']['mean'])} | Ev farkı {number(m['margin']['mean'])}")
        summary.append('Toplam '+(total[0][3] if total else 'barem yok')+
                       ' · Hcp '+(handicap[0][3] if handicap else 'barem yok'))
        for page in split_blocks(lines,limit=2850):
            pages.append(page if heading in page else heading+' · '+label+'\n'+page)
    summary.append('Özet: kaynak sırasındaki ilk baremler; en güçlü seçim değil. Periyotlar / Piyasa: tüm ayrıntılar.')
    return '\n'.join(summary),pages,expiry


def factor_input_trace(root,receipt):
    """Read the actual fitted team/player inputs behind the selected score."""
    from hybrid_engine.rotation_periods import read
    p=receipt[3]
    period=read(Path(root),'period-score-',p['period_sha256'])
    factor=read(Path(root),'factor-score-',period['factor_sha256'])
    for v in (period,factor):
        if (v['fixture_id']!=p['fixture_id'] or
                v['original_snapshot_sha256']!=p['original_snapshot_sha256']):
            raise ValueError('ROTATION_FEATURE_TRACE_BINDING')
    control,player=factor['team_control'],factor['player_candidate']
    fields=('home','away','total','estimated_shared_possessions','home_points_per_100','away_points_per_100')
    if not all(type(v[k]) in (int,float) and math.isfinite(v[k]) for v in (control,player) for k in fields):
        raise ValueError('ROTATION_FEATURE_TRACE_VALUE')
    return '\n'.join([
        '<b>Skor hesabına giren sayısal faktörler</b>',
        'Takım referansı: '+number(control['home'])+' – '+number(control['away']),
        'Oyuncu terimli model: '+number(player['home'])+' – '+number(player['away']),
        'Oyuncu terimli model farkı (Ev / Dep / Toplam): '+
            ' / '.join(number(player[k]-control[k]) for k in ('home','away','total')),
        'Tahmini pozisyon: '+number(player['estimated_shared_possessions']),
        '100 pozisyon başına sayı (Ev / Dep): '+number(player['home_points_per_100'])+' / '+number(player['away_points_per_100']),
        'Eğitim maçları: '+str(factor['training_games'])+' · Oyuncu terimi: '+str(factor['player_terms']),
        'Modelde temsil edilen dakika (Ev / Dep): '+' / '.join(number(v) for v in player['represented_minutes']),
        'Bu fark iki fitted modelin karşılaştırmasıdır; bireysel nedensel On/Off etkisi değildir.',
        'Faktör SHA: '+html.escape(period['factor_sha256'])])


def player_term_text(root,snapshot,receipt):
    from hybrid_engine.rotation_player_trace import player_trace
    reference,rows,forecast=player_trace(root,snapshot,receipt)
    lines=['<b>Oyuncu dakika terimleri — seçili skor modeli</b>',
        'Aynı fitted modelin oyuncu terimleri hariç referansı: '+number(reference[0])+' – '+number(reference[1]),
        'Oyuncu terimli skor: '+number(forecast['home'])+' – '+number(forecast['away']),
        'Oyuncu kimliği | Dakika | Tempo terimi | Ev / Dep skor terimi',
        'Terimler toplamı, iki skor arasındaki farkı verir. Nedensel On/Off, bireysel sayı tahmini veya oyuncu çıkarma senaryosu değildir.']
    for side in (0,1):
        lines.append('<b>'+html.escape(snapshot[('home','away')[side]]['official_name'])+'</b>')
        for r in rows:
            if r['side']!=side:continue
            label=' · katsayı yok' if not r['fitted'] else ''
            lines.append(html.escape(r['player_id'])+' | '+number(r['minutes'])+' | '+number(r['pace_term'])+' | '+
                number(r['home_points'])+' / '+number(r['away_points'])+label)
    return '\n'.join(lines)


def performance_trace(performance,receipt,now):
    """Show measured archive performance separately from event probabilities."""
    if not isinstance(performance,dict) or performance.get('status')!='OBSERVED':return None
    stamp=performance.get('observed_at_utc')
    if type(stamp) is not int or not 0<=now-stamp<=1800:return None
    p,row=receipt[3],receipt[4]
    # First-forecast cohorts are not interchangeable with later player revisions.
    if p.get('rotation_predecessor_sha256'):return None
    scope=row['season']+(' · Maç önü dakika projeksiyonu' if p.get('rotation_source') else '')
    group=performance.get('metrics',{}).get(scope,{})
    full=group.get('markets',{}).get('FULL')
    if not full or not group.get('matched'):return None
    return '\n'.join(['<b>Ölçülen geçmiş performans</b> · '+tsi(stamp),
        f"İlk rotasyon kayıtları: n={group['matched']} · Sezon/kadro kapsamı; tüm model sürümleri",
        f"Maç toplamı MAE {number(full['mae'])} · Bias {number(full['bias'])}",
        f"Nominal %80 aralığın gözlenen kapsaması %{number(full['coverage80']*100)}",
        'Bu geçmiş hata ölçümüdür; bu maçın güven endeksi veya kazanma olasılığı değildir.'])


def score_outcome_summary(receipt, full_scores=None):
    """Read the selected receipt's real scenario outcomes, not a new forecast."""
    sim=receipt[3]['simulation']
    outcome=sim.get('regulation_outcomes')
    if not isinstance(outcome,dict) or set(outcome)!= {'home','tie','away'}:return ''
    if not all(type(v) in (int,float) and math.isfinite(v) and 0<=v<=1 for v in outcome.values()):return ''
    if not math.isclose(sum(outcome.values()),1.,abs_tol=1e-9):return ''
    margin=sim['markets']['FULL']['margin']['mean']
    lines=[f"Model ev farkı {number(margin)} · {sim['scenarios']} ortak senaryo",
        'Normal süre ham: Ev %'+number(100*outcome['home'])+' | X %'+number(100*outcome['tie'])+' | Dep %'+number(100*outcome['away'])]
    if full_scores is not None:
        import numpy as np
        scores=np.asarray(full_scores)
        if scores.shape!=(sim['scenarios'],2) or not np.isfinite(scores).all() or (scores<0).any():
            raise ValueError('ROTATION_OVERTIME_SUMMARY_SCHEMA')
        mean=scores.mean(axis=0);m=scores[:,0]-scores[:,1]
        lines.extend(['Uzatma dahil: '+number(mean[0])+' – '+number(mean[1])+' | Toplam '+number(float(mean.sum())),
            'Ham sonuç: Ev %'+number(100*float((m>0).mean()))+' | X %'+number(100*float((m==0).mean()))+' | Dep %'+number(100*float((m<0).mean()))])
    lines.append('Olay frekansı ≠ kalibre edilmiş güven endeksi.')
    return '\n'.join(lines)


def panels(snapshot,receipt,now):
    g,_,pin,p,row=receipt
    tip=snapshot['fixture_start_utc']
    if (row['fixture_id']!=snapshot['fixture_id'] or row['snapshot_sha256']!=digest(snapshot)
        or p['fixture_id']!=snapshot['fixture_id'] or p['original_snapshot_sha256']!=digest(snapshot)
        or p['fixture_start_utc']!=tip or p['generated_at_utc']!=g or not g<=now<tip-PREMATCH_MINIMUM_LEAD_SECONDS
        or now>=p.get('rotation_valid_until_utc',tip)
        or p['production_enabled'] or p['forecast_changed'] or p['calibrated']):
        raise ValueError('ROTATION_UI_IDENTITY_OR_CLOCK')
    sim=p['simulation'];markets=sim['markets'];full=markets['FULL']
    home=html.escape(snapshot['home']['official_name']);away=html.escape(snapshot['away']['official_name'])
    stamp='Kayıtlı rotasyon araştırması · '+tsi(g)+'\nYeni canlı hesap değil · Kalibre edilmedi.'
    prospective=p.get('rotation_source')=='CORROBORATED_PREMATCH_MINUTES'
    minutes=('Maç öncesi kadro kaynaklarıyla doğrulanmış dakika projeksiyonu' if prospective
             else 'Geçmiş oyuncu dakika dağılımı')
    def band(v):
        return f"Nominal %80 {v['p10']:.0f}–{v['p90']:.0f} · %90 {v['p05']:.0f}–{v['p95']:.0f}"
    summary='\n'.join([f'🏀 <b>{home} – {away}</b>','NBA · '+tsi(tip)+' · Normal süre','',
        f"Ev {number(full['home']['mean'])}   ·   Deplasman {number(full['away']['mean'])}",
        f"<b>Beklenen toplam  {number(full['total']['mean'])}</b>",band(full['total']),'',stamp,
        minutes+' · Takım ve rakip verimliliği · Tahmini tempo',
        ('Doğrulanmış yokluklar dakika tahminine işlendi. İlk beş tahmini yok.' if prospective
         else 'Güncel sakatlık durumu ve ilk beş hesaba uygulanmadı.'),
        'Saha içi/dışı ölçüm, koç taktikleri ve seyahat hesaba uygulanmadı.',
        'Piyasa karşılaştırması aynı rotasyon kaydına bağlanır.',
        'Yön öncelikli öğrenme · ortak sayı düzeltmesi kapalı.',
        'Önceki modelin kayıtları Model / Kaynak ve V1 Arşiv düğmelerinde.'])
    period=['📊 <b>Periyot tahminleri</b>','Ev – Deplasman · Toplam sayı','Normal süre','']
    ranges=[]
    for key,label in LABELS:
        m=markets[key]
        period.append(f"{label}   {number(m['home']['mean'])} – {number(m['away']['mean'])}   ·   {number(m['total']['mean'])}")
        if key in ('4Q','2H'):period.append('')
        lines=[f'🎯 <b>Sayı aralıkları · {label}</b>','Normal süre · Ham simülasyon','']
        for kind,name in (('total','Toplam'),('home','Ev sahibi'),('away','Deplasman'),('margin','Ev farkı')):
            v=m[kind]
            lines.extend([f"<b>{name}</b> · Ortalama {number(v['mean'])}",band(v),''])
        ranges.append('\n'.join(lines+[stamp,'Gerçek kapsama doğrulanmadı.']))
    period.extend(['',stamp])
    market='\n'.join(['📈 <b>ROTASYON MODELİ / PİYASA</b>',
        'Kaynak bağlantıları ve ödeme kapsamı /rotation direction raporunda. Bu panel ödeme olasılığı veya avantaj hesabı içermez.',
        f"Maç toplamı {number(full['total']['mean'])} · Ev {number(full['home']['mean'])} · Dep {number(full['away']['mean'])}",
        f"Model ev farkı {number(full['margin']['mean'])} · İlk yarı {number(markets['1H']['total']['mean'])}",
        'Model referansı bahis baremi değildir. Oyuncu özel tahmini üretilmedi.'])
    audit='\n'.join(['🛡 <b>ROTASYON ARAŞTIRMASI — MODEL / KAYNAK</b>',stamp,
        f"{sim['scenarios']} senaryo · {p['residual_games']} geçmiş hata kaydı",
        minutes+' · Dakika belirsizliği kalibre edilmedi.',
        'Eski modelin merkezlenmiş hata dağılımı aktarıldı; bağımsız olasılık kalibrasyonu kanıtlanmadı.',
        'İlk tahmin ve önceki V3 raporları ayrı arşiv/kaynak sayfalarında korunur.',
        'Kayıt SHA: '+html.escape(pin)])
    return dict(summary=summary,period='\n'.join(period),ranges=ranges,market=market,audit=audit)

def refresh_view(snapshot,raw,refresh,now):
    g,mtime,pin,p,t=refresh
    if (t[2]!=raw[2] or p['raw_receipt_sha256']!=raw[2]
        or p['original_snapshot_sha256']!=digest(snapshot)
        or p['fixture_id']!=snapshot['fixture_id']
        or p['fixture_start_utc']!=snapshot['fixture_start_utc']
        or p['generated_at_utc']!=g or not raw[0]<=g<=mtime<=now
        or now>=snapshot['fixture_start_utc']-PREMATCH_MINIMUM_LEAD_SECONDS
        or p['calibrated'] or p['production_enabled'] or p['forecast_changed']):
        raise ValueError('ROTATION_UI_REFRESH_BINDING')
    m=p['simulation']['markets'];b=raw[3]['simulation']['markets'];f=m['FULL']
    screen=p['screen']['status']
    status={'INSUFFICIENT_CHRONOLOGICAL_EVIDENCE':'İleriye dönük başarı henüz kanıtlanmadı',
        'REJECT_REGRESSION':'Regresyon denetimi reddetti',
        'REJECT_NO_TOTAL_IMPROVEMENT':'Toplam hata iyileşmesi kanıtlanmadı',
        'RESEARCH_SCREEN_PASS':'Araştırma elemesi geçti; üretim onayı değil'}.get(screen,'Araştırma denetimi doğrulanmadı')
    stamp='Gölge aday · '+tsi(g)+f" · {p['prior_n']} doğrulanmış sonuç"
    headline='\n'.join(['🧪 <b>SONUÇ SONRASI GÖLGE ADAY</b>',
        f"Ev {number(f['home']['mean'])} · Dep {number(f['away']['mean'])}",
        f"<b>Toplam {number(f['total']['mean'])}</b> · İlk rotasyon {number(b['FULL']['total']['mean'])}",
        stamp,status+'. Kalibre edilmedi. İlk tahmin korunuyor.'])
    period=['🧪 <b>Öğrenme sonrası karşılaştırma</b>',stamp,
        'İlk rotasyon → Gölge aday · Ev – Dep. | Toplam']
    ranges=[]
    for k,label in LABELS:
        v=m[k];r=b[k]
        period.extend([f'<b>{label}</b>',
            f"{number(r['home']['mean'])} – {number(r['away']['mean'])} | {number(r['total']['mean'])}",
            f"→ {number(v['home']['mean'])} – {number(v['away']['mean'])} | {number(v['total']['mean'])}"])
        lines=[f'🎯 <b>Gölge aday · {label}</b>',stamp,'Normal süre · Kalibre edilmedi']
        for side,name in (('total','Toplam'),('home','Ev sahibi'),('away','Deplasman'),('margin','Ev farkı')):
            q=v[side]
            lines.extend([f"<b>{name}</b> · {number(q['mean'])}",
                f"Nominal %80 {q['p10']:.0f}–{q['p90']:.0f} · %90 {q['p05']:.0f}–{q['p95']:.0f}"])
        ranges.append('\n'.join(lines+['Aktarılan hata dağılımı; kapsama kanıtı yok.']))
    market='\n'.join(['🧪 <b>Gölge aday — model referansı</b>',
        f"Maç {number(f['total']['mean'])} · İlk yarı {number(m['1H']['total']['mean'])}",
        'Yeni adayla eşleşmiş ödeme kapsamı ve fiyat hesabı yok. Eski V3 olasılıkları bu adayın olasılığı değildir.'])
    audit='\n'.join(['🧪 <b>Sonuç sonrası aday kanıtı</b>',stamp,status,
        f"Senaryo: {p['simulation']['scenarios']} · Kalibre edilmedi · Üretim değişmedi",
        'Aday SHA: '+html.escape(pin),'Ham rotasyon SHA: '+html.escape(raw[2])])
    return dict(summary=headline,period='\n'.join(period),ranges=ranges,market=market,audit=audit)

def unique_market_pages(pages):
    # A bookmaker observation can contain several distinct periods and lines.
    # Collapse the repeated page or its archive wrapper, not distinct rows.
    seen=set()
    by_evidence={}
    out=[]
    for page in pages:
        observations=tuple(re.findall(r'Gözlem SHA:\s*([0-9a-f]{8,64})',page))
        decisions=tuple(re.findall(r'Karar SHA:\s*([0-9a-f]{8,64})',page))
        key=' '.join(page.split())
        identifiers=(observations,decisions)
        if key in seen or (observations and any(key.endswith(' '+old)
                                               for old in by_evidence.get(identifiers,()))):
            continue
        seen.add(key)
        by_evidence.setdefault(identifiers,[]).append(key)
        out.append(page)
    return out


def present(response,cache,receipt,now,refresh=None,observation=None,native_rows=None,paths=None,full_scores=None,input_trace=None,performance=None,secondary_pages=None,player_terms=None):
    snapshot=response['snapshot']
    keyboard=response['reply_markup']
    token=keyboard.inline_keyboard[0][0].callback_data.split(':')[1]
    old=cache[token]
    if 'archive' not in old['sections']:raise ValueError('ROTATION_UI_ORIGINAL_ARCHIVE_REQUIRED')
    view=panels(snapshot,receipt,now)
    outcome_summary=score_outcome_summary(receipt,full_scores)
    if outcome_summary:view['summary']+='\n\n'+outcome_summary
    if input_trace:view['audit']+='\n\n'+input_trace
    if player_terms:view['audit']+='\n\n'+player_terms
    history=performance_trace(performance,receipt,now)
    if history:view['audit']+='\n\n'+history
    deadline=snapshot['fixture_start_utc']-PREMATCH_MINIMUM_LEAD_SECONDS
    valid_until=min(deadline,receipt[3].get('rotation_valid_until_utc',deadline))
    entry=dict(old,sections=dict(old['sections']),section_pages=dict(old['section_pages']))
    entry.pop('market_page_valid_until_utc',None)
    entry.pop('nba_market_binding',None)
    entry['quote_valid_until_utc']=None
    # Retired numerical candidates are visible only in /rotation refresh.
    shadow=None
    if shadow:view['summary']+='\n\n'+shadow['summary']
    market_reference=iddaa_summary(snapshot,receipt,observation,now,paths,full_scores)
    if market_reference:
        reference,expiry=market_reference
        view['summary']+='\n\n'+reference
        view['market']+='\n\n'+reference
        entry['rotation_iddaa_valid_until_utc']=min(expiry,valid_until)
    native_summary,native_pages,native_expiry=native_comparison(receipt,native_rows,now,paths)
    if len((view['summary']+'\n\n'+native_summary).encode('utf-16-le'))//2<=3500:
        view['summary']+='\n\n'+native_summary
    else:view['summary']+='\n\nPeriyot ve piyasa karşılaştırmaları: Periyotlar / Piyasa.'
    if native_expiry is not None:entry['rotation_native_valid_until_utc']=min(native_expiry,valid_until)
    # Source-only pages must not inherit an old model's current-price claim.
    entry['rotation_source_observation']=True
    entry['summary']=view['summary']
    def set_pages(key,pages):
        entry['sections'][key]='\n\n'.join(pages)
        entry['section_pages'][key]=pages
    def previous(key):
        value=old['section_pages'].get(key) or split_blocks(old['sections'].get(key,'').splitlines(),limit=3000)
        label='<b>BAĞIMSIZ ÖNCEKİ MODEL RAPORU — ROTASYONLA EŞLEŞMEDİ</b>\n'
        return [page for v in value for page in split_blocks((label+v).splitlines(),limit=3200)]
    period_pages=[view['period'],*native_pages]
    if market_reference:period_pages.append(reference)
    set_pages('period',period_pages)
    set_pages('ranges',shadow['ranges']+view['ranges'] if shadow else view['ranges'])
    # Current market holds only the selected rotation's own comparisons.
    # Previous-model pages are audit evidence, not live-market navigation.
    market_pages=unique_market_pages(previous('market'))
    source_html=response.get('provider_source_html')
    source_pages=split_blocks(source_html.splitlines(),limit=3000) if source_html else []
    iddaa_extra=[]
    if market_reference and isinstance(observation,dict):
        from hybrid_engine.iddaa_bulletin import fixture_pages
        event=observation['events'][0]
        mapped=[q['native_market_id'] for q in event['quotes'] if 'native_market_id' in q]
        iddaa_extra=['📈 <b>MODEL / İDDAA BAREMİ — EK KAYNAK</b>\n'
                     'Model ve ödeme kapsamı eşlenmedi ise yalnız ham gözlem; sayısal referans ödeme kanıtı değildir.\n'+page
                     for page in fixture_pages(observation,mapped_ids=mapped,
                         comparison=lambda offer:iddaa_model_reference(receipt,offer,paths,full_scores))]
    entry['rotation_market_fixed_pages']=[view['market'],*iddaa_extra]
    set_pages('market',[view['market'],*native_pages,*(secondary_pages or []),*iddaa_extra,*source_pages])
    prior=['<b>ÖNCEKİ MODEL ÖZETİ — ROTASYON DEĞİL</b>\n'+old['summary']]
    prior.extend(previous('period'));prior.extend(previous('ranges'))
    prior.extend(market_pages)
    set_pages('audit',[*split_blocks(view['audit'].splitlines(),limit=3000),*previous('audit'),*[
        page for v in prior for page in split_blocks(v.splitlines(),limit=3200)]])
    # Preserve original archive and independent roster context/pages exactly.
    # Existing market and roster source callbacks remain original-model views.
    entry['current_assessment_panels']=True
    entry['current_assessment_valid_until_utc']=valid_until
    entry['rotation_research_receipt_sha256']=receipt[2]
    if shadow:entry['rotation_refresh_receipt_sha256']=refresh[2]
    # The old Iddaa model reference must not be attributed to rotation.
    entry['iddaa_first_half_total']=None
    player_minutes=('CORROBORATED_PREMATCH_MINUTES' if receipt[3].get('rotation_source')=='CORROBORATED_PREMATCH_MINUTES'
                    else 'HISTORICAL_ROTATION_MINUTES')
    score_inputs=dict(team_efficiency='APPLIED',box_pace='FITTED_ROTATION_PACE',periods='JOINT_ROTATION_PATHS',
        player_minutes=player_minutes,players='FITTED_ROTATION_TERMS',coach='NOT_APPLIED',rest_travel='NOT_APPLIED',
        overtime='EMPIRICAL_RESEARCH_PATHS_NOT_CALIBRATED' if receipt[3].get('overtime_research') else 'NO_VERIFIED_PATHS',
        market='SEPARATE_CURRENT_PRICE_REVIEW')
    result=dict(response,html=view['summary'],html_parts=[view['summary']],compact_candidate_summary=True,
                presented_model=dict(role='ROTATION_ASSESSMENT',version=receipt[3].get('format'),
                                     projection_sha256=receipt[2],generated_at_utc=receipt[0],
                                     valid_until_utc=valid_until,score_inputs=score_inputs))
    cache_report(cache,token,entry)
    return result

def bound_iddaa_pages(root,ledger,context,receipt_sha,observation):
    """Price refresh must use the exact displayed model, not the latest available one."""
    from hybrid_engine.player_inputs import load_snapshot
    from hybrid_engine.iddaa_bulletin import fixture_pages
    now=int(time.time())
    if now>=context['fixture_start_utc']-PREMATCH_MINIMUM_LEAD_SECONDS:return None
    entries,_,_=records(root,ledger,now=now,selector=context['fixture_id'],include_minute_updates=True,all_minute_revisions=True)
    receipt=next((r for r in entries if r[2]==receipt_sha and
                 r[4]['snapshot_sha256']==context['original_snapshot_sha256']),None)
    if receipt is None or now>=receipt[3].get('rotation_valid_until_utc',context['fixture_start_utc']):return None
    snapshot=load_snapshot(ledger,context['fixture_id'],verified_row=receipt[4])
    if digest(snapshot)!=context['original_snapshot_sha256']:return None
    paths=replay_paths(root,receipt)
    full_scores=None
    try:full_scores=replay_full_with_overtime(receipt,snapshot,paths)
    except (ValueError,KeyError,TypeError,OSError):pass
    now=int(time.time())
    reference=iddaa_summary(snapshot,receipt,observation,now,paths,full_scores)
    if not reference:return None
    text,expiry=reference
    expiry=min(expiry,receipt[3].get('rotation_valid_until_utc',expiry))
    if now>=expiry:return None
    event=observation['events'][0]
    mapped=[q['native_market_id'] for q in event['quotes'] if 'native_market_id' in q]
    pages=[text,*fixture_pages(observation,mapped_ids=mapped,
                comparison=lambda offer:iddaa_model_reference(receipt,offer,paths,full_scores))]
    return pages,expiry


def refresh_market(root,ledger,bridge,context,receipt_sha):
    """Refresh only prices for the archived model selected on this card."""
    from hybrid_engine.player_inputs import load_snapshot
    from hybrid_engine.provider_bridge import render as render_provider
    from hybrid_engine.rotation_direction_evidence import display_rows
    now=int(time.time())
    tip=context['fixture_start_utc']
    if now>=tip-PREMATCH_MINIMUM_LEAD_SECONDS:
        return None
    entries,_,_=records(root,ledger,now=now,selector=context['fixture_id'],include_minute_updates=True,all_minute_revisions=True)
    receipt=next((r for r in entries if r[2]==receipt_sha and
                  r[4]['snapshot_sha256']==context['original_snapshot_sha256']),None)
    if receipt is None or now>=receipt[3].get('rotation_valid_until_utc',tip):
        return None
    snapshot=load_snapshot(ledger,context['fixture_id'],verified_row=receipt[4])
    if digest(snapshot)!=context['original_snapshot_sha256'] or snapshot['fixture_start_utc']!=tip:
        raise ValueError('ROTATION_MARKET_ORIGINAL_BINDING')
    source=bridge.collect(snapshot,primary_priority=True)
    observed=source.get('providers',{}).get('THE_ODDS_API') or {}
    pins=(observed['discovery_source_pin'],observed['source_pin']) if observed.get('observations') else None
    rows=display_rows(root,receipt,snapshot,bridge,native_pins=pins)
    paths=replay_paths(root,receipt)
    now=int(time.time())
    _,pages,expiry=native_comparison(receipt,rows,now,paths)
    try:
        full_scores=replay_full_with_overtime(receipt,snapshot,paths)
        secondary=secondary_reference_pages(bridge,source.get('source_pin'),snapshot,paths,full_scores,now)
    except (ValueError,KeyError,TypeError,OSError):secondary=[]
    if now>=tip-PREMATCH_MINIMUM_LEAD_SECONDS or (expiry is None and not secondary):return None
    if expiry is None:expiry=min(now+60,tip-PREMATCH_MINIMUM_LEAD_SECONDS)
    pages.extend(secondary)
    pages.extend(split_blocks(render_provider(source).splitlines(),limit=3000))
    return pages,expiry


def install(state,root,ledger,bridge=None,*,spawn=None):
    base=state['verified_analysis_service']

    async def bounded(label, fn, *args, default=None, **kwargs):
        try:
            return await asyncio.wait_for(optional_source_thread(fn,*args,**kwargs),timeout=READ_TIMEOUT_SECONDS)
        except Exception as exc:
            logging.getLogger(__name__).warning('%s unavailable: %s',label,type(exc).__name__)
            return default

    async def select_rotation(snapshot):
        now=int(time.time())
        if now>=snapshot['fixture_start_utc']-PREMATCH_MINIMUM_LEAD_SECONDS:return None
        receipt=await bounded('Rotation receipt',lookup,root,ledger,snapshot,now)
        if receipt is None:
            cycle=state.get('rotation_cycle')
            request=getattr(cycle,'request_fixture',None)
            if callable(request):
                try:request(snapshot)
                except (ValueError,KeyError,TypeError,RuntimeError):pass
        if receipt is not None:
            # The V3 wrapper must not be suppressed by a receipt that cannot
            # actually render. Validate the selected model before publication.
            try:
                panels(snapshot,receipt,now)
            except (ValueError,TypeError,KeyError,OSError) as exc:
                logging.getLogger(__name__).warning(
                    'Rotation selection not presentable; V3 fallback retained: %s',
                    type(exc).__name__)
                return None
        return receipt

    state['rotation_selection_reader']=select_rotation

    async def capture_evidence(receipt,snapshot,result):
        if bridge is not None:
            from hybrid_engine.rotation_direction_evidence import capture
            status=await bounded('Rotation direction evidence',capture,root,receipt,snapshot,bridge,
                                 native_pins=result.get('native_price_pins'))
            if status is not None:logging.getLogger(__name__).info('Rotation direction evidence: %s',status)
        from hybrid_engine.rotation_iddaa_direction import capture_one as capture_half
        status=await bounded('Rotation half reference',capture_half,Path(root).parent,receipt)
        if status is not None:logging.getLogger(__name__).info('Rotation half reference: %s',status)

    async def no_source(value):
        return value

    class Display:
        ledger=getattr(base,'ledger',None)
        async def analyze(self,league,*args):
            result=await base.analyze(league,*args)
            if league.upper()!='NBA' or result.get('status')!='ANALYSIS_OK':return result
            snapshot=result.get('snapshot')
            if not isinstance(snapshot,dict) or not result.get('reply_markup'):return result
            now=int(time.time())
            if now>=snapshot['fixture_start_utc']-PREMATCH_MINIMUM_LEAD_SECONDS:return result
            receipt=result.get('rotation_selection')
            if receipt is None:receipt=await select_rotation(snapshot)
            if receipt is None:return result
            # Do not reselect a newer model between price retrieval and render.
            try:panels(snapshot,receipt,int(time.time()))
            except (ValueError,TypeError,KeyError):return result
            bulletin=state.get('iddaa_bulletin')
            from hybrid_engine.rotation_direction_evidence import display_rows
            observation,native_rows,paths=await asyncio.gather(
                bounded('Rotation current Iddaa',bulletin.review,'NBA',dict(snapshot,league='NBA'),
                        return_observation=True) if bulletin else no_source(None),
                bounded('Rotation market display',display_rows,root,receipt,snapshot,bridge,
                        native_pins=result.get('native_price_pins'),default=[]) if bridge else no_source([]),
                bounded('Rotation exact simulation replay',replay_paths,root,receipt))
            full_scores,input_trace,player_terms=await asyncio.gather(
                bounded('Rotation overtime replay',replay_full_with_overtime,receipt,snapshot,paths),
                bounded('Rotation actual feature trace',factor_input_trace,root,receipt),
                bounded('Rotation player term decomposition',player_term_text,root,snapshot,receipt))
            secondary=await bounded('API-Basketball conditional reference',secondary_reference_pages,bridge,
                result.get('provider_report_pin'),snapshot,paths,full_scores,int(time.time()),default=[]) if bridge else []
            try:
                out=present(result,state['premium_reports'],receipt,int(time.time()),
                            observation=observation,native_rows=native_rows,paths=paths,full_scores=full_scores,input_trace=input_trace,
                            performance=getattr(state.get('rotation_cycle'),'performance_last',None),secondary_pages=secondary,player_terms=player_terms)
            except (ValueError,TypeError,KeyError,OSError) as exc:
                logging.getLogger(__name__).warning('Rotation premium view unavailable: %s',type(exc).__name__)
                return result
            if spawn is not None:
                pending=state.setdefault('rotation_evidence_pending',set())
                tag=receipt[2]
                if tag not in pending:
                    pending.add(tag)
                    async def capture_once():
                        try:
                            await capture_evidence(receipt,snapshot,result)
                        finally:
                            pending.discard(tag)
                    spawn(capture_once())
            else:
                await capture_evidence(receipt,snapshot,result)
            return out
    state['verified_analysis_service']=Display()
    if bridge is not None:
        def refresh(context,receipt_sha):
            return refresh_market(root,ledger,bridge,context,receipt_sha)
        state['rotation_market_refresh']=refresh
