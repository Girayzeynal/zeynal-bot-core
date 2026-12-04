"""Synthetic receipts exercise earliest-clock selection and fail-closed conflicts."""
from copy import deepcopy
from datetime import datetime, timezone
import time
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import patch
from types import SimpleNamespace

import numpy as np

from core.team_identity import digest
from hybrid_engine.overtime_archive_audit import earliest_rows,audit,render
from tests.test_overtime_research import cohort

class OvertimeArchiveAuditTests(TestCase):
    def test_earliest_receipt_and_conflict_exclusion(self):
        now=int(time.time());rows=cohort(now)
        later=deepcopy(rows)
        for batch in later:
            batch[0]['observed_at_utc']=now-1
            batch[0]['ingested_at_utc']=now
        later[0][0]['periods']['home'][-1]+=1
        later[0][0]['final_scores'][0]+=1
        docs=[dict(ingested_at_utc=now,catalog=dict(payload=dict(fixtures=['later']),sha256='b'*64),rows=later),
              dict(ingested_at_utc=now,catalog=dict(payload=dict(fixtures=['early']),sha256='a'*64),rows=rows)]
        refs=[dict(index=i,fixtures_sha256=digest(doc['catalog']['payload']['fixtures'])) for i,doc in enumerate(docs)]
        store=SimpleNamespace(references=lambda league,year:refs,read_source=lambda ref:docs[ref['index']])
        with patch('hybrid_engine.overtime_archive_audit.native_catalog',side_effect=lambda doc,*args:doc['catalog']),patch(
                'hybrid_engine.overtime_archive_audit.historical_rows',side_effect=lambda c:later if c[0][0]['sha256']=='b'*64 else rows):
            found,n,conflicts=earliest_rows(store,'NBA',2026,now,deadline=time.monotonic()+10)
            self.assertEqual((len(found),n,conflicts),(11,2,1))
            self.assertTrue(all(v[0]['ingested_at_utc']<now for v in found))
            report=audit(store,'NBA',2026)
            self.assertEqual(report['ot_games'],11)
            self.assertEqual(report['walk_forward']['n'],5)
            self.assertFalse(report['live_market_admission'])
            self.assertIn('NOT_CALIBRATED',render(report))

    def test_empty_archive_is_not_a_successful_fit(self):
        store=SimpleNamespace(references=lambda *args:[])
        report=audit(store,'EUROCUP',2026)
        self.assertEqual(report['fit_status'],'OVERTIME_NATIVE_HISTORY_EMPTY')
        self.assertIsNone(report['walk_forward'])


class OvertimeWarmupTests(IsolatedAsyncioTestCase):
    async def test_prepared_fit_reused_by_score_path_without_reading_archive_again(self):
        from hybrid_engine.overtime_market_input import prepare, replay
        from hybrid_engine.overtime_warmup import NBAOvertimeWarmup

        now=int(datetime(2026,11,30,12,tzinfo=timezone.utc).timestamp())
        assessment=SimpleNamespace(worker=SimpleNamespace(store=object()),overtime_fits={})
        warmup=NBAOvertimeWarmup(assessment,clock=lambda:now)
        with patch('time.time',return_value=now),patch(
                'hybrid_engine.overtime_warmup.OvertimeArchiveContinuation') as load:
            load.return_value.cutoff=now
            load.return_value.advance.return_value=cohort(now)
            await warmup.tick()
            await warmup.tick()
            self.assertEqual(load.call_count,1)
            self.assertEqual(warmup.status,'READY')
            self.assertEqual(load.call_args.args,(assessment.worker.store,'NBA',2026,now))
            target=dict(league='NBA',season='2026/2027',fixture_id='next',fixture_start_utc=now+3600)
            regulation=np.full((64,4,2),25,dtype=np.int32)
            with patch('hybrid_engine.overtime_market_input.earliest_rows',side_effect=AssertionError('COLD_READ')):
                evidence=prepare(assessment.worker.store,target,regulation,asof_utc=now,cache=assessment.overtime_fits)
                overtime=replay(evidence,target,regulation,regulation_issued_utc=now)
            self.assertTrue(np.all((overtime+regulation.sum(axis=1))[:,0]!=(overtime+regulation.sum(axis=1))[:,1]))

    async def test_timeout_leaves_existing_fit_untouched(self):
        from hybrid_engine.overtime_warmup import NBAOvertimeWarmup

        initial=('2025/2026',0,object())
        assessment=SimpleNamespace(worker=SimpleNamespace(store=object()),overtime_fits={'NBA':initial})
        warmup=NBAOvertimeWarmup(assessment,clock=lambda:1796039900)
        with patch('hybrid_engine.overtime_warmup.OvertimeArchiveContinuation',side_effect=TimeoutError):
            await warmup.tick()
        self.assertEqual(warmup.status,'ARCHIVE_TIMEOUT')
        self.assertIs(assessment.overtime_fits['NBA'],initial)


class OvertimeContinuationTests(TestCase):
    def test_sliced_scan_matches_original_conflict_and_clock_rules(self):
        from hybrid_engine.overtime_archive_continuation import OvertimeArchiveContinuation
        now=int(time.time());rows=cohort(now);later=deepcopy(rows)
        for batch in later:
            batch[0]['observed_at_utc']=now-1;batch[0]['ingested_at_utc']=now
        later[0][0]['periods']['home'][-1]+=1;later[0][0]['final_scores'][0]+=1
        docs=[dict(ingested_at_utc=now,catalog=dict(payload=dict(fixtures=['later']),sha256='b'*64)),
              dict(ingested_at_utc=now,catalog=dict(payload=dict(fixtures=['early']),sha256='a'*64))]
        refs=[dict(index=i,fixtures_sha256=digest(d['catalog']['payload']['fixtures'])) for i,d in enumerate(docs)]
        store=SimpleNamespace(references=lambda *args:refs,read_source=lambda ref:docs[ref['index']])
        native=lambda doc,*args:doc['catalog']
        history=lambda c:later if c[0][0]['sha256']=='b'*64 else rows
        with patch('hybrid_engine.overtime_archive_audit.native_catalog',side_effect=native),patch(
                'hybrid_engine.overtime_archive_audit.historical_rows',side_effect=history),patch(
                'hybrid_engine.overtime_archive_continuation.native_catalog',side_effect=native),patch(
                'hybrid_engine.overtime_archive_continuation.historical_rows',side_effect=history):
            expected,n,conflicts=earliest_rows(store,'NBA',2026,now,deadline=time.monotonic()+10)
            scan=OvertimeArchiveContinuation(store,'NBA',2026,now)
            self.assertIsNone(scan.advance(maximum=1))
            self.assertEqual(scan.position,1)
            self.assertEqual(scan.advance(maximum=1),expected)
            self.assertEqual((scan.receipts,len(scan.conflicts)),(n,conflicts))
            scan=OvertimeArchiveContinuation(store,'NBA',2026,now)
            self.assertIsNone(scan.advance(maximum=1))
            refs.append(dict(refs[0],index=2))
            with self.assertRaisesRegex(ValueError,'OVERTIME_ARCHIVE_INVENTORY_CHANGED'):
                scan.advance(maximum=1)

class OvertimeContinuationWarmupTests(IsolatedAsyncioTestCase):
    async def test_partial_scan_never_fits_or_replaces_cache(self):
        from hybrid_engine.overtime_warmup import NBAOvertimeWarmup
        now=int(datetime(2026,11,30,12,tzinfo=timezone.utc).timestamp())
        assessment=SimpleNamespace(worker=SimpleNamespace(store=object()),overtime_fits={})
        warmup=NBAOvertimeWarmup(assessment,clock=lambda:now)
        with patch('hybrid_engine.overtime_warmup.OvertimeArchiveContinuation') as load,patch(
                'hybrid_engine.overtime_warmup.fit',return_value={'sha256':'a'*64}) as fit:
            load.return_value.cutoff=now
            load.return_value.advance.side_effect=[None,cohort(now)]
            await warmup.tick()
            self.assertEqual(warmup.status,'ARCHIVE_CONTINUATION_PENDING')
            self.assertEqual(assessment.overtime_fits,{})
            fit.assert_not_called()
            await warmup.tick()
            self.assertEqual(warmup.status,'READY')
            fit.assert_called_once()
            load.assert_called_once()
