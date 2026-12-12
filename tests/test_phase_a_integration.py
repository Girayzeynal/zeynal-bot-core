"""Phase A integration regressions for ET rest normalization and score deltas."""
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from verified_analysis import _rest_adjustment, project_scores


def _et_timestamp(value):
    return int(datetime.strptime(value, "%Y-%m-%d %H:%M").replace(
        tzinfo=ZoneInfo("America/New_York")).timestamp())


def _history():
    rows = []
    for n in range(10):
        home_id, away_id = ("H", "A") if n % 2 == 0 else ("A", "H")
        hq = [25 + n % 2, 24 + n % 3, 26 + n % 2, 24 + n % 4]
        aq = [23 + n % 3, 24 + n % 2, 23 + n % 4, 24 + n % 2]
        rows.append({
            "home_team_id": home_id, "away_team_id": away_id,
            "start_ts_utc": 1_800_000_000 + n * 86400,
            "canonical_id": f"game-{n}", "provider_fixture_ids": [str(n)],
            "periods": {"home": hq, "away": aq},
        })
    return rows


def test_rest_days_use_et_calendar_not_turkey_calendar_boundary():
    game = {
        "home_team_id": "H", "away_team_id": "A",
        "start_ts_utc": _et_timestamp("2026-12-10 23:00"),
        "canonical_id": "last", "periods": {"home": [25]*4, "away": [24]*4},
    }
    target = _et_timestamp("2026-12-12 00:30")
    result = _rest_adjustment([game], "H", target)
    # TSİ dates differ by one day, but ET calendar dates differ by two:
    # there is one full rest day, not a back-to-back.
    assert result["rest_days"] == 1
    assert result["b2b"] is False
    assert result["timezone"] == "America/New_York"


def test_verified_player_impact_changes_top_level_score_projection():
    history = _history()
    baseline, _ = project_scores(history, "H", "A")
    adjusted, _ = project_scores(history, "H", "A", player_inputs={
        "home": [{
            "player": "Verified OUT", "status": "OUT", "minutes": 30,
            "points_per_minute": 0.7, "usage_share": 0.3,
            "assist_load_share": 0.4, "replacement_rate": 0.0,
        }],
        "away": [],
    })
    assert adjusted["multilayer"]["injury_rotation"]["home"]["status"] == "APPLIED_VERIFIED_INPUTS"
    assert adjusted["home"] == pytest.approx(baseline["home"] - 21.0)
    assert adjusted["away"] == pytest.approx(baseline["away"])
    assert sum(adjusted["quarters"]["home"]) == pytest.approx(
        sum(baseline["quarters"]["home"]) - 21.0
    )

def test_b2b_score_coefficient_is_shrunk_from_separated_historical_groups():
    days = ("2026-12-01 20:00", "2026-12-02 20:00", "2026-12-04 20:00",
            "2026-12-05 20:00", "2026-12-07 20:00", "2026-12-08 20:00",
            "2026-12-10 20:00", "2026-12-11 20:00", "2026-12-13 20:00",
            "2026-12-14 20:00")
    games = []
    for index, day in enumerate(days):
        points = 90 if index % 2 else 100
        quarter = points // 4
        games.append({
            "home_team_id": "H", "away_team_id": "A",
            "start_ts_utc": _et_timestamp(day),
            "canonical_id": f"rest-{index}",
            "periods": {"home": [quarter] * 4, "away": [24] * 4},
        })
    target = _et_timestamp("2026-12-15 20:00")
    result = _rest_adjustment(games, "H", target)
    assert result["rest_days"] == 0
    assert result["b2b"] is True
    assert result["status"] == "SHRUNK_HISTORICAL_ASSOCIATION_NOT_CAUSAL"
    assert result["score_delta"] == pytest.approx(-2.0)

