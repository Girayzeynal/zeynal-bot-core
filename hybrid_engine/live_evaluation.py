"""PR-6a: count-only evaluation table for /accuracy, from the very same read as the metrics.

``EvaluationReader`` is the runtime accuracy reader (``RuntimeLedgerReports``) with two
additions and nothing else:

* a bounded read: one short ``mode=ro`` transaction whose lock is held at most
  ``HOLD_SECONDS`` (below the live writer's 1 s busy timeout, so a concurrent seal waits
  instead of failing), and a total budget ``TOTAL_READ_SECONDS`` over every attempt, far
  below the 12 s the command waits. The worker thread therefore always ends by itself; it
  is never abandoned while holding the SQLite lock. Exceeding either limit stops with
  ``REPORT_READ_DEADLINE`` and no partial result.
* a side note per committed record (receipt time, kick-off time, prediction clock and the
  market quote classification), taken from the snapshot the inherited checks just decoded.

Every validation, every exclusion and every metric stays the inherited code. The only
exclusion is the pinned Decision B list (``DECISION_B_EUROPE_EXCLUDED``); any other
integrity or native-final failure stops the whole report exactly as before. The counts are
built from the report's own forecast and exclusion lists, so counts and metrics describe
one row set from one transaction. Nothing is written, predicted, calibrated or compared.

Set digests (``PR6A_SET_V1``) prove which records a count covers within one run. They are
not an anonymisation tool: a small set can be guessed from a list of known keys. The output
goes only to authorised users and never contains fixture ids, team names or forecast values.
"""
from contextlib import closing
from datetime import datetime
import hashlib
import math
import sqlite3
import statistics
import threading
import time
from zoneinfo import ZoneInfo

from hybrid_engine import report_exclusions
from hybrid_engine.runtime_reports import MAX_READ_BYTES, RUNTIME_MAX_PAYLOAD_BYTES, RuntimeLedgerReports
from hybrid_engine.sqlite_read_guard import BUSY_SECONDS, RETRY_DELAYS, error_reason
from ledger_reports import MAX_ROWS
from live_analysis_ledger import LiveAnalysisLedger

SET_FORMAT = 'PR6A_SET_V1'
EXCLUSION_CODE = 'DECISION_B_EUROPE_EXCLUDED'
HOLD_SECONDS = 0.75          # lock hold per attempt; the live writer waits up to 1 s
TOTAL_READ_SECONDS = 4.0     # every attempt and busy wait; the command waits 12 s
PROGRESS_OPS = 100
# Matrix section 2: horizon = fixture_start_utc - commit receipt time; lower bound
# inclusive, upper bound exclusive. Fixed before the first measurement.
HORIZON_GROUPS = ((0, 2 * 3600, '<2 saat'), (2 * 3600, 6 * 3600, '2–6 saat'),
                  (6 * 3600, 24 * 3600, '6–24 saat'), (24 * 3600, None, '≥24 saat'))
# Per record. REGULATION_INDEPENDENT: at least one regulation line whose scope comes from
# include_overtime or settlement_scope. REGULATION_DECLARED_ONLY: regulation scope rests only
# on the publisher's declared_scope (İddaa's statement); counted apart, never shown as
# verified and excluded from 1.4 (MARKET_SCOPE_DECLARED_ONLY, decision 27.12.2026 22:28).
MARKET_CLASSES = ('REGULATION_INDEPENDENT', 'REGULATION_DECLARED_ONLY', 'INCLUDING_OVERTIME',
                  'SCOPE_UNVERIFIED', 'MARKET_LINE_MISSING')
# 1.4 exclusion code per class; only REGULATION_INDEPENDENT may enter the 1.4 comparison.
MARKET_14_CODES = dict(REGULATION_DECLARED_ONLY='MARKET_SCOPE_DECLARED_ONLY',
                       INCLUDING_OVERTIME='MARKET_SCOPE_NOT_REGULATION',
                       SCOPE_UNVERIFIED='MARKET_SCOPE_NOT_REGULATION',
                       MARKET_LINE_MISSING='MARKET_LINE_MISSING')
MAX_CELLS = 36
# One Telegram message: the reply is chunked with split_plain's 3500-unit default,
# well inside Telegram's 4096 UTF-16 limit, so the table never splits.
TEXT_LIMIT = 3500
IST = ZoneInfo('Europe/Istanbul')
_SCOPE = {'REGULATION_ONLY': 'REG', 'INCLUDING_OVERTIME': 'OT'}


def set_digest(keys):
    """SHA-256 of a record set: header line, then 'league\\tfixture\\tdigest' lines in UTF-8 byte order."""
    lines = []
    for league, fixture, model in keys:
        if any(not isinstance(v, str) or '\t' in v or '\n' in v for v in (league, fixture, model)):
            raise ValueError('REPORT_EVALUATION_SET_KEY')
        lines.append(f'{league}\t{fixture}\t{model}'.encode())
    if len(set(lines)) != len(lines):
        raise ValueError('REPORT_EVALUATION_SET_KEY')
    body = b'\n'.join([SET_FORMAT.encode(), *sorted(lines)])
    return hashlib.sha256(body).hexdigest()


def horizon_group(seconds):
    if type(seconds) is not int or seconds < 0:
        raise ValueError('REPORT_EVALUATION_HORIZON')
    for low, high, label in HORIZON_GROUPS:
        if seconds >= low and (high is None or seconds < high):
            return label
    raise ValueError('REPORT_EVALUATION_HORIZON')


def _quote_scope(payload):
    """('REG'|'OT'|None, declared_only) from the three stored scope fields of one quote.

    Missing or contradictory fields give None (unverified). ``settlement_scope`` UNKNOWN
    carries no signal. ``declared_only`` marks a scope that rests only on the publisher's
    ``declared_scope``.
    """
    signals = {}
    ot = payload.get('include_overtime')
    if ot is True or ot is False:
        signals['include_overtime'] = 'OT' if ot else 'REG'
    for field in ('settlement_scope', 'declared_scope'):
        value = _SCOPE.get(payload.get(field))
        if value:
            signals[field] = value
    values = set(signals.values())
    if len(values) != 1:
        return None, False
    return values.pop(), set(signals) == {'declared_scope'}


def _valid_line(payload):
    line = payload.get('line')
    if payload.get('period') != 'FULL' or not isinstance(payload.get('market'), str) or not payload['market']:
        return False
    if type(line) not in (int, float) or not math.isfinite(line):
        return False
    return not (payload['market'] == 'TOTAL' and line <= 0)


def market_class(snapshot):
    """Per record (not per quote): its MARKET_CLASSES entry and field presence."""
    quotes = snapshot.get('market_snapshot')
    fields = dict(field_present='market_snapshot' in snapshot,
                  non_empty=isinstance(quotes, list) and bool(quotes),
                  include_overtime=False, settlement_scope=False, declared_scope=False)
    scopes, reg_declared_only = set(), []                       # one flag per regulation line
    for quote in quotes if isinstance(quotes, list) else ():
        payload = quote.get('payload') if isinstance(quote, dict) else None
        if not isinstance(payload, dict):
            continue
        fields['include_overtime'] |= payload.get('include_overtime') in (True, False)
        fields['settlement_scope'] |= payload.get('settlement_scope') in _SCOPE
        fields['declared_scope'] |= payload.get('declared_scope') in _SCOPE
        if not _valid_line(payload):
            continue
        scope, declared_only = _quote_scope(payload)
        scopes.add(scope)
        if scope == 'REG':
            reg_declared_only.append(declared_only)
    if not scopes:
        kind = 'MARKET_LINE_MISSING'
    elif 'REG' in scopes:
        kind = 'REGULATION_DECLARED_ONLY' if all(reg_declared_only) else 'REGULATION_INDEPENDENT'
    elif 'OT' in scopes:
        kind = 'INCLUDING_OVERTIME'
    else:
        kind = 'SCOPE_UNVERIFIED'
    return kind, fields


class EvaluationReader(RuntimeLedgerReports):
    """Runtime reader plus a bounded read and per-record count notes; one instance per call."""

    def __init__(self, path, *, clock=time.monotonic, wall=time.time):
        super().__init__(path)
        self._clock, self._wall = clock, wall
        self._busy = threading.Lock()
        self._notes, self._stats = {}, None

    def _row_seen(self):
        """Test seam: called once per fetched row while the read transaction is open."""

    def _read_rows(self, league, fixture_id, fit, archived_by, settled_only):
        start = self._clock()
        deadline = start + TOTAL_READ_SECONDS
        attempts = 0
        while True:
            attempts += 1
            try:
                rows = self._read_rows_once(league, fixture_id, fit, archived_by, settled_only, deadline=deadline)
            except sqlite3.OperationalError as exc:
                delay = RETRY_DELAYS[attempts - 1] if attempts <= len(RETRY_DELAYS) else None
                if (error_reason(exc) not in ('SQLITE_BUSY', 'SQLITE_LOCKED') or delay is None
                        or self._clock() + delay >= deadline):
                    raise
                time.sleep(delay)
                continue
            self._stats = dict(read_seconds=round(self._clock() - start, 3), stop_reason='OK', attempts=attempts)
            return rows

    def _read_rows_once(self, league, fixture_id, fit, archived_by, settled_only, *, deadline=None):
        """Same query and bounds as RuntimeLedgerReports._read_rows_once, inside HOLD/TOTAL limits."""
        if deadline is None:
            deadline = self._clock() + TOTAL_READ_SECONDS
        remaining = deadline - self._clock()
        if remaining <= 0:
            raise ValueError('REPORT_READ_DEADLINE')
        with closing(sqlite3.connect(self.path.as_uri() + '?mode=ro', uri=True,
                                     timeout=min(BUSY_SECONDS, remaining))) as db:
            db.execute('PRAGMA query_only=ON')
            db.execute('BEGIN')
            limit = min(deadline, self._clock() + HOLD_SECONDS)

            def past():
                return self._clock() > limit

            def check():
                if past():
                    raise ValueError('REPORT_READ_DEADLINE')

            db.set_progress_handler(lambda: int(past()), PROGRESS_OPS)
            try:
                try:
                    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                    check()
                    if not {'live_analysis_snapshots', 'live_analysis_commit_receipts',
                            'verified_analysis_results'} <= tables:
                        return None
                    where, params = [], []
                    if league:
                        where.append('s.league=?'); params.append(league)
                    if fit:
                        where.append('s.model_digest=?'); params.append(fit)
                    if archived_by is not None:
                        where.append('r.completed_utc<=?'); params.append(archived_by)
                    if fixture_id is not None:
                        where.append("(s.fixture_id=? OR EXISTS(SELECT 1 FROM json_each(s.payload,'$.provider_fixture_ids') p WHERE p.value=?))")
                        params.extend((fixture_id, fixture_id))
                    if settled_only:
                        where.append("o.fixture_id IS NOT NULL")
                    clause = ' WHERE ' + ' AND '.join(where) if where else ''
                    sql = f'''SELECT s.league,s.fixture_id,s.model_digest,
                        CASE WHEN length(CAST(s.payload AS BLOB))<={RUNTIME_MAX_PAYLOAD_BYTES} THEN s.payload END,
                        s.sha256,r.snapshot_sha256,r.completed_utc,
                        CASE WHEN length(CAST(o.payload AS BLOB))<={RUNTIME_MAX_PAYLOAD_BYTES} THEN o.payload END,
                        o.sha256,length(CAST(s.payload AS BLOB)),length(CAST(o.payload AS BLOB))
                        FROM live_analysis_snapshots s JOIN live_analysis_commit_receipts r USING(league,fixture_id,model_digest)
                        LEFT JOIN verified_analysis_results o ON o.league=s.league AND o.fixture_id=s.fixture_id AND o.scope='REGULATION_ONLY'
                        {clause} ORDER BY s.league,s.fixture_id,s.model_digest LIMIT ?'''
                    rows, size = [], 0
                    cursor = db.execute(sql, [*params, MAX_ROWS + 1])
                    # Always close the statement: an open cursor kept alive by a raised
                    # exception's traceback would keep the read lock after rollback/close
                    # and make a concurrent seal fail (the parent reader closes it too).
                    try:
                        while True:
                            row = cursor.fetchone()
                            if row is None:
                                break
                            self._row_seen()
                            check()
                            if len(rows) >= MAX_ROWS:
                                raise ValueError('REPORT_SCAN_LIMIT')
                            if row[-2] > RUNTIME_MAX_PAYLOAD_BYTES or (row[-1] or 0) > RUNTIME_MAX_PAYLOAD_BYTES:
                                raise ValueError('REPORT_PAYLOAD_LIMIT')
                            size += row[-2] + (row[-1] or 0)
                            if size > MAX_READ_BYTES:
                                raise ValueError('REPORT_READ_BYTES_LIMIT')
                            rows.append(row)
                    finally:
                        cursor.close()
                    check()
                    return rows
                except sqlite3.OperationalError as exc:
                    if error_reason(exc) == 'SQLITE_QUERY_INTERRUPTED' and past():
                        raise ValueError('REPORT_READ_DEADLINE') from None
                    raise
            finally:
                db.set_progress_handler(None, 0)
                db.rollback()

    def _note(self, row, snapshot):
        kind, fields = market_class(snapshot)
        generated = snapshot.get('prediction_generated_at_utc')
        prediction = snapshot.get('prediction')
        self._notes[(row[0], row[1], row[2])] = dict(
            receipt_utc=row[6], start_utc=snapshot['fixture_start_utc'],
            generated_utc=generated if type(generated) is int else None,
            market=kind, fields=fields,
            # PR-6b reads only what live seals actually store; validated per record later.
            simulation=prediction.get('simulation') if isinstance(prediction, dict) else None)

    def _forecast_item(self, row, **kw):
        try:
            item, snapshot = super()._forecast_item(row, **kw)
        except ValueError as exc:
            # A Decision B candidate fails only at the native final check, after every
            # snapshot check passed; note it so its horizon and market are counted too.
            if str(exc) == report_exclusions.READER_CODE:
                try:
                    self._note(row, LiveAnalysisLedger._decode(row[3], row[4], expected=tuple(row[:3])))
                except (ValueError, KeyError, TypeError):
                    pass
            raise
        self._note(row, snapshot)
        return item, snapshot

    def read(self, league=None, fixture_id=None, *, fit=None, archived_by=None, **kw):
        if not self._busy.acquire(blocking=False):
            raise RuntimeError('REPORT_EVALUATION_READER_BUSY')
        try:
            self._notes, self._stats = {}, None
            report = super().read(league, fixture_id, fit=fit, archived_by=archived_by, **kw)
            if (report.get('status') == 'VERIFIED_LIVE_REPORT' and fixture_id is None and fit is None
                    and archived_by is None and not kw.get('settled_only')):
                report['evaluation_counts'] = build_counts(report, self._notes, self._stats, int(self._wall()))
                report['evaluation_metrics'] = build_metrics(report, self._notes)
            return report
        finally:
            self._notes = {}
            self._busy.release()


def _key(row):
    return (row['league'], row['fixture_id'], row['model_digest'])


def build_counts(report, notes, stats, as_of_utc):
    """Counts from the report's own lists; any inconsistency stops the whole reply (fail closed)."""
    forecasts = report.get('forecasts') or []
    exclusions = report.get('exclusions') or []
    f_keys = [_key(r) for r in forecasts]
    x_keys = [_key(r) for r in exclusions]
    if (len(set(f_keys)) != len(f_keys) or len(set(x_keys)) != len(x_keys) or set(f_keys) & set(x_keys)
            or set(notes) != set(f_keys) | set(x_keys) or stats is None):
        raise ValueError('REPORT_EVALUATION_COUNT_SET_MISMATCH')
    if any(r.get('reason') != report_exclusions.CODE for r in exclusions):
        raise ValueError('REPORT_EVALUATION_EXCLUSION_CODE')
    status = {k: ('settled' if r.get('actual') is not None else 'pending') for k, r in zip(f_keys, forecasts)}
    status.update({k: 'excluded' for k in x_keys})
    groups = {name: sorted(k for k, s in status.items() if s == name) for name in ('settled', 'pending', 'excluded')}
    cells = {}
    for key, state in status.items():
        cell = cells.setdefault((key[0], key[2]), dict(keys=[], settled=0, pending=0, excluded=0,
                                                       market={c: 0 for c in MARKET_CLASSES}))
        cell['keys'].append(key)
        cell[state] += 1
        cell['market'][notes[key]['market']] += 1
    horizon = {label: 0 for *_, label in HORIZON_GROUPS}
    lags, fields = [], dict(field_present=0, non_empty=0, include_overtime=0, settlement_scope=0, declared_scope=0)
    market = {c: 0 for c in MARKET_CLASSES}
    for key, note in notes.items():
        start, receipt = note['start_utc'], note['receipt_utc']
        if type(start) is not int or type(receipt) is not int:
            raise ValueError('REPORT_EVALUATION_HORIZON')
        horizon[horizon_group(start - receipt)] += 1
        if note['generated_utc'] is not None:
            if receipt < note['generated_utc']:
                raise ValueError('REPORT_EVALUATION_CLOCK_ORDER')
            lags.append(receipt - note['generated_utc'])
        market[note['market']] += 1
        for name in fields:
            fields[name] += bool(note['fields'][name])
    total = len(status)
    if sum(len(v) for v in groups.values()) != total or sum(horizon.values()) != total or sum(market.values()) != total:
        raise ValueError('REPORT_EVALUATION_COUNT_SET_MISMATCH')
    return dict(
        format=SET_FORMAT, as_of_utc=as_of_utc,
        latest_receipt_utc=max((n['receipt_utc'] for n in notes.values()), default=None),
        read_seconds=stats['read_seconds'], stop_reason=stats['stop_reason'], attempts=stats['attempts'],
        total=total, settled=len(groups['settled']), pending=len(groups['pending']), excluded=len(groups['excluded']),
        digests=dict(all=set_digest(status), settled=set_digest(groups['settled']),
                     pending=set_digest(groups['pending']), **{EXCLUSION_CODE: set_digest(groups['excluded'])}),
        cells=[dict(league=league, model_digest=model, records=len(c['keys']), settled=c['settled'],
                    pending=c['pending'], excluded=c['excluded'], market=c['market'], set_sha256=set_digest(c['keys']))
               for (league, model), c in sorted(cells.items())],
        market=market, market_fields=fields,
        horizon=horizon, generation_lag=dict(n=len(lags), median_seconds=statistics.median(lags) if lags else None,
                                             max_seconds=max(lags) if lags else None))


def _when(ts):
    return 'bilinmiyor' if ts is None else datetime.fromtimestamp(ts, IST).strftime('%d.%m.%Y %H:%M')


def _minutes(seconds):
    return 'yok' if seconds is None else f'{seconds / 60:.1f} dk'


def _cell_line(c):
    m = c['market']
    return (f"{c['league']}·{c['model_digest'][:8]} {c['records']}={c['settled']}+{c['pending']}+{c['excluded']}"
            f" · piy B{m['REGULATION_INDEPENDENT']} YB{m['REGULATION_DECLARED_ONLY']} U{m['INCLUDING_OVERTIME']}"
            f" D{m['SCOPE_UNVERIFIED']} Ç{m['MARKET_LINE_MISSING']}"
            f" · #{c['set_sha256'][:16]}")


def _lines(c, shown):
    d, m, f, lag = c['digests'], c['market'], c['market_fields'], c['generation_lag']
    lines = [
        'SAYIM TABLOSU (PR-6a) · yalnızca sayım; metrik, kalibrasyon ya da karşılaştırma değildir',
        f"Okuma: {_when(c['as_of_utc'])} · son makbuz: {_when(c['latest_receipt_utc'])} · "
        f"okuma {c['read_seconds']:.3f} sn · deneme {c['attempts']} · durma: {c['stop_reason']}",
        'Birim: kayıt = lig × maç × MODEL_DIGEST. Aynı maç birden fazla sürümde ayrı kayıttır.',
        f'Hariç tutma: tek kod {EXCLUSION_CODE} (Karar B listesi; her kayıt en fazla bir kez). '
        'Diğer bütünlük ya da final hataları raporun tamamını durdurur; kısmi tablo verilmez.',
        f"Toplam {c['total']} = sonuçlu {c['settled']} + bekleyen {c['pending']} + hariç {c['excluded']}",
        f"Küme özeti {c['format']} (aynı çalıştırmanın kanıtı; anonimleştirme değildir):",
        f"tüm {d['all']}",
        f"sonuçlu {d['settled']}",
        f"bekleyen {d['pending']}",
        f"{EXCLUSION_CODE} {d[EXCLUSION_CODE]}",
        'Hücre: lig·sürüm kayıt=sonuçlu+bekleyen+hariç · piyasa B normal süre (bağımsız alan), '
        'YB normal süre (yayıncı beyanı), U uzatma dahil, D kapsam doğrulanmamış, Ç çizgi yok · '
        '#küme özetinin ilk 16 hanesi',
    ]
    cells = c['cells']
    lines.extend(_cell_line(cell) for cell in cells[:shown])
    rest = cells[shown:]
    if rest:
        keys = sum(r['records'] for r in rest)
        lines.append(f"… gösterilmeyen {len(rest)} hücre: {keys} kayıt = "
                     f"{sum(r['settled'] for r in rest)}+{sum(r['pending'] for r in rest)}+{sum(r['excluded'] for r in rest)}"
                     ' (toplamda ve tüm-küme özetinde dahil)')
    lines.extend([
        f"Piyasa (kayıt birimi; geçerli tam maç çizgisi): normal süre (bağımsız alan) {m['REGULATION_INDEPENDENT']} · "
        f"normal süre (yayıncı beyanı; doğrulanmamış) {m['REGULATION_DECLARED_ONLY']} · "
        f"uzatma dahil {m['INCLUDING_OVERTIME']} · kapsam doğrulanmamış {m['SCOPE_UNVERIFIED']} · "
        f"çizgi yok {m['MARKET_LINE_MISSING']}",
        f"1.4'e girebilecek (yalnızca bağımsız alan): {m['REGULATION_INDEPENDENT']} · dışarıda: "
        + ' · '.join(f"{code} {sum(m[k] for k, v in MARKET_14_CODES.items() if v == code)}"
                     for code in dict.fromkeys(MARKET_14_CODES.values())),
        f"Piyasa alanı doluluğu (kayıt): market_snapshot alanı {f['field_present']} · boş değil {f['non_empty']} · "
        f"include_overtime {f['include_overtime']} · settlement_scope {f['settlement_scope']} · "
        f"declared_scope {f['declared_scope']}",
        f"Ufuk (maç başlangıcı − commit makbuzu; hariç tutulanlar dahil {c['total']} kayıt; metrik kohortu değildir): "
        + ' · '.join(f'{k} {v}' for k, v in c['horizon'].items()),
        f"Teknik tanı: makbuz − tahmin zamanı (alan bulunan {lag['n']}/{c['total']} kayıt): medyan "
        f"{_minutes(lag['median_seconds'])} · en büyük {_minutes(lag['max_seconds'])}",
    ])
    return lines


def _units(text):
    return len(text.encode('utf-16-le')) // 2


def render_counts(counts):
    """The table as one Telegram message (<= TEXT_LIMIT UTF-16 units); extra cells fold into one line."""
    shown = min(MAX_CELLS, len(counts['cells']))
    while True:
        text = '\n'.join(_lines(counts, shown))
        if _units(text) <= TEXT_LIMIT:
            return text
        if shown == 0:
            raise ValueError('REPORT_EVALUATION_TEXT_LIMIT')
        shown -= 1


# ---------------------------------------------------------------------------
# PR-6b: descriptive metrics (matrix 1.1). DESCRIPTIVE, NOT_CALIBRATED.
#
# Source fields are the ones live seals actually store (finding 28.12.2026): the
# top-level ``intervals`` field and ``prediction.winner`` that the pinned metrics read
# are never written by the live writer. Here:
#   * probabilities: prediction.simulation.{home_regulation_win_probability,
#     regulation_tie_probability, away_regulation_win_probability}
#   * total quantiles: prediction.simulation.total_quantiles {p05,p25,p50,p75,p95}
#   * outcome: the verified regulation score (``actual``); overtime never enters.
# Every record is validated per metric family; an invalid or missing field excludes the
# record from that family with a code that is counted, never silently. Nothing is derived
# (no p10/p90, no margin quantiles).
# ---------------------------------------------------------------------------
METRICS_FORMAT = 'PR6B_METRICS_V1'
PROB_FIELDS = ('home_regulation_win_probability', 'regulation_tie_probability', 'away_regulation_win_probability')
CLASSES = ('EV', 'BERABERLİK', 'DEPLASMAN')
QUANTILE_LEVELS = (('p05', .05), ('p25', .25), ('p50', .50), ('p75', .75), ('p95', .95))
INTERVALS = (('P05_P95', 'p05', 'p95'), ('P25_P75', 'p25', 'p75'))
PROB_SUM_TOLERANCE = 1e-6
LOG_FLOOR = 1e-15
BIN_EDGES = tuple(i / 10 for i in range(1, 10))      # [0,0.1), ..., [0.9,1.0]
MIN_BIN_N = 10                                        # matrix: n < 10 -> "yetersiz", bins not merged
MIN_CELL_N = 10                                       # below this a cell shows "örneklem yetersiz"
COX_MIN_N, COX_MIN_EACH = 50, 10
WILSON_Z = 1.959963984540054
MAX_PAST_METRIC_CELLS = 10


def _number(x):
    return type(x) in (int, float) and math.isfinite(x)


def validate_probabilities(simulation):
    """(probabilities in CLASSES order, None) or (None, exclusion code)."""
    if not isinstance(simulation, dict):
        return None, 'PROBABILITY_MISSING'
    values = [simulation.get(k) for k in PROB_FIELDS]
    if any(v is None for v in values):
        return None, 'PROBABILITY_MISSING'
    if not all(_number(v) for v in values) or any(v < 0 or v > 1 for v in values):
        return None, 'PROBABILITY_INVALID'
    if abs(sum(values) - 1) > PROB_SUM_TOLERANCE:
        return None, 'PROBABILITY_SUM_NOT_ONE'
    return [float(v) for v in values], None


def validate_quantiles(simulation):
    """(dict of the five stored total quantiles, None) or (None, exclusion code)."""
    q = simulation.get('total_quantiles') if isinstance(simulation, dict) else None
    if not isinstance(q, dict) or any(q.get(k) is None for k, _ in QUANTILE_LEVELS):
        return None, 'TOTAL_QUANTILES_MISSING'
    values = [q[k] for k, _ in QUANTILE_LEVELS]
    if not all(_number(v) for v in values):
        return None, 'TOTAL_QUANTILES_INVALID'
    if values != sorted(values):
        return None, 'TOTAL_QUANTILES_NOT_ORDERED'
    return {k: float(q[k]) for k, _ in QUANTILE_LEVELS}, None


def outcome_class(actual):
    """Regulation result class index: 0 home, 1 draw (regulation tie), 2 away."""
    home, away = actual
    return 0 if home > away else 1 if home == away else 2


def wilson(hits, n):
    if not n:
        return None
    p = hits / n
    denom = 1 + WILSON_Z ** 2 / n
    centre = (p + WILSON_Z ** 2 / (2 * n)) / denom
    half = WILSON_Z * math.sqrt(p * (1 - p) / n + WILSON_Z ** 2 / (4 * n * n)) / denom
    return (max(0.0, centre - half), min(1.0, centre + half))


def probability_bin(p):
    """0..9 for [0,0.1) ... [0.9,1.0]; a value exactly on a boundary goes to the upper bin."""
    import bisect
    return bisect.bisect_right(BIN_EDGES, p)


def reliability(pairs):
    """Equal-width bins of (probability, outcome); bins are never merged."""
    bins = [[] for _ in range(10)]
    for p, y in pairs:
        bins[probability_bin(p)].append((p, y))
    out = []
    for i, items in enumerate(bins):
        if not items:
            continue
        n = len(items)
        hits = sum(y for _, y in items)
        out.append(dict(bin=i, low=i / 10, high=(i + 1) / 10, n=n,
                        mean_probability=sum(p for p, _ in items) / n, observed_rate=hits / n,
                        wilson_95=wilson(hits, n), sufficient=n >= MIN_BIN_N))
    return out


def cox_calibration(pairs):
    """One-vs-rest y ~ a + b*logit(p) (Cox). Computed only with n >= 50 and >= 10 of each outcome."""
    n = len(pairs)
    positives = sum(y for _, y in pairs)
    if n < COX_MIN_N or positives < COX_MIN_EACH or n - positives < COX_MIN_EACH:
        return dict(status='NOT_COMPUTED', reason=f'n={n} pozitif={positives} negatif={n - positives}; '
                    f'gerekli n>={COX_MIN_N} ve her sonuçtan >={COX_MIN_EACH}')
    import numpy as np
    p = np.clip(np.array([x for x, _ in pairs], dtype=float), 1e-6, 1 - 1e-6)
    y = np.array([v for _, v in pairs], dtype=float)
    X = np.column_stack([np.ones(n), np.log(p / (1 - p))])
    beta = np.zeros(2)
    for _ in range(100):
        mu = 1 / (1 + np.exp(-X @ beta))
        w = mu * (1 - mu)
        hessian = X.T @ (X * w[:, None])
        try:
            step = np.linalg.solve(hessian, X.T @ (y - mu))
        except np.linalg.LinAlgError:
            return dict(status='NOT_COMPUTED', reason='singular matrix')
        beta = beta + step
        if np.max(np.abs(step)) < 1e-10:
            return dict(status='COMPUTED', intercept=float(beta[0]), slope=float(beta[1]), n=n)
    return dict(status='NOT_COMPUTED', reason='did not converge')


def point_errors(errors):
    if not errors:
        return None
    n = len(errors)
    return dict(n=n, mae=sum(abs(e) for e in errors) / n, rmse=math.sqrt(sum(e * e for e in errors) / n),
                bias=sum(errors) / n)


def pinball(rows):
    """Mean pinball loss per stored quantile; target is the regulation total."""
    out = {}
    for name, level in QUANTILE_LEVELS:
        losses = [max(level * (y - q[name]), (level - 1) * (y - q[name])) for q, y in rows]
        out[name] = dict(n=len(losses), mean=sum(losses) / len(losses)) if losses else None
    return out


def _day(ts):
    return (ts + 10800) // 86400                      # Europe/Istanbul calendar day


def cell_metrics(records):
    """Metrics for one cell of settled records: dicts with prediction, actual, start_utc, simulation."""
    exclusions = {}
    probs, quants = [], []
    totals, margins = [], []
    for r in records:
        (ph, pa), (ah, aa) = r['prediction'], r['actual']
        totals.append((ph + pa) - (ah + aa))
        margins.append((ph - pa) - (ah - aa))
        p, code = validate_probabilities(r['simulation'])
        if code:
            exclusions[code] = exclusions.get(code, 0) + 1
        else:
            probs.append((p, outcome_class(r['actual'])))
        q, code = validate_quantiles(r['simulation'])
        if code:
            exclusions[code] = exclusions.get(code, 0) + 1
        else:
            quants.append((q, ah + aa))
    result = dict(n=len(records), days=len({_day(r['start_utc']) for r in records}),
                  total_error=point_errors(totals), margin_error=point_errors(margins),
                  exclusions=dict(sorted(exclusions.items())), probability_n=len(probs), interval_n=len(quants))
    if probs:
        brier = [sum((p[k] - (k == y)) ** 2 for k in range(3)) for p, y in probs]
        floor_hits = sum(p[y] < LOG_FLOOR for p, y in probs)
        logloss = [-math.log(max(p[y], LOG_FLOOR)) for p, y in probs]
        top = []
        for p, y in probs:
            k = max(range(3), key=lambda i: (p[i], -i))  # ties: first in EV, BERABERLİK, DEPLASMAN order
            top.append((p[k], int(k == y)))
        per_class = {CLASSES[k]: [(p[k], int(y == k)) for p, y in probs] for k in range(3)}
        result.update(
            brier=sum(brier) / len(brier), log_loss=sum(logloss) / len(logloss), log_floor_hits=floor_hits,
            reliability_top_label=reliability(top),
            reliability_one_vs_rest={c: reliability(v) for c, v in per_class.items()},
            cox={c: cox_calibration(v) for c, v in per_class.items()})
    if quants:
        result['coverage'] = {}
        for name, lo, hi in INTERVALS:
            hits = sum(q[lo] <= y <= q[hi] for q, y in quants)
            result['coverage'][name] = dict(n=len(quants), hits=hits, observed=hits / len(quants),
                                            wilson_95=wilson(hits, len(quants)))
        result['pinball'] = pinball(quants)
    return result


def build_metrics(report, notes):
    """Settled, non-excluded forecasts only (the report's own list), per league x digest and horizon."""
    cells, horizons = {}, {}
    for f in report.get('forecasts') or []:
        if f.get('actual') is None:
            continue
        key = (f['league'], f['fixture_id'], f['model_digest'])
        note = notes.get(key)
        if note is None:
            raise ValueError('REPORT_EVALUATION_COUNT_SET_MISMATCH')
        r = dict(prediction=f['prediction'], actual=f['actual'], start_utc=note['start_utc'],
                 simulation=note['simulation'])
        cells.setdefault((f['league'], f['model_digest'], f.get('model_version') or ''), []).append(r)
        group = horizon_group(note['start_utc'] - note['receipt_utc'])
        horizons.setdefault((f['league'], f['model_digest']), {}).setdefault(group, []).append(r)
    out = []
    for (league, digest, version), records in sorted(cells.items()):
        m = cell_metrics(records)
        m.update(league=league, model_digest=digest, model_version=version,
                 horizon={g: cell_metrics(v) for g, v in horizons[(league, digest)].items()})
        out.append(m)
    return dict(format=METRICS_FORMAT, label='DESCRIPTIVE', calibration='NOT_CALIBRATED', cells=out)


def _f(x, digits=3):
    return 'yok' if x is None else f'{x:.{digits}f}'


def _wilson_text(w):
    return 'yok' if w is None else f'[{w[0]:.3f}, {w[1]:.3f}]'


def _cell_lines(c, full):
    head = f"{c['league']}·{c['model_digest'][:8]} n={c['n']} (gün {c['days']})"
    if c['n'] < MIN_CELL_N:
        return [f"{head} · örneklem yetersiz (eşik n>={MIN_CELL_N}); metrik gösterilmedi"]
    t, m = c['total_error'], c['margin_error']
    lines = [head,
             f"  Toplam hata (n={t['n']}): MAE {_f(t['mae'],2)} | RMSE {_f(t['rmse'],2)} | bias {t['bias']:+.2f} · "
             f"Fark hata (n={m['n']}): MAE {_f(m['mae'],2)} | RMSE {_f(m['rmse'],2)} | bias {m['bias']:+.2f}",
             f"  Kaynak: tahmin prediction.home ± prediction.away (nokta projeksiyonu); "
             f"gerçek normal süre skoru (uzatma hariç)"]
    if 'brier' in c:
        lines.append(f"  Olasılık (normal süre ev/beraberlik/deplasman; n={c['probability_n']}): "
                     f"Brier {_f(c['brier'],4)} | log-loss {_f(c['log_loss'],4)} "
                     f"(alt sınır {LOG_FLOOR:g}; sınıra takılan {c['log_floor_hits']})")
    else:
        lines.append(f"  Olasılık: VERİ YOK (geçerli olasılık 0/{c['n']})")
    if 'coverage' in c:
        for name, label in (('P05_P95', 'P05–P95'), ('P25_P75', 'P25–P75')):
            v = c['coverage'][name]
            lines.append(f"  Toplam {label} kapsaması: {v['hits']}/{v['n']} = {_f(v['observed'])} · "
                         f"Wilson95 {_wilson_text(v['wilson_95'])}")
        if full:
            pin = c['pinball']
            lines.append('  Pinball (normal süre toplamı): ' + ' | '.join(
                f"{k} {_f(pin[k]['mean'],2)}" for k, _ in QUANTILE_LEVELS))
    else:
        lines.append(f"  Toplam aralık kapsaması: VERİ YOK (geçerli yüzdelik 0/{c['n']})")
    if c['exclusions']:
        lines.append('  Dışarıda bırakılan (kayıt × ölçüm ailesi): ' +
                     ' · '.join(f'{k} {v}' for k, v in c['exclusions'].items()))
    if full and 'brier' in c:
        top = [b for b in c['reliability_top_label']]
        lines.append('  Güvenilirlik (en olası sınıf; kutu: ortalama → gerçekleşen, n): ' + ' · '.join(
            f"[{b['low']:.1f},{b['high']:.1f}{']' if b['bin'] == 9 else ')'} "
            + (f"{b['mean_probability']:.2f}→{b['observed_rate']:.2f} n={b['n']}" if b['sufficient']
               else f"n={b['n']} yetersiz") for b in top))
        lines.append(f'  Cox eğim/kesişim (bire-karşı-diğerleri; gerekli n>={COX_MIN_N} ve her sonuçtan >={COX_MIN_EACH}): '
                     + ' · '.join(f"{k} {v['slope']:.2f}/{v['intercept']:+.2f}" if v['status'] == 'COMPUTED'
                                  else f"{k} hesaplanmadı ({v['reason'].split(';')[0]})"
                                  for k, v in c['cox'].items()))
        groups = []
        for _, _, label in HORIZON_GROUPS:
            h = c['horizon'].get(label)
            if h is None:
                continue
            if h['n'] < MIN_CELL_N:
                groups.append(f"{label} n={h['n']} örneklem yetersiz")
            else:
                groups.append(f"{label} n={h['n']} toplam MAE {_f(h['total_error']['mae'],2)}"
                              + (f" Brier {_f(h['brier'],4)}" if 'brier' in h else ''))
        lines.append('  Ufuk (maç başlangıcı − commit makbuzu): ' + ' · '.join(groups))
    return lines


def render_metrics(metrics, running_digest):
    """PR-6b block: running version in full, other versions compact; folds to the message limit."""
    cells = metrics['cells']
    running = [c for c in cells if running_digest and c['model_digest'] == running_digest]
    past = sorted((c for c in cells if c not in running), key=lambda c: (-c['n'], c['model_digest']))
    head = ['BETİMSEL METRİKLER (PR-6b) · DESCRIPTIVE · NOT_CALIBRATED · kalibrasyon kanıtı değildir',
            'Kaynak: canlı kayıtların prediction.simulation alanı (normal süre olasılıkları ve toplam yüzdelikleri) '
            've doğrulanmış normal süre skoru; uzatma hiçbir sınıflandırmaya ve hataya girmez. '
            'Yalnızca sonuçlu ve hariç tutulmamış kayıtlar; her ölçümün yanında kendi n\'i.',
            f'P10/P90 ve fark yüzdelikleri: VERİ YOK (saklanmıyor; türetilmez). '
            f'Hücre eşiği n>={MIN_CELL_N}; kutu eşiği n>={MIN_BIN_N}; Cox n>={COX_MIN_N} ve her sonuçtan >={COX_MIN_EACH}.']
    if not cells:
        return '\n'.join(head + ['Sonuçlanmış kayıt yok; metrik hesaplanmadı.'])
    shown = min(MAX_PAST_METRIC_CELLS, len(past))
    while True:
        lines = list(head)
        if running_digest and not running:
            lines.append(f'ÇALIŞAN SÜRÜM {running_digest[:8]}: sonuçlanmış kaydı yok.')
        for c in running:
            lines.append('ÇALIŞAN SÜRÜM ' + c['model_version'][:60])
            lines.extend(_cell_lines(c, True))
        if past:
            lines.append('ESKİ SÜRÜMLER (sonuçlanmış kayıt sayısına göre; sürümler birleştirilmez)')
            for c in past[:shown]:
                lines.extend(_cell_lines(c, False))
            if len(past) > shown:
                lines.append(f'… gösterilmeyen {len(past) - shown} eski sürüm '
                             f'({sum(c["n"] for c in past[shown:])} sonuçlanmış kayıt)')
        text = '\n'.join(lines)
        if _units(text) <= TEXT_LIMIT or shown == 0:
            if _units(text) > TEXT_LIMIT:
                raise ValueError('REPORT_EVALUATION_TEXT_LIMIT')
            return text
        shown -= 1
