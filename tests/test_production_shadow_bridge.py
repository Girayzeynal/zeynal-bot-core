from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock
from types import SimpleNamespace
from hybrid_engine.production_shadow_bridge import run_shadow
from hybrid_engine.runtime_identity import install,describe

class BridgeTests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.p=dict(league='NBA',fixture_id='NBA:1',fixture_start_utc=2000,scope='REGULATION_ONLY',model_digest='a'*64)
        self.prod=dict(status='ANALYSIS_OK',snapshot=self.p)
        self.r=dict(self.p,production=False,model_digest='b'*64)
        self.service=SimpleNamespace(analyze=AsyncMock(return_value=dict(status='ANALYSIS_OK',snapshot=self.r,html_parts=['a','b'])))
    async def run_case(self,production=None,clock=lambda:1000,league='NBA'):
        return await run_shadow(self.service,production if production is not None else self.prod,league,'day','home','away',clock=clock)
    async def test_separate_research(self):
        result=await self.run_case();self.assertEqual(result['status'],'RESEARCH_REPORT_READY')
        self.assertTrue(all('ÜRETİM TAHMİNİ DEĞİL' in part for part in result['parts']))
        self.assertEqual(self.p['model_digest'],'a'*64)
    async def test_production_abstain(self):
        self.assertEqual((await self.run_case({'status':'ABSTAIN'}))['status'],'PRODUCTION_FIXTURE_UNAVAILABLE')
        self.service.analyze.assert_not_awaited()
    async def test_no_europe_shadow(self):
        self.assertEqual((await self.run_case(league='EUROLEAGUE'))['status'],'NOT_ENABLED')
        self.service.analyze.assert_not_awaited()
    async def test_short_window(self):
        self.assertEqual((await self.run_case(clock=lambda:1650))['status'],'PREMATCH_WINDOW_TOO_SHORT')
        self.service.analyze.assert_not_awaited()
    async def test_window_closed_during_research(self):
        stamps=iter([1000,1700]);self.assertEqual((await self.run_case(clock=lambda:next(stamps)))['status'],'PREMATCH_WINDOW_CLOSED')
    async def test_mismatch(self):
        self.r['fixture_id']='NBA:2';self.assertEqual((await self.run_case())['status'],'RESEARCH_IDENTITY_MISMATCH')
    async def test_failure(self):
        self.service.analyze.side_effect=RuntimeError('private');r=await self.run_case();self.assertEqual(r,dict(status='RESEARCH_FAILED',error_type='RuntimeError'))
    async def test_message_budget(self):
        self.service.analyze.return_value['html_parts']=['a','x'*4096]
        self.assertEqual((await self.run_case())['status'],'RESEARCH_MESSAGE_BUDGET')
    async def test_runtime_identity_not_overwritten(self):
        primary=SimpleNamespace(analyze=AsyncMock(return_value=self.prod));state={'verified_analysis_service':primary,'hybrid_nba_service':self.service}
        install(state);await state['verified_analysis_service'].analyze('NBA');await state['hybrid_nba_service'].analyze('NBA')
        r=describe(state);self.assertEqual(r['last_analysis']['NBA']['model_digest'],'a'*64);self.assertEqual(r['last_research']['NBA']['model_digest'],'b'*64)
