"""Faz 1.0 read-only field probe: synthetic ledgers only, never production.

Covers the classification, privacy of the public output, write-freedom (Python audit hook plus
before/after directory listings, read-only directory), the exact workflow command against a local
HTTP server, hot or locked journals, the read deadline, WAL reporting and data_version changes.
"""
import ast
import hashlib
import http.server
import importlib.util
import json
import os
import re
import shlex
import sqlite3
import stat
import subprocess
import sys
import threading
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/fly_phase10_field_probe.py"
WORKFLOW = ROOT / ".github/workflows/fly-readonly-archive-audit.yml"
SECRET_TEAM, SECRET_FIXTURE, SECRET_VALUE = "SecretTeamAlpha", "fixture-SECRET-1", 123.456

spec = importlib.util.spec_from_file_location("phase10_probe", SCRIPT)
probe_module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(probe_module)


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def snapshot(fixture, *, simulation=True, model="a" * 64):
    sim = dict(home_regulation_win_probability=0.45, away_regulation_win_probability=0.5,
               regulation_tie_probability=0.05,
               total_quantiles=dict(p05=200.0, p25=212.0, p50=SECRET_VALUE + 100, p75=230.0, p95=245.0))
    return dict(league="NBA", fixture_id=fixture, model_digest=model, model_version="FAZ13_TEST",
                prediction_generated_at_utc=1000, fixture_start_utc=5000, created_at_utc=1000,
                home=dict(official_name=SECRET_TEAM, provider_id="77"), away=dict(official_name="B", provider_id="78"),
                prediction=dict(home=SECRET_VALUE, away=100.0, total=SECRET_VALUE + 100, margin=SECRET_VALUE - 100,
                                simulation=sim if simulation else None))


def build_ledger(path):
    """Real schema (LiveAnalysisLedger) with deliberately mixed completeness."""
    from live_analysis_ledger import LiveAnalysisLedger
    LiveAnalysisLedger(path)
    with closing(sqlite3.connect(path)) as db, db:
        rows = [snapshot(SECRET_FIXTURE), snapshot("fx-2"), snapshot("fx-3"), snapshot("fx-legacy", simulation=False)]
        for p in rows:
            db.execute("INSERT INTO live_analysis_snapshots VALUES(?,?,?,?,?,?)",
                       ("NBA", p["fixture_id"], p["model_digest"], 1000, json.dumps(p), digest(p)))
        for p in rows[:3]:                                 # fx-legacy has no receipt
            db.execute("INSERT INTO live_analysis_commit_receipts VALUES(?,?,?,?,?)",
                       ("NBA", p["fixture_id"], p["model_digest"], digest(p), 1001))
        for fixture in (SECRET_FIXTURE, "fx-2", "fx-orphan"):  # fx-orphan has no snapshot
            r = dict(record_type="VERIFIED_FINAL_RESULT", league="NBA", fixture_id=fixture, scope="REGULATION_ONLY",
                     actual=[101, 99], final_with_ot=[110, 108])
            db.execute("INSERT INTO verified_analysis_results VALUES(?,?,?,?,?)",
                       ("NBA", fixture, "REGULATION_ONLY", json.dumps(r), digest(r)))
    return path


def listing(*folders):
    out = {}
    for folder in folders:
        for item in sorted(Path(folder).rglob("*")):
            info = item.lstat()
            out[str(item)] = (info.st_size, info.st_mtime_ns)
    return out


class ClassificationTests(TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.path = build_ledger(Path(self.tmp.name) / "ledger.sqlite")

    def tearDown(self):
        self.tmp.cleanup()

    def test_checklist_on_a_mixed_ledger(self):
        report = probe_module.probe(str(self.path))
        self.assertEqual(report["status"], "PROBE_FINISHED")
        check = report["checklist"]
        expect = {
            "regulation_probabilities": "PARTIAL", "regulation_probabilities_sum_to_one": "PARTIAL",
            "total_quantiles_p05_p95": "PARTIAL", "total_quantiles_p10_p90": "MISSING",
            "margin_quantiles": "MISSING", "point_projection": "AVAILABLE", "prediction_clock": "AVAILABLE",
            "fixture_start_clock": "AVAILABLE", "model_digest": "AVAILABLE", "commit_receipt": "PARTIAL",
            "receipt_clock_order": "PARTIAL", "result_actual_regulation": "AVAILABLE",
            "result_final_with_ot": "AVAILABLE", "result_scope_regulation_only": "AVAILABLE",
            "result_matches_snapshot": "PARTIAL"}
        self.assertEqual({k: v["status"] for k, v in check.items()}, expect)
        self.assertEqual((check["total_quantiles_p10_p90"]["expected"], check["total_quantiles_p10_p90"]["as_expected"]),
                         ("MISSING", True))
        self.assertEqual(check["regulation_probabilities"]["present"], 3)
        self.assertEqual(check["commit_receipt"]["rows"], 4)
        self.assertEqual(report["identity"], dict(receipts_without_snapshot=0, snapshots_without_receipt="1-2"))
        self.assertEqual(report["records_per_model_digest"], {"a" * 12: 4})
        self.assertEqual(report["result_scopes"], {"REGULATION_ONLY": 3})
        self.assertEqual(report["row_counts"]["live_analysis_commit_receipts"], 3)
        self.assertEqual(report["decode_errors"], dict(snapshot_json=0, snapshot_hash=0, result_json=0, result_hash=0))
        self.assertEqual(report["journal_mode"], "delete")
        self.assertEqual(report["no_file_written_claim"], "DELETE_JOURNAL_MODE_READ_ONLY_CONNECTION_WRITES_NO_FILE")
        self.assertLessEqual(report["read_seconds"], report["read_deadline_seconds"])
        self.assertTrue(report["read_deadline_scope"].startswith("SQLITE_READ_TRANSACTION_ONLY"))
        self.assertIn("HTTPS_FETCH", report["read_deadline_scope"])
        self.assertEqual(set(report["change_indicators"]["primary"]["side_files_changed"]),
                         {"-journal", "-wal", "-shm"})
        self.assertFalse(report["change_indicators"]["primary"]["data_version_changed"])

    def test_empty_tables_are_missing_not_available(self):
        from live_analysis_ledger import LiveAnalysisLedger
        empty = Path(self.tmp.name) / "empty.sqlite"
        LiveAnalysisLedger(empty)
        statuses = {k: v["status"] for k, v in probe_module.probe(str(empty))["checklist"].items()}
        self.assertEqual(set(statuses.values()), {"MISSING"})

    def test_small_counts_are_published_as_a_range(self):
        self.assertEqual([probe_module.published(n) for n in (0, 1, 2, 3, 40)], [0, "1-2", "1-2", 3, 40])

    def test_public_output_holds_no_names_identifiers_values_or_paths(self):
        with mock.patch.dict(os.environ, {"PREDICTION_LEDGER_DB": str(self.path)}), \
                mock.patch("sys.stdout") as out:
            probe_module.main()
        text = "".join(call.args[0] for call in out.write.call_args_list)
        self.assertEqual(text.count("\n"), 1)
        self.assertTrue(text.startswith("PHASE10_PROBE_JSON:"))
        for secret in (SECRET_TEAM, SECRET_FIXTURE, "fx-2", "fx-orphan", '"77"', str(SECRET_VALUE),
                       str(self.path), self.tmp.name, "a" * 13):
            self.assertNotIn(secret, text)


class WriteFreedomTests(TestCase):
    HOOK = r'''
import sys, os, json
blocked = []
def hook(event, args):
    if event == "open":
        mode, flags = args[1], args[2]
        writes = (isinstance(mode, str) and any(c in mode for c in "wax+")) or \
                 (isinstance(flags, int) and flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_TRUNC))
        if writes:
            blocked.append(str(args[0]))
            raise PermissionError("WRITE_OPEN_BLOCKED_IN_TEST")
    if event == "sqlite3.connect":
        print("SQLITE_CONNECT:" + json.dumps(str(args[0])), file=sys.stderr)
sys.addaudithook(hook)
import runpy
runpy.run_path(sys.argv[1], run_name="__main__")
print("BLOCKED_WRITES:" + json.dumps(blocked), file=sys.stderr)
'''

    def test_no_write_open_and_nothing_changes_on_disk_in_a_read_only_folder(self):
        with TemporaryDirectory() as tmp:
            folder = Path(tmp) / "data"
            folder.mkdir()
            path = build_ledger(folder / "ledger.sqlite")
            work = Path(tmp) / "work"
            work.mkdir()
            os.chmod(path, 0o444)
            os.chmod(folder, 0o555)
            before = listing(folder, work)
            try:
                run = subprocess.run([sys.executable, "-B", "-c", self.HOOK, str(SCRIPT)], cwd=work, capture_output=True,
                                     text=True, timeout=60,
                                     env=dict(PATH=os.environ.get("PATH", ""), PREDICTION_LEDGER_DB=str(path)))
            finally:
                os.chmod(folder, 0o755)
            self.assertEqual(run.returncode, 0, run.stderr[-2000:])
            self.assertIn("BLOCKED_WRITES:[]", run.stderr)
            connects = re.findall(r"SQLITE_CONNECT:(.*)", run.stderr)
            self.assertEqual(len(connects), 1)
            self.assertIn("mode=ro", connects[0])
            self.assertNotIn("immutable", connects[0])
            report = json.loads(run.stdout.split("PHASE10_PROBE_JSON:", 1)[1])
            self.assertEqual(report["status"], "PROBE_FINISHED")
            self.assertEqual(listing(folder, work), before)

    def test_only_read_statements_are_executed(self):
        tree = ast.parse(SCRIPT.read_text(encoding="utf-8"))
        statements = []
        for node in ast.walk(tree):
            name = getattr(node.func, "attr", getattr(node.func, "id", None)) if isinstance(node, ast.Call) else None
            if name == "execute" and node.args and isinstance(node.args[0], ast.Name) and node.args[0].id == "sql":
                continue                                    # inside fetch(sql); its callers are checked below
            if name in ("execute", "fetch") and node.args:
                arg = node.args[0]
                if isinstance(arg, ast.Constant):
                    statements.append(arg.value)
                elif isinstance(arg, ast.JoinedStr):
                    statements.append("".join(v.value for v in arg.values if isinstance(v, ast.Constant)))
                else:
                    statements.append("<dynamic>")
        allowed = ("SELECT ", "PRAGMA query_only=ON", "PRAGMA journal_mode", "PRAGMA data_version",
                   "PRAGMA table_info(", "BEGIN", "ROLLBACK")
        self.assertTrue(statements)
        for sql in statements:
            self.assertTrue(sql.startswith(allowed), sql)
        imported = {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
        self.assertEqual(imported, {"hashlib", "json", "math", "os", "sqlite3", "stat", "sys", "time"})
        self.assertNotIn("ImportFrom", {type(n).__name__ for n in ast.walk(tree)})
        source = SCRIPT.read_text(encoding="utf-8")
        self.assertNotIn("immutable=1", source.split('"""', 2)[2])     # only the docstring may mention it


class StopTests(TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.path = build_ledger(Path(self.tmp.name) / "ledger.sqlite")

    def tearDown(self):
        self.tmp.cleanup()

    def assert_stopped(self, report, reason):
        self.assertEqual((report["status"], report["stop_reason"]), ("STOPPED", reason))
        self.assertNotIn("checklist", report)

    def test_hot_journal_stops_without_partial_results(self):
        Path(str(self.path) + "-journal").write_bytes(b"\x00" * 512)
        self.assert_stopped(probe_module.probe(str(self.path)), "HOT_JOURNAL_OR_LOCKED")

    def test_a_writer_holding_the_lock_stops_the_probe_without_retry(self):
        with closing(sqlite3.connect(self.path, isolation_level=None)) as writer:
            writer.execute("BEGIN EXCLUSIVE")
            report = probe_module.probe(str(self.path))
            writer.execute("ROLLBACK")
        self.assert_stopped(report, "HOT_JOURNAL_OR_LOCKED")

    def test_deadline_stops_and_releases_the_lock(self):
        self.assert_stopped(probe_module.probe(str(self.path), deadline_seconds=0.0), "READ_DEADLINE_EXCEEDED")
        with closing(sqlite3.connect(self.path, timeout=0.1, isolation_level=None)) as writer:
            writer.execute("BEGIN EXCLUSIVE")                  # the probe left no lock behind
            writer.execute("ROLLBACK")

    def test_budget_and_missing_ledger(self):
        with mock.patch.object(probe_module, "MAX_ROWS", 2):
            self.assert_stopped(probe_module.probe(str(self.path)), "PROBE_ROW_OR_BYTE_BUDGET_EXCEEDED")
        self.assert_stopped(probe_module.probe(str(Path(self.tmp.name) / "none.sqlite")), "LEDGER_NOT_FOUND")

    def test_internal_errors_print_only_the_error_type(self):
        with mock.patch.object(probe_module, "probe", side_effect=RuntimeError("/data/secret/path")), \
                mock.patch("sys.stdout") as out:
            probe_module.main()
        text = "".join(call.args[0] for call in out.write.call_args_list)
        self.assertIn('"stop_reason":"PROBE_INTERNAL_ERROR"', text)
        self.assertNotIn("/data/secret", text)


class JournalAndChangeTests(TestCase):
    def test_wal_mode_is_reported_and_no_write_free_claim_is_made(self):
        with TemporaryDirectory() as tmp:
            path = build_ledger(Path(tmp) / "ledger.sqlite")
            with closing(sqlite3.connect(path)) as db:
                db.execute("PRAGMA journal_mode=WAL")
            report = probe_module.probe(str(path))
        self.assertEqual(report["journal_mode"], "wal")
        self.assertTrue(report["no_file_written_claim"].startswith("NOT_CLAIMED_IN_WAL_MODE"))

    def test_a_commit_by_another_connection_during_the_probe_is_flagged(self):
        with TemporaryDirectory() as tmp:
            path = build_ledger(Path(tmp) / "ledger.sqlite")
            real_connect = sqlite3.connect

            class Conn:
                def __init__(self, inner):
                    self.inner = inner

                def __getattr__(self, name):
                    return getattr(self.inner, name)

                def execute(self, sql, *args):
                    if sql == "BEGIN":                         # another process commits right before the read
                        with closing(real_connect(path)) as other, other:
                            p = snapshot("fx-late")
                            other.execute("INSERT INTO live_analysis_snapshots VALUES(?,?,?,?,?,?)",
                                          ("NBA", "fx-late", "a" * 64, 1000, json.dumps(p), digest(p)))
                    return self.inner.execute(sql, *args)
            with mock.patch.object(probe_module.sqlite3, "connect", lambda *a, **k: Conn(real_connect(*a, **k))):
                report = probe_module.probe(str(path))
        primary = report["change_indicators"]["primary"]
        self.assertTrue(primary["data_version_changed"])
        self.assertTrue(primary["main_bytes_or_mtime_changed"])


class WorkflowCommandTests(TestCase):
    def remote_command(self, url, sha):
        text = WORKFLOW.read_text(encoding="utf-8")
        block = text.split('if [ "$AUDIT_MODE" = phase10_field_probe ]; then', 1)[1].split("\n          fi", 1)[0]
        line = next(l.strip() for l in block.splitlines() if l.strip().startswith("REMOTE_COMMAND="))
        out = subprocess.run(["bash", "-c", line + '\nprintf "%s" "$REMOTE_COMMAND"'], capture_output=True, text=True,
                             env=dict(PATH=os.environ.get("PATH", ""), REMOTE_URL=url, SCRIPT_SHA256=sha), check=True)
        return line, out.stdout

    def test_phase10_branch_writes_nothing_and_fits_the_exec_limit(self):
        line, command = self.remote_command("https://raw.githubusercontent.com/x/y/" + "a" * 40 + "/s.py", "b" * 64)
        self.assertLessEqual(len(command), 2048)
        for forbidden in (" -o ", "/tmp", "chmod", "curl", "> ", "tee"):
            self.assertNotIn(forbidden, command)
        self.assertIn("python3 -B -c", command)
        self.assertIn("hashlib.sha256(s).hexdigest()==a[2] or sys.exit(97)", command)

    def serve(self, body):
        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass
        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_address[1]}/probe.py"

    def run_remote(self, url, sha, ledger, cwd):
        _, command = self.remote_command(url, sha)
        argv = shlex.split(command)
        self.assertEqual(argv[:2], ["sh", "-lc"])
        env = dict(PATH=os.environ.get("PATH", ""), PREDICTION_LEDGER_DB=str(ledger), HOME=str(cwd), no_proxy="*")
        return subprocess.run(argv, cwd=cwd, capture_output=True, text=True, timeout=60, env=env)

    def test_exact_command_runs_the_probe_from_memory(self):
        body = SCRIPT.read_bytes()
        url = self.serve(body)
        with TemporaryDirectory() as tmp:
            ledger = build_ledger(Path(tmp) / "data" / "ledger.sqlite") if (Path(tmp) / "data").mkdir() is None else None
            work = Path(tmp) / "work"
            work.mkdir()
            before = listing(Path(tmp))
            run = self.run_remote(url, hashlib.sha256(body).hexdigest(), ledger, work)
            self.assertEqual(listing(Path(tmp)), before)
        self.assertIn("AUDIT_REMOTE_EXIT_CODE=0", run.stdout, run.stderr[-1500:])
        lines = [l for l in run.stdout.splitlines() if l.startswith("PHASE10_PROBE_JSON:")]
        self.assertEqual(len(lines), 1)
        self.assertEqual(json.loads(lines[0].split(":", 1)[1])["status"], "PROBE_FINISHED")

    def test_wrong_hash_never_executes_the_probe(self):
        url = self.serve(SCRIPT.read_bytes())
        with TemporaryDirectory() as tmp:
            run = self.run_remote(url, "0" * 64, Path(tmp) / "ledger.sqlite", Path(tmp))
        self.assertIn("AUDIT_REMOTE_EXIT_CODE=97", run.stdout)
        self.assertNotIn("PHASE10_PROBE_JSON", run.stdout)

class RecordingConnection:
    """Wraps a real connection, records SQL and can run actions around chosen statements."""

    def __init__(self, inner, log, before=None, after=None):
        self.inner, self.log, self.before, self.after = inner, log, before or {}, after or {}

    def __getattr__(self, name):
        return getattr(self.inner, name)

    def execute(self, sql, *args):
        self.log.append(sql)
        for key, action in self.before.items():
            if sql.startswith(key):
                action()
        result = self.inner.execute(sql, *args)
        for key, action in self.after.items():
            if sql.startswith(key):
                action()
        return result


class ExactBehaviourTests(TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.path = build_ledger(Path(self.tmp.name) / "ledger.sqlite")
        self.real_connect = sqlite3.connect
        self.log = []

    def tearDown(self):
        self.tmp.cleanup()

    def run_probe(self, before=None, after=None, **kwargs):
        def connect(*a, **k):
            return RecordingConnection(self.real_connect(*a, **k), self.log, before, after)
        with mock.patch.object(probe_module.sqlite3, "connect", connect):
            return probe_module.probe(str(self.path), **kwargs)

    def late_commit(self):
        with closing(self.real_connect(self.path, timeout=0.2)) as other, other:
            p = snapshot("fx-after-read")
            other.execute("INSERT INTO live_analysis_snapshots VALUES(?,?,?,?,?,?)",
                          ("NBA", "fx-after-read", "a" * 64, 1000, json.dumps(p), digest(p)))

    def test_query_only_is_the_first_statement(self):
        self.run_probe()
        self.assertEqual(self.log[0], "PRAGMA query_only=ON")
        self.assertEqual(self.log[1:3], ["PRAGMA journal_mode", "PRAGMA data_version"])
        self.assertEqual(self.log.count("BEGIN"), 1)

    def test_a_commit_right_after_the_read_is_seen_because_the_transaction_was_closed(self):
        report = self.run_probe(after={"ROLLBACK": self.late_commit})
        self.assertEqual(report["status"], "PROBE_FINISHED")
        self.assertTrue(report["change_indicators"]["primary"]["data_version_changed"])

    def test_in_transaction_deadline_stops_before_the_payload_tables(self):
        import time
        report = self.run_probe(after={"BEGIN": lambda: time.sleep(0.05)}, deadline_seconds=0.02)
        self.assertEqual(report["stop_reason"], "READ_DEADLINE_EXCEEDED")
        self.assertFalse([sql for sql in self.log if "FROM live_analysis_snapshots" in sql and "payload" in sql])

    def test_explicit_checks_stop_the_read_even_without_the_sqlite_progress_handler(self):
        import time
        real = RecordingConnection.__getattr__

        def no_progress_handler(self, name):
            if name == "set_progress_handler":
                return lambda *args: None
            return real(self, name)
        with mock.patch.object(RecordingConnection, "__getattr__", no_progress_handler):
            report = self.run_probe(after={"BEGIN": lambda: time.sleep(0.05)}, deadline_seconds=0.02)
        self.assertEqual(report["stop_reason"], "READ_DEADLINE_EXCEEDED")
        self.assertFalse([sql for sql in self.log if "FROM live_analysis_snapshots" in sql and "payload" in sql])

    def test_post_read_deadline_rejects_a_slow_read_even_if_inner_checks_never_fire(self):
        import time
        with mock.patch.object(probe_module, "past", lambda deadline: False):
            report = self.run_probe(before={"SELECT league,fixture_id,scope": lambda: time.sleep(0.05)},
                                    deadline_seconds=0.02)
        self.assertEqual((report["status"], report["stop_reason"]), ("STOPPED", "READ_DEADLINE_EXCEEDED"))
        self.assertNotIn("checklist", report)


class DefectDetectionTests(TestCase):
    def test_unordered_quantiles_bad_probability_sum_and_wrong_receipt_hash_are_counted(self):
        with TemporaryDirectory() as tmp:
            from live_analysis_ledger import LiveAnalysisLedger
            path = Path(tmp) / "ledger.sqlite"
            LiveAnalysisLedger(path)
            good, unordered, bad_sum = snapshot("g"), snapshot("u"), snapshot("b")
            unordered["prediction"]["simulation"]["total_quantiles"]["p25"] = 300.0
            bad_sum["prediction"]["simulation"]["regulation_tie_probability"] = 0.2
            with closing(sqlite3.connect(path)) as db, db:
                for p in (good, unordered, bad_sum):
                    db.execute("INSERT INTO live_analysis_snapshots VALUES(?,?,?,?,?,?)",
                               ("NBA", p["fixture_id"], p["model_digest"], 1000, json.dumps(p), digest(p)))
                    receipt_sha = digest(p) if p is not bad_sum else "f" * 64
                    db.execute("INSERT INTO live_analysis_commit_receipts VALUES(?,?,?,?,?)",
                               ("NBA", p["fixture_id"], p["model_digest"], receipt_sha, 1001))
            check = probe_module.probe(str(path))["checklist"]
        self.assertEqual(check["total_quantiles_p05_p95"]["status"], "PARTIAL")
        self.assertEqual(check["regulation_probabilities"]["status"], "AVAILABLE")
        self.assertEqual(check["regulation_probabilities_sum_to_one"]["status"], "PARTIAL")
        self.assertEqual(check["commit_receipt"]["status"], "PARTIAL")
        self.assertEqual(check["commit_receipt"]["present"], "1-2")
