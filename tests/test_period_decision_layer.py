import pytest

from hybrid_engine.period_decision_layer import (
    build_period_layer, covariance_simulation, decision_discipline, historical_quarter_matrix,
    injury_rotation_adjustment, market_consensus, _cross_team_pace,
    head_to_head_quarter_matrix,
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



def test_h2h_quarter_matrix_uses_exact_pair_and_excludes_future_games():
    games = []
    for n in range(3):
        host = 1 if n % 2 == 0 else 2
        games.append({
            "home_team_id": host, "away_team_id": 2 if host == 1 else 1,
            "start_ts_utc": 1000 + n, "canonical_id": f"h2h-{n}",
            "periods": {"home": [25+n, 24, 26, 23], "away": [23, 25+n, 24, 22]}
            if host == 1 else
            {"home": [23, 25+n, 24, 22], "away": [25+n, 24, 26, 23]},
        })
    games.append({
        "home_team_id": 1, "away_team_id": 2,
        "start_ts_utc": 5000, "canonical_id": "future",
        "periods": {"home": [40, 40, 40, 40], "away": [10, 10, 10, 10]},
    })
    result = head_to_head_quarter_matrix(games, 1, 2, asof_utc=4000)
    assert result["status"] == "VERIFIED_H2H_HISTORY"
    assert result["n_games"] == 3
    assert len(result["quarters"]) == 4
    assert result["quarters"][0]["home_points_for"] == pytest.approx(26.0)
    assert result["quarters"][0]["margin_variance"] >= 0
    assert set(result["halves"]) == {"1H", "2H"}


def test_covariance_exposes_sigma_quantiles_and_distribution_matched_market_lines():
    from core.team_identity import digest
    vectors = [[24+n%3, 23+n%4, 25+n%2, 22+n%5] for n in range(10)]
    payload = {
        "period": "1Q", "market": "TOTAL", "line": 50.5,
        "prices": {"over": 1.91, "under": 1.91},
        "source_provider": "THE_ODDS_API", "bookmaker": "Book A",
    }
    result = covariance_simulation(
        [25, 24, 26, 23], [24, 25, 24, 22],
        vectors, vectors, simulations=1000,
        market_quotes=[{"payload": payload, "sha256": digest(payload)}],
    )
    assert result["dispersion"]["total"]["sigma"] > 0
    assert result["dispersion"]["margin"]["p05"] <= result["dispersion"]["margin"]["p95"]
    assert set(result["dispersion"]["quarter_margins"]) == {"1Q", "2Q", "3Q", "4Q"}
    assert set(result["dispersion"]["half_margins"]) == {"1H", "2H"}
    assert result["market_line_comparisons"]["accepted"] == 1
    line = result["market_line_comparisons"]["lines"][0]
    assert line["period"] == "1Q"
    assert line["calibration_status"] == "NOT_CALIBRATED"
    assert line["decision"] == "LEAN — PLAY DEĞİL"
    assert sum(line["raw_probabilities"].values()) == pytest.approx(1.0)
    assert result["coupon_correlation_status"] == "CROSS_FIXTURE_JOINT_PATHS_UNAVAILABLE"


def test_unverified_market_lines_return_explicit_no_data():
    vectors = [[24+n%3, 23+n%4, 25+n%2, 22+n%5] for n in range(10)]
    result = covariance_simulation(
        [25, 24, 26, 23], [24, 25, 24, 22],
        vectors, vectors, simulations=1000,
    )
    assert result["market_line_comparisons"]["status"] == "NO_VERIFIED_MARKET_DATA"
    assert result["market_line_comparisons"]["lines"] == []


def test_context_scenario_does_not_change_projection_without_verified_inputs():
    history = _games(1) + _games(2)
    result = build_period_layer(
        history, 1, 2,
        {"home": [25, 24, 26, 23], "away": [24, 25, 24, 22]},
    )
    assert result["injury_rotation"]["home"]["status"] == "UNVERIFIED_NO_PLAYER_INPUTS"
    assert result["context_evidence"]["scenario"]["score_effect"] == 0.0
    assert result["context_evidence"]["scenario"]["applied_to_projection"] is False
    assert result["context_evidence"]["coach_change"]["status"] == "VERİ YOK"


def test_four_games_in_seven_days_requires_complete_recent_schedule_window():
    from verified_analysis import _rest_adjustment
    fixture_start = 1797350400
    offsets = [20, 17, 14, 11, 9, 8, 6, 4, 2, 1]
    games = []
    for n, days in enumerate(offsets):
        games.append({
            "home_team_id": 1, "away_team_id": 99,
            "start_ts_utc": fixture_start - days * 86400,
            "canonical_id": f"schedule-{n}",
            "periods": {"home": [25, 24, 26, 23], "away": [20, 21, 22, 23]},
        })
    result = _rest_adjustment(games, 1, fixture_start)
    assert result["games_in_prior_7_days"] == 4
    assert result["fourth_game_in_7_days"] is True
    assert result["schedule_status"] == "VERIFIED_4_IN_7"
    incomplete = _rest_adjustment(games[-4:], 1, fixture_start)
    assert incomplete["fourth_game_in_7_days"] is None
    assert incomplete["schedule_status"] == "SCHEDULE_COVERAGE_INSUFFICIENT"
    partial = games[-4:]
    partial[0]["periods"]["home"] = [25, 24, 26]
    partial_result = _rest_adjustment(partial, 1, fixture_start)
    assert partial_result["games_in_prior_7_days"] == 4
    assert partial_result["observations"] == 3


def test_recent_form_is_descriptive_and_never_a_model_input():
    from hybrid_engine.period_decision_layer import recent_form_profile
    history = _games(1)
    result = recent_form_profile(history, 1)
    assert result["status"] == "VERIFIED_LAST_GAMES_DESCRIPTIVE_ONLY"
    assert result["model_input"] is False
    assert result["n_games"] == 10
    assert result["anomaly_status"] in {"NO_3SIGMA_OUTLIER", "POTENTIAL_OUTLIER_REVIEW"}


def test_insufficient_history_fails_closed():
    with pytest.raises(ValueError, match="INSUFFICIENT_VERIFIED_QUARTER_HISTORY"):
        historical_quarter_matrix(_games(1)[:5], 1, 2)



def test_doubtful_player_without_availability_probability_fails_closed():
    with pytest.raises(ValueError, match="DOUBTFUL_AVAILABILITY_PROBABILITY_REQUIRED"):
        injury_rotation_adjustment([25, 24, 26, 23], [{
            "status": "DOUBTFUL", "minutes": 20, "points_per_minute": 0.5,
        }])



def test_analysis_html_split_respects_telegram_utf16_budget_without_losing_lines():
    from verified_analysis import split_analysis_html
    original = "\n".join(
        f"<b>ANALİZ {index}</b> " + ("kanıtlı veri " * 90)
        for index in range(70)
    )
    parts = split_analysis_html(original, limit=3600)
    assert len(parts) > 1
    assert "\n".join(parts) == original
    assert all(len(part.encode("utf-16-le")) // 2 <= 4096 for part in parts)
    assert all(part.count("<b>") == part.count("</b>") for part in parts)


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

def test_pregame_projection_skips_incomplete_historical_period_rows():
    from verified_analysis import project_scores

    history = _games(1) + _games(2)
    # A single malformed historical row must not abort the whole pregame run.
    history[0]["periods"]["home"] = [25, 24, 26]
    prediction, _ = project_scores(history, 1, 2)

    assert len(prediction["quarters"]["home"]) == 4
    assert len(prediction["quarters"]["away"]) == 4
    quality = prediction["multilayer"]["historical_period_quality"]
    assert quality["input_games"] == 20
    assert quality["accepted_games"] == 19
    assert quality["rejected_incomplete_or_invalid_games"] == 1
    assert quality["policy"] == "FOUR_COMPLETE_REGULATION_PERIODS_PER_HISTORICAL_GAME"

