"""Faz 3.0: validate a scoreboard date range and print it in chunks of at most 31 dates (no network).

Usage: python3 scripts/faz3_dates.py FIRST_YYYYMMDD LAST_YYYYMMDD
One season envelope (1 July – 30 June), at most 200 days, last date not in the future.
"""
from datetime import date, datetime, timedelta, timezone
import sys

CHUNK = 31          # season_archive_collect plans at most 31 dates per collection
MAX_DAYS = 200


def chunks(first, last, today=None):
    today = today or datetime.now(timezone.utc).date()
    a, b = (datetime.strptime(v, '%Y%m%d').date() for v in (first, last))
    if not a <= b:
        raise ValueError('FIRST_DATE_AFTER_LAST_DATE')
    if b >= today:
        raise ValueError('LAST_DATE_MUST_BE_IN_THE_PAST')
    season = a.year if a.month >= 7 else a.year - 1
    if not date(season, 7, 1) <= b < date(season + 1, 7, 1):
        raise ValueError('RANGE_MUST_STAY_IN_ONE_SEASON')
    days = [(a + timedelta(days=i)).strftime('%Y%m%d') for i in range((b - a).days + 1)]
    if len(days) > MAX_DAYS:
        raise ValueError('RANGE_TOO_LONG')
    return [days[i:i + CHUNK] for i in range(0, len(days), CHUNK)]


def main(argv):
    if len(argv) != 3:
        print(__doc__, file=sys.stderr)
        return 2
    try:
        for chunk in chunks(argv[1], argv[2]):
            print(' '.join(chunk))
    except ValueError as exc:
        print(f'Invalid range: {exc}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv))
