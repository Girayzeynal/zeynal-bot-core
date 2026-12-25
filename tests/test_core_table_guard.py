"""Option (b) guard triggers: applied only to scratch copies of the real schema, never production.

REPLACE-statement behaviour is tested in test_core_table_replace_ban.py (CoreGuardBehaviourTests),
the one file allowed to contain such SQL.
"""
import ast
import hashlib
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from unittest import TestCase

from hybrid_engine import core_table_guard as guard
from live_analysis_ledger import LiveAnalysisLedger
from tests.test_archive_inventory import Base

ROOT = Path(__file__).resolve().parents[1]


def file_sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def rows_sha(path):
    """Every row of the three core tables, in key order: what must never change."""
    with sqlite3.connect(path) as db:
        out = {}
        for table, key in guard.TABLE_KEYS.items():
            rows = db.execute(f'SELECT * FROM {table} ORDER BY {",".join(key)}').fetchall()
            out[table] = (len(rows), hashlib.sha256(repr(rows).encode()).hexdigest())
        return out


class ApplyOnRealArchiveTests(Base):
    """A settled scratch archive (snapshots, receipts, verified results) built by the real writers."""

    def setUp(self):
        super().setUp()
        self.settle()

    def test_apply_adds_exactly_the_three_triggers_and_changes_no_row(self):
        before = rows_sha(self.path)
        self.assertTrue(all(n > 0 for n, _ in before.values()))
        self.assertEqual(guard.verify(self.path)['status'], 'MISSING')
        result = guard.apply(self.path)
        self.assertEqual(result, dict(created=sorted(guard.GUARD_TRIGGERS), already=[]))
        self.assertEqual(rows_sha(self.path), before)
        with sqlite3.connect(self.path) as db:
            stored = dict(db.execute("SELECT name, sql FROM sqlite_schema WHERE type='trigger'").fetchall())
        self.assertEqual({n: stored[n] for n in guard.GUARD_TRIGGERS}, guard.GUARD_TRIGGERS)   # exact bodies
        self.assertTrue(guard.EXISTING_TRIGGERS <= set(stored))                                   # untouched
        self.assertEqual(guard.verify(self.path), dict(status='GUARDED', missing=[], mismatched=[]))

    def test_apply_is_idempotent(self):
        guard.apply(self.path)
        before = rows_sha(self.path)
        self.assertEqual(guard.apply(self.path), dict(created=[], already=sorted(guard.GUARD_TRIGGERS)))
        self.assertEqual(rows_sha(self.path), before)

    def test_legitimate_new_keys_still_write_after_apply(self):
        guard.apply(self.path)
        before = rows_sha(self.path)
        self.commit(self.games[1], 'c' * 64)                 # new forecast + receipt through the real writer
        after = rows_sha(self.path)
        for table in ('live_analysis_snapshots', 'live_analysis_commit_receipts'):
            self.assertEqual(after[table][0], before[table][0] + 1)
        self.assertEqual(after['verified_analysis_results'], before['verified_analysis_results'])

    def test_existing_key_is_refused_whatever_the_plain_or_ignore_clause(self):
        guard.apply(self.path)
        before = rows_sha(self.path)
        with sqlite3.connect(self.path) as db:
            row = db.execute('SELECT * FROM live_analysis_snapshots LIMIT 1').fetchone()
            for verb in ('INSERT', 'INSERT OR IGNORE', 'INSERT OR ABORT', 'INSERT OR FAIL', 'INSERT OR ROLLBACK'):
                with self.subTest(verb=verb), self.assertRaisesRegex(sqlite3.IntegrityError, '^IMMUTABLE_LIVE_SNAPSHOT$'):
                    db.execute(f'{verb} INTO live_analysis_snapshots VALUES(?,?,?,?,?,?)', row)
            with self.assertRaisesRegex(sqlite3.IntegrityError, '^IMMUTABLE_LIVE_SNAPSHOT$'):
                db.execute('INSERT INTO live_analysis_snapshots VALUES(?,?,?,?,?,?) ON CONFLICT DO NOTHING', row)
        self.assertEqual(rows_sha(self.path), before)

    def test_settling_again_after_apply_writes_nothing_and_raises_nothing(self):
        guard.apply(self.path)
        before = rows_sha(self.path)
        self.settle()                                        # results already written: writer skips them
        self.assertEqual(rows_sha(self.path), before)


class RefusalTests(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.path = self.dir / 'scratch.sqlite'
        LiveAnalysisLedger(self.path)

    def assert_refused(self, code, path=None):
        path = path or self.path
        before = file_sha(path) if Path(path).exists() else None
        with self.assertRaisesRegex(ValueError, f'^{code}$'):
            guard.apply(path)
        self.assertEqual(file_sha(path) if Path(path).exists() else None, before)

    def test_same_name_with_another_body_is_refused_and_nothing_is_created(self):
        with sqlite3.connect(self.path) as db:
            db.execute('CREATE TRIGGER live_analysis_no_overwrite BEFORE INSERT ON live_analysis_snapshots '
                       'BEGIN SELECT 1; END')
        self.assert_refused('CORE_GUARD_TRIGGER_MISMATCH')
        self.assertEqual(guard.verify(self.path)['status'], 'MISMATCH')
        self.assertEqual(guard.verify(self.path)['mismatched'], ['live_analysis_no_overwrite'])
        self.assertEqual(guard.verify(self.path)['missing'], ['analysis_result_no_overwrite', 'live_receipt_no_overwrite'])

    def test_nullable_or_defaulted_key_column_is_refused(self):
        # Same tables and six immutability triggers, but one key column has a default.
        other = self.dir / 'defaulted.sqlite'
        with sqlite3.connect(self.path) as src, sqlite3.connect(other) as dst:
            for (sql,) in src.execute("SELECT sql FROM sqlite_schema WHERE sql IS NOT NULL "
                                     "ORDER BY CASE type WHEN 'table' THEN 0 WHEN 'index' THEN 1 ELSE 2 END"):
                if 'CREATE TABLE live_analysis_snapshots' in sql:
                    sql = sql.replace('model_digest TEXT NOT NULL', "model_digest TEXT NOT NULL DEFAULT 'x'")
                dst.execute(sql)
        self.assertEqual(guard.verify(other)['status'], 'MISSING')
        self.assert_refused('CORE_GUARD_KEY_COLUMN_NOT_STRICT', other)

    def test_a_failure_after_begin_rolls_back_cleanly(self):
        # Any error inside the IMMEDIATE transaction leaves no trigger behind and raises the
        # original error, not a secondary ROLLBACK error.
        from unittest.mock import patch
        real = guard._state
        calls = []
        def failing_second_state(db):
            calls.append(1)
            if len(calls) == 2:
                raise ValueError('CORE_GUARD_TRIGGER_MISMATCH')
            return real(db)
        with patch.object(guard, '_state', failing_second_state):
            self.assert_refused('CORE_GUARD_TRIGGER_MISMATCH')
        self.assertEqual(len(calls), 2)                     # failed after the triggers were created
        self.assertEqual(guard.verify(self.path)['status'], 'MISSING')

    def test_extra_unique_index_is_refused(self):
        with sqlite3.connect(self.path) as db:
            db.execute('CREATE UNIQUE INDEX extra ON live_analysis_snapshots(sha256)')
        self.assert_refused('CORE_GUARD_EXTRA_UNIQUE_INDEX')

    def test_database_without_the_core_schema_is_refused(self):
        other = self.dir / 'other.sqlite'
        sqlite3.connect(other).close()
        self.assert_refused('CORE_GUARD_SCHEMA_REQUIRED', other)

    def test_missing_file_is_refused_and_not_created(self):
        missing = self.dir / 'missing.sqlite'
        self.assert_refused('CORE_GUARD_DATABASE_REQUIRED', missing)
        self.assertFalse(missing.exists())

    def test_symlink_is_refused(self):
        link = self.dir / 'link.sqlite'
        os.symlink(self.path, link)
        self.assert_refused('CORE_GUARD_SYMLINK_REFUSED', link)

    def test_verify_is_read_only(self):
        before = file_sha(self.path)
        self.assertEqual(guard.verify(self.path)['status'], 'MISSING')
        self.assertEqual(file_sha(self.path), before)


class NotWiredTests(TestCase):
    def test_no_production_module_imports_the_guard(self):
        # Applying it to production is a separate decision: nothing outside tests may call it yet.
        users = []
        for path in ROOT.rglob('*.py'):
            parts = path.relative_to(ROOT).parts
            if parts[0] in {'tests', '.git', '.venv', 'venv'} or '__pycache__' in parts or path.name == 'core_table_guard.py':
                continue
            tree = ast.parse(path.read_text(encoding='utf-8'))
            names = {a.name for n in ast.walk(tree) if isinstance(n, (ast.Import, ast.ImportFrom)) for a in n.names}
            modules = {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module}
            if 'core_table_guard' in ' '.join(names | modules):
                users.append(str(path.relative_to(ROOT)))
        self.assertEqual(users, [])

    def test_pinned_ledger_file_does_not_define_the_guard(self):
        source = (ROOT / 'live_analysis_ledger.py').read_text(encoding='utf-8')
        self.assertFalse(any(name in source for name in guard.GUARD_TRIGGERS))
