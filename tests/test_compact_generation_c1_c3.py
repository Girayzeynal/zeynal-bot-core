"""Synthetic acceptance; no claim of native or Fly.io acceptance."""
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import time
from unittest import TestCase
from unittest.mock import patch

from hybrid_engine import nba_dynamic
from hybrid_engine.boxes import checked_stats
from hybrid_engine.compact_generation_reader import (
    CompactGeneration,AUDIT_COUNT,PIN_COUNT,FORMAT,MAX_BYTES,
    digest,file_sha,science_pins,encode,seal,TABLES)
from hybrid_engine.compact_generation_export import write_package
from hybrid_engine.compact_v3_adapter import predict_compact,assert_parity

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
    fixture=dict(target=target,original_snapshot_sha256=digest("fixture"),
        original_generated_at_utc=now-1,fixture_evidence="FROZEN_NATIVE_PREMATCH_NOT_CURRENT_STATUS")
    meta=dict(format=FORMAT,league="NBA",season="2026/2027",cutoff_utc=now,
        created_at_utc=int(time.time()),science_pins=science_pins(),
        native_source_verified_on_compiler=True,provider_queries=0,publication_enabled=False,
        audit_count=AUDIT_COUNT,native_pin_count=PIN_COUNT,source_cohort_parity=True,
        cohort_sha256=digest(cohort),model_sha256=model["sha256"],
        **{k:digest(k) for k in ("audit_sha256","source_pins_sha256","source_ledger_sha256",
            "calibration_labels_sha256","historical_snapshot_sha256","historical_audit_sha256")})
    return model,{target["fixture_id"]:fixture},meta,target

class InferenceTests(TestCase):
    def setUp(self):
        self.tmp=TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name).resolve()
        self.model,self.fixtures,self.meta,self.target=synthetic()
        self.key=b"x"*32

    def build(self):
        return write_package(self.root,self.model,self.fixtures,self.meta,self.key)

    def test_exact_10000_inference_no_fit_or_raw_tables(self):
        r=self.build()
        self.assertLess(r["size_bytes"],MAX_BYTES)
        with CompactGeneration(self.root,key=self.key) as reader:
            self.assertEqual(reader.model(),self.model)
            self.assertEqual(reader.db.execute("PRAGMA cache_size").fetchone()[0],-2048)
            self.assertEqual(reader.db.execute("PRAGMA mmap_size").fetchone()[0],0)
            self.assertEqual({x[0] for x in reader.db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")},set(TABLES))
            self.assertEqual(reader.calibration()["parameters"],None)
            with self.assertRaises(sqlite3.OperationalError):
                reader.db.execute("DELETE FROM model_artifacts")
            at=int(time.time())
            original=nba_dynamic.predict(self.model,self.target,cutoff_utc=at)
            with patch.object(nba_dynamic,"fit",side_effect=AssertionError("fit prohibited")):
                compact=predict_compact(reader,self.target["fixture_id"],cutoff_utc=at)
            self.assertEqual(assert_parity(original,compact)["scenarios"],10000)
            self.assertEqual(compact.metadata["model_sha256"],self.model["sha256"])
            print("SYNTHETIC_INFERENCE_PARITY=true size_bytes="+str(r["size_bytes"])+" scenarios=10000",flush=True)

    def test_wrong_key_refused(self):
        self.build()
        with self.assertRaisesRegex(ValueError,"INFERENCE_MANIFEST_AUTHENTICATION"):
            CompactGeneration(self.root,key=b"z"*32)

    def test_file_tamper_refused(self):
        self.build();p=self.root/"generation.sqlite";os.chmod(p,0o600)
        with sqlite3.connect(p) as db:db.execute("UPDATE model_artifacts SET body=?",(b"{}",))
        with self.assertRaisesRegex(ValueError,"INFERENCE_MANIFEST_CONTRACT"):
            CompactGeneration(self.root,key=self.key)

    def test_manifest_tamper_refused(self):
        import json
        self.build();p=self.root/"manifest.json";os.chmod(p,0o600)
        w=json.loads(p.read_bytes());w["payload"]["audit_count"]=154;p.write_bytes(encode(w))
        with self.assertRaisesRegex(ValueError,"INFERENCE_MANIFEST_AUTHENTICATION"):
            CompactGeneration(self.root,key=self.key)

    def test_signed_wrong_native_count_refused(self):
        self.meta["native_pin_count"]=4398;self.build()
        with self.assertRaisesRegex(ValueError,"INFERENCE_MANIFEST_CONTRACT"):
            CompactGeneration(self.root,key=self.key)

    def test_stale_clock_refused(self):
        self.build()
        with CompactGeneration(self.root,key=self.key) as reader:
            with self.assertRaisesRegex(ValueError,"COMPACT_STALE_OR_FIXTURE_SCOPE"):
                predict_compact(reader,self.target["fixture_id"],cutoff_utc=int(time.time())-7200)

    def test_no_absolute_path(self):
        self.model["payload"]["path"]="/home/userland/raw.json"
        with self.assertRaisesRegex(ValueError,"INFERENCE_ABSOLUTE_PATH"):self.build()

    def test_size_cap(self):
        with patch("hybrid_engine.compact_generation_export.MAX_BYTES",32768):
            with self.assertRaises((sqlite3.Error,ValueError)):self.build()

    def test_no_overwrite(self):
        r=self.build()
        with self.assertRaises(FileExistsError):self.build()
        self.assertEqual(file_sha(self.root/"generation.sqlite"),r["file_sha256"])
