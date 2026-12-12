"""Regression coverage for evidence admission and immutable analysis receipts."""
import tempfile
import unittest
from unittest.mock import patch

from core.team_identity import digest
from verified_analysis import _admit_market_quotes, _collect_market_evidence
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
             patch("hybrid_engine.verified_analysis.time.time", return_value=now):
            result = _collect_market_evidence(target)
        self.assertEqual(result["quotes"], [])
        store.assert_not_called()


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
            expected = digest({k:v for k,v in saved.items() if k != "record_sha256"})
            self.assertEqual(saved["record_sha256"], expected)
            reread = ledger.get("NBA", "fixture-hash", "d"*64)
            self.assertEqual(reread["record_sha256"], expected)


if __name__ == "__main__":
    unittest.main()
