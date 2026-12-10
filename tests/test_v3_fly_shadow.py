"""Synthetic transfer/rollback and worker tests; not actual Fly acceptance."""
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from unittest import TestCase
from unittest.mock import patch

from test_compact_generation_c1_c3 import synthetic
from hybrid_engine.compact_generation_export import write_package
from hybrid_engine.compact_generation_reader import digest
from hybrid_engine.sequential_runtime import budget,MIB,serial_lane,RESERVE
from scripts.v3_fly_shadow import admit,rollback,load_state,shadow

class FlyShadowTests(TestCase):
    def setUp(self):
        self.tmp=TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name).resolve()
        for n in ("incoming","generations"):(self.root/n).mkdir(mode=0o700)
        self.key=b"k"*32
        self.model,self.fixtures,self.meta,self.target=synthetic()

    def upload(self,name,*,offset=0,key=None):
        incoming=self.root/"incoming"/name;incoming.mkdir(mode=0o700)
        package=incoming/"package";package.mkdir(mode=0o700)
        meta=dict(self.meta,created_at_utc=self.meta["created_at_utc"],audit_sha256=digest(offset))
        receipt=write_package(package,self.model,self.fixtures,meta,self.key if key is None else key)
        p=incoming/"key.upload";p.write_bytes(self.key if key is None else key);p.chmod(0o600)
        return incoming,receipt

    def admit_one(self,name,offset=0):
        path,r=self.upload(name,offset=offset)
        v=admit(self.root,path,self.model["sha256"],r["size_bytes"],r["manifest_sha256"])
        return path,r,v

    def test_atomic_admission_and_rollback_to_prior(self):
        _,r1,v=self.admit_one("first")
        self.assertTrue(v["hmac_verified"])
        self.assertEqual(v["rollback_pointer"]["previous"],None)
        _,r2,v2=self.admit_one("second",1)
        self.assertEqual(v2["rollback_pointer"]["previous"],r1["manifest_sha256"])
        self.assertEqual(load_state(self.root)["active"],r2["manifest_sha256"])
        rr=rollback(self.root,r2["manifest_sha256"])
        self.assertEqual(rr["state"]["active"],r1["manifest_sha256"])
        self.assertFalse(rr["publication_enabled"])
        self.assertTrue((self.root/"generations"/r2["manifest_sha256"]).is_dir())

    def test_first_generation_rolls_back_to_null(self):
        _,r,_=self.admit_one("first")
        self.assertIsNone(rollback(self.root,r["manifest_sha256"])["state"]["active"])

    def test_tamper_does_not_move_pointer_or_key(self):
        _,r1,_=self.admit_one("first")
        path,r=self.upload("second",offset=1)
        f=path/"package"/"generation.sqlite";f.chmod(0o600)
        with f.open("ab") as out:out.write(b"x")
        with self.assertRaises(ValueError):
            admit(self.root,path,self.model["sha256"],r["size_bytes"],r["manifest_sha256"])
        self.assertEqual(load_state(self.root)["active"],r1["manifest_sha256"])
        self.assertEqual((self.root/".manifest.key").read_bytes(),self.key)

    def test_key_rotation_not_implicit(self):
        _,r1,_=self.admit_one("first")
        path,r=self.upload("second",offset=1,key=b"z"*32)
        with self.assertRaisesRegex(ValueError,"FLY_SHADOW_EXISTING_KEY_MISMATCH"):
            admit(self.root,path,self.model["sha256"],r["size_bytes"],r["manifest_sha256"])
        self.assertEqual(load_state(self.root)["active"],r1["manifest_sha256"])

    def test_expected_manifest_mismatch(self):
        path,r=self.upload("first")
        with self.assertRaisesRegex(ValueError,"FLY_SHADOW_EXPECTED_MANIFEST"):
            admit(self.root,path,self.model["sha256"],r["size_bytes"],"0"*64)
        self.assertIsNone(load_state(self.root)["active"])

    def test_low_headroom_never_launches_child(self):
        _,r,_=self.admit_one("first")
        m=dict(MemTotal=210*MIB,MemAvailable=21*MIB)
        with patch("scripts.v3_fly_shadow.production_identity",return_value=(1,"a")),\
             patch("scripts.v3_fly_shadow.health",return_value=True),\
             patch("scripts.v3_fly_shadow.meminfo",return_value=m),\
             patch("scripts.v3_fly_shadow.cgroup_memory",return_value=None),\
             patch("scripts.v3_fly_shadow.subprocess.Popen") as popen:
            result=shadow(self.root,Path.cwd(),r["manifest_sha256"],self.model["sha256"])
        self.assertEqual(result["status"],"C5_C6_SHADOW_DEFERRED_MEMORY")
        self.assertFalse(result["fly_memory_verified"])
        popen.assert_not_called()

    def test_guest_and_cgroup_limits(self):
        m=dict(MemTotal=210*MIB,MemAvailable=160*MIB)
        self.assertTrue(budget(m)["admitted"])
        self.assertEqual(budget(m)["worker_as_limit_bytes"],160*MIB-RESERVE)
        self.assertFalse(budget(m,dict(maximum=128*MIB,current=70*MIB))["admitted"])

    def test_single_lane(self):
        lock=self.root/".test.lock"
        with serial_lane(lock):
            with self.assertRaisesRegex(ValueError,"SHADOW_LANE_BUSY"):
                with serial_lane(lock):pass

    def test_synthetic_real_child_with_as_limit(self):
        path,r=self.upload("worker")
        env=dict(os.environ,OPENBLAS_NUM_THREADS="1",OMP_NUM_THREADS="1",MKL_NUM_THREADS="1",
                 MALLOC_ARENA_MAX="1",PYTHONDONTWRITEBYTECODE="1")
        p=subprocess.run([sys.executable,"-S","-B","-m","hybrid_engine.fly_shadow_worker",
              "--package",str(path/"package"),"--key",str(path/"key.upload"),
              "--as-limit",str(192*MIB)],env=env,capture_output=True,text=True,timeout=60)
        self.assertEqual(p.returncode,0,p.stdout+" "+p.stderr[-2000:])
        v=json.loads(p.stdout)
        self.assertEqual(v["scenarios"],10000)
        self.assertEqual(v["model_sha256"],self.model["sha256"])
        self.assertFalse(v["publication_enabled"])
        self.assertFalse(v["fit_called"])
        self.assertLessEqual(v["tracemalloc_peak_bytes"],64*MIB)
        self.assertLessEqual(v["peak_rss_bytes"],192*MIB,
            msg="worker VmHWM exceeds 192 MiB: "+json.dumps(v,sort_keys=True))
        print("SYNTHETIC_SHADOW_RSS_BYTES="+str(v["peak_rss_bytes"]),flush=True)
