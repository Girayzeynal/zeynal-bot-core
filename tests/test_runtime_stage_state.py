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
    async def test_metadata_claim_and_finish_do_not_block_event_loop(self):
        import threading,time
        caller=threading.get_ident()
        seen=[]
        real_claim=self.j.claim;real_finish=self.j.finish
        def slow_claim(*a):
            seen.append(threading.get_ident());time.sleep(.08);return real_claim(*a)
        def slow_finish(*a):
            seen.append(threading.get_ident());time.sleep(.08);return real_finish(*a)
        async def work():return dict(status='CHECKED')
        ticks=0
        with patch.object(self.j,'claim',side_effect=slow_claim),patch.object(self.j,'finish',side_effect=slow_finish):
            job=asyncio.create_task(self.j.run('issue90',work,asynchronous=True))
            while not job.done():
                ticks+=1;await asyncio.sleep(.01)
            await job
        self.assertGreaterEqual(ticks,5)
        self.assertEqual(len(seen),2);self.assertNotIn(caller,seen)
        self.assertEqual(self.j.snapshot()['issue90']['state'],'COMMITTED')

    async def test_cancel_during_offloaded_claim_drains_owned_lease(self):
        import threading
        started=threading.Event();release=threading.Event()
        real_claim=self.j.claim;calls=[]
        def slow_claim(*a):
            started.set()
            if not release.wait(3):raise RuntimeError('synthetic timeout')
            return real_claim(*a)
        def work():
            calls.append(1);return dict(status='CHECKED')
        with patch.object(self.j,'claim',side_effect=slow_claim):
            job=asyncio.create_task(self.j.run('issue90',work))
            try:
                self.assertTrue(await asyncio.to_thread(started.wait,2))
                job.cancel();await asyncio.sleep(.02)
                self.assertFalse(job.done())
            finally:release.set()
            with self.assertRaises(asyncio.CancelledError):await job
        self.assertEqual(calls,[1])
        self.assertEqual(self.j.snapshot()['issue90']['state'],'COMMITTED')
        fd,_=self.j.claim('issue90')
        import os
        os.close(fd)

    async def test_inflight_heartbeat_drained_before_terminal_commit(self):
        import threading
        entered=threading.Event();release=threading.Event();work_done=asyncio.Event()
        original=self.j.heartbeat;seen=[]
        def slow_heartbeat(*a):
            entered.set()
            if not release.wait(3):raise RuntimeError('synthetic timeout')
            seen.append('heartbeat');return original(*a)
        original_finish=self.j.finish
        def finish(*a):
            seen.append('finish');return original_finish(*a)
        async def work():
            await work_done.wait();return dict(status='CHECKED')
        with patch('hybrid_engine.runtime_stage_state.HEARTBEAT_SECONDS',.01),patch.object(self.j,'heartbeat',side_effect=slow_heartbeat),patch.object(self.j,'finish',side_effect=finish):
            job=asyncio.create_task(self.j.run('issue90',work,asynchronous=True))
            try:
                self.assertTrue(await asyncio.to_thread(entered.wait,2))
                work_done.set();await asyncio.sleep(.02)
                self.assertFalse(job.done())
                self.assertIsNone(self.j.claim('issue90'))
            finally:release.set();work_done.set()
            await job
        self.assertEqual(seen,['heartbeat','finish'])
        self.assertEqual(self.j.snapshot()['issue90']['state'],'COMMITTED')

    async def test_failed_heartbeat_is_visible_not_duplicate_dispatch(self):
        import threading,sqlite3
        started=threading.Event()
        def fail(*a):
            started.set();raise sqlite3.OperationalError('synthetic')
        async def work():
            self.assertTrue(await asyncio.to_thread(started.wait,2))
            return dict(status='CHECKED')
        with patch('hybrid_engine.runtime_stage_state.HEARTBEAT_SECONDS',.01),patch.object(self.j,'heartbeat',side_effect=fail):
            await self.j.run('issue90',work,asynchronous=True)
        row=self.j.snapshot()['issue90']
        self.assertEqual(row['heartbeat_error_type'],'OperationalError')
        self.assertEqual(row['state'],'COMMITTED')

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
    async def test_real_research_cycle_advances_after_failure(self):
        from types import SimpleNamespace
        from hybrid_engine.research_diagnostics import ResearchCycle
        order=[]
        class Worker:
            research=None
            progress={'eligible_future_fixtures':4}
            last_report=None
            async def tick(self):
                order.append('v2');self.last_report=dict(status='CHECKED',captures=[])
                return self.last_report
        class Assessment:
            last_report=None
            def tick(self):
                order.append('current');raise ValueError('synthetic')
        class Study:
            last_report=None
            def tick(self):
                order.append('v3');self.last_report=dict(status='CHECKED',captures=[])
                return self.last_report
        cycle=ResearchCycle(Worker(),Study(),Assessment())
        cycle.operational_journal=self.j
        await cycle.once(SimpleNamespace(bot_data={}))
        self.assertEqual(order,['v3','v2','current'])
        rows=self.j.snapshot()
        self.assertEqual(rows['current_assessment']['state'],'DEFERRED_BACKOFF')
        self.assertEqual(rows['adaptive_v2']['eligible_count'],4)
        self.assertEqual(rows['issue90']['state'],'COMMITTED')
        fd,owner=self.j.claim('issue90')
        import os
        try:self.assertEqual(self.j.snapshot()['issue90']['last_completed']['published_count'],0)
        finally:os.close(fd)

    def test_resume_real_scan_matches_uninterrupted(self):
        from copy import deepcopy
        from types import SimpleNamespace
        import time
        from tests.test_overtime_research import cohort
        from core.team_identity import digest
        from hybrid_engine.overtime_archive_continuation import OvertimeArchiveContinuation
        now=int(time.time());rows=cohort(now);later=deepcopy(rows)
        for batch in later:
            batch[0]['observed_at_utc']=now-1;batch[0]['ingested_at_utc']=now
        later[0][0]['periods']['home'][-1]+=1;later[0][0]['final_scores'][0]+=1
        docs=[dict(ingested_at_utc=now,catalog=dict(payload=dict(fixtures=['later']),sha256='b'*64)),
              dict(ingested_at_utc=now,catalog=dict(payload=dict(fixtures=['early']),sha256='a'*64))]
        refs=[dict(index=k,fixtures_sha256=digest(doc['catalog']['payload']['fixtures'])) for k,doc in enumerate(docs)]
        calls=[]
        def read(ref):
            calls.append(ref['index']);return docs[ref['index']]
        store=SimpleNamespace(references=lambda *args:refs,read_source=read)
        native=lambda doc,*args:doc['catalog']
        history=lambda c:later if c[0][0]['sha256']=='b'*64 else rows
        with patch('hybrid_engine.overtime_archive_continuation.native_catalog',side_effect=native),patch(
                'hybrid_engine.overtime_archive_continuation.historical_rows',side_effect=history):
            expected=OvertimeArchiveContinuation(store,'NBA',2026,now).advance()
            first=OvertimeArchiveContinuation(store,'NBA',2026,now)
            self.assertIsNone(first.advance(maximum=1));save(self.j,first)
            restarted=StageJournal(self.root/'state')
            second=OvertimeArchiveContinuation(store,'NBA',2026,now)
            self.assertTrue(restore(restarted,second))
            self.assertEqual(second.position,1)
            calls.clear()
            self.assertEqual(second.advance(maximum=1),expected)
            self.assertEqual(len(calls),1)
            refs.append(dict(refs[0],index=2))
            self.assertFalse(restore(restarted,OvertimeArchiveContinuation(store,'NBA',2026,now)))

    async def test_periodic_metadata_failure_never_bypasses_lease(self):
        calls=[]
        def work():
            calls.append(1);return dict(status='CHECKED',captures=[])
        import sqlite3
        with patch.object(self.j,'claim',side_effect=sqlite3.OperationalError('synthetic')):
            failed=await self.j.periodic('p0_prepare',work)
        self.assertEqual(failed['status'],'OPERATIONAL_STAGE_ERROR')
        self.assertEqual(calls,[])
        self.assertEqual(self.j.scheduler_errors['p0_prepare']['error_type'],'OperationalError')
        await self.j.periodic('p0_prepare',work)
        self.assertEqual(calls,[1])
        self.assertNotIn('p0_prepare',self.j.scheduler_errors)

    async def test_upstream_wait_and_longer_429_deadline(self):
        self.assertEqual(metrics(dict(status='NO_DUE_FIXTURE',eligible=3))['reason'],'WAITING_RETRY_WINDOW')
        self.assertEqual(metrics(dict(status='NO_DUE_FIXTURE',eligible=0))['reason'],'NO_ELIGIBLE_DATA')
        await self.j.run('p0_prepare',lambda:dict(status='P0_AUTO_SOURCE_FALLBACK',
                        source_failure=dict(http_status=429,next_attempt_utc=self.now+900)))
        stages,observations=self.j.status_snapshot()
        row=stages['p0_prepare']
        self.assertEqual(row['state'],'DEFERRED_BACKOFF')
        self.assertEqual(row['retry_at_utc'],self.now+900)
        self.assertEqual(observations['last_research']['retry_at_utc'],row['retry_at_utc'])
        self.now+=301
        self.assertIsNone(self.j.claim('p0_prepare'))
        await self.j.run('overtime_history_verifier',lambda:dict(status='ARCHIVE_UNAVAILABLE'))
        self.assertEqual(self.j.snapshot()['overtime_history_verifier']['state'],'DEFERRED_BACKOFF')

    def test_terminal_watchdog_retains_measured_duration_and_witness(self):
        import os
        for name,duration,expected in (("issue90",230.124,True),("current_assessment",42.783,False),("player_shadow",None,None)):
            fd,owner=self.j.claim(name)
            try:self.j.finish(name,owner,dict(state="COMMITTED",completed_at_utc=self.now,work_seconds=duration))
            finally:os.close(fd)
            rows,observations=self.j.status_snapshot()
            self.assertEqual(rows[name]["work_over_budget"],expected)
            self.assertEqual(rows[name]["last_completed"]["work_over_budget"],expected)
            self.assertEqual(observations["last_research"]["work_over_budget"],expected)
        self.now+=600
        self.assertTrue(self.j.snapshot()["issue90"]["work_over_budget"])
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
        print('SYNTHETIC_RUNTIME_REPORT '+json.dumps({k:r[k] for k in ('reported_release_sha','baseline_sha','research_service_class','data_mount_scope','lease_ttl_seconds','last_analysis','provider_queries','production_changed')},sort_keys=True))
        print('SYNTHETIC_RESEARCH_REPORT '+research_lines(state)[0])

if __name__=='__main__':unittest.main()
