from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch,Mock
from hybrid_engine.rotation_cycle import RotationCycle,eligible

class RotationCycleTests(TestCase):
    def row(self,i,tip=5000):
        return dict(fixture_id=str(i),snapshot_sha256=str(i),league='NBA',actual=None,fixture_start_utc=tip)
    def test_selection_excludes_close_and_duplicate(self):
        self.assertEqual([r['fixture_id'] for r in eligible([self.row(1),self.row(2,1100),self.row(3),self.row(3)],1000)],['1'])
    def test_capture_once_then_next_match_and_restart(self):
        rows=[self.row(1),self.row(2)];capture=Mock(return_value='a'*64)
        with TemporaryDirectory() as tmp:
            ledger=Path(tmp)/'ledger';ledger.touch()
            cycle=RotationCycle(tmp,ledger,None,capture=capture,clock=lambda:1000)
            with patch('hybrid_engine.runtime_reports.RuntimeLedgerReports.read',return_value=dict(status='VERIFIED_LIVE_REPORT',forecasts=rows)),patch('hybrid_engine.rotation_report.records',return_value=([],{},0)):
                self.assertEqual(cycle.tick()['fixture_id'],'1')
                self.assertEqual(cycle.tick()['fixture_id'],'2')
                self.assertEqual(cycle.tick()['status'],'IDLE')
                self.assertEqual(capture.call_count,2)
            cycle=RotationCycle(tmp,ledger,None,capture=capture,clock=lambda:1000)
            def existing(*a,selector,**k):
                return ([(0,0,'p',{},r) for r in rows if r['fixture_id']==selector],{},0)
            with patch('hybrid_engine.runtime_reports.RuntimeLedgerReports.read',return_value=dict(status='VERIFIED_LIVE_REPORT',forecasts=rows)),patch('hybrid_engine.rotation_report.records',side_effect=existing):
                self.assertEqual(cycle.tick()['status'],'IDLE')
                self.assertEqual(capture.call_count,2)
    def test_failure_retries_without_starving_next(self):
        rows=[self.row(1),self.row(2)];capture=Mock(side_effect=[ValueError('SOURCE_BLOCK'), 'b'*64])
        with TemporaryDirectory() as tmp:
            ledger=Path(tmp)/'ledger';ledger.touch()
            clock=[1000]
            cycle=RotationCycle(tmp,ledger,None,capture=capture,clock=lambda:clock[0])
            with patch('hybrid_engine.runtime_reports.RuntimeLedgerReports.read',return_value=dict(status='VERIFIED_LIVE_REPORT',forecasts=rows)),patch('hybrid_engine.rotation_report.records',return_value=([],{},0)):
                r=cycle.tick();self.assertEqual(r['retry_at_utc'],1300)
                clock[0]=1300
                self.assertEqual(cycle.tick()['fixture_id'],'2')
                self.assertEqual(capture.call_count,2)

    def test_late_minutes_add_one_update_without_replacing_the_first_score(self):
        from hybrid_engine.fixture_rotation_input import SOURCE
        row=self.row(1,tip=1600)
        first=(900,900.5,'original',{},row)
        published=[first]
        minutes={}
        with TemporaryDirectory() as tmp:
            ledger=Path(tmp)/'ledger';ledger.touch()
            capture=Mock(return_value='updated')
            cycle=RotationCycle(tmp,ledger,None,capture=capture,clock=lambda:1000)
            with patch('hybrid_engine.runtime_reports.RuntimeLedgerReports.read',return_value=dict(status='VERIFIED_LIVE_REPORT',forecasts=[row])), \
                 patch('hybrid_engine.rotation_report.records',side_effect=lambda *a,**k:(list(published),{},0)), \
                 patch('hybrid_engine.fixture_rotation_input.latest_projection_pins',side_effect=lambda *a,**k:dict(minutes)):
                self.assertEqual(cycle.tick()['status'],'IDLE')
                capture.assert_not_called()
                minutes[('1','1')]=('new-minute-pin',990)
                self.assertEqual(cycle.tick()['status'],'CAPTURED_MINUTE_UPDATE')
                self.assertEqual(capture.call_args.kwargs['minute_update'],('new-minute-pin','original'))
                self.assertEqual(cycle.tick()['status'],'IDLE')
                published.append((1000,1000.5,'updated',dict(rotation_source=SOURCE),row))
                restarted=RotationCycle(tmp,ledger,None,capture=capture,clock=lambda:1000)
                self.assertEqual(restarted.tick()['status'],'IDLE')
                capture.assert_called_once()

    def test_minute_failure_identifies_target_without_blocking_next(self):
        from hybrid_engine.rotation_minutes_audit import HistoricalMinuteError
        err=HistoricalMinuteError('BOUNDED_HISTORICAL_DISPLAY_MINUTES_REQUIRED',
            dict(fixture_id='past',source={},provider_fixture_ids=['401234567']),
            dict(player_id='42',team_id='27',minutes_display='--'),'1')
        rows=[self.row(1),self.row(2)]
        capture=Mock(side_effect=[err,'b'*64])
        with TemporaryDirectory() as tmp:
            ledger=Path(tmp)/'ledger';ledger.touch()
            cycle=RotationCycle(tmp,ledger,None,capture=capture,clock=lambda:1000)
            with patch('hybrid_engine.runtime_reports.RuntimeLedgerReports.read',return_value=dict(status='VERIFIED_LIVE_REPORT',forecasts=rows)),patch('hybrid_engine.rotation_report.records',return_value=([],{},0)):
                cycle.last=cycle.tick()
                self.assertEqual(cycle.last['reason'],'BOUNDED_HISTORICAL_DISPLAY_MINUTES_REQUIRED')
                self.assertIn('Oyuncu: 42',cycle.render_status())
                self.assertIn('Engellenen hedef maç: 1',cycle.render_status())
                self.assertEqual(cycle.tick()['fixture_id'],'2')


    def test_requested_fixture_wakes_and_prioritizes_existing_rotation_worker(self):
        rows=[self.row(1),self.row(2,6000)]
        capture=Mock(return_value='a'*64)
        with TemporaryDirectory() as tmp:
            ledger=Path(tmp)/'ledger';ledger.touch()
            cycle=RotationCycle(tmp,ledger,None,capture=capture,clock=lambda:1000)
            self.assertFalse(cycle.request_fixture(self.row(3,1300)))
            self.assertTrue(cycle.request_fixture(rows[1]))
            self.assertTrue(cycle.request_event.is_set())
            with patch('hybrid_engine.runtime_reports.RuntimeLedgerReports.read',
                       return_value=dict(status='VERIFIED_LIVE_REPORT',forecasts=rows)), \
                 patch('hybrid_engine.rotation_report.records',return_value=([],{},0)):
                self.assertEqual(cycle.tick()['fixture_id'],'2')
                self.assertEqual(cycle.tick()['fixture_id'],'1')
                self.assertEqual(capture.call_count,2)
                self.assertNotIn('2',cycle.requested)
