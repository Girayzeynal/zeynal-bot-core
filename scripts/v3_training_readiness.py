"""Measure V3 training-data adequacy on real NBA data (read-only, isolated directory).

Collects native ESPN daily scoreboards and per-game summaries for a date range
into a fresh temporary directory (never /data), then prints one status:

  READY (exit 0)                  collection complete and nba_dynamic gates met
  NOT_READY (2)                   collection complete, gates not met
  COLLECTION_INCOMPLETE (3)       some days or game summaries were not collected
  SOURCE_ERROR (4)                the source refused, failed or rate limited
  STORE_INTEGRITY_ERROR (5)       a stored record failed verification

READY is never reported for a partial collection.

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
from hybrid_engine.v3_training_store import INTEGRITY_ERRORS, SOURCE_FAILURES, STOP_REASONS, V3TrainingStore  # noqa: E402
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
        parser.error('request budget must be 1..1000 (keeps a manual run inside its 45-minute job limit)')
    with tempfile.TemporaryDirectory(prefix='v3-readiness-') as folder:
        store = V3TrainingStore(Path(folder) / 'store', fetch_document,
                                daily_request_budget=2000,                 # the per-run cap below binds
                                total_request_cap=args.request_budget,   # whole run, even across UTC midnight
                                request_interval_seconds=args.interval_seconds)
        days, stopped, integrity_error = {}, None, None
        day = args.first_day
        while day <= args.last_day:
            if stopped is not None or integrity_error is not None:
                days[day.isoformat()] = 'NOT_ATTEMPTED_' + (integrity_error or stopped)
            else:
                try:
                    days[day.isoformat()] = store.observe_day(day, args.season_start_year)['completed_finals']
                except Abstain as exc:
                    if str(exc) in STOP_REASONS:
                        stopped = str(exc)
                    days[day.isoformat()] = str(exc)
                except ValueError as exc:
                    if str(exc) in INTEGRITY_ERRORS:
                        integrity_error = str(exc)
                    days[day.isoformat()] = str(exc)[:100]
            day += timedelta(days=1)
        boxes = dict(verified=0, failures={})
        readiness, pending = None, None
        try:
            while stopped is None and integrity_error is None:
                report = store.acquire_boxes(args.season_start_year, maximum=50)
                boxes['verified'] += report['verified']
                for k, v in report['failures'].items():
                    boxes['failures'][k] = boxes['failures'].get(k, 0) + v
                stopped = next((k for k in report['failures'] if k in STOP_REASONS), None)
                if stopped or report['verified'] == 0 or report['remaining'] == 0:
                    break
            if integrity_error is None:
                pending = store.pending_boxes(args.season_start_year)
                readiness = store.readiness(args.season_start_year)
        except ValueError as exc:
            integrity_error = integrity_error or str(exc)[:100]
        try:                                     # reporting must not crash on a broken state file
            requests_used = store.requests_total()
        except ValueError as exc:
            requests_used = None
            integrity_error = integrity_error or str(exc)[:100]
        failed_days = sorted(d for d, v in days.items() if not isinstance(v, int))
        source_failures = sorted({v for v in list(days.values()) + list(boxes['failures'])
                                  if isinstance(v, str) and v.replace('NOT_ATTEMPTED_', '') in SOURCE_FAILURES})
        # Precedence: a store that does not verify > a source that failed > a partial
        # collection > the model gates. READY requires a complete collection.
        if integrity_error:
            status, code = 'STORE_INTEGRITY_ERROR', 5
        elif source_failures:
            status, code = 'SOURCE_ERROR', 4
        elif failed_days or pending or stopped:
            status, code = 'COLLECTION_INCOMPLETE', 3
        elif readiness['status'] == 'V3_TRAINING_DATA_READY':
            status, code = 'READY', 0
        else:
            status, code = 'NOT_READY', 2
        result = dict(status=status, scoreboard_days=days, failed_days=failed_days, boxes=boxes,
                      boxes_still_missing=pending, stopped_by=stopped, source_failures=source_failures,
                      store_integrity_error=integrity_error, model_gates=readiness,
                      requests_used=requests_used, request_cap_for_this_run=args.request_budget,
                      production_volume_used=False, model_fitted=False, forecasts_created=0)
    print(json.dumps(result, indent=2, sort_keys=True))
    return code

if __name__ == '__main__':
    raise SystemExit(main())
