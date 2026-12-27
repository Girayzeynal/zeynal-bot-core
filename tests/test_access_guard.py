"""PR-1: access guard, error handling, seal vs delivery, deploy secret pre-check.

These tests do not need a real python-telegram-bot install. Dispatch through a real PTB
Application (group order, ApplicationHandlerStop, callbacks) is in test_access_guard_ptb.py.
"""
import ast
import asyncio
import importlib
import json
import logging
import os
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, patch

from hybrid_engine import access_guard as ag
from hybrid_engine import error_reporting as er
from hybrid_engine.runtime_identity import describe

ROOT = Path(__file__).resolve().parents[1]
OWNER, CHAT, STRANGER, OTHER_CHAT = 111111111, 111111111, 222222222, -1001234567890
ENV = {ag.USERS_ENV: str(OWNER), ag.CHATS_ENV: f"{CHAT}, {OTHER_CHAT}"}


class Stop(Exception):
    pass


def update(user=OWNER, chat=CHAT, message=True):
    return SimpleNamespace(
        effective_user=None if user is None else SimpleNamespace(id=user),
        effective_chat=None if chat is None else SimpleNamespace(id=chat),
        effective_message=SimpleNamespace(reply_text=AsyncMock()) if message else None)


def guard(env=ENV, clock=None):
    return ag.AccessGuard(ag.AccessPolicy.from_env(env), Stop, **({"clock": clock} if clock else {}))


class ParseTests(TestCase):
    def test_valid_lists(self):
        self.assertEqual(ag.parse_ids("1"), frozenset({1}))
        self.assertEqual(ag.parse_ids(" 12 , -1001234567890 "), frozenset({12, -1001234567890}))

    def test_missing_empty_or_malformed_lists_are_none(self):
        for raw in (None, "", " ", ",", "1,,2", "1, x", "abc", "0", "01", "1.5", "+1", "1;2",
                    "1" * 21, "-", "1 2", 12):
            with self.subTest(raw=raw):
                self.assertIsNone(ag.parse_ids(raw))


class PolicyTests(TestCase):
    def test_both_user_and_chat_must_be_allowed(self):
        policy = ag.AccessPolicy.from_env(ENV)
        self.assertEqual(policy.status, ag.STATUS_ACTIVE)
        self.assertIsNone(policy.decide(update()))
        self.assertIsNone(policy.decide(update(chat=OTHER_CHAT)))
        self.assertEqual(policy.decide(update(user=STRANGER)), "ACCESS_USER_NOT_ALLOWED")
        self.assertEqual(policy.decide(update(chat=-100999)), "ACCESS_CHAT_NOT_ALLOWED")
        self.assertEqual(policy.decide(update(user=STRANGER, chat=-100999)), "ACCESS_USER_NOT_ALLOWED")

    def test_updates_without_sender_or_chat_are_rejected(self):
        policy = ag.AccessPolicy.from_env(ENV)
        self.assertEqual(policy.decide(update(user=None)), "ACCESS_IDENTITY_MISSING")      # channel post
        self.assertEqual(policy.decide(update(chat=None)), "ACCESS_IDENTITY_MISSING")      # inline query
        self.assertEqual(policy.decide(SimpleNamespace()), "ACCESS_IDENTITY_MISSING")      # unknown type
        self.assertEqual(policy.decide(update(user=True, chat=True)), "ACCESS_IDENTITY_MISSING")

    def test_missing_or_invalid_lists_fail_closed_for_everyone(self):
        for env in ({}, {ag.USERS_ENV: str(OWNER)}, {ag.CHATS_ENV: str(CHAT)},
                    {ag.USERS_ENV: "", ag.CHATS_ENV: ""},
                    {ag.USERS_ENV: f"{OWNER},oops", ag.CHATS_ENV: str(CHAT)},
                    {ag.USERS_ENV: str(OWNER), ag.CHATS_ENV: "x"}):
            with self.subTest(env=env):
                policy = ag.AccessPolicy.from_env(env)
                self.assertEqual(policy.status, ag.STATUS_FAIL_CLOSED)
                self.assertEqual(policy.decide(update()), "ACCESS_LIST_UNAVAILABLE")

    def test_reads_process_environment_by_default(self):
        with patch.dict(os.environ, ENV, clear=False):
            self.assertIsNone(ag.AccessPolicy.from_env().decide(update()))
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(ag.AccessPolicy.from_env().status, ag.STATUS_FAIL_CLOSED)


class GuardTests(IsolatedAsyncioTestCase):
    async def test_allowed_passes_and_rejected_stops(self):
        g = guard()
        self.assertIsNone(await g(update(), None))
        with self.assertRaises(Stop):
            await g(update(user=STRANGER), None)
        with self.assertRaises(Stop):
            await guard({})(update(), None)

    async def test_rejections_are_counted_and_logged_once_per_interval_without_raw_ids(self):
        now = [1000.0]
        g = guard(clock=lambda: now[0])
        with self.assertLogs("zeynal-core.access", logging.WARNING) as logs:
            for _ in range(10):
                with self.assertRaises(Stop):
                    await g(update(user=STRANGER), None)
            now[0] += ag.LOG_INTERVAL_SECONDS
            with self.assertRaises(Stop):
                await g(update(user=STRANGER), None)
        self.assertEqual(len(logs.output), 2)
        self.assertIn("9 similar suppressed", logs.output[1])
        self.assertTrue(all(str(STRANGER) not in line and str(CHAT) not in line for line in logs.output))
        self.assertEqual(g.summary()["rejected_since_start"], {"ACCESS_USER_NOT_ALLOWED": 11})

    async def test_summary_holds_counts_never_identifiers(self):
        text = json.dumps(guard().summary())
        self.assertNotIn(str(OWNER), text)
        self.assertNotIn(str(OTHER_CHAT), text)
        self.assertEqual(guard().summary()["allowed_chat_count"], 2)


class InstallTests(TestCase):
    def test_install_registers_one_type_handler_at_group_minus_100_and_warns_when_closed(self):
        app = SimpleNamespace(handlers=[], bot_data={})
        app.add_handler = lambda handler, group=0: app.handlers.append((handler, group))
        fake_telegram = SimpleNamespace(Update=type("Update", (), {}))
        fake_ext = SimpleNamespace(ApplicationHandlerStop=Stop,
                                   TypeHandler=lambda kind, callback: SimpleNamespace(kind=kind, callback=callback))
        with patch.dict("sys.modules", {"telegram": fake_telegram, "telegram.ext": fake_ext}):
            with self.assertLogs("zeynal-core.access", logging.WARNING) as logs:
                installed = ag.install(app, {})
        self.assertEqual(len(app.handlers), 1)
        handler, group = app.handlers[0]
        self.assertEqual(group, -100)
        self.assertIs(handler.kind, fake_telegram.Update)
        self.assertIs(handler.callback.__self__, installed)
        self.assertTrue(asyncio.iscoroutinefunction(handler.callback))
        self.assertIs(app.bot_data["access_guard"], installed)
        self.assertIn("ACCESS_GUARD_FAIL_CLOSED", logs.output[0])

    def test_error_handler_is_registered_as_a_coroutine_function(self):
        registered = []
        app = SimpleNamespace(bot_data={}, add_error_handler=registered.append)
        handler = er.install(app, guard())
        self.assertEqual(len(registered), 1)
        self.assertIs(registered[0].__self__, handler)
        self.assertTrue(asyncio.iscoroutinefunction(registered[0]))
        self.assertIs(app.bot_data["error_throttle"], handler.throttle)

    def test_only_the_production_entry_point_installs_the_guard(self):
        tree = ast.parse((ROOT / "main.py").read_text())
        bodies = {n.name: ast.dump(n) for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
        self.assertIn("access_guard", bodies["main_async"])
        self.assertIn("error_reporting", bodies["main_async"])
        self.assertNotIn("access_guard", bodies["build_app"])
        self.assertNotIn("add_error_handler", bodies["build_app"])


def load_main():
    with patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "123456:SYNTHETIC_ONLY"}):
        return importlib.import_module("main")


class MainEntryTests(IsolatedAsyncioTestCase):
    async def test_main_async_installs_guard_then_error_handler_before_serving(self):
        main = load_main()
        calls = []
        app = SimpleNamespace(bot_data={}, updater=None)

        class Halt(Exception):
            pass

        def fake_guard_install(a):
            calls.append(("guard", a))
            return "GUARD"

        def fake_error_install(a, g):
            calls.append(("errors", a, g))

        async def halt(_):
            calls.append(("serve",))
            raise Halt

        with patch.object(main, "build_app", return_value=app), \
                patch("hybrid_engine.access_guard.install", fake_guard_install), \
                patch("hybrid_engine.error_reporting.install", fake_error_install), \
                patch("hybrid_engine.universal_premium_ui.install", lambda a: None), \
                patch("hybrid_engine.production_parity.install", lambda a: None), \
                patch.object(main, "start_health", halt):
            with self.assertRaises(Halt):
                await main.main_async()
        self.assertEqual(calls, [("guard", app), ("errors", app, "GUARD"), ("serve",)])


class PublicHttpTests(TestCase):
    def test_public_http_server_registers_only_health_and_ready(self):
        tree = ast.parse((ROOT / "main.py").read_text())
        fn = next(n for n in tree.body if isinstance(n, ast.AsyncFunctionDef) and n.name == "start_health")
        routes = [n.args[0].value for n in ast.walk(fn)
                  if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr in ("add_get", "add_route", "add_post")
                  and n.args and isinstance(n.args[0], ast.Constant)]
        self.assertEqual(sorted(routes), ["/health", "/ready"])
        source = ast.unparse(fn)
        self.assertNotIn("describe", source)
        self.assertNotIn("bot_data", source)

    def test_no_workflow_reads_the_removed_endpoint(self):
        for path in (ROOT / ".github/workflows").glob("*.yml"):
            with self.subTest(path=path.name):
                self.assertNotIn("analysis-runtime", path.read_text())


class ErrorCodeTests(TestCase):
    def test_codes_never_carry_raw_text(self):
        self.assertEqual(er.error_code(ValueError("TELEGRAM_SNAPSHOT_COMMIT_NOT_VERIFIED"), "TELEGRAM_DELIVERY"),
                         "TELEGRAM_SNAPSHOT_COMMIT_NOT_VERIFIED")
        self.assertEqual(er.error_code(ValueError("bad https://x.invalid/?apiKey=SECRET123")), "HANDLER_ValueError")
        self.assertEqual(er.error_code(RuntimeError("lowercase_code")), "HANDLER_RuntimeError")
        self.assertEqual(er.error_code(KeyError("TELEGRAM_X_Y")), "HANDLER_KeyError")
        self.assertEqual(er.error_code(None), "HANDLER_NoneType")

    def test_seal_results(self):
        self.assertEqual(er.seal_result(dict(status="ANALYSIS_OK", new_record=True)), "NEW")
        self.assertEqual(er.seal_result(dict(status="ANALYSIS_OK", new_record=False)), "EXISTING")
        self.assertEqual(er.seal_result(dict(status="ANALYSIS_OK")), "UNVERIFIED")
        self.assertEqual(er.seal_result(dict(status="NBA_ARCHIVE_REPLAY_OK")), "ARCHIVE_REPLAY")
        self.assertEqual(er.seal_result(dict(status="ABSTAIN")), "NONE")
        self.assertEqual(er.seal_result(None), "UNVERIFIED")


class ThrottleTests(TestCase):
    def test_one_event_per_key_per_window(self):
        now = [0.0]
        t = er.ErrorThrottle(window=60, clock=lambda: now[0])
        self.assertEqual(t.allow("a"), (True, 0))
        self.assertEqual([t.allow("a")[0] for _ in range(9)], [False] * 9)
        self.assertEqual(t.allow("b"), (True, 0))
        now[0] = 60
        self.assertEqual(t.allow("a"), (True, 9))


class ErrorHandlerTests(IsolatedAsyncioTestCase):
    def context(self, exc):
        return SimpleNamespace(error=exc, application=SimpleNamespace(bot_data={}))

    async def test_authorized_update_gets_a_coded_reply_and_logs_only_the_code(self):
        handler = er.ProductionErrorHandler(guard())
        u, ctx = update(), self.context(ValueError("https://x.invalid/?apiKey=SECRET123"))
        with self.assertLogs("zeynal-core.errors", logging.ERROR) as logs:
            entry = await handler(u, ctx)
        u.effective_message.reply_text.assert_awaited_once()
        sent = u.effective_message.reply_text.await_args.args[0]
        self.assertEqual(sent, "İşlem tamamlanamadı. Kod: HANDLER_ValueError")
        self.assertNotIn("SECRET123", " ".join(logs.output) + sent + json.dumps(entry))
        self.assertEqual(ctx.application.bot_data["last_handler_error"]["code"], "HANDLER_ValueError")

    async def test_unauthorized_or_unknown_updates_get_no_reply(self):
        for handler, u in ((er.ProductionErrorHandler(guard()), update(user=STRANGER)),
                           (er.ProductionErrorHandler(None), update()),
                           (er.ProductionErrorHandler(guard({})), update())):
            with self.subTest():
                with self.assertLogs("zeynal-core.errors", logging.ERROR):
                    await handler(u, self.context(RuntimeError("X")))
                u.effective_message.reply_text.assert_not_awaited()

    async def test_failed_notice_is_recorded_and_never_loops_or_raises(self):
        handler = er.ProductionErrorHandler(guard())
        u = update()
        u.effective_message.reply_text.side_effect = ConnectionError("down")
        ctx = self.context(ValueError("ORIGINAL_FAILURE_CODE"))
        with self.assertLogs("zeynal-core.errors", logging.ERROR) as logs:
            entry = await handler(u, ctx)
        self.assertEqual(entry["code"], "ORIGINAL_FAILURE_CODE")
        self.assertEqual(entry["secondary_code"], "TELEGRAM_ERROR_REPLY_ConnectionError")
        self.assertEqual(u.effective_message.reply_text.await_count, 1)
        self.assertEqual(len(logs.output), 2)

    async def test_the_same_error_ten_times_gives_one_log_line_and_one_reply(self):
        handler = er.ProductionErrorHandler(guard())
        u = update()
        with self.assertLogs("zeynal-core.errors", logging.ERROR) as logs:
            for _ in range(10):
                await handler(u, self.context(ValueError("REPEATED_FAILURE")))
        self.assertEqual(len(logs.output), 1)
        self.assertEqual(u.effective_message.reply_text.await_count, 1)


class AnalyzeOutcomeTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.main = load_main()

    def snapshot(self):
        return dict(league="NBA", fixture_id="F1", prediction=dict(home=110.0, away=105.0))

    async def run_command(self, result, *, reply=None, raise_exc=None):
        message = SimpleNamespace(text="/analyze NBA 2026-12-27 Detroit Pistons vs Chicago Bulls",
                                  reply_text=AsyncMock(side_effect=reply))
        u = SimpleNamespace(message=message, effective_message=message, effective_chat=SimpleNamespace(id=CHAT),
                            effective_user=SimpleNamespace(id=OWNER), update_id=1)

        async def analyze(*_):
            if raise_exc:
                raise raise_exc
            return deepcopy(result)
        ctx = SimpleNamespace(application=SimpleNamespace(bot_data={
            "verified_analysis_service": SimpleNamespace(analyze=analyze)}))
        return u, ctx

    async def test_failed_delivery_after_a_new_seal_keeps_both_results_apart(self):
        result = dict(status="ANALYSIS_OK", new_record=True, html="x", snapshot=self.snapshot())
        u, ctx = await self.run_command(result)
        delivered = []

        async def failing_reply(_u, _c, report, _s):
            delivered.append(deepcopy(report))
            raise ValueError("TELEGRAM_SNAPSHOT_COMMIT_NOT_VERIFIED")
        with patch.object(self.main, "reply_analysis", failing_reply), \
                patch("hybrid_engine.second_source_shadow.shadow_line", return_value=None), \
                self.assertLogs("zeynal-core.errors", logging.ERROR):
            await self.main.analyze_command(u, ctx)
        outcome = ctx.application.bot_data["last_analysis_outcome"]["NBA"]
        self.assertEqual((outcome["seal_result"], outcome["delivery_result"], outcome["delivery_code"]),
                         ("NEW", "FAILED", "TELEGRAM_SNAPSHOT_COMMIT_NOT_VERIFIED"))
        u.message.reply_text.assert_awaited_once()
        self.assertEqual(u.message.reply_text.await_args.args[0],
                         "Tahmin mühürlendi ve arşivde. Telegram yanıtı tamamlanamadı. "
                         "Kod: TELEGRAM_SNAPSHOT_COMMIT_NOT_VERIFIED")
        self.assertEqual(delivered[0]["snapshot"], self.snapshot())

    async def test_a_notice_that_also_fails_is_recorded_and_nothing_is_raised(self):
        result = dict(status="ANALYSIS_OK", new_record=False, html="x", snapshot=self.snapshot())
        u, ctx = await self.run_command(result, reply=ConnectionError("down"))
        with patch.object(self.main, "reply_analysis", AsyncMock(side_effect=RuntimeError("raw text https://x"))), \
                self.assertLogs("zeynal-core.errors", logging.ERROR) as logs:
            await self.main.analyze_command(u, ctx)
        outcome = ctx.application.bot_data["last_analysis_outcome"]["NBA"]
        self.assertEqual(outcome["seal_result"], "EXISTING")
        self.assertEqual(outcome["delivery_code"], "TELEGRAM_DELIVERY_RuntimeError")
        self.assertEqual(outcome["secondary_code"], "TELEGRAM_ERROR_REPLY_ConnectionError")
        self.assertNotIn("https://x", " ".join(logs.output))
        self.assertEqual(u.message.reply_text.await_count, 1)

    async def test_ten_failed_deliveries_send_one_notice(self):
        result = dict(status="ABSTAIN", html="Analiz kaydedilmedi.")
        u, ctx = await self.run_command(result)
        with patch.object(self.main, "reply_analysis", AsyncMock(side_effect=ValueError("TELEGRAM_MESSAGE_BUDGET"))), \
                self.assertLogs("zeynal-core.errors", logging.ERROR) as logs:
            for _ in range(10):
                await self.main.analyze_command(u, ctx)
        self.assertEqual(u.message.reply_text.await_count, 1)
        self.assertEqual(len(logs.output), 1)
        self.assertEqual(ctx.application.bot_data["last_analysis_outcome"]["NBA"]["seal_result"], "NONE")

    async def test_accepted_delivery_is_recorded_as_bot_api_accepted_only(self):
        result = dict(status="ANALYSIS_OK", new_record=True, html="x", snapshot=self.snapshot())
        u, ctx = await self.run_command(result)
        seen_during_reply = []

        async def reply(_u, context, _r, _s):
            # Acceptance may only be recorded after the Bot API call has returned.
            seen_during_reply.append(deepcopy(context.application.bot_data.get("last_analysis_outcome")))
        with patch.object(self.main, "reply_analysis", reply), \
                patch("hybrid_engine.second_source_shadow.shadow_line", return_value=None):
            await self.main.analyze_command(u, ctx)
        outcome = ctx.application.bot_data["last_analysis_outcome"]["NBA"]
        self.assertEqual((outcome["seal_result"], outcome["delivery_result"]), ("NEW", "BOT_API_ACCEPTED"))
        self.assertNotIn("delivery_code", outcome)
        self.assertEqual(seen_during_reply, [None])

    async def test_a_service_error_is_unverified_and_never_reports_a_delivery(self):
        u, ctx = await self.run_command(None, raise_exc=OSError("boom"))
        await self.main.analyze_command(u, ctx)
        outcome = ctx.application.bot_data["last_analysis_outcome"]["NBA"]
        self.assertEqual((outcome["seal_result"], outcome["delivery_result"]), ("UNVERIFIED", "NOT_SENT_ANALYSIS_ERROR"))


class PreSealFailureTests(IsolatedAsyncioTestCase):
    """A source failure before the commit: real service and ledger, no row is written."""

    async def test_source_failure_before_commit_writes_no_row(self):
        from live_analysis_ledger import LiveAnalysisLedger
        from verified_analysis import VerifiedAnalyzeService
        main = load_main()

        def failing_fetch(provider, url):
            raise OSError("network down")
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "ledger.sqlite"
            service = VerifiedAnalyzeService(LiveAnalysisLedger(path), failing_fetch)
            message = SimpleNamespace(text="/analyze NBA 2026-12-27 Detroit Pistons vs Chicago Bulls",
                                      reply_text=AsyncMock())
            u = SimpleNamespace(message=message, effective_message=message,
                                effective_chat=SimpleNamespace(id=CHAT), update_id=1)
            ctx = SimpleNamespace(application=SimpleNamespace(bot_data={"verified_analysis_service": service}))
            with patch.object(main, "reply_analysis", AsyncMock()):
                await main.analyze_command(u, ctx)
            import sqlite3
            with sqlite3.connect(path) as db:
                rows = db.execute("SELECT COUNT(*) FROM live_analysis_snapshots").fetchone()[0]
        self.assertEqual(rows, 0)
        self.assertIn(ctx.application.bot_data["last_analysis_outcome"]["NBA"]["seal_result"], ("NONE", "UNVERIFIED"))


class RuntimeViewTests(TestCase):
    def test_runtime_view_shows_guard_summary_outcomes_and_no_identifiers(self):
        state = {"access_guard": guard(), "last_analysis_outcome": {"NBA": {"seal_result": "NEW"}},
                 "last_handler_error": {"code": "HANDLER_ValueError"}}
        view = describe(state)
        self.assertEqual(view["access_guard"]["status"], ag.STATUS_ACTIVE)
        self.assertEqual(view["last_analysis_outcome"]["NBA"]["seal_result"], "NEW")
        self.assertEqual(view["last_handler_error"]["code"], "HANDLER_ValueError")
        text = json.dumps(view)
        self.assertNotIn(str(OWNER), text)
        self.assertNotIn(str(OTHER_CHAT), text)
        self.assertEqual(describe({})["access_guard"], {"status": "NOT_INSTALLED"})


class DeployPrecheckTests(TestCase):
    def test_secret_names_are_checked_in_both_modes_before_anything_changes(self):
        text = (ROOT / ".github/workflows/fly-existing-machine-deploy.yml").read_text()
        start = text.index("- name: Require access-guard secret names before changing anything")
        step = text[start:text.index("\n      - name:", start + 1)]
        self.assertLess(start, text.index("- name: Require existing recoverable volume snapshot"))
        self.assertLess(start, text.index("- name: Build and push versioned Docker image"))
        self.assertLess(start, text.index("- name: Update only the existing volume-attached machine"))
        self.assertNotIn("\n        if:", step)                      # runs in CHECK_ONLY and DEPLOY
        self.assertIn("flyctl secrets list --app zeynal-bot-core --json", step)
        self.assertIn("ZEYNAL_ALLOWED_USER_IDS", step)
        self.assertIn("ZEYNAL_ALLOWED_CHAT_IDS", step)
        self.assertIn("set -euo pipefail", step)
        self.assertNotIn("Digest", step)
        self.assertNotIn("cat /tmp/zeynal-secret-names.json", step)
        self.assertNotIn("flyctl secrets set", text)
        self.assertNotIn("flyctl secrets unset", text)

    def test_the_names_match_the_guard(self):
        text = (ROOT / ".github/workflows/fly-existing-machine-deploy.yml").read_text()
        self.assertIn(ag.USERS_ENV, text)
        self.assertIn(ag.CHATS_ENV, text)
