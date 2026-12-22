"""Measure V3 training-data adequacy on real NBA data (read-only, isolated directory).

Collects native ESPN daily scoreboards and per-game summaries for a date range
into a fresh temporary directory (never /data), then prints
V3TrainingStore.readiness(): verified regulation box games, per-team training
games, days since each team's last game, and which nba_dynamic gates fail.

No model is fitted or published, no forecast is created, nothing is written to
the production volume, SQLite, ledgers or archives. Intended for a manual
GitHub Actions run (.github/workflows/v3-training-readiness.yml).
"""
import argparse
from datetime import date, timedelta
import json
from pathlib import Path
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from hybrid_engine.data import Abstain  # noqa: E402
from hybrid_engine.v3_training_store import STOP_REASONS, V3TrainingStore  # noqa: E402
from season_archive_collect import fetch_document  # noqa: E402


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument('--season-start-year', type=int, default=2026)
    parser.add_argument('--first-day', type=date.fromisoformat, required=True)
    parser.add_argument('--last-day', type=date.fromisoformat, required=True)
    parser.add_argument('--request-budget', type=int, default=800)
    parser.add_argument('--interval-seconds', type=float, default=1.0)
    args = parser.parse_args(argv)
    if not args.first_day <= args.last_day or (args.last_day - args.first_day).days > 200:
        parser.error('date range must be ordered and at most 200 days')
    if not 1 <= args.request_budget <= 1000:
        parser.error('request budget must be 1..1000 (keeps a manual run inside its 30-minute job limit)')
    with tempfile.TemporaryDirectory(prefix='v3-readiness-') as folder:
        store = V3TrainingStore(Path(folder) / 'store', fetch_document,
                                daily_request_budget=args.request_budget,
                                total_request_cap=args.request_budget,   # whole run, even across UTC midnight
                                request_interval_seconds=args.interval_seconds)
        days, stopped = {}, None
        day = args.first_day
        while day <= args.last_day and stopped is None:
            try:
                days[day.isoformat()] = store.observe_day(day, args.season_start_year)['completed_finals']
            except Abstain as exc:
                if str(exc) in STOP_REASONS:
                    stopped = str(exc)
                days[day.isoformat()] = str(exc)
            except ValueError as exc:
                days[day.isoformat()] = str(exc)[:100]
            day += timedelta(days=1)
        boxes = dict(verified=0, failures={})
        while stopped is None:
            report = store.acquire_boxes(args.season_start_year, maximum=50)
            boxes['verified'] += report['verified']
            for k, v in report['failures'].items():
                boxes['failures'][k] = boxes['failures'].get(k, 0) + v
            stop = next((k for k in report['failures'] if k in STOP_REASONS), None)
            if stop:
                stopped = stop
            if stop or report['verified'] == 0 or report['remaining'] == 0:
                break
        result = dict(scoreboard_days=days, boxes=boxes, stopped_by=stopped,
                      readiness=store.readiness(args.season_start_year),
                      requests_used=store.requests_total(), request_cap_for_this_run=args.request_budget, production_volume_used=False,
                      model_fitted=False, forecasts_created=0)
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if result['readiness']['status'] == 'V3_TRAINING_DATA_READY' else 2


if __name__ == '__main__':
    raise SystemExit(main())
