"""Explicit transfer of the already observed, pinned isolated evidence.

Neither an offline report nor a folder mtime is live evidence by itself.
Every imported row must match today's immutable snapshot and every native
dependency's original raw SHA, measured from today's path.
"""
import hashlib
import json
from pathlib import Path
import stat
from core.team_identity import digest
from hybrid_engine.runtime_cursor_audit import semantic
from hybrid_engine.runtime_incremental_audit import verified_source
from hybrid_engine.data import local_path
from hybrid_engine import prediction_audit

SNAPSHOT_PIN="c00070458f1893d6050db944266d9b6a53c933027d79227944580ce46679fcc0"
AUDIT_PIN="332f018e5e7191984f68ea1acc8d58b8f49d4e3c72d5fec947de19e86a790124"
PRIOR_RELEASE="1fa3db424e367dbbe93ca48a8ad1e9016fa8f32e"
PRIOR=dict(cutoff_utc=1796715410,
    generation_sha256="d496ebb5ca39999769abb134476c48b313584fa469ccadc973a076fbcddeaab2",
    cohort_sha256="c076799ba56ecd186d7e88dd8cf027a3d93a3a8abe94ba30b08c2add7477c16f")

def load(path,limit):
    path=local_path(path)
    if not stat.S_ISREG(path.lstat().st_mode) or path.stat().st_size>limit:
        raise ValueError("CANARY_EVIDENCE_SIZE_OR_TYPE")
    return path.read_bytes()

def prior_witness(path):
    r=json.loads(load(path,1024*1024))
    c=r["cohort"]
    if (r.get("release_sha")!=PRIOR_RELEASE or r.get("historical_replay") is not False or
        r.get("production_changed") is not False or r.get("provider_queries")!=0 or
        r.get("status")!="CURRENT_STAGING_V3_CANARY_DEFERRED" or
        c.get("reference_parity") is not True or
        any(c.get(k)!=v for k,v in PRIOR.items())):
        raise ValueError("CANARY_PRIOR_REFERENCE_PIN")
    return dict(PRIOR)

class HistoricalRows:
    def __init__(self,root,report):
        manifest=load(root/"snapshot.json",16*1024**2)
        if hashlib.sha256(manifest).hexdigest()!=SNAPSHOT_PIN:raise ValueError("CANARY_HISTORICAL_MANIFEST_PIN")
        m=json.loads(manifest)
        r=json.loads(load(report,32*1024**2))
        if (semantic(r)!=AUDIT_PIN or r["database_sha256_after"]!=m["sqlite"]["sha256"] or
            not r["database_bytes_unchanged"] or r["sqlite_integrity"]!="ok" or
            r["performance_status"]!="READ_ONLY_NATIVE_VERIFIED" or len(r["rows"])!=155):
            raise ValueError("CANARY_HISTORICAL_AUDIT_PIN")
        self.pins=m["inputs"]["original_file_pins"];self.rows={}
        science=hashlib.sha256(Path(prediction_audit.__file__).read_bytes()).hexdigest()
        for row in r["rows"]:
            k=row["snapshot_sha256"];a=row["source_audit"]
            if (k in self.rows or row["findings"] or not verified_source(a,k) or
                a.get("audit_implementation_sha256")!=science or row["input_profile"]["snapshot_sha256"]!=k):
                raise ValueError("CANARY_HISTORICAL_ROW_PIN")
            self.rows[k]=row

    def expected(self,name):
        return self.pins.get("live-nba/assets/"+name)

    def row(self,snapshot):
        return self.rows.get(digest(snapshot))
