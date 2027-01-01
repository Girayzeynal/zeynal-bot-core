"""Production-shaped snapshot for the PR-3 card tests (multi-source verified market, NBA roster signals).

Values follow the shape of a real NBA reply (two providers agree on the full-game total and the
home handicap). Synthetic numbers; no real forecast.
"""
from copy import deepcopy

TIMELINE = ("Üretim: 27.12.2026 14:25:20 TSİ\nİlk kalıcı arşiv: 27.12.2026 14:25:21 TSİ\n"
            "Arşiv SHA-256: " + "c" * 64 + "\nArşiv commit makbuzu: DOĞRULANDI\n"
            "Canlı commit makbuzu: DOĞRULANDI\nArşiv paket SHA-256: UYGULANMAZ\n"
            "Yanıt hazırlandı: 27.12.2026 14:25:21 TSİ")

PRE_SIGNALS = [
    {"player": "Player One", "team_abbreviation": "CLE", "status": "OUT", "source_status": "SINGLE_SOURCE_UNCONFIRMED",
     "sources": ["ESPN"], "model_effect_applied": False},
    {"player": "Player Two", "team_abbreviation": "WAS", "status": "DOUBTFUL", "source_status": "SINGLE_SOURCE_UNCONFIRMED",
     "sources": ["ESPN"], "model_effect_applied": False},
    {"player": "Player Three", "team_abbreviation": "WAS", "status": "QUESTIONABLE",
     "source_status": "SINGLE_SOURCE_UNCONFIRMED", "sources": ["ESPN"], "model_effect_applied": False},
]


def quote(provider, market, line, prices, **extra):
    payload = dict(period="FULL", market=market, line=line, source_provider=provider, prices=prices,
                   fixture_id="fixture-1", fixture_start_utc=1900000000, **extra)
    if market == "HOME_HANDICAP":
        payload["handicap_orientation_verified"] = True
    return {"payload": payload, "sha256": "0" * 64}


def known_roster():
    """For tests about market wording: the roster list counts as read and complete (no roster gap)."""
    from unittest.mock import patch
    return patch("hybrid_engine.roster_participation.listing_gap", lambda snapshot, listing: None)


def snapshot(*, pre_signals=None, records=None, league="NBA", calibration_status="NOT_CALIBRATED", quotes=None):
    value = {
        "league": league, "fixture_id": "fixture-1", "fixture_start_utc": 1900000000,
        "created_at_utc": 1800000000, "prediction_generated_at_utc": 1800000000,
        "model_version": "FAZ13_SCORE_MATCHUP_PERIODS_V1_MULTILAYER", "model_digest": "a" * 64,
        "provider": "ESPN", "calibration_status": calibration_status,
        "home": {"official_name": "Cleveland Cavaliers", "provider_id": "5"},
        "away": {"official_name": "Washington Wizards", "provider_id": "27"},
        "prediction": {
            "home": 110.24, "away": 111.66, "total": 221.90, "margin": -1.42,
            "quarters": {"home": [27.88, 28.27, 26.77, 27.32], "away": [28.30, 27.75, 27.40, 28.21]},
            "halves": {"home": [56.15, 54.09], "away": [56.05, 55.61]},
            "simulation": {"simulations": 10000, "total_quantiles": {
                "p05": 199.0, "p25": 213.0, "p50": 222.0, "p75": 231.0, "p95": 245.0}},
            "multilayer": {
                "historical_profile": {
                    "clearest_period": "2Q", "riskiest_period": "1Q", "lowest_variance_period": "2Q",
                    "first_half_confidence": "MEDIUM",
                    "matchup": [
                        {"period": "1Q", "home_expected": 29.7, "away_expected": 27.8, "expected_margin": 1.9, "margin_variance": 118.33, "signal_to_noise": 0.003},
                        {"period": "2Q", "home_expected": 28.3, "away_expected": 27.7, "expected_margin": 0.6, "margin_variance": 29.58, "signal_to_noise": 0.117},
                        {"period": "3Q", "home_expected": 26.8, "away_expected": 27.4, "expected_margin": -0.6, "margin_variance": 31.18, "signal_to_noise": 0.032},
                        {"period": "4Q", "home_expected": 27.3, "away_expected": 28.2, "expected_margin": -0.9, "margin_variance": 38.55, "signal_to_noise": 0.057},
                    ]},
                "rest_adjustment": {"home": {"rest_days": 3, "b2b": False}, "away": {"rest_days": 0, "b2b": True}},
                "injury_rotation": {
                    "home": {"raw_quarters": [27.88, 28.27, 26.77, 27.32], "adjusted_quarters": [27.88, 28.27, 26.77, 27.32],
                             "status": "UNVERIFIED_NO_PLAYER_INPUTS"},
                    "away": {"raw_quarters": [28.30, 27.75, 27.40, 28.21], "adjusted_quarters": [28.30, 27.75, 27.40, 28.21],
                             "status": "UNVERIFIED_NO_PLAYER_INPUTS"}},
                "covariance_simulation": {"simulations": 10000, "scenario_counts": {
                    "TEMEL_KONTROL": 3090, "KOPARMA": 4290, "DIRENIS_SON_TOP": 2620}},
                "market_decision": {
                    "market_verified": True, "market_status": "ÇOKLU KAYNAK", "decision": "LEAN — PLAY DEĞİL",
                    "market_total": 228.5, "market_spread": -11.5, "market_implied_home_margin": 11.5,
                    "p_fair_total_over": 0.494, "no_vig_total_books": 2,
                    "edge_total_points": -6.6, "edge_home_cover_points": -12.92},
            },
        },
        "market_snapshot": quotes if quotes is not None else [
            quote("IDDAA", "TOTAL", 228.5, {"over": 1.85, "under": 1.85}, include_overtime=True),
            quote("ESPN", "TOTAL", 228.5, {"over": 1.91, "under": 1.87}),
            quote("IDDAA", "HOME_HANDICAP", -11.5, {"home": 1.85, "away": 1.85}, include_overtime=True),
            quote("ESPN", "HOME_HANDICAP", -11.5, {"home": 1.91, "away": 1.89}),
        ],
        "evidence_diagnostics": {"market": {
            "market_state": {"line_consensus_status": "VERIFIED_MULTI_SOURCE_LINE"},
            "source_summary": {"sources": ["IDDAA", "ESPN"]}}},
        "roster_evidence": {"records": deepcopy(records or []), "pre_signals": deepcopy(pre_signals or [])},
        "player_input_assessment": {"status": "UNVERIFIED_NO_PLAYER_INPUTS", "eligible": False},
    }
    return value
