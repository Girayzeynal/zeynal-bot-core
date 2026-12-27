"""Focused regressions for the 2026-12-12 live NBA report findings."""
import unittest
from tempfile import TemporaryDirectory
from unittest.mock import patch

from hybrid_engine.period_decision_layer import _select_clearest_period, historical_quarter_matrix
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



class OfficialNbaComIndexFallbackTests(unittest.TestCase):
    def test_official_nba_com_page_discovers_fresh_fixture_day_pdf_after_season_index_403(self):
        import hashlib
        import json
        from datetime import datetime
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from zoneinfo import ZoneInfo
        from core.team_identity import digest
        from hybrid_engine.current_roster import (
            CurrentRosterReview, NBA_COM_INJURY_URL, PREFIX, allowed_url, season_index,
        )

        et = ZoneInfo("America/New_York")
        now = int(datetime(2026, 12, 13, 12, 0, tzinfo=et).timestamp())
        tipoff = datetime(2026, 12, 13, 15, 30, tzinfo=et)
        report_url = "https://ak-static.cms.nba.com/referee/injury/Injury-Report_2026-12-13_11_45AM.pdf"
        report_body = b"%PDF-1.4 synthetic official report"
        report_sha = hashlib.sha256(report_body).hexdigest()
        report_title = "InjuryReport:12/13/2611:45AM"
        old_day_url = "https://ak-static.cms.nba.com/referee/injury/Injury-Report_2026-12-12_11_55PM.pdf"
        html_body = (f'<a href="{old_day_url}">old day</a>'
                     f'<a href="{report_url}">latest fixture-day report</a>').encode()
        summary = {
            "header": {"id": "12345", "season": {"year": 2027}},
            "injuries": [],
            "competitions": [],
        }
        comp = {
            "id": "12345", "date": tipoff.isoformat(),
            "status": {"type": {"name": "STATUS_SCHEDULED", "completed": False}},
            "competitors": [
                {"id": "25", "homeAway": "home", "team": {
                    "id": "25", "displayName": "Oklahoma City Thunder", "abbreviation": "OKC"}},
                {"id": "28", "homeAway": "away", "team": {
                    "id": "28", "displayName": "Toronto Raptors", "abbreviation": "TOR"}},
            ],
        }
        summary["header"]["competitions"] = [comp]
        summary_body = json.dumps(summary).encode()
        calls = []

        def receipt(url, body):
            return dict(url=url, status="RECEIVED", started_at_utc=now-2,
                        observed_at_utc=now, body_sha256=hashlib.sha256(body).hexdigest(),
                        body=body)

        def getter(url, *, deadline):
            calls.append(url)
            if url == PREFIX + "summary?event=12345":
                return receipt(url, summary_body)
            if url == season_index("2026/2027"):
                return dict(url=url, status="SOURCE_HTTP_ERROR", http_status=403, retry_after=300)
            if url == NBA_COM_INJURY_URL:
                return receipt(url, html_body)
            if url == report_url:
                return receipt(url, report_body)
            raise AssertionError("Unexpected source URL: " + url)

        def extractor(path, *, deadline):
            return dict(status="PARSED_TABLE_ROWS_REQUIRE_ID_VERIFICATION", rows=[],
                        report_titles=[report_title], source_pdf_sha256=report_sha,
                        rows_sha256=digest([]), rejected_count=0, parser_version="test")

        context = dict(league="NBA", season="2026/2027", fixture_id="fixture-12345",
            provider_fixture_ids=["12345"], fixture_start_utc=int(tipoff.timestamp()),
            prediction_generated_at_utc=now-10, model_digest="d"*64,
            original_snapshot_sha256="e"*64,
            home={"provider_id":"25","official_name":"Oklahoma City Thunder"},
            away={"provider_id":"28","official_name":"Toronto Raptors"})
        self.assertTrue(allowed_url(NBA_COM_INJURY_URL))
        self.assertFalse(allowed_url(NBA_COM_INJURY_URL + "?unapproved=1"))
        with TemporaryDirectory() as tmp:
            # Production default (PR-2): the player model-input gate is closed by code. The title
            # still verifies, but the clock flag that admits official rows into the model is withheld.
            reviewer = CurrentRosterReview(Path(tmp)/"review", getter=getter,
                extractor=extractor, clock=lambda:now)
            result = reviewer.review(context)
        with TemporaryDirectory() as tmp:
            # Test-only open gate: the discovery path itself is unchanged and grants the flag.
            opened = CurrentRosterReview(Path(tmp)/"review", getter=getter,
                extractor=extractor, clock=lambda:now, player_model_input_enabled=True).review(context)
        for item in (result, opened):
            self.assertEqual(item["official_discovery_mode"], "NBA_COM_OFFICIAL_INDEX_FALLBACK")
            self.assertTrue(item["latest_report_verified"])
            self.assertEqual(item["official_report"]["source_url"], report_url)
            self.assertTrue(item["official_pdf_title_verified"])
            self.assertEqual(item["index_failure"]["http_status"], 403)
            self.assertEqual(item["index_failure"]["fallback"], "NBA_COM_OFFICIAL_INDEX")
        self.assertNotIn("official_pdf_clock_verified", result)
        self.assertEqual(result["player_model_gate"], "CLOSED_BY_CODE")
        self.assertEqual(result["official_code"], "PLAYER_MODEL_GATE_CLOSED_BY_CODE")
        self.assertTrue(opened["official_pdf_clock_verified"])
        self.assertEqual(opened["player_model_gate"], "OPEN_TEST_ONLY")
        self.assertIn(NBA_COM_INJURY_URL, calls)
        self.assertIn(report_url, calls)
        self.assertNotIn(old_day_url, calls)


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


class MarketHandicapOrientationTests(unittest.TestCase):
    def test_native_home_spread_is_admitted_with_verified_home_orientation(self):
        from core.team_identity import digest
        from hybrid_engine.production_markets import odds_quotes
        target=dict(league="NBA",season="2026/2027",fixture_id="fx",
            home_team_id="home-id",away_team_id="away-id",fixture_start_utc=2000)
        fixture=dict(league="NBA",season="2026/2027",fixture_id="fx",
            home_team_id="home-id",away_team_id="away-id",tipoff_utc=2000)
        payload=dict(fixture=fixture,
            source=dict(provider_id="THE_ODDS_API",method="NATIVE_RETRIEVAL",
                captured_at_utc=1194,published_at_utc=1190,
                receipt_sha256="a"*64,document_sha256="b"*64),
            available_at_utc=1195,bookmaker=dict(id="book",name="Book"),
            quotes=[dict(market="HOME_HANDICAP",period="FULL",line=-3.5,
                         prices=dict(home=1.91,away=1.91))])
        observation=dict(payload=payload,sha256=digest(payload))
        with patch("hybrid_engine.market_observations.validate"), \
             patch("hybrid_engine.market_observations.fixture_identity",return_value=fixture):
            rows=odds_quotes(observation,target,1200)
        self.assertEqual(len(rows),1)
        self.assertIs(rows[0]["payload"]["handicap_orientation_verified"],True)


class OfficialIndexFallbackDiagnosticsTests(unittest.TestCase):
    def test_production_archive_path_never_bypasses_isolated_path_guard(self):
        import os
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from verified_analysis import _configured_official_report_archive
        with patch.dict(os.environ,{"NBA_OFFICIAL_REPORT_ARCHIVE":"/data/official-reports"}):
            self.assertIsNone(_configured_official_report_archive())
        with TemporaryDirectory() as tmp, patch.dict(os.environ,{"NBA_OFFICIAL_REPORT_ARCHIVE":tmp}):
            self.assertEqual(_configured_official_report_archive(),Path(tmp))

    def test_http_403_without_fresh_explicit_pdf_is_reported_not_silenced(self):
        import hashlib, json
        from datetime import datetime, timezone
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from hybrid_engine.current_roster import CurrentRosterReview
        now=1800000000
        start=now+7200
        fid="12345"
        home=dict(provider_id="20",official_name="Phoenix Suns")
        away=dict(provider_id="11",official_name="Minnesota Timberwolves")
        comp=dict(id=fid,date=datetime.fromtimestamp(start,timezone.utc).isoformat(),
            status=dict(type=dict(name="STATUS_SCHEDULED",completed=False)),
            competitors=[
                dict(id="20",homeAway="home",team=dict(id="20",displayName="Phoenix Suns",abbreviation="PHX")),
                dict(id="11",homeAway="away",team=dict(id="11",displayName="Minnesota Timberwolves",abbreviation="MIN"))])
        document=dict(header=dict(id=fid,competitions=[comp],season=dict(year=2027)),injuries=[])
        body=json.dumps(document).encode()
        def getter(url,*,deadline):
            if "summary?event=" in url:
                return dict(url=url,status="RECEIVED",started_at_utc=now,
                    observed_at_utc=now,body_sha256=hashlib.sha256(body).hexdigest(),body=body)
            return dict(url=url,status="SOURCE_HTTP_ERROR",http_status=403,retry_after=300)
        context=dict(league="NBA",season="2026/2027",fixture_id="ESPN:"+fid,
            provider_fixture_ids=[fid],fixture_start_utc=start,
            prediction_generated_at_utc=now-10,model_digest="d"*64,
            original_snapshot_sha256="e"*64,home=home,away=away)
        with TemporaryDirectory() as tmp, patch("time.time",return_value=now):
            archive=Path(tmp)/"official-reports";archive.mkdir()
            reviewer=CurrentRosterReview(Path(tmp)/"review",getter=getter,
                clock=lambda:now,report_archive=archive)
            result=reviewer.review(context)
        self.assertEqual(result["official_stage"],"INDEX_FETCH")
        self.assertEqual(result["official_code"],"ROSTER_INDEX_HTTP_403_ACCESS_DENIED")
        self.assertEqual(result["official_http_status"],403)
        self.assertEqual(result["index_failure"]["fallback"],
                         "NO_FRESH_HASH_PINNED_EXPLICIT_OFFICIAL_PDF")


class PeriodDisplayTieBreakTests(unittest.TestCase):
    def test_equal_rounded_signal_uses_lower_variance_then_earlier_period(self):
        selected,tied=_select_clearest_period(
            [0.1732,0.1730,0.1731,0.0100],
            [80.62,54.12,60.00,31.04],3)
        self.assertEqual(tied,[0,1,2])
        self.assertEqual(selected,1)


class LowestVariancePeriodTests(unittest.TestCase):
    def test_signal_strength_lowest_variance_and_highest_risk_are_independent(self):
        margins = {
            "1Q": [2, 3, 4, 5, 2, 4],
            "2Q": [0, 1, 2, 0, 1, 2],
            "3Q": [-10, -5, 0, 5, 10, 0],
            "4Q": [1, 1, 2, 1, 1, 2],
        }
        games=[]
        for index in range(6):
            home=[25+margins[q][index] for q in ("1Q","2Q","3Q","4Q")]
            away=[25,25,25,25]
            games.append(dict(canonical_id=f"paired-{index}",start_ts_utc=100+index,
                home_team_id="home",away_team_id="away",
                periods={"home":home,"away":away}))
        profile=historical_quarter_matrix(games,"home","away")
        self.assertEqual(profile["clearest_period"],"1Q")
        self.assertEqual(profile["lowest_variance_period"],"4Q")
        self.assertEqual(profile["riskiest_period"],"3Q")



if __name__ == "__main__":
    unittest.main()
