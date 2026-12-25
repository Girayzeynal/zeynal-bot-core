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


def apply_now(path, release=None):
    """The operator flow: read-only check, then apply quoting that check's token."""
    return guard.apply(path, expected_token=guard.inspect(path, release=release)['token'], release=release)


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
        report = guard.inspect(self.path)
        result = apply_now(self.path)
        self.assertEqual((result['created'], result['already']), (sorted(guard.GUARD_TRIGGERS), []))
        self.assertEqual(result['before'], result['after'])                   # evidence taken in the transaction
        self.assertEqual(result['before'], report['tables'])                  # inspect sees the same rows
        self.assertEqual(rows_sha(self.path), before)
        with sqlite3.connect(self.path) as db:
            stored = dict(db.execute("SELECT name, sql FROM sqlite_schema WHERE type='trigger'").fetchall())
        self.assertEqual({n: stored[n] for n in guard.GUARD_TRIGGERS}, guard.GUARD_TRIGGERS)   # exact bodies
        self.assertTrue(guard.EXISTING_TRIGGERS <= set(stored))                                   # untouched
        self.assertEqual(guard.verify(self.path), dict(status='GUARDED', missing=[], mismatched=[]))

    def test_apply_is_idempotent(self):
        apply_now(self.path)
        before = rows_sha(self.path)
        result = apply_now(self.path)
        self.assertEqual((result['created'], result['already']), ([], sorted(guard.GUARD_TRIGGERS)))
        self.assertEqual(rows_sha(self.path), before)

    def test_legitimate_new_keys_still_write_after_apply(self):
        apply_now(self.path)
        before = rows_sha(self.path)
        self.commit(self.games[1], 'c' * 64)                 # new forecast + receipt through the real writer
        after = rows_sha(self.path)
        for table in ('live_analysis_snapshots', 'live_analysis_commit_receipts'):
            self.assertEqual(after[table][0], before[table][0] + 1)
        self.assertEqual(after['verified_analysis_results'], before['verified_analysis_results'])

    def test_existing_key_is_refused_whatever_the_plain_or_ignore_clause(self):
        apply_now(self.path)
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
        apply_now(self.path)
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
            guard.apply(path, expected_token='0' * 64, release=None)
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
        token = guard.inspect(self.path)['token']
        real = guard._state
        calls = []
        def failing_second_state(db):
            calls.append(1)
            if len(calls) == 2:
                raise ValueError('CORE_GUARD_TRIGGER_MISMATCH')
            return real(db)
        before = file_sha(self.path)
        with patch.object(guard, '_state', failing_second_state), \
                self.assertRaisesRegex(ValueError, '^CORE_GUARD_TRIGGER_MISMATCH$'):
            guard.apply(self.path, expected_token=token, release=None)
        self.assertEqual(file_sha(self.path), before)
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

    def test_a_column_added_to_an_empty_core_table_refuses(self):
        # Empty tables: row digests cannot see it, the schema fingerprint does.
        token = guard.inspect(self.path, release='r1')['token']
        with sqlite3.connect(self.path) as db:
            db.execute('ALTER TABLE verified_analysis_results ADD COLUMN note TEXT')
        before = file_sha(self.path)
        with self.assertRaisesRegex(ValueError, '^CORE_GUARD_SNAPSHOT_CHANGED$'):
            guard.apply(self.path, expected_token=token, release='r1')
        self.assertEqual(file_sha(self.path), before)

    def test_verify_is_read_only(self):
        before = file_sha(self.path)
        self.assertEqual(guard.verify(self.path)['status'], 'MISSING')
        self.assertEqual(file_sha(self.path), before)


class SnapshotTokenTests(Base):
    def setUp(self):
        super().setUp()
        self.settle()

    def test_a_new_row_after_the_check_refuses_and_writes_nothing(self):
        token = guard.inspect(self.path, release='r1')['token']
        self.commit(self.games[1], 'c' * 64)                 # a new forecast arrives in between
        before = file_sha(self.path)
        with self.assertRaisesRegex(ValueError, '^CORE_GUARD_SNAPSHOT_CHANGED$'):
            guard.apply(self.path, expected_token=token, release='r1')
        self.assertEqual(file_sha(self.path), before)
        self.assertEqual(guard.verify(self.path)['status'], 'MISSING')

    def test_another_release_or_a_made_up_token_refuses(self):
        token = guard.inspect(self.path, release='r1')['token']
        for release, quoted in (('r2', token), ('r1', 'f' * 64)):
            with self.subTest(release=release), self.assertRaisesRegex(ValueError, '^CORE_GUARD_SNAPSHOT_CHANGED$'):
                guard.apply(self.path, expected_token=quoted, release=release)
        self.assertEqual(guard.verify(self.path)['status'], 'MISSING')
        guard.apply(self.path, expected_token=token, release='r1')   # the matching token still works
        self.assertEqual(guard.verify(self.path)['status'], 'GUARDED')

    def test_a_schema_change_after_the_check_refuses_even_when_rows_are_identical(self):
        changes = {
            'non_unique_index': 'CREATE INDEX extra_lookup ON live_analysis_snapshots(created_utc)',
            'trigger_on_core_table': ("CREATE TRIGGER extra_note AFTER INSERT ON verified_analysis_results "
                                      "BEGIN SELECT 1; END"),
        }
        for name, ddl in changes.items():
            with self.subTest(name), TemporaryDirectory() as tmp:
                path = Path(tmp) / 'copy.sqlite'
                with sqlite3.connect(self.path) as src, sqlite3.connect(path) as dst:
                    src.backup(dst)
                token = guard.inspect(path, release='r1')['token']
                rows = rows_sha(path)
                with sqlite3.connect(path) as db:
                    db.execute(ddl)
                self.assertEqual(rows_sha(path), rows)                      # rows identical ...
                before = file_sha(path)
                with self.assertRaisesRegex(ValueError, '^CORE_GUARD_SNAPSHOT_CHANGED$'):
                    guard.apply(path, expected_token=token, release='r1')   # ... yet refused
                self.assertEqual(file_sha(path), before)

    def test_an_unrelated_table_does_not_invalidate_the_token(self):
        token = guard.inspect(self.path, release='r1')['token']
        with sqlite3.connect(self.path) as db:
            db.execute('CREATE TABLE unrelated_runtime_state (k TEXT PRIMARY KEY, v TEXT)')
        guard.apply(self.path, expected_token=token, release='r1')
        self.assertEqual(guard.verify(self.path)['status'], 'GUARDED')

    def test_token_changes_with_the_guard_state(self):
        before = guard.inspect(self.path)['token']
        apply_now(self.path)
        self.assertNotEqual(guard.inspect(self.path)['token'], before)


class TypedDigestTests(TestCase):
    def test_storage_classes_never_collide_and_blobs_are_supported(self):
        values = [None, 1, 1.0, '1', b'1', 0, '', b'']
        encoded = [guard._typed(v) for v in values]
        self.assertEqual(len({repr(e) for e in encoded}), len(values))
        with self.assertRaisesRegex(TypeError, '^CORE_GUARD_UNKNOWN_STORAGE_CLASS$'):
            guard._typed(object())

    def test_row_digest_distinguishes_text_from_integer_and_blob(self):
        digests = []
        for value in ('1', 1, b'1'):
            with sqlite3.connect(':memory:') as db:
                for table, key in guard.TABLE_KEYS.items():
                    db.execute(f'CREATE TABLE {table} ({", ".join(key)}, v)')
                db.execute('INSERT INTO live_analysis_snapshots VALUES (?,?,?,?)', ('NBA', 'f', 'm', value))
                digests.append(guard.row_digests(db)['live_analysis_snapshots']['sha256'])
        self.assertEqual(len(set(digests)), 3)


class InspectTests(Base):
    def test_inspect_is_read_only_and_reports_everything_the_operator_needs(self):
        self.settle()
        before = file_sha(self.path)
        report = guard.inspect(self.path)
        self.assertEqual(file_sha(self.path), before)
        self.assertEqual(report['sqlite_version'], sqlite3.sqlite_version)
        self.assertEqual(report['schema'], 'OK')
        self.assertEqual(report['guard']['status'], 'MISSING')
        self.assertEqual(set(report['tables']), set(guard.TABLE_KEYS))
        self.assertEqual({t: v['rows'] for t, v in report['tables'].items()},
                         {t: n for t, (n, _) in rows_sha(self.path).items()})
        self.assertIn(report['journal_mode'], {'delete', 'wal', 'truncate', 'persist', 'memory', 'off'})

    def test_inspect_reports_a_schema_problem_instead_of_raising(self):
        with sqlite3.connect(self.path) as db:
            db.execute('CREATE UNIQUE INDEX extra ON live_analysis_snapshots(sha256)')
        report = guard.inspect(self.path)
        self.assertEqual((report['schema'], report['tables'], report['token']),
                         ('CORE_GUARD_EXTRA_UNIQUE_INDEX', None, None))

    def test_token_is_a_full_sha256(self):
        self.assertRegex(guard.inspect(self.path)['token'], r'^[0-9a-f]{64}$')


def copy_schema(src, dst, *, drop_table=None, edit=None):
    """The real schema copied object by object, optionally without one table (and its triggers)
    or with one CREATE statement edited; tables first so triggers can attach."""
    with sqlite3.connect(src) as a, sqlite3.connect(dst) as b:
        rows = a.execute("SELECT type, tbl_name, sql FROM sqlite_schema WHERE sql IS NOT NULL "
                         "ORDER BY CASE type WHEN 'table' THEN 0 WHEN 'index' THEN 1 ELSE 2 END").fetchall()
        for kind, table, sql in rows:
            if table == drop_table:
                continue
            b.execute(edit(sql) if edit else sql)


class BrokenSchemaTests(TestCase):
    """inspect reports, never crashes; apply refuses; nothing is written."""

    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.real = self.dir / 'real.sqlite'
        LiveAnalysisLedger(self.real)

    def check(self, path, code):
        before = file_sha(path)
        report = guard.inspect(path)
        self.assertEqual((report['schema'], report['tables'], report['token']), (code, None, None))
        with self.assertRaisesRegex(ValueError, f'^{code}$'):
            guard.apply(path, expected_token='0' * 64, release=None)
        self.assertEqual(file_sha(path), before)

    def test_missing_table(self):
        path = self.dir / 'missing_table.sqlite'
        copy_schema(self.real, path, drop_table='verified_analysis_results')
        self.check(path, 'CORE_GUARD_SCHEMA_REQUIRED')

    def test_missing_key_column(self):
        path = self.dir / 'missing_column.sqlite'
        copy_schema(self.real, path, edit=lambda sql: sql.replace(
            'scope TEXT NOT NULL,\n                payload', 'payload').replace('PRIMARY KEY(league,fixture_id,scope)',
                                                                           'PRIMARY KEY(league,fixture_id)'))
        self.check(path, 'CORE_GUARD_PRIMARY_KEY_CHANGED')

    def test_missing_existing_triggers(self):
        path = self.dir / 'no_triggers.sqlite'
        copy_schema(self.real, path, edit=lambda sql: 'SELECT 1' if sql.startswith('CREATE TRIGGER') else sql)
        self.check(path, 'CORE_GUARD_SCHEMA_REQUIRED')

    def test_unknown_storage_class_is_refused_by_code(self):
        class FakeDb:
            def execute(self, sql):
                return iter([(object(),)])
        with self.assertRaisesRegex(TypeError, '^CORE_GUARD_UNKNOWN_STORAGE_CLASS$'):
            guard.row_digests(FakeDb())

    def test_known_codes_cover_every_refusal(self):
        import re
        source = (ROOT / 'hybrid_engine' / 'core_table_guard.py').read_text(encoding='utf-8')
        raised = set(re.findall(r"raise (?:ValueError|TypeError)\('(CORE_GUARD_[A-Z_]+)'\)", source))
        self.assertTrue(raised)
        self.assertEqual(raised, set(guard.KNOWN_CODES))


class NotWiredTests(TestCase):
    def test_only_the_operator_command_imports_the_guard(self):
        # The guard is applied only through /cekirdek_koruma uygula (typed confirmation).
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
        self.assertEqual(users, ['hybrid_engine/core_guard_command.py'])

    def test_apply_is_called_only_in_the_confirmed_branch(self):
        tree = ast.parse((ROOT / 'hybrid_engine' / 'core_guard_command.py').read_text(encoding='utf-8'))
        calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                 and n.func.attr == 'apply' and getattr(n.func.value, 'id', None) == 'core_table_guard']
        self.assertEqual(len(calls), 1)
        run = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == '_run')
        self.assertIn(calls[0], list(ast.walk(run)))

    def test_pinned_ledger_file_does_not_define_the_guard(self):
        source = (ROOT / 'live_analysis_ledger.py').read_text(encoding='utf-8')
        self.assertFalse(any(name in source for name in guard.GUARD_TRIGGERS))
