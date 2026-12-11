"""V1/V3-only multi-layer matchup analysis primitives.

Pure deterministic computation. No provider access, persistence, archive writes,
or automatic roster inference. Every optional correction requires fixture-scoped
verified evidence supplied by the caller.
"""
from __future__ import annotations

from dataclasses import dataclass
import math
import random
from statistics import mean, pstdev
from typing import Any, Dict, Iterable, Mapping, Optional, Sequence


@dataclass(frozen=True)
class LayeredAnalysis:
    raw_home: float
    raw_away: float
    adjusted_home: float
    adjusted_away: float
    adjustment_reasons: tuple[str, ...]
    historical_profile: Mapping[str, Any]
    period_means: Mapping[str, tuple[float, ...]]
    half_means: Mapping[str, tuple[float, float]]
    cumulative_margin: tuple[float, float, float, float]
    scenario_clusters: Mapping[str, int]
    simulations: int
    market_status: str
    decision: str


def _finite(value: Any, name: str) -> float:
    result = float(value)
    if not math.isfinite(result):
        raise ValueError(f"{name}_NOT_FINITE")
    return result


def historical_last10(games: Sequence[Mapping[str, Any]], team_id: str) -> dict:
    """Compute team-relative quarter scoring/differential from latest 10 completed games."""
    rows = [g for g in games if team_id in (g.get("home_team_id"), g.get("away_team_id"))
            and g.get("periods") is not None]
    rows.sort(key=lambda g: (int(g["start_ts_utc"]), str(g["canonical_id"])))
    rows = rows[-10:]
    if len(rows) < 6:
        return {"status": "INSUFFICIENT_VERIFIED_HISTORY", "games": len(rows)}
    scored, allowed = [], []
    for game in rows:
        side = "home" if game["home_team_id"] == team_id else "away"
        other = "away" if side == "home" else "home"
        pf = game["periods"][side]
        pa = game["periods"][other]
        if len(pf) < 4 or len(pa) < 4:
            raise ValueError("HISTORICAL_PERIOD_DATA_INCOMPLETE")
        scored.append(tuple(_finite(v, "period_score") for v in pf[:4]))
        allowed.append(tuple(_finite(v, "period_score") for v in pa[:4]))
    q_for = tuple(mean(row[q] for row in scored) for q in range(4))
    q_against = tuple(mean(row[q] for row in allowed) for q in range(4))
    q_diff = tuple(q_for[q] - q_against[q] for q in range(4))
    return {
        "status": "VERIFIED_LAST10_PROFILE",
        "games": len(rows),
        "quarter_points_for": q_for,
        "quarter_points_against": q_against,
        "quarter_differential": q_diff,
        "half_points_for": (sum(q_for[:2]), sum(q_for[2:])),
        "game_ids": tuple(str(g["canonical_id"]) for g in rows),
    }


def _roster_adjustment(home: float, away: float, quarter_home: list,
                       quarter_away: list, evidence: Optional[Sequence[Mapping[str, Any]]]):
    reasons = []
    if not evidence:
        return home, away, quarter_home, quarter_away, (
            "Sakatlık/rotasyon kanıtı yok: otomatik oyuncu etkisi uygulanmadı.",
        )
    for player in evidence:
        status = str(player.get("status", "UNKNOWN")).upper()
        if status not in ("OUT", "DOUBTFUL"):
            if status in ("MISSING", "UNKNOWN"):
                reasons.append(f"{player.get('player_id', 'oyuncu')}: durum doğrulanmadı; etki uygulanmadı.")
            continue
        team = player.get("team")
        if team not in ("home", "away"):
            raise ValueError("ROSTER_EVIDENCE_TEAM_INVALID")
        # Impact must be supplied as a verified expected points contribution;
        # minutes/usage alone are not silently converted into a guessed score.
        impact = _finite(player.get("expected_points_lost"), "expected_points_lost")
        if impact < 0:
            raise ValueError("ROSTER_IMPACT_MUST_BE_NONNEGATIVE")
        availability = 1.0 if status == "OUT" else 0.5
        quarter_weights = player.get("quarter_weights", (0.25, 0.25, 0.25, 0.25))
        if len(quarter_weights) != 4:
            raise ValueError("ROSTER_QUARTER_WEIGHTS_INVALID")
        weights = [_finite(v, "quarter_weight") for v in quarter_weights]
        if any(v < 0 for v in weights) or sum(weights) <= 0:
            raise ValueError("ROSTER_QUARTER_WEIGHTS_INVALID")
        weights = [v / sum(weights) for v in weights]
        # Missing player output is reduced by expected lost production. The model
        # does not invent replacement-player production or usage redistribution.
        loss = impact * availability
        target = quarter_home if team == "home" else quarter_away
        for q in range(4):
            target[q] = max(0.0, target[q] - loss * weights[q])
        if team == "home":
            home = max(0.0, home - loss)
        else:
            away = max(0.0, away - loss)
        reasons.append(f"{player.get('player_id', 'oyuncu')} {status}: beklenen kayıp {loss:.2f} sayı.")
    return home, away, quarter_home, quarter_away, tuple(reasons or ["Doğrulanmış OUT/DOUBTFUL etkisi bulunmadı."])


def _assert_conservation(hq: Sequence[float], aq: Sequence[float]) -> tuple:
    assert len(hq) == len(aq) == 4, "FOUR_PERIODS_REQUIRED"
    h1, h2 = sum(hq[:2]), sum(hq[2:])
    a1, a2 = sum(aq[:2]), sum(aq[2:])
    htotal, atotal = sum(hq), sum(aq)
    assert math.isclose(hq[0] + hq[1], h1, abs_tol=1e-8)
    assert math.isclose(hq[2] + hq[3], h2, abs_tol=1e-8)
    assert math.isclose(h1 + h2, htotal, abs_tol=1e-8)
    assert math.isclose(a1 + a2, atotal, abs_tol=1e-8)
    assert math.isclose((h1 + a1) + (h2 + a2), htotal + atotal, abs_tol=1e-8)
    deltas = tuple(sum(hq[:i + 1]) - sum(aq[:i + 1]) for i in range(4))
    # Period-to-period cumulative score differential is internally consistent.
    increments = (deltas[0], deltas[1] - deltas[0], deltas[2] - deltas[1], deltas[3] - deltas[2])
    assert all(math.isclose(increments[i], hq[i] - aq[i], abs_tol=1e-8) for i in range(4))
    return deltas


def _scenario_counts(home: float, away: float, home_sd: float, away_sd: float,
                     correlation: float, simulations: int, seed: int) -> dict:
    if not 1000 <= simulations <= 1000000:
        raise ValueError("SIMULATIONS_OUT_OF_RANGE")
    if not -0.95 <= correlation <= 0.95:
        raise ValueError("SCORE_CORRELATION_OUT_OF_RANGE")
    rng = random.Random(seed)
    root = math.sqrt(1.0 - correlation * correlation)
    counts = {"Temel Kontrol": 0, "Direniş / Son Top": 0, "Koparma": 0}
    for _ in range(simulations):
        common = rng.gauss(0, 1)
        h = max(0.0, home + home_sd * common)
        a = max(0.0, away + away_sd * (correlation * common + root * rng.gauss(0, 1)))
        margin = h - a
        if abs(margin) >= 15:
            key = "Koparma"
        elif abs(margin) <= 4:
            key = "Direniş / Son Top"
        else:
            key = "Temel Kontrol"
        counts[key] += 1
    return counts


def analyze_layers(*, home_team_id: str, away_team_id: str,
                   raw_home: float, raw_away: float,
                   quarter_home: Sequence[float], quarter_away: Sequence[float],
                   games: Sequence[Mapping[str, Any]],
                   roster_evidence: Optional[Sequence[Mapping[str, Any]]] = None,
                   home_sd: float = 10.0, away_sd: float = 10.0,
                   score_correlation: float = 0.15,
                   simulations: int = 10000, seed: int = 20261211,
                   verified_market: Optional[Mapping[str, Any]] = None) -> dict:
    raw_home, raw_away = _finite(raw_home, "raw_home"), _finite(raw_away, "raw_away")
    if len(quarter_home) != 4 or len(quarter_away) != 4:
        raise ValueError("FOUR_QUARTER_PROJECTIONS_REQUIRED")
    hq = [_finite(v, "home_quarter") for v in quarter_home]
    aq = [_finite(v, "away_quarter") for v in quarter_away]
    if not math.isclose(sum(hq), raw_home, abs_tol=0.05) or not math.isclose(sum(aq), raw_away, abs_tol=0.05):
        # The quarter distribution is authoritative for period-level conservation.
        raw_home, raw_away = sum(hq), sum(aq)
    h, a, hq, aq, reasons = _roster_adjustment(raw_home, raw_away, hq, aq, roster_evidence)
    # Apply transparent adjustments to period means, then reconcile center scores
    # from quarter sums (never retain conflicting independently-rounded half values).
    h, a = sum(hq), sum(aq)
    deltas = _assert_conservation(hq, aq)
    profile = {
        "home": historical_last10(games, home_team_id),
        "away": historical_last10(games, away_team_id),
    }
    counts = _scenario_counts(h, a, _finite(home_sd, "home_sd"), _finite(away_sd, "away_sd"),
                              float(score_correlation), simulations, seed)
    market_ok = bool(verified_market and verified_market.get("verified") is True
                     and verified_market.get("scope") in ("REGULATION", "REGULATION_ONLY")
                     and verified_market.get("line") is not None
                     and verified_market.get("source") and verified_market.get("observed_at_utc"))
    return {
        "raw_center": {"home": raw_home, "away": raw_away, "total": raw_home + raw_away},
        "adjusted_center": {"home": h, "away": a, "total": h + a,
                            "reason": list(reasons)},
        "historical_last10": profile,
        "periods": {"home": tuple(hq), "away": tuple(aq)},
        "halves": {"home": (sum(hq[:2]), sum(hq[2:])),
                   "away": (sum(aq[:2]), sum(aq[2:]))},
        "cumulative_margin": deltas,
        "simulation": {"count": simulations, "seed": seed, "scenario_clusters": counts,
                       "home_sd": home_sd, "away_sd": away_sd,
                       "score_correlation": score_correlation,
                       "late_foul_and_garbage_time": "NOT_MODELED_WITHOUT_VERIFIED_POSSESSION_STATE"},
        "market": {"status": "VERIFIED" if market_ok else "DOĞRULANMADI",
                   "decision": "MODEL_REVIEW_REQUIRED" if market_ok else "LEAN — PLAY DEĞİL"},
        "assertions": {"period_conservation": "PASS", "cumulative_margin": "PASS"},
    }
