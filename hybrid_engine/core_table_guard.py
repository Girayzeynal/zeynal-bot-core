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

Applying writes the schema (three sqlite_schema rows; no table row changes). Nothing in the
bot calls ``apply``: running it on the production database is a separate, explicit decision.
``verify`` is read-only.
"""
from contextlib import closing
from pathlib import Path
import sqlite3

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


def verify(path):
    """Read-only: GUARDED only when all three triggers exist with exactly the expected body."""
    path = _path(path)
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=1)) as db:
        db.execute('PRAGMA query_only=ON')
        _, missing, mismatched = _state(db)
    status = 'MISMATCH' if mismatched else ('MISSING' if missing else 'GUARDED')
    return dict(status=status, missing=missing, mismatched=mismatched)


def apply(path):
    """Create the missing guard triggers in one IMMEDIATE transaction; never touch a row.

    Refuses (and changes nothing) when the database lacks the real core schema, when a
    primary key differs, when another UNIQUE index exists, or when a guard trigger of the
    same name has a different body. Row counts are compared inside the transaction.
    """
    path = _path(path)
    with closing(sqlite3.connect(path, isolation_level=None, timeout=5)) as db:
        db.execute('BEGIN IMMEDIATE')
        try:
            triggers, missing, mismatched = _state(db)
            _check_schema(db, triggers)
            if mismatched:
                raise ValueError('CORE_GUARD_TRIGGER_MISMATCH')
            counts = {t: db.execute(f'SELECT COUNT(*) FROM {t}').fetchone()[0] for t in TABLE_KEYS}
            for name in missing:
                db.execute(GUARD_TRIGGERS[name])
            if {t: db.execute(f'SELECT COUNT(*) FROM {t}').fetchone()[0] for t in TABLE_KEYS} != counts:
                raise ValueError('CORE_GUARD_ROW_COUNT_CHANGED')
            _, still_missing, still_mismatched = _state(db)
            if still_missing or still_mismatched:
                raise ValueError('CORE_GUARD_TRIGGER_MISMATCH')
            db.execute('COMMIT')
        except BaseException:
            if db.in_transaction:
                db.execute('ROLLBACK')
            raise
    return dict(created=missing, already=sorted(set(GUARD_TRIGGERS) - set(missing)))
