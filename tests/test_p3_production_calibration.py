"""P3 synthetic evidence and real read-only archive integration, no live providers."""
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
import hashlib
import time
from unittest import TestCase,IsolatedAsyncioTestCase
from types import SimpleNamespace
from unittest.mock import AsyncMock,patch

import numpy as np
from hybrid_engine.production_calibration import bias_review,collect,review,render,command,collect_with_history
from hybrid_engine.runtime_reports import RuntimeLedgerReports
from tests.test_ledger_reports import fixture

NOW=int(time.time())
TARGET=dict(league='NBA',season='2026/2027',fixture_id='future')
MODEL='a'*64


def row(i,offset=4,**extra):
    g=NOW-50000+i*3000
    r=dict(TARGET,fixture_id=f'{i+1:064x}',model_digest=MODEL,model_version='V5',
        prediction_generated_at_utc=g,created_utc=g+1,first_archived_at_utc=g+2,
        fixture_start_utc=g+1000,label_available_utc=g+2000,snapshot_sha256=f'{100+i:064x}',
        prediction=[100.+4*offset,100.+4*offset],predicted_quarters=[[25.+offset]*2 for _ in range(4)],
        uncorrected_quarters=[[25.+offset]*2 for _ in range(4)],actual=[100,100],
        actual_periods=dict(home=[25]*4,away=[25]*4),winner=[.6,.1,.3])
    r.update(extra);return r


def report(rows):
    return dict(status='VERIFIED_LIVE_REPORT',scope='REGULATION_ONLY',query_read_only=True,
                research_backtests_included=False,forecasts=rows)


class P3Tests(TestCase):
    def test_first_match_measured_but_not_applied(self):
        shift,info=bias_review([row(0)],TARGET,NOW,MODEL)
        self.assertEqual(info['n'],1);self.assertFalse(info['guard_passed']);np.testing.assert_allclose(shift,0)
        r=review(report([row(0)]),NOW)
        self.assertEqual(r['verified_finals'],1);self.assertAlmostEqual(r['cohorts'][0]['winner']['brier'],1.26)
        self.assertIsNone(r['confidence_index'])

    def test_consistent_past_bias_passes_and_no_cross_fit(self):
        rows=[row(i) for i in range(4)]
        shift,info=bias_review(rows+[row(4,offset=-20,model_digest='b'*64)],TARGET,NOW,MODEL)
        self.assertEqual(info['paired'],3);self.assertTrue(info['guard_passed'])
        np.testing.assert_allclose(shift,-2.)
        self.assertLess(info['candidate']['total']['mae'],info['baseline']['total']['mae'])

    def test_period_only_bias_does_not_require_full_total_improvement(self):
        quarters=[[25.,25.],[25.,25.],[31.,29.],[19.,21.]]
        rows=[row(i,offset=0,predicted_quarters=quarters,uncorrected_quarters=quarters) for i in range(4)]
        correction,info=bias_review(rows,TARGET,NOW,MODEL)
        self.assertFalse(info['full_bias_guard_passed'])
        self.assertTrue(info['period_shape_guard_passed'])
        self.assertTrue(info['guard_passed'])
        self.assertEqual(info['correction_mode'],'PERIOD_SHAPE_ONLY')
        np.testing.assert_allclose(correction.sum(axis=0),[0.,0.],atol=1e-9)
        np.testing.assert_allclose(correction,[[0,0],[0,0],[-3,-2],[3,2]])
        self.assertLess(info['period_shape_candidate']['quarters']['mae'],info['baseline']['quarters']['mae'])
        self.assertEqual(info['period_shape_candidate']['total']['mae'],0.)
        self.assertFalse(info['probability_calibrated'])

    def test_period_shape_cannot_use_same_batch_or_other_digest(self):
        quarters=[[25.,25.],[25.,25.],[31.,29.],[19.,21.]]
        rows=[row(i,offset=0,predicted_quarters=quarters,uncorrected_quarters=quarters,
                  label_available_utc=NOW-1) for i in range(4)]
        rows.extend(row(i+5,offset=0,model_digest='b'*64,predicted_quarters=quarters,
                        uncorrected_quarters=quarters) for i in range(4))
        correction,info=bias_review(rows,TARGET,NOW,MODEL)
        self.assertEqual(info['n'],4)
        self.assertEqual(info['paired'],0)
        self.assertEqual(info['correction_mode'],'NONE')
        np.testing.assert_allclose(correction,0.)

    def test_alternating_residuals_hold(self):
        shift,info=bias_review([row(i,offset=4*(-1)**i) for i in range(6)],TARGET,NOW,MODEL)
        self.assertFalse(info['guard_passed']);np.testing.assert_allclose(shift,0.)

    def test_delayed_labels_and_ambiguous_duplicates_excluded(self):
        rows=[row(i,label_available_utc=NOW-1) for i in range(4)]
        shift,info=bias_review(rows,TARGET,NOW,MODEL)
        self.assertEqual(info['n'],4);self.assertEqual(info['paired'],0)
        r=row(4);late=row(5);late['first_archived_at_utc']=late['fixture_start_utc']-100
        _,info=bias_review(rows+[r,deepcopy(r),late,row(6,label_available_utc=NOW+1)],TARGET,NOW,MODEL)
        self.assertEqual(info['n'],4);self.assertFalse(info['guard_passed'])

    def test_old_archive_is_separate_and_read_only(self):
        with TemporaryDirectory() as tmp:
            old=Path(tmp)/'old.sqlite';fixture(old,models=2)
            current=Path(tmp)/'missing.sqlite'
            before=hashlib.sha256(old.read_bytes()).hexdigest()
            result=collect_with_history(RuntimeLedgerReports(current),(old,old,current))
            self.assertEqual(len(result['historical_archives']),1)
            self.assertEqual(result['historical_archives'][0]['leagues']['NBA']['verified_finals'],1)
            self.assertEqual(result['leagues']['NBA']['status'],'ARCHIVE_UNAVAILABLE')
            self.assertEqual(hashlib.sha256(old.read_bytes()).hexdigest(),before)
            self.assertFalse(current.exists())

    def test_native_archive_stays_byte_identical(self):
        with TemporaryDirectory() as tmp:
            path=Path(tmp)/'test.sqlite';fixture(path,models=2)
            before=hashlib.sha256(path.read_bytes()).hexdigest()
            result=collect(RuntimeLedgerReports(path));self.assertEqual(result['leagues']['NBA']['status'],'P3_REVIEW_OK')
            self.assertEqual(result['leagues']['NBA']['verified_finals'],1)
            self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(),before)
            self.assertIn('100 maç şartı yok',render(result))


class P3CommandTests(IsolatedAsyncioTestCase):
    async def test_refresh_failure_isolated_and_command_reports(self):
        class Reader:
            def read(self,league,fixture_id):
                if league=='EUROLEAGUE':raise OSError('private path')
                return report([row(0)]) if league=='NBA' else report([])
        state={'ledger_reports':Reader()};reply=AsyncMock()
        await command(SimpleNamespace(effective_message=SimpleNamespace(reply_text=reply)),SimpleNamespace(application=SimpleNamespace(bot_data=state)))
        result=state['last_p3_calibration'];self.assertEqual(result['leagues']['EUROLEAGUE']['status'],'REVIEW_UNAVAILABLE')
        self.assertEqual(result['leagues']['EUROCUP']['verified_finals'],0)
        text=''.join(v.args[0] for v in reply.await_args_list);self.assertIn('Brier',text);self.assertNotIn('private path',text)


class TelegramHistoricalCalibrationTests(IsolatedAsyncioTestCase):
    async def test_one_command_includes_historical_detail_without_archive_write(self):
        from hybrid_engine.calibration_telegram import command as detailed_command
        with TemporaryDirectory() as tmp:
            old=Path(tmp)/'old.sqlite';fixture(old,models=2)
            current=Path(tmp)/'missing.sqlite'
            before=hashlib.sha256(old.read_bytes()).hexdigest()
            state={'ledger_reports':RuntimeLedgerReports(current),'calibration_archives':(old,)}
            reply=AsyncMock()
            await detailed_command(SimpleNamespace(effective_message=SimpleNamespace(reply_text=reply)),
                SimpleNamespace(application=SimpleNamespace(bot_data=state)))
            text=''.join(v.args[0] for v in reply.await_args_list)
            self.assertIn('AYRINTILI HATA DENETİMİ',text)
            self.assertIn('Periyot | n | MAE | RMSE | Bias',text)
            self.assertIn('Kronolojik skor düzeltmesi',text)
            self.assertIn('İyileşen',text)
            self.assertIn('P3 kohort kabulü',text)
            self.assertEqual(hashlib.sha256(old.read_bytes()).hexdigest(),before)
            self.assertFalse(current.exists())
            self.assertTrue(all(len(v.args[0].encode('utf-16-le'))//2<=3200 for v in reply.await_args_list))


class AdaptiveMemoryTests(TestCase):
    def rows(self,n,**extra):
        from hybrid_engine.adaptive_learning import V5
        return [row(i,model_version=V5,**extra) for i in range(n)]
    def test_causal_policy_promotes_consistent_error(self):
        from hybrid_engine.adaptive_learning import learn
        shift,info=learn(self.rows(12),TARGET,NOW,MODEL)
        self.assertTrue(info['guard_passed'])
        self.assertGreaterEqual(info['paired'],3)
        self.assertTrue(np.all(shift<=0))
        self.assertTrue(np.any(shift<0))
        self.assertFalse(info['probability_calibrated'])
    def test_same_batch_never_promotes(self):
        from hybrid_engine.adaptive_learning import learn
        shift,info=learn(self.rows(8,label_available_utc=NOW-1),TARGET,NOW,MODEL)
        self.assertFalse(info['guard_passed'])
        self.assertEqual(info['candidate_pairs'],0)
        np.testing.assert_array_equal(shift,0)
    def test_transfer_is_shape_only_and_no_foreign_league_or_unapproved_release(self):
        from hybrid_engine.adaptive_learning import learn,V1,V5,candidates
        source=row(0,model_version=V1,model_digest='b'*64,memory_origin='DONOR')
        current=self.rows(4)
        foreign=row(6,model_version=V1,model_digest='b'*64,memory_origin='DONOR',league='EUROLEAGUE')
        unknown=row(7,model_version=V5,model_digest='c'*64,release_sha='unknown')
        extra=row(8,model_version=V1,model_digest='b'*64,memory_origin='DONOR')
        shift,info=learn(current+[source,foreign,unknown,extra],TARGET,NOW,MODEL)
        self.assertEqual(info['n'],4);self.assertEqual(info['donor_n'],1)
        self.assertFalse(info['guard_passed'])
        p=np.asarray([[25,25],[25,25],[31,29],[19,21]],dtype=float)
        opts=candidates([],[(extra,p,np.full((4,2),25.))])
        np.testing.assert_allclose(opts['SHAPE_TRANSFER'].sum(axis=0),0,atol=1e-9)
    def test_known_predecessor_admitted_unknown_not_and_target_excluded(self):
        from hybrid_engine.adaptive_learning import learn,COMPATIBLE_RELEASES,V5
        good=row(0,model_version=V5,model_digest='b'*64,release_sha=sorted(COMPATIBLE_RELEASES)[0])
        bad=row(1,model_version=V5,model_digest='b'*64,release_sha='unapproved')
        _,info=learn([good,bad],TARGET,NOW,MODEL)
        self.assertEqual(info['compatible_predecessor_n'],1)
        _,info=learn([good,bad],dict(TARGET,fixture_id=good['fixture_id']),NOW,MODEL)
        self.assertEqual(info['n'],0)


    def test_regression_guard_holds_when_errors_alternate(self):
        from hybrid_engine.adaptive_learning import learn,V5
        rows=[row(i,offset=4*(-1)**i,model_version=V5) for i in range(14)]
        shift,info=learn(rows,TARGET,NOW,MODEL)
        self.assertFalse(info['guard_passed'])
        np.testing.assert_array_equal(shift,0)


def test_europe_result_and_frozen_candidate_in_same_existing_workers(tmp_path):
    from hybrid_engine.production_results import settle_europe
    from hybrid_engine.production_calibration import european_player_review
    from live_analysis_ledger import LiveAnalysisLedger
    from tests.test_release_integration import live_payload
    from tests.test_season_archive_audit import euro,START
    from season_archive_inventory import archive_catalog
    from core.team_identity import digest
    from unittest.mock import patch
    native={'total':1,'data':[euro()]}
    with patch('time.time',return_value=NOW):
        catalog=archive_catalog(native,provider='EUROLEAGUE_LIVE',competition_code='E',season_start_year=2026,observed_at_utc=NOW-1,ingested_at_utc=NOW)
    g=catalog['payload']['fixtures'][0]
    ledger=LiveAnalysisLedger(tmp_path/'euro.sqlite')
    p=live_payload(START);p.update(league='EUROLEAGUE',fixture_id=g['canonical_id'],provider_fixture_ids=g['provider_fixture_ids'],
        home={'provider_id':'HOM'},away={'provider_id':'AWY'},scope='REGULATION_ONLY',prediction_generated_at_utc=START-1001,
        input_clocks=[dict(observed_at_utc=START-1002,ingested_at_utc=START-1002)])
    p['prediction']=dict(home=88,away=84,quarters={'home':[22]*4,'away':[21]*4},
        components={'europe_player_shadow':dict(primary_unchanged=True,active_for_primary_score=False,primary_score={'home':88,'away':84},
            shadow_score={'home':84,'away':80,'total':164},shadow_quarters={'home':[21]*4,'away':[20]*4})})
    with patch('time.time',return_value=START-1000):ledger.commit(p)
    calls=[]
    def fetch(provider,url):
        calls.append(url)
        return dict(status='DOCUMENT_RECEIVED',provider=provider,source_url=url,http_status=200,document=native,
            document_sha256=digest(native),observed_at_utc=NOW-1,ingested_at_utc=NOW)
    with patch('time.time',return_value=NOW):
        result=settle_europe(ledger,fetcher=fetch)
        assert result['EUROLEAGUE']['settled']==1 and result['EUROCUP']['due']==0 and len(calls)==1
        out=european_player_review(RuntimeLedgerReports(ledger.path),NOW+1)
        assert len(out)==1 and out[0]['n']==1
        assert out[0]['candidate']['total']['mae']<out[0]['baseline']['total']['mae']
        assert settle_europe(ledger,fetcher=fetch)['EUROLEAGUE']['settled']==0 and len(calls)==1


def test_europe_adaptive_memory_matches_native_name_to_ledger_code():
    from hybrid_engine.adaptive_learning import clean_rows,V5
    r=row(0,league='EUROLEAGUE',model_version=V5,actual=[100,100],
          actual_periods={'home':[25]*4,'away':[25]*4})
    other=row(1,league='EUROCUP',model_version=V5)
    primary,donors,conflicts=clean_rows([r,other],dict(league='EuroLeague',season=r['season'],fixture_id='future'),NOW,MODEL)
    assert len(primary)==1 and primary[0][0]['league']=='EUROLEAGUE'
    assert not donors and conflicts==0


def test_frozen_temperature_candidate_is_causal_and_never_replaces_raw():
    from hybrid_engine.causal_probability_trial import forecast_candidate,frozen_review
    from copy import deepcopy
    raw=[.6,.1,.3]
    past=[row(i) for i in range(5)]
    future=row(6,label_available_utc=NOW+1)
    other=row(7,model_digest='b'*64)
    candidate=forecast_candidate(past+[future,other],TARGET,NOW,'V5',MODEL,raw)
    assert candidate['fit_count']==5 and candidate['fit_latest_label_utc']<NOW
    assert candidate['raw']==raw and candidate['automatic_promotion'] is False
    assert abs(sum(candidate['candidate'])-1)<1e-8
    assert forecast_candidate([],TARGET,NOW,'V5',MODEL,raw)['candidate'] is None
    current=row(8,prediction_generated_at_utc=NOW,first_archived_at_utc=NOW+1,
        fixture_start_utc=NOW+1000,label_available_utc=NOW+2000,probability_candidate=candidate)
    assert frozen_review([current],NOW+3000)['n']==1
    bad=deepcopy(current);bad['probability_candidate']['fit_latest_label_utc']=NOW
    assert frozen_review([bad],NOW+3000)['n']==0
