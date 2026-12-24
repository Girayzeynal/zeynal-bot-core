"""/sonuclari_guncelle NBA: authorised, user-triggered, existing writer chain, forecasts untouched."""
import asyncio
import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import AsyncMock, patch

import hybrid_engine.manual_result_settlement as mrs
from hybrid_engine.nba_ledger_settlement import settle
from hybrid_engine.runtime_reports import RuntimeLedgerReports
from live_analysis_ledger import LiveAnalysisLedger
from season_archive_inventory import archive_catalog
from tests.test_handoff_hardening import receipt
from tests.test_release_integration import live_payload
from tests.test_season_archive_audit import nba, NOW, START


def ledger_with(path, events, oversized=()):
    """Pending NBA forecasts for ``events``; event ids in ``oversized`` carry a ~600 KB section (like production)."""
    ledger = LiveAnalysisLedger(path)
    with patch('time.time', return_value=NOW):
        c = archive_catalog({'events': events}, provider='ESPN', observed_at_utc=NOW - 1, ingested_at_utc=NOW)
    for g in c['payload']['fixtures']:
        p = live_payload(START)
        p.update(fixture_id=g['canonical_id'], scope='REGULATION_ONLY', model_digest='a' * 64,
                 prediction_generated_at_utc=START - 101,
                 input_clocks=[dict(observed_at_utc=START - 103, ingested_at_utc=START - 102)])
        p['home']['provider_id'], p['away']['provider_id'] = g['home_team_id'], g['away_team_id']
        p['provider_fixture_ids'] = g['provider_fixture_ids']
        if set(g['provider_fixture_ids']) & set(oversized):
            p['evidence_diagnostics'] = dict(market=dict(blob='x' * 600_000))
        with patch('time.time', return_value=START - 100):
            ledger.commit(p)
    return ledger


class Base(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.events = [nba('401000123'), nba('401000124')]
        for i, t in enumerate(self.events[1]['competitions'][0]['competitors']):
            t['team']['id'] = str(i + 3)
        self.ledger = ledger_with(Path(tmp.name) / 'nba.sqlite', self.events, oversized={'401000123'})
        clock = patch('time.time', return_value=NOW)
        clock.start()
        self.addCleanup(clock.stop)

    def fetch(self, provider, url):
        return receipt({'events': self.events}, url)


class SettlementReaderTests(Base):
    def test_default_reader_is_still_the_pinned_one(self):
        with self.assertRaisesRegex(ValueError, '^REPORT_PAYLOAD_LIMIT$'):   # 600 KB record, pinned 512 KB
            settle(self.ledger, fetcher=self.fetch)
        self.assertEqual(self.ledger.integrity()['verified_results'], 0)    # nothing written

    def test_runtime_reader_settles_through_the_existing_writer(self):
        before = self.ledger.commit_proofs()
        first = settle(self.ledger, fetcher=self.fetch, reports=RuntimeLedgerReports)
        self.assertEqual((first['due'], first['settled'], first['pending'], first['status']), (2, 2, 0, 'CHECKED'))
        again = settle(self.ledger, fetcher=self.fetch, reports=RuntimeLedgerReports)
        self.assertEqual(again['settled'], 0)                                 # idempotent
        self.assertEqual(self.ledger.commit_proofs(), before)                 # forecasts untouched
        self.assertEqual(self.ledger.integrity()['verified_results'], 2)

    def test_game_without_verified_final_periods_stays_pending(self):
        for t in self.events[1]['competitions'][0]['competitors']:       # same pattern as test_handoff_hardening
            t.pop('linescores')
        result = settle(self.ledger, fetcher=self.fetch, reports=RuntimeLedgerReports)
        self.assertEqual((result['settled'], result['pending']), (1, 1))


class CommandTests(Base):
    def run_command(self, args, user_id=42, env='42', service='default'):
        reply = AsyncMock()
        update = SimpleNamespace(effective_message=SimpleNamespace(reply_text=reply),
                                 effective_user=SimpleNamespace(id=user_id))
        if service == 'default':
            service = SimpleNamespace(ledger=self.ledger, configuration_error=None)
        context = SimpleNamespace(args=args, application=SimpleNamespace(bot_data=dict(verified_analysis_service=service)))
        real = mrs.run_settlement
        with patch.dict('os.environ', {mrs.USERS_ENV: env} if env is not None else {}, clear=False), \
                patch.object(mrs, 'run_settlement', lambda s: real(s, fetcher=self.fetch)):
            if env is None:
                import os
                os.environ.pop(mrs.USERS_ENV, None)
            asyncio.run(mrs.telegram_command(update, context))
        return [c.args[0] for c in reply.await_args_list]

    def test_disabled_without_configured_users_and_shows_own_id(self):
        sent = self.run_command(['NBA'], env=None)
        self.assertEqual(len(sent), 1)
        self.assertIn('kapalı: yetkili kullanıcı yapılandırılmadı', sent[0])
        self.assertIn('Telegram kullanıcı kimliğiniz: 42', sent[0])
        self.assertEqual(self.ledger.integrity()['verified_results'], 0)

    def test_unauthorised_user_is_refused(self):
        sent = self.run_command(['NBA'], user_id=7)
        self.assertEqual(sent, ['/sonuclari_guncelle için yetkiniz yok. Arşive yazılmadı.'])
        self.assertEqual(self.ledger.integrity()['verified_results'], 0)

    def test_only_supported_leagues_are_accepted(self):
        for args in ([], ['ALL'], ['NBA', 'X'], ['EUROLEAGUE', 'EUROCUP']):
            self.assertEqual(self.run_command(args), ['Kullanım: /sonuclari_guncelle NBA|EUROLEAGUE|EUROCUP'])
        self.assertEqual(self.ledger.integrity()['verified_results'], 0)

    def test_authorised_run_writes_verified_finals_once(self):
        before = self.ledger.commit_proofs()
        sent = self.run_command(['nba'])
        self.assertEqual(len(sent), 2)
        self.assertIn('Yeni yazılan sonuç: 2 | hâlâ sonuç bekleyen: 0', sent[1])
        self.assertIn('Durum: CHECKED', sent[1])
        self.assertIn('Yeni yazılan sonuç: 0', self.run_command(['NBA'])[1])
        self.assertEqual(self.ledger.commit_proofs(), before)

    def test_second_run_while_one_is_running_is_refused(self):
        async def scenario():
            await mrs._LOCK.acquire()
            try:
                reply = AsyncMock()
                update = SimpleNamespace(effective_message=SimpleNamespace(reply_text=reply),
                                         effective_user=SimpleNamespace(id=42))
                context = SimpleNamespace(args=['NBA'], application=SimpleNamespace(bot_data={}))
                with patch.dict('os.environ', {mrs.USERS_ENV: '42'}):
                    await mrs.telegram_command(update, context)
                return [c.args[0] for c in reply.await_args_list]
            finally:
                mrs._LOCK.release()
        mrs._LOCK = asyncio.Lock()
        self.assertEqual(asyncio.run(scenario()),
                         ['NBA sonuç güncellemesi zaten çalışıyor; ikinci çalıştırma başlatılmadı.'])

    def test_missing_service_abstains_without_writing(self):
        sent = self.run_command(['NBA'], service=None)
        self.assertIn('NBA sonuç güncellemesi yapılmadı: EXISTING_VERIFIED_LEDGER_NOT_AVAILABLE', sent[1])

    def test_settlement_error_is_reported_and_forecasts_untouched(self):
        before = self.ledger.commit_proofs()

        def bad(provider, url):
            return dict(receipt({'events': self.events}, url), provider='OTHER')
        reply = AsyncMock()
        update = SimpleNamespace(effective_message=SimpleNamespace(reply_text=reply), effective_user=SimpleNamespace(id=42))
        context = SimpleNamespace(args=['NBA'], application=SimpleNamespace(bot_data=dict(
            verified_analysis_service=SimpleNamespace(ledger=self.ledger, configuration_error=None))))
        real = mrs.run_settlement
        with patch.dict('os.environ', {mrs.USERS_ENV: '42'}), \
                patch.object(mrs, 'run_settlement', lambda s: real(s, fetcher=bad)):
            asyncio.run(mrs.telegram_command(update, context))
        text = reply.await_args_list[-1].args[0]
        self.assertIn('SETTLEMENT_ALL_NATIVE_DATES_INVALID', text)
        self.assertIn('Bu çalıştırmanın hata öncesi tam olarak yazdığı sonuç: 0', text)
        self.assertIn('Tahmin kayıtları değiştirilmedi.', text)
        self.assertEqual(self.ledger.commit_proofs(), before)
        self.assertEqual(self.ledger.integrity()['verified_results'], 0)


class PartialWriteTests(Base):
    def test_error_after_committed_results_reports_how_many_were_written(self):
        real = LiveAnalysisLedger.reconcile
        calls = []

        def reconcile(ledger, catalog, *, trusted_sha256):
            calls.append(1)
            if len(calls) == 2:                                      # second ESPN date: database failure
                raise sqlite3.OperationalError('disk I/O error')
            return real(ledger, catalog, trusted_sha256=trusted_sha256)
        before = self.ledger.commit_proofs()
        service = SimpleNamespace(ledger=self.ledger, configuration_error=None)
        with patch.object(LiveAnalysisLedger, 'reconcile', reconcile):
            with self.assertRaises(mrs.SettlementFailed) as caught:
                mrs.run_settlement(service, fetcher=self.fetch)
        self.assertEqual(caught.exception.written, 2)
        self.assertIsInstance(caught.exception.cause, sqlite3.OperationalError)
        self.assertEqual(self.ledger.integrity()['verified_results'], 2)    # complete rows only
        self.assertEqual(self.ledger.commit_proofs(), before)

    def test_command_message_states_the_committed_count(self):
        real = LiveAnalysisLedger.reconcile
        calls = []

        def reconcile(ledger, catalog, *, trusted_sha256):
            calls.append(1)
            if len(calls) == 2:
                raise sqlite3.OperationalError('disk I/O error')
            return real(ledger, catalog, trusted_sha256=trusted_sha256)
        reply = AsyncMock()
        update = SimpleNamespace(effective_message=SimpleNamespace(reply_text=reply), effective_user=SimpleNamespace(id=42))
        context = SimpleNamespace(args=['NBA'], application=SimpleNamespace(bot_data=dict(
            verified_analysis_service=SimpleNamespace(ledger=self.ledger, configuration_error=None))))
        real_run = mrs.run_settlement
        with patch.dict('os.environ', {mrs.USERS_ENV: '42'}), patch.object(LiveAnalysisLedger, 'reconcile', reconcile), \
                patch.object(mrs, 'run_settlement', lambda s: real_run(s, fetcher=self.fetch)):
            asyncio.run(mrs.telegram_command(update, context))
        text = reply.await_args_list[-1].args[0]
        self.assertIn('tamamlanamadı: disk I/O error (OperationalError)', text)
        self.assertIn('Bu çalıştırmanın hata öncesi tam olarak yazdığı sonuç: 2 (her sonuç ayrı işlemde yazılır; '
                      'yarım kayıt oluşmaz)', text)


class ConcurrentWriterTests(TestCase):
    def test_results_written_by_another_process_are_not_attributed_to_this_run(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        events = [nba('401000123'), nba('401000124'), nba('401000125')]
        for n, event in ((1, events[1]), (2, events[2])):
            for i, t in enumerate(event['competitions'][0]['competitors']):
                t['team']['id'] = str(2 * n + i + 1)
        ledger = ledger_with(Path(tmp.name) / 'nba.sqlite', events)
        clock = patch('time.time', return_value=NOW)
        clock.start()
        self.addCleanup(clock.stop)
        with patch('time.time', return_value=NOW):
            third = archive_catalog({'events': [events[2]]}, provider='ESPN', observed_at_utc=NOW - 1, ingested_at_utc=NOW)
        real = LiveAnalysisLedger.reconcile
        calls = []

        def reconcile(self_, catalog, *, trusted_sha256):
            calls.append(1)
            if len(calls) == 1:   # another process settles the third game first, on its own connection
                real(LiveAnalysisLedger(ledger.path), third, trusted_sha256=third['sha256'])
            if len(calls) == 2:
                raise sqlite3.OperationalError('disk I/O error')
            return real(self_, catalog, trusted_sha256=trusted_sha256)
        service = SimpleNamespace(ledger=ledger, configuration_error=None)
        with patch.object(LiveAnalysisLedger, 'reconcile', reconcile):
            with self.assertRaises(mrs.SettlementFailed) as caught:
                mrs.run_settlement(service, fetcher=lambda p, u: receipt({'events': events}, u))
        self.assertEqual(ledger.integrity()['verified_results'], 3)     # table grew by 3 ...
        self.assertEqual(caught.exception.written, 2)                    # ... this run committed 2


class ParsingAndRenderTests(TestCase):
    def test_user_id_parsing_fails_closed(self):
        self.assertEqual(mrs.authorised_user_ids('42'), frozenset({42}))
        self.assertEqual(mrs.authorised_user_ids(' 42 , 99 '), frozenset({42, 99}))
        self.assertEqual(mrs.authorised_user_ids(''), frozenset())                    # unconfigured
        for raw in ('42,,99', '42,', ',42', ' , ', '42;99', '42 99', '-5', '+5', '0', '00', '4.2', 'abc',
                    '42,abc', '\u00b2', '\u0664\u0662', '\uff14\uff12', '42\t', '1' * 21):
            with self.subTest(raw=raw):
                self.assertEqual(mrs.authorised_user_ids(raw), frozenset())          # never raises

    def test_render_states_sources_and_scope(self):
        text = mrs.render(dict(checked=10, due=4, settled=3, pending=1, unavailable_dates=['2026-12-23'],
                               invalid_dates=[dict(date='2026-12-24', error_type='ValueError')], status='SOURCE_INCOMPLETE'))
        self.assertIn('Kaynağa ulaşılamayan ESPN tarihleri: 2026-12-23', text)
        self.assertIn('Geçersiz ESPN belgesi gelen tarihler: 2026-12-24 (ValueError)', text)
        self.assertIn('NBA Cup finali', text)
        self.assertIn('bu bir normal sezon sonucu eksikliği değildir', text)
        self.assertIn('Her sonuç ayrı bir veritabanı işlemiyle tam olarak yazılır', text)


class ProductionPathTests(Base):
    """Production archive lives under /data, where the research scan refuses to read (local_path guard)."""

    @staticmethod
    def guard(path, **kwargs):
        raise ValueError('ISOLATED_LOCAL_RESEARCH_PATH_REQUIRED')

    def test_research_scan_refuses_the_production_archive_path(self):
        from hybrid_engine.confirmed_nba import read_confirmed_nba
        with self.assertRaisesRegex(ValueError, '^ISOLATED_LOCAL_RESEARCH_PATH_REQUIRED$'):
            read_confirmed_nba('/data/prediction_ledger.sqlite')

    def test_runtime_settlement_never_uses_the_research_scan(self):
        before = self.ledger.commit_proofs()
        with patch('hybrid_engine.nba_ledger_settlement.read_confirmed', self.guard):
            result = settle(self.ledger, fetcher=self.fetch, reports=RuntimeLedgerReports)
        self.assertEqual((result['due'], result['settled'], result['pending']), (2, 2, 0))
        self.assertEqual(self.ledger.commit_proofs(), before)

    def test_default_settlement_still_uses_the_research_scan(self):
        small = ledger_with(Path(self.ledger.path).parent / 'small.sqlite', self.events)   # no oversized record
        with patch('hybrid_engine.nba_ledger_settlement.read_confirmed', self.guard):
            with self.assertRaisesRegex(ValueError, '^ISOLATED_LOCAL_RESEARCH_PATH_REQUIRED$'):
                settle(small, fetcher=self.fetch)
        self.assertEqual(small.integrity()['verified_results'], 0)

    def test_command_works_where_the_research_scan_is_refused(self):
        reply = AsyncMock()
        update = SimpleNamespace(effective_message=SimpleNamespace(reply_text=reply), effective_user=SimpleNamespace(id=42))
        context = SimpleNamespace(args=['NBA'], application=SimpleNamespace(bot_data=dict(
            verified_analysis_service=SimpleNamespace(ledger=self.ledger, configuration_error=None))))
        real_run = mrs.run_settlement
        with patch.dict('os.environ', {mrs.USERS_ENV: '42'}), \
                patch('hybrid_engine.nba_ledger_settlement.read_confirmed', self.guard), \
                patch.object(mrs, 'run_settlement', lambda s: real_run(s, fetcher=self.fetch)):
            asyncio.run(mrs.telegram_command(update, context))
        text = reply.await_args_list[-1].args[0]
        self.assertIn('Yeni yazılan sonuç: 2 | hâlâ sonuç bekleyen: 0', text)
        self.assertNotIn('ISOLATED_LOCAL_RESEARCH_PATH_REQUIRED', text)


class ReaderTypeTests(Base):
    def test_only_none_or_the_runtime_reader_is_accepted(self):
        from ledger_reports import LedgerReports

        class Subclass(RuntimeLedgerReports):
            pass
        for reader in (LedgerReports, Subclass, object, 'RuntimeLedgerReports'):
            with self.subTest(reader=reader):
                with self.assertRaisesRegex(ValueError, '^SETTLEMENT_READER_UNSUPPORTED$'):
                    settle(self.ledger, fetcher=lambda p, u: self.fail('no fetch before the reader check'), reports=reader)
        self.assertEqual(self.ledger.integrity()['verified_results'], 0)


class ArchiveStatusTests(Base):
    def test_unverified_archive_fails_closed_with_its_own_status(self):
        for status in ('ARCHIVE_UNAVAILABLE', 'NO_VERIFIED_LIVE_SCHEMA'):
            with self.subTest(status=status), \
                    patch.object(RuntimeLedgerReports, 'read', lambda self_, *a, **k: dict(status=status, groups=[], forecasts=[])):
                with self.assertRaisesRegex(ValueError, f'^SETTLEMENT_ARCHIVE_NOT_VERIFIED:{status}$'):
                    settle(self.ledger, fetcher=lambda p, u: self.fail('no fetch'), reports=RuntimeLedgerReports)
        self.assertEqual(self.ledger.integrity()['verified_results'], 0)

    def test_missing_archive_file_is_reported_not_checked(self):
        missing = SimpleNamespace(path=Path(self.ledger.path).parent / 'missing.sqlite',
                                  reconcile=lambda *a, **k: self.fail('no write'))
        with self.assertRaisesRegex(ValueError, '^SETTLEMENT_ARCHIVE_NOT_VERIFIED:ARCHIVE_UNAVAILABLE$'):
            settle(missing, fetcher=lambda p, u: self.fail('no fetch'), reports=RuntimeLedgerReports)
        reply = AsyncMock()
        update = SimpleNamespace(effective_message=SimpleNamespace(reply_text=reply), effective_user=SimpleNamespace(id=42))
        context = SimpleNamespace(args=['NBA'], application=SimpleNamespace(bot_data=dict(
            verified_analysis_service=SimpleNamespace(ledger=missing, configuration_error=None))))
        with patch.dict('os.environ', {mrs.USERS_ENV: '42'}):
            asyncio.run(mrs.telegram_command(update, context))
        text = reply.await_args_list[-1].args[0]
        self.assertIn('SETTLEMENT_ARCHIVE_NOT_VERIFIED:ARCHIVE_UNAVAILABLE', text)
        self.assertNotIn('CHECKED', text)

    def test_verified_archive_with_nothing_due_says_so(self):
        settle(self.ledger, fetcher=self.fetch, reports=RuntimeLedgerReports)          # settle both games first
        calls = []
        result = settle(self.ledger, fetcher=lambda p, u: calls.append(u), reports=RuntimeLedgerReports)
        self.assertEqual((result['due'], result['settled'], result['status'], calls), (0, 0, 'CHECKED', []))
        self.assertIn("Doğrulanmış arşiv kontrol edildi; başlama saati geçmiş ve sonucu beklenen maç yok. "
                      "ESPN'e istek yapılmadı.", mrs.render(result))
        self.assertNotIn('başlama saati geçmiş ve sonucu beklenen maç yok', mrs.render(dict(result, due=1)))

    def test_games_not_started_are_pending_but_not_due(self):
        calls = []
        with patch('time.time', return_value=START - 1):                   # both games still in the future
            result = settle(self.ledger, fetcher=lambda p, u: calls.append(u), reports=RuntimeLedgerReports)
        self.assertEqual((result['due'], result['pending'], result['settled'], calls), (0, 2, 0, []))
        text = mrs.render(result)
        self.assertIn('hâlâ sonuç bekleyen: 2', text)
        self.assertIn('başlama saati geçmiş ve sonucu beklenen maç yok', text)
        self.assertNotIn('sonucu bekleyen maç yok', text)
