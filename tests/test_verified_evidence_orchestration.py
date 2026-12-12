"""Regression coverage for evidence admission and immutable analysis receipts."""
import tempfile
import unittest
from unittest.mock import patch

from core.team_identity import digest
from verified_analysis import _admit_market_quotes, _collect_market_evidence, _collect_roster_evidence
from hybrid_engine.player_inputs import assess_player_input_eligibility
from live_analysis_ledger import LiveAnalysisLedger


class MarketEvidenceAdmissionTests(unittest.TestCase):
    def setUp(self):
        self.target = dict(league="NBA", season="2026/2027", fixture_id="fixture-x",
            home_team_id="h1", away_team_id="a1", fixture_start_utc=2000)

    def test_quote_after_prediction_or_wrong_fixture_is_rejected(self):
        good = dict(payload=dict(fixture_id="fixture-x", fixture_start_utc=2000,
            observed_at_utc=1100, ingested_at_utc=1110), sha256="a"*64)
        late = dict(payload=dict(fixture_id="fixture-x", fixture_start_utc=2000,
            observed_at_utc=1201, ingested_at_utc=1202), sha256="b"*64)
        wrong = dict(payload=dict(fixture_id="other", fixture_start_utc=2000,
            observed_at_utc=1100, ingested_at_utc=1110), sha256="c"*64)
        with patch("hybrid_engine.production_markets.odds_quotes",
                   side_effect=[[good], [late], [wrong]]):
            admitted, rejected = _admit_market_quotes([{}, {}, {}], self.target, 1200)
        self.assertEqual(admitted, [good])
        self.assertEqual(rejected, 2)

    def test_five_minute_cutoff_prevents_any_market_provider_call(self):
        with patch("hybrid_engine.provider_bridge.ProviderBridge") as bridge:
            result = _collect_market_evidence(dict(self.target, fixture_start_utc=1250))
        self.assertEqual(result["status"], "PREMATCH_CUTOFF_REACHED")
        bridge.assert_not_called()

    def test_market_evidence_uses_ephemeral_directory_not_snapshot_store(self):
        now = 1000
        target = dict(self.target, fixture_start_utc=2000, prediction_generated_at_utc=now,
            home={"provider_id":"h1"}, away={"provider_id":"a1"},
            model_version="V1", model_digest="d"*64, input_clocks=[])
        saved = dict(fixture_id="fixture-x", providers={"THE_ODDS_API":{"status":"OBSERVED",
            "observations":[]}})
        pin = digest(saved)

        class FakeBridge:
            def __init__(self, access, directory, *, extended=False):
                self.directory = directory
                self.extended = extended
            def collect(self, snapshot, *, finalize_prediction_clock=False):
                self.asserted_snapshot = snapshot
                return dict(source_pin=pin, prediction_utc=1100, status="OBSERVED")
            def read_receipt(self, value):
                return saved

        with patch("hybrid_engine.provider_access.shared_provider_access", return_value=object()), \
             patch("hybrid_engine.provider_bridge.ProviderBridge", FakeBridge), \
             patch("market_snapshot_store.MarketSnapshotStore") as store, \
             patch("verified_analysis.time.time", return_value=now):
            result = _collect_market_evidence(target)
        self.assertEqual(result["quotes"], [])
        store.assert_not_called()


class RosterEvidenceOrchestrationTests(unittest.TestCase):
    def test_two_source_status_without_minutes_or_rotation_stays_out_of_model(self):
        from hybrid_engine.current_roster import PREFIX
        pdf_url = "https://official.nba.com/injury-report/test.pdf"
        class FakeReviewer:
            def review(self, context):
                return dict(status="CURRENT_SOURCE_OBSERVATIONS", observed_at_utc=116,
                    official_pdf_clock_verified=True, official_extraction_status="PARSED_TABLE_ROWS",
                    official_parsed_rows=1, official_fixture_rows=1,
                    sources=[
                        dict(url=PREFIX+"summary?event=fixture-provider", body_sha256="a"*64,
                             observed_at_utc=115),
                        dict(url=pdf_url, body_sha256="b"*64, observed_at_utc=116),
                    ],
                    official_report=dict(source_url=pdf_url, report_timestamp_utc=105),
                    records=[
                        dict(team_id="h1",player_id="p1",player_name="Player One",
                             status="Out",source="ESPN",status_updated_at_utc=100),
                        dict(team_id="h1",player_id="p1",player_name="Player One",
                             status="Out",source="NBA_OFFICIAL_PDF"),
                    ])
        target=dict(league="NBA",season="2026/2027",fixture_id="fixture-x",
            provider_fixture_ids=["fixture-provider"],fixture_start_utc=300,
            prediction_generated_at_utc=110,model_digest="d"*64,
            home_team_id="h1",away_team_id="a1",
            home={"provider_id":"h1"},away={"provider_id":"a1"})
        packet=_collect_roster_evidence(target,FakeReviewer())
        self.assertEqual(packet["source_count"],2)
        self.assertEqual(packet["evidence_available_at_utc"],116)
        self.assertEqual(packet["diagnostics"]["candidate_count"],1)
        self.assertEqual(len(packet["player_candidates"]),1)
        assessment=assess_player_input_eligibility(packet["player_candidates"],
            fixture_id="fixture-x",prediction_generated_at_utc=120,fixture_start_utc=300,
            home_team_id="h1",away_team_id="a1")
        self.assertFalse(assessment["eligible"])
        self.assertEqual(assessment["status"],"UNVERIFIED_NO_PLAYER_INPUTS")
        self.assertEqual(assessment["rejected"][0]["reason"],"EVIDENCE_CLOCK_MISSING")


class ProductionMarketSingletonTests(unittest.TestCase):
    def test_production_markets_receives_shared_access_instance(self):
        from hybrid_engine.production_markets import ProductionMarkets
        with tempfile.TemporaryDirectory() as folder:
            shared = object()
            with patch("hybrid_engine.provider_access.shared_provider_access", return_value=shared) as getter, \
                 patch("hybrid_engine.iddaa_bulletin.Bulletin"), \
                 patch("hybrid_engine.provider_bridge.ProviderBridge") as bridge:
                ProductionMarkets(folder)
            getter.assert_called_once_with()
            bridge.assert_called_once()
            self.assertIs(bridge.call_args.args[0], shared)
            self.assertEqual(bridge.call_args.kwargs, {"extended": True})


class ImmutableRecordHashTests(unittest.TestCase):
    def test_commit_and_read_expose_hash_of_unchanged_payload(self):
        now = 1800000000
        with tempfile.TemporaryDirectory() as folder, patch("live_analysis_ledger.time.time", return_value=now):
            ledger = LiveAnalysisLedger(folder + "/isolated.sqlite")
            payload = dict(record_type="LIVE_PREMATCH_PREDICTION", evaluation_class="LIVE_RECORDED",
                actual=None, league="NBA", season="2026/2027", fixture_id="fixture-hash",
                fixture_start_utc=now+3600, home={"provider_id":"h"}, away={"provider_id":"a"},
                scope="REGULATION_ONLY", record_deadline_utc=now+3600, cutoff_utc=now,
                model_version="V1", model_digest="d"*64,
                prediction={"home":100.0,"away":99.0},
                input_clocks=[dict(observed_at_utc=now-20,ingested_at_utc=now-10)])
            saved, created = ledger.commit(payload)
            self.assertTrue(created)
            expected = digest(saved)
            reread = ledger.get("NBA", "fixture-hash", "d"*64)
            self.assertEqual(digest(reread), expected)


if __name__ == "__main__":
    unittest.main()
