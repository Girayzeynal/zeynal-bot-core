from copy import deepcopy
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch
from urllib.parse import urlsplit
from core.team_identity import digest
from hybrid_engine.provider_access import ProviderAccess
from hybrid_engine.provider_bridge import ProviderBridge
from tests.test_provider_bridge import NOW,SNAPSHOT,SECRET,FakeProvider,receipt

class BackupPriceTests(TestCase):
    def run_case(self,*,primary_ok=False,wrong=False,blocked=False):
        class Getter(FakeProvider):
            def __call__(self,provider,url,key,*,timeout):
                if provider=='THE_ODDS_API' and not primary_ok:
                    self.calls.append((provider,url));return dict(status='RATE_LIMITED')
                if provider=='API_BASKETBALL' and urlsplit(url).path=='/odds':
                    self.calls.append((provider,url))
                    return receipt(dict(errors=[],response=[dict(
                        league=dict(id=12,season='2026-2027'),game=dict(id=999 if wrong else 123),
                        bookmakers=[dict(id=1,name='Synthetic book',bets=[dict(id=2,name='Home/Away',
                            values=[dict(value='Home',odd='1.90'),dict(value='Away',odd='1.95')])])])]),provider,url)
                r=super().__call__(provider,url,key,timeout=timeout)
                if blocked and provider=='API_BASKETBALL' and urlsplit(url).path=='/games':
                    r['document']=dict(errors={'plan':'Restricted','season':'Restricted'},response=[])
                    r['document_sha256']=digest(r['document'])
                return r
        with TemporaryDirectory() as tmp,patch('time.time',return_value=NOW):
            fake=Getter();a=ProviderAccess({'THE_ODDS_API':SECRET,'API_BASKETBALL':SECRET},getter=fake,clock=lambda:NOW)
            b=ProviderBridge(a,tmp,clock=lambda:NOW);snap=deepcopy(SNAPSHOT);before=digest(snap)
            report=b.collect(snap)
            self.assertEqual(digest(snap),before)
            return report,[u for p,u in fake.calls if p=='API_BASKETBALL' and urlsplit(u).path=='/odds']
    def test_primary_failure_attempts_verified_backup_once_without_freshness_claim(self):
        r,c=self.run_case();self.assertEqual(len(c),1)
        b=r['providers']['API_BASKETBALL']['backup_prices']
        self.assertEqual(b['status'],'BACKUP_NATIVE_LABELS_OBSERVED_TIME_UNVERIFIED')
        self.assertEqual(len(b['rows']),2);self.assertFalse(b['current_prices_verified'])
        self.assertFalse(b['model_input'])
    def test_primary_success_does_not_spend_backup_request(self):
        r,c=self.run_case(primary_ok=True);self.assertFalse(c)
        self.assertTrue(r['providers']['THE_ODDS_API']['observations'])
    def test_wrong_fixture_prices_are_refused(self):
        r,c=self.run_case(wrong=True);self.assertEqual(len(c),1)
        self.assertEqual(r['providers']['API_BASKETBALL']['backup_prices']['status'],'BACKUP_PRICE_EVIDENCE_REFUSED')
    def test_plan_restriction_does_not_guess_game_id(self):
        r,c=self.run_case(blocked=True);self.assertFalse(c)
        self.assertNotIn('backup_prices',r['providers']['API_BASKETBALL'])


    def test_reference_mapping_requires_documented_id_label_and_complete_pair(self):
        from hybrid_engine.api_basketball_odds import reference_offers
        def row(id,name,value):
            return dict(bookmaker_id=1,bookmaker_name='Book',native_bet_id=id,
                        native_bet_name=name,native_value=value,decimal_price=1.9)
        rows=[row(2,'Home/Away','Home'),row(2,'Home/Away','Away'),
              row(5,'Over/Under 1st Half','Over 111.5'),row(5,'Over/Under 1st Half','Under 111.5'),
              row(16,'Over/Under 1st Qtr','Over 55.5'),row(4,'Unknown','Under 220.5')]
        result=reference_offers(dict(rows=rows))
        self.assertEqual([(x['period'],x['market'],x['line']) for x in result],
                         [('FULL','WINNER',0.),('1H','TOTAL',111.5)])
        self.assertEqual(result[1]['prices'],dict(over=1.9,under=1.9))

    def test_reference_refuses_a_valid_receipt_from_a_different_forecast_clock(self):
        from hybrid_engine.api_basketball_odds import model_reference_pages
        report=dict(format='ISOLATED_PROVIDER_REVIEW_V1',fixture_id=SNAPSHOT['fixture_id'],
                    prediction_utc=SNAPSHOT['prediction_generated_at_utc']-1,
                    providers={'API_BASKETBALL':dict(backup_prices=dict(status='BACKUP_NATIVE_LABELS_OBSERVED_TIME_UNVERIFIED'))})
        bridge=Mock()
        bridge.read_receipt.return_value=report
        self.assertEqual(model_reference_pages(bridge,digest(report),SNAPSHOT,Mock(),now=NOW),[])
        bridge.read_receipt.assert_called_once_with(digest(report))
