"""Fail-closed production command parity tests; no Bot API, disk or provider writes."""
import asyncio
import unittest
from types import SimpleNamespace

from hybrid_engine import production_parity as parity


class Message:
    def __init__(self):
        self.sent = []

    async def reply_text(self, value, **kwargs):
        self.sent.append(value)


def fixture(reader=None, args=None):
    message = Message()
    update = SimpleNamespace(effective_message=message)
    context = SimpleNamespace(args=args or [],
                              application=SimpleNamespace(bot_data={"ledger_reports": reader}))
    return update, context, message


class Reader:
    def __init__(self, status="ARCHIVE_UNAVAILABLE"):
        self.status = status
        self.calls = []

    def read(self, league, fixture=None):
        self.calls.append((league, fixture))
        return {"status": self.status, "forecasts": [], "groups": []}


class ProductionParityTests(unittest.TestCase):
    def test_all_result_fail_closed_for_missing_archive(self):
        reader = Reader()
        update, context, msg = fixture(reader, ["all"])
        asyncio.run(parity.results_command(update, context))
        self.assertIn("doğrulanmış", msg.sent[0].lower())
        self.assertEqual(reader.calls, [("NBA", None)])
        self.assertNotIn("FINAL 0", msg.sent[0])

    def test_predictions_missing_never_claims_archive(self):
        update, context, msg = fixture(Reader(), ["EUROCUP", "1"])
        asyncio.run(parity.predictions_command(update, context))
        self.assertIn("okunamadı", msg.sent[0])
        self.assertNotIn("TAHMİN", msg.sent[0])

    def test_accuracy_all_does_not_fabricate_percent(self):
        update, context, msg = fixture(Reader(), ["all"])
        asyncio.run(parity.accuracy_command(update, context))
        self.assertIn("uydurulmadı", msg.sent[0])
        self.assertNotIn("100%", msg.sent[0])

    def test_sources_does_not_claim_player_status(self):
        update, context, msg = fixture()
        asyncio.run(parity.sources_command(update, context))
        self.assertIn("82", "".join(msg.sent))
        self.assertIn("DEĞİLDİR", "".join(msg.sent))

    def test_models_usage_check_prevents_reader(self):
        update, context, msg = fixture(Reader(), ["NBA"])
        asyncio.run(parity.models_command(update, context))
        self.assertIn("Kullanım:", msg.sent[0])

    def test_empty_verified_production_archive_has_production_label(self):
        reader = Reader(status="VERIFIED_LIVE_REPORT")
        update, context, msg = fixture(reader, ["all"])
        asyncio.run(parity.results_command(update, context))
        self.assertIn("Doğrulanmış üretim arşivi", "".join(msg.sent))
        self.assertNotIn("İzole test arşivi", "".join(msg.sent))
        self.assertEqual([league for league, _ in reader.calls], list(parity.LEAGUES))

    def test_isolated_test_bot_has_no_duplicate_production_handler(self):
        from unittest.mock import patch
        class App:
            def __init__(self): self.handlers = []
            def add_handler(self, handler): self.handlers.append(handler)
        with patch.dict("os.environ", {
            "ZEYNAL_TEST_BOT_TOKEN": "dedicated-test-token",
            "TELEGRAM_BOT_TOKEN": "dedicated-test-token"}):
            app=App()
            parity.install(app)
        self.assertEqual(app.handlers, [])

    def test_news_command_reads_sources_without_issued_fixture_or_model(self):
        from unittest.mock import patch
        update,ctx,msg=fixture(args=[
            "EUROLEAGUE","Zalgiris","Kaunas","vs",
            "Panathinaikos","AKTOR","Athens"])
        observation=dict(status="CURRENT_TEAM_NEWS_NOT_FIXTURE_VERIFIED",
            official_club_matches=["euroleague_zalgiris",
                                  "euroleague_panathinaikos_athens"],
            sources=[dict(source="EUROHOOPS",status="SOURCE_INDEX_OBSERVED_CANDIDATES_ONLY")],
            player_status_verified=False,model_input=False)
        with patch("hybrid_engine.europe_injury_public_sources.review_current_team_news",
                   return_value=observation) as news:
            asyncio.run(parity.injurynews_command(update,ctx))
        news.assert_called_once()
        self.assertIn("2 / 2","".join(msg.sent))
        self.assertIn("MAÇ", "".join(msg.sent).upper())
        self.assertFalse(observation["model_input"])
        self.assertNotIn("final_scores",ctx.application.bot_data)

    def test_news_invalid_command_does_not_call_provider(self):
        update,ctx,msg=fixture(args=["EUROLEAGUE","Athens"])
        asyncio.run(parity.injurynews_command(update,ctx))
        self.assertIn("Kullanım:",msg.sent[0])

    def test_registration_is_side_effect_free(self):
        class App:
            def __init__(self): self.handlers = []
            def add_handler(self, handler): self.handlers.append(handler)
        app=App()
        parity.install(app)
        commands={cmd for h in app.handlers for cmd in h.commands}
        self.assertEqual(commands, {"help","history","result","features","models","predictions","results","sources","sourceplayers","eslesme","sonuclari_guncelle","arsiv_envanteri","injurynews","test"})


if __name__ == "__main__":
    unittest.main()


class ResultsReaderTests(unittest.TestCase):
    """/results all reads through the runtime reader, like /accuracy (512 KB pinned limit, #261)."""

    def test_results_prefers_the_accuracy_reader(self):
        acc, pinned = Reader("VERIFIED_LIVE_REPORT"), Reader("VERIFIED_LIVE_REPORT")
        message = Message()
        context = SimpleNamespace(args=["all"], application=SimpleNamespace(
            bot_data={"ledger_reports": pinned, "accuracy_reports": acc}))
        asyncio.run(parity.results_command(SimpleNamespace(effective_message=message), context))
        self.assertEqual([league for league, _ in acc.calls], list(parity.LEAGUES))
        self.assertEqual(pinned.calls, [])

    def test_production_sized_record_no_longer_blocks_results(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from unittest.mock import patch
        import hybrid_engine.report_exclusions as rx
        from hybrid_engine.runtime_reports import RuntimeLedgerReports
        from ledger_reports import LedgerReports
        from tests.test_runtime_reader_record_limit import ledger
        with TemporaryDirectory() as tmp, patch.object(rx, "_LISTS", ()), \
                patch.object(rx, "EXPECTED_COUNTS", {}), patch.object(rx, "EXPECTED_TOTAL", 0):
            path = ledger(Path(tmp) / "a.sqlite", [0, 600_000])   # 600 KB, like the seven NBA records
            def run(bot_data):
                message = Message()
                context = SimpleNamespace(args=["all"], application=SimpleNamespace(bot_data=bot_data))
                asyncio.run(parity.results_command(SimpleNamespace(effective_message=message), context))
                return "\n".join(message.sent)
            old = run({"ledger_reports": LedgerReports(path)})
            self.assertIn("tam okunamadı", old)                          # pinned 512 KB limit refuses all
            new = run({"ledger_reports": LedgerReports(path), "accuracy_reports": RuntimeLedgerReports(path)})
            self.assertIn("ZEYNAL | 3 LİG", new)
            self.assertIn("NBA: 1 doğrulanmış FINAL ile eşleşmiş", new)
            self.assertEqual(new.count("SYNTHETIC_V"), 2)                # both versions listed, none dropped
            self.assertNotIn("KISMİ", new)


class PredictionsReaderChoiceTests(unittest.TestCase):
    def test_predictions_prefers_the_accuracy_reader(self):
        acc, pinned = Reader("VERIFIED_LIVE_REPORT"), Reader("VERIFIED_LIVE_REPORT")
        message = Message()
        context = SimpleNamespace(args=["EUROCUP"], application=SimpleNamespace(
            bot_data={"ledger_reports": pinned, "accuracy_reports": acc}))
        asyncio.run(parity.predictions_command(SimpleNamespace(effective_message=message), context))
        self.assertEqual([league for league, _ in acc.calls], ["EUROCUP"])
        self.assertEqual(pinned.calls, [])


class HistoryReaderTests(unittest.TestCase):
    """/history and /result read per match through the runtime reader (512 KB pinned limit, #261)."""

    def run_command(self, command, bot_data, args=()):
        message = Message()
        context = SimpleNamespace(args=list(args), application=SimpleNamespace(bot_data=bot_data))
        asyncio.run(command(SimpleNamespace(effective_message=message), context))
        return "\n".join(message.sent)

    def scratch(self, tmp, pad):
        from pathlib import Path
        from tests.test_runtime_reader_record_limit import ledger
        return ledger(Path(tmp) / f"h{pad}.sqlite", [0, pad])

    def test_production_sized_record_is_shown_not_reported_as_seal_failure(self):
        from tempfile import TemporaryDirectory
        from hybrid_engine.runtime_reports import RuntimeLedgerReports
        from ledger_reports import LedgerReports
        with TemporaryDirectory() as tmp:
            path = self.scratch(tmp, 600_000)
            old = self.run_command(parity.history_command, {"ledger_reports": LedgerReports(path)})
            self.assertIn("Uyarı: 1 maç grubu doğrulamadan geçmedi (REPORT_PAYLOAD_LIMIT 1)", old)   # pinned 512 KB limit, now named
            new = self.run_command(parity.history_command, {"ledger_reports": LedgerReports(path),
                                                            "accuracy_reports": RuntimeLedgerReports(path)})
        lines = new.splitlines()
        self.assertEqual(lines[0], "ZEYNAL | MÜHÜRLÜ İLK TAHMİN GEÇMİŞİ")
        self.assertEqual(sum(" | İlk tahmin " in l for l in lines), 2)          # both versions of the match
        self.assertNotIn("Uyarı", new)
        self.assertNotIn("geçmedi", new)

    def test_result_uses_the_same_reader(self):
        from tempfile import TemporaryDirectory
        from hybrid_engine.runtime_reports import RuntimeLedgerReports
        from ledger_reports import LedgerReports
        with TemporaryDirectory() as tmp:
            path = self.scratch(tmp, 600_000)
            bot = {"ledger_reports": LedgerReports(path), "accuracy_reports": RuntimeLedgerReports(path)}
            calls = []
            original = RuntimeLedgerReports.read
            def spy(reader, *args, **kwargs):
                calls.append(args)
                return original(reader, *args, **kwargs)
            from unittest.mock import patch
            with patch.object(RuntimeLedgerReports, "read", spy), \
                    patch.object(LedgerReports, "read", side_effect=AssertionError("pinned reader used")):
                text = self.run_command(parity.result_command, bot, ["NBA", "2026-10-26", "1", "vs", "2"])
        self.assertTrue(calls)
        self.assertNotIn("arşiv doğrulanamadı", text)
        self.assertNotIn("Arşiv uyarısı", text)
