from __future__ import annotations

import os
import html
import logging
import asyncio
import copy
import time
from datetime import datetime, timezone
from typing import Any, Dict, Tuple

from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes

from nba_command import nba_command
from telegram_preflight import render_identity_preflight, render_service_preflight
from verified_analysis import production_service
from ledger_reports import accuracy_command, compare_command, production_reports
from telegram_delivery import reply_analysis
from analysis_failure_diagnostics import begin_analysis_diagnostics, finish_analysis_diagnostics, wrap_transport, render_failure, diagnostic_label
from hybrid_engine.auto_analysis import user_analysis
from hybrid_engine.error_reporting import ErrorThrottle, record_outcome, report_delivery_failure, seal_result


from aiohttp import web

# ============================
# LOGGING
# ============================
logging.basicConfig(
    format="%(asctime)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger("zeynal-core")

# HTTPX logs can contain the Telegram bot token in request URLs.
# Disable third-party request logging before the first Telegram request.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

# ============================
# ENV
# ============================
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")

PORT = int(os.getenv("PORT", "8080"))

if not TELEGRAM_BOT_TOKEN:
    raise RuntimeError("TELEGRAM_BOT_TOKEN missing")

# ============================
# HELPERS
# ============================
def parse_analyze(text: str) -> Tuple[str, str, str, str]:
    """
    /analyze NBA 2026-01-19 Atlanta Hawks vs Milwaukee Bucks
    """
    parts = text.split()
    if len(parts) < 6:
        raise ValueError("Eksik parametre")

    league = parts[1]
    date_str = parts[2]
    rest = parts[3:]

    lower = [p.lower() for p in rest]
    if "vs" not in lower:
        raise ValueError("'vs' bulunamadi")

    i = lower.index("vs")
    # Strip accidental wrapping/pasted quotes, not punctuation inside team names.
    home = " ".join(rest[:i]).strip().strip().strip(chr(34) + chr(39) + "“”‘’").strip()
    away = " ".join(rest[i + 1 :]).strip().strip().strip(chr(34) + chr(39) + "“”‘’").strip()
    if not home or not away:
        raise ValueError("Ev sahibi ve deplasman takımı zorunludur")
    try:
        datetime.strptime(date_str, "%Y-%m-%d")
    except ValueError as exc:
        raise ValueError("Tarih YYYY-MM-DD biçiminde ve geçerli olmalıdır") from exc
    if home.casefold() == away.casefold():
        raise ValueError("Ev sahibi ve deplasman takımları farklı olmalıdır")
    return league, date_str, home, away

# ============================
# TELEGRAM COMMANDS
# ============================
async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_message:
        await update.effective_message.reply_text(
            "Zeynal Bot Core aktif. NBA fikstürü: /nba veya /nba YYYY-MM-DD\nAnaliz biçimi:\n"
            "/analyze NBA YYYY-MM-DD Ev Sahibi vs Deplasman\n"
            "/analyze EUROLEAGUE YYYY-MM-DD Ev Sahibi vs Deplasman\n"
            "/analyze EUROCUP YYYY-MM-DD Ev Sahibi vs Deplasman\n\n"
            "Kayıtlı tahminler: /predictions NBA|EUROLEAGUE|EUROCUP\n"
            "Gerçekleşen sonuçlar: /results all\n"
            "Ölçülen isabet: /accuracy NBA|EUROLEAGUE|EUROCUP\n"
            "Tüm komutlar: /help\n\n"
            "Yeterli doğrulanabilir takım verisi yoksa tahmin üretilmez."
        )

# ============================
# ANALYZE COMMAND
# ============================
async def analyze_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    # Per-process counters (matrix 1.2): one outcome per request, recorded after the handler
    # finished; counting never changes or blocks the reply.
    track = {}
    started = time.monotonic()
    try:
        with user_analysis():            # the automatic notebook sends no request meanwhile
            await _analyze(update, context, track)
    finally:
        try:
            from hybrid_engine.runtime_counters import install as runtime_counters
            bot_data = context.application.bot_data
            runtime_counters(bot_data).record_request(track, total_seconds=time.monotonic() - started)
        except Exception as exc:
            logger.warning('Runtime counter not recorded: %s', type(exc).__name__)


async def _analyze(update, context, track):
    text = update.message.text or ""

    try:
        league, date_str, home, away = parse_analyze(text)
    except Exception as e:
        track['outcome'] = 'PARAMETER_ERROR'
        await update.message.reply_text(
            f"Parametre hatasi: {html.escape(str(e))}",
            disable_web_page_preview=True,
        )
        return
    track['league'] = league

    # Historical requests require point-in-time snapshots. Current baselines
    # would leak post-game information into a retrospective prediction.
    # Explicit research-only opt-in. Never silently promote a research forecast.
    # No prepared artifact => startup rejects the opt-in instead of falling back.
    hybrid_service=context.application.bot_data.get('hybrid_nba_service')
    if hybrid_service is not None and league.upper()=='NBA':
        track['outcome'] = 'RESEARCH_ONLY'
        try:
            report=await hybrid_service.analyze(league,date_str,home,away)
        except Exception as exc:
            logger.error('Hybrid research analysis failed: %s',type(exc).__name__)
            await update.message.reply_text('Hibrit araştırma analizi kullanılamıyor; FAZ13 sonucu üretilmedi.')
            return
        # Research snapshots use a separate ledger schema. Do not pass them
        # through production delivery timeline/receipt SQL.
        research_banner='ARAŞTIRMA MODU — ÜRETİM TAHMİNİ DEĞİL — KALİBRE EDİLMEDİ'
        parts=list(report.get('html_parts') or [report['html']])
        parts[0]=research_banner+'\n'+parts[0]
        # Validate the entire response before sending any part; avoid
        # partially delivered research reports if a later part is oversized.
        if any(len(part.encode('utf-16-le'))//2>4096 for part in parts):
            logger.error('Hybrid research Telegram response exceeds message budget')
            await update.message.reply_text('Hibrit araştırma çıktısı Telegram mesaj sınırını aştı; rapor gönderilmedi.')
            return
        for part in parts:
            await update.message.reply_text(part,parse_mode='HTML',disable_web_page_preview=True,reply_markup=report.get('reply_markup') if part==parts[0] else None)
        return
    release_service=context.application.bot_data.get('verified_analysis_service')
    if release_service is None:
        track['outcome'], track['category'] = 'ABSTAIN', 'MODEL_KAPISI'
        await update.message.reply_text(
            "Üretim analiz servisi kullanılamıyor. Eski Faz 13 motoru devre dışıdır; tahmin üretilmedi.",
            disable_web_page_preview=True,
        )
        return
    # Request-scoped record of failed ESPN transports only. It is closed on
    # every path below; successful analyses are delivered unchanged.
    diagnostic_token=begin_analysis_diagnostics()
    from hybrid_engine.provider_call_log import begin as begin_provider_log, finish as finish_provider_log, render_api_basketball
    provider_token=begin_provider_log()
    service_started = time.monotonic()
    try:
        try:
            report=await release_service.analyze(league,date_str,home,away)
        finally:
            track['service_seconds'] = time.monotonic() - service_started
            # Closed on success, failure and cancellation alike; nothing leaks
            # into the next request handled in this context.
            failures=finish_analysis_diagnostics(diagnostic_token)
            provider_calls=finish_provider_log(provider_token)
    except Exception as exc:
        track['outcome'] = 'ANALYSIS_ERROR'
        logger.error('Analysis service failed: %s',type(exc).__name__)
        detail=render_failure(failures[-1]) if failures else None
        _remember_analysis_failure(context,league,failures)
        # The service raised: whether a seal was written cannot be confirmed from here.
        record_outcome(context.application.bot_data,league,seal='UNVERIFIED',delivery='NOT_SENT_ANALYSIS_ERROR')
        if detail:
            # Only the sanitized stage/code/HTTP/exception-class label; never str(exc).
            await update.message.reply_text('Analiz sırasında dahili bir hata oluştu. Arşiv durumu doğrulanamadı.'
                                            '\n'+diagnostic_label(failures[-1])+': '+detail)
        else:
            await update.message.reply_text('Analiz sırasında dahili bir hata oluştu. Arşiv durumu doğrulanamadı.')
        return
    _remember_analysis_failure(context,league,failures)
    report = dict(report, requested_league=league.upper())
    track['report'] = report
    provider_line=render_api_basketball(provider_calls)
    if provider_line and report.get("status") == "ANALYSIS_OK":
        # Shown under the market provider diagnosis of this reply; the sealed snapshot is unchanged.
        report["live_provider_diagnostic"] = provider_line
    if (report.get("status") == "ANALYSIS_OK" and report.get("new_record") is True
            and isinstance(report.get("snapshot"), dict)):
        # Shadow comparison of the model's ESPN history with balldontlie: one request, hard 3 s
        # limit, no retry; it reads a copy of the sealed snapshot and can neither change nor stop it.
        try:
            from hybrid_engine.second_source_shadow import shadow_line
            second_line = await asyncio.to_thread(shadow_line, copy.deepcopy(report["snapshot"]))
        except Exception:
            second_line = None
        if second_line:
            report["second_source_diagnostic"] = second_line
    if (report.get("status") == "ANALYSIS_OK" and report.get("new_record") is False
            and isinstance(report.get("snapshot"), dict)):
        # A forecast sealed earlier: market and roster are read again and shown beside it. The seal never changes.
        try:
            from hybrid_engine.current_state import collect as current_state
            state = await asyncio.to_thread(current_state, copy.deepcopy(report["snapshot"]), release_service)
        except Exception as exc:
            logger.warning("Current state unavailable: %s", type(exc).__name__)
            state = None
        if state:
            report["current_state"] = state
    strength_store = context.application.bot_data.get("strength_store")
    if (strength_store is not None and report.get("status") == "ANALYSIS_OK"
            and isinstance(report.get("snapshot"), dict)):
        # Güç modeli (shadow): reads a copy of the snapshot; it can neither change nor stop the forecast.
        try:
            from hybrid_engine.strength_rating import block as strength_block
            strength_values = {}
            strength_text = await asyncio.to_thread(strength_block, strength_store, copy.deepcopy((report.get("current_state") or report)["snapshot"]),
                                                    fetch=getattr(release_service, "fetch", None), values=strength_values)
        except Exception as exc:
            logger.warning("Strength block unavailable: %s", type(exc).__name__)
            strength_text = None
        if strength_text:
            report["strength_block"] = strength_text
            if strength_values:
                report["strength_values"] = strength_values
    if report.get("status") == "ABSTAIN" and isinstance(report.get("preflight"), dict):
        report["html"] = html.escape(render_service_preflight(report, date_str))
    detail=render_failure(failures[-1]) if failures else None
    if detail and report.get("status") == "ABSTAIN":
        report["html"] = (report.get("html") or "Analiz kaydedilmedi.")+"\n"+html.escape(diagnostic_label(failures[-1])+": "+detail)
    bot_data=context.application.bot_data
    try:
        await reply_analysis(update,context,report,release_service)
    except Exception as exc:
        track['delivery_failed'] = True
        # The seal and the Telegram delivery are separate results: a failed reply never
        # changes or hides the seal, and the coded notice is sent at most once per window.
        await report_delivery_failure(update,bot_data,league,report,exc,
                                      bot_data.setdefault('error_throttle',ErrorThrottle()))
        return
    # Bot API accepted every part; this does not prove the user has seen it.
    record_outcome(bot_data,league,seal=seal_result(report),delivery='BOT_API_ACCEPTED')
    return


def _remember_analysis_failure(context,league,failures):
    """Last failed ESPN transport per league, for the read-only /test runtime view."""
    state=context.application.bot_data.setdefault('last_analysis_failure',{})
    if failures:
        state[league.upper()]=dict(failures[-1],observed_at_utc=int(datetime.now(timezone.utc).timestamp()))
    else:
        state.pop(league.upper(),None)

# ============================
# HEALTH SERVER
# ============================
async def start_health(app: Application):
    web_app = web.Application()

    async def ready(_: web.Request):
        updater = app.updater
        running = bool(app.running and updater is not None and updater.running)
        return web.json_response({"ready": running,"release_sha":os.getenv('ZEYNAL_RELEASE_SHA','UNKNOWN')}, status=200 if running else 503)

    async def health(_: web.Request):
        return web.json_response({"ok": True})

    web_app.router.add_get("/health", health)
    web_app.router.add_get("/ready", ready)
    # Özet kart (Mini App): the page holds no data; its data route needs Telegram's signed init data,
    # the access list and the report's own private chat (hybrid_engine.summary_card_app).
    from hybrid_engine.summary_card_app import register as register_summary_card
    register_summary_card(web_app, app, TELEGRAM_BOT_TOKEN)
    # No runtime identity over HTTP: the Fly http_service is public and has no authentication.
    # The same view stays available as /test runtime, behind the Telegram access guard.

    runner = web.AppRunner(web_app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()
    return runner

# ============================
# BOOT
# ============================
def build_app() -> Application:
    app = Application.builder().token(TELEGRAM_BOT_TOKEN).build()

    app.bot_data['verified_analysis_service']=production_service()
    # Observe only failed ESPN transport receipts. This wraps the real service's
    # transport before runtime_identity wraps the service itself (below), so
    # every self.fetch call (fixture, identity, history, summaries) is covered;
    # successful receipts, the cache and the model path are unchanged.
    analysis_service=app.bot_data['verified_analysis_service']
    analysis_service.transport=wrap_transport(analysis_service.transport)
    # Participant snapshots on the raw (diagnostics-wrapped) transport, not through the
    # service's 240 s document cache: their receipts count toward the 300 s freshness limit.
    from providers.season_participants import bind_uncached_participants
    bind_uncached_participants(analysis_service)
    # Europe market lookups (Odds API, IDDAA) may bind provider club names through the
    # official EuroLeague club catalog; live catalog fetches are enabled only here.
    from hybrid_engine.europe_market_identity import enable_live_catalog
    from season_archive_collect import fetch_document as _catalog_fetch
    enable_live_catalog(_catalog_fetch)
    # Disabled by default. Research-only output; production=False remains intact.
    if os.getenv('ZEYNAL_HYBRID_NBA_RESEARCH','0')=='1':
        from hybrid_engine.live_nba import PreparedBayes,LiveNBAHybridService
        prepared_path=os.environ['ZEYNAL_HYBRID_PREPARED_PATH']
        prepared_sha=os.environ['ZEYNAL_HYBRID_PREPARED_SHA256']
        research_dir=os.environ['ZEYNAL_HYBRID_RESEARCH_DIR']
        if (not research_dir or os.path.realpath(research_dir)=='/data' or os.path.realpath(research_dir).startswith('/data/')):
            raise RuntimeError('HYBRID_RESEARCH_DIRECTORY_MUST_BE_ISOLATED_FROM_PRODUCTION_VOLUME')
        prepared=PreparedBayes(prepared_path,trusted_sha256=prepared_sha)
        app.bot_data['hybrid_nba_service']=LiveNBAHybridService(research_dir,prepared)
    app.bot_data['nba_fixture_loader']=app.bot_data['verified_analysis_service'].list_nba_games
    # Faz 2.4 (F9): the dormant Faz17Engine is no longer built here. Nothing in production read
    # bot_data["faz17"], and its fetch_market sends the Odds API key as an "apiKey" query parameter
    # (faz17_engine.py: params -> session.get(url, params=params)), i.e. inside the request URL, and
    # keeps aiohttp's error text (which can carry that URL) in its cached reason. The disabled legacy
    # scheduler (dynamic_scheduler.py) builds its own copy and is left untouched.
    app.bot_data['ledger_reports'] = production_reports()
    # /accuracy only: the unpinned runtime reader reshapes stored {home, away}
    # period lists into the 4x2 matrix the pinned metrics expect. It inherits the
    # pinned native-final validation; other commands keep the pinned reader.
    from hybrid_engine.runtime_reports import production_reports as accuracy_reports
    app.bot_data['accuracy_reports'] = accuracy_reports()

    app.add_handler(CommandHandler("start", start_command))
    app.add_handler(CommandHandler("analyze", analyze_command))
    app.add_handler(CommandHandler("nba", nba_command))
    from hybrid_engine.production_parity import accuracy_command as production_accuracy_command
    app.add_handler(CommandHandler("accuracy", production_accuracy_command))
    app.add_handler(CommandHandler("compare", compare_command))
    # Register the production read-only archive/result commands on the real app.
    # This is a handler-only change; no ledger/archive initialization or writes.
    from hybrid_engine.production_parity import install as install_archive_commands
    install_archive_commands(app)
    from hybrid_engine.runtime_identity import install as observe_analysis
    observe_analysis(app.bot_data)
    return app

async def scheduler_loop(engines=None):
    # Legacy Faz13 scheduler is permanently disabled in the production entrypoint.
    await asyncio.Event().wait()

async def main_async():
    app = build_app()
    # Production entry point only (build_app is reused by the isolated test bot and local
    # harnesses, which keep their own guards): allowed users and chats, then the error handler.
    from hybrid_engine.access_guard import install as install_access_guard
    from hybrid_engine.error_reporting import install as install_error_handler
    install_error_handler(app, install_access_guard(app))
    app.bot_data["production_premium_ui_enabled"] = True
    from hybrid_engine.universal_premium_ui import install as install_universal_premium_ui
    install_universal_premium_ui(app)
    from hybrid_engine.production_parity import install as install_production_parity
    install_production_parity(app)
    runner = None
    initialized = False
    started = False
    polling = False
    scheduler_task = None
    verified_result_task = None
    ops_task = None
    strength_task = None
    auto_task = None
    try:
        runner = await start_health(app)
        await app.initialize()
        initialized = True
        await app.bot.delete_webhook(drop_pending_updates=False)
        await app.start()
        started = True
        if app.updater is None:
            raise RuntimeError("Telegram polling updater unavailable")
        # Polling errors are logged by class only; repeated conflicts (a second copy of the bot on the
        # same token) reach the owner through the ops watchdog.
        from hybrid_engine.ops_alerts import PollingErrors
        app.bot_data["polling_errors"] = PollingErrors()
        await app.updater.start_polling(error_callback=app.bot_data["polling_errors"])
        polling = True
        logger.info("Bot polling started")
        if os.getenv('ZEYNAL_VERIFIED_RESULT_POLL','0')=='1':
            from hybrid_engine.production_results import run as verified_result_poll
            verified_result_task=asyncio.create_task(verified_result_poll(app),name='verified-result-poll')
        # Güç modeli (shadow): public ESPN scoreboards only, kept in memory. ZEYNAL_STRENGTH_SHADOW=0 turns it off.
        if os.getenv('ZEYNAL_STRENGTH_SHADOW','1')!='0':
            from hybrid_engine.strength_rating import run as strength_refresh
            strength_task=asyncio.create_task(strength_refresh(app),name='strength-refresh')
            # Otomatik analiz defteri (shadow): public ESPN pages only, its own small file, never the archive.
            # ZEYNAL_AUTO_ANALYSIS=0 turns it off.
            if os.getenv('ZEYNAL_AUTO_ANALYSIS','1')!='0':
                from hybrid_engine.auto_analysis import run as auto_analysis
                auto_task=asyncio.create_task(auto_analysis(app),name='auto-analysis')
        # Faz 2.1: startup notice and polling watchdog for the owner's private chat only.
        # Alerts never raise into the bot; a failure here must not stop polling.
        try:
            from hybrid_engine.ops_alerts import start as start_ops_alerts
            ops_task = await start_ops_alerts(app, verified_result_task)
        except Exception:
            logger.exception("ops alerts unavailable")
        scheduler_task = asyncio.create_task(scheduler_loop(), name="scheduler-loop")
        await scheduler_task
    finally:
        if auto_task is not None:
            auto_task.cancel()
            await asyncio.gather(auto_task, return_exceptions=True)
        if strength_task is not None:
            strength_task.cancel()
            await asyncio.gather(strength_task, return_exceptions=True)
        if ops_task is not None:
            ops_task.cancel()
            await asyncio.gather(ops_task, return_exceptions=True)
        if verified_result_task is not None:
            verified_result_task.cancel()
            await asyncio.gather(verified_result_task,return_exceptions=True)
        if scheduler_task is not None:
            scheduler_task.cancel()
            await asyncio.gather(scheduler_task, return_exceptions=True)
        try:
            try:
                if polling and app.updater is not None:
                    await app.updater.stop()
            finally:
                try:
                    if started:
                        await app.stop()
                finally:
                    if initialized:
                        await app.shutdown()
        finally:
            if runner is not None:
                await runner.cleanup()

def main():
    asyncio.run(main_async())

if __name__ == "__main__":
    main()
