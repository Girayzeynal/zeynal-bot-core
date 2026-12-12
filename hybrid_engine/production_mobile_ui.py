"""Stable mobile presentation for archived V5 forecasts. No inference or source access."""
import html
import math
from collections import defaultdict
from datetime import datetime
from zoneinfo import ZoneInfo

from hybrid_engine.elite_render import split_blocks
from hybrid_engine.production_markets import PERIODS, KINDS, PARTS
from telegram_delivery import tsi

UI_VERSION = 'V5_MOBILE_CARDS_V1'
NAMES = dict(TOTAL='Toplam', HOME='Ev toplamı', AWAY='Dep. toplamı',
             HOME_HANDICAP='Ev handikap', WINNER='Kazanan',
             MARGIN='Ev farkı', WINNER_TOTAL='Sonuç + toplam')
EXTRA = ('MARGIN','WINNER_TOTAL')
IST = ZoneInfo('Europe/Istanbul')


def n(value, signed=False):
    return ('{:+.2f}' if signed else '{:.2f}').format(value).replace('.',',')


def percent(value):
    return f'%{100*value:.1f}'.replace('.',',')


EVIDENCE_NOTE=('Güven = veri/kanıt endeksi: güncel skor, taze kaynak, kabul edilmiş kadro, '
    'geçerli dağılım ve doğrulanmış kalibrasyon; 5 eşit kontrol, her biri 20 puan. '
    'Başarı olasılığı değildir. Risk = yüksek: skor/kaynak eksik, bant bilinmiyor, '
    'P05–P95 genişliği/toplam > %25 veya hem kadro hem kalibrasyon eksik. '
    'Düşük: tüm kontroller tam ve genişlik ≤ %15; diğer durumlar orta. '
    'Bu eşikler yalnız sunum kuralıdır. NS: normal süre; UZ: uzatma dahil; '
    '*: ödeme teyitsiz; H?: handikap yönü teyitsiz. Ham frekanslar kalibre edilmiş başarı veya avantaj değildir.')


def evidence_grade(*,now,tipoff,score_current=False,source_fresh=False,
                   roster_verified=False,calibrated=False,band=None,total=None):
    finite=lambda x:type(x) in (int,float) and math.isfinite(x)
    width=None
    if isinstance(band,dict) and all(finite(band.get(k)) for k in ('p25','p75','p05','p95')):
        if band['p05']<=band['p25']<=band['p75']<=band['p95'] and finite(total) and total>0:
            width=(band['p95']-band['p05'])/total
    window=type(tipoff) is int and now<tipoff-300
    checks=dict(score=bool(score_current and window),source=bool(source_fresh and window),
                roster=bool(roster_verified and window),distribution=width is not None,
                calibration=calibrated is True)
    risk=('Yüksek' if not checks['score'] or not checks['source'] or width is None or width>.25
          else 'Düşük' if all(checks.values()) and width<=.15 else 'Orta')
    if not checks['roster'] and not checks['calibration']:risk='Yüksek'
    return dict(percent=20*sum(checks.values()),risk=risk,checks=checks,relative_p90_width=width)


def evidence_line(grade):
    return 'Güven = %'+str(grade['percent'])+' (veri/kanıt endeksi) · Risk = '+grade['risk']


def scope(row):
    return (row.get('probability_scope'), row.get('declared_scope'),
            bool(row.get('conditional_only')), row.get('handicap_orientation_verified') is False)


def scope_text(row):
    if not row.get('probabilities'):return 'UZ kapsamı eşleşmedi' if row.get('declared_scope')=='INCLUDING_OVERTIME' else 'kapsam eşleşmedi'
    label='UZ' if row.get('probability_scope')=='INCLUDING_OVERTIME' else 'NS'
    if row.get('conditional_only'):label+='*'
    if row.get('handicap_orientation_verified') is False:label+=' H?'
    return label


def book(row):
    return html.escape(str(row.get('bookmaker','?'))[:48])


def outcome(row):
    p=row.get('probabilities')
    if p is None:return 'Hesaplanamadı'
    kind=row['market']
    if kind=='WINNER_TOTAL':
        return ' · '.join(html.escape(str(k))+' '+percent(v) for k,v in p.items())
    low,high=('DEP','EV') if kind in ('WINNER','HOME_HANDICAP') else ('ALT','ÜST')
    # A raw plurality below 50%, or an unverified spread sign, is not a clear majority.
    if row.get('handicap_orientation_verified') is False:
        return f'{low} {percent(p["under"])} / {high} {percent(p["over"])} (işaret teyitsiz)'
    side='over' if p['over']>p['under'] else 'under'
    if p['over']==p['under'] or p[side]<=.5 or p['push']>=p[side]:
        return f'{low} {percent(p["under"])} / {high} {percent(p["over"])} (net yön yok)'
    return (high if side=='over' else low)+' '+percent(p[side])


def row_line(row):
    kind=row['market']
    signed=kind in ('HOME_HANDICAP','WINNER','MARGIN')
    if kind=='WINNER':
        numbers='Ev farkı '+(n(row['model'],True) if row.get('model') is not None else '—')
    else:
        numbers=(n(row['model'],signed) if row.get('model') is not None else '—')+' / '+n(row['line'],signed)
    return numbers.replace(' / ',' vs ',1)+' ('+book(row)+') → '+outcome(row)


def groups(rows):
    result=defaultdict(list)
    for row in rows:
        if row.get('period') in PERIODS and row.get('market') in (*KINDS,*EXTRA):
            result[(row['period'],row['market'],scope(row))].append(row)
    return result


def reference(rows):
    # A reproducible display reference, never select by largest probability.
    return min(rows,key=lambda r:(r.get('probabilities') is None,
        -r.get('observed_at_utc',0),str(r.get('source_provider','')),
        str(r.get('bookmaker','')),r['line'],str(r.get('quote_sha256',''))))


def market_summary(rows,status=None):
    if not rows:
        reasons=['Kaynak durumu: '+html.escape(str(k)+': '+str(v)[:200]) for k,v in sorted((status or {}).items())]
        return ['📊 <b>ÖZET — MODEL / BAREM / HAM YÖN</b>\n'
                'Maç, iki yarı ve dört çeyrekte karşılaştırılabilir piyasa baremi yok.\n'
                'Ham yön ve piyasa güven endeksi hesaplanmadı.'
                + ('\n'+'\n'.join(reasons) if reasons else '')]
    indexed=groups(rows)
    blocks=['📊 <b>ÖZET — MODEL / BAREM / HAM YÖN</b>\n'
        f'{len(rows)} gözlemlenmiş barem · tüm farklı baremler ve kapsamlar\n'
        'Aynı hesap/çizgideki platformlar birleştirildi; tüm kaynaklar /piyasadetay.']
    for part in PERIODS:
        lines=['<b>'+PARTS[part]+'</b>'];missing=[]
        for kind in (*KINDS,*EXTRA):
            matched=[v for (p,k,_),v in indexed.items() if (p,k)==(part,kind)]
            if not matched:
                if kind in KINDS:missing.append(NAMES[kind])
                continue
            for quotes in sorted(matched,key=lambda v:repr(scope(reference(v)))):
                # Do not drop an alternative line, an unavailable scope, or a
                # different probability distribution. Only identical calculations merge.
                unique=defaultdict(list)
                for row in quotes:
                    key=(row['line'],row.get('model'),row.get('delta'),
                         tuple(sorted((row.get('probabilities') or {}).items())))
                    unique[key].append(row)
                for same in sorted(unique.values(),key=lambda v:(reference(v)['line'],repr(reference(v).get('probabilities')))):
                    row=reference(same)
                    suffix=f' +{len(same)-1} gözlem' if len(same)>1 else ''
                    lines.append(NAMES[kind]+': '+row_line(row)+' ['+scope_text(row)+']'
                        +suffix)
        if missing:lines.append('Barem yok: '+', '.join(missing))
        # Keep large alternate-line inventories readable and within Telegram's budget.
        chunk=[lines[0]]
        for line in lines[1:]:
            if len(('\n'.join(chunk+[line])).encode('utf-16-le'))//2>2700:
                blocks.append('\n'.join(chunk));chunk=[lines[0]+' (devam)']
            chunk.append(line)
        blocks.append('\n'.join(chunk))
    blocks.append('Ham olasılık · kapsam: Model / Kaynak.')
    return blocks

def score_cards(snapshot,created):
    x=snapshot['prediction'];c=x.get('components') or {}
    h=html.escape(snapshot['home']['official_name']);a=html.escape(snapshot['away']['official_name'])
    start=datetime.fromtimestamp(snapshot['fixture_start_utc'],IST)
    lines=['🏀 <b>MAÇ ÖNCESİ ANALİZ</b>',f'<b>{h} – {a}</b>',f"{html.escape(snapshot['league'])} · {start:%d.%m.%Y %H:%M} TSİ · Normal süre",'',
           f"Ev {n(x['home'])}   ·   Dep. {n(x['away'])}",
           f"<b>Beklenen toplam {n(x['total'])}</b>",
           f"Ev farkı {n(x['margin'],True)} · Model ev handikabı {n(x['home_handicap'],True)}"]
    band=(x.get('intervals') or {}).get('markets',{}).get('TOTAL')
    if band and all(k in band for k in ('p25','p75','p05','p95')):
        lines.extend([f"Orta %50: {n(band['p25'])}–{n(band['p75'])}",
                      f"Model %90: {n(band['p05'])}–{n(band['p95'])}"])
    q=x.get('qmc') or x.get('simulation')
    if q:
        lines.append('Normal süre: Ev '+percent(q['home_regulation_win_probability'])+
            ' · Dep. '+percent(q['away_regulation_win_probability'])+
            ' · Eşit '+percent(q['regulation_tie_probability']))
    else:lines.append('Olasılık dağılımı yok.')
    ot=x.get('overtime') or {}
    if ot.get('status') in ('EMPIRICAL_OT_NOT_CALIBRATED','RATE_OT_NOT_CALIBRATED'):
        lines.append(f"Uzatma dahil: {n(ot['home'])} – {n(ot['away'])} | Ev {percent(ot['home_win_probability'])} · Dep. {percent(ot['away_win_probability'])}")
    if ot.get('status')=='RATE_OT_NOT_CALIBRATED':
        lines.append('Uzatma: 5 dk skor hızı modeli; ampirik teyit yok.')
    if 'agent_nba_archived_summary_count' in c:
        lines.append(f"Ajan: {c['agent_nba_archived_summary_count']} geçmiş maç belgesi model girdisinde kullanıldı.")
    if 'agent_europe_box_sources' in c:
        lines.append(f"Ajan: {len(c['agent_europe_box_sources'])} Avrupa geçmiş box belgesi aday girdi; kabul edilen box: {c.get('box_rows_accepted',0)}.")
    agent_sources=[]
    for item in c.get('agent_europe_box_sources') or []:
        source=(item.get('source') or item.get('provider') or item.get('publisher')) if isinstance(item,dict) else item
        if isinstance(source,str) and source.strip():agent_sources.append(source.strip().upper())
    if c.get('agent_nba_archived_summary_count',0)>0:agent_sources.append('ESPN_ARCHIVE_AGENT')
    base_source=snapshot.get('provider') or x.get('provider') or x.get('source_provider')
    if isinstance(base_source,str) and base_source.strip():agent_sources.append(base_source.strip().upper())
    agent_sources=sorted(set(agent_sources))[:16]
    source_state='MULTI_SOURCE' if len(agent_sources)>1 else 'SINGLE_SOURCE_UNCONFIRMED' if agent_sources else 'VERİ YOK'
    lines.append('MODEL / KAYNAK: '+source_state+' | '+str(len(agent_sources))+'/16 | '+(', '.join(agent_sources) if agent_sources else 'kaynak izi yok'))
    player=c.get('player') or {};pace=c.get('possession') or {}
    if player.get('active_for_primary_score'):
        d=player['player_delta']
        lines.append(f"Oyuncu/rotasyon etkisi: {n(d['home'],True)} / {n(d['away'],True)}")
        if any((player.get('neutral_prior_player_ids') or {}).values()):
            m=player['represented_minutes']
            lines.append(f"Oyuncu eğitim kapsamı: {n(m['home'])}/240 · {n(m['away'])}/240 dk; kalan nötr önsel.")
        if player.get('official_only_out_player_ids'):
            lines.append('Resmî Out bildirimi rotasyona uygulandı; ikinci kaynak teyidi yok.')
        if player.get('rotation_input_kind')=='HISTORICAL_STATUS_WEIGHTED_MINUTE_PRIOR':
            count=sum(len(x) for x in player.get('availability_priors',{}).values())
            lines.append(f'Katılım: {count} oyuncuda tarihsel statü önseli; güncel teyit değil.')
        if player.get('rotation_input_kind') in ('CONDITIONAL_HISTORICAL_ANCHOR','HISTORICAL_STATUS_WEIGHTED_MINUTE_PRIOR','CONDITIONAL_REGISTERED_HISTORICAL_MINUTE_PRIOR') or player.get('unresolved_player_ids'):
            lines.append('Kadro/dakika koşullu; katılım teyidi yok.')
        else:lines.append('Dakika tahmini; kadro teyidi değil.')
    else:lines.append('Oyuncu etkisi uygulanmadı.')
    eu=c.get('europe_player_shadow') or {}
    if eu.get('active_for_primary_score') and eu.get('control_score'):
        q=eu['control_score'];lines.append(f"Oyuncusuz eş kontrol: {n(q['home'])} – {n(q['away'])} | toplam {n(q['total'])}")
        lines.append(f"200 dk/takım · {eu['training_games']} geçmiş maç · ana MC/RQMC koşullu oyuncu girdili; katılım teyitsiz.")
    elif eu.get('shadow_score'):
        q=eu['shadow_score'];lines.append(f"Avrupa koşullu oyuncu adayı: {n(q['home'])} – {n(q['away'])} | toplam {n(q['total'])}")
        lines.append(f"200 dk/takım · {eu['training_games']} geçmiş maç · katılım teyitsiz, ana tahmin değişmedi.")
    elif eu:lines.append('Avrupa oyuncu adayı: '+html.escape(str(eu.get('reason','VERİ YETERSİZ'))))
    participation=player.get('participation') or {}
    if c.get('europe_primary_rotation_policy'):
        lines.append('Birincil rotasyon: '+('geçmiş dakika referansı; haberle değişmedi.' if c['europe_primary_rotation_policy']=='HISTORICAL_MINUTE_REFERENCE' else 'Avrupa oyuncu etkisi uygulanamadı; mevcut takım modeli.'))
        lines.append('Katılım veri yolu: '+html.escape(str(c.get('europe_participation_status','UNKNOWN'))))
    if participation:
        lines.append('Katılım bildirimi: '+html.escape(str(participation.get('status','UNKNOWN')))+' | '+str(len(participation.get('source_rows',[])))+' kaynak satırı; kesin kadro değil.')
        for source in participation.get('source_status',[])[:5]:
            lines.append(html.escape(str(source.get('source'))+': '+str(source.get('status'))+' | eşleşen '+str(source.get('matched_rows',0))))
        for case in player.get('participation_scenarios',[])[:6]:
            name=html.escape(str(case.get('player_name') or case['player_id']))
            if case['status']=='CONDITIONAL_ONLY':
                d=case['score_delta_from_selected'];lines.append(f"{name} ({html.escape(case['reported_status'])}) yoksa: {n(d['home'],True)} / {n(d['away'],True)}; koşullu.")
            else:lines.append(name+': '+html.escape(case['status']))
    if pace.get('active_for_primary_score'):
        value=player.get('pace_selected',pace['prediction']['metadata']['pace_mean'])
        lines.append(('Takım tempo referansı: ' if eu.get('active_for_primary_score') else 'Tempo: ')+n(value)+' pozisyon')
    else:lines.append('Tempo girdisi uygulanmadı.')
    cal=c.get('adaptive_bias') or {}
    lines.append('Hata düzeltmesi: '+('uygulandı' if cal.get('applied') else 'uygulanmadı'))
    missing=set(x.get('missing_data') or snapshot.get('missing_data') or [])
    warnings=[label for key,label in [('injuries','sakatlık'),('lineups','ilk beş'),('coach','koç etkisi'),('unconditional_player_minutes','kesin oyuncu dakikası')] if key in missing]
    if warnings:lines.append('Eksik: '+', '.join(warnings))
    pc=x.get('probability_candidate') or {}
    if pc.get('candidate') is not None:
        probs=pc['candidate']
        lines.append(f"Deneysel olasılık adayı (önceki {pc['fit_count']} eş model sonucu): Ev {percent(probs[0])} · Eşit {percent(probs[1])} · Dep {percent(probs[2])}. Ham tahmin değişmedi.")
    elif pc:lines.append('Olasılık adayı: aynı modelden uygun önceki sonuç yok.')
    import time
    grade=evidence_grade(now=int(time.time()),tipoff=snapshot['fixture_start_utc'],score_current=created,band=band,total=x['total'])
    lines.extend([evidence_line(grade),'Güven endeksi: veri/kanıt; Model / Kaynak.',
                  ('İlk tahmin: ' if created else 'Arşivdeki ilk tahmin: ')+tsi(snapshot.get('prediction_generated_at_utc'))])
    if not created:lines.append('Yeniden hesaplanmadı; fiyatlar ilk kayıttandır.')
    lines.append('Teknik detay: /analizdetay')
    periods=['📊 <b>Periyot tahminleri</b>','Ev – Dep. | Toplam | Ev farkı']
    for key,labels in [('quarters',('1Ç','2Ç','3Ç','4Ç')),('halves',('İlk yarı','İkinci yarı'))]:
        for i,label in enumerate(labels):
            a,b=x[key]['home'][i],x[key]['away'][i]
            part=str(i+1)+('Q' if key=='quarters' else 'H')
            quotes=[r for r in x.get('market',[]) if r.get('period')==part and r.get('market')=='TOTAL' and r.get('probability_scope')=='REGULATION_ONLY']
            quote=reference(quotes) if quotes else None
            suffix=(' · '+n(quote['line'])+' ('+book(quote)+') → '+outcome(quote)+' · kayıtlı fiyat') if quote else ' · bağlı NS barem yok'
            periods.append(f'{label}: {n(a)} – {n(b)} | {n(a+b)} | {n(a-b,True)}'+suffix)
    return ['\n'.join(lines),'\n'.join(periods),'🛡 <b>Model / Kaynak</b>\n'+EVIDENCE_NOTE]



def nba_p0_scenario_text(paired):
    """One page, regulation-only, identical MC/QMC random law."""
    lines=['<b>NBA | S0 / S1 / S2 — normal süre</b>',
        'Seçili senaryo: '+html.escape(paired['primary']),
        'S2: '+('KOŞULLU — ana skora alınmadı' if paired['s2_conditional'] else 'güvenlik kapıları kabul edildi'),
        'Ortak seed: '+str(paired['scenarios']['S0']['seed']),
        'Kalibrasyon: YOK. Ev / Dep. / toplam.']
    for label in ('S0','S1','S2'):
        row=paired['scenarios'][label];q=row['qmc'];m=row['mc']
        lines.append(f"<b>{label} QMC</b>: {n(q['home'])} / {n(q['away'])} / {n(q['total'])}")
        lines.append(f"MC: {n(m['home'])} / {n(m['away'])} / {n(m['total'])}")
        for key,labels in [('quarters',('1Ç','2Ç','3Ç','4Ç')),('halves',('1Y','2Y'))]:
            lines.append(' · '.join(f"{lab}: {n(q[key]['home'][i])}/{n(q[key]['away'][i])}/{n(q[key]['home'][i]+q[key]['away'][i])}" for i,lab in enumerate(labels)))
    for key,label in [('delta_historical','S1−S0'),('delta_injury','S2−S1'),('delta_total','S2−S0')]:
        d=paired[key];lines.append(label+': '+ ' / '.join(n(d[k],True) for k in ('home','away','total')))
    if paired['gate']['reasons']:lines.append('Açık kapılar: '+html.escape(', '.join(paired['gate']['reasons'])))
    return '\n'.join(lines)


def nba_p0_assessment_page(wrapper):
    from core.team_identity import digest
    p=wrapper['payload']
    if digest(p)!=wrapper['sha256'] or p['status']!='ISOLATED_CURRENT_ASSESSMENT_NOT_ORIGINAL_FORECAST':
        raise ValueError('P0_ASSESSMENT_RENDER_PIN')
    lines=['<b>AYRI GÜNCEL NBA ADAYI — ilk tahmin değişmedi</b>',
        'Hesap zamanı: '+tsi(p['computed_at_utc']),
        'Kaynak kesiti: '+tsi(p['source_cutoff_utc']),
        nba_p0_scenario_text(p['paired']),
        'Geçmiş benzersiz box: '+str(p['historical_box_count']),
        'Dakikalar: S1 ve S2 takım başına 240; gözlenmemiş oyunculara dakika uydurulmadı.',
        'İlk kayıt SHA: '+p['original_snapshot_sha256'],
        'Aday kayıt SHA: '+wrapper['sha256'],
        'Model SHA: '+p['model_digest'],
        'PDF SHA: '+p['pdf_sha256'],
        'Ayrıştırma SHA: '+p['extraction_sha256'],
        'Kaynak inceleme SHA: '+p['source_review_sha256'],
        'Sürüm SHA: '+p['release_sha'],
        'İlk tahmin başarı istatistiğine dahil değildir.']
    value='\n'.join(lines)
    if len(value.encode('utf-16-le'))//2>3500:raise ValueError('P0_ASSESSMENT_MESSAGE_BUDGET')
    return value


def decision_keyboard(token,*,section=None,page=0,pages=1):
    from telegram import InlineKeyboardButton,InlineKeyboardMarkup
    from hybrid_engine.telegram_premium_ui import keyboard
    rows=[list(row) for row in keyboard(token,section=section,page=page,pages=pages).inline_keyboard]
    rows.insert(-1,[InlineKeyboardButton('🗃 V1 Arşiv',callback_data='zui:'+token+':archive')])
    for i,row in enumerate(rows):
        rows[i]=[InlineKeyboardButton('📈 Piyasa (3)' if b.callback_data=='zui:'+token+':market' else b.text,
                    callback_data=b.callback_data.replace('zui:','zdec:',1)) for b in row]
    # Same eight actions, compact final row; callback IDs are unchanged.
    rows[-2:]=[[InlineKeyboardButton('🗃 V1 Arşiv',callback_data='zdec:'+token+':archive'),
        InlineKeyboardButton('🏠 Özet',callback_data='zdec:'+token+':summary'),
        InlineKeyboardButton('🔄 Kayıtları yenile',callback_data='zdec:'+token+':refresh')]]
    return InlineKeyboardMarkup(rows)


def decision_plain(text):
    import re
    return html.unescape(re.sub(r'<[^>]+>','',text))


def decision_market_rows(entry,now):
    """Extract only the existing bound V3 display rows; never re-price a P0 score."""
    import re
    rows=[]
    values=entry.get('section_pages',{}).get('market',[])
    expiries=entry.get('market_page_valid_until_utc') or []
    if len(expiries)!=len(values) or not entry.get('nba_market_binding'):
        return rows
    for i,value in enumerate(values):
        if 'V3 ARAŞTIRMA ADAYI | ZAMAN DAMGALI FİYAT GÖZLEMİ' not in value:continue
        raw=decision_plain(value)
        if type(expiries[i]) is not int:continue
        title=re.search(r'(?m)^(.+?) · (Toplam sayı|Ev sahibi takım toplamı|Deplasman takım toplamı|Ev sahibi handikabı|Maç sonucu)(?: · ([+-]?[\d.,]+))?$',raw)
        mean=re.search(r'(?m)^Beklenen (?:toplam|ev toplamı|deplasman toplamı|ev farkı): ([+-]?[\d.,]+)$',raw)
        platform=re.search(r'(?m)^Platform: (.+)$',raw)
        if not title or not mean or not platform:continue
        period,kind,line=title.groups()
        try:
            m=float(mean[1].replace(',','.'))
            l=float(line.replace(',','.')) if line is not None else None
        except ValueError:continue
        if kind!='Maç sonucu' and l is None:continue
        delta=None if l is None else m+l if kind=='Ev sahibi handikabı' else m-l
        probability=next((x for x in raw.splitlines() if x.startswith('Ham normal süre: ')),'')
        equal=next((x for x in raw.splitlines() if x.startswith(('Normal süre eşitliği:','Baremle eşit skor:'))),'')
        odds=next((x.removeprefix('Oranlar: ') for x in raw.splitlines() if x.startswith('Oranlar: ')),'')
        scope='Kural eşleşmiş' if 'Kuralı eşleşmiş ham ödeme' in raw else 'Ödeme teyitsiz'
        direction=next((x.split(': ',1)[1] for x in raw.splitlines()
            if x.startswith(('🎯 MODEL YÖNÜ: ','🎯 ARŞİV MODEL YÖNÜ: '))), '')
        mass=next((x.removeprefix('Model olasılığı: ') for x in raw.splitlines()
            if x.startswith('Model olasılığı: ')), '')
        observed=next((x.removeprefix('Fiyata erişim: ') for x in raw.splitlines()
            if x.startswith('Fiyata erişim: ')), '')
        rows.append(dict(period=period,kind=kind,line=l,mean=m,delta=delta,platform=platform[1],
                         direction=direction,mass=mass,observed=observed,
                         probability=probability.removeprefix('Ham normal süre: '),equal=equal,odds=odds,
                         expiry=expiries[i],fresh=now<min(expiries[i],entry['tipoff_utc']) and not entry.get('restored_archive_session'),scope=scope))
    return rows


def decision_short_market(row,*,with_period=True):
    parts={'Maçın tamamı':'MS','İlk yarı':'İY','İkinci yarı':'2Y',
           **{str(i)+'. çeyrek':str(i)+'Ç' for i in range(1,5)}}
    kinds={'Toplam sayı':'Toplam','Ev sahibi takım toplamı':'Ev TT',
           'Deplasman takım toplamı':'Dep TT','Ev sahibi handikabı':'Ev Hcp','Maç sonucu':'Sonuç'}
    label=(parts.get(row['period'],row['period'])+' ' if with_period else '')+kinds.get(row['kind'],row['kind'])
    value=n(row['mean'])
    if row['line'] is not None:
        value+=' vs '+n(row['line'])
    direction=row.get('direction','')
    mass=row.get('mass','')
    # Use the existing model direction; no new probability or selection rule.
    detail=(direction+' '+mass) if direction and mass.startswith('%') else row['probability']
    if row['equal']:detail+=' · '+row['equal'].replace('Normal süre eşitliği: ','Eşit ').replace('Baremle eşit skor: ','İade/Eşit ')
    return '• <b>'+html.escape(label)+'</b>: '+html.escape(value+' ('+row['platform'].split(' · ')[0]+')')+(
        ' → '+html.escape(detail) if detail else ' · olasılık yok')


def decision_unique_market(rows):
    result={}
    for r in rows:result.setdefault((r['period'],r['kind'],r['line'],r['mean']),r)
    return list(result.values())


def decision_top_market(rows):
    # Largest absolute numerical displacement, one row per period/market.
    result={}
    for r in sorted((r for r in rows if r['delta'] is not None),key=lambda r:-abs(r['delta'])):
        result.setdefault((r['period'],r['kind']),r)
    return list(result.values())[:3]


def p0_market_lines(entry,now,*,period=None,top=None):
    rows=entry.get('p0_market_rows') or []
    expiry=entry.get('p0_candidate_valid_until_utc',0)
    fresh=[r for r in rows if now<min(expiry,r['valid_until_utc']) and not entry.get('restored_archive_session')]
    chosen=fresh or rows
    chosen=[r for r in chosen if period=='ALL' or (r['period']==period if period else r['period']!='FULL')]
    if top is not None:
        # A numerical displacement ranking, not a betting recommendation.
        chosen=sorted((r for r in chosen if r['market']!='WINNER'),key=lambda r:-abs(r['delta']))
    labels={'TOTAL':'Toplam','HOME':'Ev TT','AWAY':'Dep TT','HOME_HANDICAP':'Ev Hcp','WINNER':'48 dk sonuç'}
    parts={'FULL':'MS','1Q':'1Ç','2Q':'2Ç','3Q':'3Ç','4Q':'4Ç','1H':'İY','2H':'2Y'}
    result=['<b>P0 '+html.escape(str(entry.get('p0_market_scenario','')))+' — '+('geçerli fiyat gözlemi' if fresh else 'arşiv / geçerli fiyat yok')+'</b>',
        '48 dk ham · ayrıntı: Model / Kaynak.']
    if not chosen:return result+['Bu kapsamda eşleşmiş P0 baremi yok.']
    seen=set()
    for r in chosen:
        key=(r['period'],r['market']) if top is not None else (r['period'],r['market'],r['line'])
        if key in seen:continue
        seen.add(key)
        p=r['probabilities'];kind=r['market']
        u,o=('DEP','EV') if kind in ('WINNER','HOME_HANDICAP') else ('ALT','ÜST')
        signed=kind in ('WINNER','HOME_HANDICAP')
        comparison=n(r['model'],signed)+('' if kind=='WINNER' else ' vs '+n(r['line'],signed))
        detail=u+' '+percent(p['under'])+' / '+o+' '+percent(p['over'])
        if p['push']:detail+=' · Eşit '+percent(p['push'])
        result.append('• '+html.escape(parts.get(r['period'],r['period'])+' '+labels.get(kind,kind)+': '+
            comparison+' ('+r['bookmaker']+') → '+detail))
        if top is not None and len(seen)>=top:break
    return result


def decision_three_market_pages(entry,now):
    """Three bounded mobile views; all source records stay in the original cache."""
    from hybrid_engine.iddaa_v3_references import references, reference_block
    refs=references(entry,now)
    rows=decision_market_rows(entry,now)
    current=[r for r in rows if r['fresh']]
    chosen=decision_unique_market(current or rows)
    status='Güncel fiyat gözlemi' if current else 'Arşiv fiyatı · güncel değil'
    note='48 dk ham frekans · Ödeme/kalibrasyon: Model / Kaynak.'
    a=['📈 <b>Piyasa — Ana Baremler (1/3)</b>','V3 · '+status]
    if chosen and chosen[0]['observed']:a.append('Fiyat erişimi: '+html.escape(chosen[0]['observed'])+' (ilk gösterilen satır)')
    top=decision_top_market(chosen)
    if top:a+=['','<b>⚡ En büyük sayısal farklar (Δ)</b>']+[decision_short_market(r) for r in top]
    a+=['','<b>Maçın tamamı / takım toplamları</b>']
    main=[r for r in chosen if r['period']=='Maçın tamamı']
    for kind in ('Toplam sayı','Ev sahibi handikabı','Ev sahibi takım toplamı','Deplasman takım toplamı','Maç sonucu'):
        group=[r for r in main if r['kind']==kind]
        if not group:continue
        for row in group[:2]:
            a.append(decision_short_market(row))
            if row['odds']:a.append('   Oran: '+html.escape(row['odds']))
        if len(group)>2:a.append('   +'+str(len(group)-2)+' farklı barem · Model / Kaynak')
    main_refs=[r for r in refs if r['period']=='FULL']
    if main_refs:
        a+=['']+reference_block(main_refs)
    elif not main:a.append('Bu V3 kaydına bağlı ana barem veya kapsamı belirli İddaa referansı yok.')
    a+=['',note,'Δ yuvarlak skor farkıdır; avantaj veya güven puanı değildir.']
    b=['🇹🇷 <b>İddaa Programı (2/3)</b>',note]
    iddaa=entry.get('section_pages',{}).get('iddaa',[])
    if iddaa:
        valid=entry.get('iddaa_bulletin_expires_at_utc',0)
        fresh=type(valid) is int and now<min(valid,entry['tipoff_utc']) and not entry.get('restored_archive_session')
        b.append('Güncel okuma' if fresh else 'Arşiv bülteni · güncel değil')
        # Keep the market row and its own probability lines together.
        blocks=[];block=None;seen=set()
        for raw in iddaa:
            for line in decision_plain(raw).splitlines():
                if line.startswith('Son okuma') and line not in seen:
                    b.append(html.escape(line));seen.add(line)
                elif ' · #' in line:
                    block=[line];blocks.append(block)
                elif block is not None and line.startswith(('Normal süre · Model','Uzatma dahil · Model','İlk yarı · Normal süre','Ham simülasyon:','Ham senaryo:')):
                    block.append(line)
        for title,predicate in (('Normal süre / kapsamı teyitsiz',lambda x:'Uzt. Dahil' not in x),
                                ('Uzatma dahil — referans',lambda x:'Uzt. Dahil' in x)):
            selected=[v for v in blocks if predicate(v[0])]
            if not selected:continue
            b+=['','<b>'+title+'</b>']
            for v in selected:
                b.append('• '+html.escape(' | '.join(v)))
    else:b.append('Bülten kaydı yok; mevcut kaynak okuması bekleniyor.')
    c=['📊 <b>Periyot Piyasa (3/3)</b>','V3 · '+status]
    for period in ('1. çeyrek','2. çeyrek','3. çeyrek','4. çeyrek','İlk yarı','İkinci yarı'):
        group=[r for r in chosen if r['period']==period]
        period_key={v:k for k,v in PARTS.items()}.get(period)
        period_refs=[r for r in refs if r['period']==period_key]
        if not group and not period_refs:c.append('• '+period+': bağlı barem yok.');continue
        for kind in dict.fromkeys(r['kind'] for r in group):
            g=[r for r in group if r['kind']==kind]
            c.append(decision_short_market(g[0])+((' · +'+str(len(g)-1)+' alternatif') if len(g)>1 else ''))
        if period_refs:
            c+=reference_block(period_refs)
    c+=['',note]
    def bounded(lines):
        out=[]
        for line in lines:
            if len(('\n'.join(out+[line])).encode('utf-16-le'))//2>3400:
                out.append('Diğer kaynak satırları bu kısa görünümde gösterilmedi.')
                break
            out.append(line)
        return '\n'.join(out)
    if entry.get('p0_market_scenario'):
        a=p0_market_lines(entry,now,period='FULL')+['','<b>Ayrı V3 gözlemleri — P0 değil</b>']+a
        c=p0_market_lines(entry,now)+['','<b>Ayrı V3 gözlemleri — P0 değil</b>']+c
    return [bounded(x) for x in (a,b,c)]


def decision_roster_header(entry,now):
    start=entry['tipoff_utc'];lead=start-now
    window='AÇIK' if 900<lead<=5400 else 'BEKLEMEDE' if lead>5400 else 'KAPALI'
    span='–'.join(datetime.fromtimestamp(start-x,IST).strftime('%H:%M') for x in (5400,900))
    valid=entry.get('p0_candidate_valid_until_utc',0)
    current=type(valid) is int and now<valid and not entry.get('restored_archive_session') and not entry.get('decision_roster_fallback_at_utc') and not entry.get('decision_roster_fallback_missing')
    return ('🏥 <b>Kadro / Sakatlık</b>\n'+span+' TSİ (son hariç) · '+window+
            ' · '+('P0 kaynak geçerli' if current else 'P0 kaynak güncel değil')+' · Katılım teyitsiz.')


def decision_roster_name(value):
    import re
    value=str(value or '').strip()
    if ',' in value:
        last,first=value.split(',',1)
        value=first.strip()+' '+last.strip()
    value=re.sub(r'(?<=[a-z])(?=(?:Jr\.|Sr\.|III|II|IV)$)',' ',value)
    return ' '.join(value.split())


def decision_roster_note(value):
    import re
    value=str(value or '').strip()
    value=re.sub(r'^Injury/Illness\s*-\s*','',value,flags=re.I)
    value=value.replace('GLeague-','G League · ').replace('GLeague','G League').replace('OnAssignment','On Assignment')
    value=re.sub(r'(?<=[a-z])(?=[A-Z])',' ',value)
    value=' · '.join(part.strip() for part in value.split('·') if part.strip())
    return value[:90]


def decision_roster_groups(entry,now):
    """Compact view only. Match the immutable review to exact roster IDs."""
    from hybrid_engine.current_roster import team_key,player_key,STATUS
    teams=entry.get('decision_roster_teams') or {}
    directories=entry.get('decision_roster_directories') or {}
    if len(teams)!=2 or set(teams)!=set(directories):return {},0,False
    for tid in teams:
        d=directories[tid]
        if (d.get('team_id')!=tid or d.get('complete') is not True or d.get('http_status')!=200
                or not isinstance(d.get('players'),list) or not isinstance(d.get('name_to_id'),dict)
                or len(d['players'])!=len(set(d['players']))
                or set(d['players'])!=set(d['name_to_id'].values())):
            return {},0,False
    if set(directories[next(iter(teams))]['players']) & set(directories[next(reversed(teams))]['players']):
        return {},0,False
    grouped={};excluded=0
    for r in entry.get('decision_roster_records') or []:
        if not isinstance(r,dict):
            excluded+=1;continue
        tid=r.get('team_id');pid=r.get('player_id');src=r.get('source')
        if (tid not in teams or not isinstance(pid,str) or src not in ('ESPN','NBA_OFFICIAL_PDF')
                or r.get('status') not in STATUS
                or team_key(str(r.get('team_name') or ''))!=team_key(teams[tid])
                or pid not in directories[tid]['players']
                or directories[tid]['name_to_id'].get(player_key(str(r.get('player_name') or '')))!=pid
                or r.get('identity_status')!=('SOURCE_PLAYER_ID' if src=='ESPN' else 'EXACT_ESPN_ROSTER_MATCH')):
            excluded+=1;continue
        grouped.setdefault((tid,pid),[]).append(r)
    return grouped,excluded,True


def decision_roster_summary(entry,now):
    groups,excluded,bound=decision_roster_groups(entry,now)
    result=[decision_roster_header(entry,now)]
    if entry.get('decision_roster_partial_at_utc'):
        stamp=entry['decision_roster_partial_at_utc']
        result.append('KISMİ KAYNAK GÖZLEMİ · '+tsi(stamp)+' · yaş '+str(max(0,(now-stamp)//60))+' dk · P0 kabulü/katılım teyidi değildir.')
    if entry.get('decision_roster_fallback_missing'):
        result.append('FALLBACK — bu maç için doğrulanabilir önceki kadro kaydı bulunamadı; veri uydurulmadı.')
    if entry.get('decision_roster_fallback_at_utc'):
        result.append('FALLBACK — son arşiv gözlemi: '+tsi(entry['decision_roster_fallback_at_utc'])+' · yaş '+str(max(0,(now-entry['decision_roster_fallback_at_utc'])//60))+' dk; güncel katılım veya skor girdisi değildir.')
    if not bound:
        return '\n'.join(result+['Kimlik bağlı kısa liste yok; mevcut kanıtlar Model / Kaynak bölümünde.'])
    teams=entry['decision_roster_teams']
    status={'Out':'OUT','Day-To-Day':'Day-to-Day'}
    labels={'NBA_OFFICIAL_PDF':'PDF','ESPN':'ESPN'}
    recent=defaultdict(list);older=defaultdict(list)
    for (tid,pid),rows in groups.items():
        def clock(r):
            v=r.get('status_updated_at_utc')
            return v if type(v) is int and 0<v<=now else 0
        # Preserve every distinct source status; matching statuses render once.
        # Older source observations remain visible as older, not independent proof.
        display=next((r for r in rows if r['source']=='ESPN'),rows[0])
        name=decision_roster_name(display['player_name'])
        if ' ' not in name:
            # Prefer the same verified player's already separated PDF name.
            alternative=next((r for r in rows if ',' in r['player_name']),None)
            if alternative:name=decision_roster_name(alternative['player_name'])
        statuses=defaultdict(list);notes=[]
        for r in sorted(rows,key=lambda r:(r['source']!='NBA_OFFICIAL_PDF',-clock(r))):
            src=labels[r['source']]
            if clock(r)==0 or now-clock(r)>86400:src+=' (eski/saat belirsiz)'
            label=status.get(r['status'],r['status'])
            if src not in statuses[label]:statuses[label].append(src)
            note=decision_roster_note(r.get('note'))
            # Suppress word-order/punctuation duplicates, retain differing reasons.
            import re
            key=lambda v:sorted(re.findall(r'\w+',v.casefold()))
            if note and key(note) not in [key(n) for n in notes]:notes.append(note)
        states=' / '.join(label+' ['+'/'.join(sources)+']' for label,sources in statuses.items())
        latest=max(clock(r) for r in rows)
        line='• <b>'+html.escape(name)+'</b> — '+html.escape(states+(' · '+' / '.join(notes[:2]) if notes else ''))
        if latest and now-latest<=86400:
            recent[tid].append(('OUT' not in statuses,name,line))
        else:
            date=datetime.fromtimestamp(latest,IST).strftime('%d.%m') if latest else 'tarih yok'
            older[tid].append(name+' — '+states+' ('+date+')')
    for tid,team in teams.items():
        result+=['','<b>'+html.escape(team)+'</b>']
        result.extend(line for _,_,line in sorted(recent[tid]))
        if older[tid]:
            result.append('Eski/belirsiz: '+html.escape('; '.join(sorted(older[tid]))))
        if not recent[tid] and not older[tid]:result.append('Eşleşmiş durum satırı yok; tam kadro kanıtı değildir.')
    if excluded:result.append('Kimliği/kadrosu eşleşmeyen '+str(excluded)+' ham satır kısa listede gösterilmedi.')
    result.append('Tekil oyuncu: '+str(len(groups))+' · Ayrıntılı kaynak ve varsa S1/S2 kanıtları Model / Kaynak bölümünde.')
    value='\n'.join(result)
    if len(value.encode('utf-16-le'))//2>3500:
        return decision_roster_header(entry,now)+'\nKısa liste mesaj sınırını aştı; ayrıntılı kanıtlar Model / Kaynak bölümünde.'
    return value


def decision_audit_clock_lines(values):
    """Compact exact archived clock bindings without changing the cutoff."""
    import re
    seen=set(); lines=[]
    for value in values:
        for line in decision_plain(value).splitlines():
            if not line.startswith('ESPN/arşiv UTC:') or line in seen:continue
            seen.add(line)
            m=re.fullmatch(r'ESPN/arşiv UTC: (\S+) \| Sağlayıcı UTC: (\S+) \| Fark: ([+-]?\d+) sn \| Maç öncesi son sınır UTC: (\S+)',line)
            try:
                if m is None:raise ValueError('CLOCK_FORMAT')
                a,b,end=(datetime.fromisoformat(m[i].replace('Z','+00:00')) for i in (1,2,4))
                if any(v.utcoffset() is None for v in (a,b,end)) or (b-a).total_seconds()!=int(m[3]):
                    raise ValueError('CLOCK_DELTA')
                delta=int(m[3])
                lines.append('Saat farkı: '+('+' if delta>0 else '')+str(delta)+' sn · ESPN '+a.astimezone(IST).strftime('%d.%m %H:%M:%S')+
                    ' / sağlayıcı '+b.astimezone(IST).strftime('%d.%m %H:%M:%S')+
                    ' · kayıtlı son sınır '+end.astimezone(IST).strftime('%d.%m %H:%M:%S')+' TSİ')
            except (ValueError,OverflowError):
                lines.append('Saat bağı: tutarsız/okunamadı; tam kaynak izi arşivde.')
    if len(seen)>1:lines.insert(0,'Birden fazla saat bağı gözlendi; kayıtlar birleştirilmedi.')
    return list(dict.fromkeys(lines))


def decision_audit_overview(values,*,blocked=None,original=None,candidate=None):
    """Short read-only view; unabridged evidence remains in the archive."""
    lines=['🛡 <b>Model / Kaynak — denetim özeti</b>']
    if candidate is None:lines.append('P0: yayımlanmadı — '+html.escape(str(blocked or 'VERİ BEKLENİYOR')[:240]))
    if original:
        lines.append('V1 ilk kayıt: '+tsi(original['prediction_generated_at_utc'])+
            ' · model SHA '+html.escape(original['model_digest'][:16]))
    lines.append('48 dk ham model · NOT_CALIBRATED.')
    lines.append(EVIDENCE_NOTE)
    prefixes=('Güncel model hesap engeli:', 'Aday model:', 'Aday kayıt SHA:', 'Skor üretimi:',
        'Model eğitim kesiti:', 'The Odds API:', 'API-Basketball:', 'Kota (sağlayıcı yanıtı):',
        'Kabul edilen satır sayıları:', 'Sorgulandığı halde dönmeyen türler:',
        'Oyuncu performans baremleri', 'Kaynak hata sınıfı:', 'Sezon denetimi:', 'Sağlayıcı sezon değeri:',
        'Doğrulanmış fikstür:', 'Orijinal kayıtlı fikstür URL’si')
    selected=[]
    for value in values:
        for line in decision_plain(value).splitlines():
            line=line.strip()
            if line.startswith(prefixes) and line not in selected:selected.append(line)
    lines.extend(html.escape(line) for line in selected)
    clocks=decision_audit_clock_lines(values)
    lines.extend(html.escape(line) for line in clocks)
    if not clocks:
        modes=list(dict.fromkeys(line.strip() for v in values for line in decision_plain(v).splitlines() if line.startswith('Saat bağı:')))
        lines.extend(html.escape(line) for line in modes)
    lines.extend(['Ödeme/uzatma kuralı doğrulanmadan kontrat getirisi ve karşılaştırılabilir avantaj yayımlanmaz.',
        'V1, V3 ve P0 ayrı kayıtlardır. Tam kaynak, fiyat ve SHA izi: V1 Arşiv.'])
    return '\n'.join(lines)


def decision_compact_summary(summary,entry,original,candidate,blocked):
    import re,time
    now=int(time.time())
    raw=decision_plain(summary)
    score=re.search(r'Ev ([\d,]+)\s+·\s+Deplasman ([\d,]+)',raw)
    total=re.search(r'Beklenen toplam\s+([\d,]+)',raw)
    band=re.search(r'Orta %50 aralık\s+([^\n]+)',raw)
    model=re.search(r'(?m)^Kayıtlı V3 · (.+)$',raw)
    rows=[r for r in decision_market_rows(entry,now) if r['fresh']]
    header=['🏀 <b>'+html.escape(original['home']['official_name']+' – '+original['away']['official_name'])+'</b>',
        'NBA · '+tsi(original['fixture_start_utc'])+' · Normal süre (48 dk)','']
    if candidate is not None:
        p=candidate['payload'];paired=p['paired'];q=paired['scenarios'][paired['primary']]['qmc']
        scores=[paired['scenarios'][k]['qmc']['total'] for k in ('S0','S1','S2')]
        dist=p.get('primary_distribution') or {}
        band=dist.get('intervals',{}).get('markets',{}).get('TOTAL')
        mass=dist.get('winner')
        band_text=' (%50: '+n(band['p25'])+'–'+n(band['p75'])+')' if band else ' · %50 bant kayıtlı değil'
        win_text=('48 dk: EV '+percent(mass[0])+' · Eşit '+percent(mass[1])+' · DEP '+percent(mass[2])
            if mass else '48 dk olasılık: bu P0 paketinde yok.')
        lines=header+['Ev <b>'+n(q['home'])+'</b>  ·  Dep <b>'+n(q['away'])+'</b>',
            'Beklenen toplam <b>'+n(q['total'])+'</b>'+band_text,
            'Ev farkı '+n(q['home']-q['away'],True)+' (teorik Ev Hcp '+n(q['away']-q['home'],True)+')',
            win_text,'',
            '<b>🧬 Model katmanları — P0</b>',
            'S0 '+n(scores[0])+' · S1 '+n(scores[1])+' (Δ '+n(scores[1]-scores[0],True)+')',
            'S2 '+n(scores[2])+' (Δ '+n(scores[2]-scores[1],True)+') · '+('KOŞULLU' if paired['s2_conditional'] else 'KABUL'),
            'Seçili: '+paired['primary']+' · P0 fiyat satırı: '+str(len(p.get('p0_market',{}).get('rows',[])))+'.',
            'Güncel hesap: '+tsi(p['computed_at_utc']),'Kaynak kesiti: '+tsi(p['source_cutoff_utc'])]
        title='📈 Ayrı V3 fiyat farkları — P0 değil'
        if p.get('p0_market',{}).get('rows'):
            # This static summary is an immutable calculation-time observation,
            # not an assertion of quote freshness on a later button click.
            market_view=p0_market_lines(entry,now,period='ALL',top=3)
            lines+=['','<b>📈 P0 — hesap anındaki fiyat farkları</b>']+market_view[1:]
            title=None
    elif score and total and band and model:
        h,a=(float(x.replace(',','.')) for x in score.groups())
        lines=header+['Ev <b>'+score[1]+'</b>  ·  Dep <b>'+score[2]+'</b>',
            'Beklenen toplam <b>'+total[1]+'</b> (%50: '+html.escape(band[1])+')',
            'Ev farkı ≈ '+n(h-a,True)+' (teorik Ev Hcp '+n(a-h,True)+')']
        winner=next((r for r in rows if r['period']=='Maçın tamamı' and r['kind']=='Maç sonucu'),None)
        lines.append('48 dk: '+html.escape(winner['probability']+' · '+winner['equal']) if winner else '48 dk olasılık: geçerli bağlı kayıt yok.')
        lead=original['fixture_start_utc']-now
        window='AÇIK — kaynak kabulü gerekli' if 900<lead<=5400 else 'BEKLEMEDE' if lead>5400 else 'KAPALI'
        lines+=['','<b>🧬 Model katmanları</b>','V3 takım modeli '+total[1]+' · Oyuncu etkisi yok.',
            'S0/S1: canlı P0 adayı yayımlanmadı.',
            'S2: '+window+' · '+datetime.fromtimestamp(original['fixture_start_utc']-5400,IST).strftime('%H:%M')+'–'+
                datetime.fromtimestamp(original['fixture_start_utc']-900,IST).strftime('%H:%M')+' TSİ',
            'Neden: '+html.escape(str(blocked or 'Kaynak bekleniyor')[:240]),
            'V3 kayıt: '+html.escape(model[1])]
        title='📈 Öne çıkan V3 sayısal farkları'
    else:
        # V1 values come only from the immutable original snapshot.
        p=original['prediction']
        issue=re.search(r'(?m)^Güncel model hesap engeli: (.+)$',raw)
        lines=header+['<b>GÜNCEL TAHMİN YAYIMLANMADI</b>',
            'V3: '+html.escape(issue[1] if issue else 'Güncel kayıt doğrulanmadı'),
            'P0: '+html.escape(str(blocked or 'Kaynak bekleniyor')[:240]),
            '', '<b>V1 İLK TAHMİN — yalnız arşiv</b>',
            'Ev '+n(p['home'])+' · Dep '+n(p['away'])+' · Toplam '+n(p['total']),
            'Ev farkı '+n(p['margin'],True)+' · İlk kayıt '+tsi(original['prediction_generated_at_utc']),
            'Oyuncu etkili güncel skor yok. Kalibrasyon yok.',
            'Aralıklar, piyasa ve tam kaynak izi ilgili düğmelerde.']
        return '\n'.join(lines)
    if 'Model eğitim kesiti 6 saatten eski' in raw:lines.append('⚠️ Model eğitim kesiti 6 saatten eski.')
    if title is not None:
        lines+=['','<b>'+title+'</b>']
        top=decision_top_market(rows)
        lines.extend(decision_short_market(r) for r in top)
        if not top:lines.append('Geçerli bağlı fiyat yok; arşiv Piyasa sekmesinde.')
    lines+=['','V1 ilk: '+tsi(original['prediction_generated_at_utc']),
            'Ham model · ayrıntı: Model / Kaynak.']
    return '\n'.join(lines)


def _compact_quantile_display(groups):
    """Round only the V3 mobile presentation; never mutate numeric receipts."""
    import re
    from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
    num=r'[+-]?\d{1,9}(?:[,.]\d{1,12})?'
    def integer(value):
        if re.fullmatch(num,value.strip()) is None:
            raise ValueError('V3_DISPLAY_QUANTILE_INVALID')
        return str(int(Decimal(value.strip().replace(',','.')).to_integral_value(
            rounding=ROUND_HALF_UP)))
    try:
        result=[integer(groups[0])]
        for interval in groups[1:]:
            match=re.fullmatch(r'\s*('+num+r')\s*[–-]\s*('+num+r')\s*',interval)
            if match is None:return None
            result.append(integer(match[1])+'–'+integer(match[2]))
        return ' · '.join(result)
    except (ValueError,InvalidOperation,IndexError,TypeError):
        return None


def decision_compact_v3_panels(entry,now):
    """Only condense complete existing same-clock V3 panels, never fill gaps."""
    import re
    sections=entry.get('section_pages',{})
    period=decision_plain('\n'.join(sections.get('period',[])))
    ranges=decision_plain('\n'.join(sections.get('ranges',[])))
    clock=re.findall(r'(?m)^Kayıtlı V3 · (.+)$',period+'\n'+ranges)
    if not clock or len(set(clock))!=1 or 'İLK V1' in period+ranges:return {}
    labels=('1. çeyrek','2. çeyrek','3. çeyrek','4. çeyrek','İlk yarı','İkinci yarı')
    pl=['📊 <b>Periyotlar — V3</b>','Ev – Dep · Toplam / barem']
    rows=[r for r in decision_market_rows(entry,now) if r['fresh'] and r['kind']=='Toplam sayı']
    for label in labels:
        score=re.search(r'(?m)^'+re.escape(label)+r'\s+([\d,]+)\s+–\s+([\d,]+)\s+·\s+([\d,]+)$',period)
        if not score:return {}
        group=decision_unique_market([r for r in rows if r['period']==label])
        suffix=' | geçerli bağlı barem yok'
        if group:
            chosen=sorted(group,key=lambda r:(-r['expiry'],r['platform'],r['line']))[0]
            detail=(chosen['direction']+' '+chosen['mass']) if chosen['direction'] and chosen['mass'].startswith('%') else chosen['probability'] or 'olasılık yok'
            suffix=' | '+n(chosen['line'])+' ('+chosen['platform'].split(' · ')[0]+') → '+detail
            if len(group)>1:suffix+=' · +'+str(len(group)-1)+' alternatif'
        pl.append('• <b>'+label+'</b> '+html.escape(score[1]+' – '+score[2]+' · '+score[3]+suffix))
    rl=['🎯 <b>Sayı aralıkları — V3</b>','Medyan · %50 / %80 / %90']
    for label in ('Maç toplamı','Ev sahibi','Deplasman','Ev farkı',*labels):
        row=re.search(r'(?m)^'+re.escape(label)+r' · Medyan ([^\n]+)\nOrta %50\s+([^\n]+)\n%80\s+(.+?)\s+·\s+%90\s+([^\n]+)$',ranges)
        if not row:return {}
        displayed=_compact_quantile_display(row.groups())
        if displayed is None:return {}
        rl.append('• <b>'+label+'</b> '+html.escape(displayed))
    warning='Kayıtlı V3 · '+html.escape(clock[0])+'\nHam simülasyon · Kalibrasyon yok.'
    if 'Model eğitim kesiti 6 saatten eski' in period+ranges:warning+='\n⚠️ Model eğitim kesiti 6 saatten eski.'
    return {'period':'\n'.join(pl+['',warning]),'ranges':'\n'.join(rl+['',warning])}


def nba_p0_mobile_report(response,state,chat_id,*,candidate=None,blocked=None):
    """Presentation only: one summary and immutable, paginated evidence tabs.

    Keep the underlying V1/V3 cache data, market scope and clocks. P0 has no
    bound price or interval payload; never borrow either from a different model.
    """
    import json,secrets,time
    from pathlib import Path
    from core.team_identity import digest
    from hybrid_engine.telegram_premium_ui import cache_report,keyboard,compact_summary,detail_sections
    original=response['snapshot']
    cache=state['premium_reports']
    prior=None
    markup=response.get('reply_markup')
    if markup:
        try:
            token=markup.inline_keyboard[0][0].callback_data.split(':')[1]
            prior=cache.get(token)
        except (AttributeError,IndexError,TypeError,ValueError):pass
    if prior and prior.get('chat_id')!=chat_id:
        raise ValueError('P0_MOBILE_CHAT_BINDING')
    if prior is None:
        summary=compact_summary(original,None,replayed=response.get('new_record') is False)
        sections=detail_sections(response.get('html_parts') or [response['html']],
            'Piyasa: bu kayda bağlı doğrulanmış barem yok.')
        prior=dict(summary=summary,sections=sections,section_pages={
            k:split_blocks(v.splitlines(),limit=3000) for k,v in sections.items()},
            chat_id=chat_id,tipoff_utc=original['fixture_start_utc'],quote_valid_until_utc=None)
    entry=dict(prior,sections=dict(prior['sections']),
        section_pages={k:list(v) for k,v in prior['section_pages'].items()})
    old_summary=entry['summary']
    def pages(key,values):
        values=list(values)
        if not values or any(len(v.encode('utf-16-le'))//2>3500 for v in values):
            raise ValueError('P0_MOBILE_PAGE_BUDGET')
        entry['section_pages'][key]=values
        entry['sections'][key]='\n\n'.join(values)
    def existing(key):
        return entry['section_pages'].get(key) or split_blocks(entry['sections'].get(key,'Veri yok.').splitlines(),limit=3000)
    def extra(text):
        return split_blocks(text.splitlines(),limit=3000)
    clock='İlk V1 üretim: '+tsi(original['prediction_generated_at_utc'])
    archive_note=clock+'\nİlk kayıt SHA: '+digest(original)+'\nİlk model SHA: '+original['model_digest']
    if 'archive' not in entry['sections']:
        pages('archive',extra('<b>V1 İLK TAHMİN — DEĞİŞMEZ ARŞİV</b>\n'+old_summary)+
            [v for k in ('period','ranges','market') for v in existing(k)])
    archive=list(existing('archive'))
    raw_audit=list(existing('audit'))
    archive.extend(['<b>TAM MODEL / KAYNAK İZİ — ARŞİV</b>']+raw_audit)
    # Existing V1 archives may predate the current V3/native price pages.
    # Preserve each current raw page once, with its original clock and SHA.
    raw_market=list(existing('market'))
    missing=[v for v in dict.fromkeys(raw_market) if v not in archive]
    if missing:archive.extend(['<b>AYRI PİYASA KAYNAK İZİ — ARŞİV</b>']+missing)
    result=dict(response)
    if candidate is None:
        # Never present a stale review as a fresh candidate or model input.
        auto=response.get('p0_auto_source') or {}
        fallback=auto.get('fallback_review_sha256')
        if auto.get('fallback_display_only') and not fallback:
            entry['decision_roster_fallback_missing']=True
        if auto.get('fallback_display_only') and isinstance(fallback,str) and len(fallback)==64 and all(c in '0123456789abcdef' for c in fallback):
            rp=Path(state['nba_p0_archive_root'])/'roster'/('review-'+fallback+'.json')
            if not rp.is_symlink() and rp.is_file() and rp.stat().st_size<=1024*1024:
                w=json.loads(rp.read_text());v=w['payload']
                from hybrid_engine.p0_automatic_sources import matches_original
                if w['sha256']==fallback==digest(v) and matches_original(v,original):
                    entry['decision_roster_records']=v['records']
                    entry['decision_roster_teams']={str(original[s]['provider_id']):original[s]['official_name'] for s in ('home','away')}
                    entry['decision_roster_directories']=v.get('directory_witnesses',{})
                    entry['decision_roster_fallback_at_utc']=v['observed_at_utc']
        # Independently collected directory evidence can support a partial
        # source display, not the P0 model. Bind both immutable receipts.
        if not entry.get('decision_roster_fallback_at_utc'):
            rp_pin=auto.get('display_review_sha256');dp_pin=auto.get('display_directory_sha256')
            def valid_pin(pin):return isinstance(pin,str) and len(pin)==64 and all(c in '0123456789abcdef' for c in pin)
            if valid_pin(rp_pin) and valid_pin(dp_pin):
                root=Path(state['nba_p0_archive_root'])
                rp=root/'roster'/('review-'+rp_pin+'.json');dp=root/'receipts'/('nba-p0-directory-'+dp_pin+'.json')
                if all(not f.is_symlink() and f.is_file() and f.stat().st_size<=1024*1024 for f in (rp,dp)):
                    w=json.loads(rp.read_text());v=w['payload'];d=json.loads(dp.read_text())
                    from hybrid_engine.p0_automatic_sources import matches_original
                    if (w['sha256']==rp_pin==digest(v) and matches_original(v,original)
                        and digest(d)==dp_pin and d.get('format')=='NBA_P0_DIRECTORY_EVIDENCE_V1'
                        and d.get('source_review_sha256')==rp_pin and d.get('fixture_id')==original['fixture_id']
                        and type(v.get('observed_at_utc')) is int and 0<v['observed_at_utc']<=d.get('observed_at_utc',0)<=int(time.time())):
                        entry['decision_roster_records']=v.get('records',[])
                        entry['decision_roster_teams']={str(original[s]['provider_id']):original[s]['official_name'] for s in ('home','away')}
                        entry['decision_roster_directories']=d.get('directories',{})
                        _,_,bound=decision_roster_groups(entry,int(time.time()))
                        if bound:
                            entry['decision_roster_partial_at_utc']=v['observed_at_utc']
                            entry.pop('decision_roster_fallback_missing',None)
        from hybrid_engine.fail_closed_reason import background_notice, line
        diagnostic=dict(auto,status='ABSTAIN',diagnostic_source_status=auto.get('status'),diagnostic_exception_codes=response.get('p0_diagnostic_exception_codes') or [])
        if not diagnostic.get('reason'):diagnostic['reason']=blocked
        note='P0 güncel aday: yayımlanmadı — '+html.escape(str(blocked or 'VERİ BEKLENİYOR')[:240])+'\n'+html.escape(line(background_notice(diagnostic)))
        summary=old_summary+'\n\n'+note+'\n'+clock
        if len(summary.encode('utf-16-le'))//2>3500:
            summary=('🏀 <b>'+html.escape(original['home']['official_name'])+' – '+
                html.escape(original['away']['official_name'])+'</b>\n'+note+'\n'+clock+
                '\nMevcut ayrı model özeti: Model / Kaynak düğmesinde.')
        pages('archive',archive+extra(archive_note+'\nGüncel P0 adayı yayımlanmadı.'))
    else:
        p=candidate['payload'];paired=p['paired']
        canonical=nba_p0_assessment_page(candidate)
        if p['original_snapshot_sha256']!=digest(original):
            raise ValueError('P0_MOBILE_ORIGINAL_BINDING')
        computed=tsi(p['computed_at_utc']);source=tsi(p['source_cutoff_utc'])
        valid=paired['source_valid_until_utc']
        if int(time.time())>=min(valid,p['fixture_start_utc']-900):
            raise ValueError('P0_MOBILE_CANDIDATE_EXPIRED')
        primary=paired['primary'];q=paired['scenarios'][primary]['qmc']
        lines=['🏀 <b>'+html.escape(original['home']['official_name'])+' – '+
            html.escape(original['away']['official_name'])+'</b>',
            'NBA · '+tsi(original['fixture_start_utc'])+' · Normal süre',
            '<b>GÜNCEL AYRI P0 ADAYI</b> · '+primary,
            'Ev '+n(q['home'])+' · Dep. '+n(q['away'])+' · <b>Toplam '+n(q['total'])+'</b>',
            'Ev farkı '+n(q['home']-q['away'],True),
            'S0 / S1 / S2 toplam: '+' / '.join(n(paired['scenarios'][k]['qmc']['total']) for k in ('S0','S1','S2')),
            'S2: '+('KOŞULLU — seçili skora alınmadı' if paired['s2_conditional'] else 'kabul kapıları geçti'),
            clock,'Güncel P0 hesap: '+computed,'Kaynak kesiti: '+source,
            'P0 fiyat ve aralık eşleşmesi yok; güven endeksi yok.',
            'Ayrı V1/V3 baremleri: Piyasa düğmesinde.']
        # Preserve already-bound single/multiple line headline wording, but
        # explicitly identify its separate model, never attach it to P0.
        if '📈 <b>Piyasa gözlemi</b>' in old_summary:
            snippet=old_summary.split('📈 <b>Piyasa gözlemi</b>',1)[1].split('\n\n',1)[0]
            lines.append('📈 <b>Ayrı önceki model / tekil barem</b>'+snippet)
        elif 'Birden fazla maç toplamı baremi' in old_summary:
            lines.append('📈 Ayrı önceki model: birden fazla maç toplamı baremi; tümü Piyasa sekmesinde.')
        if '📊 <b>Periyot / piyasa · normal süre</b>' in old_summary:
            snippet=old_summary.split('📊 <b>Periyot / piyasa · normal süre</b>',1)[1].split('\n\n',1)[0]
            if len(snippet.encode('utf-16-le'))//2<=1000:
                lines.append('📊 <b>Ayrı önceki model / periyot baremleri</b>'+snippet)
        lines.append('Aday SHA: '+candidate['sha256'])
        summary='\n'.join(lines)
        from hybrid_engine.fail_closed_reason import candidate_notices, line
        notices=candidate_notices(candidate,asof_utc=int(time.time()))
        pages('audit',[canonical]+extra('\n'.join(html.escape(line(v)) for v in notices)))
        pages('period',extra(nba_p0_scenario_text(paired))+['<b>AYRI ÖNCEKİ MODEL — P0 DEĞİL</b>']+existing('period'))
        distribution=p.get('primary_distribution') or {}
        if distribution and distribution.get('scenario')==primary:
            bands=distribution['intervals']['markets']
            names={'TOTAL':'Maç','HOME':'Ev','AWAY':'Dep','MARGIN':'Ev farkı',
                '1Q':'1Ç','2Q':'2Ç','3Q':'3Ç','4Q':'4Ç','1H':'İY','2H':'2Y'}
            values=['🎯 <b>P0 '+primary+' — Sayı aralıkları</b>',
                'Medyan · %50 / %80 / %90 · Ham normal süre']
            for key,name in names.items():
                band=bands[key]
                values.append('• '+name+' '+n(band['p50'])+' · '+ ' / '.join(
                    n(band[lo])+'–'+n(band[hi]) for lo,hi in (('p25','p75'),('p10','p90'),('p05','p95'))))
            values+=['Kalibrasyon ve gerçek kapsama doğrulanmadı.','QMC örnek SHA: '+distribution['intervals']['sample_sha256']]
            pages('ranges',['\n'.join(values)])
            market=p.get('p0_market') or {}
            if market.get('sample_sha256')==distribution['intervals']['sample_sha256'] and market.get('scenario')==primary:
                entry['p0_market_rows']=market.get('rows',[])
                entry['p0_market_scenario']=primary
        else:
            pages('ranges',['<b>P0 ARALIKLARI</b>\nBu adayın kayıtlı paketinde aralık dağılımı yok. Aşağıdaki aralıklar ayrı önceki modele aittir; P0 olarak kullanılamaz.']+existing('ranges'))
        # Market pages retain their original expiry array and provider binding.
        # Do not insert a page into that array or rewrite any price/score.
        pages('archive',archive+extra('<b>İLK V1 / AYRI GÜNCEL P0 BAĞI</b>\n'+archive_note+
            '\nGüncel P0 hesap: '+computed+'\nAday SHA: '+candidate['sha256']+
            '\nS0/S1/S2 (ayrı P0 toplamı): '+' / '.join(n(paired['scenarios'][k]['qmc']['total']) for k in ('S0','S1','S2'))+
            '\nSeçili: '+primary+' · S2 '+('koşullu' if paired['s2_conditional'] else 'kabul edilmiş')+
            '\nAyrıntılar Model / Kaynak düğmesinde. İlk tahmin değişmedi.'))
        # Reopen the exact immutable review for display-only player labels.
        rp=Path(state['nba_p0_archive_root'])/'roster'/('review-'+p['source_review_sha256']+'.json')
        if rp.is_symlink() or not rp.is_file() or rp.stat().st_size>1024*1024:
            raise ValueError('P0_MOBILE_REVIEW_FILE')
        review=json.loads(rp.read_text())
        if review['sha256']!=p['source_review_sha256'] or digest(review['payload'])!=review['sha256'] or review['payload']['fixture_id']!=p['fixture_id']:
            raise ValueError('P0_MOBILE_REVIEW_PIN')
        entry['decision_roster_records']=review['payload']['records']
        # Identity evidence is copied for rendering only, not altered.
        entry['decision_roster_teams']={str(original[side]['provider_id']):original[side]['official_name']
            for side in ('home','away')}
        entry['decision_roster_directories']=review['payload'].get('directory_witnesses',{})
        groups,_,bound=decision_roster_groups(entry,int(time.time()))
        observations=groups if bound else {}
        roster=['🏥 <b>P0 KADRO / SAKATLIK — AYRI SENARYO</b>',
            clock,'Güncel hesap: '+computed,'Kaynak kesiti: '+source,
            'S0 takım · S1 tarihsel rotasyon · S2 koşullu güncel rotasyon',
            'QMC toplamları S0/S1/S2: '+' / '.join(n(paired['scenarios'][k]['qmc']['total']) for k in ('S0','S1','S2')),
            'Seçili: '+primary+' · S2 '+('koşullu' if paired['s2_conditional'] else 'kabul edilmiş'),
            'İki kaynakta OUT eşleşmesi, bağımsız katılım kabulü değildir.',
            'Açık kapılar: '+html.escape(', '.join(paired['gate']['reasons']) or 'Yok')]
        for side in ('home','away'):
            hist=p['historical_minutes'][side];cur=p['conditional_minutes'][side]
            roster.append('\n<b>'+html.escape(original[side]['official_name'])+'</b> · S1 '+n(sum(hist.values()))+
                ' → S2 '+n(sum(cur.values()))+' dk')
            for pid in sorted(set(hist)|set(cur)):
                rr=observations.get((str(original[side]['provider_id']),pid),[])
                label=html.escape(decision_roster_name(p.get('directory_player_labels',{}).get(side,{}).get(pid) or (rr[0]['player_name'] if rr else pid)))
                statuses=' / '.join(html.escape(str(v['source'])+': '+str(v['status'])) for v in rr)
                notes=[]
                if pid in p['confirmed_absences'][side]:notes.append('iki kaynak OUT')
                if pid in p['official_only_out']:notes.append('yalnız resmî OUT — koşullu')
                if pid in p['unseen_current_roster_players'][side]:notes.append('tarihsel rol gözlenmedi')
                roster.append(label+' ['+html.escape(pid)+']: '+n(hist.get(pid,0))+' → '+n(cur.get(pid,0))+' dk'+
                    (' · '+statuses if statuses else '')+(' · '+', '.join(notes) if notes else ''))
        audit_minutes=p.get('rotation_extrapolation_audit') or {}
        for side in ('home','away'):
            flags=audit_minutes.get(side,[])
            if flags:
                roster.append('\n<b>'+html.escape(original[side]['official_name'])+' — koşullu dakika aşımı</b>')
                for flag in flags:
                    pid=flag['player_id'];rr=observations.get((str(original[side]['provider_id']),pid),[])
                    label=decision_roster_name(p.get('directory_player_labels',{}).get(side,{}).get(pid) or (rr[0]['player_name'] if rr else pid))
                    old=flag.get('historical_max')
                    roster.append(html.escape(label+': '+('gözlenen en yüksek '+n(old) if old is not None else 'geçmiş rol yok')+
                        ' → '+n(flag['conditional_minutes'])+' dk · '+flag['reason']))
                roster.append('Aşım denetimi araştırma uyarısıdır; gerçek dakika veya S2 kabulü değildir.')
        capacity=p.get('rotation_capacity_research') or {}
        for side in ('home','away'):
            if side not in capacity:continue
            roster.append('\n<b>'+html.escape(original[side]['official_name'])+' — tarihsel tavanlı alternatif</b>')
            for scenario in ('S1','S2'):
                alternative=capacity[side][scenario]
                roster.append(scenario+' · Gözlenen toplam kapasite '+n(alternative['capacity_minutes'])+' dk')
                if alternative['minutes'] is None:
                    roster.append('Yetersiz kapasite: '+n(alternative['missing_minutes'])+' dk · dağıtım yapılmadı.')
                    continue
                for pid,minute in sorted(alternative['minutes'].items(),key=lambda x:-x[1]):
                    if minute<=0:continue
                    name=p.get('directory_player_labels',{}).get(side,{}).get(pid,pid)
                    roster.append(html.escape(decision_roster_name(name))+': '+n(minute)+' dk · geçmiş tavan '+n(alternative['caps'][pid]))
            roster.append('Alternatif araştırma; seçili skor hesabına uygulanmadı.')
        proof=p.get('gate_evidence') or {}
        if proof:
            roster+=['','<b>Teknik kaynak kanıtı / kabul ayrımı</b>',
                'PDF SHA + ayrıştırılmış satırların tekrar eşleşmesi: '+str(proof['exact_official_and_espn_row_replay']),
                'Native maç ve iki takım eşleşmesi: '+str(proof['exact_native_fixture_and_ordered_team_pair_replayed']),
                'PDF maç saati niteliği: '+html.escape(', '.join(proof['pdf_clock_precisions'])),
                'Tam rapor: '+str(proof['full_report_completeness_verified'])+
                ' · Bağımsız statü sayısı: '+str(proof['independent_status_verified_count']),
                'Tam dakika paketi: '+str(proof['full_minute_packet_present']),
                'Dakika engeli: '+html.escape(str(proof['minute_packet_blocker'] or 'yok'))]
        # Separate stored section survives optional roster observation refreshes.
        pages('p0_roster',extra('\n'.join(roster)))
        entry['p0_candidate_valid_until_utc']=min(valid,p['fixture_start_utc']-900)
        entry['p0_candidate_source_cutoff_utc']=p['source_cutoff_utc']
        entry['p0_candidate_page_sha256']=digest(canonical)
        entry['p0_candidate_sha256']=candidate['sha256']
        result['nba_p0_current_assessment']=candidate
        # Runtime diagnostics must identify the displayed P0 card, not the
        # underlying V3 reference. This is presentation metadata only.
        result['presented_model']=dict(role='P0_CURRENT_ASSESSMENT',version=p['model_version'],
            projection_sha256=candidate['sha256'],generated_at_utc=p['computed_at_utc'],
            valid_until_utc=entry['p0_candidate_valid_until_utc'],score_inputs=dict(
                player_minutes='HISTORICAL_ROTATION' if primary=='S1' else 'CONDITIONAL_ROTATION',
                injuries='HELD_CONDITIONAL' if paired['s2_conditional'] else 'ACCEPTED'))
        result['p0_mobile_card']=True
    # Preserve canonical P0 page for delivery SHA binding. All raw audit
    # and original market pages remain available in the archive.
    head=list(existing('audit'))[:1] if candidate is not None else []
    overview=decision_audit_overview([old_summary,*raw_audit,*raw_market],
        blocked=blocked,original=original,candidate=candidate)
    pages('audit',head+extra(overview))
    summary=decision_compact_summary(summary,entry,original,candidate,blocked)
    now=int(time.time())
    summary=decision_add_evidence(summary,entry,original,candidate,now)
    if candidate is None:
        for key,value in decision_compact_v3_panels(entry,now).items():
            pages(key,[value])
    if candidate is not None:
        p=candidate['payload'];primary=p['paired']['primary'];q=p['paired']['scenarios'][primary]['qmc']
        entry['decision_p0_primary']=primary
        entry['decision_p0_period_scores']={str(i+1)+suffix:[q[key][s][i] for s in ('home','away')]
            for key,suffix,count in (('quarters','Q',4),('halves','H',2)) for i in range(count)}
        pages('period',[decision_p0_periods(entry,now),*existing('period')])
    if len(summary.encode('utf-16-le'))//2>3500:raise ValueError('P0_MOBILE_SUMMARY_BUDGET')
    entry['decision_card']=True
    entry['decision_fixture']=dict(league='NBA',fixture_id=original['fixture_id'],
        day=datetime.fromtimestamp(original['fixture_start_utc'],IST).date().isoformat(),
        home=original['home']['official_name'],away=original['away']['official_name'])
    entry['decision_original_sha256']=digest(original)
    entry['summary']=summary
    token=secrets.token_hex(6)
    cache_report(cache,token,entry)
    result.update(html=summary,html_parts=[summary],reply_markup=decision_keyboard(token),
        compact_candidate_summary=True,p0_mobile_card=True,p0_mobile_token=token)
    return result


def compact_report(report):
    if report.get('p0_mobile_card'):
        if not report.get('reply_markup') or report.get('html_parts')!=[report.get('html')]:
            raise ValueError('P0_MOBILE_CARD_BINDING')
        return report
    p=report.get('snapshot') or {}
    if (report.get('status')!='ANALYSIS_OK' or
        not str(p.get('model_version','')).endswith('_V5') or
        not all(k in p for k in ('prediction','home','away','fixture_start_utc','league'))):
        return report
    parts=score_cards(p,report.get('new_record') is True)
    paired=(p['prediction'].get('components') or {}).get('nba_p0_scenarios')
    if paired:
        from core.team_identity import digest
        parts.append(nba_p0_scenario_text(paired)+'\nKayıt SHA: '+digest(p)+
            '\nModel SHA: '+p['model_digest']+'\nPDF SHA: '+str(paired['pdf_sha256'])+
            '\nAyrıştırma SHA: '+str(paired['extraction_sha256']))
    if report.get('nba_p0_current_assessment'):
        parts.append(nba_p0_assessment_page(report['nba_p0_current_assessment']))
    # Keep the three primary cards in the user-facing order: score, periods,
    # then model-vs-market summary. Methodology/source notes follow the summary.
    methodology=parts.pop(2)
    summary=split_blocks(market_summary(p['prediction'].get('market') or [],p['prediction'].get('market_sources')),limit=3200)
    parts[2:2]=summary
    parts.append(methodology)
    return dict(report,html=parts[0],html_parts=parts,
                compact_candidate_summary=True,presentation_version=UI_VERSION)


def market_details(snapshot):
    rows=snapshot['prediction'].get('market') or []
    blocks=['<b>Piyasa detayları — ilk tahmin arşivi</b>\n'+
            f'{len(rows)} gözlem; güncel fiyat yenilemesi değildir.\n'+
            'NS/UZ: normal süre/uzatma · *: ödeme kapsamı teyitsiz · H?: işaret teyitsiz.']
    for row in sorted(rows,key=lambda r:(PERIODS.index(r['period']),r['market'],r['line'],r['bookmaker'],r.get('quote_sha256',''))):
        prices=row.get('prices') or {}
        labels=dict(over='ÜST',under='ALT',home='EV',away='DEP',draw='Eşit',
                    home_under='EV+ALT',home_over='EV+ÜST',away_under='DEP+ALT',away_over='DEP+ÜST')
        if row['market'] in ('HOME_HANDICAP','WINNER'):labels.update(over='EV',under='DEP')
        price=' · '.join(html.escape(labels.get(k,str(k)))+' '+n(v) for k,v in prices.items())
        prob=row.get('probabilities')
        mass=''
        if prob is not None and row['market']!='WINNER_TOTAL':
            mass='\n'+' · '.join(labels[k]+' '+percent(prob[k]) for k in ('under','over'))+' · Eşit '+percent(prob['push'])
        blocks.append('<b>'+PARTS[row['period']]+' · '+NAMES[row['market']]+'</b> · '+book(row)+
                      ' / '+html.escape(str(row.get('source_provider','ESPN')))+
                      '\n'+row_line(row)+' ['+scope_text(row)+']'+mass+('\nOran: '+price if price else '')+
                      '\nGözlem: '+tsi(row.get('observed_at_utc')))
    return split_blocks(blocks,limit=3200)


def remember(context,report):
    if report.get('presentation_version')==UI_VERSION and isinstance(getattr(context,'chat_data',None),dict):
        context.chat_data['v5_last_displayed_snapshot']=report['snapshot']


async def details(update,context):
    p=(getattr(context,'chat_data',None) or {}).get('v5_last_displayed_snapshot')
    if p is None:
        await update.effective_message.reply_text('Bu oturumda gösterilmiş V5 analizi yok.')
        return
    command=(update.effective_message.text or '').split()[0].split('@')[0].lower()
    if command=='/piyasadetay':
        parts=market_details(p)
    else:
        from verified_analysis import render_analysis
        lines=['<b>Teknik denetim — ilk tahmin arşivi</b>']+render_analysis(p).splitlines()
        lines+=['Kaynak durumları:']+[html.escape(str(k)+': '+str(v)[:250]) for k,v in sorted((p['prediction'].get('market_sources') or {}).items())]
        parts=split_blocks(lines,limit=3200)
    for part in parts:
        await update.effective_message.reply_text(part,parse_mode='HTML',disable_web_page_preview=True)



def v3_evidence_band(entry,summary):
    """Parse only same-clock V3 display fields; never borrow V1 bounds."""
    import re
    raw=decision_plain('\n'.join(entry.get('section_pages',{}).get('ranges',[])))
    period=decision_plain('\n'.join(entry.get('section_pages',{}).get('period',[])))
    clocks=re.findall(r'(?m)^Kayıtlı V3 · (.+)$',period+'\n'+raw)
    if not clocks or len(set(clocks))!=1 or 'İLK V1' in period+raw:return None,None
    if 'V3 kayıt: '+clocks[0] not in decision_plain(summary):return None,None
    m=re.search(r'(?m)^Maç toplamı · Medyan [^\n]+\nOrta %50\s+([\d,.]+)\s*[–-]\s*([\d,.]+)\n%80\s+[^\n]+?·\s*%90\s+([\d,.]+)\s*[–-]\s*([\d,.]+)$',raw)
    total=re.search(r'Beklenen toplam\s+([\d,.]+)',decision_plain(summary))
    if not m or not total:return None,None
    return dict(zip(('p25','p75','p05','p95'),(float(x.replace(',','.')) for x in m.groups()))),float(total[1].replace(',','.'))


def decision_add_evidence(summary,entry,original,candidate,now):
    import re
    if candidate is not None:
        p=candidate['payload'];paired=p['paired'];q=paired['scenarios'][paired['primary']]['qmc']
        distribution=p.get('primary_distribution') or {}
        band=distribution.get('intervals',{}).get('markets',{}).get('TOTAL') if distribution.get('scenario')==paired['primary'] else None
        fresh=now<entry.get('p0_candidate_valid_until_utc',0) and not entry.get('restored_archive_session')
        g=evidence_grade(now=now,tipoff=original['fixture_start_utc'],score_current=fresh,source_fresh=fresh,
            roster_verified=paired['primary']=='S2' and not paired['s2_conditional'],band=band,total=q['total'])
    else:
        # A V3 text card is not evidence of current injury/registration data.
        # Never borrow the V1 distribution for the separately displayed V3.
        raw=decision_plain(summary)
        if 'V1 İLK TAHMİN — yalnız arşiv' in raw:
            g=evidence_grade(now=now,tipoff=original['fixture_start_utc'],
                band=(original.get('intervals') or {}).get('markets',{}).get('TOTAL'),total=original['prediction']['total'])
        else:
            expiry=entry.get('current_assessment_valid_until_utc');band,total=v3_evidence_band(entry,summary)
            g=evidence_grade(now=now,tipoff=original['fixture_start_utc'],band=band,total=total,
                score_current=type(expiry) is int and now<expiry and not entry.get('restored_archive_session'))
    entry['decision_grade']=g
    lines=summary.splitlines()
    index=next((i+1 for i,line in enumerate(lines) if line.startswith(('48 dk:','48 dk olasılık:'))),None)
    if index is None:index=next((i+1 for i,line in enumerate(lines) if line.startswith('Ev farkı')),len(lines))
    lines.insert(index,evidence_line(g))
    return '\n'.join(lines)


def decision_p0_periods(entry,now):
    scores=entry.get('decision_p0_period_scores')
    if not scores:return None
    fresh=now<min(entry.get('p0_candidate_valid_until_utc',0),entry['tipoff_utc']) and not entry.get('restored_archive_session')
    lines=['📊 <b>Periyotlar — P0 '+html.escape(entry['decision_p0_primary'])+'</b>',
           'Ev – Dep · Toplam | '+('ham NS' if fresh else 'ARŞİV · güncel değil')]
    for part,label in zip(('1Q','2Q','3Q','4Q','1H','2H'),('1Ç','2Ç','3Ç','4Ç','İY','2Y')):
        a,b=scores[part]
        rows=[r for r in entry.get('p0_market_rows',[]) if r['period']==part and r['market']=='TOTAL'
              and fresh and now<r['valid_until_utc']]
        row=max(rows,key=lambda r:(r['published_at_utc'],r['bookmaker'],r['line'])) if rows else None
        suffix=' | geçerli bağlı barem yok'
        if row:
            p=row['probabilities']
            suffix=' | '+html.escape(n(row['line'])+' ('+row['bookmaker']+') → ALT '+percent(p['under'])+' / ÜST '+percent(p['over'])+
                (' · Eşit '+percent(p['push']) if p['push'] else ''))
            if len(rows)>1:suffix+=' · +'+str(len(rows)-1)+' alternatif'
        lines.append('• <b>'+label+'</b> '+n(a)+' – '+n(b)+' · '+n(a+b)+suffix)
    return '\n'.join(lines+['Ham olasılık · Model / Kaynak.'])


def decision_expiry_note(entry,section,body,now):
    import re
    if section not in ('summary','period'):return body
    expired=(entry.get('restored_archive_session') or now>=entry['tipoff_utc']-300
        or any(type(v) is int and now>=v for v in (
            entry.get('p0_candidate_valid_until_utc'),entry.get('current_assessment_valid_until_utc'))))
    quotes=entry.get('market_page_valid_until_utc') or []
    if section=='summary' and expired:
        body=re.sub(r'Güven = %\d+ \(veri/kanıt endeksi\) · Risk = (?:Düşük|Orta|Yüksek)',
                    'Güven = güncel ölçüm yok · Risk = Yüksek (arşiv)',body)
    if expired or any(type(v) is int and now>=v for v in quotes):
        body='⚠️ Önceki skor/fiyat gözlemi; güncellik yeniden doğrulanmadı.\n\n'+body
    return body


def europe_display_only(report,state,now):
    """Adapt only an already-bound European summary; no new quote access."""
    import re
    markup=report.get('reply_markup')
    if not markup:return report
    try:token=markup.inline_keyboard[0][0].callback_data.split(':')[1]
    except (AttributeError,IndexError,TypeError):return report
    cache=state.get('premium_reports',{});old=cache.get(token)
    if not old or not old.get('europe_context') or old.get('decision_card'):return report
    if old.get('evidence_display_v1'):
        return dict(report,html=old['summary'],html_parts=[old['summary']],compact_candidate_summary=True)
    if report.get('html')!=old['summary'] or report.get('html_parts')!=[old['summary']]:return report
    ctx=old['europe_context'];raw=decision_plain(old['summary'])
    total=re.search(r'(?m)^Toplam ([\d.,]+)',raw)
    value=float(total[1].replace(',','.')) if total else None
    band=(ctx.get('intervals') or {}).get('markets',{}).get('TOTAL')
    # Only a newly admitted first publication receives current-score credit.
    generated=ctx.get('prediction_generated_at_utc');archived=ctx.get('first_archived_at_utc')
    current=(report.get('new_record') is True and type(generated) is int and type(archived) is int
             and 0<generated<=archived<=now and now-generated<=300)
    clocks=ctx.get('input_clocks') or []
    source_fresh=bool(current and clocks and all(type(v.get('ingested_at_utc')) is int and
        0<v['ingested_at_utc']<=generated and now-v['ingested_at_utc']<=300 for v in clocks))
    g=evidence_grade(now=now,tipoff=old['tipoff_utc'],band=band,total=value,score_current=current,source_fresh=source_fresh)
    summary=old['summary'].replace('NOT_CALIBRATED · Güven endeksi: yok',evidence_line(g)+'\nHam model · Model / Kaynak.')
    if summary==old['summary']:return report
    entry=dict(old,sections=dict(old['sections']),section_pages={k:list(v) for k,v in old['section_pages'].items()})
    audit=entry['sections']['audit'].replace('NOT_CALIBRATED · Güven endeksi yok.','NOT_CALIBRATED · Kalibre başarı endeksi yok.')+'\n'+EVIDENCE_NOTE
    entry['sections']['audit']=audit;entry['section_pages']['audit']=split_blocks(audit.splitlines(),limit=3200)
    periods=re.sub(r'(?m)^(<b>[1-4]Q</b>: [^\n]+|<b>[12]H</b>: [^\n]+)$',
        r'\1 | bağlı barem/olasılık yok',entry['sections']['period'])
    entry['sections']['period']=periods;entry['section_pages']['period']=split_blocks(periods.splitlines(),limit=3200)
    entry['summary']=summary;entry['evidence_display_v1']=True
    if len(summary.encode('utf-16-le'))//2>3500:return report
    cache[token]=entry
    return dict(report,html=summary,html_parts=[summary],compact_candidate_summary=True)


# Visual rendering is optional and presentation-only. Never fetch or infer data.
VISUAL_SUMMARY_VERSION='ZEYNAL_VISUAL_SUMMARY_V5_ASPECT'
VISUAL_WIDTH=1600
VISUAL_HEIGHT=1500


def visual_summary_panel(body, page=0, *, match_name=None):
    """Return one readable PNG and page count, preserving all display lines.

    The underlying logical page, source clocks and numerical values remain
    untouched. The additional visual pages are presentation only.
    """
    import io,re
    from PIL import Image,ImageDraw,ImageFont
    plain=decision_plain(body)
    if not plain.strip() or len(plain)>6000:
        raise ValueError('VISUAL_SUMMARY_INPUT_LIMIT')
    plain=re.sub('[\U0001F000-\U0001FAFF\uFE0F\u200D]','',plain)
    plain=plain.replace('\u26a0','').replace('\u26d4','').replace('\u2696','')
    lines=[x.strip() for x in plain.splitlines() if x.strip()]
    # Only known, exact technical status tokens are translated. Unknown codes
    # remain visible, and the original audit text and source bindings stay intact.
    lines=[x.replace('P0_AUTO_HISTORY_READY_WAITING_WINDOW',
        'Geçmiş veriler hazır; kadro kontrol penceresi bekleniyor') for x in lines]
    # Keep audit methodology legible instead of highlighting a full paragraph.
    audit_note=next((i for i,x in enumerate(lines) if x.startswith('Güven = veri/kanıt endeksi:')),None)
    if audit_note is not None:
        note=lines.pop(audit_note)
        lines.extend(['Güven / Risk — yöntem',note])
    summary=any(x.startswith('Beklenen toplam') for x in lines) and any('Model katmanları' in x for x in lines)
    score_pattern=r'^Ev ([\d,.]+)\s+·\s+(?:Dep\.?|Deplasman) ([\d,.]+)$'
    font_paths=('/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf',
                '/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf')
    def font(size,bold=False):
        return ImageFont.truetype(font_paths[int(bold)],size)
    normal=font(48 if summary else 56);bold=font(50 if summary else 57,True)
    small=font(40 if summary else 44);large=font(84,True);title=font(55,True)
    tabfont=font(42 if summary else 46);tabbold=font(42 if summary else 46,True)
    ink='#172437';muted='#4b5b70';blue='#eaf1f9'
    measure=ImageDraw.Draw(Image.new('RGB',(1,1)))
    def wrapped(text,f,width=VISUAL_WIDTH-80):
        out=[];line=''
        for word in text.split():
            if measure.textlength(word,font=f)>width:
                if line:out.append(line);line=''
                piece=''
                for char in word:
                    if piece and measure.textlength(piece+char,font=f)>width:
                        out.append(piece);piece=''
                    piece+=char
                line=piece
                continue
            trial=(line+' '+word).strip()
            if line and measure.textlength(trial,font=f)>width:
                out.append(line);line=word
            else:line=trial
        if line:out.append(line)
        return out or ['']
    pages=[[]];used=0
    header_name=str(match_name or '').strip()
    if len(header_name)>200:raise ValueError('VISUAL_MATCH_NAME_LIMIT')
    if header_name and any(x==header_name for x in lines):lines.remove(header_name)
    header_lines=wrapped(header_name,title,VISUAL_WIDTH-56) if header_name else []
    header_height=74+len(header_lines)*64
    available=VISUAL_HEIGHT-header_height-80
    def item(value,height):
        nonlocal used
        if height>available:raise ValueError('VISUAL_ROW_TOO_LONG')
        if used+height>available and pages[-1]:
            pages.append([]);used=0
        pages[-1].append(value);used+=height
    def block(text,f=normal,fg=ink,bg=None):
        w=wrapped(text,f)
        pad=(3 if bg else 1) if summary else (5 if bg else 2)
        step=f.size+(1 if summary else 6)
        # Long paragraphs flow over subpages; no smaller fonts or ellipses.
        maxlines=max(1,(available-2*pad-8)//step)
        for off in range(0,len(w),maxlines):
            chunk=w[off:off+maxlines]
            h=len(chunk)*step+2*pad+(1 if summary else 5)
            item(('text',chunk,f,fg,bg,pad,step,h),h)
    # Exact table parsers: retain source suffixes, timestamps and warnings.
    # A nonmatching row falls back to the original wrapped text, never guessed.
    num=r'[+-]?\d+(?:[,.]\d+)?'
    period_re=re.compile(r'^•\s+(1\. çeyrek|2\. çeyrek|3\. çeyrek|4\. çeyrek|İlk yarı|İkinci yarı)\s+('+num+r')\s+–\s+('+num+r')\s+·\s+('+num+r')\s*\|\s*(.+)$')
    range_re=re.compile(r'^•\s+(Maç toplamı|Ev sahibi|Deplasman|Ev farkı|1\. çeyrek|2\. çeyrek|3\. çeyrek|4\. çeyrek|İlk yarı|İkinci yarı)\s+('+num+r')\s+·\s+([^·]+)\s+·\s+([^·]+)\s+·\s+([^·]+)$')
    short={'Maç toplamı':'MS','Ev sahibi':'Ev','Deplasman':'Dep.','Ev farkı':'Ev farkı','1. çeyrek':'1Ç','2. çeyrek':'2Ç','3. çeyrek':'3Ç','4. çeyrek':'4Ç','İlk yarı':'İY','İkinci yarı':'2Y'}
    from decimal import Decimal
    def decimal_value(value):
        return Decimal(value.replace(',','.'))
    def signed_gap(model,line):
        value=decimal_value(model)-decimal_value(line)
        return ('+' if value>0 else '')+format(value,'.2f').replace('.',',').replace('-','−')
    # Only exact, already bound comparison strings. Raw Iddaa rows without
    # a matched model, and winner markets without a numerical line, stay raw.
    market_re=re.compile(r'^•\s+((?:MS|İY|2Y|[1-4]Ç)\s+(?:Toplam|Ev TT|Dep TT|Ev Hcp)):\s*('+num+r')\s+vs\s+('+num+r')\s+(\(.+\)\s*→\s*.+)$')
    bound_period_re=re.compile(r'^('+num+r')\s+(\(.+\)\s*→\s*.+)$')
    # P0 comparison semantics are not inferred from the compact V3 format.
    v3_context=any('V3' in x for x in lines) and not any(
        x.startswith(('Model katmanları — P0','P0 S0','P0 S1','P0 S2','P0 — hesap')) for x in lines)
    table_kind=None
    def tabrow(kind,values,suffix=None):
        nonlocal table_kind
        if kind=='range':
            widths=(275,245,340,340,344);labels=('Bölüm','Medyan','%50','%80','%90')
        elif kind=='comparison':
            widths=(445,365,365,369);labels=('Barem türü','Model','Piyasa','Fark')
        elif kind=='period_comparison':
            widths=(215,230,230,275,275,319);labels=('Bölüm','Ev','Dep.','Toplam','Piyasa','Fark')
        else:
            widths=(380,388,388,388);labels=('Bölüm','Ev','Dep.','Toplam')
        if (any(measure.textlength(v,font=tabfont)>w-20 for v,w in zip(values,widths))
                or any(measure.textlength(v,font=tabbold)>w-20 for v,w in zip(labels,widths))):
            return False
        detail=wrapped(suffix,small,VISUAL_WIDTH-80) if suffix else []
        row_base=48 if summary and kind=='comparison' else 65
        detail_step=43 if summary and kind=='comparison' else 52
        head_height=50 if summary and kind=='comparison' else 65
        height=row_base+len(detail)*detail_step+(3 if summary and detail else 8 if detail else 0)
        if table_kind!=kind or not pages[-1] or used+height>available:
            if used+head_height+height>available and pages[-1]:
                # Reserve space for a repeated table header on continuation.
                pages.append([]);reset_used()
            item(('table',labels,widths,[],True,head_height,head_height,detail_step),head_height)
            table_kind=kind
        item(('table',values,widths,detail,False,height,row_base,detail_step),height)
        return True
    def reset_used():
        nonlocal used
        used=0
    for i,line in enumerate(lines):
        period=period_re.fullmatch(line)
        ranges=range_re.fullmatch(line)
        if period:
            quote=bound_period_re.fullmatch(period[5]) if v3_context else None
            if quote and tabrow('period_comparison',
                (short[period[1]],period[2],period[3],period[4],quote[1],signed_gap(period[4],quote[1])),
                period[5]):
                continue
            if v3_context and period[5]=='geçerli bağlı barem yok' and tabrow('period_comparison',
                (short[period[1]],period[2],period[3],period[4],'—','—'),period[5]):
                continue
            if tabrow('period',(short[period[1]],period[2],period[3],period[4]),period[5]):
                continue
        market=market_re.fullmatch(line) if v3_context else None
        if market:
            label,model,line_value,detail=market.groups()
            if label.endswith('Ev Hcp'):
                # Convert the displayed home margin into its theoretical
                # home handicap. Do not recalculate the recorded direction.
                fair=-decimal_value(model)
                fair_value=format(fair,'.2f').replace('.',',')
                detail='Model ev farkı '+model+' · '+detail
                if tabrow('comparison',(label,fair_value,line_value,signed_gap(fair_value,line_value)),detail):
                    continue
            elif tabrow('comparison',(label,model,line_value,signed_gap(model,line_value)),detail):
                continue
        if ranges and tabrow('range',(short[ranges[1]],*(x.strip() for x in ranges.groups()[1:]))):
            continue
        table_kind=None
        if line.startswith('• ') and re.search(r'#\d+(?:\s|$)',line):
            # Iddaa rows: separate market, odds and scope/evidence; preserve
            # the complete original values and any following bound model line.
            fields=line[2:].split(' · ')
            if len(fields)>=3:
                block(fields[0],bold,ink,'#e8ecf7')
                block(fields[1],normal,ink,'#f2f6fa')
                block(' · '.join(fields[2:]),small,muted)
                continue
        if line=='Güven / Risk — yöntem':
            block(line,bold,ink,'#e8ecf7')
            continue
        score=re.fullmatch(score_pattern,line)
        if score:
            item(('score',score[1],score[2],142 if summary else 160),142 if summary else 160)
        elif line.startswith('Güven = ') and not line.startswith('Güven = veri/kanıt endeksi:'):
            risk='Yüksek' if 'Risk = Yüksek' in line else 'Orta' if 'Risk = Orta' in line else 'Düşük' if 'Risk = Düşük' in line else None
            block(line,bold,'#8f2833' if risk=='Yüksek' else ink,
                  '#fce8ea' if risk=='Yüksek' else '#fff4d7' if risk=='Orta' else '#e9f3ed' if risk=='Düşük' else blue)
        elif any(k in line.upper() for k in ('ARŞİV PİYASA','GÜNCEL ORAN DEĞİL','GÜNCELLİK YENİDEN DOĞRULANMADI','ARTIK GÜNCEL DEĞİL','GÜNCEL TAHMİN YAYIMLANMADI','ÖNCEKİ SKOR/FİYAT')):
            block(line,bold,'#8f2833','#fce8ea')
        elif line.startswith(('S2:','Neden:','P0:')) and any(k in line for k in ('BEKLEMEDE','WAITING','KAPALI','Kaynak','P0_AUTO','penceresi bekleniyor')):
            block(line,small if summary else normal,'#76521a','#fff4d7')
        elif line.startswith(('Beklenen toplam','Toplam ')):
            block(line,bold,ink,blue)
        elif line.startswith(('Model katmanları','Model Katmanları','Öne çıkan','Ayrı V3','P0 — hesap','İLK KAYITLI SKOR','TOPLAM SAYI ARALIKLARI','Sayı aralıkları','Periyotlar','Piyasa —','Model / Kaynak','Kadro / Sakatlık')):
            block(line,bold,ink,'#e8ecf7')
        elif line.startswith(('V1 ilk:','V3 kayıt:','Ham model','Kaynak kesiti:','Güncel hesap:','Neden:')):
            block(line,small,muted)
        elif ' – ' in line and not re.search(r'\d',line) and i<10:
            block(line,title)
        else:
            block(line,normal)
    if type(page) is not int or not 0<=page<len(pages) or len(pages)>99:
        raise ValueError('VISUAL_PAGE_NOT_FOUND')
    canvas=Image.new('RGB',(VISUAL_WIDTH,VISUAL_HEIGHT),'#ffffff')
    d=ImageDraw.Draw(canvas)
    d.text((26,20),'ZEYNAL | ANALİZ',font=small,fill='#365879')
    label=f'{page+1}/{len(pages)}'
    d.text((VISUAL_WIDTH-26-d.textlength(label,font=small),20),label,font=small,fill=muted)
    y=62
    for line in header_lines:
        d.text((26,y),line,font=title,fill=ink);y+=64
    y=header_height
    for row in pages[page]:
        if row[0]=='score':
            for x,label,value in ((24,'EV',row[1]),(VISUAL_WIDTH//2+8,'DEPLASMAN',row[2])):
                d.rounded_rectangle((x,y,x+VISUAL_WIDTH//2-32,y+row[-1]-12),radius=18,fill=blue)
                d.text((x+15,y+5),label,font=small,fill=muted)
                d.text((x+15,y+42 if summary else y+50),value,font=large,fill=ink)
            y+=row[-1]
        elif row[0]=='table':
            _,values,widths,detail,is_header,h,row_base,detail_step=row
            d.rectangle((26,y,VISUAL_WIDTH-26,y+h-2),fill='#e8ecf7' if is_header else '#f2f6fa')
            x=28
            for value,width in zip(values,widths):
                f=tabbold if is_header else tabfont
                d.text((x+8,y+6),value,font=f,fill=ink)
                x+=width
            for i,line in enumerate(detail):
                d.text((36,y+row_base+i*detail_step),line,font=small,fill=muted)
            y+=h
        else:
            _,w,f,fg,bg,pad,step,h=row
            if bg:d.rounded_rectangle((24,y,VISUAL_WIDTH-24,y+h-5),radius=14,fill=bg)
            for i,line in enumerate(w):
                d.text((36,y+pad+i*step),line,font=f,fill=fg)
            y+=h
    d.line((24,y+3,VISUAL_WIDTH-24,y+3),fill='#dce3eb',width=2)
    footer='Fark = model − piyasa; ham model.' if any(row[0]=='table' and len(row[1]) in (4,6) and (row[1][0]=='Barem türü' or len(row[1])==6) for row in pages[page]) else 'Ham model · sunum anındaki gözlem'
    d.text((28,y+15),footer,font=small,fill=muted)
    canvas=canvas.crop((0,0,VISUAL_WIDTH,y+80))
    if canvas.height>VISUAL_HEIGHT:
        raise ValueError('VISUAL_ASPECT_LIMIT')
    stream=io.BytesIO()
    canvas.save(stream,format='PNG',optimize=False)
    data=stream.getvalue()
    if len(data)>5*1024*1024:raise ValueError('VISUAL_SUMMARY_BYTES_LIMIT')
    return data,len(pages)


def visual_summary_png(body):
    return visual_summary_panel(body)[0]
