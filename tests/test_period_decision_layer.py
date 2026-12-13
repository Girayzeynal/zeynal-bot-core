import pytest

from hybrid_engine.period_decision_layer import (
    build_period_layer, covariance_simulation, decision_discipline, historical_quarter_matrix,
    injury_rotation_adjustment, market_consensus, _cross_team_pace,
)


def _games(team_id, offset=0):
    rows = []
    for n in range(10):
        home = team_id if n % 2 == 0 else team_id + 100
        away = team_id + 100 if n % 2 == 0 else team_id
        own = [25+n%3, 24+n%4, 26+n%2, 23+n%5]
        opp = [23+n%2, 25+n%3, 24+n%4, 22+n%2]
        rows.append({
            "home_team_id": home, "away_team_id": away,
            "start_ts_utc": 1000+n, "canonical_id": f"{team_id}-{n}",
            "provider_fixture_ids": [f"p{n}"],
            "periods": {"home": own if home == team_id else opp,
                        "away": opp if away == team_id else own},
        })
    return rows


def test_injury_adjustment_is_neutral_without_verified_inputs():
    result = injury_rotation_adjustment([25, 24, 26, 23])
    assert result["adjusted_quarters"] == [25, 24, 26, 23]
    assert result["status"] == "UNVERIFIED_NO_PLAYER_INPUTS"


def test_injury_adjustment_applies_q2_q4_load_and_out_status():
    result = injury_rotation_adjustment([25, 24, 26, 23], [{
        "player": "P", "status": "OUT", "minutes": 30,
        "points_per_minute": 0.7, "usage_share": 0.3,
        "assist_load_share": 0.4, "q2_bench_factor": 0.5,
        "q4_fatigue_factor": 0.6,
    }])
    assert sum(result["quarter_adjustments"]) < 0
    assert result["quarter_adjustments"][1] < result["quarter_adjustments"][0]
    assert result["status"] == "APPLIED_VERIFIED_INPUTS"


def test_history_matrix_uses_last_ten_and_identifies_periods():
    result = historical_quarter_matrix(_games(1) + _games(2), 1, 2)
    assert result["teams"]["home"]["n_games"] == 10
    assert len(result["matchup"]) == 4
    assert result["clearest_period"] in {"1Q", "2Q", "3Q", "4Q"}
    assert result["riskiest_period"] in {"1Q", "2Q", "3Q", "4Q"}
    assert result["clearest_period"] != result["riskiest_period"]
    assert all(row["signal_to_noise"] >= 0 for row in result["matchup"])


def test_covariance_simulation_protects_half_and_cumulative_arithmetic():
    vectors = [[24+i%3, 23+i%4, 25+i%2, 22+i%5] for i in range(10)]
    result = covariance_simulation([25,24,26,23], [24,25,24,22],
                                   vectors, vectors, simulations=1000)
    assert result["home_1h"] + result["home_2h"] == pytest.approx(result["home_total"])
    assert result["away_1h"] + result["away_2h"] == pytest.approx(result["away_total"])
    assert len(result["cumulative_margin"]) == 4
    assert sum(result["scenario_counts"].values()) == 1000


def test_unverified_market_never_authorizes_play():
    result = decision_discipline(False)
    assert result["market_status"] == "DOĞRULANMADI"
    assert result["decision"] == "LEAN — PLAY DEĞİL"



def test_market_consensus_requires_both_comparable_full_game_lines():
    quotes = [
        {"payload": {"period": "FULL", "market": "TOTAL", "line": 220.5, "source_provider": "THE_ODDS_API"}},
        {"payload": {"period": "FULL", "market": "TOTAL", "line": 218.5, "source_provider": "THE_ODDS_API"}},
        {"payload": {"period": "FULL", "market": "HOME_HANDICAP", "line": -2.5,
                     "handicap_orientation_verified": True, "source_provider": "THE_ODDS_API"}},
        {"payload": {"period": "1H", "market": "TOTAL", "line": 110.5, "source_provider": "THE_ODDS_API"}},
    ]
    result = market_consensus(quotes)
    assert result["market_verified"] is True
    assert result["market_total"] == pytest.approx(219.5)
    assert result["market_spread"] == pytest.approx(-2.5)
    assert market_consensus(quotes[:2])["market_verified"] is False


def test_market_consensus_strips_vig_and_reports_model_point_edge():
    quotes = [
        {"payload": {"period": "FULL", "market": "TOTAL", "line": 220.5,
                     "prices": {"over": 1.91, "under": 1.91}, "source_provider": "THE_ODDS_API"}},
        {"payload": {"period": "FULL", "market": "HOME_HANDICAP", "line": -2.5,
                     "handicap_orientation_verified": True,
                     "prices": {"home": 1.80, "away": 2.00}, "source_provider": "THE_ODDS_API"}},
    ]
    result = market_consensus(quotes, model_total=223.0, model_margin=4.0)
    assert result["p_fair_total_over"] == pytest.approx(0.5)
    assert result["p_fair_home_cover"] == pytest.approx(2.0 / 3.8)
    assert result["edge_total_points"] == pytest.approx(2.5)
    assert result["edge_home_cover_points"] == pytest.approx(1.5)



def test_home_spread_line_is_converted_to_home_margin_before_edge():
    from hybrid_engine.period_decision_layer import _home_spread_line_to_expected_margin
    quotes = [
        {"payload": {"period": "FULL", "market": "TOTAL", "line": 221.5,
                     "source_provider": "THE_ODDS_API"}},
        {"payload": {"period": "FULL", "market": "HOME_HANDICAP", "line": -4.75,
                     "handicap_orientation_verified": True, "source_provider": "THE_ODDS_API"}},
    ]
    result = market_consensus(quotes, model_total=227.73, model_margin=-2.47)
    assert _home_spread_line_to_expected_margin(-4.75) == pytest.approx(4.75)
    assert result["market_implied_home_margin"] == pytest.approx(4.75)
    # Both values now mean home_score - away_score: -2.47 - (+4.75).
    assert result["edge_home_cover_points"] == pytest.approx(-7.22)
    assert result["market_status"] == "TEK KAYNAK"



def test_positive_home_handicap_line_uses_same_home_margin_axis():
    from hybrid_engine.period_decision_layer import _home_spread_line_to_expected_margin
    quotes = [
        {"payload": {"period":"FULL","market":"TOTAL","line":213.5,
                     "source_provider":"THE_ODDS_API"}},
        {"payload": {"period":"FULL","market":"HOME_HANDICAP","line":7.5,
                     "handicap_orientation_verified":True,"source_provider":"THE_ODDS_API"}},
    ]
    result=market_consensus(quotes, model_total=215.68, model_margin=-4.82)
    assert _home_spread_line_to_expected_margin(7.5) == pytest.approx(-7.5)
    assert result["market_implied_home_margin"] == pytest.approx(-7.5)
    assert result["edge_home_cover_points"] == pytest.approx(2.68)



def test_market_requires_same_provider_for_total_and_home_handicap():
    quotes = [
        {"payload": {"period": "FULL", "market": "TOTAL", "line": 221.5,
                     "source_provider": "THE_ODDS_API"}},
        {"payload": {"period": "FULL", "market": "HOME_HANDICAP", "line": -4.5,
                     "handicap_orientation_verified": True, "source_provider": "IDDAA"}},
    ]
    result = market_consensus(quotes)
    assert result["market_verified"] is False
    assert result["market_status"] == "DOĞRULANMADI"
    assert result["joint_providers"] == []


def test_market_multi_provider_label_requires_two_independent_joint_providers():
    quotes = []
    for provider, total, spread in (("THE_ODDS_API", 221.5, -4.5), ("IDDAA", 222.0, -5.0)):
        quotes.extend([
            {"payload": {"period": "FULL", "market": "TOTAL", "line": total,
                         "source_provider": provider}},
            {"payload": {"period": "FULL", "market": "HOME_HANDICAP", "line": spread,
                         "handicap_orientation_verified": True, "source_provider": provider}},
        ])
    result = market_consensus(quotes)
    assert result["market_verified"] is True
    assert result["market_status"] == "ÇOKLU KAYNAK DOĞRULANDI"
    assert result["joint_provider_count"] == 2

def test_cross_team_pace_uses_paired_historical_game_totals_and_fails_closed():
    rows = _games(1) + _games(2)
    rho, n, method = _cross_team_pace(rows)
    assert n >= 6
    assert -0.35 <= rho <= 0.35
    assert method == "PAIRED_GAME_SCORE_TOTAL_PROXY"
    rho, n, method = _cross_team_pace(rows[:3])
    assert rho == 0.0
    assert method == "INSUFFICIENT_PAIRED_GAME_HISTORY"



def test_insufficient_history_fails_closed():
    with pytest.raises(ValueError, match="INSUFFICIENT_VERIFIED_QUARTER_HISTORY"):
        historical_quarter_matrix(_games(1)[:5], 1, 2)



def test_doubtful_player_without_availability_probability_fails_closed():
    with pytest.raises(ValueError, match="DOUBTFUL_AVAILABILITY_PROBABILITY_REQUIRED"):
        injury_rotation_adjustment([25, 24, 26, 23], [{
            "status": "DOUBTFUL", "minutes": 20, "points_per_minute": 0.5,
        }])



def test_rendered_analysis_uses_real_line_breaks():
    from verified_analysis import render_analysis

    payload = {
        "league": "NBA",
        "home": {"official_name": "Home"},
        "away": {"official_name": "Away"},
        "fixture_start_utc": 1797012000,
        "created_at_utc": 1797000000,
        "prediction_generated_at_utc": 1797000000,
        "prediction": {
            "home": 110.0, "away": 108.0, "total": 218.0,
            "margin": 2.0, "home_handicap": -2.0,
            "halves": {"home": [55.0, 55.0], "away": [54.0, 54.0]},
            "quarters": {"home": [27.0, 28.0, 27.0, 28.0],
                         "away": [26.0, 28.0, 27.0, 27.0]},
            "multilayer": None, "simulation": None,
        },
        "history": {"home": {"n_games": 10}, "away": {"n_games": 10}},
        "provider": "synthetic-test",
        "model_version": "test", "model_digest": "a" * 64,
        "source_digest": "b" * 64,
    }
    rendered = render_analysis(payload)
    assert "\\n" not in rendered
    assert rendered.count("\n") >= 10


def test_build_period_layer_forwards_verified_player_inputs_by_side():
    history = _games(1) + _games(2)
    player = {
        "player": "Verified OUT",
        "status": "OUT",
        "minutes": 30,
        "points_per_minute": 0.7,
        "usage_share": 0.3,
        "assist_load_share": 0.4,
    }
    result = build_period_layer(
        history, 1, 2,
        {"home": [25, 24, 26, 23], "away": [24, 25, 24, 22]},
        player_inputs={"home": [player], "away": []},
    )
    assert result["injury_rotation"]["home"]["status"] == "APPLIED_VERIFIED_INPUTS"
    assert sum(result["injury_rotation"]["home"]["adjusted_quarters"]) < 98
    assert result["injury_rotation"]["away"]["status"] == "UNVERIFIED_NO_PLAYER_INPUTS"
    assert result["injury_rotation"]["away"]["adjusted_quarters"] == [24, 25, 24, 22]
