"""Portable sealed NBA V3 generation. Read-only, no raw archive access.

The external file SHA and manifest SHA must come from the trusted compiler
receipt (not from an untrusted uploaded DB). Native source science is attested
by the compiler; this reader verifies destination content, not native files.
"""
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import time

MAX_BYTES = 30 * 1024**2
MAX_ROW = 1024**2
FORMAT = "NBA_V3_COMPACT_GENERATION_V1"
AUDIT_COUNT = 155
PIN_COUNT = 4399
TABLES = ("cohort_rows", "audit_rows", "source_pins", "model_artifacts",
          "fixture_inputs", "calibration_state")
LIMITS = dict(cohort_rows=5000, audit_rows=AUDIT_COUNT, source_pins=PIN_COUNT,
              model_artifacts=1, fixture_inputs=155, calibration_state=156)
SCIENCE = ("nba_dynamic.py", "adaptive_models.py", "data.py", "availability.py",
           "boxes.py", "distributions.py", "intervals.py", "prediction_audit.py",
           "forecast_error_review.py", "shadow_learning.py", "runtime_live_audit.py",
           "runtime_live_cohort.py", "runtime_cohort_index.py",
           "runtime_audit_plan.py", "runtime_live_evidence.py",
           "adaptive_data.py", "time_policy.py", "issue90_research.py")
HEX = re.compile(r"[0-9a-f]{64}")

def encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()

def sha(raw):
    return hashlib.sha256(raw).hexdigest()

def digest(value):
    return sha(encode(value))

def hexpin(value):
    return isinstance(value, str) and HEX.fullmatch(value) is not None

def file_sha(path):
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(256 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()

def science_pins():
    root = Path(__file__).resolve().parent
    return {name: file_sha(root / name) for name in SCIENCE}

def portable(value):
    # Do not silently strip semantic fields or clocks. Any unexpected local
    # path fails export, rather than changing a scientific row's content hash.
    if isinstance(value, str):
        if value.startswith(("/", "file://")) or "/home/userland/" in value:
            raise ValueError("COMPACT_ABSOLUTE_PATH")
    elif isinstance(value, dict):
        for key, item in value.items():
            portable(key); portable(item)
    elif isinstance(value, (tuple, list)):
        for item in value:
            portable(item)

def stamp(path):
    s = path.lstat()
    if path.resolve() != path or not stat.S_ISREG(s.st_mode) or not 0 < s.st_size <= MAX_BYTES:
        raise ValueError("COMPACT_FILE_SCOPE_OR_SIZE")
    return (s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns)

def no_sidecars(path):
    for suffix in ("-wal", "-shm", "-journal"):
        p = Path(str(path) + suffix)
        if p.exists() or p.is_symlink():
            raise ValueError("COMPACT_SQLITE_SIDECAR")

def decode(raw, pin):
    if not isinstance(raw, bytes) or not 0 < len(raw) <= MAX_ROW or sha(raw) != pin:
        raise ValueError("COMPACT_ROW_PIN_OR_SIZE")
    value = json.loads(raw)
    if encode(value) != raw:
        raise ValueError("COMPACT_NONCANONICAL_ROW")
    portable(value)
    return value

def row_iter(db, table):
    if table not in TABLES and table != "generation_manifest":
        raise ValueError("COMPACT_TABLE")
    for key, raw, pin in db.execute(f"SELECT k, CASE WHEN length(body)<=? THEN body END, sha256 FROM {table} ORDER BY k", (MAX_ROW,)):
        if not isinstance(key, str) or not 0 < len(key) <= 256:
            raise ValueError("COMPACT_ROW_KEY")
        portable(key)
        yield key, decode(raw, pin), pin

def table_pin(db, table):
    h = hashlib.sha256(); count = 0
    for key, value, pin in row_iter(db, table):
        h.update(encode([key, pin]) + b"\n")
        count += 1
        if count > LIMITS[table]:
            raise ValueError("COMPACT_TABLE_LIMIT")
    return dict(count=count, sha256=h.hexdigest())

class CompactGeneration:
    def __init__(self, path, *, expected_file_sha256, expected_manifest_sha256):
        self.path = Path(path).absolute()
        if Path("/data") in self.path.parents and Path("/data/v3-compact") not in self.path.parents:
            raise ValueError("COMPACT_PRODUCTION_SCOPE")
        if not hexpin(expected_file_sha256) or not hexpin(expected_manifest_sha256):
            raise ValueError("COMPACT_TRUSTED_PINS_REQUIRED")
        self.identity = stamp(self.path)
        no_sidecars(self.path)
        if file_sha(self.path) != expected_file_sha256:
            raise ValueError("COMPACT_FILE_PIN")
        self.db = sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True, timeout=2)
        try:
            self.db.execute("PRAGMA query_only=ON")
            self.db.execute("PRAGMA trusted_schema=OFF")
            self.db.execute("PRAGMA cache_size=-2048")
            self.db.execute("PRAGMA mmap_size=0")
            self.db.execute("PRAGMA temp_store=FILE")
            if (self.db.execute("PRAGMA cache_size").fetchone()[0] != -2048 or
                self.db.execute("PRAGMA mmap_size").fetchone()[0] != 0):
                raise ValueError("COMPACT_MEMORY_PRAGMAS")
            self.db.execute("BEGIN")
            self._validate(expected_manifest_sha256)
            self.check_stable()
        except BaseException:
            self.db.close()
            raise

    def check_stable(self):
        no_sidecars(self.path)
        if stamp(self.path) != self.identity:
            raise ValueError("COMPACT_GENERATION_CHANGED")

    def _validate(self, trusted_manifest):
        if self.db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise ValueError("COMPACT_SQLITE_INTEGRITY")
        schema = self.db.execute("SELECT type,name FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'").fetchall()
        if set(schema) != {("table", t) for t in (*TABLES, "generation_manifest")}:
            raise ValueError("COMPACT_SCHEMA")
        for t in (*TABLES, "generation_manifest"):
            columns = self.db.execute(f"PRAGMA table_info({t})").fetchall()
            if [(c[1],c[2],c[5]) for c in columns] != [("k","TEXT",1),("body","BLOB",0),("sha256","TEXT",0)]:
                raise ValueError("COMPACT_SCHEMA_COLUMNS")
        entries = list(row_iter(self.db, "generation_manifest"))
        if len(entries) != 1 or entries[0][0] != "manifest" or entries[0][2] != trusted_manifest:
            raise ValueError("COMPACT_MANIFEST_PIN")
        self.manifest = m = entries[0][1]
        if (m.get("format") != FORMAT or m.get("science_pins") != science_pins()
            or m.get("native_source_verified_on_compiler") is not True
            or m.get("publication_enabled") is not False
            or m.get("provider_queries") != 0
            or m.get("audit_count") != AUDIT_COUNT or m.get("native_pin_count") != PIN_COUNT
            or type(m.get("cutoff_utc")) is not int or type(m.get("created_at_utc")) is not int
            or not 0 < m["cutoff_utc"] <= m["created_at_utc"] <= int(time.time())
            or not hexpin(m.get("cohort_sha256"))):
            raise ValueError("COMPACT_MANIFEST_CONTRACT")
        observed = {t: table_pin(self.db, t) for t in TABLES}
        if observed != m.get("tables"):
            raise ValueError("COMPACT_CONTENT_MANIFEST")
        if (observed["audit_rows"]["count"] != AUDIT_COUNT or
            observed["source_pins"]["count"] != PIN_COUNT or
            observed["model_artifacts"]["count"] != 1 or
            observed["cohort_rows"]["count"] == 0 or observed["fixture_inputs"]["count"] == 0):
            raise ValueError("COMPACT_CARDINALITY")
        # Stream the exact original ordered cohort hash without materializing it.
        h = hashlib.sha256(); h.update(b"[")
        for n, (key, value, _) in enumerate(row_iter(self.db, "cohort_rows")):
            if key != f"{n:08d}":
                raise ValueError("COMPACT_COHORT_ORDER")
            if n: h.update(b",")
            h.update(encode(value))
        h.update(b"]")
        if h.hexdigest() != m["cohort_sha256"]:
            raise ValueError("COMPACT_COHORT_PIN")
        pins = {}
        for key, v, _ in row_iter(self.db, "source_pins"):
            if (Path(key).name != key or not hexpin(v.get("raw_sha256")) or
                not hexpin(v.get("canonical_sha256")) or type(v.get("size")) is not int
                or not 0 < v["size"] <= 4*1024**2):
                raise ValueError("COMPACT_NATIVE_PIN")
            pins[key] = v["canonical_sha256"]
        used = set(); audits = {}
        for key, v, _ in row_iter(self.db, "audit_rows"):
            a = v["audit"]["source_audit"]
            if (key != v["audit"]["snapshot_sha256"] or not hexpin(key)
                or a.get("snapshot_sha256") != key or a.get("status") != "VERIFIED_WITH_LIMITATIONS"
                or a.get("frozen_history_features_reconstructed") is not True or a.get("replay_only") is not False
                or v["audit"]["findings"] or not v["audit"].get("calibration_inputs")
                or v["audit"]["input_profile"]["snapshot_sha256"] != key):
                raise ValueError("COMPACT_AUDIT_ROW")
            audits[key] = (v["audit"]["fixture_id"], v["audit"]["model_digest"])
            for name, pin in v["dependencies"]:
                if pins.get(name) != pin:
                    raise ValueError("COMPACT_DEPENDENCY_CLOSURE")
                used.add(name)
        if used != set(pins):
            raise ValueError("COMPACT_DEPENDENCY_CLOSURE")
        model = self._get("model_artifacts", "NBA")
        if (digest(model["payload"]) != model["sha256"] or model["sha256"] != m.get("model_sha256")
            or model["payload"].get("cutoff_utc") != m["cutoff_utc"]
            or model["payload"].get("production_enabled") is not False):
            raise ValueError("COMPACT_MODEL_PIN")
        state = self._get("calibration_state", "state")
        if state.get("publication_enabled") is not False or state.get("status") != "NOT_CALIBRATED":
            raise ValueError("COMPACT_CALIBRATION_PUBLICATION")
        labels = set()
        for k, v, _ in row_iter(self.db, "calibration_state"):
            if k == "state":
                continue
            pin = v["snapshot_sha256"]
            if (k != "label-"+pin or audits.get(pin) != (v["fixture_id"],v["model_digest"])
                or v.get("league") != "NBA" or pin in labels):
                raise ValueError("COMPACT_LABEL_AUDIT_BINDING")
            labels.add(pin)
        if labels != set(audits) or state.get("label_count") != len(labels):
            raise ValueError("COMPACT_LABEL_CLOSURE")
        for key, v, _ in row_iter(self.db, "fixture_inputs"):
            t = v["target"]; pin = v["original_snapshot_sha256"]
            if (key != t["fixture_id"] or pin not in audits or audits[pin][0] != key
                or t["league"] != "NBA" or t["season"] != m.get("season")
                or v.get("fixture_evidence") != "FROZEN_NATIVE_PREMATCH_NOT_CURRENT_STATUS"
                or not 0 < v["original_generated_at_utc"] < t["fixture_start_utc"]):
                raise ValueError("COMPACT_FIXTURE_AUDIT_BINDING")

    def _get(self, table, key):
        self.check_stable()
        if table not in TABLES:
            raise ValueError("COMPACT_TABLE")
        r = self.db.execute(f"SELECT CASE WHEN length(body)<=? THEN body END,sha256 FROM {table} WHERE k=?", (MAX_ROW,key)).fetchone()
        if r is None:
            raise ValueError("COMPACT_RECORD_NOT_FOUND")
        return decode(*r)

    def cohort(self):
        self.check_stable()
        for _, value, _ in row_iter(self.db, "cohort_rows"):
            yield value
        self.check_stable()

    def model(self):
        return self._get("model_artifacts", "NBA")

    def fixture(self, key):
        return self._get("fixture_inputs", key)

    def fixtures(self):
        self.check_stable()
        for key, value, _ in row_iter(self.db, "fixture_inputs"):
            yield key, value
        self.check_stable()

    def close(self):
        self.db.close()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()
