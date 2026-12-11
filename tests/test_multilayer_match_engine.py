import unittest

from hybrid_engine.multilayer_match_engine import analyze_layers, historical_last10


def fixture_games():
    games = []
    for i in range(10):
        games.append({
            "canonical_id": f"g{i}", "start_ts_utc": i,
            "home_team_id": "H" if i % 2 == 0 else "A",
            "away_team_id": "A" if i % 2 == 0 else "H",
            "periods": {
                "home": [25 + i, 24, 26, 25],
                "away": [22, 23 + i, 24, 24],
            },
        })
    return games


class MultiLayerEngineTests(unittest.TestCase):
    def test_last10_quarter_profile_and_conservation(self):
        result = analyze_layers(
            home_team_id="H", away_team_id="A", raw_home=100, raw_away=93,
            quarter_home=[25, 25, 25, 25], quarter_away=[23, 23, 23, 24],
            games=fixture_games(), simulations=1000, seed=7,
        )
        self.assertEqual(result["historical_last10"]["home"]["games"], 10)
        self.assertEqual(result["assertions"]["period_conservation"], "PASS")
        self.assertAlmostEqual(sum(result["halves"]["home"]), result["adjusted_center"]["home"])
        self.assertEqual(result["market"]["status"], "DOĞRULANMADI")
        self.assertEqual(result["market"]["decision"], "LEAN — PLAY DEĞİL")

    def test_out_player_uses_verified_expected_points_and_quarter_weights(self):
        result = analyze_layers(
            home_team_id="H", away_team_id="A", raw_home=100, raw_away=93,
            quarter_home=[25, 25, 25, 25], quarter_away=[23, 23, 23, 24],
            games=fixture_games(),
            roster_evidence=[{"team": "home", "player_id": "p1", "status": "OUT",
                              "expected_points_lost": 8, "quarter_weights": [0.1, 0.4, 0.1, 0.4]}],
            simulations=1000, seed=7,
        )
        self.assertAlmostEqual(result["adjusted_center"]["home"], 92)
        self.assertIn("p1 OUT", result["adjusted_center"]["reason"][0])

    def test_missing_player_data_does_not_invent_adjustment(self):
        result = analyze_layers(
            home_team_id="H", away_team_id="A", raw_home=100, raw_away=93,
            quarter_home=[25, 25, 25, 25], quarter_away=[23, 23, 23, 24],
            games=fixture_games(),
            roster_evidence=[{"team": "home", "player_id": "p2", "status": "MISSING"}],
            simulations=1000, seed=7,
        )
        self.assertEqual(result["adjusted_center"]["home"], 100)
        self.assertIn("durumu doğrulanmadı", result["adjusted_center"]["reason"][0])


if __name__ == "__main__":
    unittest.main()
