"""Independent NBA box-score training store for the V3 candidate (research only).

Purpose: give hybrid_engine.nba_dynamic (V3) a league-wide, point-in-time NBA
training cohort without the V2 adaptive worker, its FeatureStore or its
directory, and without touching /data, SQLite, ledgers or archives.

Inputs are native ESPN documents only:
* daily scoreboard  .../nba/scoreboard?dates=YYYYMMDD&limit=1000   -> completed finals
* per-game summary  .../nba/summary?event=<id>                     -> team box totals

Every derivation reuses registered, pinned primitives unchanged:
season_archive_inventory.archive_catalog/validate_catalog,
historical_research.historical_rows, hybrid_engine.boxes.url_for/normalize_box
and hybrid_engine.availability.effective_box_time.

Rules:
* A box receipt is stored only after normalize_box() accepts it against its
  fixture; a rejected document is never stored and never becomes a training row.
* Overtime games stay out of box acquisition (V3 fits regulation rates only).
* Stored files are content-addressed and never overwritten.
* Source requests are rate limited, cooled down after HTTP 403/429 and capped
  per UTC day; an exhausted budget is reported, not bypassed.
* cohort() returns the exact row shape nba_dynamic.fit() consumes and admits a
  row or a box only when it was observed at or before the requested cutoff.
"""
from copy import deepcopy
from datetime import date, datetime, timezone
import json
import os
from pathlib import Path
import re
import time

from core.team_identity import digest
from historical_research import historical_rows
from hybrid_engine.availability import effective_box_time
from hybrid_engine.boxes import normalize_box, publish_json, url_for
from hybrid_engine.data import STRICT, Abstain, available_at, regulation
from season_archive_inventory import archive_catalog

FORMAT = 'V3_NBA_TRAINING_STORE_V1'
SCOREBOARD = 'https://site.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard?dates={day}&limit=1000'
MAX_SOURCE_FILES = 512
MAX_BOX_FILES = 2048
MAX_FILE_BYTES = 16 * 1024 * 1024
MAX_STORE_BYTES = 512 * 1024 * 1024
DEFAULT_DAILY_REQUESTS = 200
COOLDOWN_SECONDS = 900


def _refuse_production_volume(path):
    real = os.path.realpath(path)
    if real == '/data' or real.startswith('/data/'):
        raise ValueError('V3_STORE_MUST_BE_ISOLATED_FROM_PRODUCTION_VOLUME')
    return Path(real)


def _checked_receipt(receipt, url):
    if (not isinstance(receipt, dict) or receipt.get('provider') != 'ESPN' or
            receipt.get('status') != 'DOCUMENT_RECEIVED' or receipt.get('http_status') != 200 or
            receipt.get('source_url') != url or not isinstance(receipt.get('document'), dict) or
            digest(receipt['document']) != receipt.get('document_sha256') or
            any(type(receipt.get(k)) is not int for k in ('observed_at_utc', 'ingested_at_utc')) or
            not 0 < receipt['observed_at_utc'] <= receipt['ingested_at_utc'] <= int(time.time())):
        raise ValueError('V3_NATIVE_RECEIPT_PIN_OR_CLOCK')
    return receipt


def _catalog(receipt, season_start_year):
    return archive_catalog(receipt['document'], provider='ESPN', season_start_year=season_start_year,
                           observed_at_utc=receipt['observed_at_utc'],
                           ingested_at_utc=receipt['ingested_at_utc'], regular_season_filter=True)


class V3TrainingStore:
    def __init__(self, directory, fetcher, *, daily_request_budget=DEFAULT_DAILY_REQUESTS,
                 request_interval_seconds=1.0, sleep=time.sleep):
        if type(daily_request_budget) is not int or not 1 <= daily_request_budget <= 2000:
            raise ValueError('V3_DAILY_REQUEST_BUDGET_INVALID')
        if not 0 <= request_interval_seconds <= 10:
            raise ValueError('V3_REQUEST_INTERVAL_INVALID')
        self.root = _refuse_production_volume(directory)
        self.fetcher = fetcher
        self.daily_request_budget = daily_request_budget
        self.interval = float(request_interval_seconds)
        self.sleep = sleep
        self._last_request = None
        self.sources = self.root / 'scoreboards'
        self.boxes = self.root / 'boxes'
        for folder in (self.root, self.sources, self.boxes):
            folder.mkdir(parents=True, exist_ok=True)
            if folder.is_symlink():
                raise ValueError('V3_STORE_SYMLINK_REFUSED')

    # ---- source budget -------------------------------------------------
    def _budget_path(self):
        return self.root / ('requests-' + datetime.now(timezone.utc).strftime('%Y%m%d') + '.json')

    def requests_today(self):
        path = self._budget_path()
        if not path.exists():
            return 0
        value = json.loads(path.read_text())
        if type(value.get('count')) is not int or value['count'] < 0:
            raise ValueError('V3_REQUEST_BUDGET_STATE_INVALID')
        return value['count']

    def _cooldown_until(self):
        path = self.root / 'cooldown.json'
        return json.loads(path.read_text())['until_utc'] if path.exists() else 0

    def _fetch(self, url):
        now = int(time.time())
        if self._cooldown_until() > now:
            raise Abstain('V3_SOURCE_COOLDOWN_ACTIVE')
        used = self.requests_today()
        if used >= self.daily_request_budget:
            raise Abstain('V3_DAILY_REQUEST_BUDGET_EXHAUSTED')
        if self._last_request is not None and self.interval:
            delay = self._last_request + self.interval - time.monotonic()
            if delay > 0:
                self.sleep(delay)
        self._last_request = time.monotonic()
        temporary = self._budget_path().with_suffix('.tmp')
        temporary.write_text(json.dumps(dict(count=used + 1)))
        os.replace(temporary, self._budget_path())
        receipt = self.fetcher('ESPN', url)
        if isinstance(receipt, dict) and receipt.get('http_status') in (403, 429):
            until = int(time.time()) + max(COOLDOWN_SECONDS, int(receipt.get('retry_after_seconds') or 0))
            temporary = (self.root / 'cooldown.json').with_suffix('.tmp')
            temporary.write_text(json.dumps(dict(until_utc=until, http_status=receipt['http_status'])))
            os.replace(temporary, self.root / 'cooldown.json')
            raise Abstain('V3_SOURCE_RATE_LIMITED')
        if not isinstance(receipt, dict) or receipt.get('status') != 'DOCUMENT_RECEIVED':
            raise Abstain('V3_SOURCE_UNAVAILABLE')
        return receipt

    def _within_store_budget(self, folder, limit):
        files = list(folder.glob('*.json'))
        total = sum(p.stat().st_size for p in self.root.rglob('*.json'))
        if len(files) >= limit or total >= MAX_STORE_BYTES:
            raise ValueError('V3_STORE_BUDGET_EXCEEDED')

    # ---- collection ----------------------------------------------------
    def observe_day(self, day, season_start_year):
        """Fetch one native daily scoreboard and keep it if it replays as a catalog."""
        if not isinstance(day, date) or type(season_start_year) is not int:
            raise ValueError('V3_DAY_AND_SEASON_REQUIRED')
        url = SCOREBOARD.format(day=day.strftime('%Y%m%d'))
        receipt = _checked_receipt(self._fetch(url), url)
        return self.add_scoreboard(receipt, season_start_year)

    def add_scoreboard(self, receipt, season_start_year):
        url = receipt.get('source_url', '') if isinstance(receipt, dict) else ''
        if not re.fullmatch(re.escape(SCOREBOARD.split('{day}')[0]) + r'[0-9]{8}&limit=1000', url):
            raise ValueError('V3_SCOREBOARD_URL_REQUIRED')
        _checked_receipt(receipt, url)
        bundle = _catalog(receipt, season_start_year)
        completed = sum(1 for g in bundle['payload']['fixtures'] if g['completed'])
        key = digest(dict(year=season_start_year, url=url, fixtures=digest(bundle['payload']['fixtures'])))
        path = self.sources / ('scoreboard-' + key + '.json')
        if not path.exists():
            self._within_store_budget(self.sources, MAX_SOURCE_FILES)
            publish_json(path, dict(season_start_year=season_start_year, receipt=receipt))
        return dict(completed_finals=completed, stored=path.name)

    def _read(self, path):
        if path.is_symlink() or path.stat().st_size > MAX_FILE_BYTES:
            raise ValueError('V3_STORE_FILE_REFUSED')
        return json.loads(path.read_text())

    def _box_path(self, row):
        return self.boxes / (digest(dict(provider=row['provider'], url=url_for(row))) + '.json')

    def acquire_boxes(self, season_start_year, *, maximum=8):
        """Fetch summaries for regulation finals that still lack a verified box."""
        if type(maximum) is not int or not 1 <= maximum <= 50:
            raise ValueError('V3_BOX_BATCH_BUDGET')
        rows = [v[0] for v in self._rows(season_start_year, int(time.time()))]
        wanted = [r for r in rows if r['periods'] and all(len(r['periods'][s]) == 4 for s in ('home', 'away'))
                  and not self._box_path(r).exists()]
        wanted.sort(key=lambda r: (-r['fixture_start_utc'], r['fixture_id']))
        verified, failures = 0, {}
        for row in wanted[:maximum]:
            try:
                url = url_for(row)
                receipt = _checked_receipt(self._fetch(url), url)
                normalize_box(row, receipt)          # store only what the registered parser accepts
                self._within_store_budget(self.boxes, MAX_BOX_FILES)
                publish_json(self._box_path(row), receipt)
                verified += 1
            except Abstain as exc:
                failures[str(exc)] = failures.get(str(exc), 0) + 1
                if str(exc) in ('V3_DAILY_REQUEST_BUDGET_EXHAUSTED', 'V3_SOURCE_COOLDOWN_ACTIVE',
                                'V3_SOURCE_RATE_LIMITED'):
                    break
            except (ValueError, KeyError, TypeError) as exc:
                code = str(exc) if isinstance(exc, ValueError) and re.fullmatch('[A-Z][A-Z0-9_]{1,99}', str(exc)) \
                    else 'V3_NATIVE_BOX_VALIDATION_FAILED'
                failures[code] = failures.get(code, 0) + 1
        return dict(requested=min(len(wanted), maximum), verified=verified,
                    remaining=max(0, len(wanted) - verified), failures=failures)

    # ---- replay --------------------------------------------------------
    def _rows(self, season_start_year, cutoff):
        latest, identities = {}, {}
        files = sorted(self.sources.glob('scoreboard-*.json'))
        if len(files) > MAX_SOURCE_FILES:
            raise ValueError('V3_STORE_BUDGET_EXCEEDED')
        for path in files:
            stored = self._read(path)
            if stored.get('season_start_year') != season_start_year:
                continue
            receipt = stored['receipt']
            _checked_receipt(receipt, receipt['source_url'])
            if receipt['ingested_at_utc'] > cutoff:
                continue
            bundle = _catalog(receipt, season_start_year)
            key = digest(dict(year=season_start_year, url=receipt['source_url'],
                              fixtures=digest(bundle['payload']['fixtures'])))
            if path.name != 'scoreboard-' + key + '.json':
                raise ValueError('V3_SCOREBOARD_CONTENT_PIN')
            for versions in historical_rows([(bundle, bundle['sha256'])]):
                eligible = [r for r in versions
                            if r['fixture_start_utc'] < available_at(r, STRICT) <= cutoff and regulation(r) is not None]
                if not eligible:
                    continue
                r = max(eligible, key=lambda r: (available_at(r, STRICT), r['source_catalog_sha256']))
                identity = (r['fixture_start_utc'], r['home_team_id'], r['away_team_id'])
                for pid in r['provider_fixture_ids']:
                    if identities.setdefault(pid, identity) != identity:
                        raise ValueError('V3_NATIVE_HISTORY_IDENTITY_CHANGED')
                old = latest.get(r['fixture_id'])
                if old is None or (available_at(r, STRICT), r['source_catalog_sha256']) > \
                        (available_at(old, STRICT), old['source_catalog_sha256']):
                    latest[r['fixture_id']] = r
        return [[deepcopy(r)] for r in sorted(latest.values(), key=lambda r: (r['fixture_start_utc'], r['fixture_id']))]

    def cohort(self, season_start_year, cutoff):
        """Point-in-time cohort in the shape hybrid_engine.nba_dynamic.fit() consumes."""
        if type(cutoff) is not int or not 0 < cutoff <= int(time.time()):
            raise ValueError('V3_PAST_CUTOFF_REQUIRED')
        out = []
        for (row,) in self._rows(season_start_year, cutoff):
            path = self._box_path(row)
            if path.exists():
                receipt = self._read(path)
                if receipt['ingested_at_utc'] <= cutoff:
                    box = normalize_box(row, receipt)
                    if effective_box_time(box) <= cutoff:
                        row['box'] = box
                        row['box_versions'] = [box]
            out.append([row])
        return out

    def status(self, season_start_year, cutoff=None):
        cutoff = int(time.time()) if cutoff is None else cutoff
        rows = self.cohort(season_start_year, cutoff)
        return dict(format=FORMAT, completed_finals=len(rows),
                    box_games=sum(1 for (r,) in rows if r.get('box')),
                    requests_today=self.requests_today(), daily_request_budget=self.daily_request_budget,
                    cooldown_until_utc=self._cooldown_until() or None, production_volume_used=False)
