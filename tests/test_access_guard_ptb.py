"""PR-1 through a real python-telegram-bot Application (requirements: python-telegram-bot>=21,<22).

The Bot API is replaced by an in-process double; no network. These tests prove what the local
logic tests cannot: the group -100 guard runs before the -40 UI callbacks and every command,
ApplicationHandlerStop ends dispatch, and the error handler answers only an allowed chat.
"""
import importlib
import json
import os
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch
from types import SimpleNamespace

from telegram import Update
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, MessageHandler, TypeHandler, filters
from telegram.request import BaseRequest

from hybrid_engine import access_guard as ag
from hybrid_engine import error_reporting as er

OWNER, STRANGER, OTHER_CHAT = 111111111, 222222222, -1001234567890
ENV = {ag.USERS_ENV: str(OWNER), ag.CHATS_ENV: f"{OWNER},{OTHER_CHAT}"}
DATE = 1798329600


class BotAPIDouble(BaseRequest):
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
        elif name in ("sendMessage", "editMessageText"):
            result = dict(message_id=len(self.calls), date=DATE, chat=dict(id=OWNER, type="private"),
                          text=params.get("text", ""))
        elif name == "answerCallbackQuery":
            result = True
        else:
            raise AssertionError("Unexpected Bot API method: " + name)
        return 200, json.dumps(dict(ok=True, result=result)).encode()

    def sent(self):
        return [p.get("text") for n, p in self.calls if n in ("sendMessage", "editMessageText")]


def load_main():
    with patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "123456:SYNTHETIC_ONLY"}):
        return importlib.import_module("main")


class DispatchTests(IsolatedAsyncioTestCase):
    env = ENV

    async def asyncSetUp(self):
        self.main = load_main()
        self.api = BotAPIDouble()
        self.app = Application.builder().token("123456:SYNTHETIC_ONLY").request(self.api).build()
        self.service = SimpleNamespace(analyze=AsyncMock(return_value=dict(status="ABSTAIN", html="X")))
        self.app.bot_data["verified_analysis_service"] = self.service
        self.reached = []

        async def record(kind):
            async def callback(update, context):
                self.reached.append(kind)
            return callback
        self.app.add_handler(CommandHandler("analyze", self.main.analyze_command))
        self.app.add_handler(CallbackQueryHandler(await record("callback"), pattern=r"^zui:"), group=-40)
        self.app.add_handler(MessageHandler(filters.UpdateType.EDITED_MESSAGE, await record("edited")), group=1)
        self.app.add_handler(TypeHandler(Update, await record("any")), group=5)

        async def boom(update, context):
            raise ValueError("raw https://x.invalid/?apiKey=SECRET123")
        self.app.add_handler(CommandHandler("boom", boom))
        # The production /test runtime handler itself (production_parity registers it the same way).
        from hybrid_engine.production_parity import runtime_command
        self.app.add_handler(CommandHandler("test", runtime_command))
        self.guard = ag.install(self.app, self.env)
        er.install(self.app, self.guard)
        await self.app.initialize()
        self.addAsyncCleanup(self.app.shutdown)

    async def process(self, payload):
        await self.app.process_update(Update.de_json(dict(update_id=1, **payload), self.app.bot))

    def message(self, text, user=OWNER, chat=OWNER, kind="message"):
        chat_type = "private" if chat > 0 else "supergroup"
        body = dict(message_id=7, date=DATE, chat=dict(id=chat, type=chat_type), text=text,
                    **{"from": dict(id=user, is_bot=False, first_name="Synthetic")})
        if text.startswith("/"):
            body["entities"] = [dict(type="bot_command", offset=0, length=len(text.split()[0]))]
        if kind == "edited_message":
            body["edit_date"] = DATE + 1
        return {kind: body}

    def callback(self, user=OWNER, chat=OWNER):
        return dict(callback_query=dict(id="cb1", chat_instance="ci", data="zui:0123456789ab:summary",
                    **{"from": dict(id=user, is_bot=False, first_name="Synthetic")},
                    message=dict(message_id=7, date=DATE, chat=dict(id=chat, type="private"), text="old")))


class AllowedTests(DispatchTests):
    async def test_owner_in_allowed_chat_reaches_analyze_and_other_groups(self):
        await self.process(self.message("/analyze NBA 2026-12-27 Detroit Pistons vs Chicago Bulls"))
        self.service.analyze.assert_awaited_once()
        self.assertIn("any", self.reached)

    async def test_owner_callback_reaches_the_ui_group(self):
        await self.process(self.callback())
        self.assertIn("callback", self.reached)

    async def test_owner_in_allowed_chat_gets_the_runtime_view_without_raw_identifiers(self):
        await self.process(self.message("/test runtime"))
        sent = self.api.sent()
        self.assertTrue(sent)
        text = "\n".join(sent)
        self.assertIn('"access_guard"', text)
        self.assertIn('"status": "ACTIVE"', text)
        self.assertIn('"allowed_user_count": 1', text)
        for raw in (OWNER, STRANGER, OTHER_CHAT):
            self.assertNotIn(str(raw), text)

    async def test_owner_in_an_allowed_group_chat_passes(self):
        await self.process(self.message("/analyze NBA 2026-12-27 Detroit Pistons vs Chicago Bulls", chat=OTHER_CHAT))
        self.service.analyze.assert_awaited_once()


class RejectedTests(DispatchTests):
    def assert_nothing_happened(self):
        self.service.analyze.assert_not_awaited()
        self.assertEqual(self.reached, [])
        self.assertEqual(self.api.sent(), [])

    async def test_stranger_analyze_never_reaches_the_service_or_any_handler(self):
        await self.process(self.message("/analyze NBA 2026-12-27 Detroit Pistons vs Chicago Bulls", user=STRANGER,
                                        chat=STRANGER))
        self.assert_nothing_happened()

    async def test_stranger_test_runtime_gets_no_runtime_view(self):
        await self.process(self.message("/test runtime", user=STRANGER, chat=STRANGER))
        self.assert_nothing_happened()

    async def test_owner_test_runtime_from_a_chat_that_is_not_allowed_is_rejected(self):
        await self.process(self.message("/test runtime", chat=-100999))
        self.assert_nothing_happened()

    async def test_owner_in_a_chat_that_is_not_allowed_is_rejected(self):
        await self.process(self.message("/analyze NBA 2026-12-27 Detroit Pistons vs Chicago Bulls", chat=-100999))
        self.assert_nothing_happened()

    async def test_stranger_callback_never_reaches_the_ui_group(self):
        await self.process(self.callback(user=STRANGER, chat=STRANGER))
        self.assert_nothing_happened()

    async def test_stranger_edited_message_is_rejected(self):
        await self.process(self.message("/analyze x", user=STRANGER, chat=STRANGER, kind="edited_message"))
        self.assert_nothing_happened()

    async def test_channel_post_without_a_sender_is_rejected(self):
        await self.process(dict(channel_post=dict(message_id=7, date=DATE, chat=dict(id=OTHER_CHAT, type="channel"),
                                                  text="/analyze x")))
        self.assert_nothing_happened()

    async def test_inline_query_without_a_chat_is_rejected(self):
        await self.process(dict(inline_query=dict(id="q", query="x", offset="",
                                                  **{"from": dict(id=OWNER, is_bot=False, first_name="S")})))
        self.assert_nothing_happened()

    async def test_stranger_error_gets_no_reply(self):
        await self.process(self.message("/boom", user=STRANGER, chat=STRANGER))
        self.assert_nothing_happened()


class FailClosedTests(DispatchTests):
    env = {}

    async def test_missing_lists_reject_even_the_owner(self):
        await self.process(self.message("/analyze NBA 2026-12-27 Detroit Pistons vs Chicago Bulls"))
        await self.process(self.callback())
        await self.process(self.message("/test runtime"))
        self.service.analyze.assert_not_awaited()
        self.assertEqual(self.reached, [])
        self.assertEqual(self.api.sent(), [])
        self.assertEqual(self.guard.summary()["status"], ag.STATUS_FAIL_CLOSED)


class MalformedListTests(FailClosedTests):
    env = {ag.USERS_ENV: f"{OWNER},oops", ag.CHATS_ENV: str(OWNER)}


class ErrorHandlerDispatchTests(DispatchTests):
    async def test_owner_error_gets_one_coded_reply_without_raw_text(self):
        await self.process(self.message("/boom"))
        await self.process(self.message("/boom"))
        self.assertEqual(self.api.sent(), ["İşlem tamamlanamadı. Kod: HANDLER_ValueError"])
        self.assertEqual(self.app.bot_data["last_handler_error"]["code"], "HANDLER_ValueError")
        self.assertNotIn("SECRET123", json.dumps(self.api.calls))
