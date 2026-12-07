"""Offline runtime FSM and shared identity tests."""
import asyncio
import json
from pathlib import Path
import unittest
from unittest.mock import patch
from p0_test_cleanup import SyntheticDirectory
from hybrid_engine.runtime_stage_state import StageJournal, metrics, pin
from hybrid_engine.operational_identity import install_runtime, research_lines
from hybrid_engine.runtime_identity import describe, ObservedAnalysis
from hybrid_engine.overtime_runtime_checkpoint import save, restore

class StateTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp=SyntheticDirectory();self.root=Path(self.tmp.name)
        self.now=1000;self.j=StageJournal(self.root/'state',clock=lambda:self.now)
    def tearDown(self):self.tmp.cleanup()
    async def test_lease_no_duplicate_even_when_overdue(self):
        started=asyncio.Event();finish=asyncio.Event()
        async def work():
            started.set();await finish.wait()
            return dict(status='CHECKED',captures=[],candidate_published_count=0,eligible_not_yet_saved_count=2)
        task=asyncio.create_task(self.j.run('current_assessment',work,asynchronous=True))
        await started.wait()
        self.now+=180
        self.assertTrue(self.j.snapshot()['current_assessment']['lease_overdue'])
        self.assertIsNone(self.j.claim('current_assessment'))
        finish.set();await task
        row=self.j.snapshot()['current_assessment']
        self.assertEqual(row['state'],'COMMITTED')
        self.assertEqual(row['published_count'],0)
        self.assertEqual(row['reason'],'COMPLETED_NO_CANDIDATE')
        self.assertEqual(self.j.observation('last_research')['stage'],'current_assessment')
    async def test_heartbeat_and_backoff(self):
        lease=self.j.claim('p0_prepare');fd,owner=lease
        import os
        self.now+=30;self.j.heartbeat('p0_prepare',owner)
        self.assertEqual(self.j.snapshot()['p0_prepare']['lease_until_utc'],self.now+120)
        self.j._update('p0_prepare',owner,state='COMMITTED');os.close(fd)
        await self.j.run('p0_prepare',lambda:dict(status='P0_AUTO_SOURCE_HTTP_429',actual_cycle_requests=1))
        self.assertEqual(self.j.snapshot()['p0_prepare']['reason'],'RATE_LIMITED_429')
        self.assertIsNone(self.j.claim('p0_prepare'))
    async def test_cancel_does_not_release_running_worker(self):
        import threading
        start=threading.Event();end=threading.Event()
        def work():
            start.set()
            if not end.wait(5):raise RuntimeError('test_timeout')
            return dict(status='CHECKED')
        task=asyncio.create_task(self.j.run('issue90',work))
        try:
            await asyncio.to_thread(start.wait,3)
            task.cancel()
            await asyncio.sleep(.01)
            self.assertIsNone(self.j.claim('issue90'))
        finally:end.set()
        with self.assertRaises(asyncio.CancelledError):await task
        self.assertEqual(self.j.snapshot()['issue90']['state'],'COMMITTED')
    async def test_persistent_recovery(self):
        import os
        fd,owner=self.j.claim('adaptive_v2')
        self.j._update('adaptive_v2',owner,state='RUNNING')
        os.close(fd)
        new=StageJournal(self.root/'state',clock=lambda:self.now)
        self.assertIsNone(new.claim('adaptive_v2'))
        self.assertEqual(new.snapshot()['adaptive_v2']['reason'],'INTERRUPTED_LEASE_RECOVERY')
        self.now+=121
        await new.run('adaptive_v2',lambda:dict(status='CHECKED'))
        self.assertEqual(new.snapshot()['adaptive_v2']['state'],'COMMITTED')
    async def test_failure_commits_last_research_and_preserves_next_stage(self):
        def bad():raise ValueError('synthetic')
        with self.assertRaises(ValueError):await self.j.run('current_assessment',bad)
        record=self.j.observation('last_research')
        self.assertEqual(record['reason'],'STAGE_EXECUTION_FAILED')
        self.assertEqual(self.j.snapshot()['current_assessment']['state'],'DEFERRED_BACKOFF')
        await self.j.run('adaptive_v2',lambda:dict(status='CHECKED',captures=[]))
        self.assertEqual(self.j.snapshot()['adaptive_v2']['state'],'COMMITTED')
    def test_unknown_is_not_zero(self):
        m=metrics(dict(status='CHECKED'))
        self.assertIsNone(m['eligible_count']);self.assertIsNone(m['published_count'])
        self.assertEqual(metrics(dict(status='CHECKED',captures=[]))['evaluated_count'],0)
    def test_checkpoint_cursor_and_hash(self):
        from types import SimpleNamespace
        from core.team_identity import digest
        row=dict(fixture_id='f',fixture_start_utc=10,home_team_id='h',away_team_id='a',periods=[[1,2]],final_scores=[1,2])
        scan=SimpleNamespace(league='NBA',year=2026,cutoff=200,members='p',refs=(1,2),
             position=1,receipts=1,earliest={'f':row},identity={'f':(10,'h','a',digest(row['periods']),(1,2))},conflicts=set())
        checksum=save(self.j,scan);self.assertEqual(len(checksum),64)
        scan.position=0;scan.earliest={};scan.identity={}
        self.assertTrue(restore(self.j,scan));self.assertEqual(scan.position,1)
        self.assertEqual(scan.earliest['f'],row)
        scan.members='changed';self.assertFalse(restore(self.j,scan))
        from contextlib import closing
        with closing(self.j.connect()) as db,db:db.execute("UPDATE checkpoints SET body='{}'")
        with self.assertRaisesRegex(ValueError,'CHECKPOINT_PIN'):restore(self.j,scan)
    async def test_identity_same_and_analysis_persists(self):
        from types import SimpleNamespace
        state=dict(entry_profile='MAIN_STAGING',research_cycle=SimpleNamespace(stages={}),
                   nba_p0_archive_root=str(self.root/'native'),
                   p0_segment_startup=dict(baseline_sha256='b'*64))
        with patch.dict('os.environ',{'ZEYNAL_RELEASE_SHA':'a'*40}),patch('hybrid_engine.operational_identity.subprocess.check_output',return_value='a'*40):
            i=install_runtime(state,self.root)
        r=describe(state,private=True)
        self.assertNotIn('workspace',describe(state)['identity'])
        self.assertEqual(r['reported_release_sha'],'a'*40);self.assertEqual(r['baseline_sha'],'b'*64)
        self.assertEqual(r['identity']['identity_sha256'],i['identity_sha256'])
        self.assertIn(i['identity_sha256'],research_lines(state)[0])
        self.assertIsNone(r['last_analysis']['observed_at_utc'])
        class Service:
            async def analyze(self,*a):return dict(status='ABSTAIN',reason='NO_ELIGIBLE_DATA')
        await ObservedAnalysis(Service(),state).analyze('NBA')
        self.assertEqual(describe(state)['last_analysis']['league'],'NBA')
        self.assertEqual(describe(state)['provider_queries'],0)

if __name__=='__main__':unittest.main()
