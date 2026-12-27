"""Regression coverage for NBA aliases, optional source resilience and Telegram delivery."""
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, patch

from core.team_identity import TeamIdentity, active_alias_names
from hybrid_engine.runtime_identity import ObservedAnalysis
from telegram_delivery import reply_analysis
from tests.test_universal_analysis import fetcher
from tests.test_season_archive_audit import NOW
from resilient_universal_analysis import ResilientUniversalAnalyzeService


class NBACommandAliasTests(TestCase):
    def test_common_aliases_are_franchise_scoped(self):
        lakers=TeamIdentity("id","NBA","2026/2027","Los Angeles Lakers",(("ESPN","13"),),(),"a"*64)
        clippers=TeamIdentity("id2","NBA","2026/2027","Los Angeles Clippers",(("ESPN","12"),),(),"b"*64)
        warriors=TeamIdentity("id3","NBA","2026/2027","Golden State Warriors",(("ESPN","9"),),(),"c"*64)
        self.assertIn("lalakers",active_alias_names(lakers,NOW))
        self.assertIn("lakers",active_alias_names(lakers,NOW))
        self.assertIn("laclippers",active_alias_names(clippers,NOW))
        self.assertIn("gswarriors",active_alias_names(warriors,NOW))
        self.assertNotIn("gswarriors",active_alias_names(lakers,NOW))


class OptionalFixtureSourceResilienceTests(IsolatedAsyncioTestCase):
    def setUp(self):
        timer=patch('time.time',return_value=NOW);timer.start();self.addCleanup(timer.stop)

    async def test_one_nba_scoreboard_partition_timeout_keeps_verified_fixture(self):
        base=fetcher('NBA')
        def partial(provider,url):
            if 'scoreboard?dates=20261110' in url:raise TimeoutError('synthetic optional partition timeout')
            return base(provider,url)
        out=await ResilientUniversalAnalyzeService(fetcher=partial).preflight('NBA','2026-11-11','SH','Synthetic Bears')
        self.assertEqual(out['status'],'VERIFIED_NBA_FIXTURE')
        self.assertEqual(out['source_failures'][0]['reason'],'SOURCE_NETWORK_ERROR')

    async def test_network_error_receipt_on_one_nba_partition_keeps_verified_fixture(self):
        base=fetcher('NBA')
        def partial(provider,url):
            if 'scoreboard?dates=20261110' in url:
                return dict(provider=provider,source_url=url,status='SOURCE_NETWORK_ERROR')
            return base(provider,url)
        out=await ResilientUniversalAnalyzeService(fetcher=partial).preflight('NBA','2026-11-11','SH','Synthetic Bears')
        self.assertEqual(out['status'],'VERIFIED_NBA_FIXTURE')
        self.assertEqual(out['source_failures'][0]['reason'],'SOURCE_NETWORK_ERROR')

    async def test_all_nba_scoreboard_partitions_offline_fail_closed(self):
        base=fetcher('NBA')
        def offline(provider,url):
            if 'scoreboard?' in url:raise OSError('synthetic network down')
            return base(provider,url)
        out=await ResilientUniversalAnalyzeService(fetcher=offline).preflight('NBA','2026-11-11','SH','Synthetic Bears')
        self.assertEqual(out['status'],'ABSTAIN')
        self.assertEqual(out['reason'],'SOURCE_NETWORK_ERROR')
        self.assertEqual(out['prospective_records_created'],0)


class TelegramDeliveryObservationTests(IsolatedAsyncioTestCase):
    async def test_delivery_flag_changes_only_after_bot_api_accepts_message(self):
        state={'last_analysis_identity':{'NBA':{'actual_telegram_delivery_verified':False}}}
        service=ObservedAnalysis(SimpleNamespace(ledger=None),state)
        sent=SimpleNamespace(date=datetime.now(timezone.utc),message_id=9)
        message=SimpleNamespace(text='/analyze NBA 2026-11-11 SH vs Synthetic Bears',
                                reply_text=AsyncMock(return_value=sent))
        update=SimpleNamespace(update_id=7,effective_chat=SimpleNamespace(id=42),message=message)
        context=SimpleNamespace(application=SimpleNamespace(bot_data={}))
        report={'status':'ABSTAIN','requested_league':'NBA','snapshot':{
            'league':'NBA','fixture_id':'fixture-1','created_at_utc':NOW,
            'model_digest':'a'*64,'prediction':{}},'html':'not published'}
        await reply_analysis(update,context,report,service)
        identity=state['last_analysis_identity']['NBA']
        # Bot API acceptance is recorded as such; it is never reported as verified user delivery.
        self.assertIs(identity['telegram_bot_api_accepted'],True)
        self.assertIsInstance(identity['telegram_bot_api_accepted_at_utc'],int)
        self.assertIs(identity['actual_telegram_delivery_verified'],False)
        self.assertNotIn('telegram_delivery_observed_at_utc',identity)
        self.assertEqual(identity['evidence'],'TELEGRAM_BOT_API_SEND_ACCEPTED')

    async def test_failed_send_never_marks_delivery_verified(self):
        state={'last_analysis_identity':{'NBA':{'actual_telegram_delivery_verified':False}}}
        service=ObservedAnalysis(SimpleNamespace(ledger=None),state)
        message=SimpleNamespace(text='/analyze',reply_text=AsyncMock(side_effect=TimeoutError()))
        update=SimpleNamespace(update_id=8,effective_chat=SimpleNamespace(id=42),message=message)
        context=SimpleNamespace(application=SimpleNamespace(bot_data={}))
        report={'status':'ABSTAIN','requested_league':'NBA','snapshot':{'league':'NBA',
            'fixture_id':'fixture-1','created_at_utc':NOW,'model_digest':'a'*64,'prediction':{}},'html':'hello'}
        with self.assertRaises(TimeoutError):
            await reply_analysis(update,context,report,service)
        self.assertFalse(state['last_analysis_identity']['NBA']['actual_telegram_delivery_verified'])
        self.assertNotIn('telegram_bot_api_accepted',state['last_analysis_identity']['NBA'])
