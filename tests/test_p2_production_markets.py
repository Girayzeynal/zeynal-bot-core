"""Synthetic P2 contracts. No real bookmaker/Telegram access or accuracy claim."""
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase,TestCase
from unittest.mock import Mock,patch

import numpy as np
from core.team_identity import digest
from hybrid_engine.distributions import gaussian_forecast,three_way
from hybrid_engine.production_markets import (PERIODS,KINDS,ProductionMarkets,compare_quotes,iddaa_quotes,render_pages,wrap)
from hybrid_engine.provider_access import ProviderAccess
from hybrid_engine.provider_bridge import ProviderBridge
from tests.test_provider_bridge import FakeProvider,NOW,SNAPSHOT,SECRET
from tests.test_release_integration import nba_fetcher,NOW as RELEASE_NOW
from live_analysis_ledger import LiveAnalysisLedger
from verified_analysis import VerifiedAnalyzeService


def target_for(snapshot):
    return dict(league=snapshot['league'],season=snapshot['season'],fixture_id=snapshot['fixture_id'],
        fixture_start_utc=snapshot['fixture_start_utc'],home_team_id=snapshot['home']['provider_id'],away_team_id=snapshot['away']['provider_id'])


class MarketContractTests(TestCase):
    def setUp(self):
        self.target=target_for(SNAPSHOT)
        self.f=gaussian_forecast([115,108],[10,10],[[28,27]]*4,method='RQMC_HALTON')

    def quote(self,part,kind,line,**extra):
        return wrap(self.target,'SYNTHETIC','Fixture book',kind,part,line,dict(over=1.9,under=1.9),NOW-2,NOW-1,'a'*64,**extra)

    def test_all_35_observed_scopes_and_pages(self):
        quotes=[self.quote(p,k,0 if k=='WINNER' else -2.5 if k=='HOME_HANDICAP' else 25.5) for p in PERIODS for k in KINDS]
        result=compare_quotes(quotes,self.target,self.f,NOW)
        self.assertEqual(len(result),35)
        self.assertEqual({(r['period'],r['market']) for r in result},set((p,k) for p in PERIODS for k in KINDS))
        for r in result:
            self.assertAlmostEqual(sum(r['probabilities'].values()),1.)
            self.assertIsNone(r['verified_confidence_index']);self.assertTrue(r['conditional_only'])
        pages=render_pages(dict(market=result),generated_at=NOW)
        self.assertGreater(len(pages),1)
        self.assertEqual('\n'.join(pages).count('SYNTHETIC / Fixture book'),35)
        self.assertIn('ÖZET — MODEL / BAREM / HAM YÖN','\n'.join(pages))
        self.assertTrue(all(len(p.encode('utf-16-le'))//2<=3200 for p in pages))

    def test_scope_unavailable_joint_mass_handicap_sign(self):
        spread=self.quote('3Q','HOME_HANDICAP',-2.5,handicap_orientation_verified=False)
        ot=self.quote('FULL','TOTAL',225.5,declared_scope='INCLUDING_OVERTIME')
        combo=self.quote('FULL','WINNER_TOTAL',225.5,declared_scope='INCLUDING_OVERTIME')
        result=compare_quotes([spread,ot,combo],self.target,self.f,NOW)
        by_kind={r['market']:r for r in result}
        self.assertEqual(by_kind['HOME_HANDICAP']['probabilities'],three_way(self.f.samples[:,2,0]-self.f.samples[:,2,1],2.5))
        self.assertIsNone(by_kind['TOTAL']['probabilities']);self.assertIsNone(by_kind['WINNER_TOTAL']['probabilities'])
        full=self.f.samples.sum(axis=1)+np.array([2,0])
        r=compare_quotes([ot,combo],self.target,self.f,NOW,full)
        self.assertTrue(all(x['probability_scope']=='INCLUDING_OVERTIME' and x['conditional_only'] for x in r))
        self.assertAlmostEqual(sum(next(x for x in r if x['market']=='WINNER_TOTAL')['probabilities'].values()),1.)

    def test_invalid_and_stale_siblings_do_not_erase_valid_quote(self):
        valid=self.quote('1H','TOTAL',115.5)
        bad=deepcopy(valid);bad['payload']['line']=99
        swapped=dict(valid['payload'],home_team_id=self.target['away_team_id']);future=dict(valid['payload'],ingested_at_utc=NOW+1)
        stale=dict(valid['payload'],source_provider='IDDAA',observed_at_utc=NOW-61)
        wrong=[dict(payload=x,sha256=digest(x)) for x in (swapped,future,stale)]
        self.assertEqual(len(compare_quotes([bad,valid,valid,*wrong],self.target,self.f,NOW)),1)

    def test_existing_provider_bridge_and_iddaa_failure_are_isolated(self):
        with TemporaryDirectory() as tmp,patch('time.time',return_value=NOW):
            c=ProductionMarkets.__new__(ProductionMarkets);c.bulletin=Mock()
            c.bulletin.review.side_effect=OSError('synthetic')
            c.bridge=ProviderBridge(ProviderAccess({'THE_ODDS_API':SECRET},getter=FakeProvider(),clock=lambda:NOW),tmp,clock=lambda:NOW,extended=True)
            q,status,evidence=c.collect(SNAPSHOT,self.target)
            self.assertTrue(q,status);self.assertEqual({x['payload']['source_provider'] for x in q},{'THE_ODDS_API'})
            self.assertEqual(status['IDDAA'],'SOURCE_OR_SCHEMA_UNAVAILABLE');self.assertTrue(evidence['PROVIDER_BRIDGE'])
            self.assertTrue(compare_quotes(q,self.target,self.f,NOW))

    def test_iddaa_exact_order_and_timestamp(self):
        r=dict(platform='İddaa',league=self.target['league'],fixture_id=self.target['fixture_id'],observed_at_utc=NOW-1,
            events=[dict(home=SNAPSHOT['home']['official_name'],away=SNAPSHOT['away']['official_name'],start=self.target['fixture_start_utc'],
                normalized_markets=[dict(market='HANDICAP',period='1H',line=-3.5,prices=dict(home=1.9,away=1.9),include_overtime=False,native_market_id=1)])])
        q=iddaa_quotes(r,SNAPSHOT,self.target,NOW);self.assertEqual(len(q),1)
        self.assertFalse(q[0]['payload']['handicap_orientation_verified'])
        r['events'][0]['home'],r['events'][0]['away']=r['events'][0]['away'],r['events'][0]['home']
        with self.assertRaises(ValueError):iddaa_quotes(r,SNAPSHOT,self.target,NOW)


class ProductionMarketRouteTests(IsolatedAsyncioTestCase):
    async def test_real_service_uses_collector_before_model_and_keeps_archive(self):
        with TemporaryDirectory() as tmp,patch('time.time',return_value=RELEASE_NOW):
            ledger=LiveAnalysisLedger(Path(tmp)/'ledger.sqlite')
            collector=Mock()
            def collect(ctx,target):
                return [wrap(target,'SYNTHETIC','SYNTHETIC_BOOK','TOTAL','1H',110.5,dict(over=1.9,under=1.9),RELEASE_NOW-1,RELEASE_NOW,'a'*64)],{'SYNTHETIC':'OBSERVED'},{}
            collector.collect.side_effect=collect
            s=VerifiedAnalyzeService(ledger,nba_fetcher(),market_collector=collector)
            result=await s.analyze('NBA','2026-11-11','SH','Synthetic Bears')
            self.assertEqual(result['status'],'ANALYSIS_OK',result.get('html'))
            p=result['snapshot']['prediction'];self.assertEqual(len(p['market_quote_evidence']),1);self.assertEqual(len(p['market']),1)
            self.assertIn('SYNTHETIC_BOOK','\n'.join(result['html_parts']))
            again=await s.analyze('NBA','2026-11-11','SH','Synthetic Bears')
            self.assertEqual(result['snapshot'],again['snapshot']);collector.collect.assert_called_once()


def test_europe_market_boundary_keeps_model_identity_and_routes_both_leagues():
    from hybrid_engine.production_markets import ProductionMarkets,compare_quotes
    from hybrid_engine.production_mobile_ui import market_summary
    from unittest.mock import Mock,patch
    for native,code in [('EuroLeague','EUROLEAGUE'),('EuroCup','EUROCUP')]:
        target=dict(target_for(SNAPSHOT),league=native)
        ctx=dict(SNAPSHOT,league=native)
        c=ProductionMarkets.__new__(ProductionMarkets);c.bulletin=Mock();c.bridge=Mock()
        c.bulletin.review.return_value=dict(platform='İddaa',league=code,fixture_id=target['fixture_id'],observed_at_utc=NOW-1,
            events=[dict(home=ctx['home']['official_name'],away=ctx['away']['official_name'],start=target['fixture_start_utc'],
                normalized_markets=[dict(market='TOTAL',period='1H',line=85.5,prices=dict(over=1.9,under=1.9),include_overtime=False,native_market_id=1)])])
        c.bridge.collect.return_value={'status':'FIXTURE_TEST'}
        with patch('time.time',return_value=NOW):
            q,status,evidence=c.collect(ctx,target)
        assert c.bulletin.review.call_args.args[0]==code
        assert c.bridge.collect.call_args.args[0]['league']==code
        assert len(q)==1 and q[0]['payload']['league']==native
        assert ctx['league']==native
        forecast=gaussian_forecast([85,82],[10,10],[[21,20]]*4,method='RQMC_HALTON')
        assert len(compare_quotes(q,target,forecast,NOW))==1
        assert 'FIXTURE_TEST' in '\n'.join(market_summary([],status))
