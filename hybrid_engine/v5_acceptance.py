"""Isolated P4 acceptance: exact production V5 service with dedicated test bot."""
import asyncio
import os
import re
from pathlib import Path
import time


async def build(root):
    from telegram import Update
    from telegram.ext import Application, ApplicationHandlerStop, CommandHandler, TypeHandler
    from core.team_identity import digest
    from hybrid_engine.test_bot import configuration, AuditedRequest, _update
    from telegram_delivery import DeliveryJournal
    from live_analysis_ledger import LiveAnalysisLedger
    from ledger_reports import LedgerReports
    from verified_analysis import VerifiedAnalyzeService, MODEL_VERSION, MODEL_DIGEST
    from hybrid_engine.runtime_identity import install
    from hybrid_engine.production_parity import runtime_command, results_command, features_command
    from main import build_app

    config = configuration(os.environ)
    if config['status'] != 'CONFIGURED_NOT_TESTED':
        raise ValueError('DEDICATED_TEST_BOT_NOT_CONFIGURED')
    sha = os.environ.get('ZEYNAL_RELEASE_SHA', '')
    if not re.fullmatch('[0-9a-f]{40}', sha) or not MODEL_VERSION.endswith('_V5'):
        raise ValueError('V5_EXACT_RELEASE_REQUIRED')
    journal = DeliveryJournal(root/'telegram-delivery.sqlite')
    ledger = LiveAnalysisLedger(root/'v5-ledger.sqlite')
    request = AuditedRequest(journal, expected_identity=config)
    app = build_app(candidate_builder=Application.builder().request(request))
    state = app.bot_data
    service = VerifiedAnalyzeService(ledger, release_sha=sha)
    service.evidence_dir=root/'assets'
    state.update(entry_profile='V5_ISOLATED_ACCEPTANCE', verified_analysis_service=service,
                 nba_fixture_loader=service.list_nba_games, ledger_reports=LedgerReports(ledger.path),
                 expected_model_version=MODEL_VERSION, expected_model_digest=MODEL_DIGEST)
    # Read the existing isolated research archive as separate historical evidence.
    # No writes, coefficient transfer, or deletion of the previous ledger.
    state['calibration_archives']=(Path.home()/'zeynal-test-isolated'/'data'/'live-nba'/'nba-hybrid.sqlite',)
    service.calibration_archives=state['calibration_archives']
    state.pop('hybrid_nba_service', None)
    install(state)

    async def authorize(update, context):
        if update.effective_chat is None or update.effective_chat.id != config['chat_id']:
            raise ApplicationHandlerStop
        _update.set(update.update_id)
        msg = update.effective_message
        if msg and msg.text:
            await request.append_journal(journal, 'received:'+str(update.update_id), dict(
                kind='COMMAND_RECEIVED', update_id=update.update_id,
                command=msg.text.split()[0].split('@')[0], chat_id=config['chat_id'],
                bot_id=config['bot_id'], request_sha256=digest(msg.text),
                is_bot=getattr(update.effective_user,'is_bot',None),
                user_message_at_utc=int(msg.date.timestamp()), received_at_utc=int(time.time())))

    async def error(update, context):
        uid = getattr(update,'update_id',None)
        await request.append_journal(journal,digest(dict(update=uid,kind='HANDLER_ERROR')),
            dict(kind='HANDLER_ERROR',update_id=uid,error_type=type(context.error).__name__,observed_at_utc=int(time.time())))

    app.add_handler(TypeHandler(Update,authorize),group=-100)
    app.add_handler(CommandHandler('test',runtime_command))
    app.add_handler(CommandHandler('results',results_command))
    app.add_handler(CommandHandler('features',features_command))
    from hybrid_engine.data_agent import DataAgent,command as agent_command
    from hybrid_engine.data_agent_live import LiveDataAgent
    state['data_agent']=DataAgent((ledger.path,*state['calibration_archives']))
    state['live_data_agent']=LiveDataAgent(root/'agent-live')
    # Reuse only admitted NBA history receipts; service retains its own
    # final authoritative fixture recheck and its native roster/market flags.
    service.transport=state['live_data_agent'].forecast_transport
    service.nba_summary_archive=state['live_data_agent'].archived_nba_summary
    service.euro_box_archive=state['live_data_agent'].archived_euro_boxes
    service.euro_registration_archive=state['live_data_agent'].archived_euro_registration
    service.euro_participation_archive=state['live_data_agent'].archived_euro_participation
    app.add_handler(CommandHandler('agent',agent_command))
    app.add_error_handler(error)
    return app,config


async def run():
    # Fixed dedicated directory; never use the production volume or legacy test ledger.
    root = Path.home()/'zeynal-test-isolated'/'v5-acceptance'
    if root.resolve() != root.absolute() or root == Path('/data') or Path('/data') in root.parents:
        raise ValueError('UNSAFE_V5_ACCEPTANCE_DIRECTORY')
    root.mkdir(mode=0o700,parents=True,exist_ok=True)
    os.environ['PREDICTION_LEDGER_DB'] = str(root/'v5-ledger.sqlite')
    os.environ['ZEYNAL_PRODUCTION_MARKET_DIR'] = str(root/'markets')
    os.environ['ENABLE_LEGACY_SCHEDULER'] = '0'
    os.environ['ZEYNAL_HYBRID_NBA_RESEARCH'] = '0'
    os.environ.pop('ZEYNAL_PLAYER_INPUT_DIR',None)
    os.chdir(root)
    from hybrid_engine.production_calibration import run as calibration
    from hybrid_engine.production_results import run as results
    app,config = await build(root)
    initialized = started = polling = False
    tasks=[]
    try:
        await app.initialize()
        initialized=True
        me=await app.bot.get_me()
        if me.id != config['bot_id'] or me.username != config['username']:
            raise ValueError('TEST_BOT_SERVER_IDENTITY_MISMATCH')
        if (await app.bot.get_webhook_info()).url:
            raise ValueError('TEST_BOT_HAS_WEBHOOK_POLLING_NOT_STARTED')
        await app.start()
        started=True
        await app.updater.start_polling(bootstrap_retries=0,drop_pending_updates=False)
        polling=True
        from hybrid_engine.data_agent import run as data_agent
        from hybrid_engine.data_agent_live import run as live_agent
        tasks=[asyncio.create_task(calibration(app)),asyncio.create_task(results(app)),asyncio.create_task(data_agent(app)),asyncio.create_task(live_agent(app))]
        print('V5_ISOLATED_POLLING_STARTED',os.environ['ZEYNAL_RELEASE_SHA'],flush=True)
        await asyncio.Event().wait()
    finally:
        for task in tasks:task.cancel()
        await asyncio.gather(*tasks,return_exceptions=True)
        try:
            if polling:await app.updater.stop()
        finally:
            try:
                if started:await app.stop()
            finally:
                if initialized:await app.shutdown()


if __name__=='__main__':
    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        pass
    except Exception as exc:
        # Never leak Telegram token or provider URL in a traceback.
        print('V5_ACCEPTANCE_FAILED',type(exc).__name__,flush=True)
        raise SystemExit(1) from None
