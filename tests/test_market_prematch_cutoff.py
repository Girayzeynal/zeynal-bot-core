from pathlib import Path
import re
import unittest


class MarketPrematchCutoffContract(unittest.TestCase):
    def test_market_admission_stops_after_prematch_window_and_tipoff(self):
        analysis = Path("verified_analysis.py").read_text(encoding="utf-8")
        markets = Path("hybrid_engine/production_markets.py").read_text(encoding="utf-8")
        normalized_markets = "".join(markets.split())
        self.assertIn('if target["fixture_start_utc"] - now <= 300:', analysis)
        self.assertIn("PREMATCH_MINIMUM_LEAD_SECONDS", markets)
        self.assertRegex(
            normalized_markets,
            r"""deadline=target\[['"]fixture_start_utc['"]\]-PREMATCH_MINIMUM_LEAD_SECONDS""",
        )
        self.assertIn("PREMATCH_MARKET_WINDOW_TOO_SHORT", markets)
        self.assertIn('payload.get("fixture_start_utc") != target["fixture_start_utc"]', analysis)


if __name__ == "__main__":
    unittest.main()

# Quote-style independent source contract regression.
