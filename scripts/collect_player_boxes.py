"""Oyuncu modeli araştırması: fetch one ESPN game summary per NBA game of a local manifest.

Usage: python3 scripts/collect_player_boxes.py MANIFEST OUTPUT_DIR --live

Each summary is validated by the pinned hybrid_engine.boxes.normalize_box (identity, final status,
team ids, period scores) and then by player_research.player_rows (columns, arithmetic, team totals).
Only the per-player box lines, the document hash and the observation clock are written, as
OUTPUT_DIR/player-boxes-<sha256>.json; raw documents are never kept. Stops on 401/403/429.
Exit 0 = archive written (failures are listed inside it), 1 = error, 2 = not confirmed with --live.
"""
from collections import Counter
import hashlib
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from hybrid_engine.data import load_manifest, local_path  # noqa: E402
from hybrid_engine.player_research import collect_players  # noqa: E402


def run(manifest, output_dir, fetcher, interval=0.6):
    out = local_path(output_dir)
    out.mkdir(parents=True, exist_ok=True)
    cohort, _ = load_manifest(manifest)
    archive = collect_players(cohort, fetcher, interval=interval)
    body = (json.dumps(archive, sort_keys=True, allow_nan=False) + '\n').encode()
    sha = hashlib.sha256(body).hexdigest()
    path = out / f'player-boxes-{sha}.json'
    path.write_bytes(body)
    return path, sha, archive


def main(argv, fetcher=None):
    args = [a for a in argv[1:] if a != '--live']
    if len(args) != 2:
        print(__doc__, file=sys.stderr)
        return 2
    if '--live' not in argv:
        print(json.dumps(dict(status='NOT_CONFIRMED', reason='--live required; nothing fetched')))
        return 2
    if fetcher is None:
        from season_archive_collect import fetch_document as fetcher
    try:
        path, sha, archive = run(args[0], args[1], fetcher)
    except Exception as exc:
        print(json.dumps(dict(status='PLAYER_ARCHIVE_NOT_WRITTEN', error_type=type(exc).__name__, reason=str(exc)[:200])))
        return 1
    print(json.dumps(dict(status='PLAYER_ARCHIVE_WRITTEN', path=str(path), sha256=sha, requested=archive['requested'],
                          verified=len(archive['games']), failures=dict(Counter(f['reason'] for f in archive['failures'])))))
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv))
