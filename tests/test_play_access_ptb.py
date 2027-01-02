"""PR-4 (matrix 0.5) through a real python-telegram-bot Application (python-telegram-bot>=21,<22).

The application is built the way main.main_async builds it (build_app, access guard, error handler,
premium UI callbacks, production commands), with an in-process Bot API double and no network.

1. Inventory: every registered handler, callback pattern, error handler and job is pinned; a new
   one fails this test until it is reviewed here.
2. Runtime: evaluate_quote carries a tripwire. One representative update per command, a real
   /analyze with verified quotes, and every premium callback section are dispatched through
   Application.process_update. Every inventoried command and the callback must actually run, and
   the tripwire must never fire.
3. Delivery boundary: no Bot API text, report or cache entry carries a PLAY / selected decision
   or a Kelly / bankroll / stake field.
"""
import ast
import importlib
import inspect
import json
import os
from contextlib import ExitStack
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import patch

from telegram import Update
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, TypeHandler
from telegram.request import BaseRequest

from tests.test_play_access import (NetworkBlock, Tripwire, object_violations, production_like_service,
                                    text_violations)

ROOT = Path(__file__).resolve().parents[1]
OWNER = 111111111
DATE = 1798329600
# Not "SYNTHETIC": production_parity.install skips its commands for synthetic and test-bot tokens.
TOKEN = "123456:PR4-INVENTORY-LOCAL"
ANALYZE = "NBA 2026-11-11 SH vs Synthetic Bears"

PP = "hybrid_engine.production_parity"
PRODUCTION_COMMANDS = [  # production_parity.install, in registration order
    ("sourceplayers", "hybrid_engine.europe_native_roster_source.telegram_command"),
    ("eslesme", "hybrid_engine.iddaa_name_coverage.telegram_command"),
    ("sonuclari_guncelle", "hybrid_engine.manual_result_settlement.telegram_command"),
    ("arsiv_envanteri", "hybrid_engine.archive_inventory.telegram_command"),
    ("cekirdek_koruma", "hybrid_engine.core_guard_command.telegram_command"),
    ("simulasyon_dogrula", "hybrid_engine.simulation_replay_command.telegram_command"),
    ("sure_olcumu", "hybrid_engine.analysis_timing_command.telegram_command"),
    ("kalibrasyon", "hybrid_engine.faz4_reader.telegram_command"),
    ("resmi_rapor", "hybrid_engine.official_report_probe.telegram_command"),
    ("piyasa_karnesi", "hybrid_engine.market_scorecard.telegram_command"),
    ("guc_karnesi", "hybrid_engine.strength_scorecard.telegram_command"),
    ("otomatik_karne", "hybrid_engine.auto_scorecard.telegram_command"),
    ("help", PP + ".help_command"),
    ("history", PP + ".history_command"),
    ("result", PP + ".result_command"),
    ("features", PP + ".features_command"),
    ("models", PP + ".models_command"),
    ("predictions", PP + ".predictions_command"),
    ("results", PP + ".results_command"),
    ("sources", PP + ".sources_command"),
    ("injurynews", PP + ".injurynews_command"),
    ("test", PP + ".runtime_command"),
]
EXPECTED_INVENTORY = (
    [(-100, "TypeHandler", "Update", "hybrid_engine.access_guard.AccessGuard.__call__"),
     (-40, "CallbackQueryHandler",
      r"^zui:[0-9a-f]{12}:(summary|period|market|ranges|audit|roster|archive)(?::[0-9]{1,3})?$",
      "hybrid_engine.universal_premium_ui.install.<locals>.callback")]
    + [(0, "CommandHandler", name, callback) for name, callback in [
        ("start", "main.start_command"),
        ("analyze", "main.analyze_command"),
        ("nba", "nba_command.nba_command"),
        ("accuracy", PP + ".accuracy_command"),
        ("compare", "ledger_reports.compare_command")]]
    # production_parity.install runs twice (build_app and main_async). In one group only the first
    # matching handler runs, so the second copy is inert. Pinned as a known finding of today's
    # registration, not as an endorsed design; removing the duplicate updates this list on purpose.
    + [(0, "CommandHandler", name, callback) for name, callback in PRODUCTION_COMMANDS] * 2
)
EXPECTED_ERROR_HANDLERS = ["hybrid_engine.error_reporting.ProductionErrorHandler.__call__"]
ARGS = {"analyze": ANALYZE, "accuracy": "NBA", "compare": "NBA 401000123", "nba": "2026-11-11",
        "history": "NBA", "result": "NBA 401000123", "predictions": "NBA", "results": "NBA",
        "arsiv_envanteri": "NBA", "simulasyon_dogrula": "NBA 401000123", "test": "runtime",
        "injurynews": "EUROLEAGUE Real Madrid vs Barcelona", "sourceplayers": "EUROLEAGUE 2026/2027 ZAL PAN",
        "eslesme": "EUROLEAGUE", "sonuclari_guncelle": "NBA", "cekirdek_koruma": "kontrol", "sure_olcumu": "NBA", "kalibrasyon": "NBA",
        "models": "NBA 401000123", "results": "all"}


class BotAPIDouble(BaseRequest):
    """Accepts every Bot API call in process and records it; nothing leaves the test."""

    def __init__(self):
        self.calls = []

    async def initialize(self):
        pass

    async def shutdown(self):
        pass

    async def do_request(self, url, method, request_data=None, **kwargs):
        name = url.rsplit("/", 1)[-1]
        params = request_data.parameters if request_data is not None else {}
        self.calls.append((name, params))
        if name == "getMe":
            result = dict(id=123456, is_bot=True, first_name="Synthetic", username="zeynal_test_bot")
        elif name.startswith(("send", "edit")):
            result = dict(message_id=len(self.calls), date=DATE, chat=dict(id=OWNER, type="private"),
                          text=str(params.get("text") or params.get("caption") or ""))
        else:
            result = True
        return 200, json.dumps(dict(ok=True, result=result)).encode()

    def texts(self):
        out = []
        for _, params in self.calls:
            for key in ("text", "caption"):
                if isinstance(params.get(key), str):
                    out.append(params[key])
        return out


def callback_name(callback):
    return f"{callback.__module__}.{callback.__qualname__}"


def inventory(app):
    rows = []
    for group in sorted(app.handlers):
        for handler in app.handlers[group]:
            if isinstance(handler, CommandHandler):
                key = ",".join(sorted(handler.commands))
            elif isinstance(handler, CallbackQueryHandler):
                key = handler.pattern.pattern if handler.pattern is not None else None
            elif isinstance(handler, TypeHandler):
                key = handler.type.__name__
            else:
                key = None
            rows.append((group, type(handler).__name__, key, callback_name(handler.callback)))
    return rows


def build_production_app(api, tmp):
    """main.main_async without the health server and polling (its install order is pinned below)."""
    env = {"TELEGRAM_BOT_TOKEN": TOKEN, "PREDICTION_LEDGER_DB": str(Path(tmp) / "unused.sqlite"),
           "API_SPORTS_KEY": "", "ODDS_API_KEY": "",
           "ZEYNAL_ALLOWED_USER_IDS": str(OWNER), "ZEYNAL_ALLOWED_CHAT_IDS": str(OWNER)}
    with patch.dict(os.environ, env):
        os.environ.pop("ZEYNAL_TEST_BOT_TOKEN", None)
        main = importlib.import_module("main")

        class Local:
            @staticmethod
            def builder():
                return Application.builder().request(api)
        with patch.object(main, "Application", Local):
            app = main.build_app()
        from hybrid_engine.access_guard import install as install_access_guard
        from hybrid_engine.error_reporting import install as install_error_handler
        install_error_handler(app, install_access_guard(app))
        app.bot_data["production_premium_ui_enabled"] = True
        from hybrid_engine.universal_premium_ui import install as install_universal_premium_ui
        install_universal_premium_ui(app)
        from hybrid_engine.production_parity import install as install_production_parity
        install_production_parity(app)
    return main, app


def main_async_installs():
    """The calls main_async makes before it starts serving, in order."""
    tree = ast.parse((ROOT / "main.py").read_text(encoding="utf-8"))
    func = next(n for n in tree.body if isinstance(n, ast.AsyncFunctionDef) and n.name == "main_async")
    calls = []
    for statement in func.body:
        if isinstance(statement, ast.Assign) and isinstance(statement.targets[0], ast.Name) \
                and statement.targets[0].id == "runner":
            break
        for node in ast.walk(statement):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                calls.append(node.func.id)
            if isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Constant):
                calls.append("bot_data[" + node.slice.value + "]")
    return calls


class InventoryTests(TestCase):
    def test_replica_follows_main_async(self):
        self.assertEqual(main_async_installs(), [
            "build_app", "install_error_handler", "install_access_guard",
            "bot_data[production_premium_ui_enabled]", "install_universal_premium_ui",
            "install_production_parity"])

    def test_production_handler_error_handler_and_job_inventory_is_pinned(self):
        with TemporaryDirectory() as tmp:
            _, app = build_production_app(BotAPIDouble(), tmp)
            self.assertEqual(inventory(app), EXPECTED_INVENTORY)
            self.assertEqual([callback_name(cb) for cb in app.error_handlers], EXPECTED_ERROR_HANDLERS)
            jobs = [job.name for job in app.job_queue.jobs()] if app.job_queue is not None else []
            self.assertEqual(jobs, [])


class DispatchPlayAccessTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.stack = ExitStack()
        self.addAsyncCleanup(self.close_stack)
        self.tmp = self.stack.enter_context(TemporaryDirectory())
        self.api = BotAPIDouble()
        self.main, self.app = build_production_app(self.api, self.tmp)
        # As in production the owner is also the authorised user of the privileged commands; their
        # ledger is a missing temporary path, so they stop at PRODUCTION_LEDGER_NOT_CONFIGURED.
        self.stack.enter_context(patch.dict(os.environ, {"PREDICTION_LEDGER_DB": str(Path(self.tmp) / "unused.sqlite"),
                                                         "API_SPORTS_KEY": "", "ODDS_API_KEY": "",
                                                         "ZEYNAL_RESULT_SETTLEMENT_USER_IDS": str(OWNER)}))
        self.tripwire = Tripwire()
        self.tripwire.install(self.stack)
        self.network = NetworkBlock()
        self.network.install(self.stack)
        self.ran, self.errors, self.reports = [], [], []
        for handlers in self.app.handlers.values():
            for handler in handlers:
                handler.callback = self.spy(handler)

        async def record_error(update, context):
            self.errors.append(type(context.error).__name__)
        self.app.add_error_handler(record_error)
        real_reply = self.main.reply_analysis

        async def reply_spy(update, context, report, service):
            self.reports.append(deepcopy(report))
            return await real_reply(update, context, report, service)
        self.stack.enter_context(patch.object(self.main, "reply_analysis", reply_spy))
        self.app.bot_data["verified_analysis_service"] = production_like_service(self.stack, Path(self.tmp))
        from hybrid_engine.runtime_identity import install as observe_analysis
        observe_analysis(self.app.bot_data)             # as build_app()
        await self.app.initialize()
        self.addAsyncCleanup(self.app.shutdown)

    async def close_stack(self):
        self.stack.close()

    def spy(self, handler):
        original = handler.callback
        key = (",".join(sorted(handler.commands)) if isinstance(handler, CommandHandler)
               else type(handler).__name__)

        async def run(update, context):
            self.ran.append(key)
            return await original(update, context)
        return run

    async def process(self, payload, update_id):
        await self.app.process_update(Update.de_json(dict(update_id=update_id, **payload), self.app.bot))

    @staticmethod
    def message(text):
        return {"message": dict(message_id=7, date=DATE, chat=dict(id=OWNER, type="private"), text=text,
                                entities=[dict(type="bot_command", offset=0, length=len(text.split()[0]))],
                                **{"from": dict(id=OWNER, is_bot=False, first_name="Synthetic")})}

    @staticmethod
    def callback(data):
        return dict(callback_query=dict(id="cb", chat_instance="ci", data=data,
                    **{"from": dict(id=OWNER, is_bot=False, first_name="Synthetic")},
                    message=dict(message_id=7, date=DATE, chat=dict(id=OWNER, type="private"), text="old")))

    async def test_every_production_handler_runs_and_none_reaches_play(self):
        from hybrid_engine.telegram_premium_ui import page_view
        from tests.test_season_archive_audit import NOW
        commands = sorted({row[2] for row in EXPECTED_INVENTORY if row[1] == "CommandHandler"})
        update_id = 0
        with patch("time.time", return_value=NOW):
            for name in commands:
                update_id += 1
                await self.process(self.message(f"/{name} {ARGS.get(name, '')}".strip()), update_id)
            cache = self.app.bot_data.get("premium_reports", {})
            self.assertTrue(cache, "the /analyze reply must leave a premium report to open")
            sections = 0
            for token, entry in cache.items():
                for section in ["summary", *[s for s in entry.get("sections", {}) if s != "summary"]]:
                    for page in range(page_view(entry, section, 0, now=NOW)[1]):
                        update_id += 1
                        sections += 1
                        await self.process(self.callback(f"zui:{token}:{section}:{page}"), update_id)
        from hybrid_engine.access_guard import STATUS_ACTIVE
        self.assertEqual(self.app.bot_data["access_guard"].policy.status, STATUS_ACTIVE)
        # Every inventoried command and the callback really ran; the guard saw every update.
        self.assertEqual(sorted(set(self.ran) - {"TypeHandler", "CallbackQueryHandler"}), commands)
        self.assertEqual(self.ran.count("CallbackQueryHandler"), sections)
        self.assertEqual(self.ran.count("TypeHandler"), update_id)
        self.assertEqual([r["status"] for r in self.reports], ["ANALYSIS_OK"])
        decision = self.reports[0]["snapshot"]["prediction"]["multilayer"]["market_decision"]
        self.assertTrue(decision["market_verified"])
        self.assertEqual(decision["decision"], "LEAN — PLAY DEĞİL")
        # No PLAY anywhere.
        self.assertEqual(self.tripwire.calls, [])
        self.assertNotIn("AssertionError", self.errors)
        texts = self.api.texts()
        self.assertTrue(texts)
        for text in texts:
            self.assertEqual(text_violations(text), [], text[:300])
        for report in self.reports:
            self.assertEqual(object_violations(report), [])
        self.assertEqual(object_violations(cache), [])
