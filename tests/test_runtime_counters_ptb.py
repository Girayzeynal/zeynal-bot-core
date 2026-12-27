"""PR-5 through a real python-telegram-bot Application (python-telegram-bot>=21,<22).

The owner sees the per-process counters in /test runtime; a stranger sees nothing, and the access
guard stops a stranger's /analyze before the handler, so it never reaches the counters.
"""
import json
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock

from telegram import Update
from telegram.ext import Application, CommandHandler

from hybrid_engine import access_guard as ag
from hybrid_engine import error_reporting as er
from hybrid_engine import runtime_identity as ri
from tests.test_access_guard_ptb import DATE, ENV, OWNER, STRANGER, BotAPIDouble, load_main

ANALYZE = "/analyze NBA 2026-11-11 SH vs Synthetic Bears"


class RuntimeCountersDispatchTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.main = load_main()
        self.api = BotAPIDouble()
        self.app = Application.builder().token("123456:SYNTHETIC_ONLY").request(self.api).build()
        report = dict(status="ABSTAIN", preflight=dict(stage="TIME", reason="FIXTURE_NOT_SCHEDULED"), html="X")
        self.app.bot_data["verified_analysis_service"] = SimpleNamespace(analyze=AsyncMock(return_value=report))
        ri.install(self.app.bot_data)                     # as build_app()
        from hybrid_engine.production_parity import runtime_command
        self.app.add_handler(CommandHandler("analyze", self.main.analyze_command))
        self.app.add_handler(CommandHandler("test", runtime_command))
        er.install(self.app, ag.install(self.app, ENV))
        await self.app.initialize()
        self.addAsyncCleanup(self.app.shutdown)
        self.update_id = 0

    async def send(self, text, user):
        self.update_id += 1
        body = dict(message_id=self.update_id, date=DATE, chat=dict(id=user, type="private"), text=text,
                    entities=[dict(type="bot_command", offset=0, length=len(text.split()[0]))],
                    **{"from": dict(id=user, is_bot=False, first_name="Synthetic")})
        before = len(self.api.sent())
        await self.app.process_update(Update.de_json(dict(update_id=self.update_id, message=body), self.app.bot))
        return self.api.sent()[before:]

    def counters(self, texts):
        view = json.loads("".join(texts))["analysis_counters"]
        return view, view["total"]

    async def test_owner_sees_process_counters_and_stranger_sees_and_counts_nothing(self):
        await self.send(ANALYZE, OWNER)
        self.assertEqual(await self.send(ANALYZE, STRANGER), [])
        self.assertEqual(await self.send("/test runtime", STRANGER), [])
        texts = await self.send("/test runtime", OWNER)
        self.assertTrue(texts)
        view, total = self.counters(texts)
        self.assertEqual(view["scope"], "PROCESS_MEMORY_RESETS_ON_RESTART")
        self.assertIn("süreç içi sayaç", view["label"])
        self.assertIn("kalıcı değildir", view["label"])
        self.assertEqual(view["process"]["boot_id"], self.app.bot_data["runtime_counters"].boot_id)
        # Only the owner's request reached the handler.
        self.assertEqual((total["requests"], total["abstain_by_category"]["ZAMAN"]), (1, 1))
        self.assertEqual(total["requests"], sum(total["outcomes"].values()))
