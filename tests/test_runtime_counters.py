"""PR-5 (matrix 1.2): per-process /analyze counters shown by /test runtime.

Memory only and reset on restart; one outcome per request (outcomes add up to requests); a failed
Telegram reply is counted separately and never as an analysis error; ABSTAIN reasons are classified
by a pinned table and anything unlisted is SINIFLANAMADI.
"""
import asyncio
import importlib
import os
import threading
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, patch

from hybrid_engine import runtime_counters as rc
from hybrid_engine import runtime_identity as ri

ROOT = Path(__file__).resolve().parents[1]
COMMAND = "/analyze NBA 2026-11-11 SH vs Synthetic Bears"


def preflight(stage, reason):
    return dict(status="ABSTAIN", preflight=dict(status="ABSTAIN", stage=stage, reason=reason), html="x")


class ClassificationTests(TestCase):
    def test_outcomes(self):
        self.assertEqual(rc.classify(dict(status="ANALYSIS_OK", new_record=True, snapshot={})), ("NEW_FORECAST", None))
        self.assertEqual(rc.classify(dict(status="ANALYSIS_OK", new_record=False, snapshot={})), ("ARCHIVE_SHOWN", None))
        self.assertEqual(rc.classify(dict(status="ABSTAIN", archived_snapshot=True, snapshot={}, new_record=False,
                                          preflight=dict(stage="TIME"))), ("ARCHIVE_SHOWN", None))
        self.assertEqual(rc.classify(dict(status="SOMETHING_NEW")), ("HANDLER_ERROR", None))
        self.assertEqual(rc.classify(None), ("HANDLER_ERROR", None))

    def test_every_pinned_reason_stage_and_code(self):
        for reason, category in rc.REASON_CATEGORY.items():
            with self.subTest(reason=reason):
                self.assertEqual(rc.abstain_category(preflight("FIXTURE", reason)), category)
        for stage, category in rc.STAGE_CATEGORY.items():
            with self.subTest(stage=stage):
                self.assertEqual(rc.abstain_category(preflight(stage, "SOME_OTHER_REASON")), category)
        for code, category in rc.CODE_CATEGORY.items():
            with self.subTest(code=code):
                self.assertEqual(rc.abstain_category(dict(status="ABSTAIN", html="Analiz kaydedilmedi. " + code)),
                                 category)

    def test_the_table_is_what_was_agreed(self):
        self.assertEqual(rc.ABSTAIN_CATEGORIES, ("ZAMAN", "KAYNAK", "MODEL_KAPISI", "ARSIV", "SINIFLANAMADI"))
        self.assertEqual(rc.STAGE_CATEGORY, {
            "TIME": "ZAMAN", "PROVIDER": "KAYNAK", "SEASON_PARTICIPANTS": "KAYNAK", "TEAM_IDENTITY": "KAYNAK",
            "FIXTURE": "KAYNAK", "HISTORY": "KAYNAK", "LEAGUE": "MODEL_KAPISI", "MODEL_INPUTS": "MODEL_KAPISI"})

    def test_reason_wins_over_stage_and_unknowns_are_never_pushed_into_a_category(self):
        self.assertEqual(rc.abstain_category(preflight("HISTORY", "INSUFFICIENT_VERIFIED_HISTORY")), "MODEL_KAPISI")
        self.assertEqual(rc.abstain_category(preflight("HISTORY", "SOURCE_NETWORK_ERROR")), "KAYNAK")
        self.assertEqual(rc.abstain_category(preflight("NEW_STAGE", "NEW_REASON")), "SINIFLANAMADI")
        self.assertEqual(rc.abstain_category(dict(status="ABSTAIN", html="unknown text")), "SINIFLANAMADI")
        both = dict(status="ABSTAIN", html="LEAGUE_MODEL_NOT_CONFIGURED ARCHIVE_UNAVAILABLE")
        self.assertEqual(rc.abstain_category(both), "SINIFLANAMADI")

    def test_archive_integrity_failure_after_tipoff_is_archive_not_time(self):
        report = preflight("TIME", "FIXTURE_ALREADY_STARTED_OR_COMPLETED")
        self.assertEqual(rc.abstain_category(report), "ZAMAN")
        unverified = dict(report, html="Maç başladı/bitti; ... ARCHIVED_SNAPSHOT_UNVERIFIED")
        self.assertEqual(rc.abstain_category(unverified), "ARSIV")
        not_found = dict(report, html="... ARCHIVED_SNAPSHOT_NOT_FOUND")
        self.assertEqual(rc.abstain_category(not_found), "ZAMAN")

    def test_league_keys(self):
        for value, key in (("NBA", "NBA"), ("nba", "NBA"), ("EL", "EUROLEAGUE"), ("EUROCUP", "EUROCUP"),
                           ("ABA", "OTHER"), (None, "OTHER"), ("", "OTHER")):
            with self.subTest(value=value):
                self.assertEqual(rc.league_key(value), key)


class CounterTests(TestCase):
    def test_latency_buckets_and_max(self):
        counters = rc.RuntimeCounters()
        for seconds in (0.2, 45.123, 0.99, 1.0, 2.5, 5, 20):          # the maximum is not the last value
            counters.record("NBA", "NEW_FORECAST", service_seconds=seconds, total_seconds=seconds)
        total = counters.summary()["total"]["latency_seconds"]["total"]
        self.assertEqual(total["buckets"], {"<1s": 2, "1-3s": 2, "3-10s": 1, "10-30s": 1, ">=30s": 1})
        self.assertEqual(total["max_seconds"], 45.123)

    def test_outcomes_add_up_and_unknown_inputs_are_kept_visible(self):
        counters = rc.RuntimeCounters()
        counters.record("NBA", "ABSTAIN", category="ZAMAN")
        counters.record("NBA", "ABSTAIN", category="NOT_A_CATEGORY")
        counters.record("EL", "NOT_AN_OUTCOME")
        counters.record(None, "PARAMETER_ERROR")
        summary = counters.summary()
        total = summary["total"]
        self.assertEqual(total["requests"], sum(total["outcomes"].values()))
        self.assertEqual(total["abstain_by_category"]["SINIFLANAMADI"], 1)
        self.assertEqual(total["outcomes"]["HANDLER_ERROR"], 1)
        self.assertEqual(sorted(summary["by_league"]), ["EUROLEAGUE", "NBA", "OTHER"])
        self.assertEqual(total["outcomes"]["ABSTAIN"], sum(total["abstain_by_category"].values()))

    def test_league_section_is_compact_and_matches_the_total(self):
        counters = rc.RuntimeCounters()
        counters.record("NBA", "NEW_FORECAST", total_seconds=2)
        counters.record("EL", "ABSTAIN", category="KAYNAK", delivery_failed=True)
        summary = counters.summary()
        self.assertEqual(summary["by_league"], {
            "NBA": dict(requests=1, outcomes={"NEW_FORECAST": 1}, abstain_by_category={}, delivery_failures=0),
            "EUROLEAGUE": dict(requests=1, outcomes={"ABSTAIN": 1}, abstain_by_category={"KAYNAK": 1},
                               delivery_failures=1)})
        self.assertEqual(summary["total"]["requests"], 2)
        self.assertEqual(summary["total"]["delivery_failures"], 1)
        self.assertEqual(summary["total"]["latency_seconds"]["total"]["buckets"]["1-3s"], 1)

    def test_every_update_and_read_holds_the_lock(self):
        counters = rc.RuntimeCounters()
        events = []
        real = counters._lock

        class Recording:
            def __enter__(self):
                real.acquire()
                events.append("enter")

            def __exit__(self, *exc):
                events.append("exit")
                real.release()
        counters._lock = Recording()
        original = counters._leagues

        class Guarded(dict):
            def setdefault(self, *args):
                assert events and events[-1] == "enter", "league table touched outside the lock"
                return super().setdefault(*args)
        counters._leagues = Guarded(original)
        counters.record("NBA", "NEW_FORECAST")
        counters.record("EL", "ABSTAIN", category="ZAMAN")
        counters.summary()
        self.assertEqual(events, ["enter", "exit"] * 3)

    def test_concurrent_threads_count_exactly(self):
        counters = rc.RuntimeCounters()

        def work():
            for _ in range(500):
                counters.record("NBA", "NEW_FORECAST", total_seconds=0.1)
                counters.record("EUROLEAGUE", "ABSTAIN", category="KAYNAK", delivery_failed=True)
        threads = [threading.Thread(target=work) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        total = counters.summary()["total"]
        self.assertEqual(total["requests"], 8000)
        self.assertEqual((total["outcomes"]["NEW_FORECAST"], total["abstain_by_category"]["KAYNAK"],
                          total["delivery_failures"]), (4000, 4000, 4000))
        self.assertEqual(total["latency_seconds"]["total"]["buckets"]["<1s"], 4000)

    def test_a_new_process_starts_from_zero_with_a_new_identity_and_clock(self):
        clock = [1_800_000_000]
        first = rc.RuntimeCounters(clock=lambda: clock[0])
        first.record("NBA", "NEW_FORECAST")
        clock[0] += 9000
        self.assertEqual(first.summary()["uptime_hours"], 2.5)
        self.assertIn("yeniden başlatmadan beri 2.5 saat", first.summary()["label"])
        second = rc.RuntimeCounters(clock=lambda: clock[0])            # restart
        summary = second.summary()
        self.assertEqual(summary["total"]["requests"], 0)
        self.assertEqual(summary["by_league"], {})
        self.assertEqual(summary["uptime_hours"], 0.0)
        self.assertNotEqual(second.boot_id, first.boot_id)
        self.assertEqual(summary["process"], dict(boot_id=second.boot_id, pid=os.getpid(),
                                                  started_at_utc=clock[0]))
        self.assertEqual(summary["scope"], "PROCESS_MEMORY_RESETS_ON_RESTART")
        self.assertTrue(summary["label"].startswith("süreç içi sayaç"))
        self.assertTrue(summary["label"].endswith("kalıcı değildir"))

    def test_memory_only(self):
        import ast
        tree = ast.parse((ROOT / "hybrid_engine/runtime_counters.py").read_text(encoding="utf-8"))
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                imported.add(node.module)
            elif isinstance(node, ast.Call) and getattr(node.func, "id", None) == "open":
                self.fail("runtime_counters must not open files")
        # No file, database or path module: the counters cannot be written anywhere.
        self.assertEqual(imported, {"os", "threading", "time", "uuid", "core.league_identity"})


class RuntimeViewTests(TestCase):
    def test_test_runtime_shows_process_scoped_counters(self):
        state = {}
        ri.install(state)
        counters = state["runtime_counters"]
        counters.record("NBA", "NEW_FORECAST", total_seconds=1.5)
        view = ri.describe(state)["analysis_counters"]
        self.assertEqual(view["scope"], "PROCESS_MEMORY_RESETS_ON_RESTART")
        self.assertIn("süreç içi sayaç", view["label"])
        self.assertEqual(view["process"]["boot_id"], counters.boot_id)
        self.assertEqual(view["total"]["outcomes"]["NEW_FORECAST"], 1)
        ri.install(state)                                              # installing again keeps the counts
        self.assertIs(state["runtime_counters"], counters)
        self.assertEqual(ri.describe({})["analysis_counters"], dict(status="NOT_INSTALLED"))


class HandlerCountingTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        with patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "123456:SYNTHETIC_ONLY"}):
            self.main = importlib.import_module("main")
        self.bot_data = {"production_premium_ui_enabled": True}
        ri.install(self.bot_data)

    def total(self):
        return self.bot_data["runtime_counters"].summary()["total"]

    async def send(self, text, service=None, reply=None):
        if service is not None:
            self.bot_data["verified_analysis_service"] = service
        sent = []

        async def default_reply(value, **kwargs):
            sent.append(value)
        message = SimpleNamespace(text=text, reply_text=reply or default_reply)
        update = SimpleNamespace(message=message, effective_message=message,
                                 effective_chat=SimpleNamespace(id=7), effective_user=SimpleNamespace(id=7))
        await self.main.analyze_command(update, SimpleNamespace(application=SimpleNamespace(bot_data=self.bot_data)))
        return sent

    async def test_parameter_error_service_error_and_missing_service(self):
        await self.send("/analyze")

        async def boom(*args, **kwargs):
            raise RuntimeError("down")
        await self.send(COMMAND, service=SimpleNamespace(analyze=boom))
        self.bot_data.pop("verified_analysis_service")
        await self.send(COMMAND)
        total = self.total()
        self.assertEqual(total["outcomes"]["PARAMETER_ERROR"], 1)
        self.assertEqual(total["outcomes"]["ANALYSIS_ERROR"], 1)
        self.assertEqual(total["abstain_by_category"]["MODEL_KAPISI"], 1)
        self.assertEqual(total["requests"], 3)
        self.assertEqual(total["delivery_failures"], 0)
        self.assertEqual(self.bot_data["runtime_counters"].summary()["by_league"]["OTHER"]["requests"], 1)

    async def test_failed_reply_is_a_delivery_failure_not_an_analysis_error(self):
        report = dict(status="ABSTAIN", html="Bu lig için ... LEAGUE_MODEL_NOT_CONFIGURED")
        service = SimpleNamespace(analyze=AsyncMock(return_value=report))
        with patch.object(self.main, "reply_analysis", AsyncMock(side_effect=TimeoutError())), \
                patch.object(self.main, "report_delivery_failure", AsyncMock()):
            await self.send(COMMAND, service=service)
        total = self.total()
        self.assertEqual((total["delivery_failures"], total["outcomes"]["ANALYSIS_ERROR"],
                          total["abstain_by_category"]["MODEL_KAPISI"]), (1, 0, 1))
        self.assertEqual(total["latency_seconds"]["service"]["max_seconds"] is not None, True)

    async def test_counting_failure_never_blocks_the_reply(self):
        sent = []

        async def reply(value, **kwargs):
            sent.append(value)
        message = SimpleNamespace(text="/analyze", reply_text=reply)
        with self.assertLogs("zeynal-core", level="WARNING") as logs:
            await self.main.analyze_command(SimpleNamespace(message=message, effective_message=message),
                                            SimpleNamespace(application=SimpleNamespace(bot_data=None)))
        self.assertTrue(sent)
        self.assertIn("Runtime counter not recorded", logs.output[0])

    async def test_concurrent_requests_are_all_counted(self):
        report = dict(status="ABSTAIN", preflight=dict(stage="TIME", reason="FIXTURE_NOT_SCHEDULED"), html="x")

        async def analyze(*args):
            await asyncio.sleep(0)
            return dict(report)
        await asyncio.gather(*[self.send(COMMAND, service=SimpleNamespace(analyze=analyze)) for _ in range(40)])
        total = self.total()
        self.assertEqual((total["requests"], total["abstain_by_category"]["ZAMAN"]), (40, 40))


class RealServiceCountingTests(IsolatedAsyncioTestCase):
    """Outcomes and ABSTAIN categories from reports of the real analysis service."""

    async def asyncSetUp(self):
        self.stack = ExitStack()
        self.addAsyncCleanup(self.close)
        tmp = Path(self.stack.enter_context(TemporaryDirectory()))
        self.stack.enter_context(patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "123456:SYNTHETIC_ONLY",
                                                         "PREDICTION_LEDGER_DB": str(tmp / "unused.sqlite")}))
        self.main = importlib.import_module("main")
        from tests.test_play_access import NetworkBlock
        NetworkBlock().install(self.stack)
        self.tmp = tmp

    async def close(self):
        self.stack.close()

    async def run_commands(self, transform, commands):
        from tests.test_play_access import production_like_service
        from tests.test_season_archive_audit import NOW
        (self.tmp / transform.__name__).mkdir(exist_ok=True)
        bot_data = {"production_premium_ui_enabled": True,
                    "verified_analysis_service": production_like_service(self.stack, self.tmp / transform.__name__,
                                                                         None if transform is _same else transform)}
        ri.install(bot_data)
        for text in commands:
            async def reply(value, **kwargs):
                pass
            message = SimpleNamespace(text=text, reply_text=reply)
            update = SimpleNamespace(message=message, effective_message=message,
                                     effective_chat=SimpleNamespace(id=7), effective_user=SimpleNamespace(id=7))
            with patch("time.time", return_value=NOW):
                await self.main.analyze_command(update, SimpleNamespace(application=SimpleNamespace(bot_data=bot_data)))
        return bot_data["runtime_counters"].summary()

    async def test_new_then_archive_shown(self):
        summary = await self.run_commands(_same, [COMMAND, COMMAND])
        outcomes = summary["by_league"]["NBA"]["outcomes"]
        self.assertEqual((outcomes["NEW_FORECAST"], outcomes["ARCHIVE_SHOWN"]), (1, 1))

    async def test_playoff_row_is_model_gate_and_postponed_row_is_source(self):
        from tests.test_card_labels_pr3 import ServiceBehaviourTests
        playoff = ServiceBehaviourTests.scoreboard_with(None, _playoff)
        postponed = ServiceBehaviourTests.scoreboard_with(None, _postponed)
        playoff.__name__, postponed.__name__ = "playoff", "postponed"
        first = await self.run_commands(playoff, [COMMAND])
        second = await self.run_commands(postponed, [COMMAND])
        # Since Faz 2.7a the playoff copy of the target pair is a source phase conflict (KAYNAK).
        self.assertEqual(first["total"]["abstain_by_category"]["KAYNAK"], 1)
        self.assertEqual(second["total"]["abstain_by_category"]["KAYNAK"], 1)


def _same(url, receipt):
    return receipt


def _playoff(event):
    event["id"] = event["competitions"][0]["id"] = "401999999"
    event["season"] = {"year": 2027, "type": 3}
    return event


def _postponed(event):
    event["id"] = event["competitions"][0]["id"] = "401999998"
    status = {"type": {"state": "post", "completed": False, "name": "STATUS_POSTPONED"}}
    event["status"] = dict(status)
    event["competitions"][0]["status"] = status
    return event
