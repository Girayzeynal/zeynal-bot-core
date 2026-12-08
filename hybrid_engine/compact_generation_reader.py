"""Inference-only sealed snapshot; no cohort/audit/raw-asset tables or imports.

HMAC-SHA256 authenticates the manifest using a separately provisioned key.
This is symmetric authentication, not a public-key signature. Native audit
is verified on UserLAnd; the destination verifies the attested result.
"""
from contextlib import closing
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import time

FORMAT = "NBA_V3_INFERENCE_ONLY_V1"
MAX_BYTES = 5 * 1024**2
MAX_MANIFEST = 100 * 1024
MAX_MODEL = 3 * 1024**2
MAX_FIXTURE = 16 * 1024
MAX_CALIBRATION = 512 * 1024
MAX_FIXTURES = 155
MAX_AGE = 21600
AUDIT_COUNT = 155
PIN_COUNT = 4399
TABLES = ("model_artifacts", "fixture_inputs", "calibration_state")
SCIENCE = ("nba_dynamic.py","adaptive_models.py","data.py","availability.py",
           "boxes.py","distributions.py","intervals.py","time_policy.py",
           "compact_v3_adapter.py")
HEX = re.compile(r"[0-9a-f]{64}")

def encode(value):
    return json.dumps(value,sort_keys=True,separators=(",",":"),allow_nan=False).encode()

def sha(raw):
    return hashlib.sha256(raw).hexdigest()

def digest(value):
    return sha(encode(value))

def hexpin(value):
    return isinstance(value,str) and HEX.fullmatch(value) is not None

def portable(value):
    if isinstance(value,str):
        if value.startswith(("/", "file://")) or "/home/userland/" in value:
            raise ValueError("INFERENCE_ABSOLUTE_PATH")
    elif isinstance(value,dict):
        for k,v in value.items(): portable(k); portable(v)
    elif isinstance(value,(list,tuple)):
        for v in value: portable(v)

def stamp(path,limit):
    s=path.lstat()
    if path.resolve()!=path or not stat.S_ISREG(s.st_mode) or not 0<s.st_size<limit:
        raise ValueError("INFERENCE_FILE_SCOPE_OR_SIZE")
    return s.st_dev,s.st_ino,s.st_size,s.st_mtime_ns,s.st_ctime_ns

def file_sha(path):
    h=hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda:f.read(128*1024),b""):h.update(chunk)
    return h.hexdigest()

def science_pins():
    root=Path(__file__).resolve().parent
    return {n:file_sha(root/n) for n in SCIENCE}

def read_key(path):
    path=Path(path).absolute()
    s=path.lstat()
    if (path.resolve()!=path or not stat.S_ISREG(s.st_mode)
        or s.st_size!=32 or s.st_mode & 0o077 or s.st_uid!=os.geteuid()):
        raise ValueError("INFERENCE_PRIVATE_KEY_PERMISSIONS_OR_SIZE")
    with path.open("rb") as f:key=f.read(33)
    if len(key)!=32:raise ValueError("INFERENCE_KEY_SIZE")
    return key

def seal(payload,key):
    if type(key) is not bytes or len(key)!=32:raise ValueError("INFERENCE_KEY_SIZE")
    portable(payload)
    raw=encode(payload)
    return dict(payload=payload,sha256=sha(raw),hmac_sha256=hmac.new(key,raw,hashlib.sha256).hexdigest())

def verify_seal(wrapper,key):
    if type(key) is not bytes or len(key)!=32:raise ValueError("INFERENCE_KEY_SIZE")
    raw=encode(wrapper["payload"])
    if (not hexpin(wrapper.get("sha256")) or not hexpin(wrapper.get("hmac_sha256"))
        or not hmac.compare_digest(wrapper["sha256"],sha(raw))
        or not hmac.compare_digest(wrapper["hmac_sha256"],hmac.new(key,raw,hashlib.sha256).hexdigest())):
        raise ValueError("INFERENCE_MANIFEST_AUTHENTICATION")
    return wrapper["payload"]

def no_sidecars(path):
    for suffix in ("-wal","-shm","-journal"):
        p=Path(str(path)+suffix)
        if p.exists() or p.is_symlink():raise ValueError("INFERENCE_SQLITE_SIDECAR")

def decode(raw,pin,limit):
    if not isinstance(raw,bytes) or not 0<len(raw)<=limit or sha(raw)!=pin:
        raise ValueError("INFERENCE_ROW_PIN_OR_SIZE")
    value=json.loads(raw)
    if encode(value)!=raw:raise ValueError("INFERENCE_NONCANONICAL")
    portable(value)
    return value

class CompactGeneration:
    def __init__(self,directory,*,key):
        self.root=Path(directory).absolute()
        if (self.root.resolve()!=self.root or not self.root.is_dir()
            or (Path("/data") in (self.root,*self.root.parents)
                and Path("/data/v3-compact") not in (self.root,*self.root.parents))):
            raise ValueError("INFERENCE_SCOPE")
        self.path=self.root/"generation.sqlite";self.manifest_path=self.root/"manifest.json"
        self.identity=stamp(self.path,MAX_BYTES)
        self.manifest_identity=stamp(self.manifest_path,MAX_MANIFEST)
        if self.identity[2]+self.manifest_identity[2]>=MAX_BYTES:
            raise ValueError("INFERENCE_5_MIB_LIMIT")
        no_sidecars(self.path)
        with self.manifest_path.open("rb") as f:wrapper=json.loads(f.read(MAX_MANIFEST))
        self.manifest=verify_seal(wrapper,key);self.manifest_sha256=wrapper["sha256"]
        m=self.manifest;portable(m)
        if (m.get("format")!=FORMAT or m.get("league")!="NBA"
            or m.get("science_pins")!=science_pins() or m.get("provider_queries")!=0
            or m.get("publication_enabled") is not False
            or m.get("native_source_verified_on_compiler") is not True
            or m.get("audit_count")!=AUDIT_COUNT or m.get("native_pin_count")!=PIN_COUNT
            or m.get("source_cohort_parity") is not True
            or not all(hexpin(m.get(k)) for k in ("cohort_sha256","audit_sha256","source_pins_sha256",
                "source_ledger_sha256","model_sha256","file_sha256","fixtures_sha256","calibration_sha256",
                "calibration_labels_sha256","historical_snapshot_sha256","historical_audit_sha256"))
            or type(m.get("cutoff_utc")) is not int or type(m.get("created_at_utc")) is not int
            or not 0<m["cutoff_utc"]<=m["created_at_utc"]<=int(time.time())
            or m.get("file_bytes")!=self.identity[2] or file_sha(self.path)!=m["file_sha256"]):
            raise ValueError("INFERENCE_MANIFEST_CONTRACT")
        self.db=sqlite3.connect(self.path.as_uri()+"?mode=ro",uri=True,timeout=2)
        try:
            for pragma in ("query_only=ON","trusted_schema=OFF","cache_size=-2048","mmap_size=0","temp_store=FILE"):
                self.db.execute("PRAGMA "+pragma)
            if (self.db.execute("PRAGMA cache_size").fetchone()[0]!=-2048
                or self.db.execute("PRAGMA mmap_size").fetchone()[0]!=0):
                raise ValueError("INFERENCE_MEMORY_PRAGMAS")
            self.db.execute("BEGIN")
            if self.db.execute("PRAGMA integrity_check").fetchall()!=[("ok",)]:
                raise ValueError("INFERENCE_SQLITE_INTEGRITY")
            schema=set(self.db.execute("SELECT type,name FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'"))
            if schema!={("table",t) for t in TABLES}:raise ValueError("INFERENCE_SCHEMA")
            for t in TABLES:
                cols=self.db.execute(f"PRAGMA table_info({t})").fetchall()
                if [(c[1],c[2],c[5]) for c in cols]!=[("k","TEXT",1),("body","BLOB",0),("sha256","TEXT",0)]:
                    raise ValueError("INFERENCE_SCHEMA_COLUMNS")
            if any(self.db.execute(f"SELECT count(*) FROM {t}").fetchone()[0]!=1
                   for t in ("model_artifacts","calibration_state")):
                raise ValueError("INFERENCE_SINGLE_RECORD")
            model=self.model();p=model["payload"]
            if (digest(p)!=model["sha256"] or model["sha256"]!=m["model_sha256"]
                or p["cutoff_utc"]!=m["cutoff_utc"] or p["season"]!=m["season"]
                or p["league"]!="NBA" or p["production_enabled"] is not False
                or p["calibration_status"]!="NOT_CALIBRATED"
                or not 0<p["cutoff_utc"]<=p["prepared_at_utc"]<=m["created_at_utc"]):
                raise ValueError("INFERENCE_MODEL_PIN")
            del model,p
            cal=self.calibration()
            if (digest(cal)!=m["calibration_sha256"] or cal!=dict(status="NOT_CALIBRATED",
                    parameters=None,publication_enabled=False)):
                raise ValueError("INFERENCE_CALIBRATION_STATE")
            pins=[]
            for k,v in self.fixtures():
                t=v["target"]
                if (k!=t["fixture_id"] or t["league"]!="NBA" or t["season"]!=m["season"]
                    or not hexpin(v.get("original_snapshot_sha256"))
                    or v.get("fixture_evidence")!="FROZEN_NATIVE_PREMATCH_NOT_CURRENT_STATUS"
                    or not 0<v["original_generated_at_utc"]<t["fixture_start_utc"]):
                    raise ValueError("INFERENCE_FIXTURE_BINDING")
                pins.append([k,digest(v)])
                if len(pins)>MAX_FIXTURES:raise ValueError("INFERENCE_FIXTURE_LIMIT")
            if not pins or len(pins)!=m.get("fixture_count") or digest(pins)!=m["fixtures_sha256"]:
                raise ValueError("INFERENCE_FIXTURE_PIN")
            self.check_stable()
        except BaseException:
            self.db.close();raise

    def check_stable(self):
        no_sidecars(self.path)
        if stamp(self.path,MAX_BYTES)!=self.identity or stamp(self.manifest_path,MAX_MANIFEST)!=self.manifest_identity:
            raise ValueError("INFERENCE_GENERATION_CHANGED")

    def _get(self,table,key,limit):
        self.check_stable()
        row=self.db.execute(f"SELECT CASE WHEN length(body)<=? THEN body END,sha256 FROM {table} WHERE k=?",
                            (limit,key)).fetchone()
        if row is None:raise ValueError("INFERENCE_RECORD_MISSING")
        return decode(*row,limit)

    def model(self):return self._get("model_artifacts","NBA",MAX_MODEL)
    def fixture(self,key):return self._get("fixture_inputs",key,MAX_FIXTURE)
    def calibration(self):return self._get("calibration_state","state",MAX_CALIBRATION)
    def fixtures(self):
        for k,raw,pin in self.db.execute("SELECT k,CASE WHEN length(body)<=? THEN body END,sha256 FROM fixture_inputs ORDER BY k",(MAX_FIXTURE,)):
            yield k,decode(raw,pin,MAX_FIXTURE)
    def close(self):self.db.close()
    def __enter__(self):return self
    def __exit__(self,*args):self.close()
