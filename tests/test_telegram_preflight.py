"""Regression tests for Telegram-only fixture time rendering."""
import unittest
from datetime import datetime, timezone

from telegram_preflight import render_identity_preflight, render_service_preflight


class TelegramPreflightTests(unittest.TestCase):
    def test_started_fixture_reports_provider_utc_and_istanbul_clocks(self):
        start = int(datetime(2026, 11, 11, 20, 0, tzinfo=timezone.utc).timestamp())
        report = {
            "stage": "TIME",
            "reason": "FIXTURE_ALREADY_STARTED_OR_COMPLETED",
            "provider": "ESPN",
            "fixture": {
                "start_ts_utc": start,
                "completed": False,
                "provider_fixture_ids": ["401000123"],
            },
        }
        rendered = render_identity_preflight(report, "2026-11-11")
        self.assertIn("İstenen maç günü (TSİ): 2026-11-11", rendered)
        self.assertIn("ESPN sağlayıcı takvim tarihi: 2026-11-11T20:00:00Z", rendered)
        self.assertIn("Doğrulanmış başlangıç (UTC): 2026-11-11T20:00:00Z", rendered)
        self.assertIn("Doğrulanmış başlangıç (TSİ): 2026-11-11T23:00:00+03:00", rendered)
        self.assertIn("Maç durumu: Başlangıç saati geçti", rendered)
        self.assertIn("Sağlayıcı maç kimliği: 401000123", rendered)
        self.assertIsNone(report.get("prediction"))

    def test_production_service_abstention_uses_clock_renderer(self):
        start = int(datetime(2026, 11, 11, 20, 0, tzinfo=timezone.utc).timestamp())
        service_report = {
            "status": "ABSTAIN",
            "html": "legacy renderer output",
            "preflight": {
                "stage": "TIME",
                "reason": "FIXTURE_ALREADY_STARTED_OR_COMPLETED",
                "provider": "ESPN",
                "fixture": {
                    "start_ts_utc": start,
                    "completed": False,
                    "provider_fixture_ids": ["401000123"],
                },
            },
        }
        rendered = render_service_preflight(service_report, "2026-11-11")
        self.assertIn("Doğrulanmış başlangıç (UTC): 2026-11-11T20:00:00Z", rendered)
        self.assertIn("Doğrulanmış başlangıç (TSİ): 2026-11-11T23:00:00+03:00", rendered)

    def test_service_report_without_preflight_keeps_existing_html(self):
        service_report = {"status": "ABSTAIN", "html": "RELEASE_SHA_NOT_CONFIGURED"}
        self.assertEqual(render_service_preflight(service_report, "2026-11-11"),
                         "RELEASE_SHA_NOT_CONFIGURED")

    def test_non_time_refusal_keeps_original_renderer_output(self):
        report = {"stage": "FIXTURE", "reason": "FIXTURE_NOT_UNIQUELY_VERIFIED", "provider": "ESPN"}
        rendered = render_identity_preflight(report, "2026-11-11")
        self.assertTrue(rendered.startswith(
            "Analiz durduruldu: FIXTURE_NOT_UNIQUELY_VERIFIED\nAşama: FIXTURE\nKaynak: ESPN"
        ))
        self.assertNotIn("Doğrulanmış başlangıç (UTC):", rendered)
        self.assertIn("Tahmin üretilmedi; mevcut tahmin kayıtları değiştirilmedi.", rendered)


if __name__ == "__main__":
    unittest.main()
