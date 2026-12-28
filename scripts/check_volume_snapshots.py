"""Faz 2.2: deploy precheck for Fly volume snapshots (reads flyctl JSON; never changes anything).

Usage: python3 scripts/check_volume_snapshots.py SNAPSHOTS_JSON
Passes only when at least one ``vs_`` snapshot exists and the newest one is at most
MAX_AGE_HOURS old. A snapshot without a readable creation time does not count.
"""
from datetime import datetime, timezone
import json
import sys
import time

MAX_AGE_HOURS = 48
TIME_KEYS = ("created_at", "CreatedAt")


def created_utc(row):
    for key in TIME_KEYS:
        value = row.get(key)
        if isinstance(value, str) and value:
            try:
                parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            except ValueError:
                return None
            return None if parsed.tzinfo is None else parsed.astimezone(timezone.utc).timestamp()
    return None


def check(data, now=None):
    """(ok, message) for a flyctl ``volumes snapshots list --json`` document."""
    now = time.time() if now is None else now
    if not isinstance(data, list):
        return False, "Snapshot list is not a JSON array; deploy aborted"
    snaps = [r for r in data if isinstance(r, dict) and isinstance(r.get("id"), str) and r["id"].startswith("vs_")]
    if not snaps:
        return False, "No recoverable existing Fly volume snapshot verified; deploy aborted"
    times = [t for t in (created_utc(r) for r in snaps) if t is not None]
    if not times:
        return False, "No snapshot with a readable creation time; deploy aborted"
    newest = max(times)
    age = (now - newest) / 3600
    if age < -0.1:
        return False, "Newest snapshot is dated in the future; deploy aborted"
    if age > MAX_AGE_HOURS:
        return False, f"Newest snapshot is {age:.1f} h old (limit {MAX_AGE_HOURS} h); deploy aborted"
    return True, f"Existing snapshot recorded (newest {age:.1f} h old, {len(snaps)} snapshots); original volume will not be modified"


def main(argv):
    with open(argv[1], encoding="utf-8") as f:
        ok, message = check(json.load(f))
    print(message, file=sys.stdout if ok else sys.stderr)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
