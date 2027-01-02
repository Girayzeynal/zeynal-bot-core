"""Read-only production Telegram parity with the isolated bot's archive commands.

Never reads test credentials, executes research fits, mutates archives, or turns
82 candidate URLs into player injury claims. All views use the production
application's own verified ledger, if that ledger has the required schema.
"""
import math
import asyncio
import json
import logging
import os
import re
import sqlite3
import time
from datetime import datetime
from zoneinfo import ZoneInfo

from telegram.ext import CommandHandler

from hybrid_engine.predictions_command import render_predictions, split_plain
from hybrid_engine.unified_results_view import LEAGUES, render_all, render_performance

LOG = logging.getLogger(__name__)
SUPPORTED = frozenset(LEAGUES)
READ_SECONDS = 12


async def _send(update, value):
    message = update.effective_message
    if message is None:
        return
    for part in split_plain(str(value), limit=3200):
        await message.reply_text(part, parse_mode=None, disable_web_page_preview=True)


def _reader(context, *, accuracy=False):
    state = context.application.bot_data
    # accuracy=True prefers the installed accuracy reader; fallback only if none
    # was installed at all (never by truthiness). Other reads keep the pinned reader.
    reader = state.get("accuracy_reports") if accuracy else None
    if reader is None:
        reader = state.get("ledger_reports")
    if reader is None:
        raise ValueError("PRODUCTION_LEDGER_NOT_CONFIGURED")
    return reader


async def _read(context, league, fixture=None, *, accuracy=False):
    reader = _reader(context, accuracy=accuracy)
    result = await asyncio.wait_for(
        asyncio.to_thread(reader.read, league, fixture), timeout=READ_SECONDS)
    while isinstance(result, dict) and isinstance(result.get("report"), dict):
        result = result["report"]
    if not isinstance(result, dict) or result.get("status") != "VERIFIED_LIVE_REPORT":
        raise ValueError("PRODUCTION_VERIFIED_LIVE_REPORT_UNAVAILABLE")
    return result


async def _all(context, *, accuracy=False):
    result = {}
    for league in LEAGUES:
        result[league] = await _read(context, league, accuracy=accuracy)
    return result


async def features_command(update, context):
    state = context.application.bot_data
    from hybrid_engine.runtime_identity import describe
    info = describe(state)
    from hybrid_engine.official_all_82_club_batch import load_all_82
    candidates = len(load_all_82())
    value = ("ZEYNAL | ÜRETİM İŞLEVLERİ\n"
             "Analiz: " + ("YÜKLÜ" if state.get("verified_analysis_service") else "YAPILANDIRILMADI") +
             "\nArşiv okuma: " + ("YÜKLÜ; içerik henüz doğrulanmadı" if state.get("ledger_reports") else "YAPILANDIRILMADI") +
             "\nKomutlar: /nba /analyze /predictions /models /results all /accuracy all /compare /sources /sourceplayers /test runtime" +
             "\nResmî kulüp kaynak ADAYLARI: " + str(candidates) +
             "\nOyuncu kimliği / sakatlık / dakika / model etkisi: ayrı maç-öncesi doğrulama gerekli." +
             "\nKaynak adayları ve SHADOW rotasyon modeli canlı skorun girdisi değildir." +
             "\nYayın SHA: " + str(info.get("reported_release_sha") or "BİLİNMİYOR") +
             "\nGerçek Telegram teslimatı bu komutla kanıtlanmaz.")
    await _send(update, value)


async def sources_command(update, context):
    from hybrid_engine.official_all_82_club_batch import load_all_82
    candidates = load_all_82()
    await _send(update,
        "ZEYNAL | RESMÎ KULÜP ADRES DİZİNİ\n"
        "NBA / EuroLeague / EuroCup: " + str(len(candidates)) +
        " aday kulüp kaydı. Site/haber adresi kaydı erişim, güncel sakatlık, "
        "kesin ilk beş, oyuncu kimliği veya sayısal model etkisi kanıtı DEĞİLDİR.\n"
        "Resmî maç-öncesi kaynak doğrulanamadıysa skor değiştirilmez.")


async def models_command(update, context):
    args = context.args or []
    if len(args) != 2 or args[0].upper() not in SUPPORTED or not args[1] or any(c.isspace() for c in args[1]):
        await _send(update, "Kullanım: /models NBA|EUROLEAGUE|EUROCUP MAÇ_KİMLİĞİ")
        return
    try:
        from hybrid_engine.integrated_features import models
        value = await asyncio.wait_for(
            asyncio.to_thread(models, context.application.bot_data, args[0].upper(), args[1]),
            timeout=READ_SECONDS)
    except (ValueError, TypeError, KeyError, OSError, sqlite3.Error, asyncio.TimeoutError, RuntimeError):
        value = "Kayıtlı, doğrulanmış ayrı model çıktısı okunamadı. Yeni tahmin üretilmedi."
    await _send(update, value)


async def predictions_command(update, context):
    args = context.args or []
    if len(args) > 2 or (args and args[0].upper() not in SUPPORTED):
        await _send(update, "Kullanım: /predictions NBA|EUROLEAGUE|EUROCUP [sayfa]")
        return
    league = args[0].upper() if args else "NBA"
    if len(args) == 2 and (not args[1].isascii() or not args[1].isdigit() or len(args[1]) > 4 or not 1 <= int(args[1]) <= 1000):
        await _send(update, "Sayfa geçersiz. Kullanım: /predictions LİG [sayfa]")
        return
    page = int(args[1]) if len(args) == 2 else 1
    try:
        # Same runtime reader as /accuracy and /results: the pinned reader's 512 KB limit
        # (seven 534-578 KB NBA records, #261) and its lack of the explicit exclusion list
        # (37 Europe records, #266) refuse every league.
        report = await _read(context, league, accuracy=True)
        parts = await asyncio.to_thread(render_predictions, report, page, league)
        value = "\n".join(parts)
    except (ValueError, TypeError, KeyError, OSError, sqlite3.Error, asyncio.TimeoutError, RuntimeError):
        value = "Doğrulanmış üretim tahmin arşivi okunamadı. Kayıt uydurulmadı veya değiştirilmedi."
    await _send(update, value)


async def results_command(update, context):
    if [v.lower() for v in (context.args or [])] != ["all"]:
        await _send(update, "Kullanım: /results all")
        return
    try:
        # Same runtime reader as /accuracy (1 MB per record, pinned validation, explicit
        # exclusions shown as KISMİ): the pinned reader's 512 KB limit refuses the whole
        # three-league view because of seven 534-578 KB NBA records (#261).
        reports = await _all(context, accuracy=True)
        value = await asyncio.to_thread(render_all, reports, now=int(time.time()), detail=True, source_label="Doğrulanmış üretim arşivi")
    except (ValueError, TypeError, KeyError, OSError, sqlite3.Error, asyncio.TimeoutError, RuntimeError):
        value = "Üç ligde doğrulanmış üretim FINAL arşivi tam okunamadı; sonuç veya performans uydurulmadı."
    await _send(update, value)


async def accuracy_command(update, context):
    """Route /accuracy all; preserve existing /accuracy <league> handler."""
    args = context.args or []
    if [v.lower() for v in args] == ["all"]:
        pass
    elif len(args) <= 1 and (not args or args[0].upper() in SUPPORTED):
        from hybrid_engine.ledger_report_diagnostics import accuracy_command as diagnostic_accuracy
        league = args[0].upper() if args else None
        await diagnostic_accuracy(update, context, league)
        return
    else:
        from ledger_reports import accuracy_command as legacy_accuracy
        await legacy_accuracy(update, context)
        return
    try:
        reports = await _all(context, accuracy=True)
        value = await asyncio.to_thread(render_performance, reports)
    except (ValueError, TypeError, KeyError, OSError, sqlite3.Error, asyncio.TimeoutError, RuntimeError):
        value = "Üç ligde doğrulanmış üretim performans arşivi okunamadı; güven veya başarı yüzdesi uydurulmadı."
    await _send(update, value)



async def injurynews_command(update, context):
    """On-demand exact-team news receipt; no fixture or player admission."""
    args=context.args or []
    if (len(args)<5 or len(args)>18 or args[0].upper() not in
            ("EUROLEAGUE","EUROCUP") or
        sum(x.lower()=="vs" for x in args)!=1):
        await _send(update,"Kullanım: /injurynews EUROLEAGUE|EUROCUP Ev Sahibi vs Deplasman")
        return
    boundary=next(i for i,v in enumerate(args) if v.lower()=="vs")
    home=" ".join(args[1:boundary])
    away=" ".join(args[boundary+1:])
    if not (2<=len(home)<=100 and 2<=len(away)<=100 and home!=away):
        await _send(update,"Tam ve birbirinden farklı takım adları gereklidir.")
        return
    from hybrid_engine.europe_injury_public_sources import (
        review_current_team_news,render)
    state=context.application.bot_data
    now=int(time.time())
    key=(args[0].upper(),home,away)
    cache=state.setdefault("_injurynews_cache",{})
    previous=cache.get(key)
    if previous and now<previous["valid_until_utc"]:
        report=previous["report"]
    else:
        try:
            report=await asyncio.wait_for(asyncio.to_thread(
                review_current_team_news,args[0].upper(),home,away),
                timeout=16)
        except (ValueError,KeyError,TypeError,OSError,RuntimeError,asyncio.TimeoutError):
            await _send(update,"Resmî/haber kaynakları şu anda doğrulanamadı; eski kadro veya tahmin değiştirilmedi.")
            return
        if len(cache)>=16:cache.clear()
        cache[key]=dict(valid_until_utc=now+600,report=report)
    heading=("ZEYNAL | GÜNCEL KULÜP HABER KONTROLÜ\n"+
             args[0].upper()+" | "+home+" vs "+away+"\n"+
             "Kaynak kulüp eşleşmeleri: "+str(len(report.get("official_club_matches",[])))+
             " / 2\n"+
             "Bu sorgu maç fikstürü ya da resmî 12 kişilik kadro doğrulaması değildir.\n")
    await _send(update,heading+"\n"+render(report))


async def runtime_command(update, context):
    if [v.lower() for v in (context.args or [])] != ["runtime"]:
        await _send(update, "Kullanım: /test runtime")
        return
    from hybrid_engine.runtime_identity import describe
    report = describe(context.application.bot_data)
    await _send(update, json.dumps(report, ensure_ascii=False, indent=2))



def _tsi(epoch):
    if type(epoch) is not int or epoch <= 0:
        return "VERİ YOK"
    return datetime.fromtimestamp(epoch, ZoneInfo("Europe/Istanbul")).strftime("%d.%m.%Y %H:%M:%S TSİ")


def render_history(report, limit=10):
    """Render committed first forecasts only; the backing reader is query-only."""
    if report.get("status") != "VERIFIED_LIVE_REPORT" or report.get("query_read_only") is not True:
        return "Doğrulanmış salt-okunur tahmin arşivi kullanılamıyor."
    rows = sorted(report.get("forecasts") or [], key=lambda row: (row.get("created_utc") or 0, row.get("fixture_id") or ""), reverse=True)
    if not rows:
        return "Mühürlü ilk tahmin kaydı bulunamadı."
    lines = ["ZEYNAL | MÜHÜRLÜ İLK TAHMİN GEÇMİŞİ"]
    for row in rows[:limit]:
        score = row.get("prediction") or []
        score_text = (f"{score[0]:.2f}–{score[1]:.2f}" if len(score) == 2 else "VERİ YOK")
        final = row.get("actual")
        final_text = f"{final[0]}–{final[1]}" if isinstance(final, list) and len(final) == 2 else "FINAL BEKLENİYOR / DOĞRULANMADI"
        lines.append(
            f"{_tsi(row.get('created_utc'))} | {row.get('home','?')} – {row.get('away','?')} | "
            f"İlk tahmin {score_text} | Final {final_text} | SHA-256 {row.get('snapshot_sha256','VERİ YOK')}"
        )
    lines.append("Salt-okunur arşiv görünümü · İlk tahmin kayıtları değiştirilmedi.")
    return "\n".join(lines)


def parse_result_args(args):
    raw = " ".join(args or []).strip()
    match = re.fullmatch(r"NBA\s+(\d{4}-\d{2}-\d{2})\s+(.+?)\s+vs\s+(.+)", raw, re.IGNORECASE)
    if not match:
        raise ValueError("Kullanım: /result NBA YYYY-MM-DD Ev Sahibi vs Deplasman")
    day, home, away = match.groups()
    datetime.strptime(day, "%Y-%m-%d")
    if not home.strip() or not away.strip() or home.strip().casefold() == away.strip().casefold():
        raise ValueError("Ev sahibi ve deplasman takımları farklı olmalıdır.")
    return day, home.strip(), away.strip()


def _quarter_sides(predicted):
    """Predicted quarters as (home, away) lists of exactly four numbers each.

    The runtime reader returns the validated 4 x 2 matrix [[home, away], ...] (the shape
    live_metrics uses); the pinned reader returned the stored {home: [4], away: [4]}.
    None means no quarter forecast (no quarter lines). Anything else - other keys, other
    lengths, an empty list, non-finite, negative or non-numeric values - is refused,
    never padded, truncated or guessed.
    """
    if predicted is None:
        return [], []
    if isinstance(predicted, dict):
        if set(predicted) != {"home", "away"}:
            raise ValueError("RESULT_QUARTER_SHAPE_INVALID")
        home, away = predicted["home"], predicted["away"]
    elif isinstance(predicted, (list, tuple)) and len(predicted) == 4 and all(
            isinstance(row, (list, tuple)) and len(row) == 2 for row in predicted):
        home, away = [row[0] for row in predicted], [row[1] for row in predicted]
    else:
        raise ValueError("RESULT_QUARTER_SHAPE_INVALID")
    for side in (home, away):
        if not isinstance(side, (list, tuple)) or len(side) != 4 or any(
                type(v) not in (int, float) or not math.isfinite(v) or v < 0 for v in side):
            raise ValueError("RESULT_QUARTER_SHAPE_INVALID")
    return list(home), list(away)


def render_result(rows, day, home, away, *, fit_count=None, audit_count=None):
    """Render one immutable earliest forecast and its independently verified result."""
    from core.league_identity import normalize_name
    matches = [r for r in rows if
        datetime.fromtimestamp(r["fixture_start_utc"], ZoneInfo("Europe/Istanbul")).strftime("%Y-%m-%d") == day
        and normalize_name(r.get("home", "")) == normalize_name(home)
        and normalize_name(r.get("away", "")) == normalize_name(away)]
    if not matches:
        return "Bu tarih ve eşleşme için doğrulanmış mühürlü ilk tahmin bulunamadı."
    matches.sort(key=lambda r: (r.get("created_utc") or 0, r.get("prediction_generated_at_utc") or 0))
    first = matches[0]
    if len(matches) > 1 and (matches[0].get("created_utc"), matches[0].get("snapshot_sha256")) == (matches[1].get("created_utc"), matches[1].get("snapshot_sha256")):
        return "Birden fazla eşdeğer arşiv kaydı bulundu; ilk tahmin güvenle tekilleştirilemedi."
    prediction = first.get("prediction") or []
    lines = ["ZEYNAL | İLK TAHMİN vs. GERÇEK MAÇ SONUCU",
        f"NBA | {first.get('home','?')} – {first.get('away','?')}",
        f"Üretim: {_tsi(first.get('prediction_generated_at_utc'))}",
        f"İlk arşiv: {_tsi(first.get('created_utc'))}",
        f"İlk tahmin: {prediction[0]:.2f} – {prediction[1]:.2f}" if len(prediction) == 2 else "İlk tahmin: VERİ YOK",
        f"SHA-256: {first.get('snapshot_sha256','VERİ YOK')}"]
    actual = first.get("actual")
    if not isinstance(actual, list) or len(actual) != 2:
        lines.append("Gerçek final: BEKLENİYOR / DOĞRULANMIŞ SONUÇ YOK")
    elif len(prediction) == 2:
        ph, pa = map(float, prediction); ah, aa = map(float, actual)
        lines.extend([f"Doğrulanmış final: {ah:.0f} – {aa:.0f}",
            f"Takım hatası (tahmin − gerçek): Ev {ph-ah:+.2f} | Dep {pa-aa:+.2f}",
            f"Toplam hata: {ph+pa-ah-aa:+.2f} | Marj hatası: {(ph-pa)-(ah-aa):+.2f}"])
        periods = first.get("actual_periods") or {}
        qh, qa = _quarter_sides(first.get("predicted_quarters"))
        rh, ra = periods.get("home") or [], periods.get("away") or []
        for i in range(min(4, len(qh), len(qa), len(rh), len(ra))):
            lines.append(f"{i+1}Q · Tahmin {float(qh[i]):.2f}–{float(qa[i]):.2f} | Gerçek {rh[i]}–{ra[i]}")
    fit = str(fit_count) if type(fit_count) is int and fit_count >= 0 else "VERİ YOK"
    audit = str(audit_count) if type(audit_count) is int and audit_count >= 0 else "VERİ YOK"
    lines.append(f"Kalibrasyon havuzu: {fit} / 100 fit + {audit} / 100 audit")
    lines.append("İlk tahmin ve SHA-256 mührü salt-okunur gösterildi; arşiv kaydı değiştirilmedi.")
    return "\n".join(lines)


def _reasons(report):
    """Rejection codes as counted by the history reader, e.g. ' (REPORT_PAYLOAD_LIMIT 3)'."""
    reasons = report.get("rejected_reasons")
    if not isinstance(reasons, dict) or not reasons:
        return " (neden kaydedilmedi)"
    return " (" + ", ".join(f"{code} {count}" for code, count in sorted(reasons.items())) + ")"


async def _read_history(context, league="NBA"):
    """Read per-fixture verified history without changing aggregate report semantics."""
    # Same runtime reader as /accuracy, /results and /predictions: with the pinned 512 KB
    # limit a match holding one of the seven 534-578 KB NBA records (#261) was hidden and
    # counted as failing seal/proof verification, which it does not.
    reader=_reader(context, accuracy=True)
    read_history=getattr(reader,"read_history",None)
    if not callable(read_history):
        from hybrid_engine.history_reports import read_history as isolated_history_read
        read_history=isolated_history_read
        args=(reader,league)
    else:
        args=(league,)
    result=await asyncio.wait_for(asyncio.to_thread(read_history,*args),timeout=READ_SECONDS)
    if not isinstance(result,dict) or result.get("status")!="VERIFIED_LIVE_REPORT" or result.get("query_read_only") is not True:
        raise ValueError("PRODUCTION_VERIFIED_HISTORY_UNAVAILABLE")
    return result


async def history_command(update, context):
    try:
        report = await _read_history(context, "NBA")
        value = await asyncio.to_thread(render_history, report)
        if report.get("rejected_fixture_groups"):
            value += "\nUyarı: " + str(report["rejected_fixture_groups"]) + " maç grubu doğrulamadan geçmedi" + _reasons(report) + "; bu kayıtlar gösterilmedi."
    except (ValueError, TypeError, KeyError, OSError, sqlite3.Error, asyncio.TimeoutError, RuntimeError):
        value = "Mühürlü tahmin arşivi doğrulanamadı; kayıtlar değiştirilmedi."
    await _send(update, value)


async def result_command(update, context):
    try:
        day, home, away = parse_result_args(context.args)
        report = await _read_history(context, "NBA")
        value = await asyncio.to_thread(render_result, report.get("forecasts") or [], day, home, away)
        if report.get("rejected_fixture_groups"):
            value += "\nArşiv uyarısı: " + str(report["rejected_fixture_groups"]) + " maç grubu doğrulamadan geçmedi" + _reasons(report) + "; bu kayıtlar karşılaştırmaya alınmadı."
    except (ValueError, TypeError, KeyError, OSError, sqlite3.Error, asyncio.TimeoutError, RuntimeError):
        value = "Sonuç sorgusu geçersiz veya arşiv doğrulanamadı; tahmin karşılaştırması üretilmedi."
    await _send(update, value)


async def help_command(update, context):
    await _send(update,
        "ZEYNAL BOT CORE | AKTİF KOMUTLAR\n"
        "/start — bot durumu ve başlangıç bilgisi\n"
        "/help — komut ve kullanım listesi\n"
        "/nba [YYYY-MM-DD] — Türkiye tarihine göre NBA fikstürü\n"
        "/analyze NBA YYYY-MM-DD Ev Sahibi vs Deplasman — maç analizi\n"
        "/history — mühürlü ilk tahmin geçmişi (salt-okunur)\n"
        "/result NBA YYYY-MM-DD Ev Sahibi vs Deplasman — ilk tahmin / doğrulanmış final\n"
        "/predictions NBA|EUROLEAGUE|EUROCUP [sayfa] — arşiv tahminleri\n"
        "/results all — üç lig doğrulanmış sonuç raporu\n"
        "/accuracy all|NBA|EUROLEAGUE|EUROCUP — performans raporu\n"
        "/piyasa_karnesi [NBA|EUROLEAGUE|EUROCUP] — tahminler mi piyasa çizgisi mi sonuca daha yakın (salt okunur; yalnızca yetkili kullanıcı)\n"
        "/guc_karnesi [NBA|EUROLEAGUE|EUROCUP] — güç modeli, mühürlü model ve piyasa aynı maçlarda (salt okunur; yalnızca yetkili kullanıcı)\n"
        "/otomatik_karne — botun kendiliğinden kaydettiği NBA, EuroLeague ve EuroCup maçları, son çizgi ve isabet (salt okunur; yalnızca yetkili kullanıcı)\n"
        "/compare NBA [maç_kimliği] — kayıtlı model karşılaştırması\n"
        "/models LİG MAÇ_KİMLİĞİ — kayıtlı model ayrıntısı\n"
        "/sources — resmî kulüp kaynak dizini\n"
        "/sourceplayers — resmî Avrupa sezon kadro kimlik kaynağı (oyuncu etkisi değildir)\n"
        "/eslesme EUROLEAGUE|EUROCUP — İddaa takım adlarının resmî kulüplere eşleşme raporu (salt okunur)\n"
        "/sonuclari_guncelle NBA|EUROLEAGUE|EUROCUP — biten maçların doğrulanmış resmî final skorlarını arşive ekler (yalnızca yetkili kullanıcı; tahminleri değiştirmez)\n"
        "/arsiv_envanteri NBA|EUROLEAGUE|EUROCUP [tam] — arşivdeki her tahminin rapora girip girmediği ve nedeni; tam: boş kaynaklı kayıtların tam kimlikleri; EUROLEAGUE|EUROCUP dogrula: hariç tutulan kayıtların resmî kaynakla karşılaştırılması (salt okunur; yalnızca yetkili kullanıcı)\n"
        "/injurynews EUROLEAGUE|EUROCUP Ev Sahibi vs Deplasman — haber kontrolü\n"
        "/features — üretim işlevleri\n"
        "/test runtime — çalışma zamanı tanısı\n"
        "Sonuç ve tahmin komutları yeni tahmin üretmez; doğrulanmış arşivi okur.")



def install(app):
    """Attach production-safe commands only, without changing existing /analyze."""
    # The isolated UserLAnd bot imports main.build_app then installs its own
    # audited group -50 handlers. Never register duplicate production commands.
    test_token = os.getenv("ZEYNAL_TEST_BOT_TOKEN")
    active_token = os.getenv("TELEGRAM_BOT_TOKEN", "")
    if ((test_token and active_token == test_token) or
            "SYNTHETIC" in active_token.upper()):
        return
    from hybrid_engine.europe_native_roster_source import command_handler as player_source_handler
    app.add_handler(player_source_handler())
    from hybrid_engine.iddaa_name_coverage import command_handler as iddaa_coverage_handler
    app.add_handler(iddaa_coverage_handler())
    from hybrid_engine.manual_result_settlement import command_handler as result_settlement_handler
    app.add_handler(result_settlement_handler())
    from hybrid_engine.archive_inventory import command_handler as archive_inventory_handler
    app.add_handler(archive_inventory_handler())
    from hybrid_engine.core_guard_command import command_handler as core_guard_handler
    app.add_handler(core_guard_handler())
    from hybrid_engine.simulation_replay_command import command_handler as simulation_replay_handler
    app.add_handler(simulation_replay_handler())
    from hybrid_engine.analysis_timing_command import command_handler as analysis_timing_handler
    app.add_handler(analysis_timing_handler())
    from hybrid_engine.faz4_reader import command_handler as faz4_handler
    app.add_handler(faz4_handler())
    from hybrid_engine.official_report_probe import command_handler as official_report_probe_handler
    app.add_handler(official_report_probe_handler())
    from hybrid_engine.market_scorecard import command_handler as market_scorecard_handler
    app.add_handler(market_scorecard_handler())
    from hybrid_engine.strength_scorecard import command_handler as strength_scorecard_handler
    app.add_handler(strength_scorecard_handler())
    from hybrid_engine.auto_scorecard import command_handler as auto_scorecard_handler
    app.add_handler(auto_scorecard_handler())
    app.add_handler(CommandHandler("help", help_command))
    app.add_handler(CommandHandler("history", history_command))
    app.add_handler(CommandHandler("result", result_command))
    app.add_handler(CommandHandler("features", features_command))
    app.add_handler(CommandHandler("models", models_command))
    app.add_handler(CommandHandler("predictions", predictions_command))
    app.add_handler(CommandHandler("results", results_command))
    app.add_handler(CommandHandler("sources", sources_command))
    app.add_handler(CommandHandler("injurynews", injurynews_command))
    app.add_handler(CommandHandler("test", runtime_command))
