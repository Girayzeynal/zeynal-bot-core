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



def decision_keyboard(token,*,section=None,page=0,pages=1):
    from telegram import InlineKeyboardButton,InlineKeyboardMarkup
    from hybrid_engine.telegram_premium_ui import keyboard
    rows=[list(row) for row in keyboard(token,section=section,page=page,pages=pages,include_archive=True).inline_keyboard]
    for i,row in enumerate(rows):
        rows[i]=[InlineKeyboardButton('📈 Piyasa (3)' if b.callback_data=='zui:'+token+':market' else b.text,
                    callback_data=b.callback_data.replace('zui:','zdec:',1)) for b in row]
    rows.append([InlineKeyboardButton('🔄 Yenile',callback_data='zdec:'+token+':refresh')])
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
        title=re.search(r'(?m)^(.+?) · (Toplam sayı|Ev sahibi takım toplamı|Deplasman takım toplamı|Ev sahibi handikabı|Maç sonucu)(?: · ([+-]?[\d.,]+))?response,state,chat_id,*,candidate=None,blocked=None):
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
    result=dict(response)
    if candidate is None:
        note='P0 güncel aday: yayımlanmadı — '+html.escape(str(blocked or 'VERİ BEKLENİYOR')[:160])
        summary=old_summary+'\n\n'+note+'\n'+clock
        if len(summary.encode('utf-16-le'))//2>3500:
            summary=('🏀 <b>'+html.escape(original['home']['official_name'])+' – '+
                html.escape(original['away']['official_name'])+'</b>\n'+note+'\n'+clock+
                '\nMevcut ayrı model özeti: Model / Kaynak düğmesinde.')
        pages('audit',extra('<b>P0 GÜNCEL ADAY DURUMU</b>\n'+note+'\n'+clock)+
            extra(old_summary)+existing('audit'))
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
        pages('audit',[canonical]+extra('<b>AYRI V1/V3 MODEL VE KAYNAK ÖZETİ</b>\n'+old_summary)+existing('audit'))
        pages('period',extra(nba_p0_scenario_text(paired))+['<b>AYRI ÖNCEKİ MODEL — P0 DEĞİL</b>']+existing('period'))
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
        observations={}
        for row in review['payload']['records']:
            if row.get('player_id'):
                observations.setdefault(row['player_id'],[]).append(row)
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
                rr=observations.get(pid,[])
                label=html.escape(rr[0]['player_name'] if rr else pid)
                statuses=' / '.join(html.escape(str(v['source'])+': '+str(v['status'])) for v in rr)
                notes=[]
                if pid in p['confirmed_absences'][side]:notes.append('iki kaynak OUT')
                if pid in p['official_only_out']:notes.append('yalnız resmî OUT — koşullu')
                if pid in p['unseen_current_roster_players'][side]:notes.append('tarihsel rol gözlenmedi')
                roster.append(label+' ['+html.escape(pid)+']: '+n(hist.get(pid,0))+' → '+n(cur.get(pid,0))+' dk'+
                    (' · '+statuses if statuses else '')+(' · '+', '.join(notes) if notes else ''))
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
    # Consolidate repetitive presentation warnings, preserving the canonical P0
    # audit page, original archive and all source records.
    audit_pages=list(existing('audit'))
    head=audit_pages[:1] if candidate is not None else []
    tail=audit_pages[1:] if candidate is not None else audit_pages
    warnings=('⚠️ SÖZLEŞME UYUMU DOĞRULANMADI:', 'Başa baş yalnız oran matematiğidir;',
        'Beklenen getiri ve karşılaştırılabilir avantaj: hesaplanamadı',
        'Durum: Ödeme ve uzatma kuralı doğrulanmadı',
        'Ham model · NOT_CALIBRATED · Güven endeksi: yok',
        'Ödeme kapsamı ve oran matematiği: Model / Kaynak düğmesi.')
    notes=[]
    for value in tail:
        for line in value.splitlines():
            if any(decision_plain(line).startswith(w) for w in warnings) and line not in notes:notes.append(line)
    raw_market=list(existing('market'))
    trace=[]
    for value in raw_market:
        if 'ZAMAN DAMGALI FİYAT GÖZLEMİ' not in value:continue
        lines=[]
        for line in value.splitlines():
            plain=decision_plain(line)
            if any(plain.startswith(w) for w in warnings):
                if line not in notes:notes.append(line)
            elif plain.startswith(('Platform:','Beklenen ','Ham normal süre:','Baremle eşit skor:',
                'Normal süre eşitliği:','Oranlar:','Fiyata erişim:','Değerlendirme:','Gözlem SHA:','Karar SHA:',
                'Kuralı eşleşmiş ham ödeme')) or (' · ' in plain and line.startswith('<b>')):
                lines.append(line)
        if lines:trace.append('\n'.join(lines))
    cleaned=[line for value in tail for line in value.splitlines()
        if not any(decision_plain(line).startswith(w) for w in warnings)]
    policy=['<b>ORTAK PİYASA / ÖDEME UYARILARI</b>',
        '48 dk ham frekanslar kalibre değildir; uzatma/ödeme yalnız eşleşen sözleşmede geçerlidir.',
        *notes]
    pages('audit',head+extra('\n'.join(policy))+extra('\n'.join(cleaned))+
        (extra('<b>BAĞLI FİYAT SATIRLARI — TAM KAYNAK İZİ</b>\n'+'\n\n'.join(trace)) if trace else []))
    summary=decision_compact_summary(summary,entry,original,candidate,blocked)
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
,raw)
        mean=re.search(r'(?m)^Beklenen (?:toplam|ev toplamı|deplasman toplamı|ev farkı): ([+-]?[\d.,]+)response,state,chat_id,*,candidate=None,blocked=None):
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
    result=dict(response)
    if candidate is None:
        note='P0 güncel aday: yayımlanmadı — '+html.escape(str(blocked or 'VERİ BEKLENİYOR')[:160])
        summary=old_summary+'\n\n'+note+'\n'+clock
        if len(summary.encode('utf-16-le'))//2>3500:
            summary=('🏀 <b>'+html.escape(original['home']['official_name'])+' – '+
                html.escape(original['away']['official_name'])+'</b>\n'+note+'\n'+clock+
                '\nMevcut ayrı model özeti: Model / Kaynak düğmesinde.')
        pages('audit',extra('<b>P0 GÜNCEL ADAY DURUMU</b>\n'+note+'\n'+clock)+
            extra(old_summary)+existing('audit'))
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
        pages('audit',[canonical]+extra('<b>AYRI V1/V3 MODEL VE KAYNAK ÖZETİ</b>\n'+old_summary)+existing('audit'))
        pages('period',extra(nba_p0_scenario_text(paired))+['<b>AYRI ÖNCEKİ MODEL — P0 DEĞİL</b>']+existing('period'))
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
        observations={}
        for row in review['payload']['records']:
            if row.get('player_id'):
                observations.setdefault(row['player_id'],[]).append(row)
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
                rr=observations.get(pid,[])
                label=html.escape(rr[0]['player_name'] if rr else pid)
                statuses=' / '.join(html.escape(str(v['source'])+': '+str(v['status'])) for v in rr)
                notes=[]
                if pid in p['confirmed_absences'][side]:notes.append('iki kaynak OUT')
                if pid in p['official_only_out']:notes.append('yalnız resmî OUT — koşullu')
                if pid in p['unseen_current_roster_players'][side]:notes.append('tarihsel rol gözlenmedi')
                roster.append(label+' ['+html.escape(pid)+']: '+n(hist.get(pid,0))+' → '+n(cur.get(pid,0))+' dk'+
                    (' · '+statuses if statuses else '')+(' · '+', '.join(notes) if notes else ''))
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
    if len(summary.encode('utf-16-le'))//2>3500:raise ValueError('P0_MOBILE_SUMMARY_BUDGET')
    entry['summary']=summary
    token=secrets.token_hex(6)
    cache_report(cache,token,entry)
    result.update(html=summary,html_parts=[summary],reply_markup=keyboard(token,include_archive=True),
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
,raw)
        platform=re.search(r'(?m)^Platform: (.+)response,state,chat_id,*,candidate=None,blocked=None):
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
    result=dict(response)
    if candidate is None:
        note='P0 güncel aday: yayımlanmadı — '+html.escape(str(blocked or 'VERİ BEKLENİYOR')[:160])
        summary=old_summary+'\n\n'+note+'\n'+clock
        if len(summary.encode('utf-16-le'))//2>3500:
            summary=('🏀 <b>'+html.escape(original['home']['official_name'])+' – '+
                html.escape(original['away']['official_name'])+'</b>\n'+note+'\n'+clock+
                '\nMevcut ayrı model özeti: Model / Kaynak düğmesinde.')
        pages('audit',extra('<b>P0 GÜNCEL ADAY DURUMU</b>\n'+note+'\n'+clock)+
            extra(old_summary)+existing('audit'))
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
        pages('audit',[canonical]+extra('<b>AYRI V1/V3 MODEL VE KAYNAK ÖZETİ</b>\n'+old_summary)+existing('audit'))
        pages('period',extra(nba_p0_scenario_text(paired))+['<b>AYRI ÖNCEKİ MODEL — P0 DEĞİL</b>']+existing('period'))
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
        observations={}
        for row in review['payload']['records']:
            if row.get('player_id'):
                observations.setdefault(row['player_id'],[]).append(row)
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
                rr=observations.get(pid,[])
                label=html.escape(rr[0]['player_name'] if rr else pid)
                statuses=' / '.join(html.escape(str(v['source'])+': '+str(v['status'])) for v in rr)
                notes=[]
                if pid in p['confirmed_absences'][side]:notes.append('iki kaynak OUT')
                if pid in p['official_only_out']:notes.append('yalnız resmî OUT — koşullu')
                if pid in p['unseen_current_roster_players'][side]:notes.append('tarihsel rol gözlenmedi')
                roster.append(label+' ['+html.escape(pid)+']: '+n(hist.get(pid,0))+' → '+n(cur.get(pid,0))+' dk'+
                    (' · '+statuses if statuses else '')+(' · '+', '.join(notes) if notes else ''))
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
    if len(summary.encode('utf-16-le'))//2>3500:raise ValueError('P0_MOBILE_SUMMARY_BUDGET')
    entry['summary']=summary
    token=secrets.token_hex(6)
    cache_report(cache,token,entry)
    result.update(html=summary,html_parts=[summary],reply_markup=keyboard(token,include_archive=True),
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
,raw)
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
        rows.append(dict(period=period,kind=kind,line=l,mean=m,delta=delta,platform=platform[1],
                         probability=probability.removeprefix('Ham normal süre: '),equal=equal,odds=odds,
                         expiry=expiries[i],fresh=now<expiries[i],scope=scope))
    return rows


def decision_three_market_pages(entry,now):
    """Three bounded decision views. Full original rows remain in Model / Kaynak."""
    rows=decision_market_rows(entry,now)
    current=[r for r in rows if r['fresh']]
    chosen=current or rows
    fresh=bool(current)
    status=('Güncel kaynak gözlemi' if fresh else 'Arşiv / geçerli güncel fiyat yok')
    note='48 dk ham model · Ödeme/kalibrasyon: Model / Kaynak.'
    def fmt(r):
        line='' if r['line'] is None else ' '+n(r['line'])
        delta='' if r['delta'] is None else ' | Δ '+n(r['delta'],True)
        return html.escape(r['kind']+line+' | Model '+n(r['mean'])+delta+
            ' · '+r['platform'].split(' · ')[0]+' · '+r['scope']+
            (' · '+r['probability'] if r['probability'] else '')+
            (' · '+r['odds'] if r['odds'] else ''))
    def unique(items):
        result={}
        for r in items:
            key=(r['period'],r['kind'],r['line'],r['mean'])
            result.setdefault(key,r)
        return list(result.values())
    main=[r for r in chosen if r['period']=='Maçın tamamı']
    main_unique=unique(main)
    top=sorted([r for r in main_unique if r['delta'] is not None],key=lambda r:-abs(r['delta']))[:4]
    a=['📈 <b>1/3 — ANA BAREMLER / Δ</b>','Ayrı V3 fiyat/model kaydı · '+status,note,
       'Δ sayısal farktır; güven, avantaj veya bahis önerisi değildir.']
    if top:a+=['','<b>En büyük mutlak farklar (ana baremler)</b>']+[fmt(r) for r in top]
    for kind in ('Toplam sayı','Ev sahibi takım toplamı','Deplasman takım toplamı','Ev sahibi handikabı','Maç sonucu'):
        group=[r for r in main_unique if r['kind']==kind]
        if not group:continue
        if len(group)>1:
            bounds=sorted(r['line'] for r in group if r['line'] is not None)
            a.append(html.escape(kind+': '+str(len(group))+' farklı çizgi'+
                (' ('+n(bounds[0])+'–'+n(bounds[-1])+')' if bounds else '')))
        # Compact representative lines, not a recommendation/ranking.
        a.extend(fmt(r) for r in group[:2])
    if not main:a.append('Eşleşmiş ana barem bulunamadı.')
    a.append('Δ, gösterilen yuvarlak model değerinden hesaplanır. '+str(len(rows))+' kaynak satırının ayrıntısı Model / Kaynak bölümünde.')
    b=['🇹🇷 <b>2/3 — İDDAA PROGRAMI</b>',note]
    iddaa=entry.get('section_pages',{}).get('iddaa',[])
    if iddaa:
        valid=entry.get('iddaa_bulletin_expires_at_utc',0)
        b.append('Güncel okuma' if type(valid) is int and now<valid else 'Arşiv bülteni; fiyat güncel değildir.')
        seen=set()
        for raw in iddaa:
            for line in decision_plain(raw).splitlines():
                if not line or line in seen:continue
                if (' · #' in line or line.startswith(('Son okuma','Normal süre · Model','Uzatma dahil · Model','Ham simülasyon:','Ham senaryo:'))):
                    seen.add(line);b.append(html.escape(line))
    else:b.append('Bu maçın bülteni henüz okunmadı. Yenile veya bu sayfayı yeniden aç.')
    c=['📊 <b>3/3 — PERİYOT PİYASA</b>','Ayrı V3 fiyat/model kaydı · '+status,note]
    for period in ('1. çeyrek','2. çeyrek','İlk yarı','3. çeyrek','4. çeyrek','İkinci yarı'):
        group=unique([r for r in chosen if r['period']==period])
        c.append('<b>'+period+'</b>')
        if not group:c.append('Doğrulanmış eşleşme yok.')
        for kind in dict.fromkeys(r['kind'] for r in group):
            g=[r for r in group if r['kind']==kind]
            c.extend(fmt(r) for r in g[:2])
            if len(g)>2:c.append('+'+str(len(g)-2)+' alternatif · Model / Kaynak')
    def bounded(lines):
        out=[]
        for line in lines:
            if len(('\n'.join(out+[line])).encode('utf-16-le'))//2>3150:
                out.append('Diğer satırlar Model / Kaynak sekmesinde.')
                break
            out.append(line)
        return '\n'.join(out)
    return [bounded(x) for x in (a,b,c)]


def decision_roster_header(entry,now):
    start=entry['tipoff_utc'];lead=start-now
    window='AÇIK' if 900<lead<=5400 else 'HENÜZ AÇILMADI' if lead>5400 else 'KAPANDI'
    return ('🏥 <b>KADRO / SAKATLIK</b>\nPDF kabul penceresi: '+tsi(start-5400)+' – '+tsi(start-900)+
            ' (son sınır hariç)\nDurum: '+window+'\nKaynak gözlemi ≠ kesin katılım.')


def decision_roster_summary(entry,now):
    import re
    from datetime import datetime
    today=datetime.fromtimestamp(now,IST).strftime('%d.%m.%Y')
    full='\n'.join(entry.get('section_pages',{}).get('roster',[]))
    lines=decision_plain(full).splitlines();players=[];person=None
    for line in lines:
        if re.match(r'^(Detroit|Memphis|Philadelphia|Denver|.+?) · .+response,state,chat_id,*,candidate=None,blocked=None):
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
    result=dict(response)
    if candidate is None:
        note='P0 güncel aday: yayımlanmadı — '+html.escape(str(blocked or 'VERİ BEKLENİYOR')[:160])
        summary=old_summary+'\n\n'+note+'\n'+clock
        if len(summary.encode('utf-16-le'))//2>3500:
            summary=('🏀 <b>'+html.escape(original['home']['official_name'])+' – '+
                html.escape(original['away']['official_name'])+'</b>\n'+note+'\n'+clock+
                '\nMevcut ayrı model özeti: Model / Kaynak düğmesinde.')
        pages('audit',extra('<b>P0 GÜNCEL ADAY DURUMU</b>\n'+note+'\n'+clock)+
            extra(old_summary)+existing('audit'))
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
        pages('audit',[canonical]+extra('<b>AYRI V1/V3 MODEL VE KAYNAK ÖZETİ</b>\n'+old_summary)+existing('audit'))
        pages('period',extra(nba_p0_scenario_text(paired))+['<b>AYRI ÖNCEKİ MODEL — P0 DEĞİL</b>']+existing('period'))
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
        observations={}
        for row in review['payload']['records']:
            if row.get('player_id'):
                observations.setdefault(row['player_id'],[]).append(row)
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
                rr=observations.get(pid,[])
                label=html.escape(rr[0]['player_name'] if rr else pid)
                statuses=' / '.join(html.escape(str(v['source'])+': '+str(v['status'])) for v in rr)
                notes=[]
                if pid in p['confirmed_absences'][side]:notes.append('iki kaynak OUT')
                if pid in p['official_only_out']:notes.append('yalnız resmî OUT — koşullu')
                if pid in p['unseen_current_roster_players'][side]:notes.append('tarihsel rol gözlenmedi')
                roster.append(label+' ['+html.escape(pid)+']: '+n(hist.get(pid,0))+' → '+n(cur.get(pid,0))+' dk'+
                    (' · '+statuses if statuses else '')+(' · '+', '.join(notes) if notes else ''))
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
    if len(summary.encode('utf-16-le'))//2>3500:raise ValueError('P0_MOBILE_SUMMARY_BUDGET')
    entry['summary']=summary
    token=secrets.token_hex(6)
    cache_report(cache,token,entry)
    result.update(html=summary,html_parts=[summary],reply_markup=keyboard(token,include_archive=True),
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
,line) and not line.startswith(('•','Kaynak','Kontrol','NBA','NOT_','Durum','İlk','Ham','Normal','Bu ')):
            person=line
        if person and line.startswith('• ') and any(x in line for x in ('Oynamayacak','Gün gün izleniyor','Oynaması belirsiz','Oynaması zor','Cezalı')):
            players.append([person,line,None])
        if players and line.startswith('Kaynak durum zamanı: '):
            players[-1][2]=line.removeprefix('Kaynak durum zamanı: ')
    if entry.get('decision_roster_records'):
        from hybrid_engine.current_roster import STATUS
        players=[]
        for row in entry['decision_roster_records']:
            if row.get('status') not in ('Out','Day-To-Day','Questionable','Doubtful','Suspended'):continue
            stamp=row.get('status_updated_at_utc')
            players.append([str(row['team_name'])+' · '+str(row['player_name']),
                '• '+str(row['source'])+' · '+STATUS[row['status']],tsi(stamp) if type(stamp) is int else None])
    recent=[x for x in players if x[2] and x[2].startswith(today)]
    older=[x for x in players if x not in recent]
    result=[decision_roster_header(entry,now),'<b>Bugün tarihli kaynak durumları (TSİ)</b>']
    for x in sorted(recent,key=lambda x:('Oynamayacak' not in x[1],x[0]))[:18]:
        result.append(html.escape(x[0]+' · '+x[1].removeprefix('• ')+' · '+x[2]))
    if len(recent)>18:result.append('+'+str(len(recent)-18)+' güncel kaynak satırı; sonraki sayfalarda.')
    if not recent:result.append('Bugün tarihli ayrıştırılmış oyuncu gözlemi yok.')
    result.append('<b>Eski / saat belirsiz gözlemler</b> · '+str(len(older))+' kaynak satırı')
    for x in older[:12]:result.append(html.escape(x[0]+' · '+x[1].split(' · ')[-1]))
    if len(older)>12:result.append('Diğerleri sonraki sayfalarda.')
    result.append('Ayrıntılar sonraki sayfalarda; eski kayıt kesin OUT değildir.')
    return '\n'.join(result)


def decision_compact_summary(summary,entry,original,candidate,blocked):
    import re,time
    from core.team_identity import digest
    summary=summary.split('\n📊 <b>Periyot / piyasa · normal süre</b>',1)[0] if candidate is None else summary
    if candidate is None:
        # The original summary's first block is V3 or explicitly labeled V1.
        summary=re.sub(r'\nP0 güncel aday:.*','',summary)
        summary=summary.split('\n📊 <b>Ayrı önceki model / periyot baremleri</b>',1)[0]
        summary+='\n\n<b>S0 → S1 → S2</b>\nP0 katmanları henüz yayımlanmadı.\n'+html.escape(str(blocked or 'Kaynak bekleniyor')[:180])
        summary+='\nİlk V1 üretim: '+tsi(original['prediction_generated_at_utc'])
        # Winner frequencies from exact bound V3 price pages, if available.
        winners=[r for r in decision_market_rows(entry,int(time.time()))
            if r['period']=='Maçın tamamı' and r['kind']=='Maç sonucu' and r['fresh']]
        if winners:
            r=winners[0]
            summary+='\n48 dk ham frekans: '+html.escape(r['probability']+' · '+(r['equal'] or 'Eşitlik satırı yok'))
        elif 'İLK KAYITLI' in summary and 'Kayıtlı V3' not in summary:
            w=original.get('prediction',{}).get('winner')
            if isinstance(w,list) and len(w)==3 and all(type(x) in (float,int) and 0<=x<=1 for x in w) and abs(sum(w)-1)<1e-6:
                summary+='\n48 dk V1: Ev '+percent(w[0])+' · Eşit '+percent(w[1])+' · Dep '+percent(w[2])
            else:summary+='\n48 dk olasılık: bağlı kayıt yok.'
        else:summary+='\n48 dk olasılık: bu kartta bağlı kayıt yok.'
        score=re.search(r'Ev ([\d,]+)\s+·\s+Deplasman ([\d,]+)',decision_plain(summary))
        if score:
            h,a=(float(x.replace(',','.')) for x in score.groups())
            summary+='\nEv farkı ≈ '+n(h-a,True)+' · Teorik ev Hcp ≈ '+n(a-h,True)+' (yuvarlak skor)'
    else:
        paired=candidate['payload']['paired']
        summary=summary.split('\n📊 <b>Ayrı önceki model / periyot baremleri</b>',1)[0]
        if 'Aday SHA:' not in summary:summary+='\nAday SHA: '+candidate['sha256']
        summary+='\n48 dk olasılık / %50 bant: P0 paketinde kayıtlı değil.'
        q=paired['scenarios'][paired['primary']]['qmc']
        summary+='\nTeorik ev Hcp '+n(q['away']-q['home'],True)
    return summary+'\nPiyasa: 3 bölüm · Kalibrasyon yok.'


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
    result=dict(response)
    if candidate is None:
        note='P0 güncel aday: yayımlanmadı — '+html.escape(str(blocked or 'VERİ BEKLENİYOR')[:160])
        summary=old_summary+'\n\n'+note+'\n'+clock
        if len(summary.encode('utf-16-le'))//2>3500:
            summary=('🏀 <b>'+html.escape(original['home']['official_name'])+' – '+
                html.escape(original['away']['official_name'])+'</b>\n'+note+'\n'+clock+
                '\nMevcut ayrı model özeti: Model / Kaynak düğmesinde.')
        pages('audit',extra('<b>P0 GÜNCEL ADAY DURUMU</b>\n'+note+'\n'+clock)+
            extra(old_summary)+existing('audit'))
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
        pages('audit',[canonical]+extra('<b>AYRI V1/V3 MODEL VE KAYNAK ÖZETİ</b>\n'+old_summary)+existing('audit'))
        pages('period',extra(nba_p0_scenario_text(paired))+['<b>AYRI ÖNCEKİ MODEL — P0 DEĞİL</b>']+existing('period'))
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
        observations={}
        for row in review['payload']['records']:
            if row.get('player_id'):
                observations.setdefault(row['player_id'],[]).append(row)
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
                rr=observations.get(pid,[])
                label=html.escape(rr[0]['player_name'] if rr else pid)
                statuses=' / '.join(html.escape(str(v['source'])+': '+str(v['status'])) for v in rr)
                notes=[]
                if pid in p['confirmed_absences'][side]:notes.append('iki kaynak OUT')
                if pid in p['official_only_out']:notes.append('yalnız resmî OUT — koşullu')
                if pid in p['unseen_current_roster_players'][side]:notes.append('tarihsel rol gözlenmedi')
                roster.append(label+' ['+html.escape(pid)+']: '+n(hist.get(pid,0))+' → '+n(cur.get(pid,0))+' dk'+
                    (' · '+statuses if statuses else '')+(' · '+', '.join(notes) if notes else ''))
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
    if len(summary.encode('utf-16-le'))//2>3500:raise ValueError('P0_MOBILE_SUMMARY_BUDGET')
    entry['summary']=summary
    token=secrets.token_hex(6)
    cache_report(cache,token,entry)
    result.update(html=summary,html_parts=[summary],reply_markup=keyboard(token,include_archive=True),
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
