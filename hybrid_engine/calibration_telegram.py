"""Telegram-only detailed read-only calibration diagnostics.

Separate from the predictor's hashed implementation: rendering and reporting
changes must not reset its calibration cohort.
"""
import asyncio
from pathlib import Path
import time

from hybrid_engine.first_forecast_walkforward import review as census
from hybrid_engine.production_calibration import refresh,render,LEAGUES,first_rows
from hybrid_engine.runtime_reports import RuntimeLedgerReports
from hybrid_engine.time_policy import PREMATCH_MINIMUM_LEAD_SECONDS as LEAD


def number(value, signed=False):
    if value is None:return '—'
    return format(value,'+.2f' if signed else '.2f').replace('.',',')


def detailed_lines(report, now):
    first=census(report,asof_utc=now)
    lines=[f"İlk tahmin {first['first_forecasts']} | Sonuç {first['matched_verified_finals']} | Bekleyen {first['pending']}",
           f"Üretim saati eksik: {first['first_forecasts_missing_generation_utc']}"]
    for group in first['league_season_descriptives']:
        m=group['metrics'];c=group['components'];full=c['full_game']
        lines.extend([f"{group['league']} {group['season']} | n={m['n']}",
            f"Toplam MAE/RMSE: {number(m['total_mae'])}/{number(m['total_rmse'])} | Bias {number(m['signed_total_bias'],True)}",
            f"Ev/Dep MAE: {number(full['home']['mae'])}/{number(full['away']['mae'])} | Fark MAE {number(full['model_margin']['mae'])}",
            f"Çeyrek kapsamı: {c['fixtures_with_verified_quarter_projections']}/{m['n']}",
            "Periyot | n | MAE | RMSE | Bias (tahmin−gerçek)"])
        for key,fields in c['periods'].items():
            x=fields['total']
            lines.append(f"{key} | {x['n']} | {number(x['mae'])} | {number(x['rmse'])} | {number(x['bias'],True)}")
    lines.append("Kronolojik skor düzeltmesi — ayrı stratejiler")
    for g in first['walk_forward_shadow']:
        a,b=g['original'],g['exploratory_shadow'];p=g['paired_shadow_diagnostics']
        lines.extend([f"{g['model_version']} | ilk {g['descriptive_all_first_forecasts']['n']} | önceki etiketli {g['predictions_with_prior']} | ayrı fit {g['exact_fit_versions']}",
            f"Üretim saati olan eş maçlar {p['n']} | MAE {number(a['total_mae'])} → {number(b['total_mae'])}",
            f"İyileşen {p['improved']} | Kötüleşen {p['worsened']} | Eşit {p['unchanged']} | Fark {number(p['average_delta'],True)}",
            f"Üretim saati eksik hedef {g['excluded_shadow_targets_missing_generation']}"])
    settled=[r for r in report['forecasts'] if r.get('actual') is not None
             and type(r.get('label_available_utc')) is int and r['label_available_utc']<=now]
    admitted=first_rows(report['forecasts'],now)
    late=sum(type(r.get('first_archived_at_utc')) is int and type(r.get('fixture_start_utc')) is int
             and 0<r['fixture_start_utc']-r['first_archived_at_utc']<=LEAD for r in settled)
    missing=sum(type(r.get('prediction_generated_at_utc')) is not int for r in settled)
    lines.append(f"P3 kohort kabulü {len(admitted)} | son 5 dk arşiv {late} | üretim saati eksik {missing} (ham kayıt sayıları, örtüşebilir)")
    lines.append("Deneysel düzeltme; eski arşivden yeni modele katsayı aktarılmadı.")
    return lines


def history_lines(reader, archives):
    now=int(time.time())
    seen=set()
    if getattr(reader,'path',None) is not None:seen.add(Path(reader.path).resolve())
    lines=[]
    for index,path in enumerate(archives,1):
        p=Path(path)
        if not p.is_absolute() or p.resolve()!=p or p in seen:continue
        seen.add(p)
        lines.extend(["",f"ZEYNAL | GEÇMİŞ ARŞİV {index} | AYRINTILI HATA DENETİMİ"])
        if not p.is_file():
            lines.append("Arşiv bulunamadı.");continue
        for league in LEAGUES:
            try:
                report=RuntimeLedgerReports(p).read(league,summarize=False)
                if report.get('status')!='VERIFIED_LIVE_REPORT':
                    lines.append(f"{league}: doğrulanmış arşiv yok.");continue
                if not report['forecasts']:continue
                lines.extend(detailed_lines(report,now))
            except (ValueError,KeyError,TypeError,OSError,RuntimeError,OverflowError) as exc:
                lines.append(f"{league}: denetim okunamadı ({type(exc).__name__})")
    return lines


async def command(update,context):
    from hybrid_engine.elite_render import split_blocks
    state=context.application.bot_data
    result=await refresh(state)
    lines=render(result).splitlines()
    lines.extend(["","ZEYNAL | OTOMATİK ADAPTİF HATA HAFIZASI",
        "Skor konumu ve periyot düzeltmesi; olasılık kalibrasyonu değildir."])
    if result.get('adaptive_memory_unavailable'):
        lines.append("Hata hafızası okunamadı; düzeltme doğrulanmadı.")
    for item in result.get('adaptive_memory',[]):
        lines.extend([f"{item['league']} {item['season']} | {item['status']}",
            f"Uygun yerel {item['n']} | aynı SHA {item['exact_digest_n']} | uyumlu önceki {item['compatible_predecessor_n']} | donör {item['donor_n']}",
            f"Aday eşleşme {item['candidate_pairs']} | bağımsız seçim eşleşmesi {item['paired']} | çelişki {item['conflicting_fixtures']}",
            f"Aday {item['selected_policy']} | kabul {item['correction_mode']} | Kanıt {item['evidence_sha256'][:12]}"])
        if item['baseline'] and item['candidate']:
            lines.append(f"Eş maç toplam MAE {number(item['baseline']['total']['mae'])} → {number(item['candidate']['total']['mae'])}")
        if item['error_memory']:
            lines.append(f"Hafıza toplam bias {number(item['error_memory']['total']['bias'],True)} | periyot MAE {number(item['error_memory']['period_total']['mae'])}")
        lines.append("Düzeltme yeni tahminde yeniden hesaplanır; eski kayıt değiştirilmez.")
    lines.extend(['','ZEYNAL | AVRUPA OYUNCU ADAYI — GERÇEK SONUÇ DENETİMİ'])
    reviews=result.get('europe_player_review',[])
    if not reviews:lines.append('Henüz eşleşmiş sonuçlu aday yok veya arşiv okunamadı.')
    for item in reviews:
        b,s=item['baseline'],item['candidate']
        lines.append(f"{item['league']} {item['season']} | n={item['n']} | SHA {item['model_digest'][:12]}")
        for key,label in [('team','Takım'),('total','Toplam'),('quarter','Çeyrek toplamı')]:
            lines.append(f"{label} MAE/RMSE: {number(b[key]['mae'])}/{number(b[key]['rmse'])} → {number(s[key]['mae'])}/{number(s[key]['rmse'])}")
        lines.append('Eş maçlar, dondurulmuş aday; otomatik terfi yok.')
    archives=state.get('calibration_archives',())
    if archives:
        extra=await asyncio.to_thread(history_lines,state.get('ledger_reports'),archives)
        lines.extend(extra)
    for part in split_blocks(lines,limit=3200):
        await update.effective_message.reply_text(part,disable_web_page_preview=True)
