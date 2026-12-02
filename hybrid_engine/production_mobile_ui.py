"""Stable mobile presentation for archived V5 forecasts. No inference or source access."""
import html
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
    return numbers+' | '+outcome(row)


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
                        +' · '+book(row)+suffix)
        if missing:lines.append('Barem yok: '+', '.join(missing))
        # Keep large alternate-line inventories readable and within Telegram's budget.
        chunk=[lines[0]]
        for line in lines[1:]:
            if len(('\n'.join(chunk+[line])).encode('utf-16-le'))//2>2700:
                blocks.append('\n'.join(chunk));chunk=[lines[0]+' (devam)']
            chunk.append(line)
        blocks.append('\n'.join(chunk))
    blocks.append('NS: normal süre · UZ: uzatma dahil model · *: ödeme kapsamı teyitsiz · H?: handikap işareti teyitsiz.\n'
                  'Ham olasılıklar; kalibre edilmiş güven endeksi yok.')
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
    lines.extend(['Güven endeksi: kalibrasyon yok.',
                  ('İlk tahmin: ' if created else 'Arşivdeki ilk tahmin: ')+tsi(snapshot.get('prediction_generated_at_utc'))])
    if not created:lines.append('Yeniden hesaplanmadı; fiyatlar ilk kayıttandır.')
    lines.append('Teknik detay: /analizdetay')
    periods=['📊 <b>Periyot tahminleri</b>','Ev – Dep. | Toplam | Ev farkı']
    for key,labels in [('quarters',('1Ç','2Ç','3Ç','4Ç')),('halves',('İlk yarı','İkinci yarı'))]:
        for i,label in enumerate(labels):
            a,b=x[key]['home'][i],x[key]['away'][i]
            periods.append(f'{label}: {n(a)} – {n(b)} | {n(a+b)} | {n(a-b,True)}')
    return ['\n'.join(lines),'\n'.join(periods)]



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

def compact_report(report):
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
    parts.extend(split_blocks(market_summary(p['prediction'].get('market') or [],p['prediction'].get('market_sources')),limit=3200))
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
