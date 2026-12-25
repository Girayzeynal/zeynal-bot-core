"""Database-side guard (option b): the three immutable core tables refuse a second write to a key.

Why: the existing BEFORE UPDATE / BEFORE DELETE triggers (live_analysis_ledger.py, a
protocol-pinned file that is not touched here) do not stop SQLite's REPLACE conflict
resolution. With the default PRAGMA recursive_triggers=OFF, the replace clause and the replace
statement delete the conflicting row without firing delete triggers and insert a new one. A BEFORE
INSERT trigger runs before conflict resolution on every connection, whatever its pragmas.

Contract once applied: inserting a key that already exists in one of the three tables fails
with the table's IMMUTABLE_* message, whatever conflict clause the statement uses (plain,
replace, ignore, do-nothing or upsert). New keys insert as before.

Key columns are NOT NULL without defaults and there is no other UNIQUE index (checked in
live_analysis_ledger.py), so one EXISTS over the primary key covers every conflict a replace
could resolve; ``apply`` checks both on the database itself and refuses otherwise.

Applying writes the schema (three sqlite_schema rows; no table row changes). The only caller
is the authorised operator command /cekirdek_koruma (hybrid_engine.core_guard_command), whose
apply step must quote the snapshot token of the read-only check; the token is recomputed in
the write transaction and a change to any of its inputs in between refuses. ``verify`` and
``inspect`` are read-only.

Schema check scope (_check_schema): the core tables and the six existing triggers present,
exact primary keys, strict key columns, no other UNIQUE index, no same-name guard trigger with
another body. It is not an allowlist: other indexes or triggers already present are not
refused; schema_fingerprint only proves they did not change between check and apply.
"""
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
import threading
import time

TABLE_KEYS = {
    'live_analysis_snapshots': ('league', 'fixture_id', 'model_digest'),
    'live_analysis_commit_receipts': ('league', 'fixture_id', 'model_digest'),
    'verified_analysis_results': ('league', 'fixture_id', 'scope'),
}
MESSAGES = {
    'live_analysis_snapshots': 'IMMUTABLE_LIVE_SNAPSHOT',
    'live_analysis_commit_receipts': 'IMMUTABLE_COMMIT_RECEIPT',
    'verified_analysis_results': 'IMMUTABLE_VERIFIED_RESULT',
}
NAMES = {
    'live_analysis_snapshots': 'live_analysis_no_overwrite',
    'live_analysis_commit_receipts': 'live_receipt_no_overwrite',
    'verified_analysis_results': 'analysis_result_no_overwrite',
}
# Refusal codes raised by this module; only these are shown to the operator by name.
KNOWN_CODES = frozenset({
    'CORE_GUARD_SYMLINK_REFUSED', 'CORE_GUARD_DATABASE_REQUIRED', 'CORE_GUARD_SCHEMA_REQUIRED',
    'CORE_GUARD_PRIMARY_KEY_CHANGED', 'CORE_GUARD_KEY_COLUMN_NOT_STRICT', 'CORE_GUARD_EXTRA_UNIQUE_INDEX',
    'CORE_GUARD_TRIGGER_MISMATCH', 'CORE_GUARD_ROWS_CHANGED', 'CORE_GUARD_SNAPSHOT_CHANGED',
    'CORE_GUARD_UNKNOWN_STORAGE_CLASS',
})
# The six triggers created by live_analysis_ledger.py; their presence proves the real schema.
EXISTING_TRIGGERS = frozenset({
    'live_receipt_no_update', 'live_receipt_no_delete', 'live_analysis_no_update',
    'live_analysis_no_delete', 'analysis_result_no_update', 'analysis_result_no_delete',
})


def _trigger_sql(table):
    match = ' AND '.join(f'{column}=NEW.{column}' for column in TABLE_KEYS[table])
    return (f'CREATE TRIGGER {NAMES[table]} BEFORE INSERT ON {table} '
            f'WHEN EXISTS (SELECT 1 FROM {table} WHERE {match}) '
            f"BEGIN SELECT RAISE(ABORT,'{MESSAGES[table]}'); END")


# Exact text SQLite stores in sqlite_schema.sql; verify() compares bodies, not only names.
GUARD_TRIGGERS = {NAMES[table]: _trigger_sql(table) for table in TABLE_KEYS}


def _path(path):
    path = Path(path).absolute()
    if path.resolve() != path:
        raise ValueError('CORE_GUARD_SYMLINK_REFUSED')
    if not path.is_file():
        raise ValueError('CORE_GUARD_DATABASE_REQUIRED')
    return path


def _state(db):
    triggers = dict(db.execute("SELECT name, sql FROM sqlite_schema WHERE type='trigger'").fetchall())
    missing = sorted(name for name in GUARD_TRIGGERS if name not in triggers)
    mismatched = sorted(name for name, sql in GUARD_TRIGGERS.items() if name in triggers and triggers[name] != sql)
    return triggers, missing, mismatched


def _check_schema(db, triggers):
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
    if not set(TABLE_KEYS) <= tables or not EXISTING_TRIGGERS <= set(triggers):
        raise ValueError('CORE_GUARD_SCHEMA_REQUIRED')
    for table, key in TABLE_KEYS.items():
        columns = db.execute(f'PRAGMA table_info({table})').fetchall()   # cid, name, type, notnull, dflt, pk
        primary = [row[1] for row in sorted(columns, key=lambda r: r[5]) if row[5]]
        if tuple(primary) != key:
            raise ValueError('CORE_GUARD_PRIMARY_KEY_CHANGED')
        # A NULL key or a key column default would let the replace clause resolve a conflict the
        # EXISTS check never saw (a NULL replaced by the default). Require NOT NULL, no default.
        if any(not row[3] or row[4] is not None for row in columns if row[1] in key):
            raise ValueError('CORE_GUARD_KEY_COLUMN_NOT_STRICT')
        for _, index, unique, origin, _ in db.execute(f'PRAGMA index_list({table})'):
            if unique and origin != 'pk':
                raise ValueError('CORE_GUARD_EXTRA_UNIQUE_INDEX')


def _typed(value):
    """SQLite storage class + value, so NULL, INTEGER, REAL, TEXT and BLOB never collide."""
    if value is None:
        return ['N']
    if type(value) is int:
        return ['I', str(value)]
    if type(value) is float:
        return ['R', value.hex()]
    if type(value) is str:
        return ['T', value]
    if type(value) is bytes:
        return ['B', value.hex()]
    raise TypeError('CORE_GUARD_UNKNOWN_STORAGE_CLASS')


def row_digests(db):
    """Row count and SHA-256 over every row of each core table, in primary-key order.

    Each value is encoded with its storage class (see _typed). The evidence that applying the
    guard changed no stored row: taken before and after, inside the same transaction, the two
    must be identical."""
    out = {}
    for table, key in TABLE_KEYS.items():
        digest, count = hashlib.sha256(), 0
        for row in db.execute(f'SELECT * FROM {table} ORDER BY {",".join(key)}'):
            line = json.dumps([_typed(v) for v in row], separators=(',', ':'), ensure_ascii=False)
            digest.update(line.encode() + b'\n')
            count += 1
        out[table] = dict(rows=count, sha256=digest.hexdigest())
    return out


def schema_fingerprint(db):
    """SHA-256 over the stored definition of every schema object on the three core tables
    (the tables, all their indexes including automatic ones, all their triggers), sorted."""
    names = ','.join('?' * len(TABLE_KEYS))
    rows = db.execute(f'SELECT type, name, tbl_name, sql FROM sqlite_schema WHERE tbl_name IN ({names}) '
                      'ORDER BY type, name', tuple(TABLE_KEYS)).fetchall()
    return hashlib.sha256(json.dumps(rows, separators=(',', ':'), ensure_ascii=False).encode()).hexdigest()


def snapshot_token(sqlite_version, release, schema, guard, tables, definitions):
    """Full SHA-256 over library, release, schema verdict, guard state, every table's row digest
    and the schema fingerprint (stored definitions of the core tables, indexes and triggers).

    A deterministic fingerprint, not a secret and not authentication (authorisation is the
    operator user list). It binds an apply to one database snapshot: the apply proceeds only
    if the token recomputed inside the write transaction equals the quoted one."""
    material = dict(sqlite_version=sqlite_version, release=release, schema=schema, guard=guard, tables=tables,
                    definitions=definitions)
    return hashlib.sha256(json.dumps(material, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def _guard_state(missing, mismatched):
    status = 'MISMATCH' if mismatched else ('MISSING' if missing else 'GUARDED')
    return dict(status=status, missing=missing, mismatched=mismatched)


def inspect(path, release=None):
    """Read-only report for the operator: SQLite version, schema check, guard state, row
    evidence and the snapshot token an apply must quote. When the schema check fails, rows are
    not read (a table may be missing) and no token is issued: apply would refuse anyway."""
    path = _path(path)
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=5)) as db:
        db.execute('PRAGMA query_only=ON')
        db.execute('BEGIN')                                  # one consistent snapshot for all reads
        triggers, missing, mismatched = _state(db)
        try:
            _check_schema(db, triggers)
            schema = 'OK'
        except ValueError as exc:
            schema = str(exc)
        tables = row_digests(db) if schema == 'OK' else None
        definitions = schema_fingerprint(db)
        journal = db.execute('PRAGMA journal_mode').fetchone()[0]
    guard = _guard_state(missing, mismatched)
    token = (snapshot_token(sqlite3.sqlite_version, release, schema, guard, tables, definitions)
             if tables is not None else None)
    return dict(sqlite_version=sqlite3.sqlite_version, journal_mode=journal, schema=schema, guard=guard,
                tables=tables, definitions=definitions, token=token)


def verify(path):
    """Read-only: GUARDED only when all three triggers exist with exactly the expected body."""
    path = _path(path)
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=1)) as db:
        db.execute('PRAGMA query_only=ON')
        _, missing, mismatched = _state(db)
    return _guard_state(missing, mismatched)


INTEGRITY_MAX_MESSAGES = 20
INTEGRITY_MAX_SECONDS = 20.0      # below the command timeout, so a reply always comes and the read lock ends


def integrity(path, *, max_seconds=INTEGRITY_MAX_SECONDS, max_messages=INTEGRITY_MAX_MESSAGES):
    """Read-only PRAGMA integrity_check over the whole database file.

    It reads every page and holds a shared lock while it runs; in the production rollback
    journal mode, writers (the ledger waits 1 s) cannot commit meanwhile. So it is a separate,
    explicitly requested step, stopped at ``max_seconds`` two ways (a progress handler, and a timer
    calling interrupt() in case the SQLite build does not call the handler inside the page check):
    the result is then INTERRUPTED_TIME_LIMIT (not verified), never OK. Only the first ``max_messages`` messages
    are kept, each truncated; nothing is written and nothing is repaired."""
    path = _path(path)
    size = path.stat().st_size
    started = time.monotonic()
    deadline = started + float(max_seconds)
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=1)) as db:
        db.execute('PRAGMA query_only=ON')
        journal = db.execute('PRAGMA journal_mode').fetchone()[0]
        page_size = db.execute('PRAGMA page_size').fetchone()[0]
        page_count = db.execute('PRAGMA page_count').fetchone()[0]
        db.set_progress_handler(lambda: 1 if time.monotonic() > deadline else 0, 1000)
        timer = threading.Timer(max(0.0, deadline - time.monotonic()), db.interrupt)
        timer.daemon = True
        timer.start()
        try:
            rows = db.execute(f'PRAGMA integrity_check({int(max_messages)})').fetchall()
        except sqlite3.OperationalError as exc:
            if 'interrupt' not in str(exc).lower():
                raise
            rows = None
        finally:
            timer.cancel()
            db.set_progress_handler(None, 0)
    seconds = round(time.monotonic() - started, 3)
    if rows is None:
        status, messages = 'INTERRUPTED_TIME_LIMIT', []
    else:
        messages = [str(row[0])[:200] for row in rows]
        status = 'OK' if messages == ['ok'] else 'FAILED'
    return dict(status=status, messages=messages, seconds=seconds, size_bytes=size, page_size=page_size,
                page_count=page_count, journal_mode=journal, sqlite_version=sqlite3.sqlite_version,
                max_seconds=float(max_seconds))


def apply(path, *, expected_token, release):
    """Create the missing guard triggers in one IMMEDIATE transaction; never touch a row.

    Refuses (and changes nothing) when the database lacks the real core schema, when a
    primary key differs, when another UNIQUE index exists, or when a guard trigger of the
    same name has a different body, or when the snapshot token recomputed inside the
    IMMEDIATE transaction differs from ``expected_token`` (the token of the check the operator
    read). Row digests (count + SHA-256) are taken before and after inside the same
    transaction and must be identical; both are returned as evidence.
    """
    path = _path(path)
    with closing(sqlite3.connect(path, isolation_level=None, timeout=5)) as db:
        db.execute('BEGIN IMMEDIATE')
        try:
            triggers, missing, mismatched = _state(db)
            _check_schema(db, triggers)
            if mismatched:
                raise ValueError('CORE_GUARD_TRIGGER_MISMATCH')
            before = row_digests(db)
            current = snapshot_token(sqlite3.sqlite_version, release, 'OK', _guard_state(missing, mismatched), before,
                                     schema_fingerprint(db))
            if expected_token != current:
                raise ValueError('CORE_GUARD_SNAPSHOT_CHANGED')
            for name in missing:
                db.execute(GUARD_TRIGGERS[name])
            after = row_digests(db)
            if after != before:
                raise ValueError('CORE_GUARD_ROWS_CHANGED')
            _, still_missing, still_mismatched = _state(db)
            if still_missing or still_mismatched:
                raise ValueError('CORE_GUARD_TRIGGER_MISMATCH')
            db.execute('COMMIT')
        except BaseException:
            if db.in_transaction:
                db.execute('ROLLBACK')
            raise
    return dict(created=missing, already=sorted(set(GUARD_TRIGGERS) - set(missing)), before=before, after=after)
