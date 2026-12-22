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
  per UTC day; an exhausted budget is reported, not bypassed. Budget, spacing
  and cooldown live in one state file guarded by an exclusive lock, so several
  processes or restarts share them; if the lock is busy no request is sent.
  Lock and state files are opened with O_NOFOLLOW; state is written through a
  random temporary file, fsynced and atomically replaced.
* Store writes take a store lock: duplicate check, size/count budget (counting
  the new file) and the write happen together.
* The store path and every existing ancestor must be real directories (no
  symbolic links), and nothing may resolve under /data.
* Every stored file is a record {record, sha256} whose sha256 covers the whole
  receipt (provider, URL, HTTP status, document hash, document, observed and
  ingested clocks). The file name carries that hash, so a changed clock or any
  other field fails closed on read. Limitation: this detects accidental or
  partial edits; someone able to rewrite a file and recompute every hash is
  not stopped by a self-contained hash (that needs an external anchor).
* Stored box receipts are re-verified on every read (record hash, receipt pin
  and clocks, then normalize_box against the fixture row).
* cohort() returns the exact row shape nba_dynamic.fit() consumes and admits a
  row or a box only when it was observed at or before the requested cutoff.
"""
from contextlib import contextmanager
from copy import deepcopy
from datetime import date, datetime, timezone
import fcntl
import errno
import json
import math
import os
from pathlib import Path
import re
import tempfile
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
STOP_REASONS = ('V3_DAILY_REQUEST_BUDGET_EXHAUSTED', 'V3_TOTAL_REQUEST_CAP_REACHED',
                'V3_SOURCE_COOLDOWN_ACTIVE', 'V3_SOURCE_RATE_LIMITED', 'V3_SOURCE_LOCK_BUSY',
                'V3_STORE_LOCK_BUSY')
# Errors that mean the local store or its state cannot be trusted (not a source problem).
INTEGRITY_ERRORS = ('V3_SOURCE_STATE_INVALID', 'V3_STORE_SYMLINK_REFUSED', 'V3_STORE_RECORD_HASH_MISMATCH',
                    'V3_SCOREBOARD_CONTENT_PIN', 'V3_BOX_RECORD_CONFLICT', 'V3_STORE_FILE_REFUSED',
                    'V3_STORE_BUDGET_EXCEEDED', 'V3_NATIVE_HISTORY_IDENTITY_CHANGED')
MAX_FUTURE_CLOCK_SECONDS = 86400
SOURCE_FAILURES = ('V3_SOURCE_UNAVAILABLE', 'V3_SOURCE_COOLDOWN_ACTIVE', 'V3_SOURCE_RATE_LIMITED',
                   'V3_SOURCE_LOCK_BUSY', 'V3_STORE_LOCK_BUSY')


def _under_data(path):
    text = str(path)
    return text == '/data' or text.startswith('/data/')


def _checked_store_path(directory):
    """Absolute path with no symbolic link anywhere on it and nothing under /data."""
    lexical = Path(os.path.abspath(directory))
    if _under_data(lexical) or _under_data(os.path.realpath(lexical)):
        raise ValueError('V3_STORE_MUST_BE_ISOLATED_FROM_PRODUCTION_VOLUME')
    for part in [lexical, *lexical.parents]:
        if part.is_symlink():
            raise ValueError('V3_STORE_SYMLINK_REFUSED')
    return lexical


def _checked_receipt(receipt, url):
    if (not isinstance(receipt, dict) or receipt.get('provider') != 'ESPN' or
            receipt.get('status') != 'DOCUMENT_RECEIVED' or receipt.get('http_status') != 200 or
            receipt.get('source_url') != url or not isinstance(receipt.get('document'), dict) or
            digest(receipt['document']) != receipt.get('document_sha256') or
            any(type(receipt.get(k)) is not int for k in ('observed_at_utc', 'ingested_at_utc')) or
            not 0 < receipt['observed_at_utc'] <= receipt['ingested_at_utc'] <= int(time.time())):
        raise ValueError('V3_NATIVE_RECEIPT_PIN_OR_CLOCK')
    return receipt


def _record_text(record):
    wrapper = dict(record=record, sha256=digest(record))
    text = json.dumps(wrapper, sort_keys=True, allow_nan=False) + '\n'
    if len(text.encode()) > MAX_FILE_BYTES:
        raise ValueError('V3_STORE_FILE_TOO_LARGE')
    return wrapper


def _verified_record(wrapper, name_hash):
    if (not isinstance(wrapper, dict) or set(wrapper) != {'record', 'sha256'} or
            digest(wrapper['record']) != wrapper['sha256'] or wrapper['sha256'] != name_hash):
        raise ValueError('V3_STORE_RECORD_HASH_MISMATCH')
    return wrapper['record']


def _catalog(receipt, season_start_year):
    return archive_catalog(receipt['document'], provider='ESPN', season_start_year=season_start_year,
                           observed_at_utc=receipt['observed_at_utc'],
                           ingested_at_utc=receipt['ingested_at_utc'], regular_season_filter=True)


class V3TrainingStore:
    def __init__(self, directory, fetcher, *, daily_request_budget=DEFAULT_DAILY_REQUESTS,
                 request_interval_seconds=1.0, sleep=time.sleep, total_request_cap=None):
        if total_request_cap is not None and (type(total_request_cap) is not int or total_request_cap < 1):
            raise ValueError('V3_TOTAL_REQUEST_CAP_INVALID')
        self.total_request_cap = total_request_cap
        if type(daily_request_budget) is not int or not 1 <= daily_request_budget <= 2000:
            raise ValueError('V3_DAILY_REQUEST_BUDGET_INVALID')
        if not 0 <= request_interval_seconds <= 10:
            raise ValueError('V3_REQUEST_INTERVAL_INVALID')
        self.root = _checked_store_path(directory)
        self.fetcher = fetcher
        self.daily_request_budget = daily_request_budget
        self.interval = float(request_interval_seconds)
        self.sleep = sleep
        self.sources = self.root / 'scoreboards'
        self.boxes = self.root / 'boxes'
        for folder in (self.root, self.sources, self.boxes):
            if folder.is_symlink():
                raise ValueError('V3_STORE_SYMLINK_REFUSED')
            folder.mkdir(parents=True, exist_ok=True)
            if folder.is_symlink() or Path(os.path.realpath(folder)) != folder:
                raise ValueError('V3_STORE_SYMLINK_REFUSED')

    # ---- locks and state (no symlink can be followed; writes are atomic) ----
    @contextmanager
    def _exclusive(self, name, busy_code):
        """Non-blocking exclusive flock on a lock file opened with O_NOFOLLOW (no check-then-open race)."""
        try:
            fd = os.open(self.root / name, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise ValueError('V3_STORE_SYMLINK_REFUSED') from None
            raise
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise Abstain(busy_code) from None
            try:
                yield
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

    @contextmanager
    def _locked_state(self):
        with self._exclusive('source-state.lock', 'V3_SOURCE_LOCK_BUSY'):
            yield self._read_state()

    def _read_state(self):
        try:
            fd = os.open(self.root / 'source-state.json', os.O_RDONLY | os.O_NOFOLLOW)
        except FileNotFoundError:
            return dict(day=None, count=0, total=0, last_request_utc=0.0, cooldown_until_utc=0)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise ValueError('V3_STORE_SYMLINK_REFUSED') from None
            raise
        with os.fdopen(fd) as handle:
            text = handle.read(65536)
        def refuse_constant(token):              # NaN / Infinity / -Infinity are never valid state
            raise ValueError(token)
        try:
            value = json.loads(text, parse_constant=refuse_constant)
        except ValueError:
            raise ValueError('V3_SOURCE_STATE_INVALID') from None
        horizon = time.time() + MAX_FUTURE_CLOCK_SECONDS
        if (not isinstance(value, dict) or
                set(value) != {'day', 'count', 'total', 'last_request_utc', 'cooldown_until_utc'} or
                not (value['day'] is None or self._valid_day(value['day'])) or
                type(value['count']) is not int or value['count'] < 0 or
                type(value['total']) is not int or value['total'] < value['count'] or
                type(value['last_request_utc']) not in (int, float) or
                not math.isfinite(value['last_request_utc']) or not 0 <= value['last_request_utc'] <= horizon or
                type(value['cooldown_until_utc']) is not int or
                not 0 <= value['cooldown_until_utc'] <= horizon + COOLDOWN_SECONDS):
            raise ValueError('V3_SOURCE_STATE_INVALID')
        return value

    def _write_state(self, state):
        """Random exclusive temp file in the store, fsync, then atomic replace (callers hold the lock)."""
        with tempfile.NamedTemporaryFile('w', dir=self.root, prefix='.source-state-', delete=False) as handle:
            temporary = handle.name
            handle.write(json.dumps(state, sort_keys=True, allow_nan=False))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, self.root / 'source-state.json')
        directory = os.open(self.root, os.O_RDONLY)        # make the rename itself durable
        try:
            os.fsync(directory)
        finally:
            os.close(directory)

    @staticmethod
    def _valid_day(text):
        """A real UTC calendar day (YYYYMMDD) not later than tomorrow.

        This catches corrupt values. It cannot stop a deliberate edit to an earlier
        day, which resets the daily counter exactly like a new day does; the
        per-run total_request_cap is the limit that never resets.
        """
        if not isinstance(text, str) or not re.fullmatch('[0-9]{8}', text):
            return False
        try:
            day = datetime.strptime(text, '%Y%m%d').replace(tzinfo=timezone.utc).date()
        except ValueError:
            return False
        today = datetime.fromtimestamp(time.time(), timezone.utc).date()
        return (today - day).days >= -1

    @staticmethod
    def _today():
        return datetime.fromtimestamp(time.time(), timezone.utc).strftime('%Y%m%d')

    def requests_today(self):
        """Reporting only: read without the lock, so a concurrent writer may make it momentarily stale."""
        state = self._read_state()
        return state['count'] if state['day'] == self._today() else 0

    def requests_total(self):
        """Reporting only (unlocked read): requests reserved over the store's lifetime."""
        return self._read_state()['total']

    def _cooldown_until(self):
        return self._read_state()['cooldown_until_utc']

    def _fetch(self, url):
        """Reserve budget and spacing under the lock, then fetch; never fetch without a reservation."""
        with self._locked_state() as state:
            now = time.time()
            if state['cooldown_until_utc'] > now:
                raise Abstain('V3_SOURCE_COOLDOWN_ACTIVE')
            if state['day'] != self._today():
                state.update(day=self._today(), count=0)
            if state['count'] >= self.daily_request_budget:
                raise Abstain('V3_DAILY_REQUEST_BUDGET_EXHAUSTED')
            if self.total_request_cap is not None and state['total'] >= self.total_request_cap:
                raise Abstain('V3_TOTAL_REQUEST_CAP_REACHED')
            delay = min(self.interval, state['last_request_utc'] + self.interval - now)   # never longer than the interval
            if delay > 0:
                self.sleep(delay)
            state.update(count=state['count'] + 1, total=state['total'] + 1, last_request_utc=time.time())
            self._write_state(state)
        receipt = self.fetcher('ESPN', url)
        if isinstance(receipt, dict) and receipt.get('http_status') in (403, 429):
            until = int(time.time()) + max(COOLDOWN_SECONDS, int(receipt.get('retry_after_seconds') or 0))
            with self._locked_state() as state:
                state['cooldown_until_utc'] = max(state['cooldown_until_utc'], until)
                self._write_state(state)
            raise Abstain('V3_SOURCE_RATE_LIMITED')
        if not isinstance(receipt, dict) or receipt.get('status') != 'DOCUMENT_RECEIVED':
            raise Abstain('V3_SOURCE_UNAVAILABLE')
        return receipt

    def _publish(self, folder, limit, path, wrapper, same_content_glob):
        """Dedupe check, budget check (including the new file) and write under one store lock."""
        size = len((json.dumps(wrapper, sort_keys=True, allow_nan=False) + '\n').encode())
        with self._exclusive('store.lock', 'V3_STORE_LOCK_BUSY'):
            existing = sorted(folder.glob(same_content_glob))
            if existing:                                   # first observation of the same content wins
                return existing[0]
            files = list(folder.glob('*.json'))
            total = sum(p.stat().st_size for p in self.root.rglob('*.json'))
            if len(files) >= limit or total + size > MAX_STORE_BYTES:
                raise ValueError('V3_STORE_BUDGET_EXCEEDED')
            publish_json(path, wrapper)
            return path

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
        wrapper = _record_text(dict(season_start_year=season_start_year, content_key=key, receipt=receipt))
        path = self._publish(self.sources, MAX_SOURCE_FILES,
                             self.sources / ('scoreboard-' + key + '-' + wrapper['sha256'] + '.json'),
                             wrapper, 'scoreboard-' + key + '-*.json')
        return dict(completed_finals=completed, stored=path.name)

    def _read(self, path):
        if (path.is_symlink() or Path(os.path.realpath(path)).parent not in (self.sources, self.boxes) or
                path.stat().st_size > MAX_FILE_BYTES):
            raise ValueError('V3_STORE_FILE_REFUSED')
        return json.loads(path.read_text())

    def _box_key(self, row):
        return digest(dict(provider=row['provider'], url=url_for(row)))

    def _box_file(self, row):
        found = sorted(self.boxes.glob(self._box_key(row) + '-*.json'))
        if len(found) > 1:
            raise ValueError('V3_BOX_RECORD_CONFLICT')
        return found[0] if found else None

    def _box_receipt(self, path, row):
        name_hash = path.stem.split('-', 1)[1]
        record = _verified_record(self._read(path), name_hash)
        if set(record) != {'box_key', 'receipt'} or record['box_key'] != self._box_key(row):
            raise ValueError('V3_STORE_RECORD_HASH_MISMATCH')
        return record['receipt']

    def pending_boxes(self, season_start_year):
        """Regulation finals known from stored scoreboards that still have no verified box."""
        rows = [v[0] for v in self._rows(season_start_year, int(time.time()))]
        return sum(1 for r in rows if r['periods'] and all(len(r['periods'][s]) == 4 for s in ('home', 'away'))
                   and self._box_file(r) is None)

    def acquire_boxes(self, season_start_year, *, maximum=8):
        """Fetch summaries for regulation finals that still lack a verified box."""
        if type(maximum) is not int or not 1 <= maximum <= 50:
            raise ValueError('V3_BOX_BATCH_BUDGET')
        rows = [v[0] for v in self._rows(season_start_year, int(time.time()))]
        wanted = [r for r in rows if r['periods'] and all(len(r['periods'][s]) == 4 for s in ('home', 'away'))
                  and self._box_file(r) is None]
        wanted.sort(key=lambda r: (-r['fixture_start_utc'], r['fixture_id']))
        verified, failures = 0, {}
        for row in wanted[:maximum]:
            try:
                url = url_for(row)
                receipt = _checked_receipt(self._fetch(url), url)
                normalize_box(row, receipt)          # store only what the registered parser accepts
                wrapper = _record_text(dict(box_key=self._box_key(row), receipt=receipt))
                self._publish(self.boxes, MAX_BOX_FILES,
                              self.boxes / (self._box_key(row) + '-' + wrapper['sha256'] + '.json'),
                              wrapper, self._box_key(row) + '-*.json')
                verified += 1
            except Abstain as exc:
                failures[str(exc)] = failures.get(str(exc), 0) + 1
                if str(exc) in STOP_REASONS:
                    break
            except (ValueError, KeyError, TypeError) as exc:
                if isinstance(exc, ValueError) and str(exc) in INTEGRITY_ERRORS:
                    raise                                  # an untrusted store stops collection outright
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
            parts = path.stem.split('-')
            if len(parts) != 3:
                raise ValueError('V3_STORE_RECORD_HASH_MISMATCH')
            stored = _verified_record(self._read(path), parts[2])
            if stored.get('season_start_year') != season_start_year:
                continue
            receipt = stored['receipt']
            if type(receipt.get('ingested_at_utc')) is not int:
                raise ValueError('V3_NATIVE_RECEIPT_PIN_OR_CLOCK')
            if receipt['ingested_at_utc'] > cutoff:
                continue                      # not yet observed at this cutoff; never used
            _checked_receipt(receipt, receipt['source_url'])
            bundle = _catalog(receipt, season_start_year)
            key = digest(dict(year=season_start_year, url=receipt['source_url'],
                              fixtures=digest(bundle['payload']['fixtures'])))
            if parts[1] != key or stored.get('content_key') != key:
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
            path = self._box_file(row)
            if path is not None:
                receipt = self._box_receipt(path, row)
                if type(receipt.get('ingested_at_utc')) is not int:
                    raise ValueError('V3_NATIVE_RECEIPT_PIN_OR_CLOCK')
                if receipt['ingested_at_utc'] <= cutoff:
                    # Re-verify every box that is used: receipt pin/clocks, then fixture
                    # binding (normalize_box checks URL, provider, event id, teams, date,
                    # periods and final score).
                    _checked_receipt(receipt, url_for(row))
                    box = normalize_box(row, receipt)
                    if effective_box_time(box) <= cutoff:
                        row['box'] = box
                        row['box_versions'] = [box]
            out.append([row])
        return out

    def readiness(self, season_start_year, cutoff=None):
        """Measure V3 training adequacy against nba_dynamic's own gates, without fitting.

        Mirrors: fit() needs >= POLICY['minimum_games'] regulation box games;
        predict() needs, per team, >= 6 training games and the latest one at most
        14 days before the cutoff.
        """
        from hybrid_engine.nba_dynamic import POLICY
        cutoff = int(time.time()) if cutoff is None else cutoff
        boxed = [r for (r,) in self.cohort(season_start_year, cutoff)
                 if r.get('box') and r['box'].get('regulation_eligible')]
        teams = {}
        for r in boxed:
            for side in ('home', 'away'):
                teams.setdefault(r[side + '_team_id'], []).append(r['fixture_start_utc'])
        per_team = {t: dict(games=len(v), days_since_last=round((cutoff - max(v)) / 86400, 2))
                    for t, v in sorted(teams.items())}
        not_ready = sorted(t for t, v in per_team.items()
                           if v['games'] < POLICY['minimum_team_games'] or v['days_since_last'] > 14)
        reasons = []
        if len(boxed) < POLICY['minimum_games']:
            reasons.append('BOX_GAMES_BELOW_MINIMUM')
        if not_ready:
            reasons.append('TEAMS_BELOW_PREDICT_HISTORY_GATE')
        return dict(format=FORMAT, cutoff_utc=cutoff, box_games=len(boxed),
                    minimum_box_games=POLICY['minimum_games'], teams_seen=len(per_team),
                    teams_not_ready=not_ready, per_team=per_team,
                    status='V3_TRAINING_DATA_READY' if not reasons else 'V3_TRAINING_DATA_NOT_READY',
                    reasons=reasons)

    def status(self, season_start_year, cutoff=None):
        cutoff = int(time.time()) if cutoff is None else cutoff
        rows = self.cohort(season_start_year, cutoff)
        return dict(format=FORMAT, completed_finals=len(rows),
                    box_games=sum(1 for (r,) in rows if r.get('box')),
                    requests_today=self.requests_today(), daily_request_budget=self.daily_request_budget,
                    cooldown_until_utc=self._cooldown_until() or None, production_volume_used=False)
