import hashlib
import hmac
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "fly_readonly_archive_audit.py"
MANIFEST_REL = Path("v3-compact/incoming/zeynal-fly-shadow.KdK85L/package/manifest.json")


class FlyReadonlyArchiveAuditTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "data"
        self.root.mkdir()
        self.script = Path(self.tmp.name) / "audit.py"
        source = SCRIPT.read_text(encoding="utf-8")
        source = source.replace("root=Path('/data')", f"root=Path({str(self.root)!r})", 1)
        self.script.write_text(source, encoding="utf-8")
        self.run_key = f"{time.time_ns()}-{len(os.listdir('/tmp'))}"

    def write_manifest(self, entries):
        path = self.root / MANIFEST_REL
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"files": entries}), encoding="utf-8")
        return path

    def write_manifest_document(self, document):
        path = self.root / MANIFEST_REL
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(document), encoding="utf-8")
        return path

    def add_reference(self, rel, data):
        target = self.root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        return {"path": rel, "bytes": len(data),
                "sha256": hashlib.sha256(data).hexdigest()}

    def run_audit(self):
        return subprocess.run(
            [sys.executable, str(self.script), self.run_key],
            text=True, capture_output=True, check=False, timeout=20,
        )

    def test_valid_manifest_and_sqlite_pass(self):
        ref = self.add_reference("payload.bin", b"verified payload")
        self.write_manifest([ref])
        db = self.root / "ledger.sqlite"
        conn = sqlite3.connect(db)
        conn.execute("CREATE TABLE live_analysis_snapshots (id INTEGER PRIMARY KEY)")
        conn.execute("CREATE TABLE live_analysis_commit_receipts (id INTEGER PRIMARY KEY)")
        conn.execute("CREATE TABLE verified_analysis_results (id INTEGER PRIMARY KEY)")
        conn.commit()
        conn.close()

        result = self.run_audit()
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = next(line for line in result.stdout.splitlines()
                       if line.startswith("AUDIT_RESULT_JSON:"))
        summary = json.loads(payload.split(":", 1)[1])
        self.assertTrue(summary["sqlite_audit_complete"])
        self.assertTrue(summary["all_production_sqlite_files_unchanged"])
        self.assertTrue(summary["v3_manifest_references_verified"])

    def test_v3_manifest_schema_mismatch_is_reported_not_raised(self):
        pin = "0" * 64
        science_names = (
            "adaptive_models.py", "availability.py", "boxes.py",
            "compact_v3_adapter.py", "data.py", "distributions.py",
            "intervals.py", "nba_dynamic.py", "time_policy.py",
        )
        payload = {
            "audit_count": 0, "audit_sha256": pin,
            "calibration_labels_sha256": pin, "calibration_sha256": pin,
            "cohort_count": 0, "cohort_sha256": pin, "created_at_utc": 1,
            "cutoff_utc": 1, "file_bytes": 1, "file_sha256": pin,
            "fixture_count": 0, "fixtures_sha256": pin, "format": "V3",
            "historical_audit_sha256": pin, "historical_snapshot_sha256": pin,
            "league": "NBA", "model_sha256": pin, "native_pin_count": 0,
            "native_source_verified_on_compiler": False, "provider_queries": 0,
            "publication_enabled": False,
            "science_pins": {name: pin for name in science_names},
            "season": "2026/27", "source_cohort_parity": False,
            "source_ledger_sha256": pin, "source_pins_sha256": pin,
            "source_scope": "test",
        }
        payload.pop("source_scope")
        self.write_manifest_document({
            "hmac_sha256": pin, "payload": payload, "sha256": pin,
        })

        result = self.run_audit()
        self.assertEqual(result.returncode, 2, result.stderr)
        line = next(
            line for line in result.stdout.splitlines()
            if line.startswith("AUDIT_RESULT_JSON:")
        )
        summary = json.loads(line.split(":", 1)[1])
        self.assertEqual(summary["status"], "NOT_VERIFIED_SCHEMA_MISMATCH")
        self.assertFalse(summary["v3_manifest_references_verified"])
        self.assertFalse(summary["sqlite_audit_complete"])
        self.assertEqual(
            summary["v3_manifest"]["reason"],
            "INFERENCE_PAYLOAD_KEYS_MISMATCH",
        )
        self.assertNotIn("RuntimeError", result.stderr)
        report = Path(f"/tmp/zeynal-readonly-audit-report-{self.run_key}.json")
        self.addCleanup(lambda: report.unlink(missing_ok=True))
        self.assertTrue(report.is_file())
        self.assertEqual(
            json.loads(report.read_text(encoding="utf-8"))["status"],
            "NOT_VERIFIED_SCHEMA_MISMATCH",
        )

    def write_inference_package(self):
        package = self.root / MANIFEST_REL.parent
        package.mkdir(parents=True, exist_ok=True)
        db_path = package / "generation.sqlite"
        conn = sqlite3.connect(db_path)
        for table in ("model_artifacts", "fixture_inputs", "calibration_state"):
            conn.execute(
                f"CREATE TABLE {table}(k TEXT PRIMARY KEY, body BLOB NOT NULL, sha256 TEXT NOT NULL) WITHOUT ROWID"
            )
            body = b"{}"
            conn.execute(f"INSERT INTO {table} VALUES(?,?,?)",
                         ("one", body, hashlib.sha256(body).hexdigest()))
        conn.commit()
        conn.close()
        pin = "a" * 64
        science_names = (
            "nba_dynamic.py", "adaptive_models.py", "data.py", "availability.py",
            "boxes.py", "distributions.py", "intervals.py", "time_policy.py",
            "compact_v3_adapter.py",
        )
        now = int(time.time())
        payload = {
            "format": "NBA_V3_INFERENCE_ONLY_V1", "league": "NBA",
            "season": "2026/2027", "cutoff_utc": now - 1, "created_at_utc": now,
            "science_pins": {name: pin for name in science_names},
            "native_source_verified_on_compiler": True, "provider_queries": 0,
            "publication_enabled": False, "audit_count": 155, "native_pin_count": 4399,
            "audit_sha256": pin, "source_pins_sha256": pin,
            "calibration_labels_sha256": pin, "cohort_sha256": pin, "cohort_count": 100,
            "source_cohort_parity": True, "source_ledger_sha256": pin,
            "model_sha256": pin, "historical_snapshot_sha256": pin,
            "historical_audit_sha256": pin, "source_scope": "COMPILER_VERIFIED_COMPONENT_GENERATIONS",
            "file_sha256": hashlib.sha256(db_path.read_bytes()).hexdigest(),
            "file_bytes": db_path.stat().st_size, "fixture_count": 1,
            "fixtures_sha256": pin, "calibration_sha256": pin,
        }
        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"),
                               allow_nan=False).encode("utf-8")
        key = b"k" * 32
        wrapper = {
            "payload": payload,
            "sha256": hashlib.sha256(canonical).hexdigest(),
            "hmac_sha256": hmac.new(key, canonical, hashlib.sha256).hexdigest(),
        }
        manifest_path = package / "manifest.json"
        manifest_path.write_bytes(json.dumps(
            wrapper, sort_keys=True, separators=(",", ":"), allow_nan=False
        ).encode("utf-8"))
        key_path = package.parent / "key.upload"
        key_path.write_bytes(key)
        key_path.chmod(0o600)
        return manifest_path

    def test_v3_inference_manifest_matches_compiler_contract(self):
        self.write_inference_package()
        db = self.root / "ledger.sqlite"
        conn = sqlite3.connect(db)
        conn.execute("CREATE TABLE live_analysis_snapshots (id INTEGER PRIMARY KEY)")
        conn.execute("CREATE TABLE live_analysis_commit_receipts (id INTEGER PRIMARY KEY)")
        conn.execute("CREATE TABLE verified_analysis_results (id INTEGER PRIMARY KEY)")
        conn.commit()
        conn.close()

        result = self.run_audit()
        self.assertEqual(result.returncode, 0, result.stderr)
        line = next(line for line in result.stdout.splitlines()
                    if line.startswith("AUDIT_RESULT_JSON:"))
        summary = json.loads(line.split(":", 1)[1])
        self.assertTrue(summary["v3_manifest_references_verified"])
        report = Path(f"/tmp/zeynal-readonly-audit-report-{self.run_key}.json")
        self.addCleanup(lambda: report.unlink(missing_ok=True))
        full = json.loads(report.read_text(encoding="utf-8"))
        manifest = full["v3_manifest"]
        self.assertEqual(manifest["status"], "VERIFIED_V3_INFERENCE_MANIFEST")
        self.assertEqual(manifest["hmac_status"], "VERIFIED")
        self.assertEqual(manifest["reference_count"], 1)
        self.assertEqual(manifest["verified_references"][0]["path"],
                         str(MANIFEST_REL.parent / "generation.sqlite"))
        self.assertEqual(manifest["sqlite_integrity"], "ok")

    def test_v3_inference_manifest_rejects_generation_file_pin_mismatch(self):
        self.write_inference_package()
        db_path = self.root / MANIFEST_REL.parent / "generation.sqlite"
        with db_path.open("ab") as stream:
            stream.write(b"tamper")
        result = self.run_audit()
        self.assertEqual(result.returncode, 1)
        self.assertIn("V3_INFERENCE_SQLITE_SIZE_MISMATCH", result.stderr)

    def test_v3_inference_manifest_missing_field_reports_schema_mismatch(self):
        self.write_inference_package()
        path = self.root / MANIFEST_REL
        wrapper = json.loads(path.read_text(encoding="utf-8"))
        del wrapper["payload"]["source_scope"]
        path.write_text(json.dumps(wrapper), encoding="utf-8")
        result = self.run_audit()
        self.assertEqual(result.returncode, 2, result.stderr)
        line = next(line for line in result.stdout.splitlines()
                    if line.startswith("AUDIT_RESULT_JSON:"))
        summary = json.loads(line.split(":", 1)[1])
        self.assertEqual(summary["status"], "NOT_VERIFIED_SCHEMA_MISMATCH")
        self.assertFalse(summary["v3_manifest_references_verified"])
        self.assertEqual(summary["v3_manifest"]["reason"],
                         "INFERENCE_PAYLOAD_KEYS_MISMATCH")

    def test_corrupt_sqlite_fails_closed(self):
        ref = self.add_reference("payload.bin", b"ok")
        self.write_manifest([ref])
        (self.root / "broken.sqlite").write_bytes(b"not a sqlite database")

        result = self.run_audit()
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("file is not a database", result.stderr.lower())

    def test_oversize_sqlite_is_not_reported_as_complete(self):
        ref = self.add_reference("payload.bin", b"ok")
        self.write_manifest([ref])
        source = self.script.read_text(encoding="utf-8")
        source = source.replace(
            "if path.stat().st_size>1073741824:",
            "if path.stat().st_size>1:", 1,
        )
        self.script.write_text(source, encoding="utf-8")
        (self.root / "large.sqlite").write_bytes(b"xx")

        result = self.run_audit()
        self.assertEqual(result.returncode, 2, result.stderr)
        payload = next(line for line in result.stdout.splitlines()
                       if line.startswith("AUDIT_RESULT_JSON:"))
        summary = json.loads(payload.split(":", 1)[1])
        self.assertFalse(summary["sqlite_audit_complete"])
        self.assertFalse(summary["all_production_sqlite_files_unchanged"])
        self.assertGreater(summary["sqlite_audit_failures"], 0)

    def test_manifest_traversal_rejected(self):
        self.write_manifest([{
            "path": "../outside.bin", "bytes": 1,
            "sha256": hashlib.sha256(b"x").hexdigest(),
        }])
        result = self.run_audit()
        self.assertEqual(result.returncode, 1)
        self.assertIn("V3_MANIFEST_REFERENCE_PATH_TRAVERSAL", result.stderr)

    def test_manifest_symlink_rejected(self):
        outside = Path(self.tmp.name) / "outside.bin"
        outside.write_bytes(b"x")
        link = self.root / "linked.bin"
        link.symlink_to(outside)
        self.write_manifest([{
            "path": "linked.bin", "bytes": 1,
            "sha256": hashlib.sha256(b"x").hexdigest(),
        }])
        result = self.run_audit()
        self.assertEqual(result.returncode, 1)
        self.assertIn("V3_MANIFEST_REFERENCE_SYMLINK_REJECTED", result.stderr)

    def test_existing_run_report_is_preserved(self):
        ref = self.add_reference("payload.bin", b"ok")
        self.write_manifest([ref])
        report = Path(f"/tmp/zeynal-readonly-audit-report-{self.run_key}.json")
        report.write_text("preserve-me", encoding="utf-8")
        self.addCleanup(lambda: report.unlink(missing_ok=True))

        result = self.run_audit()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(report.read_text(encoding="utf-8"), "preserve-me")
        self.assertIn("AUDIT_REPORT_ALREADY_EXISTS_FOR_THIS_RUN_REFUSING_TO_OVERWRITE",
                      result.stderr)


if __name__ == "__main__":
    unittest.main()
