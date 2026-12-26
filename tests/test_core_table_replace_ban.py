"""Regression guard: the immutable archive tables are never written with REPLACE semantics.

live_analysis_snapshots, live_analysis_commit_receipts and verified_analysis_results are
protected by BEFORE UPDATE / BEFORE DELETE triggers. SQLite's REPLACE conflict resolution
deletes the conflicting row without firing delete triggers unless PRAGMA
recursive_triggers is ON (it is OFF by default), so INSERT OR REPLACE would silently
overwrite a sealed forecast, receipt or verified result (demonstrated below on a scratch
copy of the real schema). No module does this today; this test keeps it that way.

Static scan of every Python string in the repository (AST, including f-strings and
string concatenation) and of every *.sql file. Forbidden on a protected table, or on a
table name that is not a literal identifier (cannot be proven safe): INSERT OR REPLACE,
REPLACE INTO, UPDATE OR REPLACE, and INSERT ... ON CONFLICT ... DO UPDATE.
Any string that contains a REPLACE/DO UPDATE keyword fragment ("OR REPLACE",
"REPLACE INTO", "DO UPDATE") without a complete statement naming a literal, unprotected
table is also refused, so a statement split across variables cannot pass unseen.
Plain INSERT and REPLACE on a literal unprotected table stay allowed.

INSERT OR IGNORE and INSERT ... ON CONFLICT ... DO NOTHING are allowed on other tables but
refused on a protected table (or a non-literal one): since the core guard's BEFORE INSERT
triggers (hybrid_engine/core_table_guard.py) are live, they no longer skip an existing key
silently, they abort with IMMUTABLE_* (shown below). A writer relying on them would fail at
run time; the scan says so first. The guard test that demonstrates exactly this is the one
allowed place (GUARD_DEMONSTRATIONS). No keyword-fragment rule for these two forms: unlike
REPLACE they cannot overwrite a sealed row, so prose mentioning them is not refused.
Test-only: no schema, archive or production code is changed.

A REPLACE/UPSERT statement whose text has any non-literal part is refused as well, even
inside VALUES(...): interpolated text can close the statement and add another (e.g.
through executescript(); sqlite3's execute() itself rejects a second statement). Values
must be bound as parameters (literal SQL with ? placeholders, values passed separately).

What this cannot see (stated, not claimed safe): SQL whose keywords never appear in a
string literal or *.sql file, e.g. text decoded from bytes, read from data files at run
time, or assembled character by character. Only database-side guards (recursive_triggers
or BEFORE INSERT triggers on the core tables, a separate decision) would cover those.
This file is excluded from the repository scan because its docstrings, the scanner's form
labels and its own test cases contain the forbidden words; ScanScopeTests checks that every
such occurrence in this file lies inside exactly those places.
"""
import ast
import re
import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from live_analysis_ledger import LiveAnalysisLedger

ROOT = Path(__file__).resolve().parents[1]
PROTECTED = frozenset({'live_analysis_snapshots', 'live_analysis_commit_receipts', 'verified_analysis_results'})
SKIP_DIRS = {'.git', '__pycache__', '.venv', 'venv', 'node_modules', '.mypy_cache', '.pytest_cache'}
DYNAMIC = '\x00'                                   # stands for any non-literal part of a string expression
IDENTIFIER = re.compile(r'["`\[]?([A-Za-z_][A-Za-z0-9_]*)["`\]]?$')
REPLACE_FORMS = re.compile(r'\b(INSERT\s+OR\s+REPLACE\s+INTO|REPLACE\s+INTO|UPDATE\s+OR\s+REPLACE)\s+(\S*)', re.I)
FRAGMENT = re.compile(r'\bOR\s+REPLACE\b|\bREPLACE\s+INTO\b|\bDO\s+UPDATE\b', re.I)
IGNORE_FORMS = re.compile(r'\b(INSERT\s+OR\s+IGNORE\s+INTO)\s+(\S*)', re.I)
UPSERT_NOTHING = re.compile(r'\bINSERT\s+(?:OR\s+\w+\s+)?INTO\s+(\S*?)[\s(][^;]*?\bON\s+CONFLICT\b[^;]*?\bDO\s+NOTHING\b',
                            re.I | re.S)
UPSERT_UPDATE = re.compile(r'\bINSERT\s+(?:OR\s+\w+\s+)?INTO\s+(\S*?)[\s(][^;]*?\bON\s+CONFLICT\b[^;]*?\bDO\s+UPDATE\b',
                           re.I | re.S)


def _text(node):
    """Best-effort text of a string expression; non-literal parts become DYNAMIC."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return ''.join(v.value if isinstance(v, ast.Constant) else DYNAMIC for v in node.values)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = _text(node.left), _text(node.right)
        if left is None and right is None:
            return None
        return (left if left is not None else DYNAMIC) + (right if right is not None else DYNAMIC)
    return None


def _target(token):
    token = token.strip().rstrip('(').split('(')[0]
    if DYNAMIC in token or '{' in token or not token:
        return None                                  # not provably a literal table name
    match = IDENTIFIER.match(token)
    return match.group(1).lower() if match else None


def _scan_text(text, lineno, found):
    spans = []
    for match in REPLACE_FORMS.finditer(text):
        spans.append(match.span())
        found.add((lineno, ' '.join(match.group(1).upper().split()), _target(match.group(2))))
    for match in UPSERT_UPDATE.finditer(text):
        spans.append(match.span())
        found.add((lineno, 'ON CONFLICT DO UPDATE', _target(match.group(1))))
    # Skip-on-conflict forms: reported (protected or non-literal targets become violations),
    # but they are not REPLACE spans, so they neither trigger nor clear the rules below.
    for match in IGNORE_FORMS.finditer(text):
        found.add((lineno, 'INSERT OR IGNORE INTO', _target(match.group(2))))
    for match in UPSERT_NOTHING.finditer(text):
        found.add((lineno, 'ON CONFLICT DO NOTHING', _target(match.group(1))))
    # Any non-literal part of a REPLACE/UPSERT statement's text is refused, wherever it is:
    # interpolated text (even inside VALUES(...)) can close the statement and add another
    # (e.g. through executescript()). Values must be bound as parameters: the SQL text
    # stays literal with ? placeholders and the values are passed separately.
    if spans and DYNAMIC in text:
        found.add((lineno, 'DYNAMIC_SQL_IN_REPLACE_STATEMENT', None))
    # Each keyword fragment must lie inside a complete statement of its own; another
    # complete (safe) statement elsewhere in the same text never clears it.
    for fragment in FRAGMENT.finditer(text):
        start, end = fragment.span()
        if not any(a <= start and end <= b for a, b in spans):
            found.add((lineno, 'UNRESOLVED_SQL_FRAGMENT', None))


def statements(source):
    """(lineno, form, target-or-None) for every REPLACE-style write found in Python ``source``.

    Only outermost string expressions are scanned: the parts of a concatenation or
    f-string are judged together as one statement, not again one by one (a safe
    literal concatenation would otherwise be refused piecewise). A statement split
    across separate variables is still refused by the fragment rule.
    """
    found = set()
    tree = ast.parse(source)
    inner = set()
    for node in ast.walk(tree):
        if _text(node) is not None and isinstance(node, (ast.BinOp, ast.JoinedStr)):
            for child in ast.walk(node):
                if child is not node:
                    inner.add(id(child))
    for node in ast.walk(tree):
        if id(node) in inner:
            continue
        text = _text(node)
        if text:
            _scan_text(text, node.lineno, found)
    return sorted(found, key=lambda s: (s[0], s[1], s[2] or ''))


def sql_statements(text):
    found = set()
    for lineno, line_text in enumerate(text.split(';'), 1):
        _scan_text(line_text, lineno, found)
    return sorted(found, key=lambda s: (s[0], s[1], s[2] or ''))


def violations(source, *, sql=False):
    return [(line, form, target or 'DYNAMIC_TABLE_NAME') for line, form, target in
            (sql_statements(source) if sql else statements(source)) if target is None or target in PROTECTED]


def python_files(root=ROOT, pattern='*.py'):
    for path in sorted(root.rglob(pattern)):
        if SKIP_DIRS.isdisjoint(path.relative_to(root).parts) and path.resolve() != Path(__file__).resolve():
            yield path


# The one place a skip-on-conflict form on a core table is expected: the guard test proving it aborts.
GUARD_DEMONSTRATIONS = {('tests/test_core_table_guard.py',
                         'test_existing_key_is_refused_whatever_the_plain_or_ignore_clause')}
SKIP_FORMS = {'INSERT OR IGNORE INTO', 'ON CONFLICT DO NOTHING'}


def _demonstration_lines(relative, source):
    tree = ast.parse(source)
    return [range(n.lineno, n.end_lineno + 1) for n in ast.walk(tree)
            if isinstance(n, ast.FunctionDef) and (relative, n.name) in GUARD_DEMONSTRATIONS]


def repository_violations(relative, source):
    """violations() for one repository file, minus skip-on-conflict forms on a literal core table
    inside the single guard demonstration function. REPLACE/UPSERT stays forbidden there too."""
    allowed = _demonstration_lines(relative, source)
    return [v for v in violations(source)
            if not (v[1] in SKIP_FORMS and v[2] != 'DYNAMIC_TABLE_NAME' and any(v[0] in r for r in allowed))]


class RepositoryScanTests(TestCase):
    def test_no_module_writes_a_protected_table_with_replace(self):
        found = []
        for path in python_files():
            try:
                source = path.read_text(encoding='utf-8')
            except UnicodeDecodeError:
                continue
            relative = str(path.relative_to(ROOT))
            found.extend((relative, *v) for v in repository_violations(relative, source))
        for path in python_files(pattern='*.sql'):
            found.extend((str(path.relative_to(ROOT)), *v) for v in violations(path.read_text(encoding='utf-8'), sql=True))
        self.assertEqual(found, [], 'REPLACE-style write on an immutable archive table (or a non-literal table name)')

    def test_the_scan_really_reads_the_repository(self):
        # Not vacuous: the known REPLACE writes on other tables are parsed and allowed.
        seen = {}
        for path in python_files():
            for _line, form, target in statements(path.read_text(encoding='utf-8')):
                seen.setdefault(str(path.relative_to(ROOT)), set()).add((form, target))
        self.assertIn(('INSERT OR REPLACE INTO', 'state'), seen.get('hybrid_engine/snapshot_input_batches.py', set()))
        self.assertIn(('INSERT OR REPLACE INTO', 'jobs'), seen.get('dynamic_scheduler.py', set()))
        self.assertTrue({('INSERT OR REPLACE INTO', 'observations'), ('INSERT OR REPLACE INTO', 'checkpoints')}
                        <= seen.get('hybrid_engine/runtime_stage_state.py', set()))
        # Skip-on-conflict writes on other tables are parsed and allowed too.
        self.assertIn(('INSERT OR IGNORE INTO', 'delivery_events'), seen.get('telegram_delivery.py', set()))
        self.assertIn(('INSERT OR IGNORE INTO', 'predictions'), seen.get('prediction_ledger.py', set()))
        self.assertIn(('ON CONFLICT DO NOTHING', 'live_analysis_snapshots'), seen.get('tests/test_core_table_guard.py', set()))

    def test_the_guard_demonstration_allowance_is_exactly_one_function(self):
        path = ROOT / 'tests/test_core_table_guard.py'
        source = path.read_text(encoding='utf-8')
        self.assertEqual(len(_demonstration_lines('tests/test_core_table_guard.py', source)), 1)
        # The same statement anywhere else in that file is a violation.
        relative = 'tests/test_core_table_guard.py'
        self.assertEqual(repository_violations(relative, source), [])
        moved = source + '\n\ndef elsewhere(db):\n    db.execute("INSERT OR IGNORE INTO live_analysis_snapshots VALUES(?)")\n'
        self.assertEqual([v[1:] for v in repository_violations(relative, moved)],
                         [('INSERT OR IGNORE INTO', 'live_analysis_snapshots')])
        # Inside the demonstration function: REPLACE and a non-literal table stay forbidden.
        inside = ('def test_existing_key_is_refused_whatever_the_plain_or_ignore_clause(db, t):\n'
                  '    db.execute("REPLACE INTO live_analysis_snapshots VALUES(?)")\n'
                  '    db.execute(f"INSERT OR IGNORE INTO {t} VALUES(?)")\n'
                  '    db.execute("INSERT OR IGNORE INTO live_analysis_snapshots VALUES(?)")\n')
        self.assertEqual(sorted(v[1:] for v in repository_violations(relative, inside)),
                         [('INSERT OR IGNORE INTO', 'DYNAMIC_TABLE_NAME'), ('REPLACE INTO', 'live_analysis_snapshots')])
        # The allowance is bound to that file: the same function name elsewhere earns nothing.
        self.assertEqual(len(repository_violations('other.py', inside)), 3)


class ScannerTests(TestCase):
    def test_forbidden_forms_are_caught(self):
        cases = {
            'insert_or_replace': 'db.execute("INSERT OR REPLACE INTO verified_analysis_results VALUES(?,?,?,?,?)")',
            'replace_into': "db.execute('REPLACE INTO live_analysis_snapshots VALUES(?,?,?,?,?,?)')",
            'update_or_replace': "db.execute('UPDATE OR REPLACE live_analysis_commit_receipts SET completed_utc=1')",
            'upsert_update': ('db.execute("""INSERT INTO verified_analysis_results(league,fixture_id,scope,payload,sha256)\n'
                              'VALUES(?,?,?,?,?) ON CONFLICT(league,fixture_id,scope) DO UPDATE SET payload=excluded.payload""")'),
            'lower_case_multiline': 'db.execute("insert   or\\n  replace into   verified_analysis_results values(1)")',
            'quoted_name': '''db.execute('INSERT OR REPLACE INTO "live_analysis_snapshots" VALUES(1)')''',
            'f_string_table': 'db.execute(f"INSERT OR REPLACE INTO {table} VALUES(?)")',
            'concatenated_table': 'db.execute("INSERT OR REPLACE INTO " + table + " VALUES(?)")',
            'format_table': 'db.execute("REPLACE INTO {} VALUES(?)".format(table))',
            'split_across_variables': 'head = "INSERT OR REPLACE"\ndb.execute(head + tail)',
            'split_keyword_only': 'verb = "OR REPLACE"\nsql = "INSERT " + verb',
            'split_upsert': 'clause = " ON CONFLICT(league,fixture_id,scope) DO UPDATE SET payload=?"',
            'fragment_beside_safe_statement': 'sql = ("INSERT OR REPLACE INTO jobs VALUES(?,?); " "OR REPLACE")',
            'upsert_fragment_beside_safe_statement': 'sql = "INSERT OR REPLACE INTO jobs VALUES(?); DO UPDATE SET x=1"',
            'dynamic_suffix_after_safe_statement': 'sql = "INSERT OR REPLACE INTO jobs VALUES(?)" + suffix',
            'dynamic_suffix_f_string': 'sql = f"INSERT OR REPLACE INTO jobs VALUES(?){suffix}"',
            'dynamic_prefix_before_safe_statement': 'sql = prefix + "INSERT OR REPLACE INTO jobs VALUES(?)"',
            'dynamic_after_closed_values': 'sql = f"REPLACE INTO jobs VALUES({marks}) {tail}"',
            'dynamic_inside_values_f_string': 'sql = f"INSERT OR REPLACE INTO jobs VALUES({placeholders})"',
            'dynamic_inside_values_concatenated': 'sql = "INSERT OR REPLACE INTO jobs VALUES(" + marks + ")"',
            'values_injection_via_executescript': ('db.executescript("INSERT OR REPLACE INTO jobs VALUES(" + suffix)'),
            'insert_or_ignore_core': 'db.execute("INSERT OR IGNORE INTO live_analysis_commit_receipts VALUES(?,?,?,?,?)")',
            'do_nothing_core': ('db.execute("INSERT INTO live_analysis_snapshots VALUES(?,?,?,?,?,?) '
                                'ON CONFLICT(league,fixture_id,model_digest) DO NOTHING")'),
            'do_nothing_core_no_target': ('db.execute("INSERT INTO verified_analysis_results VALUES(?,?,?,?,?) '
                                          'ON CONFLICT DO NOTHING")'),
            'insert_or_ignore_quoted_core': "db.execute('INSERT OR IGNORE INTO \"verified_analysis_results\" VALUES(?)')",
            'insert_or_ignore_dynamic_table': 'db.execute(f"INSERT OR IGNORE INTO {table} VALUES(?)")',
        }
        for name, source in cases.items():
            with self.subTest(name):
                self.assertTrue(violations(source), source)

    def test_allowed_forms_pass(self):
        cases = {
            'plain_insert': 'db.execute("INSERT INTO verified_analysis_results VALUES(?,?,?,?,?)")',
            'insert_or_ignore_other_table': 'db.execute("INSERT OR IGNORE INTO delivery_events VALUES(?,?,?)")',
            'do_nothing_other_table': 'db.execute("INSERT INTO stages VALUES(?,?) ON CONFLICT(name) DO NOTHING")',
            'ignore_prose': '"""Duplicates are ignored; on conflict we do nothing to the archive."""',
            'replace_other_table': 'db.execute("INSERT OR REPLACE INTO jobs VALUES (?,?)")',
            'two_safe_statements': 'sql = "INSERT OR REPLACE INTO jobs VALUES(?); REPLACE INTO state VALUES(?)"',
            'safe_literal_concatenation': 'sql = "INSERT OR REPLACE " + "INTO jobs VALUES(?)"',
            'bound_parameters': 'db.execute("INSERT OR REPLACE INTO jobs VALUES(?,?)", (key, value))',
            'bound_parameters_many': 'db.executemany("REPLACE INTO state VALUES(?,?)", rows)',
            'plain_insert_with_dynamic_tail': 'sql = "INSERT INTO jobs VALUES(?)" + suffix',
            'replace_function': 'db.execute("SELECT replace(payload, \'a\', \'b\') FROM verified_analysis_results")',
            'docstring_prose': '"""We never replace rows in the archive."""',
        }
        for name, source in cases.items():
            with self.subTest(name):
                self.assertEqual(violations(source), [], source)


class SqliteBehaviourTests(TestCase):
    """Why the ban exists: documented on a scratch copy of the real schema, never production."""

    # table, trigger message, original row, replacement row (same primary key), sealed column
    TABLES = (
        ('verified_analysis_results', 'IMMUTABLE_VERIFIED_RESULT',
         ('EUROLEAGUE', 'f', 'REGULATION_ONLY', '{}', 's1'), ('EUROLEAGUE', 'f', 'REGULATION_ONLY', '{}', 's2'), 'sha256'),
        ('live_analysis_snapshots', 'IMMUTABLE_LIVE_SNAPSHOT',
         ('NBA', 'f', 'm', 1, '{}', 's1'), ('NBA', 'f', 'm', 1, '{}', 's2'), 'sha256'),
        ('live_analysis_commit_receipts', 'IMMUTABLE_COMMIT_RECEIPT',
         ('NBA', 'f', 'm', 's1', 2), ('NBA', 'f', 'm', 's2', 2), 'snapshot_sha256'),
    )

    def test_replace_bypasses_each_tables_delete_trigger_unless_recursive_triggers_is_on(self):
        for table, message, original, replacement, column in self.TABLES:
            with self.subTest(table=table), TemporaryDirectory() as tmp:
                path = Path(tmp) / 'scratch.sqlite'
                LiveAnalysisLedger(path)                 # real tables and immutability triggers
                db = sqlite3.connect(path)
                marks = ','.join('?' * len(original))
                try:
                    db.execute(f'INSERT INTO {table} VALUES({marks})', original)
                    db.commit()
                    for statement in (f"UPDATE {table} SET {column}='x'", f'DELETE FROM {table}'):
                        with self.assertRaisesRegex(sqlite3.DatabaseError, message):
                            db.execute(statement)
                    db.rollback()
                    db.execute('PRAGMA recursive_triggers=ON')
                    with self.assertRaisesRegex(sqlite3.DatabaseError, message):
                        db.execute(f'INSERT OR REPLACE INTO {table} VALUES({marks})', replacement)
                    db.rollback()
                    self.assertEqual(db.execute(f'SELECT * FROM {table}').fetchall(), [original])
                    db.execute('PRAGMA recursive_triggers=OFF')     # SQLite default
                    before = db.total_changes
                    db.execute(f'INSERT OR REPLACE INTO {table} VALUES({marks})', replacement)
                    self.assertEqual(db.execute(f'SELECT * FROM {table}').fetchall(), [replacement])
                    self.assertGreater(db.total_changes, before)
                    db.rollback()
                finally:
                    db.close()



class CoreGuardBehaviourTests(TestCase):
    """Option (b): with hybrid_engine.core_table_guard applied, REPLACE semantics cannot overwrite a row,
    even with SQLite's default recursive_triggers=OFF. Scratch copies of the real schema only."""

    def test_every_overwrite_form_is_refused_and_the_row_survives(self):
        from hybrid_engine import core_table_guard
        for table, message, original, replacement, column in SqliteBehaviourTests.TABLES:
            with self.subTest(table=table), TemporaryDirectory() as tmp:
                path = Path(tmp) / 'scratch.sqlite'
                LiveAnalysisLedger(path)
                db = sqlite3.connect(path)
                marks = ','.join('?' * len(original))
                key = ','.join(core_table_guard.TABLE_KEYS[table])
                try:
                    db.execute(f'INSERT INTO {table} VALUES({marks})', original)
                    db.commit()
                    core_table_guard.apply(path, release=None,
                                           expected_token=core_table_guard.inspect(path)['token'])
                    db.execute('PRAGMA recursive_triggers=OFF')     # SQLite default; the guard must not need it
                    statements = (
                        (f'INSERT OR REPLACE INTO {table} VALUES({marks})', replacement),
                        (f'REPLACE INTO {table} VALUES({marks})', replacement),
                        (f'INSERT OR REPLACE INTO {table} VALUES({marks}),({marks})', replacement + replacement),
                        (f'INSERT OR REPLACE INTO {table} SELECT * FROM {table}', ()),
                        (f'INSERT INTO {table} VALUES({marks}) ON CONFLICT({key}) DO UPDATE SET {column}=excluded.{column}',
                         replacement),
                        (f"UPDATE OR REPLACE {table} SET {column}='x'", ()),
                    )
                    for sql, params in statements:
                        before = db.total_changes
                        with self.assertRaisesRegex(sqlite3.IntegrityError, f'^{message}$', msg=sql):
                            db.execute(sql, params)
                        db.rollback()
                        self.assertEqual(db.total_changes, before, sql)
                        self.assertEqual(db.execute(f'SELECT * FROM {table}').fetchall(), [original], sql)
                finally:
                    db.close()

    def test_sqlite_version_under_test_is_recorded(self):
        # CI also runs this file inside the image built from the production Dockerfile
        # (Dockerfile.test over python:3.11-slim), so the guard is exercised on the SQLite library
        # a deploy of the same commit would ship. The version is emitted as a warning so it shows
        # in the CI log's warnings summary (pytest -q hides print). It is recorded, not pinned:
        # the running production process is a separate, read-only check.
        import warnings
        self.assertRegex(sqlite3.sqlite_version, r'^3\.\d+\.\d+$')
        warnings.warn(f'core guard tested on SQLite {sqlite3.sqlite_version}', UserWarning)


class ScanScopeTests(TestCase):
    def test_forbidden_sql_in_this_file_lives_only_in_its_test_cases(self):
        source = Path(__file__).read_text(encoding='utf-8')
        tree = ast.parse(source)
        places = ('_scan_text', 'RepositoryScanTests', 'ScannerTests', 'SqliteBehaviourTests', 'CoreGuardBehaviourTests')
        allowed = [range(n.lineno, n.end_lineno + 1) for n in tree.body
                   if isinstance(n, (ast.ClassDef, ast.FunctionDef)) and n.name in places]
        allowed.append(range(tree.body[0].lineno, tree.body[0].end_lineno + 1))   # module docstring
        outside = [v for v in violations(source) if not any(v[0] in r for r in allowed)]
        self.assertEqual(outside, [])
        self.assertTrue(violations(source))          # the exclusion is real: this file does contain them
