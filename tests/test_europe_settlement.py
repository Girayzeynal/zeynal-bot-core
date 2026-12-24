"""/sonuclari_guncelle EUROLEAGUE|EUROCUP: existing Europe writer only, fail closed, refusals reported."""
import asyncio
import json
import sqlite3
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import AsyncMock, patch

import hybrid_engine.manual_result_settlement as mrs
from hybrid_engine import report_exclusions as rx
from hybrid_engine.europe_settlement import settle_europe
from hybrid_engine.runtime_reports import RuntimeLedgerReports
from live_analysis_ledger import LiveAnalysisLedger
from tests.test_europe_result_writer import breaking, commit_snapshot, completed, europe_bundle, europe_document
from tests.test_handoff_hardening import receipt
from tests.test_season_archive_audit import NOW
from verified_analysis import _europe_catalog_url

URL = _europe_catalog_url('EUROLEAGUE', 2026)


class Base(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / 'europe.sqlite'
        # Every native game also carries an `id` key: the shape that made the old writer store [].
        self.document = europe_document('unrelated-id', with_id=True)
        self.fixture = completed(europe_bundle(self.document), 'E2026_2')
        self.snapshot = commit_snapshot(self.path, self.fixture)
        self.ledger = LiveAnalysisLedger(self.path)          # plain class: the Europe writer is still used
        self.calls = []
        clock = patch('time.time', return_value=NOW)
        clock.start()
        self.addCleanup(clock.stop)
        # The pinned production exclusions (27 EuroLeague / 10 EuroCup) exist only in the
        # production archive and must all be consumed there, so a synthetic archive runs
        # with an empty list. ProductionListOnSyntheticArchiveTests covers the real list.
        for name, value in (('_LISTS', ()), ('EXPECTED_COUNTS', {}), ('EXPECTED_TOTAL', 0)):
            p = patch.object(rx, name, value)
            p.start()
            self.addCleanup(p.stop)

    def fetch(self, provider, url):
        self.calls.append((provider, url))
        return receipt(self.document, url, provider='EUROLEAGUE_LIVE')

    def stored(self):
        with closing(sqlite3.connect(self.path)) as db:
            return [json.loads(r[0]) for r in db.execute('SELECT payload FROM verified_analysis_results')]


class SettlementTests(Base):
    def test_settles_through_the_europe_writer_and_is_idempotent(self):
        first = settle_europe(self.ledger, 'EUROLEAGUE', fetcher=self.fetch)
        self.assertEqual((first['due'], first['settled'], first['pending'], first['refusals'], first['status']),
                         (1, 1, 0, [], 'CHECKED'))
        self.assertEqual(self.calls, [('EUROLEAGUE_LIVE', URL)])
        [row] = self.stored()
        self.assertEqual([v['identifier'] for v in row['source_fixture']], ['E2026_2'])   # not [] despite the id key
        report = RuntimeLedgerReports(self.path).read('EUROLEAGUE')
        self.assertEqual((report['groups'][0]['n'], report['pending'], report['report_completeness']), (1, 0, 'COMPLETE'))
        again = settle_europe(self.ledger, 'EUROLEAGUE', fetcher=self.fetch)
        self.assertEqual((again['due'], again['settled']), (0, 0))
        self.assertEqual(len(self.calls), 1)                                  # nothing due: no request
        self.assertEqual(len(self.stored()), 1)

    def test_refused_fixture_is_reported_and_not_written(self):
        with patch('live_analysis_ledger.validate_catalog', breaking('E2026_2', 'missing')):
            result = settle_europe(self.ledger, 'EUROLEAGUE', fetcher=self.fetch)
        self.assertEqual((result['settled'], result['pending']), (0, 1))
        self.assertEqual([(r['fixture_id'], r['reason'], r['records']) for r in result['refusals']],
                         [(self.fixture['canonical_id'], 'RESULT_SOURCE_FIXTURE_MISSING', 1)])
        self.assertEqual(self.stored(), [])

    def test_unavailable_source_writes_nothing(self):
        result = settle_europe(self.ledger, 'EUROLEAGUE',
                               fetcher=lambda p, u: dict(status='HTTP_ERROR', provider=p, source_url=u))
        self.assertEqual((result['settled'], result['status'], result['unavailable_seasons']),
                         (0, 'SOURCE_INCOMPLETE', [dict(season=2026, reason='HTTP_ERROR')]))
        self.assertEqual(self.stored(), [])

    def test_not_started_forecast_is_not_due(self):
        with patch('time.time', return_value=self.fixture['start_ts_utc'] - 1):
            result = settle_europe(self.ledger, 'EUROLEAGUE', fetcher=self.fetch)
        self.assertEqual((result['due'], result['pending'], self.calls), (0, 1, []))

    def test_fail_closed(self):
        with self.assertRaisesRegex(ValueError, '^SETTLEMENT_ARCHIVE_NOT_VERIFIED:ARCHIVE_UNAVAILABLE$'):
            settle_europe(SimpleNamespace(path=self.path.parent / 'none.sqlite'), 'EUROLEAGUE', fetcher=self.fetch)
        with self.assertRaisesRegex(ValueError, '^EUROPE_SETTLEMENT_LEAGUE_UNSUPPORTED$'):
            settle_europe(self.ledger, 'NBA', fetcher=self.fetch)
        self.assertEqual((self.calls, self.stored()), ([], []))

    def test_never_uses_the_registered_reconcile(self):
        with patch.object(LiveAnalysisLedger, 'reconcile', side_effect=AssertionError('pinned reconcile used')):
            self.assertEqual(settle_europe(self.ledger, 'EUROLEAGUE', fetcher=self.fetch)['settled'], 1)

    def test_other_league_forecasts_are_not_touched(self):
        result = settle_europe(self.ledger, 'EUROCUP', fetcher=self.fetch)
        self.assertEqual((result['checked'], result['due'], self.calls, self.stored()), (0, 0, [], []))


class CommandTests(Base):
    def run_command(self, args, user_id=42, env='42'):
        reply = AsyncMock()
        update = SimpleNamespace(effective_message=SimpleNamespace(reply_text=reply),
                                 effective_user=SimpleNamespace(id=user_id))
        service = SimpleNamespace(ledger=self.ledger, configuration_error=None)
        context = SimpleNamespace(args=args, application=SimpleNamespace(bot_data=dict(verified_analysis_service=service)))
        real = mrs.run_europe_settlement
        with patch.dict('os.environ', {mrs.USERS_ENV: env}), \
                patch.object(mrs, 'run_europe_settlement', lambda s, lg: real(s, lg, fetcher=self.fetch)):
            asyncio.run(mrs.telegram_command(update, context))
        return [c.args[0] for c in reply.await_args_list]

    def test_authorised_run_reports_written_and_refused(self):
        sent = self.run_command(['euroleague'])
        self.assertEqual(sent[0], 'EUROLEAGUE sonuç güncellemesi başladı; EuroLeague resmî final skorları kontrol ediliyor '
                                  '(Euroleague Basketball resmî kaynağı, api-live.euroleague.net)…')
        self.assertIn('yalnızca doğrulanmış EuroLeague resmî final skorları', sent[1])
        self.assertIn('bir sezonda çelişen sonuç varsa o sezonun hiçbir sonucu yazılmaz', sent[1])
        self.assertIn('daha önce işlenen sezonların sonuçları geri alınmaz', sent[1])
        self.assertIn('Yeni yazılan sonuç: 1 | hâlâ sonuç bekleyen: 0', sent[1])
        self.assertIn('Reddedilen maç (yazılmadı): 0', sent[1])
        self.assertIn('Durum: CHECKED', sent[1])
        again = self.run_command(['EUROLEAGUE'])[1]
        self.assertIn('başlama saati geçmiş ve sonucu beklenen maç yok. Resmî kaynağa istek yapılmadı.', again)

    def test_refusal_is_listed(self):
        with patch('live_analysis_ledger.validate_catalog', breaking('E2026_2', 'missing')):
            text = self.run_command(['EUROLEAGUE'])[1]
        self.assertIn('Reddedilen maç (yazılmadı): 1', text)
        report = RuntimeLedgerReports(self.path).read('EUROLEAGUE')
        match = f"{report['forecasts'][0]['home']} – {report['forecasts'][0]['away']}"
        self.assertIn(f"  {match} · RESULT_SOURCE_FIXTURE_MISSING · 1 tahmin kaydı", text)

    def test_unauthorised_and_failure_messages(self):
        self.assertEqual(self.run_command(['EUROLEAGUE'], user_id=7), ['/sonuclari_guncelle için yetkiniz yok. Arşive yazılmadı.'])
        with patch('hybrid_engine.europe_settlement.settle_europe', side_effect=sqlite3.OperationalError('database is locked')):
            text = self.run_command(['EUROCUP'])[1]
        self.assertIn('EUROCUP sonuç güncellemesi tamamlanamadı', text)
        self.assertIn('hatalı sezondan hiçbir şey yazılmadı', text)
        self.assertIn('hata öncesi tam olarak yazdığı sonuç: 0', text)
        self.assertEqual(self.stored(), [])

    def test_eurocup_names_its_own_competition(self):
        sent = self.run_command(['EUROCUP'])
        self.assertTrue(sent[0].startswith('EUROCUP sonuç güncellemesi başladı; EuroCup resmî final skorları'))
        self.assertIn('EUROCUP SONUÇ GÜNCELLEMESİ | yalnızca doğrulanmış EuroCup resmî final skorları', sent[1])
        self.assertNotIn('EuroLeague resmî final', '\n'.join(sent))


class ProductionListOnSyntheticArchiveTests(TestCase):
    def test_archive_without_the_listed_records_fails_closed_before_any_fetch(self):
        calls = []
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / 'europe.sqlite'
        document = europe_document('unrelated-id', with_id=True)
        commit_snapshot(path, completed(europe_bundle(document), 'E2026_2'))
        with patch('time.time', return_value=NOW), \
                self.assertRaisesRegex(ValueError, '^REPORT_EXCLUSION_NOT_CONSUMED$'):
            settle_europe(LiveAnalysisLedger(path), 'EUROLEAGUE', fetcher=lambda p, u: calls.append(u))
        self.assertEqual(calls, [])


class MultiSeasonAtomicityTests(Base):
    def test_a_failing_later_season_keeps_the_earlier_season_and_reports_it(self):
        # Same fixture archived for two seasons' worth of due forecasts: season 2026 settles, 2027 fails.
        import hybrid_engine.europe_settlement as es
        seasons = []
        def fake_reconcile(ledger, catalog, *, trusted_sha256, refusals):
            seasons.append(catalog['payload'].get('season_start_year', len(seasons)))
            if len(seasons) == 2:
                raise ValueError('CONFLICTING_VERIFIED_FINAL_RESULT')
            return 3
        report = dict(status='VERIFIED_LIVE_REPORT', pending=2, excluded_count=0, forecasts=[
            dict(league='EUROLEAGUE', fixture_id='a' * 64, actual=None, fixture_start_utc=NOW - 10, season='2026/27',
                 home='H', away='A'),
            dict(league='EUROLEAGUE', fixture_id='b' * 64, actual=None, fixture_start_utc=NOW - 10, season='2027/28',
                 home='H', away='A')])
        progress = {}
        with patch.object(RuntimeLedgerReports, 'read', lambda *a, **k: report), \
                patch('hybrid_engine.europe_result_writer.reconcile_europe', fake_reconcile), \
                patch.object(es, 'archive_catalog', lambda *a, **k: dict(sha256='0' * 64, payload=dict(fixtures=[]))), \
                self.assertRaisesRegex(ValueError, '^CONFLICTING_VERIFIED_FINAL_RESULT$'):
            settle_europe(self.ledger, 'EUROLEAGUE', fetcher=self.fetch, progress=progress)
        self.assertEqual(progress['written'], 3)                          # the earlier season stays committed
        self.assertEqual(len(self.calls), 2)


def season_2027(document):
    """The synthetic 2026 EuroLeague document moved one season forward (identifiers, season, dates)."""
    from copy import deepcopy
    from datetime import datetime, timedelta, timezone
    doc = deepcopy(document)
    for row in doc['data']:
        row['identifier'] = row['identifier'].replace('E2026_', 'E2027_')
        row['season'] = dict(row['season'], code='E2027', year=2027, alias='2027-28')
        start = datetime.strptime(row['utcDate'], '%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=timezone.utc)
        row['utcDate'] = (start + timedelta(days=364)).strftime('%Y-%m-%dT%H:%M:%SZ')
    return doc


class RealTwoSeasonAtomicityTests(TestCase):
    """Real Europe writer, real SQLite: season 2026 commits, season 2027 fails with the writer's own conflict."""

    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / 'europe.sqlite'
        for name, value in (('_LISTS', ()), ('EXPECTED_COUNTS', {}), ('EXPECTED_TOTAL', 0)):
            p = patch.object(rx, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.doc26 = europe_document('unrelated-id', with_id=True)
        self.doc27 = season_2027(self.doc26)
        self.f26 = completed(europe_bundle(self.doc26), 'E2026_2')
        with patch('time.time', return_value=NOW + 364 * 86400):
            from season_archive_inventory import archive_catalog
            bundle27 = archive_catalog(self.doc27, provider='EUROLEAGUE_LIVE', competition_code='E', season_start_year=2027,
                                       observed_at_utc=NOW + 364 * 86400 - 2, ingested_at_utc=NOW + 364 * 86400 - 1)
        self.f27 = next(g for g in bundle27['payload']['fixtures'] if 'E2027_2' in g['provider_fixture_ids'])
        commit_snapshot(self.path, self.f26)
        # Season 2027 forecast archived with a wrong home club: the real writer must raise RESULT_FIXTURE_CONFLICT.
        commit_snapshot(self.path, self.f27, season='2027/28', home=dict(provider_id='WRONG_CLUB'))
        self.now = self.f27['start_ts_utc'] + 86400

    def test_earlier_season_stays_committed_and_failing_season_writes_nothing(self):
        def fetch(provider, url):
            doc = self.doc27 if url.endswith('/seasons/E2027/games') else self.doc26
            return receipt(doc, url, provider='EUROLEAGUE_LIVE', clock=self.now)
        progress = {}
        with patch('time.time', return_value=self.now), \
                self.assertRaisesRegex(ValueError, '^RESULT_FIXTURE_CONFLICT$'):
            settle_europe(LiveAnalysisLedger(self.path), 'EUROLEAGUE', fetcher=fetch, progress=progress)
        self.assertEqual(progress['written'], 1)
        with closing(sqlite3.connect(self.path)) as db:
            rows = db.execute('SELECT fixture_id FROM verified_analysis_results').fetchall()
        self.assertEqual(rows, [(self.f26['canonical_id'],)])          # 2026 committed, nothing from 2027
