"""Synthetic structural tests: never native acceptance or production evidence."""
import os
import errno
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import time
from unittest import TestCase
from unittest.mock import patch

from hybrid_engine import nba_dynamic
from hybrid_engine.boxes import checked_stats
from hybrid_engine.compact_generation_reader import (
    CompactGeneration, AUDIT_COUNT, PIN_COUNT, FORMAT, MAX_BYTES,
    digest, file_sha, science_pins)
from hybrid_engine.compact_generation_export import write_snapshot, publish_verified, failure_details
from hybrid_engine.compact_v3_adapter import predict_compact, assert_parity

def synthetic():
    now=int(time.time());cohort=[]
    for i in range(36):
        start=now-(36-i)*7200-14400
        t=dict(league="NBA",season="2026/2027",fixture_id="synthetic-game-"+str(i),
               fixture_start_utc=start,home_team_id="A" if i%2 else "B",
               away_team_id="B" if i%2 else "A")
        h=checked_stats(dict(fgm2=30,fga2=56,fgm3=10,fga3=30,ftm=20,fta=24,
                             orb=10,drb=30,tov=12,fouls=20,points=110))
        a=checked_stats(dict(fgm2=28,fga2=55,fgm3=10,fga3=30,ftm=20,fta=24,
                             orb=10,drb=30,tov=12,fouls=20,points=106))
        qh=[27,28,28,27];qa=[26,27,27,26]
        box=dict(t,source=dict(observed_at_utc=start+3600,ingested_at_utc=start+3600),
                 regulation_eligible=True,teams=dict(home=h,away=a))
        row=dict(t,observed_at_utc=start+3600,ingested_at_utc=start+3600,
                 periods=dict(home=qh,away=qa),final_scores=[110,106],
                 source_catalog_sha256=digest(i),box=box,box_versions=[box])
        cohort.append([row])
    model=nba_dynamic.fit(cohort,cutoff_utc=now)
    target=dict(league="NBA",season="2026/2027",fixture_id="synthetic-target",
                fixture_start_utc=now+7200,home_team_id="A",away_team_id="B",
                provider_fixture_ids=["1"])
    pins=[("source-"+str(i)+".json",dict(raw_sha256=digest(["raw",i]),
             canonical_sha256=digest(["canonical",i]),size=128)) for i in range(PIN_COUNT)]
    audits=[];labels=[]
    for i in range(AUDIT_COUNT):
        sp=digest(["synthetic-snapshot",i])
        fid=target["fixture_id"] if i==0 else "synthetic-audit-"+str(i)
        audit=dict(snapshot_sha256=sp,fixture_id=fid,model_digest="synthetic-model",
                   findings=[],source_audit=dict(snapshot_sha256=sp,status="VERIFIED_WITH_LIMITATIONS",
                   frozen_history_features_reconstructed=True,replay_only=False),
                   input_profile=dict(snapshot_sha256=sp),calibration_inputs=dict(test=True))
        deps=[[name,v["canonical_sha256"]] for name,v in pins[i::AUDIT_COUNT]]
        audits.append((sp,dict(audit=audit,dependencies=deps)))
        labels.append(("label-"+sp,dict(snapshot_sha256=sp,fixture_id=fid,
                      model_digest="synthetic-model",league="NBA",actual=None)))
    fixture=dict(target=target,original_snapshot_sha256=audits[0][0],
                 original_generated_at_utc=now-1,
                 fixture_evidence="FROZEN_NATIVE_PREMATCH_NOT_CURRENT_STATUS")
    meta=dict(format=FORMAT,league="NBA",season="2026/2027",cutoff_utc=now,
              created_at_utc=int(time.time()),science_pins=science_pins(),
              native_source_verified_on_compiler=True,provider_queries=0,
              audit_count=AUDIT_COUNT,native_pin_count=PIN_COUNT,
              cohort_sha256=digest(cohort),model_sha256=model["sha256"],publication_enabled=False)
    tables=dict(cohort_rows=[(f"{i:08d}",v) for i,v in enumerate(cohort)],
                audit_rows=audits,source_pins=pins,model_artifacts=[("NBA",model)],
                fixture_inputs=[(target["fixture_id"],fixture)],
                calibration_state=[("state",dict(status="NOT_CALIBRATED",
                    publication_enabled=False,label_count=len(labels)))]+labels)
    return tables,meta,model,target

class CompactTests(TestCase):
    def setUp(self):
        self.tmp=TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path=Path(self.tmp.name).resolve()/"generation.sqlite"
        self.tables,self.meta,self.model,self.target=synthetic()

    def build(self):
        return write_snapshot(self.path,self.tables,self.meta)

    def reader(self,r):
        return CompactGeneration(self.path,expected_file_sha256=r["file_sha256"],
                                  expected_manifest_sha256=r["manifest_sha256"])

    def test_full_schema_and_exact_10000_path_parity(self):
        r=self.build()
        self.assertLessEqual(r["size_bytes"],MAX_BYTES)
        before=file_sha(self.path)
        with self.reader(r) as rd:
            self.assertEqual(rd.db.execute("PRAGMA cache_size").fetchone()[0],-2048)
            self.assertEqual(rd.db.execute("PRAGMA mmap_size").fetchone()[0],0)
            with self.assertRaises(sqlite3.OperationalError):
                rd.db.execute("DELETE FROM cohort_rows")
            refit=nba_dynamic.fit(rd.cohort(),cutoff_utc=self.meta["cutoff_utc"])
            a,b=dict(self.model["payload"]),dict(refit["payload"])
            a.pop("prepared_at_utc");b.pop("prepared_at_utc")
            self.assertEqual(a,b)
            at=int(time.time())
            original=nba_dynamic.predict(self.model,self.target,cutoff_utc=at)
            compact=predict_compact(rd,self.target["fixture_id"],cutoff_utc=at)
            self.assertEqual(assert_parity(original,compact)["scenarios"],10000)
        self.assertEqual(file_sha(self.path),before)

    def test_external_manifest_pin(self):
        r=self.build();r["manifest_sha256"]="0"*64
        with self.assertRaisesRegex(ValueError,"COMPACT_MANIFEST_PIN"):
            self.reader(r)

    def test_external_file_pin(self):
        r=self.build();r["file_sha256"]="0"*64
        with self.assertRaisesRegex(ValueError,"COMPACT_FILE_PIN"):
            self.reader(r)

    def test_missing_source_pin_is_not_accepted(self):
        self.tables["source_pins"].pop()
        r=self.build()
        with self.assertRaisesRegex(ValueError,"COMPACT_CARDINALITY"):
            self.reader(r)

    def test_wrong_dependency_even_with_resealed_manifest(self):
        self.tables["audit_rows"][0][1]["dependencies"][0][1]="0"*64
        r=self.build()
        with self.assertRaisesRegex(ValueError,"COMPACT_DEPENDENCY_CLOSURE"):
            self.reader(r)

    def test_absolute_paths_refused_and_no_output(self):
        self.tables["cohort_rows"][0][1][0]["local_path"]="/home/userland/raw.json"
        with self.assertRaisesRegex(ValueError,"COMPACT_ABSOLUTE_PATH"):
            self.build()
        self.assertFalse(self.path.exists())

    def test_malformed_row_detected_even_with_new_file_sha(self):
        r=self.build()
        os.chmod(self.path,0o600)
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE cohort_rows SET body=? WHERE k='00000000'",(b'{}',))
        r["file_sha256"]=file_sha(self.path)
        with self.assertRaisesRegex(ValueError,"COMPACT_ROW_PIN_OR_SIZE"):
            self.reader(r)

    def test_size_gate_removes_failed_output(self):
        # Force a small budget so the actual SQLite page limit is hit.
        with patch("hybrid_engine.compact_generation_export.MAX_BYTES",32768):
            with self.assertRaises((sqlite3.Error,ValueError)):
                self.build()
        self.assertFalse(self.path.exists())

    def test_no_overwrite(self):
        r=self.build()
        with self.assertRaises(FileExistsError):
            self.build()
        self.assertEqual(file_sha(self.path),r["file_sha256"])

    def test_fixture_scope(self):
        r=self.build()
        with self.reader(r) as rd:
            with self.assertRaisesRegex(ValueError,"COMPACT_STALE_OR_FIXTURE_SCOPE"):
                predict_compact(rd,self.target["fixture_id"],cutoff_utc=int(time.time())-7200)

    def test_label_closure(self):
        self.tables["calibration_state"].pop()
        r=self.build()
        with self.assertRaisesRegex(ValueError,"COMPACT_LABEL_CLOSURE"):
            self.reader(r)

    def test_atomic_publish_no_hardlink_or_overwrite(self):
        r=self.build()
        target=self.path.parent/"accepted.sqlite"
        with patch("os.link",side_effect=OSError(errno.EPERM,"hardlink refused")):
            publish_verified(self.path,target,r["file_sha256"])
        self.assertFalse(self.path.exists())
        self.assertEqual(file_sha(target),r["file_sha256"])
        self.path.write_bytes(b"second candidate")
        with self.assertRaises(Exception):
            publish_verified(self.path,target,file_sha(self.path))
        self.assertEqual(file_sha(target),r["file_sha256"])
        self.assertEqual(self.path.read_bytes(),b"second candidate")

    def test_oserror_diagnostic_keeps_errno_not_full_path(self):
        try:
            raise OSError(errno.EPERM,"private exception detail","/private/secret/evidence.json")
        except OSError as exc:
            result=failure_details(exc)
        self.assertEqual(result["errno"],errno.EPERM)
        self.assertEqual(result["errno_name"],"EPERM")
        self.assertEqual(result["filename"],"evidence.json")
        self.assertNotIn("/private/secret",str(result))
        self.assertNotIn("private exception detail",str(result))
        self.assertTrue(result["frames"])
