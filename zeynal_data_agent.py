"""V3.4.1 evidence adapter.

Consumes only source-verified history and evidence already collected by
VerifiedAnalyzeService. It deliberately performs no HTTP requests and does not
bypass the service's shared cache, provider quotas, cooldowns or 16-source cap.
This is an input/coverage contract, not the V3.4.1 prediction engine.
"""
from __future__ import annotations

import math
from datetime import datetime, timezone
from typing import Any

from core.team_identity import digest

FORMAT = "ZEYNAL_V341_EVIDENCE_INPUT_V1"
MAX_EVIDENCE_SOURCES = 16


def _number(value: Any) -> bool:
    return type(value) in (int, float) and math.isfinite(float(value))


def _periods(game: dict, side: str) -> list[float]:
    periods = (game.get("periods") or {}).get(side)
    if not isinstance(periods, (list, tuple)) or len(periods) < 4:
        raise ValueError("V341_HISTORY_QUARTERS_MISSING")
    values = list(periods[:4])
    if any(not _number(value) or value < 0 for value in values):
        raise ValueError("V341_HISTORY_QUARTER_INVALID")
    return [float(value) for value in values]


def _team_history(games: list[dict], team_id: str, cutoff: int) -> dict:
    rows = [
        game for game in games
        if team_id in (str(game.get("home_team_id")), str(game.get("away_team_id")))
        and type(game.get("start_ts_utc")) is int
        and game["start_ts_utc"] < cutoff
        and game.get("completed") is True
        and game.get("periods") is not None
    ]
    rows.sort(key=lambda row: (row["start_ts_utc"], str(row.get("canonical_id", ""))))
    rows = rows[-10:]
    if len(rows) < 6:
        raise ValueError("V341_INSUFFICIENT_VERIFIED_HISTORY")
    pf, pa, games_out = [], [], []
    for game in rows:
        own = "home" if str(game["home_team_id"]) == team_id else "away"
        opp = "away" if own == "home" else "home"
        own_q = _periods(game, own)
        opp_q = _periods(game, opp)
        pf.append(own_q)
        pa.append(opp_q)
        games_out.append({
            "fixture_id": game.get("canonical_id"),
            "start_ts_utc": game["start_ts_utc"],
            "points_for_by_quarter": own_q,
            "points_against_by_quarter": opp_q,
            "regulation_points_for": sum(own_q),
            "regulation_points_against": sum(opp_q),
            "overtime_excluded": True,
        })
    return {
        "last_10_games": games_out,
        "sample_size": len(games_out),
        "quarter_points_for": {
            f"q{i + 1}": sum(row[i] for row in pf) / len(pf) for i in range(4)
        },
        "quarter_points_against": {
            f"q{i + 1}": sum(row[i] for row in pa) / len(pa) for i in range(4)
        },
        # The current verified-history contract contains scores/periods, not
        # possession counts or native team advanced stats. Never infer these.
        "pace": None,
        "offensive_rating": None,
        "defensive_rating": None,
        "advanced_metrics_status": "NOT_AVAILABLE_IN_VERIFIED_HISTORY_RECEIPTS",
    }


def build_v341_evidence(
    *,
    fixture: dict,
    games: list[dict],
    source_pins: list[dict],
    roster_evidence: dict | None = None,
    market_evidence: dict | None = None,
    player_assessment: dict | None = None,
    prediction_generated_at_utc: int,
) -> dict:
    """Build a fixture-bound V3.4.1 input from existing verified service receipts."""
    if not isinstance(fixture, dict):
        raise ValueError("V341_FIXTURE_REQUIRED")
    if type(prediction_generated_at_utc) is not int or prediction_generated_at_utc <= 0:
        raise ValueError("V341_GENERATION_CLOCK_REQUIRED")
    fixture_id = fixture.get("canonical_id")
    start = fixture.get("start_ts_utc")
    home_id, away_id = str(fixture.get("home_team_id", "")), str(fixture.get("away_team_id", ""))
    if (not isinstance(fixture_id, str) or not fixture_id or type(start) is not int
            or prediction_generated_at_utc >= start or not home_id or not away_id or home_id == away_id):
        raise ValueError("V341_FIXTURE_IDENTITY_OR_PREMATCH_CLOCK")

    pins = source_pins if isinstance(source_pins, list) else []
    source_names = set()
    source_hashes = []
    for pin in pins:
        if not isinstance(pin, dict):
            raise ValueError("V341_SOURCE_PIN_INVALID")
        provider = pin.get("provider")
        if isinstance(provider, str) and provider.strip():
            source_names.add(provider.strip().upper())
        source_hash = pin.get("document_sha256") or pin.get("sha256")
        if isinstance(source_hash, str) and len(source_hash) == 64:
            source_hashes.append(source_hash)
    if len(source_names) > MAX_EVIDENCE_SOURCES:
        raise ValueError("V341_EVIDENCE_SOURCE_CAP_EXCEEDED")

    home = _team_history(games, home_id, start)
    away = _team_history(games, away_id, start)

    roster = roster_evidence if isinstance(roster_evidence, dict) else {}
    candidates = roster.get("player_candidates") or []
    verified_players = {
        side: sum(
            1 for row in candidates
            if isinstance(row, dict)
            and str(row.get("team_id")) == team_id
            and row.get("source_verified") is True
            and row.get("model_input") is True
        )
        for side, team_id in (("home", home_id), ("away", away_id))
    }
    assessment = player_assessment if isinstance(player_assessment, dict) else {}
    market = market_evidence if isinstance(market_evidence, dict) else {}
    quotes = market.get("quotes") if isinstance(market.get("quotes"), list) else []

    missing = []
    for side, values in (("home", home), ("away", away)):
        for field in ("pace", "offensive_rating", "defensive_rating"):
            if values[field] is None:
                missing.append(f"{side}.{field}")
    if not quotes:
        missing.append("market.quotes")
    if not verified_players["home"]:
        missing.append("roster.home_verified_players")
    if not verified_players["away"]:
        missing.append("roster.away_verified_players")

    # The existing production history contract supplies period scores, but does
    # not establish pace/ORtg/DRtg. Keep this evidence package unready for any
    # V3.4.1 model requiring those inputs.
    result = {
        "schema": FORMAT,
        "fixture": {
            "league": fixture.get("league"),
            "season": fixture.get("season"),
            "fixture_id": fixture_id,
            "date_utc": fixture.get("date_utc") or datetime.fromtimestamp(start, timezone.utc).isoformat(),
            "home_team_id": home_id,
            "away_team_id": away_id,
            "fixture_start_utc": start,
        },
        "teams": {"home": home, "away": away},
        "roster": {
            "home_verified_players": verified_players["home"],
            "away_verified_players": verified_players["away"],
            "home_has_verified_player_observation": verified_players["home"] > 0,
            "away_has_verified_player_observation": verified_players["away"] > 0,
            "status": "PARTIAL_VERIFIED_PLAYER_OBSERVATIONS" if any(verified_players.values()) else "UNVERIFIED",
            "player_inputs_eligible": assessment.get("eligible") is True,
            "player_inputs_affect_model": assessment.get("eligible") is True,
        },
        "market": {
            "verified_quote_count": len(quotes),
            "status": market.get("status", "VERI_YOK"),
            "market_timestamp": max(
                (q.get("payload", {}).get("observed_at_utc", 0)
                 for q in quotes if isinstance(q, dict)
                 and isinstance(q.get("payload"), dict)
                 and type(q["payload"].get("observed_at_utc")) is int),
                default=None,
            ),
            "quotes": quotes,
        },
        "evidence": {
            "source_count": len(source_names),
            "max_sources": MAX_EVIDENCE_SOURCES,
            "sources": sorted(source_names),
            "source_hashes": sorted(set(source_hashes)),
            "missing_fields": sorted(set(missing)),
            "verification_status": "VERIFIED_HISTORY_PARTIAL" if not missing else "INCOMPLETE",
        },
        "prematch_pbp_required": False,
        "model_status": "NOT_READY" if missing else "READY_FOR_V341_MODEL_VALIDATION",
        "calibration_status": "NOT_CALIBRATED",
        "prediction_generated_at_utc": prediction_generated_at_utc,
    }
    # This adapter publishes evidence, not the production prediction engine's
    # final feature vector. Do not label an evidence fingerprint as a model-input
    # fingerprint: the latter remains unavailable until the engine exposes it.
    result["model_input_sha256"] = None
    result["model_input_status"] = "NOT_EXPOSED_BY_EVIDENCE_ADAPTER"

    # Evidence clocks remain bound: they determine point-in-time admission and
    # freshness. The generation clock is excluded from the evidence-input hash.
    evidence_input_payload = {
        key: value for key, value in result.items()
        if key != "prediction_generated_at_utc"
    }
    evidence_input_sha256 = digest(evidence_input_payload)
    result["evidence_input_sha256"] = evidence_input_sha256
    # Backward-compatible alias. This is an evidence-input hash, NOT a model-input hash.
    result["input_sha256"] = evidence_input_sha256
    result["evidence_payload_sha256"] = digest(result)
    return result
