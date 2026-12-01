from __future__ import annotations

import os
import html
import logging
import sys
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
from ledger_reports import accuracy_command, compare_command
from hybrid_engine.runtime_reports import production_reports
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
    if "vs" in lower:
        # Preserve the explicit-vs contract, including punctuation inside a
        # team name. Do not rewrite the date or replace hyphens globally.
        i = lower.index("vs")
    else:
        # Fixture menus display a spaced Unicode dash. Accept that exact
        # pasted separator; multiple possible boundaries must not be guessed.
        separators = [j for j,token in enumerate(rest) if token in ("–", "—")]
        if len(separators) != 1:
            raise ValueError("Takımlar arasında tek vs, – veya — ayracı zorunludur")
        i = separators[0]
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

    # The verified service owns the only live /analyze path.
    release_service=context.application.bot_data.get('verified_analysis_service')
    if release_service is not None:
        try:
            report=await release_service.analyze(league,date_str,home,away)
        except Exception as exc:
            from hybrid_engine.analysis_exception_diagnostic import summarize,render
            failure=summarize(exc)
            context.application.bot_data.setdefault('last_analysis_failure',{})[league.upper()]=failure
            logger.error('Analysis service failed: code=%s stage=%s origin=%s',
                failure['code'],failure['stage'],failure.get('origin'))
            await update.message.reply_text(render(failure))
            return
        await reply_analysis(update,context,report,release_service)
        # One /analyze also triggers optional real source/player observation on
        # the isolated test bot. The immutable score is delivered FIRST.
        # Failures in the optional workflow cannot undo the forecast reply.
        if league.upper()=='NBA':
            try:
                from hybrid_engine.auto_nba_evidence import schedule_auto
                schedule_auto(context.application,league,report,update.effective_chat.id)
            except (ValueError,KeyError,TypeError,AttributeError,RuntimeError) as exc:
                logger.warning('NBA auto-evidence scheduling unavailable: %s',
                               type(exc).__name__)
        return
    await update.message.reply_text('Analiz servisi kullanılamıyor; tahmin üretilmedi.')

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
    async def analysis_runtime(_: web.Request):
        from hybrid_engine.runtime_identity import describe
        return web.json_response(describe(app.bot_data))
    web_app.router.add_get('/analysis-runtime',analysis_runtime)

    runner = web.AppRunner(web_app)
    await runner.setup()
    host = "127.0.0.1" if app.bot_data.get("entry_profile") == "MAIN_STAGING" else "0.0.0.0"
    site = web.TCPSite(runner, host, PORT)
    try:
        await site.start()
    except BaseException:
        await runner.cleanup()
        raise
    return runner

# ============================
# BOOT
# ============================
def build_app(*, candidate_builder=None) -> Application:
    if candidate_builder is None:
        token = TELEGRAM_BOT_TOKEN or os.getenv("TELEGRAM_BOT_TOKEN")
        if not token:
            raise RuntimeError("TELEGRAM_BOT_TOKEN missing")
        app = Application.builder().token(token).build()
    else:
        app = candidate_builder.token(os.environ['ZEYNAL_TEST_BOT_TOKEN']).build()

    baseline_store = TeamBaselineStore()
    bootstrapper = TeamBaselineBootstrapper(
        store=baseline_store,
        adapters=[ESPNAdapter()],
    )

    faz13 = Faz13Engine(
        api_sports_key=API_SPORTS_KEY if candidate_builder is None else None,
        api_sports_base=API_SPORTS_BASE,
        baseline_store=baseline_store,
    )

    if candidate_builder is None:
        app.bot_data["entry_profile"] = "MAIN_DEFAULT"
    app.bot_data["baseline_store"] = baseline_store
    app.bot_data['team_identity_service']=UniversalAnalyzeService()
    app.bot_data['verified_analysis_service']=production_service()
    # Research CLI modules remain available separately; they do not replace /analyze.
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


async def main_async(staging_args=None):
    staging = staging_args is not None
    if staging:
        from hybrid_engine.isolated_execution import IsolatedExecutor
        from hybrid_engine.test_bot import build_candidate_application
        asyncio.get_running_loop().set_default_executor(IsolatedExecutor())
        app = build_candidate_application(staging_args, build_app, staging=True)
    else:
        app = build_app()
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
        if staging:
            # Verify the dedicated bot and webhook before polling or launching workers.
            await app.post_init(app)
        else:
            await app.bot.delete_webhook(drop_pending_updates=True)
        await app.start()
        started = True
        if app.updater is None:
            raise RuntimeError("Telegram polling updater unavailable")
        if staging:
            await app.updater.start_polling(bootstrap_retries=0, drop_pending_updates=False)
        else:
            await app.updater.start_polling()
        polling = True
        logger.info("Bot polling started")
        if staging:
            await asyncio.Event().wait()
            return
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
                    try:
                        if staging:
                            await app.post_shutdown(app)
                    finally:
                        if initialized:
                            await app.shutdown()
        finally:
            if runner is not None:
                await runner.cleanup()

def main():
    if sys.argv[1:2] == ['--staging']:
        from hybrid_engine.test_bot import candidate_args, failure_report
        try:
            asyncio.run(main_async(candidate_args(sys.argv[2:])))
        except Exception as exc:
            logger.error("Staging startup: %s", failure_report(exc)['reason'])
            raise SystemExit(2) from None
    elif sys.argv[1:]:
        raise SystemExit("Usage: python main.py [--staging <candidate options>]")
    else:
        asyncio.run(main_async())

if __name__ == "__main__":
    main()
