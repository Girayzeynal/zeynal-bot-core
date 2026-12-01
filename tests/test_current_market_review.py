"""Manufactured prices/rules only; never a real bookmaker or Telegram E2E claim."""
from copy import deepcopy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import numpy as np

from core.team_identity import digest
from hybrid_engine.current_market_review import admit_odds,evaluate,CurrentReviewJournal
from hybrid_engine.current_market_render import render_batch
from hybrid_engine.decision_audit import trace_for
from hybrid_engine.decision_layer import DecisionDistribution,RuleEvidence
from hybrid_engine.distributions import gaussian_forecast
from hybrid_engine.intervals import prediction_intervals
from hybrid_engine.market_views import assess,render as old_render
from hybrid_engine.market_turkish import period,market,message
from hybrid_engine.provider_access import ProviderAccess
from hybrid_engine.provider_bridge import ProviderBridge,odds_observations,render as provider_render
from tests.test_provider_bridge import SNAPSHOT,NOW,FakeProvider,SECRET
from tests.test_provider_identity import discovery,detail


class CurrentReviewTests(unittest.TestCase):
    def setUp(self):
        self.clock=patch('time.time',return_value=NOW);self.clock.start();self.addCleanup(self.clock.stop)
        self.tmp=TemporaryDirectory();self.addCleanup(self.tmp.cleanup);self.root=Path(self.tmp.name)
        self.snap=deepcopy(SNAPSHOT);self.original=digest(self.snap)
        f=gaussian_forecast([112,109],[10,10],np.ones((4,2)),method='RQMC_HALTON')
        self.dist=DecisionDistribution(f,trace_for(self.snap))
        # This deliberately synthetic archive is separate from sealed real records.
        self.snap['intervals']=prediction_intervals(f)
        self.catalog=discovery();self.detail=detail()
        self.obs=odds_observations(self.detail,self.snap,discovery=self.catalog)[0][0]
        self.quotes=admit_odds(self.obs,self.snap,self.catalog,self.detail)

    def review(self,**kw):
        return evaluate(self.obs,self.dist,asof_utc=kw.pop('asof_utc',NOW),native_quotes=kw.pop('native_quotes',self.quotes),**kw)

    def rule(self,*,overtime=False,**changes):
        q=self.quotes[0].payload
        p=dict(format='EXPLICIT_BOOK_SETTLEMENT_V1',league=q['league'],bookmaker_id=q['bookmaker_id'],
            period=q['period'],market=q['market'],include_overtime=overtime,
            stake_rule='WHOLE_STAKE_WIN_LOSS_PUSH',tie_policy='PUSH',effective_from_utc=NOW-100,effective_until_utc=None)
        p.update(changes)
        doc=dict(status='DOCUMENT_RECEIVED',http_status=200,source_url='https://rules.synthetic.invalid/only-tests',
            observed_at_utc=NOW-1,ingested_at_utc=NOW,document=p,document_sha256=digest(p))
        return RuleEvidence.admit(doc,expected_url=doc['source_url'],trusted_document_sha256=doc['document_sha256'])

    def with_rule(self,rule):
        q=self.quotes[0].payload
        return {(q['bookmaker_id'],q['league'],q['period'],q['market']):rule}

    def batch(self,review=None):
        return CurrentReviewJournal(self.root/'decisions').record(self.snap,self.dist,[review or self.review()],decision_utc=NOW)

    def test_native_admission_replays_membership_and_keeps_600_second_cutoff(self):
        p=self.quotes[0].payload
        self.assertEqual(p['event_clock_binding']['payload']['delta_seconds'],600)
        self.assertEqual(p['event_clock_binding']['payload']['prematch_deadline_utc'],self.snap['fixture_start_utc'])
        self.assertEqual(p['native_quote_sha256'],self.obs['payload']['source']['native_quote_sha256'])

    def test_batch_admission_replays_receipt_once_and_rejects_tampered_member(self):
        from hybrid_engine.current_market_review import admit_odds_batch
        observations=odds_observations(self.detail,self.snap,discovery=self.catalog)[0]
        expected=[admit_odds(o,self.snap,self.catalog,self.detail) for o in observations]
        with patch('hybrid_engine.provider_bridge.odds_observations',wraps=odds_observations) as replay:
            actual=admit_odds_batch(observations,self.snap,self.catalog,self.detail)
            self.assertEqual(replay.call_count,1)
        self.assertEqual([[q.sha256 for q in row] for row in actual],
                         [[q.sha256 for q in row] for row in expected])
        altered=deepcopy(observations[-1])
        altered['payload']['quotes'][0]['line']+=1
        altered['sha256']=digest(altered['payload'])
        with self.assertRaisesRegex(ValueError,'NOT_IN_RECEIPTS'):
            admit_odds_batch([observations[0],altered],self.snap,self.catalog,self.detail)

    def test_changed_line_rehashed_observation_not_accepted_as_native(self):
        o=deepcopy(self.obs);o['payload']['quotes'][0]['line']+=1;o['sha256']=digest(o['payload'])
        with self.assertRaisesRegex(ValueError,'NOT_IN_RECEIPTS'):admit_odds(o,self.snap,self.catalog,self.detail)

    def test_tampered_receipt_rejected(self):
        self.detail['document']['id']='tampered'
        with self.assertRaises(ValueError):admit_odds(self.obs,self.snap,self.catalog,self.detail)

    def test_later_price_uses_current_clock_without_retiming_original_forecast(self):
        old=assess(self.obs,self.dist,asof_utc=NOW)
        new=self.review();row=new['rows'][0]
        self.assertIn('SOURCE_AVAILABLE_AFTER_ORIGINAL_FORECAST',old['reasons'])
        self.assertIn('LATER_PRICE_CURRENT_REVIEW',row['information'])
        self.assertNotIn('SOURCE_AVAILABLE_AFTER_ORIGINAL_FORECAST',row['reasons'])
        self.assertEqual(new['prediction_utc'],SNAPSHOT['prediction_generated_at_utc'])
        self.assertEqual(new['decision_utc'],NOW)
        self.assertEqual(row['status'],'SETTLEMENT_RULE_UNVERIFIED')
        self.assertNotIn('NATIVE_PRICE_EVIDENCE_REQUIRED',row['reasons'])
        self.assertFalse(new['forecast_changed']);self.assertFalse(new['eligible_for_original_forecast_metrics'])

    def test_missing_rules_never_invent_ev_or_confidence(self):
        r=self.review();row=r['rows'][0]
        self.assertIsNone(row['expected_value']);self.assertIsNone(row['raw_contract_probabilities'])
        self.assertIsNone(row['confidence_index']);self.assertIsNone(row['recommended_direction'])
        self.assertFalse(r['selection_enabled']);self.assertEqual(r['calibration_status'],'NOT_CALIBRATED')
        self.assertAlmostEqual(sum(row['conditional_regulation_probabilities'].values()),1)

    def test_price_benchmarks_are_not_event_probabilities(self):
        b=self.review()['rows'][0]['price_benchmarks']
        self.assertAlmostEqual(b['break_even_conditional_on_no_push']['over'],1/1.95)
        self.assertTrue(b['not_true_event_probabilities']);self.assertFalse(b['settlement_scope_verified'])

    def test_missing_native_quote_blocks_raw_ev_even_with_synthetic_rule(self):
        r=self.review(native_quotes=[],rules=self.with_rule(self.rule()))['rows'][0]
        self.assertEqual(r['status'],'NATIVE_PRICE_EVIDENCE_REQUIRED');self.assertIsNone(r['expected_value'])

    def test_wrong_native_bookmaker_or_clock_is_rejected(self):
        from hybrid_engine.decision_layer import QuoteEvidence
        for k,v in [('bookmaker_id','OTHER'),('observed_at_utc',NOW-1),('observation_sha256','f'*64)]:
            p=dict(self.quotes[0].payload,**{k:v});q=QuoteEvidence(p,digest(p))
            with self.subTest(k=k),self.assertRaisesRegex(ValueError,'NATIVE_SCOPE_CONFLICT'):self.review(native_quotes=[q])

    def test_synthetic_verified_regulation_rule_permits_only_raw_math(self):
        r=self.review(rules=self.with_rule(self.rule()));row=r['rows'][0];mass=row['raw_contract_probabilities']
        self.assertIsNotNone(row['expected_value']);self.assertTrue(row['price_benchmarks']['settlement_scope_verified'])
        self.assertAlmostEqual(row['expected_value']['over'],mass['over']*.95-mass['under'])
        self.assertIsNone(row['calibrated_probabilities']);self.assertIsNone(r['confidence_index'])
        self.assertFalse(r['selection_enabled']);self.assertIn('NO_APPROVED_DISJOINT_CALIBRATION',row['reasons'])

    def test_verified_ot_rule_without_ot_samples_is_blocked(self):
        row=self.review(rules=self.with_rule(self.rule(overtime=True)))['rows'][0]
        self.assertEqual(row['status'],'NO_VERIFIED_OVERTIME_SIMULATION_PATHS');self.assertIsNone(row['expected_value'])

    def test_scheduled_team_archive_requires_native_contract_and_uses_prepared_distribution(self):
        from types import SimpleNamespace
        from hybrid_engine.provider_bridge import nba_provider_panel
        from hybrid_engine.assessment_selection import AssessmentReference
        pin='a'*64
        snapshot=dict(self.snap,parameter_fit_cutoff_utc=NOW-3600)
        evaluation=dict(snapshot,current_assessment_sha256=pin,linked_original_snapshot_sha256=digest(snapshot),
                        record_type='CURRENT_RESEARCH_ASSESSMENT_V1')
        distribution=DecisionDistribution(self.dist.forecast,trace_for(evaluation))
        obs=odds_observations(self.detail,snapshot,discovery=self.catalog)[0]
        source=dict(status='CURRENT_OBSERVATIONS_NOT_HISTORICAL_FORECAST_INPUTS',
                    configuration={'THE_ODDS_API':'CONFIGURED_NOT_TESTED'},providers={'THE_ODDS_API':dict(
            observations=obs,discovery_source_pin=digest(self.catalog),source_pin=digest(self.detail))})
        books={}
        bridge=ProviderBridge(ProviderAccess({}),self.root/'native',rule_book=SimpleNamespace(rules=lambda _:books))
        bridge.assessments=object()
        bridge._save(self.catalog);bridge._save(self.detail)
        args=dict(structured=True,source_report=source,assessment_reference=AssessmentReference('p:1',pin),
                  require_contract=True,prepared_assessment=(evaluation,distribution),prematch_deadline=NOW+30)
        view=nba_provider_panel(snapshot,None,bridge,**args)
        self.assertEqual(view['market_review_status'],'NO_NATIVE_SETTLEMENT_MATCH')
        self.assertFalse(list((self.root/'current-market-reviews').rglob('review-*.json')))
        books.update(self.with_rule(self.rule()))
        view=nba_provider_panel(snapshot,None,bridge,**args)
        self.assertEqual(view['market_review_status'],'REVIEW_ARCHIVED')
        self.assertEqual(len(list((self.root/'current-market-reviews').rglob('market-commit-*.json'))),1)

    def test_rotation_uses_its_archived_overtime_with_a_matched_native_rule(self):
        import os
        from types import SimpleNamespace
        from hybrid_engine.boxes import publish_json
        from hybrid_engine.overtime_market_input import prepare
        from hybrid_engine.rotation_direction_evidence import audit,capture,build
        from hybrid_engine.rotation_joint import simulate
        from hybrid_engine.rotation_premium import native_comparison
        from tests.test_overtime_research import cohort

        rule=self.rule(overtime=True)
        bridge=ProviderBridge(ProviderAccess({}),self.root/'prices',
            rule_book=SimpleNamespace(rules=lambda at:self.with_rule(rule)))
        bridge._save(self.catalog);bridge._save(self.detail)
        quarters=[[25,25]]*4
        pool=[dict(errors=np.full((4,2),offset).tolist()) for offset in (-1,1)]
        sim,paths=simulate(quarters,pool,with_paths=True)
        pool_pin=digest(pool)
        publish_json(self.root/('joint-pool-'+pool_pin+'.json'),dict(payload=pool,sha256=pool_pin))
        row=dict(fixture_id=self.snap['fixture_id'],league='NBA',season=self.snap['season'],
            fixture_start_utc=self.snap['fixture_start_utc'],snapshot_sha256=digest(self.snap))
        p=dict(simulation=sim,residual_pool_sha256=pool_pin,original_snapshot_sha256=digest(self.snap),
            fixture_start_utc=row['fixture_start_utc'],calibrated=False,forecast_changed=False,production_enabled=False)
        raw=(NOW,NOW,'a'*64,p,row)
        args=(raw,self.snap,bridge,digest(self.catalog),digest(self.detail),NOW)
        self.assertEqual(build(*args,folder=self.root)['rows'][0]['status'],'OVERTIME_MODEL_UNAVAILABLE')
        with patch('hybrid_engine.overtime_market_input.earliest_rows',return_value=(cohort(NOW),1,0)):
            p['overtime_research']=prepare(None,self.snap,paths,asof_utc=NOW,cache={})
        with patch('hybrid_engine.rotation_premium.replay_full_with_overtime',side_effect=ValueError('damaged sample')):
            unavailable=build(*args,folder=self.root,presentation=True)['rows'][0]
        self.assertEqual(unavailable['status'],'OVERTIME_MODEL_UNAVAILABLE')
        self.assertNotIn('raw_contract_probabilities',unavailable)
        market=build(*args,folder=self.root,presentation=True)['rows'][0]
        self.assertEqual(market['status'],'VERIFIED_OVERTIME_POINT_DIRECTION')
        self.assertGreater(market['point_mean'],sim['markets']['FULL']['total']['mean'])
        self.assertAlmostEqual(sum(market['raw_contract_probabilities'].values()),1.)
        summary,pages,_=native_comparison(raw,[market],NOW,paths)
        self.assertIn('uzatma dahil',summary)
        self.assertIn('Ham simülasyon',pages[-1])
        row['actual']=None
        self.assertEqual(capture(self.root,raw,self.snap,bridge,
            native_pins=(digest(self.catalog),digest(self.detail))),'CAPTURED_DIRECTION_OBSERVATION')
        for path in (*self.root.glob('rotation-direction-*.json'),*self.root.glob('direction-commit-*.json')):
            os.utime(path,(NOW,NOW))
        completed=row['fixture_start_utc']+3600
        row.update(actual=[100,100],actual_periods=dict(home=[25]*4+[14],away=[25]*4+[13]),
            final_with_ot=[114,113],label_available_utc=completed)
        with patch('hybrid_engine.player_inputs.load_snapshot',return_value=self.snap):
            measured=audit(self.root,[raw],completed,bridge=bridge)
            rate=measured['market_rates'][0]
            self.assertEqual(rate['outcomes'],{'WIN':1})
            prices=market['prices']
            expected_paired=int(prices['under']!=prices['over'])
            self.assertEqual(rate['paired'],expected_paired)
            self.assertEqual(rate['rotation_hits'],expected_paired)
            self.assertEqual(rate['market_hits'],int(prices['over']<prices['under']))
            row['final_with_ot']=[114,100]
            denied=audit(self.root,[raw],completed,bridge=bridge)
            self.assertEqual(denied['excluded'],{'ROTATION_NATIVE_FINAL_SCORE_CONFLICT':1})
            self.assertEqual(denied['market_rates'],[])

    def test_rule_for_other_book_or_future_effective_date_not_accepted(self):
        for c in [dict(bookmaker_id='OTHER'),dict(effective_from_utc=NOW+1),dict(effective_until_utc=NOW)]:
            with self.subTest(c=c):
                row=self.review(rules=self.with_rule(self.rule(**c)))['rows'][0]
                self.assertIn('RULE_SCOPE_OR_TIME_CONFLICT',row['reasons']);self.assertIsNone(row['expected_value'])

    def test_rule_pin_tampering_refused(self):
        r=self.rule();r.payload['include_overtime']=True
        with self.assertRaisesRegex(ValueError,'RULE_PIN'):self.review(rules=self.with_rule(r))

    def test_stale_price_and_publisher_clocks_block_current_ev(self):
        with patch('time.time',return_value=NOW+301):row=self.review(asof_utc=NOW+301)['rows'][0]
        self.assertIn('STALE_AT_DECISION_TIME',row['reasons'])
        self.assertIn('STALE_PUBLISHER_PRICE_AT_DECISION_TIME',row['reasons']);self.assertIsNone(row['expected_value'])

    def test_before_forecast_and_future_review_clocks_refused(self):
        for ts in [SNAPSHOT['prediction_generated_at_utc']-1,NOW+1,True]:
            with self.subTest(ts=ts),self.assertRaisesRegex(ValueError,'TIME_INVALID'):self.review(asof_utc=ts)

    def test_earliest_official_start_blocks_current_decision(self):
        start=self.snap['fixture_start_utc']
        with patch('time.time',return_value=start):row=self.review(asof_utc=start)['rows'][0]
        self.assertIn('POST_TIPOFF_ARCHIVE_REVIEW_ONLY',row['reasons']);self.assertIsNone(row['expected_value'])

    def test_integer_push_is_not_lost_in_ev_or_break_even(self):
        d=deepcopy(self.detail)
        for o in d['document']['bookmakers'][0]['markets'][0]['outcomes']:o['point']=221
        d['document_sha256']=digest(d['document']);self.obs=odds_observations(d,self.snap,discovery=self.catalog)[0][0]
        self.quotes=admit_odds(self.obs,self.snap,self.catalog,d)
        row=self.review(rules=self.with_rule(self.rule()))['rows'][0];m=row['raw_contract_probabilities']
        self.assertGreater(m['push'],0)
        self.assertAlmostEqual(row['expected_value']['over'],m['over']*.95-m['under'])
        self.assertAlmostEqual(row['break_even_unconditional_win_probability']['over'],(1-m['push'])/1.95)

    def test_no_edge_does_not_hide_raw_numeric_forecast_or_tilt(self):
        d=deepcopy(self.detail)
        for o in d['document']['bookmakers'][0]['markets'][0]['outcomes']:o['price']=1.01
        d['document_sha256']=digest(d['document']);self.obs=odds_observations(d,self.snap,discovery=self.catalog)[0][0]
        self.quotes=admit_odds(self.obs,self.snap,self.catalog,d)
        r=self.review(rules=self.with_rule(self.rule()));row=r['rows'][0]
        self.assertEqual(row['status'],'NO_EDGE');self.assertLessEqual(max(row['expected_value'].values()),0)
        text=render_batch(self.batch(r));self.assertIn('NO_EDGE',text);self.assertIn('Ham normal süre:',text)
        self.assertIn('Model eğilimi (öneri değil):',text);self.assertIsNone(row['recommended_direction'])

    def test_quarter_asian_line_not_treated_as_simple_whole_stake(self):
        d=deepcopy(self.detail)
        for o in d['document']['bookmakers'][0]['markets'][0]['outcomes']:o['point']=221.25
        d['document_sha256']=digest(d['document']);self.obs=odds_observations(d,self.snap,discovery=self.catalog)[0][0]
        self.quotes=admit_odds(self.obs,self.snap,self.catalog,d)
        row=self.review(rules=self.with_rule(self.rule()))['rows'][0]
        self.assertIn('SPLIT_STAKE_ASIAN_QUARTER_LINE_UNSUPPORTED',row['reasons']);self.assertIsNone(row['expected_value'])

    def test_batch_has_actual_record_time_and_preserves_forecast_digest(self):
        before=digest(self.snap);batch=self.batch();p=batch['payload']
        self.assertEqual(p['original_snapshot_sha256'],before);self.assertEqual(digest(self.snap),before)
        self.assertEqual(p['recorded_at_utc'],NOW);self.assertEqual(p['record_class'],'PREGAME_CURRENT_REVIEW')
        self.assertFalse(p['eligible_for_current_prematch_metrics']);self.assertFalse(p['eligible_for_original_forecast_metrics'])
        self.assertEqual(batch['sha256'],digest(p))

    def test_identical_current_decision_is_idempotent_not_rearchived(self):
        first=self.batch();files={p:p.read_bytes() for p in (self.root/'decisions').iterdir()}
        with patch('time.time',return_value=NOW+1):second=self.batch(self.review())
        self.assertEqual(first,second);self.assertEqual(files,{p:p.read_bytes() for p in files})

    def test_corrupt_current_record_fails_without_overwriting(self):
        self.batch();path=next((self.root/'decisions').glob('*.json'));path.write_text('{}');before=path.read_bytes()
        with self.assertRaises((ValueError,KeyError)):self.batch()
        self.assertEqual(path.read_bytes(),before)

    def test_actual_record_after_start_is_never_prematch(self):
        r=self.review()
        with patch('time.time',return_value=self.snap['fixture_start_utc']):batch=self.batch(r)
        self.assertEqual(batch['payload']['record_class'],'POST_TIPOFF_REVIEW_ONLY')
        self.assertIn('yeni maç öncesi karar sayılmaz',render_batch(batch))

    def test_changed_sample_paths_do_not_enter_archive(self):
        self.snap['intervals']['sample_sha256']='f'*64
        with self.assertRaisesRegex(ValueError,'SAMPLE_PIN'):self.batch()
        self.assertFalse((self.root/'decisions').exists())

    def test_other_fixture_or_decision_cannot_enter_same_batch(self):
        for k,v in [('decision_utc',NOW-1),('model_digest','f'*64)]:
            r=self.review();r[k]=v
            with self.subTest(k=k),self.assertRaisesRegex(ValueError,'BATCH_SCOPE'):self.batch(r)

    def test_symlinked_journal_directory_refused(self):
        target=self.root/'actual';target.mkdir();link=self.root/'link';link.symlink_to(target,target_is_directory=True)
        with self.assertRaises(ValueError):CurrentReviewJournal(link)

    def test_disk_error_is_not_a_successful_archive_write(self):
        with patch('hybrid_engine.current_market_review.publish_json',side_effect=OSError('synthetic disk full')):
            with self.assertRaises(OSError):self.batch()
        self.assertFalse(list((self.root/'decisions').glob('review-*.json')))

    def test_journal_rolls_over_full_legacy_without_deleting_old_records(self):
        from hybrid_engine.current_market_review import fixture_journal_directory
        directory=self.root/'decisions';directory.mkdir()
        for i in range(256):(directory/f'review-{i:064x}.json').write_text('{}')
        before={p:p.read_bytes() for p in directory.glob('review-*.json')}
        first=self.batch()
        segment=fixture_journal_directory(directory,self.snap['league'],self.snap['fixture_id'])
        self.assertEqual(len(list(segment.glob('review-*.json'))),1)
        self.assertEqual(before,{p:p.read_bytes() for p in directory.glob('review-*.json')})
        self.assertEqual(first,self.batch())

    def test_full_fixture_segment_refuses_without_deleting(self):
        from hybrid_engine.current_market_review import fixture_journal_directory
        segment=fixture_journal_directory(self.root/'decisions',self.snap['league'],self.snap['fixture_id'])
        segment.mkdir(parents=True)
        for i in range(256):(segment/f'review-{i:064x}.json').write_text('{}')
        with self.assertRaisesRegex(ValueError,'STORAGE_BUDGET'):self.batch()
        self.assertEqual(len(list(segment.glob('review-*.json'))),256)

    def test_invalid_optional_rule_manifest_preserves_raw_native_review(self):
        from types import SimpleNamespace
        from unittest.mock import Mock
        from hybrid_engine.settlement_rules import evaluate_bound
        bridge=SimpleNamespace(rule_book=SimpleNamespace(rules=Mock(side_effect=ValueError('RULE_PIN'))))
        r=evaluate_bound(bridge,self.obs,self.dist,self.snap,asof_utc=NOW,native_quotes=self.quotes)
        q=r['rows'][0]
        self.assertIn('CONFIGURED_SETTLEMENT_RULES_INVALID',q['reasons'])
        self.assertAlmostEqual(sum(q['conditional_regulation_probabilities'].values()),1.)
        self.assertIsNone(q['expected_value'])
        self.assertIsNone(q['confidence_index'])
        self.assertFalse(r['selection_enabled'])

    def test_journal_does_not_write_sqlite_or_other_existing_files(self):
        existing=self.root/'research.sqlite';existing.write_bytes(b'SYNTHETIC_SENTINEL_NOT_A_DATABASE')
        before=existing.read_bytes();self.batch()
        self.assertEqual(existing.read_bytes(),before)
        self.assertEqual({p.suffix for p in (self.root/'decisions').iterdir()},{'.json'})

    def test_wrong_original_trace_is_rejected_before_file_write(self):
        self.dist.trace['prediction_utc']-=1
        with self.assertRaisesRegex(ValueError,'ORIGINAL_TRACE_PIN'):self.batch()
        self.assertFalse((self.root/'decisions').exists())

    def test_four_real_brand_spellings_preserved_in_turkish_rows(self):
        for brand in ('FanDuel','BetOnline.ag','LowVig.ag','DraftKings'):
            r=self.review();r['bookmaker']['name']=brand;batch=self.batch(r);text=render_batch(batch)
            self.assertIn('Bahis platformu: '+brand,text)
            self.assertIn('Oran sağlayıcısı: The Odds API',text)
            self.assertIn('Maçın tamamı · Toplam sayı · 221.5',text)
            self.assertIn('Ödeme ve uzatma kuralı doğrulanmadı',text)
            self.assertNotIn('SETTLEMENT_RULE_UNVERIFIED',text)
            self.assertIn('NOT_CALIBRATED',text);self.assertIn('Karar SHA:',text)

    def test_legacy_archive_render_is_turkish_without_changing_machine_keys(self):
        v=assess(self.obs,self.dist,asof_utc=NOW);before=digest(v);text=old_render(v)
        self.assertIn('Maçın tamamı · Toplam sayı',text);self.assertNotIn('FULL · TOTAL',text)
        self.assertIn('Fiyat ilk tahminden sonra alındı',text);self.assertEqual(digest(v),before)

    def test_every_supported_period_and_market_has_turkish_label(self):
        for p in ('FULL','1Q','2Q','3Q','4Q','1H','2H'):self.assertNotIn('doğrulanamadı',period(p))
        for m in ('TOTAL','HOME','AWAY','HOME_HANDICAP','WINNER'):self.assertNotIn('doğrulanamadı',market(m))
        self.assertEqual(message('UNKNOWN'),'Doğrulama tamamlanamadı')

    def test_provider_receipt_loader_rejects_traversal_and_changed_content(self):
        bridge=ProviderBridge(ProviderAccess({}),self.root/'receipts')
        pin=bridge._save(self.detail);self.assertEqual(bridge.read_receipt(pin),self.detail)
        with self.assertRaises(ValueError):bridge.read_receipt('../secret')
        p=bridge.root/('provider-'+pin+'.json');p.write_text(json.dumps(dict(payload={},sha256=pin)))
        with self.assertRaisesRegex(ValueError,'PIN_CONFLICT'):bridge.read_receipt(pin)

    def test_provider_receipt_symlink_never_read(self):
        b=ProviderBridge(ProviderAccess({}),self.root/'receipts');b.root.mkdir()
        native=self.root/'elsewhere.json';native.write_text('{}');pin='f'*64
        (b.root/('provider-'+pin+'.json')).symlink_to(native)
        with self.assertRaises(ValueError):b.read_receipt(pin)

    def test_provider_status_translates_but_report_codes_stay_unchanged(self):
        b=ProviderBridge(ProviderAccess({'THE_ODDS_API':SECRET},getter=FakeProvider(),clock=lambda:NOW),self.root/'providers',clock=lambda:NOW)
        report=b.collect(self.snap);before=digest(report);text=provider_render(report)
        self.assertIn('The Odds API: Gerçek fiyatlar alındı',text);self.assertEqual(before,digest(report))
        self.assertEqual(report['providers']['THE_ODDS_API']['status'],'OBSERVED_RULES_AND_CALIBRATION_PENDING')

    def test_prematch_market_direction_exact_capture_and_verified_rule(self):
        from hybrid_engine.market_direction_results import audit_batch
        from types import SimpleNamespace
        rule=self.rule();rules=self.with_rule(rule)
        bridge=ProviderBridge(ProviderAccess({}),self.root/'receipts',
                              rule_book=SimpleNamespace(rules=lambda at:rules))
        bridge._save(self.catalog);bridge._save(self.detail)
        r=self.review(rules=rules)
        directory=self.root/'decisions'
        w=CurrentReviewJournal(directory).record(self.snap,self.dist,[r],decision_utc=NOW,native_context=self.snap)
        path=directory/('review-'+w['manifest_sha256']+'.json')
        start=self.snap['fixture_start_utc']
        label=dict(league=self.snap['league'],season=self.snap['season'],fixture_id=self.snap['fixture_id'],
            fixture_start_utc=start,snapshot_sha256=digest(self.snap),intervals=self.snap['intervals'],
            prediction_generated_at_utc=self.snap['prediction_generated_at_utc'],
            first_archived_at_utc=self.snap['prediction_generated_at_utc']+1,
            model_digest=self.snap['model_digest'],
            label_available_utc=start+3600,actual=[120,100],final_with_ot=[120,100],
            actual_periods=dict(home=[30]*4,away=[25]*4))
        with patch('time.time',return_value=start+4000):
            rows,excluded=audit_batch(path,bridge,[label])
            self.assertEqual(len(rows),1)
            self.assertEqual(rows[0]['group'][4],'TOTAL')
            self.assertFalse(rows[0]['group'][5])
            # Replaying at actual postgame time does not weaken live admission.
            with self.assertRaises(ValueError):
                admit_odds(self.obs,self.snap,self.catalog,self.detail)
            bridge.rule_book=SimpleNamespace(rules=lambda at:{})
            rows,excluded=audit_batch(path,bridge,[label])
            self.assertEqual(rows,[]);self.assertEqual(excluded['SETTLEMENT_RULE_UNVERIFIED'],1)
            bridge.rule_book=SimpleNamespace(rules=lambda at:self.with_rule(self.rule(overtime=True)))
            rows,excluded=audit_batch(path,bridge,[label])
            self.assertEqual(rows,[]);self.assertEqual(excluded['SETTLEMENT_RULE_SCOPE_OR_PIN_MISMATCH'],1)
            with self.assertRaisesRegex(ValueError,'FINAL_OR_ORIGINAL_MISSING'):
                audit_batch(path,bridge,[])
        # No postgame recovery of the original publication witness.
        witness=directory/('market-commit-'+w['manifest_sha256']+'.json')
        witness.unlink()
        self.assertEqual(CurrentReviewJournal(directory).record(self.snap,self.dist,[r],
            decision_utc=NOW,native_context=self.snap),w)
        self.assertFalse(witness.exists())
        with patch('time.time',return_value=start+4000),self.assertRaisesRegex(ValueError,'DURABLE_COMMIT_MISSING'):
            audit_batch(path,bridge,[label])

    def test_market_decision_commit_at_five_minute_boundary_is_not_eligible(self):
        r=self.review();directory=self.root/'decisions'
        # The writer must classify using the clock after the durable write.
        cutoff=self.snap['fixture_start_utc']-300
        from hybrid_engine.boxes import publish_json as original_publish
        clock=[NOW]
        def publish(path,value):
            original_publish(path,value)
            if path.name.startswith('review-'):clock[0]=cutoff
        with patch('time.time',side_effect=lambda:clock[0]),patch('hybrid_engine.current_market_review.publish_json',side_effect=publish):
            w=CurrentReviewJournal(directory).record(self.snap,self.dist,[r],decision_utc=NOW,native_context=self.snap)
        p=json.loads((directory/('market-commit-'+w['manifest_sha256']+'.json')).read_text())['payload']
        self.assertFalse(p['eligible'])
        self.assertEqual(p['completed_at_utc'],cutoff)

    def test_direction_report_regulation_push_and_overtime_are_separate(self):
        from hybrid_engine.market_direction_results import audit_batch
        from hybrid_engine.decision_layer import DecisionDistribution
        from types import SimpleNamespace
        detail=deepcopy(self.detail)
        detail['source_url']=detail['source_url'].replace('markets=totals','markets=h2h')
        market=detail['document']['bookmakers'][0]['markets'][0]
        market['key']='h2h'
        market['outcomes']=[dict(name=self.snap['home']['official_name'],price=1.8),
                            dict(name=self.snap['away']['official_name'],price=2.05)]
        detail['document_sha256']=digest(detail['document'])
        self.obs=odds_observations(detail,self.snap,discovery=self.catalog)[0][0]
        self.quotes=admit_odds(self.obs,self.snap,self.catalog,detail)
        bridge=ProviderBridge(ProviderAccess({}),self.root/'receipts',
                              rule_book=SimpleNamespace(rules=lambda at:{}))
        bridge._save(self.catalog);bridge._save(detail)
        start=self.snap['fixture_start_utc']
        result=dict(league=self.snap['league'],season=self.snap['season'],fixture_id=self.snap['fixture_id'],
            fixture_start_utc=start,snapshot_sha256=digest(self.snap),intervals=self.snap['intervals'],
            model_digest=self.snap['model_digest'],
            prediction_generated_at_utc=self.snap['prediction_generated_at_utc'],
            first_archived_at_utc=self.snap['prediction_generated_at_utc']+1,
            label_available_utc=start+3600,actual=[100,100],final_with_ot=[110,105],
            actual_periods=dict(home=[25]*4+[10],away=[25]*4+[5]))
        for include_ot in (False,True):
            rule=self.rule(overtime=include_ot);rules=self.with_rule(rule)
            distribution=self.dist
            if include_ot:
                reg=self.dist.paths.sum(axis=1)
                ot=np.zeros((len(reg),2),dtype=np.int64)
                ot[reg[:,0]==reg[:,1],0]=1
                distribution=DecisionDistribution(self.dist.forecast,self.dist.trace,overtime_paths=ot)
            review=evaluate(self.obs,distribution,asof_utc=NOW,native_quotes=self.quotes,rules=rules)
            from hybrid_engine.market_direction_ui import cards, render
            card,=cards(review,distribution.forecast,tipoff_utc=start,fixture_id=self.snap['fixture_id'])
            self.assertIs(card['contract']['includes_overtime'],include_ot)
            scope='uzatma dahil' if include_ot else 'normal süre'
            self.assertIn(f'Kuralı eşleşmiş ham ödeme ({scope})',render(card))
            directory=self.root/('ot' if include_ot else 'reg')
            w=CurrentReviewJournal(directory).record(self.snap,distribution,[review],
                decision_utc=NOW,native_context=self.snap)
            path=directory/('review-'+w['manifest_sha256']+'.json')
            bridge.rule_book=SimpleNamespace(rules=lambda at:rules)
            with patch('time.time',return_value=start+4000):
                rows,_=audit_batch(path,bridge,[result])
            self.assertEqual(len(rows),1)
            self.assertEqual(rows[0]['group'][4],'WINNER')
            self.assertEqual(rows[0]['group'][5],include_ot)
            self.assertEqual(rows[0]['outcome'],('WIN' if rows[0]['direction']=='over' else 'LOSS') if include_ot else 'PUSH')

    def test_market_report_refuses_rehashed_quote_or_contract_probability_mutation(self):
        from hybrid_engine.market_direction_results import audit_batch
        from types import SimpleNamespace
        rule=self.rule();rules=self.with_rule(rule)
        bridge=ProviderBridge(ProviderAccess({}),self.root/'receipts',
                              rule_book=SimpleNamespace(rules=lambda at:rules))
        bridge._save(self.catalog);bridge._save(self.detail)
        r=self.review(rules=rules)
        directory=self.root/'decisions'
        w=CurrentReviewJournal(directory).record(self.snap,self.dist,[r],decision_utc=NOW,native_context=self.snap)
        start=self.snap['fixture_start_utc']
        label=dict(league=self.snap['league'],season=self.snap['season'],fixture_id=self.snap['fixture_id'],
            fixture_start_utc=start,snapshot_sha256=digest(self.snap),intervals=self.snap['intervals'],
            model_digest=self.snap['model_digest'],
            prediction_generated_at_utc=self.snap['prediction_generated_at_utc'],
            first_archived_at_utc=self.snap['prediction_generated_at_utc']+1,
            label_available_utc=start+3600,actual=[120,100],final_with_ot=[120,100],
            actual_periods=dict(home=[30]*4,away=[25]*4))
        # Rehash every wrapper, including the commit witness: a self-consistent
        # local hash alone is not proof of native quote membership or sample math.
        for field,change,reason in (
            ('prices',dict(under=1.01,over=3.0),'PRICE_CAPTURE_QUOTE_MISMATCH'),
            ('raw_contract_probabilities',dict(under=1.,push=0.,over=0.),'CONTRACT_PROBABILITY_REPLAY_MISMATCH')):
            p=deepcopy(w['payload']);p['reviews'][0]['rows'][0][field]=change
            key=digest({k:v for k,v in p.items() if k not in
                ('recorded_at_utc','record_class','eligible_for_current_prematch_metrics')})
            forged=dict(payload=p,sha256=digest(p),manifest_sha256=key)
            path=directory/('review-'+key+'.json');path.write_text(json.dumps(forged))
            proof=dict(format='CURRENT_MARKET_DURABLE_COMMIT_V1',batch_sha256=forged['sha256'],
                       manifest_sha256=key,completed_at_utc=NOW,eligible=True)
            (directory/('market-commit-'+key+'.json')).write_text(json.dumps(dict(payload=proof,sha256=digest(proof))))
            with patch('time.time',return_value=start+4000):
                rows,excluded=audit_batch(path,bridge,[label])
            self.assertEqual(rows,[])
            self.assertEqual(excluded[reason],1)

    def test_market_pending_final_never_counts_as_settled(self):
        from hybrid_engine.market_direction_results import audit,render
        from types import SimpleNamespace
        rules=self.with_rule(self.rule())
        bridge=ProviderBridge(ProviderAccess({}),self.root/'receipts',
                              rule_book=SimpleNamespace(rules=lambda at:rules))
        bridge._save(self.catalog);bridge._save(self.detail)
        directory=self.root/'current-market-reviews'
        CurrentReviewJournal(directory).record(self.snap,self.dist,[self.review(rules=rules)],
                                               decision_utc=NOW,native_context=self.snap)
        label=dict(league=self.snap['league'],season=self.snap['season'],fixture_id=self.snap['fixture_id'],
            fixture_start_utc=self.snap['fixture_start_utc'],snapshot_sha256=digest(self.snap),
            intervals=self.snap['intervals'],model_digest=self.snap['model_digest'],
            prediction_generated_at_utc=self.snap['prediction_generated_at_utc'],
            first_archived_at_utc=self.snap['prediction_generated_at_utc']+1,actual=None)
        reports={self.snap['league']:dict(status='VERIFIED_LIVE_REPORT',forecasts=[label])}
        pending=audit(self.root,reports,bridge=bridge)
        self.assertEqual(pending['native_context_batches'],1)
        self.assertEqual(pending['pending_final_fixtures'],1)
        self.assertEqual(pending['pending_final_directions'],1)
        self.assertEqual(pending['independent_fixtures'],0)
        self.assertEqual(pending['groups'],[])
        self.assertIn('FINAL bekleyen maç: 1',render(self.root,reports,bridge=bridge))
        bridge.rule_book=SimpleNamespace(rules=lambda at:{})
        blocked=audit(self.root,reports,bridge=bridge)
        self.assertEqual(blocked['pending_final_fixtures'],0)
        self.assertEqual(blocked['excluded']['SETTLEMENT_RULE_UNVERIFIED'],1)
        self.assertEqual(blocked['independent_fixtures'],0)
        scope=blocked['contract_coverage'][0]
        self.assertEqual(scope['scope'],[self.snap['league'],self.snap['season'],
            self.quotes[0].payload['bookmaker_id'],'FULL','TOTAL'])
        self.assertEqual(scope['fixture_counts'],{'SETTLEMENT_RULE_UNVERIFIED':1})
        self.assertEqual(pending['contract_coverage'][0]['fixture_counts'],{'CONTRACT_REPLAY_VERIFIED':1})
        # A broken rule manifest cannot hide the independently replayed quote scope.
        def invalid(at):raise ValueError('RULE_MANIFEST_TRUSTED_PIN')
        bridge.rule_book=SimpleNamespace(rules=invalid)
        bad=audit(self.root,reports,bridge=bridge)
        self.assertEqual(bad['excluded']['CONFIGURED_SETTLEMENT_RULES_INVALID'],1)
        self.assertEqual(bad['contract_coverage'][0]['fixture_counts'],{'CONFIGURED_SETTLEMENT_RULES_INVALID':1})
        self.assertEqual(bad['groups'],[])
        bridge.rule_book=SimpleNamespace(rules=lambda at:rules)
        start=label['fixture_start_utc']
        label.update(label_available_utc=start+3600,actual=[120,100],final_with_ot=[120,100],
                     actual_periods=dict(home=[30]*4,away=[25]*4))
        with patch('time.time',return_value=start+4000):
            final=audit(self.root,reports,bridge=bridge)
        self.assertEqual(final['pending_final_fixtures'],0)
        self.assertEqual(final['independent_fixtures'],1)
        self.assertEqual(final['groups'][0]['group'][7],self.snap['model_digest'])
        self.assertEqual(final['groups'][0]['group'][8],next(iter(rules.values())).sha256)

    def test_overtime_rule_without_paths_has_specific_blocker_and_no_outcome(self):
        from hybrid_engine.market_direction_results import audit_batch
        from types import SimpleNamespace
        rules=self.with_rule(self.rule(overtime=True))
        bridge=ProviderBridge(ProviderAccess({}),self.root/'receipts',
                              rule_book=SimpleNamespace(rules=lambda at:rules))
        bridge._save(self.catalog);bridge._save(self.detail)
        directory=self.root/'decisions'
        w=CurrentReviewJournal(directory).record(self.snap,self.dist,[self.review(rules=rules)],
                                                decision_utc=NOW,native_context=self.snap)
        label=dict(league=self.snap['league'],season=self.snap['season'],fixture_id=self.snap['fixture_id'],
            fixture_start_utc=self.snap['fixture_start_utc'],snapshot_sha256=digest(self.snap),
            intervals=self.snap['intervals'],model_digest=self.snap['model_digest'],
            prediction_generated_at_utc=self.snap['prediction_generated_at_utc'],
            first_archived_at_utc=self.snap['prediction_generated_at_utc']+1,actual=None)
        coverage=set()
        rows,excluded=audit_batch(directory/('review-'+w['manifest_sha256']+'.json'),bridge,[label],
                                   allow_pending=True,coverage=coverage)
        self.assertEqual(rows,[])
        self.assertEqual(excluded['NO_VERIFIED_OVERTIME_SIMULATION_PATHS'],1)
        self.assertEqual(len(coverage),1)
        self.assertEqual(next(iter(coverage))[2],'NO_VERIFIED_OVERTIME_SIMULATION_PATHS')


if __name__=='__main__':unittest.main()


def test_same_game_benchmark_retains_first_distinct_contract_and_counts_pass():
    from hybrid_engine.market_direction_results import same_game_benchmark
    def row(fixture,line,decision,direction,actual,outcome,tag):
        return dict(group=('NBA','2026/2027','v3','book','TOTAL',False,line,'m','r'),
            strategy='CURRENT',fixture_id=fixture,decision_utc=decision,completed_at_utc=decision,
            quote_sha256=tag,prices={'under':1.8,'over':2.0},direction=direction,actual_side=actual,
            outcome=outcome,probabilities={'under':.45,'push':.1,'over':.45} if direction is None else
            {'under':.3,'push':.1,'over':.6})
    first=row('a',220.5,1,'over','over','WIN','a')
    later=row('a',225.5,3,'over','under','LOSS','b')
    ambiguous_a=row('b',221.5,2,'over','under','LOSS','c')
    ambiguous_b=row('b',222.5,2,'over','under','LOSS','d')
    passed=row('c',223.5,2,None,'under','PASS','e')
    settled,=same_game_benchmark([later,ambiguous_a,first,ambiguous_b,passed])
    assert settled['settled']==2 and settled['ambiguous']==1 and settled['passed']==1
    assert settled['win']==1 and settled['loss']==0 and settled['hit_rate']==1
    assert settled['matched_directions']==1 and settled['model_hits']==1 and settled['market_hits']==0
    assert settled['brier_n']==2


def test_market_candidate_audit_recovers_exact_old_eurocup_publication(tmp_path):
    from hybrid_engine.boxes import publish_json
    from hybrid_engine.current_assessment import AssessmentRegistry, VERSION
    from hybrid_engine.market_direction_results import candidate_checker
    from types import SimpleNamespace

    old = tmp_path/'research-protocols'/'current-assessment'/'protocol-old'
    registry = AssessmentRegistry(old/'records')
    active = AssessmentRegistry(tmp_path/'research-protocols'/'current-assessment'/'protocol-active'/'records')
    policy = dict(registered_at_utc=800,source_pins={'historical':digest('old')},
                  policy=dict(version=VERSION,automatic_promotion=False))
    protocol = digest(policy)
    publish_json(old/'policy.json',dict(payload=policy,sha256=protocol))
    model = digest('candidate')
    original = digest('first-snapshot')
    candidate = dict(model='EURO_TEST')
    bands = dict(sample_sha256=digest('sample'))
    art = registry.asset('joint-paths',dict(summary=candidate,intervals=bands,model_artifact_sha256=model))
    fixture = dict(league='EuroCup',season='2026/2027',fixture_id='a',canonical_id='a',
                   start_ts_utc=2000,fixture_start_utc=2000)
    payload = dict(fixture=fixture,version=protocol+':0',protocol_sha256=protocol,record_type=VERSION,
        original_snapshot_sha256=original,prediction_generated_at_utc=1000,
        source_available_max_utc=900,assets=[art],candidate=candidate,intervals=bands,
        production_enabled=False,actual=None)
    with patch('time.time',return_value=1001):
        written,_ = registry.record(payload)
    cover = dict(current_assessment_sha256=digest(written),linked_original_snapshot_sha256=original,
                 prediction_utc=1000,decision_utc=1010,sample_sha256=bands['sample_sha256'])
    evaluation = dict(league='EUROCUP',season='2026/2027',fixture_id='a',
                      fixture_start_utc=2000,model_digest=model,model_version='EURO_TEST')
    check = candidate_checker(SimpleNamespace(registry=active),tmp_path)
    check(cover,evaluation,1011)
    with unittest.TestCase().assertRaisesRegex(ValueError,'CANDIDATE_PUBLICATION_SCOPE_CONFLICT'):
        check(cover,dict(evaluation,league='EUROLEAGUE'),1011)
