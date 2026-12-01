from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from hybrid_engine.decision_layer import RuleEvidence
from hybrid_engine.prematch_market_capture import PrematchMarketCapture
from tests.test_provider_bridge import NOW


class PrematchMarketCaptureTests(TestCase):
    def setUp(self):
        self.now = NOW
        clock = patch('time.time', side_effect=lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)
        self.rows = [dict(fixture_id=f'f{i}',snapshot_sha256=str(i),league='NBA',actual=None,
                          fixture_start_utc=NOW+1200+i) for i in (1,2)]
        self.bridge = SimpleNamespace(access=Mock(),rule_book=Mock(),collect=Mock(),assessments=None)
        self.bridge.access.configuration.return_value = {'THE_ODDS_API':'CONFIGURED_NOT_TESTED'}
        self.bridge.rule_book.rules.return_value = {}
        self.service = SimpleNamespace(ledger=SimpleNamespace(path=Path('/tmp/test-ledger.sqlite')))
        self.capture = PrematchMarketCapture(Path('/tmp'),self.service,self.bridge,rotation_enabled=False)
        self.cancel = Event()

    def allow_rule(self, *, overtime=False):
        self.bridge.rule_book.rules.return_value = {
            ('book','NBA','FULL','TOTAL'):RuleEvidence(dict(include_overtime=overtime),'test')}

    def report(self):
        return patch('hybrid_engine.prematch_market_capture.RuntimeLedgerReports.read',
                     return_value=dict(status='VERIFIED_LIVE_REPORT',forecasts=self.rows))

    def test_missing_or_invalid_rules_do_not_request_prices(self):
        self.assertEqual(self.capture.tick(self.cancel),'NO_FULL_GAME_SETTLEMENT_RULES')
        self.bridge.rule_book.rules.side_effect = ValueError('invalid pin')
        self.assertEqual(self.capture.tick(self.cancel),'INVALID_SETTLEMENT_RULES')
        self.bridge.collect.assert_not_called()

    def test_model_or_overtime_gap_leaves_credit_unused_and_advances_to_next_match(self):
        self.allow_rule(overtime=True)
        model=({},SimpleNamespace(overtime=None))
        with self.report(), patch('hybrid_engine.prematch_market_capture.load_snapshot',return_value=self.rows[0]) as load, \
                patch.object(self.capture,'_selection',side_effect=[None,(None,object(),model,NOW+900)]):
            self.assertEqual(self.capture.tick(self.cancel),'NO_VERIFIED_OVERTIME_PATHS')
            self.assertEqual(self.capture.tick(self.cancel),'NO_ELIGIBLE_PENDING_FIXTURE')
        self.assertEqual([call.args[1] for call in load.call_args_list],['f1','f2'])
        self.bridge.collect.assert_not_called()

    def test_preflight_blocker_does_not_delay_the_next_eligible_price_request(self):
        self.allow_rule()
        model=({},SimpleNamespace(overtime=None))
        self.rows.append(dict(self.rows[1], fixture_id='f3', fixture_start_utc=NOW+1400))
        self.bridge.collect.return_value={'providers': {'THE_ODDS_API': {'status':'NO_NATIVE_PRICES'}}}
        with self.report(), patch('hybrid_engine.prematch_market_capture.load_snapshot',
                side_effect=self.rows) as load, patch.object(self.capture,'_selection',
                side_effect=[None,(None,object(),model,NOW+900)]):
            self.assertEqual(self.capture.tick(self.cancel),'NO_NATIVE_PRICES')
        self.assertEqual([call.args[1] for call in load.call_args_list],['f1','f2'])
        self.bridge.collect.assert_called_once_with(self.rows[1],directions_only=True,prematch_deadline=NOW+900)

    def test_exact_prepared_model_and_quote_are_reused_once(self):
        self.allow_rule()
        ref=object();model=({},SimpleNamespace(overtime=None))
        quote=dict(providers={'THE_ODDS_API':dict(observations=[{}])})
        self.bridge.collect.return_value=quote
        self.rows=self.rows[:1]
        snapshot=self.rows[0]
        with self.report(), patch('hybrid_engine.prematch_market_capture.load_snapshot',return_value=snapshot), \
                patch.object(self.capture,'_selection',return_value=(None,ref,model,NOW+899)), \
                patch('hybrid_engine.prematch_market_capture.native_market_panel',
                      return_value={'market_review_status':'REVIEW_ARCHIVED',
                                    'market_contract_scopes':[('book','TOTAL')]}) as review:
            self.assertEqual(self.capture.tick(self.cancel),'ARCHIVED_PREMATCH_CONTRACT')
            self.now += 300
            self.assertEqual(self.capture.tick(self.cancel),'NO_ELIGIBLE_PENDING_FIXTURE')
        self.bridge.collect.assert_called_once_with(snapshot,directions_only=True,prematch_deadline=NOW+899)
        self.assertIs(review.call_args.kwargs['assessment_reference'],ref)
        self.assertIs(review.call_args.kwargs['prepared_assessment'],model)
        self.assertIs(review.call_args.kwargs['source_report'],quote)

    def test_missing_moneyline_stays_pending_after_a_total_is_archived(self):
        self.allow_rule()
        self.bridge.rule_book.rules.return_value[('book','NBA','FULL','WINNER')]=RuleEvidence(
            dict(include_overtime=False),'test')
        self.rows=self.rows[:1]
        snapshot=self.rows[0]
        model=({},SimpleNamespace(overtime=None))
        self.bridge.collect.return_value=dict(providers={'THE_ODDS_API':dict(observations=[{}])})
        responses=[dict(market_review_status='REVIEW_ARCHIVED',market_contract_scopes=[('book',market)])
                   for market in ('TOTAL','WINNER')]
        with self.report(), patch('hybrid_engine.prematch_market_capture.load_snapshot',return_value=snapshot), \
                patch.object(self.capture,'_selection',return_value=(None,object(),model,NOW+1199)), \
                patch('hybrid_engine.prematch_market_capture.native_market_panel',side_effect=responses):
            self.assertEqual(self.capture.tick(self.cancel),'PARTIAL_PREMATCH_CONTRACT')
            self.now+=300
            self.assertEqual(self.capture.tick(self.cancel),'ARCHIVED_PREMATCH_CONTRACT')
            self.now+=300
            self.assertEqual(self.capture.tick(self.cancel),'NO_ELIGIBLE_PENDING_FIXTURE')
        self.assertEqual(self.bridge.collect.call_count,2)

    def test_expiry_during_provider_read_refuses_late_decision(self):
        self.allow_rule()
        model=({},SimpleNamespace(overtime=None))
        def capture_source(*args,**kwargs):
            self.now += 10
            return dict(providers={'THE_ODDS_API':dict(observations=[{}])})
        self.bridge.collect.side_effect=capture_source
        with self.report(), patch('hybrid_engine.prematch_market_capture.load_snapshot',return_value=self.rows[0]), \
                patch.object(self.capture,'_selection',return_value=(None,object(),model,NOW+10)), \
                patch('hybrid_engine.prematch_market_capture.native_market_panel') as review:
            self.assertEqual(self.capture.tick(self.cancel),'WINDOW_CLOSED')
        review.assert_not_called()

    def test_league_archive_failure_does_not_hide_another_leagues_target(self):
        euro=Mock()
        euro.services={'EUROLEAGUE':object(),'EUROCUP':object()}
        capture=PrematchMarketCapture(Path('/tmp'),self.service,self.bridge,rotation_enabled=True,europe_review=euro)
        row=dict(self.rows[0],league='EUROCUP')
        self.bridge.rule_book.rules.return_value = {('book',league,'FULL','TOTAL'):
            RuleEvidence(dict(include_overtime=False),'test') for league in capture.leagues}
        euro.pending_market_targets.side_effect=[ValueError('bad archive'),[row]]
        def archive(*_):
            capture.coverage[('EUROCUP',row['fixture_id'])].add(('book','TOTAL'))
            return 'ARCHIVED_PREMATCH_CONTRACT'
        with self.report() as report, patch.object(capture,'_capture',side_effect=archive) as collect:
            report.side_effect=ValueError('bad NBA archive')
            self.assertEqual(capture.tick(self.cancel),'ARCHIVED_PREMATCH_CONTRACT')
        self.assertEqual(capture.league_status,{'NBA':'NBA_ARCHIVE_UNAVAILABLE',
            'EUROLEAGUE':'EUROPE_ARCHIVE_UNAVAILABLE','EUROCUP':'ARCHIVED_PREMATCH_CONTRACT'})
        self.assertIs(collect.call_args.args[0],row)

    def test_one_attempt_budget_across_leagues_and_no_rule_borrowing(self):
        euro=Mock()
        euro.services={'EUROLEAGUE':object(),'EUROCUP':object()}
        capture=PrematchMarketCapture(Path('/tmp'),self.service,self.bridge,rotation_enabled=False,europe_review=euro)
        row=dict(self.rows[0],league='EUROLEAGUE')
        self.bridge.rule_book.rules.return_value = {('book',league,'FULL','TOTAL'):
            RuleEvidence(dict(include_overtime=False),'test') for league in ('NBA','EUROLEAGUE')}
        euro.pending_market_targets.return_value=[row]
        def archive(*_):
            capture.coverage[('EUROLEAGUE',row['fixture_id'])].add(('book','TOTAL'))
            return 'ARCHIVED_PREMATCH_CONTRACT'
        with self.report(), patch.object(capture,'_capture',side_effect=archive) as collect:
            self.assertEqual(capture.tick(self.cancel),'ARCHIVED_PREMATCH_CONTRACT')
        collect.assert_called_once_with(row,[dict(include_overtime=False)],NOW,self.cancel)
        euro.pending_market_targets.assert_called_once_with('EUROLEAGUE',NOW+360,NOW+1800)
        self.assertEqual(capture.league_status['EUROCUP'],'NO_FULL_GAME_SETTLEMENT_RULES')

