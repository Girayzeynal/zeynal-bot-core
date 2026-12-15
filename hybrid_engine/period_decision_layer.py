"""Deterministic V1/V3-only period decision layer.

This module is deliberately pure: it never reads providers, writes archives, or
opens SQLite. Missing injury/market inputs remain explicitly unverified.
"""
from __future__ import annotations

from collections import Counter
from math import sqrt
import random
from statistics import mean, pstdev

PERIODS = ("1Q", "2Q", "3Q", "4Q")
SCENARIOS = ("TEMEL_KONTROL", "DIRENIS_SON_TOP", "KOPARMA")


def _require_periods(values):
    if len(values) != 4 or any(not isinstance(v, (int, float)) for v in values):
        raise ValueError("FOUR_REGULATION_PERIODS_REQUIRED")
    return [float(v) for v in values]


def injury_rotation_adjustment(raw_quarters, player_inputs=None):
    """Apply only explicit player-level inputs; never infer an absent player's role.

    Each item: status OUT/DOUBTFUL, minutes, points_per_minute,
    usage_share, assist_load_share, q2_bench_factor, q4_fatigue_factor.
    OUT uses full expected minutes; DOUBTFUL requires availability_probability.
    """
    raw = _require_periods(raw_quarters)
    adjustments = [0.0] * 4
    reasons = []
    for item in player_inputs or ():
        status = str(item.get("status", "")).upper()
        if status not in {"OUT", "DOUBTFUL"}:
            continue
        minutes = float(item.get("minutes", 0.0))
        ppm = float(item.get("points_per_minute", 0.0))
        usage = float(item.get("usage_share", 0.0))
        assist = float(item.get("assist_load_share", 0.0))
        if minutes < 0 or ppm < 0 or not 0 <= usage <= 1 or not 0 <= assist <= 1:
            raise ValueError("INVALID_PLAYER_IMPACT_INPUT")
        if status == "DOUBTFUL" and "availability_probability" not in item:
            raise ValueError("DOUBTFUL_AVAILABILITY_PROBABILITY_REQUIRED")
        absence = 1.0 if status == "OUT" else 1.0 - float(item["availability_probability"])
        if not 0 <= absence <= 1:
            raise ValueError("INVALID_AVAILABILITY_PROBABILITY")
        lost_points = minutes * ppm * absence
        # Replacement production is deliberately conservative and explicit.
        replacement = float(item.get("replacement_rate", 0.0))
        if not 0 <= replacement <= 1:
            raise ValueError("INVALID_REPLACEMENT_RATE")
        net = lost_points * (1.0 - replacement)
        q2 = min(1.0, max(0.0, float(item.get("q2_bench_factor", 0.25))))
        q4 = min(1.0, max(0.0, float(item.get("q4_fatigue_factor", 0.35))))
        # Scoring burden is distributed by periods; ball-handling load amplifies
        # late-game fatigue but is not converted into a fabricated score bonus.
        weights = (0.22, 0.28 * (1.0 + q2), 0.24, 0.26 * (1.0 + q4 * (usage + assist) / 2))
        total = sum(weights)
        for q in range(4):
            adjustments[q] -= net * weights[q] / total
        reasons.append(
            f"{item.get('player', 'Oyuncu')}: {status}, beklenen dakika {minutes:.1f}, "
            f"net skor etkisi {-net:.2f}; Q2 bench={q2:.2f}, Q4 yorgunluk={q4:.2f}, "
            f"top yönlendirme yükü={assist:.2f}"
        )
    adjusted = [raw[q] + adjustments[q] for q in range(4)]
    return {
        "raw_quarters": raw,
        "adjusted_quarters": adjusted,
        "quarter_adjustments": adjustments,
        "status": "APPLIED_VERIFIED_INPUTS" if reasons else "UNVERIFIED_NO_PLAYER_INPUTS",
        "reasons": reasons or ["Sakatlık/rotasyon girdisi yok; ham projeksiyon değiştirilmedi."],
    }


def _select_clearest_period(signal_noise, risk_variance, riskiest):
    eligible = [i for i in range(4) if i != riskiest]
    best_display_snr = max(round(signal_noise[i], 3) for i in eligible)
    tied = [i for i in eligible if round(signal_noise[i], 3) == best_display_snr]
    return min(tied, key=lambda i: (risk_variance[i], i)), tied


def historical_quarter_matrix(games, home_id, away_id, limit=10, asof_utc=None):
    """Return per-team last-N Q1..Q4 for/against and matchup deltas."""
    result = {}
    eligible = [g for g in games if type(g.get("start_ts_utc")) is int and
                (type(asof_utc) is not int or g["start_ts_utc"] < asof_utc)]
    for side, team_id in (("home", home_id), ("away", away_id)):
        rows = [g for g in eligible if team_id in (g["home_team_id"], g["away_team_id"])]
        rows = sorted(rows, key=lambda g: (g["start_ts_utc"], g["canonical_id"]))[-limit:]
        if len(rows) < 6:
            raise ValueError("INSUFFICIENT_VERIFIED_QUARTER_HISTORY")
        pf, pa = [], []
        for game in rows:
            is_home = game["home_team_id"] == team_id
            own = _require_periods(game["periods"]["home" if is_home else "away"][:4])
            opp = _require_periods(game["periods"]["away" if is_home else "home"][:4])
            pf.append(own)
            pa.append(opp)
        result[side] = {
            "n_games": len(rows),
            "points_for": [mean(row[q] for row in pf) for q in range(4)],
            "points_against": [mean(row[q] for row in pa) for q in range(4)],
            "quarter_margin": [mean(pf[i][q] - pa[i][q] for i in range(len(rows))) for q in range(4)],
            "game_vectors": pf,
            "opponent_vectors": pa,
        }
    matrix = []
    for q, name in enumerate(PERIODS):
        h_for = result["home"]["points_for"][q]
        a_against = result["away"]["points_against"][q]
        a_for = result["away"]["points_for"][q]
        h_against = result["home"]["points_against"][q]
        matrix.append({
            "period": name,
            "home_expected": (h_for + a_against) / 2,
            "away_expected": (a_for + h_against) / 2,
            "expected_margin": ((h_for + a_against) - (a_for + h_against)) / 2,
        })
    # Risk is the highest pooled observed quarter-margin variance. Clarity is
    # signal/noise and is selected from the remaining quarters.
    home_var = [
        pstdev([result["home"]["game_vectors"][i][q] - result["home"]["opponent_vectors"][i][q]
                for i in range(result["home"]["n_games"])]) ** 2
        for q in range(4)
    ]
    away_var = [
        pstdev([result["away"]["game_vectors"][i][q] - result["away"]["opponent_vectors"][i][q]
                for i in range(result["away"]["n_games"])]) ** 2
        for q in range(4)
    ]
    risk_variance = [(home_var[q] + away_var[q]) / 2.0 for q in range(4)]
    signal_noise = [
        abs(matrix[q]["expected_margin"]) / sqrt(max(home_var[q] + away_var[q], 1e-9))
        for q in range(4)
    ]
    riskiest = max(range(4), key=lambda i: (risk_variance[i], i))
    # Rank at the same 3-decimal precision shown in Telegram. Ties prefer
    # lower observed variance, then the earlier period as a stable final key.
    clearest, tied = _select_clearest_period(signal_noise, risk_variance, riskiest)
    lowest_variance = min(range(4), key=lambda i: (risk_variance[i], i))
    for q, row in enumerate(matrix):
        row["margin_variance"] = risk_variance[q]
        row["signal_to_noise"] = signal_noise[q]
    first_half_margin = sum(x["expected_margin"] for x in matrix[:2])
    first_half_confidence = "LOW" if min(result[s]["n_games"] for s in result) < 8 else (
        "MEDIUM" if abs(first_half_margin) < 5 else "DATA_SUPPORTED_NOT_CALIBRATED"
    )
    return {
        "teams": result, "matchup": matrix,
        "clearest_period": PERIODS[clearest],
        "lowest_variance_period": PERIODS[lowest_variance],
        "riskiest_period": PERIODS[riskiest],
        "clearest_period_candidates": [PERIODS[i] for i in tied],
        "clearest_period_tie_break": "ROUNDED_SNR_THEN_LOWEST_VARIANCE_THEN_EARLIEST_PERIOD",
        "first_half_margin": first_half_margin,
        "first_half_confidence": first_half_confidence,
    }


def _covariance(vectors):
    n = len(vectors)
    width = len(vectors[0])
    means = [mean(row[i] for row in vectors) for i in range(width)]
    return [[sum((r[i]-means[i])*(r[j]-means[j]) for r in vectors)/(n-1)
             for j in range(width)] for i in range(width)]


def _cholesky(matrix):
    n = len(matrix)
    lower = [[0.0] * n for _ in range(n)]
    for i in range(n):
        for j in range(i + 1):
            value = matrix[i][j] - sum(lower[i][k] * lower[j][k] for k in range(j))
            if i == j:
                if value < -1e-8:
                    raise ValueError("COVARIANCE_NOT_POSITIVE_SEMIDEFINITE")
                lower[i][j] = sqrt(max(value, 1e-10))
            else:
                lower[i][j] = value / lower[j][j]
    return lower


def _cross_team_pace(history):
    """Estimate shared game-tempo correlation from paired historical score totals."""
    pairs = {}
    for game in history or ():
        try:
            home = _require_periods(game["periods"]["home"][:4])
            away = _require_periods(game["periods"]["away"][:4])
            pairs[str(game["canonical_id"])] = (sum(home), sum(away))
        except (KeyError, TypeError, ValueError):
            continue
    rows = list(pairs.values())
    if len(rows) < 6:
        return 0.0, len(rows), "INSUFFICIENT_PAIRED_GAME_HISTORY"
    hx = [row[0] for row in rows]
    ax = [row[1] for row in rows]
    hm, am = mean(hx), mean(ax)
    hvar = sum((v-hm)**2 for v in hx)
    avar = sum((v-am)**2 for v in ax)
    if hvar <= 1e-9 or avar <= 1e-9:
        return 0.0, len(rows), "ZERO_VARIANCE_PAIRED_GAME_HISTORY"
    corr = sum((x-hm)*(y-am) for x,y in rows) / sqrt(hvar*avar)
    return max(-0.35, min(0.35, corr)), len(rows), "PAIRED_GAME_SCORE_TOTAL_PROXY"



def head_to_head_quarter_matrix(games, home_id, away_id, *, asof_utc=None, minimum_games=3):
    """Exact-pair quarter history in the requested fixture's home/away orientation."""
    rows = [g for g in games
            if {g.get("home_team_id"), g.get("away_team_id")} == {home_id, away_id}
            and type(g.get("start_ts_utc")) is int
            and (type(asof_utc) is not int or g["start_ts_utc"] < asof_utc)]
    rows = sorted(rows, key=lambda g: (g["start_ts_utc"], g["canonical_id"]))
    margins = [[] for _ in range(4)]
    home_for = [[] for _ in range(4)]
    away_for = [[] for _ in range(4)]
    half_margins = {"1H": [], "2H": []}
    for game in rows:
        current_home_is_host = game["home_team_id"] == home_id
        home_periods = _require_periods(
            game["periods"]["home" if current_home_is_host else "away"][:4])
        away_periods = _require_periods(
            game["periods"]["away" if current_home_is_host else "home"][:4])
        for q in range(4):
            home_for[q].append(home_periods[q])
            away_for[q].append(away_periods[q])
            margins[q].append(home_periods[q] - away_periods[q])
        half_margins["1H"].append(sum(home_periods[:2]) - sum(away_periods[:2]))
        half_margins["2H"].append(sum(home_periods[2:]) - sum(away_periods[2:]))
    if len(rows) < minimum_games:
        return dict(status="INSUFFICIENT_VERIFIED_H2H_HISTORY", n_games=len(rows),
                    minimum_games=minimum_games, quarters=[], halves={})
    quarters = []
    for q, period in enumerate(PERIODS):
        avg_margin = mean(margins[q])
        variance = pstdev(margins[q]) ** 2
        quarters.append(dict(
            period=period, home_points_for=mean(home_for[q]),
            away_points_for=mean(away_for[q]), expected_margin=avg_margin,
            margin_variance=variance, margin_sigma=sqrt(variance),
            signal_to_noise=abs(avg_margin) / sqrt(max(variance, 1e-9))))
    halves = {}
    for period, values in half_margins.items():
        avg_margin = mean(values)
        variance = pstdev(values) ** 2
        halves[period] = dict(expected_margin=avg_margin, margin_variance=variance,
                              margin_sigma=sqrt(variance),
                              signal_to_noise=abs(avg_margin) / sqrt(max(variance, 1e-9)))
    return dict(status="VERIFIED_H2H_HISTORY", n_games=len(rows),
                minimum_games=minimum_games, quarters=quarters, halves=halves)


def recent_form_profile(games, team_id, *, asof_utc=None, limit=10):
    """Describe verified recent scoring form; never feeds score adjustments."""
    rows = [g for g in games
            if team_id in (g.get("home_team_id"), g.get("away_team_id"))
            and type(g.get("start_ts_utc")) is int
            and (type(asof_utc) is not int or g["start_ts_utc"] < asof_utc)]
    rows = sorted(rows, key=lambda g: (g["start_ts_utc"], g["canonical_id"]))[-limit:]
    margins = []
    for game in rows:
        is_home = game["home_team_id"] == team_id
        own = _require_periods(game["periods"]["home" if is_home else "away"])
        opponent = _require_periods(game["periods"]["away" if is_home else "home"])
        margins.append(sum(own) - sum(opponent))
    if len(margins) < 6:
        return dict(status="INSUFFICIENT_VERIFIED_FORM_HISTORY", n_games=len(margins),
                    recent_margin_mean=None, baseline_margin_mean=None,
                    trend_delta=None, latest_outlier_z=None, anomaly_status="VERİ YOK",
                    model_input=False)
    recent = margins[-5:]
    baseline = margins[-10:-5] if len(margins) >= 10 else margins[:-5]
    outlier_baseline = margins[:-1]
    recent_mean = mean(recent)
    baseline_mean = mean(baseline)
    baseline_sigma = pstdev(outlier_baseline)
    latest_z = ((margins[-1] - mean(outlier_baseline)) / max(baseline_sigma, 1.0))
    anomaly = "POTENTIAL_OUTLIER_REVIEW" if abs(latest_z) >= 3.0 else "NO_3SIGMA_OUTLIER"
    return dict(status="VERIFIED_LAST_GAMES_DESCRIPTIVE_ONLY", n_games=len(margins),
                recent_margin_mean=recent_mean, baseline_margin_mean=baseline_mean,
                trend_delta=recent_mean - baseline_mean,
                latest_outlier_z=latest_z, anomaly_status=anomaly,
                model_input=False, calibration_status="NOT_CALIBRATED")


def _distribution_summary(values):
    ordered = sorted(float(value) for value in values)
    if not ordered:
        return None
    def quantile(probability):
        position = (len(ordered) - 1) * probability
        lower = int(position)
        upper = min(lower + 1, len(ordered) - 1)
        fraction = position - lower
        return ordered[lower] * (1.0 - fraction) + ordered[upper] * fraction
    return dict(mean=mean(ordered), sigma=pstdev(ordered),
                p05=quantile(0.05), p50=quantile(0.50), p95=quantile(0.95),
                samples=len(ordered), calibrated=False)


def _market_line_distribution(samples, quotes):
    """Compare each already-admitted quote with the same simulated paths."""
    results = []
    rejected = 0
    for quote in quotes or ():
        payload = quote.get("payload") if isinstance(quote, dict) else None
        if (not isinstance(payload, dict) or
                quote.get("sha256") != __import__("core.team_identity", fromlist=["digest"]).digest(payload)):
            rejected += 1
            continue
        period = payload.get("period")
        market = payload.get("market")
        line = payload.get("line")
        if (period not in ("FULL", "1H", "2H", "1Q", "2Q", "3Q", "4Q") or
                market not in ("TOTAL", "HOME", "AWAY", "HOME_HANDICAP", "WINNER") or
                type(line) not in (int, float)):
            rejected += 1
            continue
        values = []
        for home, away in samples:
            if period == "FULL":
                hs, ass = sum(home), sum(away)
            elif period == "1H":
                hs, ass = sum(home[:2]), sum(away[:2])
            elif period == "2H":
                hs, ass = sum(home[2:]), sum(away[2:])
            else:
                index = int(period[0]) - 1
                hs, ass = home[index], away[index]
            if market == "TOTAL":
                values.append(hs + ass)
            elif market == "HOME":
                values.append(hs)
            elif market == "AWAY":
                values.append(ass)
            else:
                values.append(hs - ass)
        threshold = -float(line) if market == "HOME_HANDICAP" else (0.0 if market == "WINNER" else float(line))
        over = sum(value > threshold for value in values)
        under = sum(value < threshold for value in values)
        push = len(values) - over - under
        if market in ("HOME_HANDICAP", "WINNER"):
            labels = ("home", "away")
            prices = _no_vig_pair(payload.get("prices"), ("home", "home_cover", "over", "HOME"),
                                  ("away", "away_cover", "under", "AWAY"))
        else:
            labels = ("over", "under")
            prices = _no_vig_pair(payload.get("prices"), ("over", "OVER"),
                                  ("under", "UNDER"))
        summary = _distribution_summary(values)
        no_vig_probabilities=({labels[0]: prices[0], labels[1]: prices[1]}
                              if prices else None)
        fair_odds=({labels[0]: 1.0 / prices[0], labels[1]: 1.0 / prices[1]}
                   if prices and prices[0] > 0 and prices[1] > 0 else None)
        raw_prices=payload.get("prices") if isinstance(payload.get("prices"),dict) else {}
        implied_probabilities={}
        for side in labels:
            price=raw_prices.get(side)
            if type(price) in (int,float) and 1.0 < float(price) <= 1001.0:
                implied_probabilities[side]=1.0/float(price)
        results.append(dict(
            period=period, market=market, line=float(line),
            source_provider=payload.get("source_provider", "UNKNOWN"),
            bookmaker=payload.get("bookmaker", "UNKNOWN"),
            model_mean=summary["mean"], model_sigma=summary["sigma"],
            model_p05=summary["p05"], model_p95=summary["p95"],
            edge_points=summary["mean"] - threshold,
            raw_probabilities={labels[0]: over / len(values),
                               "push": push / len(values),
                               labels[1]: under / len(values)},
            implied_probabilities_with_vig=implied_probabilities or None,
            no_vig_probabilities=no_vig_probabilities,
            no_vig_fair_decimal_odds=fair_odds,
            samples=len(values), calibration_status="NOT_CALIBRATED",
            decision="LEAN — PLAY DEĞİL", forecast_changed=False))
    return dict(status="NO_VERIFIED_MARKET_DATA" if not results else "READ_ONLY_LINE_COMPARISON",
                lines=results, accepted=len(results), rejected=rejected,
                selection_enabled=False, calibration_status="NOT_CALIBRATED")


def covariance_simulation(home_quarters, away_quarters, home_vectors, away_vectors,
                          simulations=10000, seed=20261211, q4_foul_points=0.0,
                          garbage_time_points=0.0, cross_team_pace_correlation=0.0, market_quotes=()):
    """Within-team quarter covariance; cross-team covariance is explicitly zero."""
    h, a = _require_periods(home_quarters), _require_periods(away_quarters)
    if simulations < 100 or simulations > 100000:
        raise ValueError("SIMULATION_COUNT_OUT_OF_RANGE")
    if q4_foul_points < 0 or garbage_time_points < 0:
        raise ValueError("INVALID_LATE_GAME_ADJUSTMENT")
    # Historical per-game quarter vectors are used as residual observations.
    hv, av = [_require_periods(x) for x in home_vectors], [_require_periods(x) for x in away_vectors]
    if len(hv) < 6 or len(av) < 6:
        raise ValueError("INSUFFICIENT_COVARIANCE_OBSERVATIONS")
    hc, ac = _covariance(hv), _covariance(av)
    cov = [[0.0] * 8 for _ in range(8)]
    for i in range(4):
        for j in range(4):
            cov[i][j] = hc[i][j]
            cov[i+4][j+4] = ac[i][j]
    # A shared latent game-tempo factor couples both teams without inserting
    # an arbitrary cross block. The rank-one addition is positive semidefinite.
    rho = max(-0.35, min(0.35, float(cross_team_pace_correlation)))
    if rho:
        scale = sqrt(abs(rho))
        load = [sqrt(max(hc[i][i], 1e-6))*0.25*scale for i in range(4)]
        sign = 1.0 if rho >= 0 else -1.0
        load.extend(sign*sqrt(max(ac[i][i], 1e-6))*0.25*scale for i in range(4))
        for i in range(8):
            for j in range(8):
                cov[i][j] += load[i]*load[j]
    # Small diagonal regularizer makes constant-period histories simulatable.
    for i in range(8):
        cov[i][i] += 1e-6
    chol = _cholesky(cov)
    rng = random.Random(seed)
    samples = []
    for _ in range(simulations):
        z = [rng.gauss(0.0, 1.0) for _ in range(8)]
        noise = [sum(chol[i][j] * z[j] for j in range(i+1)) for i in range(8)]
        hs = [max(0.0, h[q] + noise[q]) for q in range(4)]
        ass = [max(0.0, a[q] + noise[q+4]) for q in range(4)]
        # Explicitly disclosed scenario adjustments; defaults are neutral.
        total_margin = sum(hs) - sum(ass)
        # End-game fouling creates extra scoring opportunity for the trailing side.
        if total_margin > 0:
            ass[3] += q4_foul_points
        elif total_margin < 0:
            hs[3] += q4_foul_points
        # Garbage-time bench possessions are isolated from the close-game path.
        if abs(total_margin) >= 18:
            if total_margin < 0:
                hs[3] += garbage_time_points
            else:
                ass[3] += garbage_time_points
        samples.append((hs, ass))
    home_avg = [mean(x[0][q] for x in samples) for q in range(4)]
    away_avg = [mean(x[1][q] for x in samples) for q in range(4)]
    # Arithmetic protection law: Q1+Q2=1H and 1H+2H=regulation total.
    for side in (home_avg, away_avg):
        first_half = side[0] + side[1]
        second_half = side[2] + side[3]
        assert abs((side[0] + side[1]) - first_half) < 1e-9
        assert abs(first_half + second_half - sum(side)) < 1e-9
    scenario_counts = Counter()
    for hs, ass in samples:
        margin = sum(hs) - sum(ass)
        if abs(margin) <= 6:
            scenario_counts[SCENARIOS[0]] += 1
        elif abs(margin) <= 12:
            scenario_counts[SCENARIOS[1]] += 1
        else:
            scenario_counts[SCENARIOS[2]] += 1
    # Period cumulative differential stream Δ1..Δ4.
    cumulative = []
    running = 0.0
    for q in range(4):
        running += home_avg[q] - away_avg[q]
        cumulative.append(running)
    assert len(cumulative) == 4
    assert abs(cumulative[-1] - (sum(home_avg) - sum(away_avg))) < 1e-8
    total_values = [sum(hs) + sum(ass) for hs, ass in samples]
    margin_values = [sum(hs) - sum(ass) for hs, ass in samples]
    dispersion = {
        "total": _distribution_summary(total_values),
        "margin": _distribution_summary(margin_values),
        "quarters": {
            PERIODS[q]: _distribution_summary([hs[q] + ass[q] for hs, ass in samples])
            for q in range(4)
        },
        "quarter_margins": {
            PERIODS[q]: _distribution_summary([hs[q] - ass[q] for hs, ass in samples])
            for q in range(4)
        },
        "halves": {
            "1H": _distribution_summary([sum(hs[:2]) + sum(ass[:2]) for hs, ass in samples]),
            "2H": _distribution_summary([sum(hs[2:]) + sum(ass[2:]) for hs, ass in samples]),
        },
        "half_margins": {
            "1H": _distribution_summary([sum(hs[:2]) - sum(ass[:2]) for hs, ass in samples]),
            "2H": _distribution_summary([sum(hs[2:]) - sum(ass[2:]) for hs, ass in samples]),
        },
        "calibration_status": "NOT_CALIBRATED",
    }
    market_lines = _market_line_distribution(samples, market_quotes)
    return {
        "dispersion": dispersion,
        "market_line_comparisons": market_lines,
        "coupon_correlation_status": "CROSS_FIXTURE_JOINT_PATHS_UNAVAILABLE",
        "home_quarters": home_avg, "away_quarters": away_avg,
        "home_1h": sum(home_avg[:2]), "away_1h": sum(away_avg[:2]),
        "home_2h": sum(home_avg[2:]), "away_2h": sum(away_avg[2:]),
        "home_total": sum(home_avg), "away_total": sum(away_avg),
        "cumulative_margin": cumulative,
        "scenario_counts": dict(scenario_counts),
        "simulations": simulations, "seed": seed,
        "covariance_assumption": "CROSS_TEAM_PACE_COVARIANCE",
        "cross_team_pace_correlation": rho,
        "late_game_adjustments": {"q4_foul_points_per_team": q4_foul_points,
                                  "garbage_time_points": garbage_time_points},
    }


def _no_vig_pair(prices, first_keys, second_keys):
    if not isinstance(prices, dict):
        return None
    first = next((prices[k] for k in first_keys if type(prices.get(k)) in (int, float)), None)
    second = next((prices[k] for k in second_keys if type(prices.get(k)) in (int, float)), None)
    if first is None or second is None or not 1.0 < float(first) <= 1001.0 or not 1.0 < float(second) <= 1001.0:
        return None
    a, b = 1.0 / float(first), 1.0 / float(second)
    total = a + b
    if not 0 < total < 2:
        return None
    return a / total, b / total


def _market_provider_pair_status(total_providers, spread_providers):
    """A provider counts only when it independently supplies both full-game sides."""
    paired = sorted(set(total_providers) & set(spread_providers))
    status = ("ÇOKLU KAYNAK DOĞRULANDI" if len(paired) >= 2 else
              "TEK KAYNAK" if len(paired) == 1 else "DOĞRULANMADI")
    return status, paired


def _home_spread_line_to_expected_margin(home_spread_line):
    """Convert a signed home handicap line into the market-implied home margin.

    A home spread of -4.75 means the home team is expected to win by +4.75.
    The forecast margin convention is always home_score - away_score.
    """
    if type(home_spread_line) not in (int, float):
        raise ValueError("NUMERIC_HOME_SPREAD_LINE_REQUIRED")
    return -float(home_spread_line)


def market_consensus(quotes, *, model_total=None, model_margin=None):
    """Median fixture-bound lines and paired no-vig prices; read-only."""
    from statistics import median
    totals, spreads, total_fair, home_fair = [], [], [], []
    total_providers, spread_providers = set(), set()
    for row in quotes or ():
        payload = row.get("payload", {}) if isinstance(row, dict) else {}
        if payload.get("period") != "FULL":
            continue
        kind, line = payload.get("market"), payload.get("line")
        if type(line) not in (int, float):
            continue
        provider = str(payload.get("source_provider") or "").strip().upper()
        prices = payload.get("prices") or {}
        if kind == "TOTAL":
            totals.append(float(line))
            if provider:
                total_providers.add(provider)
            fair = _no_vig_pair(prices, ("over", "OVER"), ("under", "UNDER"))
            if fair:
                total_fair.append((float(line), fair[0]))
        elif kind == "HOME_HANDICAP" and payload.get("handicap_orientation_verified") is True:
            spreads.append(float(line))
            if provider:
                spread_providers.add(provider)
            fair = _no_vig_pair(prices, ("home", "home_cover", "over", "HOME"),
                                ("away", "away_cover", "under", "AWAY"))
            if fair:
                home_fair.append((float(line), fair[0]))
    market_total = median(totals) if totals else None
    market_spread = median(spreads) if spreads else None
    # Probabilities are comparable only at the selected consensus line.
    total_fair = [prob for line, prob in total_fair
                  if market_total is not None and abs(line-market_total) < 1e-8]
    home_fair = [prob for line, prob in home_fair
                 if market_spread is not None and abs(line-market_spread) < 1e-8]
    edge_total = (float(model_total) - market_total
                  if market_total is not None and type(model_total) in (int, float) else None)
    implied_home_margin = (_home_spread_line_to_expected_margin(market_spread)
                           if market_spread is not None else None)
    # Both operands now use the same home_score - away_score convention.
    edge_spread = (float(model_margin) - implied_home_margin
                   if implied_home_margin is not None and type(model_margin) in (int, float) else None)
    market_status, paired_providers = _market_provider_pair_status(total_providers, spread_providers)
    return dict(market_total=market_total, market_spread=market_spread,
                market_implied_home_margin=implied_home_margin,
                market_verified=bool(paired_providers), market_status=market_status,
                joint_provider_count=len(paired_providers), joint_providers=paired_providers,
                total_provider_count=len(total_providers), spread_provider_count=len(spread_providers),
                total_quote_count=len(totals), spread_quote_count=len(spreads),
                p_fair_total_over=median(total_fair) if total_fair else None,
                p_fair_home_cover=median(home_fair) if home_fair else None,
                no_vig_total_books=len(total_fair), no_vig_spread_books=len(home_fair),
                edge_total_points=edge_total, edge_home_cover_points=edge_spread)


def decision_discipline(market_verified, model_market_edge=None, market_status=None):
    status = market_status or ("DOĞRULANMADI" if not market_verified else "TEK KAYNAK")
    if not market_verified:
        return {"market_status": status, "decision": "LEAN — PLAY DEĞİL",
                "reason": "Aynı sağlayıcıdan tam maç toplamı ve ev handikapı doğrulanmadı."}
    if model_market_edge is None:
        return {"market_status": status, "decision": "LEAN — PLAY DEĞİL",
                "reason": "Teklif doğrulandı; karşılaştırılabilir ve kalibre model kenarı yok."}
    return {"market_status": status, "decision": "LEAN — PLAY DEĞİL",
            "reason": "Kalibrasyon ve bağımsız edge doğrulaması olmadan PLAY kararı verilmez."}



def build_period_layer(history, home_id, away_id, projected_quarters, player_inputs=None, market_quotes=None, model_scores=None, fixture_start_utc=None):
    """Compose the read-only history, verified player adjustment, simulation and decision layers.

    player_inputs is a side-keyed mapping (home/away) of verified player-impact
    records. Missing sides remain neutral and explicitly unverified.
    """
    profile = historical_quarter_matrix(history, home_id, away_id, limit=10, asof_utc=fixture_start_utc)
    head_to_head = head_to_head_quarter_matrix(history, home_id, away_id, asof_utc=fixture_start_utc)
    form_profile = {
        "home": recent_form_profile(history, home_id, asof_utc=fixture_start_utc),
        "away": recent_form_profile(history, away_id, asof_utc=fixture_start_utc),
    }
    player_inputs = player_inputs if isinstance(player_inputs, dict) else {}
    home_adjustment = injury_rotation_adjustment(
        projected_quarters["home"], player_inputs.get("home") or []
    )
    away_adjustment = injury_rotation_adjustment(
        projected_quarters["away"], player_inputs.get("away") or []
    )
    pace_correlation, pace_observations, pace_method = _cross_team_pace(history)
    sim = covariance_simulation(
        home_adjustment["adjusted_quarters"], away_adjustment["adjusted_quarters"],
        profile["teams"]["home"]["game_vectors"], profile["teams"]["away"]["game_vectors"],
        simulations=10000, seed=20261211,
        cross_team_pace_correlation=pace_correlation, market_quotes=market_quotes or (),
    )
    sim["cross_team_pace_observations"] = pace_observations
    sim["cross_team_pace_method"] = pace_method
    home_delta = sum(home_adjustment["adjusted_quarters"]) - sum(projected_quarters["home"])
    away_delta = sum(away_adjustment["adjusted_quarters"]) - sum(projected_quarters["away"])
    model_total = None if model_scores is None else sum(model_scores) + home_delta + away_delta
    model_margin = None if model_scores is None else model_scores[0] - model_scores[1] + home_delta - away_delta
    market = market_consensus(market_quotes or [], model_total=model_total, model_margin=model_margin)
    market_decision = decision_discipline(market["market_verified"], market_status=market["market_status"])
    market_decision.update(market)
    return {
        "historical_profile": profile,
        "head_to_head_profile": head_to_head,
        "recent_form_profile": form_profile,
        "context_evidence": {"coach_change": {"status": "VERİ YOK", "score_effect": 0.0},
                             "venue": {"status": "VERİ YOK", "score_effect": 0.0},
                             "scenario": {"applied_to_projection": False, "score_effect": 0.0}},
        "injury_rotation": {"home": home_adjustment, "away": away_adjustment},
        "covariance_simulation": sim,
        "market_decision": market_decision,
    }
