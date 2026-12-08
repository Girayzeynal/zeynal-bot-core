from unittest import TestCase
from unittest.mock import Mock,patch
from tempfile import TemporaryDirectory
from pathlib import Path
from types import SimpleNamespace
from datetime import datetime,timezone
import time
from hybrid_engine import runtime_v3_private_entry as p
from hybrid_engine import runtime_live_v3_canary as c
from scripts import v3_private_staging_cutover as s

class PrivateCutoverTests(TestCase):
    def test_private_human_exact_command(self):
        now=int(time.time());u=SimpleNamespace(effective_chat=SimpleNamespace(id=7,type="private"),
            effective_user=SimpleNamespace(id=7,is_bot=False),effective_message=SimpleNamespace(text="/v3cutover nonce",
                date=datetime.fromtimestamp(now,timezone.utc)))
        self.assertTrue(p.private_command(u,7,"nonce",now))
        u.effective_chat.type="group";self.assertFalse(p.private_command(u,7,"nonce",now))
        u.effective_chat.type="private";u.effective_user.is_bot=True;self.assertFalse(p.private_command(u,7,"nonce",now))
    def test_worker_gate_not_transport_only(self):
        now=int(time.time());r=dict(status="CURRENT_STAGING_V3_CANARY_PASS",release_sha="a",
            historical_replay=False,current_staging_worker_integration_verified=True,production_changed=False,
            provider_queries=0,polling_started=False,gates={k:True for k in p.GATES},
            calls={"audit":1,"fit":1},audit=dict(status="LIVE_AUDIT_COMPLETE",total_native_rows=155,completed_native_rows=155),
            cohort=dict(reference_parity=True),current_clock_utc=now,seconds=12)
        self.assertTrue(p.validate_worker(r,"a",now))
        r["audit"]["completed_native_rows"]=154;self.assertFalse(p.validate_worker(r,"a",now))
    def test_pointer_replacement_and_rollback(self):
        with TemporaryDirectory() as d:
            root=Path(d).resolve();old=root/"old";new=root/"new";old.mkdir();new.mkdir();link=root/"active"
            s.pointer(link,old);self.assertEqual(link.resolve(),old)
            s.pointer(link,new);self.assertEqual(link.resolve(),new)
            s.pointer(link,old);self.assertEqual(link.resolve(),old)
    def test_candidate_env_strips_provider_and_production_tokens(self):
        old=dict(env={"HOME":"/home/test","ZEYNAL_TEST_BOT_TOKEN":"test","ODDS_API_KEY":"secret","TELEGRAM_BOT_TOKEN":"secret"})
        e=s.candidate_env(old,Path("/tmp/repo"),"a"*40,Path("/tmp/session"),"b"*24)
        self.assertNotIn("ODDS_API_KEY",e);self.assertNotIn("TELEGRAM_BOT_TOKEN",e)
        self.assertEqual(e["ZEYNAL_TEST_BOT_TOKEN"],"test")
    def test_auto_reference_only_if_prior_fails(self):
        view=c.AutoReferenceStore.__new__(c.AutoReferenceStore);view.witness={};view.adapter=Mock()
        def cohort(*args,**kwargs):
            view.adapter.last=dict(reference_parity=kwargs["compare"],seconds=1,physical_reads=3,physical_bytes=12)
            return []
        view.adapter.cohort.side_effect=cohort
        self.assertEqual(view.cohort("NBA",2026,100),[])
        self.assertEqual(view.adapter.cohort.call_count,2)
        self.assertEqual(view.adapter.last["reference_mode"],"CURRENT_RECOMPUTE_AFTER_GENERATION_CHANGE")
