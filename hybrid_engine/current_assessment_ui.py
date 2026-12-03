"""Read-only two-clock presentation for an immutable first NBA forecast.

This module never trains, fetches a source, promotes a candidate, or edits the
original prediction. A later research candidate appears only with its native
publication clock; player and bookmaker inputs are NOT represented as applied.
"""
import asyncio
import html
from threading import Event
import time

from telegram_delivery import tsi
from hybrid_engine.assessment_selection import READ_SECONDS as CURRENT_READ_DEADLINE_SECONDS, select_assessment
from hybrid_engine.market_direction_ui import number, line_number
from hybrid_engine.current_assessment import POLICY
from hybrid_engine.nba_score_fallback import VERSION as SCORE_FALLBACK
from hybrid_engine.time_policy import MODEL_AGE_WARNING_SECONDS


def two_clock_text(context,assessments,*,now=None):
    when=int(time.time()) if now is None else now
    if type(when) is not int or not isinstance(context,dict):
        raise ValueError("DUAL_CLOCK_CONTEXT_REQUIRED")
    original=context.get("prediction")
    initial_time=context.get("prediction_generated_at_utc")
    base=['🔒 İLK TAHMİN — SADECE ARŞİV']
    if (isinstance(original,dict) and
            all(type(original.get(k)) in (int,float) for k in ("home","away","total")) and
            type(initial_time) is int):
        base.append(f"İlk skor: {original['home']:.2f} – {original['away']:.2f} · Toplam {original['total']:.2f}")
        base.append('İlk tahmin üretimi: '+tsi(initial_time))
    latest=assessments.latest(context)
    if latest is None:
        return '\n'.join([
            '⚠️ GÜNCEL MODEL SKORU HENÜZ YAYIMLANMADI',
            'Ana skor güncellenmedi; ilk tahmin canlı tahmin olarak kullanılamaz.',
            'Oyuncu ve piyasa gözlemleri tek başlarına güncel skor hesaplandığı anlamına gelmez.',
            '']+base)
    candidate=latest['candidate']
    age=when-latest['prediction_generated_at_utc']
    fresh=(0<=age<=POLICY['candidate_freshness_seconds'] and when<context['fixture_start_utc'] and
           0<=when-latest['parameter_fit_cutoff_utc']<=POLICY['maximum_model_age_seconds'])
    if not fresh:
        return '\n'.join([
            '⚠️ SON ARAŞTIRMA SKORU GÜNCEL DEĞİL (ARŞİV)',
            'Son değerlendirme üretimi: '+tsi(latest['prediction_generated_at_utc']),
            'Yeni saatli değerlendirme doğrulanmadan eski skor güncel olarak sunulmaz.',
            'Oyuncu ve piyasa gözlemleri ilk tahminin matematiğine uygulanmış sayılmaz.',
            '']+base)
    if candidate.get('model')==SCORE_FALLBACK:
        return '\n'.join([
            '🏀 GÜNCEL ADAY · LİG SKORUYLA DENGELENEN TOPLAM',
            f"Ev {candidate['home']:.2f} · Dep {candidate['away']:.2f} · Toplam {candidate['total']:.2f}",
            'Kayıt zamanı '+tsi(latest['prediction_generated_at_utc']),
            'Tempo hesabı için box-score geçmişi yetersiz. İlk skor farkı ve doğrulanmış lig sonuçları kullanıldı.',
            'Kalibrasyon bekliyor. Bu adaydan piyasa yönü çıkarılmıyor.',
            '']+base)
    lines=['🧪 GÜNCEL AYRI ARAŞTIRMA SKORU — NORMAL SÜRE (ÖNCEKİ V3 KAYDINDAN)',
        f"Ev {candidate['home']:.2f} · Dep {candidate['away']:.2f} · Toplam {candidate['total']:.2f}",
        'V3 skorunun kaydedilmiş hesap zamanı: '+tsi(latest['prediction_generated_at_utc']),
        'Kayıttaki en geç kaynak kabul zamanı: '+tsi(latest['source_available_max_utc']),
        'Model eğitim kesiti: '+tsi(latest['parameter_fit_cutoff_utc']),
        'Bu /analyze komutunda yeni V3 skor hesaplanmadı; önceden kaydedilmiş aday okundu.',
        'Kaynak kabul zamanı, bütün kadro/haber/piyasa bilgilerinin canlı olarak yenilendiği anlamına gelmez.']
    if isinstance(original,dict) and type(original.get('total')) in (int,float):
        lines.append(f"İlk tahmine göre toplam fark: {candidate['total']-original['total']:+.2f} sayı")
    if when-latest['parameter_fit_cutoff_utc']>=MODEL_AGE_WARNING_SECONDS:
        lines.append('⚠️ Model eğitim kesiti 6 saatten eski; yeni kaynak yenilemesi/fit doğrulanmalı.')
    lines.extend([
        'Güncel tempo/verimlilik hesabıdır; doğrulanmış OUT/oyuncu dakikaları,',
        'takım haberleri ve piyasa fiyat hareketleri skor katsayısına DAHİL EDİLMEDİ.',
        'NOT_CALIBRATED · Gerçek zamanlı otomatik oyuncu etkisi henüz aktif değil.',
        '🔒 İlk V1 arşiv kaydı maç kimliği ve karşılaştırma için okundu; değiştirilmedi.'])
    return '\n'.join(lines+['']+base)



def current_panels(context, assessment, *, now):
    """Display one verified, time-scoped candidate across all numeric panels.

    The immutable original remains in Model / Kaynak; never splice its quarter
    paths or quantiles into a newer assessment. No network calls or fitting.
    """
    import math

    def unavailable(reason):
        warning=('⛔ <b>GÜNCEL ARAŞTIRMA PROJEKSİYONU YOK</b>\n'+
                 html.escape(reason)+'\nİlk V1 tahmininin sayıları ayrı 🗃 V1 İlk Tahmin — Arşiv düğmesindedir.')
        return dict(period=warning, ranges=warning, fresh=False, valid_until=None)

    if not isinstance(assessment, dict):
        return unavailable('CURRENT_ASSESSMENT_NOT_PUBLISHED')
    stamp=assessment.get('prediction_generated_at_utc')
    cutoff=assessment.get('parameter_fit_cutoff_utc')
    tip=context.get('fixture_start_utc')
    if any(type(v) is not int for v in (stamp, cutoff, tip)):
        return unavailable('CURRENT_ASSESSMENT_CLOCK_UNVERIFIED')
    if not (0 <= now-stamp <= POLICY['candidate_freshness_seconds'] and 0 <= now-cutoff <= POLICY['maximum_model_age_seconds'] and now < tip):
        return unavailable('CURRENT_ASSESSMENT_STALE_OR_STARTED')
    candidate=assessment.get('candidate') or {}
    quarters=candidate.get('quarters')
    halves=candidate.get('halves')
    def pair_valid(value):
        return (isinstance(value,(list,tuple)) and len(value)==2 and
                all(type(x) in (int,float) and math.isfinite(x) and x>=0 for x in value))
    if (not isinstance(quarters,(list,tuple)) or len(quarters)!=4 or
            not isinstance(halves,(list,tuple)) or len(halves)!=2 or
            not all(pair_valid(p) for p in [*quarters,*halves])):
        return unavailable('CURRENT_PERIOD_PATHS_NOT_VERIFIED')
    if (not all(type(candidate.get(k)) in (int,float) and math.isfinite(candidate[k])
                for k in ('home','away','total')) or
            any(abs(sum(quarters[i][side] for i in range(4))-candidate[name])>1e-4
                for side,name in ((0,'home'),(1,'away'))) or
            abs(candidate['home']+candidate['away']-candidate['total'])>1e-4 or
            any(abs(sum(quarters[i][side] for i in indices)-halves[j][side])>1e-4
                for j,indices in enumerate(((0,1),(2,3))) for side in (0,1))):
        return unavailable('CURRENT_PERIOD_SCORE_CONSERVATION_FAILED')
    intervals=assessment.get('intervals')
    if not isinstance(intervals,dict) or intervals.get('status')=='UNSUPPORTED':
        return unavailable('CURRENT_INTERVALS_NOT_VERIFIED')
    bands=intervals.get('markets',{})
    quantiles=('p05','p10','p25','p50','p75','p90','p95')
    required=('TOTAL','HOME','AWAY','MARGIN','1Q','2Q','3Q','4Q','1H','2H')
    if (not isinstance(bands,dict) or
            any(not isinstance(bands.get(k),dict) for k in required) or
            any(not all(type(bands[k].get(key)) in (int,float) and math.isfinite(bands[k][key])
                        for key in quantiles) or
                    any(bands[k][quantiles[i]]>bands[k][quantiles[i+1]]
                        for i in range(len(quantiles)-1)) for k in required)):
        return unavailable('CURRENT_DISTRIBUTION_NOT_VERIFIED')
    validity=min(stamp+POLICY['candidate_freshness_seconds'],cutoff+POLICY['maximum_model_age_seconds'],tip)
    if candidate.get('model')==SCORE_FALLBACK:
        model_label='toplam dengeleme adayı'
    else:
        model_label='V3' if context.get('league', 'NBA') == 'NBA' else 'Avrupa adayı'
    source = f"Kayıtlı {model_label} · {tsi(stamp)}"
    if now-cutoff >= MODEL_AGE_WARNING_SECONDS:
        source += '\n⚠️ Model eğitim kesiti 6 saatten eski.'
    quarter_names = ['1. çeyrek', '2. çeyrek', '3. çeyrek', '4. çeyrek']
    half_names = ['İlk yarı', 'İkinci yarı']
    lines = ['📊 <b>Periyot tahminleri</b>', 'Ev – Deplasman · Toplam sayı', 'Normal süre', '']
    for names, pairs in ((quarter_names, quarters), (half_names, halves)):
        for label, (home, away) in zip(names, pairs):
            lines.append(f'{label}   {number(home)} – {number(away)}   ·   {number(home+away)}')
        lines.append('')
    lines.extend([f"<b>Maç toplamı  {number(candidate['total'])}</b>", source])
    groups = (
        ('Maç ve takımlar', [('TOTAL', 'Maç toplamı'), ('HOME', 'Ev sahibi'),
                             ('AWAY', 'Deplasman'), ('MARGIN', 'Ev farkı')]),
        ('Çeyrekler', list(zip(('1Q','2Q','3Q','4Q'), quarter_names))),
        ('Yarılar', list(zip(('1H','2H'), half_names))),
    )
    range_pages = []
    for title, markets in groups:
        rows = [f'🎯 <b>Sayı aralıkları · {title}</b>', 'Normal süre · Ham simülasyon']
        for key, label in markets:
            band = bands[key]
            rows.extend(['', f"<b>{label}</b> · Medyan {line_number(band['p50'])}",
                         f"Orta %50   {line_number(band['p25'])}–{line_number(band['p75'])}",
                         f"%80   {line_number(band['p10'])}–{line_number(band['p90'])}   ·   "
                         f"%90   {line_number(band['p05'])}–{line_number(band['p95'])}"])
        rows.extend(['', source, 'Bantların geçmiş maçlardaki kapsaması doğrulanmadı.'])
        range_pages.append('\n'.join(rows))
    return dict(period='\n'.join(lines), ranges='\n\n'.join(range_pages),
                range_pages=range_pages, fresh=True, valid_until=validity)


def mobile_score(context, assessment, now):
    candidate = assessment['candidate']
    band = assessment['intervals']['markets']['TOTAL']
    names = [html.escape(context[side]['official_name']) for side in ('home','away')]
    fallback=candidate.get('model')==SCORE_FALLBACK
    source='Kayıtlı toplam dengeleme adayı' if fallback else 'Kayıtlı V3'
    lines = [f'🏀 <b>{names[0]} – {names[1]}</b>',
             'NBA · ' + tsi(context['fixture_start_utc']) + ' · Normal süre', '',
             f"Ev {number(candidate['home'])}   ·   Deplasman {number(candidate['away'])}",
             f"<b>Beklenen toplam  {number(candidate['total'])}</b>",
             f"Orta %50 aralık   {line_number(band['p25'])}–{line_number(band['p75'])}", '',
             source+' · '+tsi(assessment['prediction_generated_at_utc']),
             'Oyuncu etkisi uygulanmadı · Kalibrasyon bekliyor.']
    if fallback:
        lines.append('Box-score geçmişi yetersiz. Toplam, lig skorlarıyla dengelendi.')
    if now-assessment['parameter_fit_cutoff_utc'] >= MODEL_AGE_WARNING_SECONDS:
        lines.append('⚠️ Model eğitim kesiti 6 saatten eski.')
    return '\n'.join(lines)


def bound_current_market_cards(context, assessment, entry, *, now):
    """Only previously evaluated, native, not-yet-expired prices for this exact candidate.

    Does not recalculate odds or invent prices; source evaluation and original
    forecast are independent. Any missing binding fails closed.
    """
    import math
    from core.team_identity import digest

    if not isinstance(assessment,dict) or not isinstance(entry,dict):
        return []
    if assessment.get('candidate',{}).get('model')==SCORE_FALLBACK:
        return []
    snap=entry.get('research_market_snapshot')
    cards=entry.get('research_market_cards')
    if not isinstance(snap,dict) or not isinstance(cards,list):
        return []
    if (snap.get('current_assessment_sha256')!=digest(assessment) or
            snap.get('linked_original_snapshot_sha256')!=digest(context) or
            snap.get('fixture_id')!=context.get('fixture_id') or
            snap.get('fixture_start_utc')!=context.get('fixture_start_utc') or
            snap.get('prediction_generated_at_utc')!=assessment.get('prediction_generated_at_utc') or
            type(snap.get('model_digest')) is not str or not snap['model_digest']):
        return []
    q=assessment.get('candidate') or {}
    quarters=q.get('quarters')
    if not isinstance(quarters,(list,tuple)) or len(quarters)!=4:
        return []
    def expected(part,kind):
        if part=='FULL':pairs=quarters
        elif part=='1H':pairs=quarters[:2]
        elif part=='2H':pairs=quarters[2:]
        elif part in ('1Q','2Q','3Q','4Q'):pairs=[quarters[int(part[0])-1]]
        else:return None
        h=sum(p[0] for p in pairs)
        a=sum(p[1] for p in pairs)
        return {'TOTAL':h+a,'HOME':h,'AWAY':a,
                'HOME_HANDICAP':h-a,'WINNER':h-a}.get(kind)
    chosen=[]
    for card in cards[:128]:
        if not isinstance(card,dict):continue
        mean=card.get('mean');expect=expected(card.get('period'),card.get('market'))
        if (card.get('current') is not True or
            type(card.get('valid_until_utc')) is not int or
            now>=card['valid_until_utc'] or
            type(card.get('asof_utc')) is not int or card['asof_utc']>now or
            type(card.get('available_at_utc')) is not int or
            card['available_at_utc']>card['asof_utc'] or
            card.get('fixture_id')!=context.get('fixture_id') or
            card.get('tipoff_utc')!=context.get('fixture_start_utc') or
            card.get('model_digest')!=snap['model_digest'] or
            card.get('prediction_utc')!=assessment['prediction_generated_at_utc'] or
            type(mean) not in (int,float) or not math.isfinite(mean) or
            expect is None or abs(mean-expect)>1e-8 or
            not isinstance(card.get('prices'),dict) or not card['prices']):
            continue
        chosen.append(card)
    return chosen


def current_period_market_summary(cards):
    """Compact seven-period reference, not a cross-source ranking or a new model."""
    from hybrid_engine.market_direction_ui import direction,order
    chosen={}
    for card in order(cards):
        lines=chosen.setdefault((card['period'],card['market']),{})
        lines.setdefault(card['line'],card)
    lines=['📊 <b>Periyot / piyasa · normal süre</b>',
           'Tekil baremler gösterilir. Farklı baremler Piyasa bölümünde. Kalibre edilmiş güven yok.']
    for part,label in (('1Q','1Ç'),('2Q','2Ç'),('3Q','3Ç'),('4Q','4Ç'),
                       ('1H','İY'),('2H','2Y'),('FULL','MS')):
        bits=[]
        for kind,name in (('TOTAL','Toplam'),('HOME_HANDICAP','Hcp')):
            prices=chosen.get((part,kind),{})
            if not prices:
                bits.append(name+' barem yok')
                continue
            if len(prices)>1:
                bits.append(name+' '+str(len(prices))+' farklı barem')
                continue
            card=next(iter(prices.values()))
            line=card['line'];mean=card['mean']
            delta=mean+line if kind=='HOME_HANDICAP' else mean-line
            bits.append(f'{name} {number(mean)}/{line_number(line)} Δ {number(delta)} {html.escape(direction(card))}')
        lines.append(label+' · '+' | '.join(bits))
    return '\n'.join(lines)


def current_price_pages(ranked, valid_until):
    from hybrid_engine.market_direction_ui import render

    header='📈 <b>V3 ARAŞTIRMA ADAYI | ZAMAN DAMGALI FİYAT GÖZLEMİ</b>\n'
    return ([header+('Ham simülasyon · Ödeme kapsamı satırda.'
                     if card.get('contract') else 'Ham NORMAL SÜRE simülasyonu · uzatma ve ödeme kuralları doğrulanmadı.')
             +'\n\n'+render(card) for card in ranked],
            [min(valid_until,card['valid_until_utc']) for card in ranked])


def missing_current_market_card(assessment,entry,panels):
    """Price-free, verified V3 reference on an empty native quote binding.

    Model output is not a bookmaker line, a market quote, an estimated win
    probability, or a price-derived edge. Never display stale V3 numbers.
    """
    import math
    if isinstance(assessment,dict) and assessment.get('candidate',{}).get('model')==SCORE_FALLBACK:
        return ('📈 <b>Piyasa karşılaştırması bekliyor</b>\n'
                'Lig skoruyla dengelenen aday, skor değerlendirmesi için kayıtlı. '
                'Bu aday için piyasa yönü veya kazanma olasılığı yayımlanmıyor.')
    statuses={
        'PROVIDER_NOT_CONFIGURED':'Piyasa sağlayıcı adaptörü bu testte bağlı değil.',
        'KEY_NOT_AVAILABLE_IN_TEST_PROCESS':'The Odds API anahtarı bu test sürecinde yok.',
        'PROVIDER_REVIEW_PENDING':'Sağlayıcı denetimi henüz sonuçlanmadı.',
        'PROVIDER_REVIEW_UNAVAILABLE':'Sağlayıcı denetimi tamamlanamadı; kesin neden doğrulanmadı.',
        'PROVIDER_REVIEW_TIMEOUT':'Sağlayıcı denetimi süre sınırına ulaştı.',
        'PROVIDER_REVIEW_STORAGE_OR_IO':'Yerel kanıt deposu veya dosya erişimi başarısız.',
        'PROVIDER_REVIEW_SQLITE_ERROR':'Yerel SQLite denetimi başarısız.',
        'PROVIDER_REVIEW_VALIDATION_FAILED':'Kaynak veya rapor doğrulaması başarısız.',
        'NATIVE_PRICE_ADMISSION_FAILED':'Kaynak fiyatlarının kimlik veya zaman kanıtı kabul edilmedi.',
        'MODEL_DISTRIBUTION_UNAVAILABLE':'Kaynak gözlemi var; eşleşen model dağılımı doğrulanamadı.',
        'CONTRACT_EVALUATION_FAILED':'Kaynak gözlemi var; sözleşme hesabı tamamlanamadı.',
        'CURRENT_REVIEW_ARCHIVE_FAILED':'Kaynak gözlemi var; karar arşivi doğrulanamadı.',
        'CURRENT_REVIEW_RENDER_FAILED':'Karar raporu görüntüye dönüştürülemedi.',
        'MARKET_MODEL_REVIEW_TIMEOUT':'Kaynak gözlemi alındı; model dağılımı süre sınırına ulaştı.',
        'PRIMARY_PRICES_PRESENT_SECONDARY_DEFERRED':'Birincil fiyatlar alındı; ikincil sorgular ertelendi.',
        'PROVIDER_STATUS_UNAVAILABLE':'Sağlayıcı durum raporu alınamadı.',
        'LOCAL_DAILY_REQUEST_BUDGET':'Yerel günlük sağlayıcı istek bütçesi doldu.',
        'PROVIDER_QUOTA_EXHAUSTED':'Sağlayıcının istek kotası doldu.',
        'RATE_LIMITED':'Sağlayıcı istekleri hız sınırına takıldı.',
        'EXACT_FIXTURE_MATCH_REQUIRED':'Sağlayıcı maçı yerel fikstürle eşleştiremedi.',
        'LEAGUE_NOT_AVAILABLE_FROM_PROVIDER':'Sağlayıcı bu ligi etkin sunmuyor.',
        'NO_FRESH_SUPPORTED_PRICES':'Kaynakta geçerli desteklenen barem bulunamadı.',
        'OBSERVED_RULES_AND_CALIBRATION_PENDING':'Kaynak gözlemi var ama aynı V3 adayıyla fiyat ve ödeme kuralı birlikte doğrulanmadı.',
        'PROVIDER_REVIEW_ALREADY_RUNNING':'Başka bir sağlayıcı denetimi çalışıyor.',
        'LOCAL_EVIDENCE_STORAGE_FULL':'Yerel sağlayıcı kanıt alanı dolmuş.',
        'POST_TIPOFF_NO_CURRENT_API_BACKFILL':'Maç başladı; maç öncesi fiyat sorgulanamaz.',
    }
    source=entry.get('research_market_source_status')
    if not isinstance(source,str) or len(source)>100 or not source.replace('_','').isalnum():
        source='PROVIDER_STATUS_UNAVAILABLE'
    lines=[
        '⛔ <b>GÜNCEL ADAYLA EŞLEŞMİŞ PİYASA HESABI YOK</b>',
        'Doğrulanmış ve süresi dolmamış bahis şirketi baremi/oranı mevcut V3 adayıyla eşleştirilmedi.',
        '<b>Sağlayıcı denetimi:</b> '+html.escape(source),
        html.escape(statuses.get(source,'Sağlayıcı verisi uygunluk koşullarını karşılamadı; ayrıntı Model / Kaynak panelinde.')),
    ]
    if panels.get('fresh') is True and isinstance(assessment,dict):
        q=assessment.get('candidate') or {}
        quarters=q.get('quarters')
        values=(q.get('home'),q.get('away'),q.get('total'))
        if (type(quarters) in (list,tuple) and len(quarters)==4 and
                all(type(v) in (int,float) and math.isfinite(v) for v in values) and
                all(type(p) in (list,tuple) and len(p)==2 and
                    all(type(v) in (int,float) and math.isfinite(v) for v in p) for p in quarters)):
            home,away,total=values
            h1=sum(float(p[0])+float(p[1]) for p in quarters[:2])
            h2=sum(float(p[0])+float(p[1]) for p in quarters[2:])
            lines.extend([
                '',
                '📊 <b>V3 MODEL REFERANSI — BAHİS BAREMİ DEĞİLDİR</b>',
                f'Model maç toplamı: {total:.2f} sayı',
                f'Model takım toplamları: Ev {home:.2f} · Deplasman {away:.2f}',
                f'Model ev farkı: {home-away:+.2f} sayı',
                f'Model 1H / 2H toplamı: {h1:.2f} / {h2:.2f} sayı',
                'Bu değerler kaydedilmiş V3 simülasyonunun ortalamalarıdır; oran, bahis çizgisi, üst/alt önerisi veya beklenen getiri değildir.',
            ])
    else:
        lines.extend(['','Güncel doğrulanmış V3 sayı paketi yok; eski V1/V3 skorları piyasa referansı olarak kullanılmadı.'])
    lines.extend(['','İlk V1 piyasa kayıtları ayrı V1 İlk Tahmin — Arşiv düğmesindedir.',
                  'NOT_CALIBRATED · Kaynak oranı ve ödeme kapsamı doğrulanmadan bahis avantajı/güven yüzdesi hesaplanmaz.'])
    return '\n'.join(lines)



def bound_audit_provenance(audit, assessment, panels):
    """Label original-model evidence separately from a later research candidate.

    Read-only UI annotation: no prediction/ledger/source rewrite and no claim
    of independent candidate calibration, player model, or verified bookmaker edge.
    """
    from core.team_identity import digest

    if not isinstance(audit,str):
        audit=''
    first_card='🛡 <b>TAHMİN SAĞLIK KARTI</b>'
    first_model='<b>MODEL DENETİMİ</b>'
    if first_card in audit:
        audit=audit.replace(first_card, first_card+
            '\n<i>KAPSAM: İLK KAYITLI V1 TAHMİNİ. '
            'Aşağıdaki geçmiş sonuç sayısı, MAE, simülasyon ve kaynak değerleri '
            'ayrı güncel araştırma adayının performansı değildir.</i>',1)
    if first_model in audit:
        audit=audit.replace(first_model,first_model+
            '\n<i>İLK KAYITLI TAHMİNİN kaynak/model denetimi (V1); '
            'güncel adayla karıştırılmamalıdır.</i>',1)
    if panels.get('fresh') and isinstance(assessment,dict):
        candidate=assessment.get('candidate') or {}
        stamp=assessment.get('prediction_generated_at_utc')
        cutoff=assessment.get('parameter_fit_cutoff_utc')
        source=assessment.get('source_available_max_utc')
        provenance=('Köken · İlk tahminin beklenen farkı ve doğrulanmış lig toplamı. '
                    'Periyotlar NBA normal süre sonuçlarından dağıtıldı. Piyasa yönü bekliyor.'
                    if candidate.get('model')==SCORE_FALLBACK else
                    'KÖKEN: V3 tahmini kendi doğrulanmış aday arşivinden okundu. '
                    'V1 kaydı maç kimliği/orijinal SHA bağı ve karşılaştırma içindir; '
                    'V1 skor ve periyot değerleri V3 skoru olarak kopyalanmadı.\n'
                    'Bu Telegram isteğinde V3 skoru yeniden hesaplanmadı.')
        status=('🧪 <b>AYRI GÜNCEL ARAŞTIRMA ADAYI — '
                'MODEL/KAYNAK AYRIMI</b>\n'+
                'Aday model: '+html.escape(str(candidate.get('model','KİMLİK_YOK')))+'\n'+
                'Aday kayıt SHA: '+digest(assessment)[:16]+'\n'+
                'Skor üretimi: '+(tsi(stamp) if type(stamp) is int else 'BİLİNMİYOR')+'\n'+
                'Veri üst zamanı: '+(tsi(source) if type(source) is int else 'BİLİNMİYOR')+'\n'+
                'Model eğitim kesiti: '+(tsi(cutoff) if type(cutoff) is int else 'BİLİNMİYOR')+'\n'+
                'NOT_CALIBRATED · Güncel aday için bağımsız doğrulanmış '
                'güven/MAE veya oyuncu etkisi kanıtı yok.\n'
                'İlk V1 sağlık kartı bu adaya taşınmadı.\n'
                +provenance+'\n'+model_inputs(assessment))
    else:
        status=('⛔ <b>GÜNCEL ARAŞTIRMA ADAYI DENETİMİ YOK</b>\n'
                'İlk V1 sağlık kartı güncel adayın hesabı veya güveni değildir.')
    if first_model in audit:
        audit=audit.replace(first_model,status+'\n\n'+first_model,1)
    else:
        audit+='\n\n'+status
    return audit


def model_inputs(assessment):
    features=assessment.get('features') or {}
    used=[label for field,value,label in (
        ('team_efficiency','APPLIED','Takım verimliliği'),
        ('team_efficiency','REGULATION_TEAM_ATTACK_DEFENSE','Normal süre takım hücumu ve savunması'),
        ('team_efficiency','ORIGINAL_MARGIN_AND_LEAGUE_TOTAL','İlk skor farkı ve lig medyanı'),
        ('box_pace','APPLIED_BOX_ESTIMATE_NOT_MEASURED_PBP','Box-score tempo tahmini'),
        ('opponent_form','APPLIED','Rakip ve form'),
        ('periods','STOCHASTIC_CORRELATED','Ortak periyot simülasyonu'),
    ) if features.get(field)==value]
    missing=[label for field,value,label in (
        ('players','NOT_APPLIED_REQUIRES_VERIFIED_MINUTES_AND_FITTED_PLAYER_MODEL','Oyuncu etkisi'),
        ('box_pace','NOT_APPLIED_INSUFFICIENT_BOX_HISTORY','Box-score temposu (geçmiş yetersiz)'),
        ('news','OBSERVATION_ONLY_NOT_PLAYER_EFFECT','Haber etkisi'),
        ('rest_travel','NOT_APPLIED','Dinlenme ve seyahat'),
        ('overtime','NO_VERIFIED_PATHS','Uzatma'),
        ('market','SEPARATE_CURRENT_PRICE_REVIEW','Piyasa fiyatı'),
        ('market','NOT_APPLIED_SCORE_FALLBACK_ONLY','Piyasa fiyatı'),
    ) if features.get(field)==value]
    lines=['Hesaba giren · '+(', '.join(used) or 'Kayıtta bu ayrıntı yok')]
    if missing:
        lines.append('Hesaba girmeyen · '+', '.join(missing))
    return '\n'.join(lines)



def pending_issue(assessments,context,now):
    from hybrid_engine.research_diagnostics import code
    from hybrid_engine.time_policy import PREMATCH_MINIMUM_LEAD_SECONDS
    if now>=context['fixture_start_utc']-PREMATCH_MINIMUM_LEAD_SECONDS:
        return 'CURRENT_PREMATCH_WINDOW_CLOSED'
    report=getattr(assessments,'last_report',None) or {}
    for attempt in report.get('captures',[]):
        if attempt.get('fixture_id')==context['fixture_id'] and attempt.get('status')=='ABSTAIN':
            return code(attempt.get('reason'))
    if (report.get('requested_fixture_id')==context['fixture_id']
            and report.get('requested_fixture_status')=='NOT_ELIGIBLE'):
        return 'CURRENT_REQUESTED_FIXTURE_NOT_ELIGIBLE'
    return 'CURRENT_RESEARCH_BACKGROUND_PENDING'


def install_dual_clock_display(state,assessments,*,provider_bridge=None):
    """Supersede the original display wrapper without changing model source pins."""
    base=state['verified_analysis_service']
    class Display:
        ledger=getattr(base,'ledger',None)
        def __init__(self):self.base=base
        async def analyze(self,league,*args):
            return await self.present(await base.analyze(league,*args))

        async def present(self,response,*,reuse_price_source=False):
            if response.get('status') not in ('ANALYSIS_OK','EUROPE_HYBRID_OK','FORWARD_EUROLEAGUE_OK','FROZEN_REPLAY_OK'):return response
            # A preselected rotation is rendered by the outer wrapper. No V3 re-selection.
            if response.get('rotation_selection') is not None:return response
            context=response.get('snapshot');entry=None
            keyboard=response.get('reply_markup')
            if keyboard:
                try:
                    token=keyboard.inline_keyboard[0][0].callback_data.split(':')[1]
                    entry=state.get('premium_reports',{}).get(token)
                    if context is None and entry:context=entry.get('europe_context')
                except (AttributeError,IndexError,TypeError,KeyError):
                    pass
            if context is None:return response
            if entry and entry.get('europe_context'):
                context=entry['europe_context']
            # NBA resolves the revision before price retrieval. Reuse it even
            # if it timed out or the worker has archived a new revision since.
            selection=response.get('assessment_selection')
            if selection is None:
                selection=await select_assessment(assessments,context,timeout=CURRENT_READ_DEADLINE_SECONDS)
            selected=selection.record
            update_issue=selection.issue
            reference=selection.reference
            source_pin=response.get('provider_report_pin')
            secondary_pages=[]
            if (entry and provider_bridge is not None and source_pin and reference
                    and context.get('league')=='NBA'):
                from hybrid_engine.current_market_lookup import IndexedMarketReader, review_saved_nba_source
                from hybrid_engine.api_basketball_odds import model_reference_pages
                from hybrid_engine.isolated_execution import optional_source_thread

                def secondary():
                    bound=IndexedMarketReader(assessments,reference).available_market_context(context)
                    if not bound:return []
                    snapshot,distribution=bound
                    if snapshot['current_assessment_sha256']!=reference.sha256:return []
                    return model_reference_pages(provider_bridge,source_pin,context,distribution,now=int(time.time()))

                cancel=Event()
                async def read_prices(fn,*args):
                    try:
                        return await asyncio.wait_for(optional_source_thread(fn,*args),timeout=5)
                    except (ValueError,KeyError,TypeError,OSError,TimeoutError,asyncio.TimeoutError):
                        return None

                review=None
                if reuse_price_source and selected['candidate'].get('model')!=SCORE_FALLBACK:
                    try:
                        secondary_pages,review=await asyncio.gather(read_prices(secondary),
                            read_prices(review_saved_nba_source,provider_bridge,source_pin,context,reference,cancel))
                    finally:
                        cancel.set()
                else:
                    secondary_pages=await read_prices(secondary)
                if review:
                    entry['research_market_snapshot']=review['market_candidate_snapshot']
                    entry['research_market_cards']=review['cards']
                    entry['research_market_source_status']=review['market_review_status']
            # Sample the clock after any archived price read. The selected
            # candidate may expire even when the fallback itself succeeded.
            now=int(time.time())
            if update_issue:
                content=('⚠️ GÜNCEL TAHMİN DOĞRULANAMADI. '
                         'Eski kayıt arşivde korundu; güncel skor yayımlanmıyor.')
            else:
                from types import SimpleNamespace
                content=two_clock_text(context,SimpleNamespace(latest=lambda _:selected),now=now)
            if selected is None and context.get('league')=='NBA':
                update_issue=update_issue or pending_issue(assessments,context,int(time.time()))
            if update_issue:
                content='Güncel model hesap engeli: '+update_issue+'\n'+content
            # Publish a headline only when the full score/period/interval set
            # is from one fresh candidate, rather than mixed first-record rows.
            panels=None
            if entry and context.get('league')=='NBA':
                panels=current_panels(context,selected,now=now)
                if not panels['fresh']:
                    # Queue this fixture for the next serial background cycle.
                    # No fit/source fetch or unbounded wait inside /analyze.
                    cycle=state.get('research_cycle')
                    request=getattr(cycle,'request_fixture',None)
                    if callable(request):
                        try:request(context)
                        except (ValueError,KeyError,TypeError,RuntimeError):pass
                content=content.partition('\n🔒 İLK TAHMİN — SADECE ARŞİV')[0]
                if not panels['fresh'] and selected is not None:
                    content=('⚠️ GÜNCEL MODEL SAYISAL PAKETİ DOĞRULANMADI. '
                             'Özet, periyotlar ve aralıklar aynı kayıtla doğrulanmadan '
                             'güncel skor yayımlanmıyor.\n'+panels['period'])
            prefix=html.escape(content)+'\n\n'
            result=dict(response);parts=list(response.get('html_parts') or [response['html']])
            if entry and context.get('league')=='NBA':
                # The entire first-score card moves to Model / Kaynak, not
                # the main headline. Never present replayed V1 as latest.
                old=entry.get('summary','')
                from hybrid_engine.elite_render import split_blocks
                if panels['fresh']:
                    headline = mobile_score(context, selected, int(time.time()))
                    result['compact_candidate_summary'] = True
                else:
                    headline = ('<b>🏀 ZEYNAL | GÜNCEL TAHMİN BEKLENİYOR</b>\n'+
                                html.escape(str(context['home']['official_name']))+' 🆚 '+
                                html.escape(str(context['away']['official_name']))+'\n\n'+prefix)
                original_period=entry['sections'].get('period','')
                original_ranges=entry['sections'].get('ranges','')
                original_market=entry.pop('first_model_market_pages',None) or entry['section_pages'].get('market') or [
                    entry['sections'].get('market','')]
                # Preserve the usable prior presentation when V3 is pending.
                # Never advertise its immutable score as a freshly calculated V3.
                if not panels['fresh'] and old:
                    fallback=('📊 <b>İLK KAYITLI V1 REFERANSI — V3 DEĞİL</b>\n'+old)
                    if len((headline+fallback).encode('utf-16-le'))//2<=3500:
                        headline+=fallback
                audit=bound_audit_provenance(entry['sections'].get('audit',''),selected,panels)
                if panels['fresh'] and isinstance(context.get('prediction'), dict):
                    original_total = context['prediction'].get('total')
                    if type(original_total) in (int, float):
                        delta = selected['candidate']['total'] - original_total
                        label='Aday' if selected['candidate'].get('model')==SCORE_FALLBACK else 'V3'
                        audit += f'\n{label} toplamının ilk V1 tahmininden farkı: {delta:+.2f} sayı.'
                # Model / Kaynak holds model provenance and V1 health evidence,
                # not all V1 numeric pages. The numerical first forecast is
                # explicitly navigable under its own archive button.
                entry['sections']['audit']=(audit+
                    '\n\n🗃 <b>İLK V1 SKORU, PERİYOTLARI VE ARALIKLARI</b>\n'
                    'Ayrı V1 İlk Tahmin — Arşiv düğmesindedir. '
                    'Bu V1 değerleri güncel V3 skoru değildir.')
                entry['section_pages']['audit']=split_blocks(entry['sections']['audit'].splitlines(),limit=3200)
                archive_blocks=[
                    '<b>V1 İLK TAHMİN — DEĞİŞMEZ ARŞİV | SKOR</b>\n'+old,
                    '<b>V1 İLK TAHMİN — DEĞİŞMEZ ARŞİV | PERİYOTLAR</b>\n'+original_period,
                    '<b>V1 İLK TAHMİN — DEĞİŞMEZ ARŞİV | ARALIKLAR</b>\n'+original_ranges,
                    *['<b>V1 İLK TAHMİN — DEĞİŞMEZ ARŞİV | PİYASA</b>\n'+page for page in original_market]]
                entry['sections']['archive']='\n\n'.join(archive_blocks)
                entry['section_pages']['archive']=[
                    page for block in archive_blocks
                    for page in split_blocks(block.splitlines(),limit=3200)]
                for section in ('period','ranges'):
                    entry['sections'][section]=panels[section]
                    entry['section_pages'][section]=(panels.get('range_pages') if section=='ranges' else None) or [panels[section]]
                    if not panels['fresh']:
                        prior=original_period if section=='period' else original_ranges
                        if prior:
                            fallback=('📊 <b>İLK V1 REFERANSI — GÜNCEL V3 DEĞİL</b>\n'+prior)
                            entry['sections'][section]+='\n\n'+fallback
                            entry['section_pages'][section].extend(
                                split_blocks(fallback.splitlines(),limit=3200))
                reference=selection.reference if panels['fresh'] else None
                matching=(bound_current_market_cards(context,selected,entry,now=int(time.time()))
                          if panels['fresh'] else [])
                entry.pop('research_market_snapshot',None)
                entry.pop('research_market_cards',None)
                entry['market_page_valid_until_utc']=[None]
                entry['quote_valid_until_utc']=None
                if (reference is not None and selected['candidate'].get('model')!=SCORE_FALLBACK
                        and context.get('model_digest')):
                    entry['nba_market_binding']=(dict(
                        league='NBA',fixture_id=context['fixture_id'],model_digest=context['model_digest'],
                        snapshot_sha256=selected['original_snapshot_sha256']),reference)
                if matching:
                    from hybrid_engine.market_direction_ui import order as market_order
                    ranked=market_order(matching)
                    market_pages,expiries=current_price_pages(ranked,panels['valid_until'])
                    entry['section_pages']['market']=market_pages
                    entry['sections']['market']='\n\n'.join(market_pages)
                    entry['market_page_valid_until_utc']=expiries
                    # Restore the concise direction on the score headline only
                    # for a FULL TOTAL card bound to this exact V3 model.
                    totals=[c for c in ranked if c['period']=='FULL' and c['market']=='TOTAL']
                    total=totals[0] if totals and len({c['line'] for c in totals})==1 else None
                    if totals and total is None:
                        headline+='\n\nPiyasa · Birden fazla maç toplamı baremi. Ayrıntılar Piyasa bölümünde.'
                    if total is not None:
                        try:
                            from hybrid_engine.market_direction_ui import direction as model_direction
                            direction = ('\n\n📈 <b>Piyasa gözlemi</b> · '+html.escape(total['bookmaker']['name'])+
                                         '\nBarem '+line_number(total['line'])+'   ·   '+tsi(total['available_at_utc'])+
                                         '\nModel yönü: '+model_direction(total))
                            if total['probability'] is not None:
                                direction += '   ·   Ham %'+number(100*total['probability'])
                            direction += ('\nNormal süre · Sözleşme hesabı Piyasa bölümünde.'
                                          if total.get('contract') else '\nNormal süre · Ödeme kapsamı doğrulanmadı.')
                            if len((headline+direction).encode('utf-16-le'))//2<=3500:
                                headline+=direction
                                entry['quote_valid_until_utc']=min(panels['valid_until'],total['valid_until_utc'])
                        except (KeyError,TypeError,ValueError):
                            pass
                    if ranked:
                        period_summary=current_period_market_summary(ranked)
                        if (len({c['period'] for c in ranked})>=3 and
                                len((headline+'\n\n'+period_summary).encode('utf-16-le'))//2<=3500):
                            headline+='\n\n'+period_summary
                            entry['quote_valid_until_utc']=min(panels['valid_until'],*(c['valid_until_utc'] for c in ranked))
                        entry['sections']['period']+='\n\n'+period_summary
                        entry['section_pages']['period'].append(period_summary)
                else:
                    entry['sections']['market']=missing_current_market_card(selected,entry,panels)
                    source_report=response.get('provider_source_html')
                    source_pages=split_blocks(source_report.splitlines(),limit=3000) if source_report else []
                    market_pages=[entry['sections']['market'],*source_pages]
                    entry['section_pages']['market']=market_pages
                    entry['sections']['market']='\n\n'.join(market_pages)
                    entry['market_page_valid_until_utc']=[None]*len(market_pages)
                if panels['fresh'] and secondary_pages:
                    entry['section_pages']['market'].extend(secondary_pages)
                    entry['sections']['market']='\n\n'.join(entry['section_pages']['market'])
                    entry['market_page_valid_until_utc'].extend([panels['valid_until']]*len(secondary_pages))
                if panels['fresh'] and not matching:
                    headline += ('\n\nPiyasa · Bu aday skor değerlendirmesinde kullanılıyor.'
                                 if selected['candidate'].get('model')==SCORE_FALLBACK else
                                 '\n\nPiyasa · Doğrulanmış maç toplamı baremi yok.')
                entry['summary']=headline
                entry['current_assessment_valid_until_utc']=panels['valid_until']
                entry['current_assessment_panels']=panels['fresh']
                # Persist the FINAL bound render, not the earlier first-model
                # page cached by the inner presenter. This is render-only data.
                try:
                    from hybrid_engine.telegram_premium_ui import cache_report
                    cache_report(state.get('premium_reports',{}),token,entry)
                except (OSError,ValueError,TypeError):
                    pass  # Telegram must still deliver its in-memory report.
                from hybrid_engine.telegram_premium_ui import keyboard as premium_keyboard
                result['reply_markup']=premium_keyboard(token,include_archive=True)
                parts=[headline]
            elif entry and context.get('league') in ('EUROLEAGUE','EUROCUP'):
                from hybrid_engine.elite_render import split_blocks
                panels=current_panels(context,selected,now=now)
                entry['assessment_reference']=selection.reference if panels['fresh'] else None
                if panels['fresh']:
                    q=selected['candidate']
                    names=[context.get(side,{}).get('official_name') for side in ('home','away')]
                    match=('🏀 <b>'+html.escape(' – '.join(names))+'</b>\n' if all(names) else '')
                    team_only=bool(q.get('metadata',{}).get('box_shortage'))
                    title=('AVRUPA GÜNCEL TAKIM TAHMİNİ' if team_only else 'AVRUPA GÜNCEL TEMPO / VERİMLİLİK ADAYI')
                    extra=(match+context['league']+' · '+tsi(context['fixture_start_utc'])+' · Normal süre\n\n'
                           +'🧪 <b>'+title+'</b>\n'
                           +html.escape(str(q.get('model','')))+'\n'
                           +f"Ev {q['home']:.2f} · Dep {q['away']:.2f} · Toplam {q['total']:.2f}\n"
                           +'Hesap: '+tsi(selected['prediction_generated_at_utc'])+'\n'
                           +('Box-score temposu · geçmiş yetersiz.\n' if team_only else '')
                           +'Oyuncu etkisi uygulanmadı · Kalibrasyon doğrulanmadı.\n'
                           +f"Güncel toplam P25–P75: {selected['intervals']['markets']['TOTAL']['p25']:.1f}–{selected['intervals']['markets']['TOTAL']['p75']:.1f}\n"
                           +f"Güncel toplam P05–P95: {selected['intervals']['markets']['TOTAL']['p05']:.1f}–{selected['intervals']['markets']['TOTAL']['p95']:.1f}")
                    old_summary=entry.get('summary','')
                    archive_blocks=['<b>İLK KAYITLI BAYES — ARŞİV</b>\n'+old_summary]
                    for section in ('period','ranges','market'):
                        prior=entry['sections'][section]
                        archive_blocks.append('<b>İLK KAYITLI BAYES — ARŞİV</b>\n'+prior)
                        if section=='market':
                            value='📈 Seçili maç değerlendirmesinin kaynak fiyatları Piyasa düğmesinde kontrol edilir.'
                            entry['section_pages'][section]=[value]
                            entry['sections'][section]=value
                            continue
                        value=panels[section].replace('V3 aday','Avrupa aday').replace('Model / Kaynak arşivindedir','İlk Tahmin — Arşiv düğmesindedir')
                        entry['section_pages'][section]=panels['range_pages'] if section=='ranges' else [value]
                        entry['sections'][section]=value
                    entry['sections']['archive']='\n\n'.join(archive_blocks)
                    entry['section_pages']['archive']=[page for block in archive_blocks
                        for page in split_blocks(block.splitlines(),limit=3200)]
                    from hybrid_engine.telegram_premium_ui import keyboard as premium_keyboard
                    result['reply_markup']=premium_keyboard(token,include_archive=True)
                    entry['current_assessment_panels']=True
                    entry['current_assessment_valid_until_utc']=panels['valid_until']
                    parts=[extra]
                    entry['summary']=extra
                else:
                    extra=('⚠️ <b>AVRUPA GÜNCEL ARAŞTIRMA ADAYI YAYIMLANMADI</b>\n'
                           'İlk kayıtlı Bayes tahmini korunuyor. NBA V3 bu ligin modeli değildir.\n\n')
                    cycle=state.get('research_cycle')
                    request=getattr(cycle,'request_fixture',None)
                    if callable(request):
                        try:request(context)
                        except (ValueError,KeyError,TypeError,RuntimeError):pass
                    if len((extra+parts[0]).encode('utf-16-le'))//2<=3500:
                        parts[0]=extra+parts[0];entry['summary']=parts[0]
                    else:parts.insert(0,extra)
                entry['sections']['audit']+='\n\n'+extra
                if panels['fresh']:
                    entry['sections']['audit']+='\n'+model_inputs(selected)
                if context.get('league')=='EUROLEAGUE':
                    owner=state.get('euroleague_forward_players')
                    if owner is not None:
                        from hybrid_engine.euroleague_candidate_display import render_candidates
                        try:
                            brief,details=await asyncio.wait_for(
                                asyncio.to_thread(render_candidates,owner,context,int(time.time())),timeout=4)
                        except (asyncio.TimeoutError,TimeoutError,ValueError,KeyError,TypeError,OSError,RuntimeError):
                            brief=details='EuroLeague araştırma arşivi bu okumada doğrulanamadı; aktif skor korunuyor.'
                        entry['sections']['audit']+='\n\n'+details
                        appended=parts[0]+'\n\n'+brief
                        if len(appended.encode('utf-16-le'))//2<=3500:
                            parts[0]=appended;entry['summary']=appended
                entry['section_pages']['audit']=split_blocks(entry['sections']['audit'].splitlines(),limit=3200)
                try:
                    from hybrid_engine.telegram_premium_ui import cache_report
                    cache_report(state.get('premium_reports',{}),token,entry)
                except (OSError,ValueError,TypeError):
                    pass
            elif len((prefix+parts[0]).encode('utf-16-le'))//2<=3500:
                parts[0]=prefix+parts[0]
            else:parts.insert(0,prefix)
            if panels and panels['fresh']:
                from core.team_identity import digest
                result['presented_model']=dict(role='CURRENT_ASSESSMENT',
                    version=selected['candidate'].get('model'),
                    projection_sha256=digest(selected),
                    generated_at_utc=selected['prediction_generated_at_utc'],valid_until_utc=panels['valid_until'],
                    score_inputs=selected.get('features',{}))
            result.pop('assessment_selection',None)
            result['html_parts']=parts;result['html']=parts[0]
            return result
    state['verified_analysis_service']=Display()
