"""Real handler with mocked Telegram replies, no live credentials or network."""
import importlib,time
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock,patch

class HybridTelegramRuntimeTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.main=importlib.import_module('main')
        self.message=SimpleNamespace(text='/analyze NBA 2026-11-15 Home Team vs Away Team',reply_text=AsyncMock())
        self.update=SimpleNamespace(message=self.message,effective_chat=SimpleNamespace(id=1))
        self.p=dict(league='NBA',fixture_id='NBA:1',fixture_start_utc=int(time.time())+3600,scope='REGULATION_ONLY')
        self.hybrid=SimpleNamespace(analyze=AsyncMock(return_value=dict(status='ANALYSIS_OK',snapshot=dict(self.p,production=False),html_parts=['research','two'])))
        self.release=SimpleNamespace(analyze=AsyncMock(return_value=dict(status='ANALYSIS_OK',snapshot=self.p)))
        self.state={'hybrid_nba_service':self.hybrid,'verified_analysis_service':self.release}
        self.context=SimpleNamespace(application=SimpleNamespace(bot_data=self.state))
    async def invoke(self):
        async def deliver(*args):
            self.hybrid.analyze.assert_not_awaited()
            await self.message.reply_text('production')
        with patch.object(self.main,'reply_analysis',side_effect=deliver),patch('hybrid_engine.auto_nba_evidence.schedule_auto'):
            await self.main.analyze_command(self.update,self.context)
    async def test_production_first_then_research(self):
        await self.invoke();self.release.analyze.assert_awaited_once();self.hybrid.analyze.assert_awaited_once()
        self.assertEqual(self.message.reply_text.await_args_list[0].args[0],'production')
        self.assertIn('KALİBRE EDİLMEDİ',self.message.reply_text.await_args_list[1].args[0])
        self.assertEqual(self.state['last_shadow_status'],'RESEARCH_REPLY_RETURNED')
    async def test_research_failure_preserves_production(self):
        self.hybrid.analyze.side_effect=RuntimeError('synthetic');await self.invoke()
        self.release.analyze.assert_awaited_once();self.message.reply_text.assert_awaited_once();self.assertEqual(self.state['last_shadow_status'],'RESEARCH_FAILED')
    async def test_abstain_no_research(self):
        self.release.analyze.return_value={'status':'ABSTAIN'};await self.invoke();self.hybrid.analyze.assert_not_awaited()
    async def test_oversized_research_no_partial(self):
        self.hybrid.analyze.return_value['html_parts']=['short','x'*4097];await self.invoke();self.message.reply_text.assert_awaited_once()
