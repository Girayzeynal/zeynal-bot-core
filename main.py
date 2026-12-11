from __future__ import annotations

import os
import html
import logging
import asyncio
from datetime import datetime, timezone
from typing import Any, Dict, Tuple

from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes

from baseline.team_baseline_store import TeamBaselineStore, TeamBaselineBootstrapper
from providers.espn_adapter import ESPNAdapter
from nba_command import nba_command
from core.league_identity import resolve_league
from universal_analysis import UniversalAnalyzeService,render_preflight
from verified_analysis import production_service
from ledger_reports import accuracy_command, compare_command, production_reports
from telegram_delivery import reply_analysis

from faz13_engine import Faz13Engine, PrematchRequest
from faz22_engine import Faz22Engine
from faz23_engine import Faz23Engine

from aiohttp import web
from faz17_engine import Faz17Engine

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
API_SPORTS_KEY = os.getenv("API_SPORTS_KEY")
API_SPORTS_BASE = os.getenv("API_SPORTS_BASE", "https://v1.basketball.api-sports.io")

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
            "/analyze NBA YYYY-MM-DD Ev Sahibi vs Deplasman\n\n"
            "Yeterli doğrulanabilir takım verisi yoksa tahmin üretilmez."
        )

# ============================
# ANALYZE COMMAND
# ============================
async def analyze_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = update.message.text or ""

    try:
        league, date_str, home, away = parse_analyze(text)
    except Exception as e:
        await update.message.reply_text(
            f"Parametre hatasi: {html.escape(str(e))}",
            disable_web_page_preview=True,
        )
        return

    # Historical requests require point-in-time snapshots. Current baselines
    # would leak post-game information into a retrospective prediction.
    # Explicit research-only opt-in. Never silently promote a research forecast.
    # No prepared artifact => startup rejects the opt-in instead of falling back.
    hybrid_service=context.application.bot_data.get('hybrid_nba_service')
    if hybrid_service is not None and league.upper()=='NBA':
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
    if release_service is not None:
        try:
            report=await release_service.analyze(league,date_str,home,away)
        except Exception as exc:
            logger.error('Analysis service failed: %s',type(exc).__name__)
            await update.message.reply_text('Analiz hizmeti kullanılamıyor veya süre aşıldı. Arşiv durumu doğrulanamadı.')
            return
        report = dict(report, requested_league=league.upper())
        await reply_analysis(update,context,report,release_service)
        return
    # Hard decommission legacy FAZ13/17/22/23 scoring fallback.
    # A missing production service is an explicit outage, never permission to
    # silently route a command into an obsolete or uncalibrated model.
    await update.message.reply_text(
        "Üretim analiz motoru yüklenmedi. Eski FAZ tahmin motorlarına geri dönüş kapalı; "
        "doğrulanmamış tahmin üretilmedi. ANALYSIS_SERVICE_UNAVAILABLE"
    )
    return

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
    async def analysis_runtime(_: web.Request):
        from hybrid_engine.runtime_identity import describe
        return web.json_response(describe(app.bot_data))
    web_app.router.add_get('/analysis-runtime',analysis_runtime)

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

    baseline_store = TeamBaselineStore()
    bootstrapper = TeamBaselineBootstrapper(
        store=baseline_store,
        adapters=[ESPNAdapter()],
    )

    faz13 = Faz13Engine(
        api_sports_key=API_SPORTS_KEY,
        api_sports_base=API_SPORTS_BASE,
        baseline_store=baseline_store,
    )

    app.bot_data["baseline_store"] = baseline_store
    app.bot_data['team_identity_service']=UniversalAnalyzeService()
    app.bot_data['verified_analysis_service']=production_service()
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
    app.bot_data["baseline_bootstrapper"] = bootstrapper
    app.bot_data["faz13"] = faz13
    app.bot_data["faz17"] = Faz17Engine(os.getenv("ODDS_API_KEY"), os.getenv("ODDS_BASE"))
    app.bot_data["faz22"] = Faz22Engine()
    app.bot_data["faz23"] = Faz23Engine()
    app.bot_data['ledger_reports'] = production_reports()

    app.add_handler(CommandHandler("start", start_command))
    app.add_handler(CommandHandler("analyze", analyze_command))
    app.add_handler(CommandHandler("nba", nba_command))
    from hybrid_engine.production_parity import accuracy_command as production_accuracy_command
    app.add_handler(CommandHandler("accuracy", production_accuracy_command))
    app.add_handler(CommandHandler("compare", compare_command))
    from hybrid_engine.runtime_identity import install as observe_analysis
    observe_analysis(app.bot_data)
    return app

async def scheduler_loop(engines):
    # Manual verified commands do not depend on the legacy API-Sports scheduler.
    # No scheduler is enabled by deploying this release candidate.
    if os.getenv('ENABLE_LEGACY_SCHEDULER','0')=='1':
        from dynamic_scheduler import scheduler_loop as legacy_loop
        await legacy_loop(engines)
    else:
        await asyncio.Event().wait()


async def main_async():
    app = build_app()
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
    try:
        runner = await start_health(app)
        await app.initialize()
        initialized = True
        await app.bot.delete_webhook(drop_pending_updates=False)
        await app.start()
        started = True
        if app.updater is None:
            raise RuntimeError("Telegram polling updater unavailable")
        await app.updater.start_polling()
        polling = True
        logger.info("Bot polling started")
        if os.getenv('ZEYNAL_VERIFIED_RESULT_POLL','0')=='1':
            from hybrid_engine.production_results import run as verified_result_poll
            verified_result_task=asyncio.create_task(verified_result_poll(app),name='verified-result-poll')
        engines = {
            "faz13": app.bot_data["faz13"],
            "faz17": app.bot_data["faz17"],
            "faz22": app.bot_data["faz22"],
            "faz23": app.bot_data["faz23"],
        }
        scheduler_task = asyncio.create_task(scheduler_loop(engines), name="scheduler-loop")
        await scheduler_task
    finally:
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
