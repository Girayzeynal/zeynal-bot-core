"""Faz 2.1: owner-only alerts, throttling, structured log lines and the polling watchdog (fake bot, no PTB)."""
import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase

from hybrid_engine import ops_alerts as ops

ROOT = Path(__file__).resolve().parents[1]
ENV = {"ZEYNAL_ALLOWED_USER_IDS": "11,22", "ZEYNAL_ALLOWED_CHAT_IDS": "11,-1001234", "ZEYNAL_RELEASE_SHA": "a" * 40}


class Bot:
    def __init__(self, fail=False):
        self.messages, self.fail = [], fail

    async def send_message(self, chat_id, text, disable_web_page_preview=None):
        if self.fail:
            raise RuntimeError("synthetic Telegram failure")
        self.messages.append((chat_id, text))


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def alerts(bot=None, chats=(11,), clock=None):
    return ops.OpsAlerts(bot or Bot(), chats, release="aaaaaaaa", clock=clock or Clock(), wall=lambda: 1798457400)


def app(running=True, updater_running=True, bot_data=None):
    return SimpleNamespace(running=running, updater=SimpleNamespace(running=updater_running),
                           bot_data={} if bot_data is None else bot_data)


class OwnerChatTests(TestCase):
    def test_only_ids_allowed_as_both_user_and_chat_and_positive(self):
        self.assertEqual(ops.owner_chats(ENV), frozenset({11}))

    def test_a_chat_not_allowed_as_a_user_and_negative_ids_are_never_owner_chats(self):
        env = {"ZEYNAL_ALLOWED_USER_IDS": "11,-5", "ZEYNAL_ALLOWED_CHAT_IDS": "11,33,-5"}
        self.assertEqual(ops.owner_chats(env), frozenset({11}))

    def test_missing_or_malformed_lists_mean_no_owner_chat(self):
        self.assertEqual(ops.owner_chats({}), frozenset())
        self.assertEqual(ops.owner_chats({**ENV, "ZEYNAL_ALLOWED_CHAT_IDS": "11,x"}), frozenset())
        self.assertEqual(ops.owner_chats({**ENV, "ZEYNAL_ALLOWED_CHAT_IDS": "-1001234"}), frozenset())

    def test_release_is_shortened(self):
        self.assertEqual(ops._release(ENV), "aaaaaaaa")
        self.assertEqual(ops._release({}), "UNKNOWN")


class AlertTests(IsolatedAsyncioTestCase):
    async def test_alert_logs_one_structured_line_then_sends_to_the_owner(self):
        bot = Bot()
        with self.assertLogs("zeynal-core.ops", "WARNING") as logs:
            out = await alerts(bot).alert("BOT_STARTED")
        self.assertEqual(out, "SENT")
        line = json.loads(logs.records[0].getMessage())
        self.assertEqual(line, dict(event="ops_alert", code="BOT_STARTED", release="aaaaaaaa", utc=1798457400, recipients=1))
        self.assertEqual(len(bot.messages), 1)
        chat, text = bot.messages[0]
        self.assertEqual(chat, 11)
        self.assertEqual(text, "Zeynal başlatıldı · release aaaaaaaa\n28.12.2026 14:30 TSİ")

    async def test_same_code_is_throttled_for_an_hour_but_still_logged(self):
        bot, clock = Bot(), Clock()
        a = alerts(bot, clock=clock)
        self.assertEqual(await a.alert("POLLING_STOPPED"), "SENT")
        clock.now += ops.THROTTLE_SECONDS - 1
        with self.assertLogs("zeynal-core.ops", "WARNING"):
            self.assertEqual(await a.alert("POLLING_STOPPED"), "THROTTLED")
        self.assertEqual(await a.alert("POLLING_RECOVERED"), "SENT")       # another code is not throttled
        clock.now += 1
        self.assertEqual(await a.alert("POLLING_STOPPED"), "SENT")
        self.assertEqual((len(bot.messages), a.suppressed), (3, 1))

    async def test_no_owner_chat_sends_nothing(self):
        bot = Bot()
        self.assertEqual(await alerts(bot, chats=()).alert("BOT_STARTED"), "NO_OWNER_CHAT")
        self.assertEqual(bot.messages, [])

    async def test_a_send_failure_is_logged_and_never_raises(self):
        a = alerts(Bot(fail=True))
        with self.assertLogs("zeynal-core.ops", "ERROR") as logs:
            self.assertEqual(await a.alert("BOT_STARTED"), "SEND_FAILED")
        self.assertEqual(json.loads(logs.records[-1].getMessage()),
                         dict(event="ops_alert_send_failed", code="BOT_STARTED", error_type="RuntimeError"))
        self.assertEqual(a.failed, 1)

    async def test_a_hanging_send_times_out(self):
        class Slow(Bot):
            async def send_message(self, **kw):
                await asyncio.sleep(3600)
        original = ops.SEND_TIMEOUT_SECONDS
        ops.SEND_TIMEOUT_SECONDS = 0.01
        try:
            with self.assertLogs("zeynal-core.ops", "ERROR"):
                self.assertEqual(await alerts(Slow()).alert("BOT_STARTED"), "SEND_FAILED")
        finally:
            ops.SEND_TIMEOUT_SECONDS = original


class WatchdogTests(IsolatedAsyncioTestCase):
    async def test_polling_stop_and_recovery_alert_once_each(self):
        bot, state = Bot(), {}
        a, x = alerts(bot), app()
        await ops.watchdog_step(x, a, state)
        self.assertEqual(bot.messages, [])
        x.updater.running = False
        await ops.watchdog_step(x, a, state)
        await ops.watchdog_step(x, a, state)                               # still stopped: no repeat
        self.assertEqual(a.suppressed, 0)                                  # not even a throttled attempt
        x.updater.running = True
        await ops.watchdog_step(x, a, state)
        self.assertEqual([t.split("\n")[0] for _, t in bot.messages],
                         [ops.MESSAGES["POLLING_STOPPED"], ops.MESSAGES["POLLING_RECOVERED"]])

    async def test_stopped_application_or_missing_updater_counts_as_stopped(self):
        self.assertFalse(ops.polling_alive(app(running=False)))
        self.assertFalse(ops.polling_alive(SimpleNamespace(running=True, updater=None)))
        self.assertTrue(ops.polling_alive(app()))

    async def test_each_failed_result_poll_alerts_once(self):
        bot, state = Bot(), {}
        a, x = alerts(bot), app()
        x.bot_data["last_verified_result_poll"] = dict(status="FAILED", error_type="OSError", completed_at_utc=1)
        await ops.watchdog_step(x, a, state)
        await ops.watchdog_step(x, a, state)                               # same poll result: no repeat
        self.assertEqual(a.suppressed, 0)
        x.bot_data["last_verified_result_poll"] = dict(status="CHECKED", completed_at_utc=2)
        await ops.watchdog_step(x, a, state)
        self.assertEqual([t.split("\n")[0] for _, t in bot.messages],
                         ["Zeynal uyarısı: doğrulanmış sonuç yoklaması başarısız (OSError)."])

    async def test_an_ended_result_task_alerts_once_and_a_cancelled_one_never(self):
        async def crash():
            raise RuntimeError("x")
        ended = asyncio.create_task(crash())
        await asyncio.gather(ended, return_exceptions=True)
        bot, state = Bot(), {}
        a, x = alerts(bot), app()
        await ops.watchdog_step(x, a, state, ended)
        await ops.watchdog_step(x, a, state, ended)
        self.assertEqual((len(bot.messages), a.suppressed), (1, 0))
        cancelled = asyncio.create_task(asyncio.sleep(3600))
        cancelled.cancel()
        await asyncio.gather(cancelled, return_exceptions=True)
        other_bot = Bot()
        await ops.watchdog_step(x, alerts(other_bot), {}, cancelled)
        self.assertEqual(other_bot.messages, [])

    async def test_the_loop_survives_a_failing_step(self):
        calls = []

        async def broken(*args):
            calls.append(1)
            raise ValueError("synthetic")
        original = ops.watchdog_step
        ops.watchdog_step = broken
        try:
            with self.assertLogs("zeynal-core.ops", "ERROR"):
                task = asyncio.create_task(ops.watchdog(app(), alerts(), interval=0))
                for _ in range(1000):                                      # bounded: never hangs
                    if len(calls) >= 3 or task.done():
                        break
                    await asyncio.sleep(0)
                self.assertFalse(task.done())                              # still running after errors
                self.assertGreaterEqual(len(calls), 3)
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        finally:
            ops.watchdog_step = original
        self.assertTrue(task.cancelled())

    async def test_start_sends_the_startup_notice_and_returns_a_cancellable_task(self):
        bot = Bot()
        x = SimpleNamespace(bot=bot, running=True, updater=SimpleNamespace(running=True), bot_data={})
        task = await ops.start(x, None, ENV)
        self.assertIsInstance(x.bot_data["ops_alerts"], ops.OpsAlerts)
        self.assertEqual(bot.messages[0][1].split("\n")[0], "Zeynal başlatıldı · release aaaaaaaa")
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        self.assertTrue(task.cancelled())


class SecondCopyTests(IsolatedAsyncioTestCase):
    """31.12.2026: an old machine polled with the same token; the updater stayed "running" and nobody was told."""

    def errors(self, clock):
        return ops.PollingErrors(clock=clock)

    async def test_repeated_conflicts_alert_once_per_hour(self):
        Conflict = type("Conflict", (Exception,), {})
        clock, bot = Clock(), Bot()
        errors = self.errors(clock)
        x, a, state = app(bot_data={"polling_errors": errors}), alerts(bot, clock=clock), {}
        for _ in range(2):
            errors(Conflict("x"))
        await ops.watchdog_step(x, a, state)
        self.assertEqual(bot.messages, [])                            # a release replacing the old one
        errors(Conflict("x"))
        await ops.watchdog_step(x, a, state); await ops.watchdog_step(x, a, state)
        self.assertEqual(len(bot.messages), 1)
        self.assertIn("ikinci bir kopya var (3 çakışma / 5 dk)", bot.messages[0][1])
        clock.now += ops.CONFLICT_WINDOW_SECONDS + 1
        self.assertEqual(errors.recent_conflicts(), 0)

    async def test_other_errors_are_logged_by_class_only_and_never_counted(self):
        errors = self.errors(Clock())
        with self.assertLogs("zeynal-core.ops", "ERROR") as logs:
            errors(ValueError("https://api.telegram.org/botSECRET/getUpdates"))
        self.assertEqual(errors.recent_conflicts(), 0)
        self.assertNotIn("SECRET", logs.records[0].getMessage())


class WiringTests(TestCase):
    def test_production_entry_point_starts_and_cancels_the_watchdog(self):
        source = (ROOT / "main.py").read_text(encoding="utf-8")
        body = source[source.index("async def main_async"):source.index("def main():")]
        start = body.index("ops_task = await start_ops_alerts(app, verified_result_task)")
        self.assertLess(body.index("await app.updater.start_polling(error_callback=app.bot_data[\"polling_errors\"])"), start)          # after polling starts
        self.assertLess(start, body.index("await scheduler_task"))
        self.assertIn("ops_task.cancel()", body[body.index("finally:"):])

    def test_module_makes_no_data_or_archive_calls(self):
        source = (ROOT / "hybrid_engine/ops_alerts.py").read_text(encoding="utf-8")
        for word in ("fetch", "sqlite", "ledger", "requests", "aiohttp", "urlopen"):
            self.assertNotIn(word, source)
