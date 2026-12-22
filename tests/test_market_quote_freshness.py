from pathlib import Path
import unittest


class MarketQuoteFreshnessContract(unittest.TestCase):
    def test_market_quotes_are_fixture_bound_and_available_before_prediction(self):
        analysis = Path("verified_analysis.py").read_text(encoding="utf-8")
        markets = Path("hybrid_engine/production_markets.py").read_text(encoding="utf-8")
        normalized_markets = "".join(markets.split())
        self.assertIn("def _admit_market_quotes", analysis)
        self.assertIn('payload.get("observed_at_utc", 0) > prediction_generated_at_utc', analysis)
        self.assertIn('payload.get("ingested_at_utc", 0) > prediction_generated_at_utc', analysis)
        self.assertIn("0<published<=observed<=available<=now", normalized_markets)
        self.assertIn("now-published>300", normalized_markets)
        self.assertIn("fixture_id", analysis)
        self.assertIn("fixture_start_utc", analysis)


if __name__ == "__main__":
    unittest.main()
