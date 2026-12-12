"""Focused regressions for the 2026-12-12 live NBA report findings."""
import unittest
from tempfile import TemporaryDirectory
from unittest.mock import patch

from hybrid_engine.period_decision_layer import _select_clearest_period
from verified_analysis import _iddaa_status_code, _collect_roster_evidence


class PeriodTieBreakTests(unittest.TestCase):
    def test_display_precision_tie_prefers_lower_variance(self):
        selected, tied = _select_clearest_period(
            [0.1732, 0.1730, 0.0900, 0.0100],
            [80.62, 54.12, 132.52, 31.04], 2)
        self.assertEqual(tied, [0, 1])
        self.assertEqual(selected, 1)


class IddaaStatusClassificationTests(unittest.TestCase):
    def test_no_fixture_is_not_reported_as_transport_failure(self):
        self.assertEqual(_iddaa_status_code(
            "İddaa · Aynı lig, iki takım ve başlangıç saatiyle tekil maç eşleşmedi."),
            "IDDAA_NO_EXACT_FIXTURE")

    def test_cooldown_and_transport_are_distinct(self):
        self.assertEqual(_iddaa_status_code("İddaa · Kaynak beklemede."),
                         "IDDAA_COOLDOWN_OR_BUSY")
        self.assertEqual(_iddaa_status_code("İddaa · Kaynak doğrulanamadı."),
                         "IDDAA_SOURCE_OR_SCHEMA_UNAVAILABLE")


class OfficialPdfStageDiagnosticsTests(unittest.TestCase):
    def test_index_no_report_is_not_misreported_as_pdf_fetch(self):
        class Reviewer:
            def review(self, context):
                return dict(status="NO_SOURCE_STATUS_RECORDS", observed_at_utc=120,
                    records=[], sources=[], official_report=None,
                    official_stage="INDEX_DISCOVERY",
                    official_code="NO_RECENT_PUBLISHED_REPORT",
                    official_discovery_mode="LIVE_OFFICIAL_INDEX",
                    latest_report_verified=False)
        target=dict(league="NBA", season="2026/2027", fixture_id="fx",
            provider_fixture_ids=["espn-fx"], fixture_start_utc=300,
            prediction_generated_at_utc=110, model_digest="d"*64,
            home_team_id="h", away_team_id="a",
            home={"provider_id":"h"}, away={"provider_id":"a"})
        packet=_collect_roster_evidence(target, Reviewer())
        diag=packet["diagnostics"]
        self.assertFalse(diag["official_report_discovered"])
        self.assertEqual(diag["official_stage"], "INDEX_DISCOVERY")
        self.assertEqual(diag["official_code"], "NO_RECENT_PUBLISHED_REPORT")
        self.assertFalse(diag["latest_report_verified"])


class TargetBoundMarketWindowTests(unittest.TestCase):
    def test_empty_provider_event_list_has_distinct_fail_closed_diagnostic(self):
        from tempfile import TemporaryDirectory
        from unittest.mock import patch
        from hybrid_engine.provider_bridge import ProviderBridge
        from tests.test_provider_bridge import SNAPSHOT, NOW, receipt
        calls=[]
        class Access:
            def get(self, provider, path, params=None, **kwargs):
                calls.append((provider,path,params))
                if path == "/v4/sports/":
                    return receipt([dict(key="basketball_nba", active=True)],
                                   url="https://api.the-odds-api.com/v4/sports/")
                return receipt([],url="https://api.the-odds-api.com/v4/sports/basketball_nba/events")
        with TemporaryDirectory() as root, patch("time.time", return_value=NOW):
            result=ProviderBridge(Access(),root,clock=lambda:NOW,
                diagnostic_only=True)._odds(SNAPSHOT,deadline=NOW+30)
        self.assertEqual(result["status"],"EMPTY_PROVIDER_EVENT_LIST")
        self.assertEqual(result["error_codes"],["EMPTY_PROVIDER_EVENT_LIST"])
        self.assertEqual(result["fixture_diagnostic"]["reason"],"EMPTY_PROVIDER_EVENT_LIST")
        self.assertEqual(len([x for x in calls if x[1].endswith("/events")]),1)

    def test_single_event_request_is_bounded_to_target_time(self):
        from datetime import datetime, timedelta, timezone
        from urllib.parse import urlencode
        from hybrid_engine.provider_bridge import ProviderBridge
        from tests.test_provider_bridge import SNAPSHOT, NOW, SECRET, event, iso, receipt
        calls=[]
        class Access:
            def get(self, provider, path, params=None, **kwargs):
                calls.append((provider,path,params))
                if path == "/v4/sports/":
                    return receipt([dict(key="basketball_nba", active=True)],
                                   url="https://api.the-odds-api.com/v4/sports/")
                e=event()
                e["commence_time"]=iso(SNAPSHOT["fixture_start_utc"]+600)
                return receipt([e],url="https://api.the-odds-api.com/v4/sports/basketball_nba/events?"+urlencode(params or {}))
        with TemporaryDirectory() as root, patch("time.time", return_value=NOW):
            result=ProviderBridge(Access(), root, clock=lambda:NOW,
                diagnostic_only=True)._odds(SNAPSHOT, deadline=NOW+30)
        event_calls=[x for x in calls if x[1].endswith("/events")]
        self.assertEqual(len(event_calls), 1)
        params=event_calls[0][2]
        target=datetime.fromtimestamp(SNAPSHOT["fixture_start_utc"], timezone.utc)
        self.assertEqual(params["commenceTimeFrom"],
            (target-timedelta(minutes=15)).isoformat(timespec="seconds").replace("+00:00","Z"))
        self.assertEqual(params["commenceTimeTo"],
            (target+timedelta(minutes=15)).isoformat(timespec="seconds").replace("+00:00","Z"))
        self.assertEqual(result["discovery_window"], params)
        self.assertEqual(result["status"], "NBA_PROVIDER_OFFSET_BOUND")


class PeriodDisplayTieBreakTests(unittest.TestCase):
    def test_equal_rounded_signal_uses_lower_variance_then_earlier_period(self):
        selected,tied=_select_clearest_period(
            [0.1732,0.1730,0.1731,0.0100],
            [80.62,54.12,60.00,31.04],3)
        self.assertEqual(tied,[0,1,2])
        self.assertEqual(selected,1)


if __name__ == "__main__":
    unittest.main()
