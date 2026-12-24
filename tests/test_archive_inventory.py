"""/arsiv_envanteri: read-only, per-record classification with the runtime reader's own checks."""
import asyncio
import hashlib
import json
import sqlite3
import threading
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import AsyncMock, patch

import hybrid_engine.archive_inventory as inv
from core.team_identity import digest
from hybrid_engine.nba_ledger_settlement import settle
from hybrid_engine.runtime_reports import RuntimeLedgerReports
from ledger_reports import LedgerReports
from live_analysis_ledger import LiveAnalysisLedger
from season_archive_inventory import archive_catalog
from tests.test_handoff_hardening import receipt
from tests.test_release_integration import live_payload
from tests.test_season_archive_audit import nba, NOW, START

A, B = 'a' * 64, 'b' * 64


def payload_for(g, model):
    p = live_payload(START)
    p.update(fixture_id=g['canonical_id'], scope='REGULATION_ONLY', model_digest=model,
             prediction_generated_at_utc=START - 101,
             input_clocks=[dict(observed_at_utc=START - 103, ingested_at_utc=START - 102)])
    p['home']['provider_id'], p['away']['provider_id'] = g['home_team_id'], g['away_team_id']
    p['provider_fixture_ids'] = g['provider_fixture_ids']
    return p


def raw_insert(path, sql, values):
    """Test-only direct insert into a temporary archive (production is never written)."""
    with sqlite3.connect(path) as db:
        db.execute(sql, values)


class Base(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / 'nba.sqlite'
        self.events = [nba('401000123'), nba('401000124')]
        for i, t in enumerate(self.events[1]['competitions'][0]['competitors']):
            t['team']['id'] = str(i + 3)
        self.ledger = LiveAnalysisLedger(self.path)
        with patch('time.time', return_value=NOW):
            self.games = archive_catalog({'events': self.events}, provider='ESPN', observed_at_utc=NOW - 1,
                                         ingested_at_utc=NOW)['payload']['fixtures']
        self.commit(self.games[0], A)
        self.commit(self.games[1], A)
        self.commit(self.games[0], B)                                       # same match, second version
        self.reader = RuntimeLedgerReports(self.path)

    def commit(self, g, model):
        with patch('time.time', return_value=START - 100):
            self.ledger.commit(payload_for(g, model))

    def settle(self):
        fetch = lambda provider, url: receipt({'events': self.events}, url)
        with patch('time.time', return_value=NOW):
            return settle(self.ledger, fetcher=fetch, reports=RuntimeLedgerReports)

    def run_inventory(self, now=NOW):
        return inv.inventory(self.reader, 'NBA', now=now)

    @staticmethod
    def by(report, status):
        return [r for r in report['records'] if r['status'] == status]


class CleanArchiveTests(Base):
    def test_pending_split_by_tipoff_then_settled_per_version(self):
        before = self.run_inventory(now=START - 1)
        self.assertEqual([r['stage'] for r in self.by(before, inv.PENDING)], ['saati gelmemiş'] * 3)
        due = self.run_inventory(now=NOW)
        self.assertEqual([r['stage'] for r in self.by(due, inv.PENDING)], ['saati geçmiş'] * 3)
        self.assertIn('Maç saati geçmiş ve sonucu henüz yazılmamış tahmin: 3', inv.render(due, A))

        self.assertEqual(self.settle()['settled'], 2)
        report = self.run_inventory()
        self.assertEqual(len(self.by(report, inv.SETTLED)), 3)
        self.assertEqual((report['fixtures'], report['result_fixtures']), (2, 2))
        self.assertEqual(report['versions_per_fixture'], {1: 1, 2: 1})
        self.assertEqual(report['settled_versions_per_result'], {1: 1, 2: 1})   # one result counted in two versions
        self.assertEqual((report['results_not_in_report'], report['results_without_committed_forecast']), ([], []))
        self.assertEqual((report['identity_mismatches'], report['provider_ids_shared']), ([], []))
        text = inv.render(report, A)
        self.assertIn('Doğrulanmış performans raporu (NBA): üretilebilir', text)
        self.assertIn('aaaaaaaa (ÇALIŞAN) ·', text)
        self.assertIn('kayıt 2: sonuçlanmış 2, bekleyen 0, rapor dışı 0, makbuzsuz 0', text)
        self.assertIn('Bir maçın kaç sürümde tahmin edildiği: 1 sürüm: 1 maç, 2 sürüm: 1 maç', text)
        self.assertTrue(text.index('aaaaaaaa (ÇALIŞAN)') < text.index('bbbbbbbb'))

    def test_counts_match_the_authoritative_reader(self):
        self.settle()
        report = self.run_inventory()
        official = self.reader.read('NBA')
        self.assertEqual(len(self.by(report, inv.SETTLED)), sum(g['n'] for g in official['groups']))
        self.assertEqual(len(self.by(report, inv.PENDING)), official['pending'])

    def test_archive_is_not_modified(self):
        self.settle()
        before = hashlib.sha256(self.path.read_bytes()).hexdigest(), self.path.stat().st_mtime_ns
        opened = []
        real = sqlite3.connect
        with patch('sqlite3.connect', lambda target, *a, **k: opened.append(target) or real(target, *a, **k)):
            self.run_inventory()
        self.assertEqual((hashlib.sha256(self.path.read_bytes()).hexdigest(), self.path.stat().st_mtime_ns), before)
        self.assertTrue(opened and all(str(t).endswith('?mode=ro') for t in opened))

    def test_leagues_are_separate(self):
        report = inv.inventory(self.reader, 'EUROLEAGUE', now=NOW)
        self.assertEqual((report['records'], report['fixtures']), ([], 0))


class ExclusionTests(Base):
    def test_forecast_failing_reader_check_is_listed_with_the_reader_code(self):
        # A committed record whose stored hash does not match its payload.
        p = payload_for(self.games[1], B)
        p.update(created_at_utc=START - 100, cutoff_utc=START - 100)
        text = json.dumps(p, sort_keys=True)
        raw_insert(self.path, 'INSERT INTO live_analysis_snapshots VALUES(?,?,?,?,?,?)',
                   ('NBA', p['fixture_id'], B, START - 100, text, 'f' * 64))
        raw_insert(self.path, 'INSERT INTO live_analysis_commit_receipts VALUES(?,?,?,?,?)',
                   ('NBA', p['fixture_id'], B, 'f' * 64, START - 99))
        with self.assertRaises(ValueError) as official:
            self.reader.read('NBA')
        report = self.run_inventory()
        bad = self.by(report, inv.EXCLUDED)
        self.assertEqual([(r['reason'], r['stage']) for r in bad], [(str(official.exception), 'tahmin')])
        self.assertEqual(len(self.by(report, inv.PENDING)), 3)              # every other record still classified
        text = inv.render(report, A)
        self.assertIn(f'ÜRETİLEMEZ — okuyucu hatası {official.exception} (rapor hiçbir kaydı sessizce atlamaz); '
                      'rapor dışı 1 kayıt, açık listede 0.', text)
        self.assertIn(f'{official.exception} · tahmin · 1', text)
        self.assertEqual(report['identity_unavailable'], 1)                 # undecodable: not identity-compared
        self.assertIn('Kimliği karşılaştırılamayan kayıt (kayıt çözümlenemedi): 1', text)

    def test_result_failing_native_check_is_listed_with_detail(self):
        self.settle()
        g = self.games[0]
        # Remove nothing: add a fixture whose stored result carries an empty native source.
        third = nba('401000125')
        for i, t in enumerate(third['competitions'][0]['competitors']):
            t['team']['id'] = str(i + 7)
        with patch('time.time', return_value=NOW):
            new = archive_catalog({'events': [third]}, provider='ESPN', observed_at_utc=NOW - 1,
                                  ingested_at_utc=NOW)['payload']['fixtures'][0]
        self.commit(new, A)
        r = dict(record_type='VERIFIED_FINAL_RESULT', league='NBA', fixture_id=new['canonical_id'], scope='REGULATION_ONLY',
                 actual=[115, 109], final_with_ot=[115, 109], periods=dict(home=[25, 30, 30, 30], away=[25, 28, 28, 28]),
                 source_catalog_sha256='0' * 64, observed_at_utc=NOW - 1, ingested_at_utc=NOW,
                 source_fixture=[], source_fixture_sha256=digest([]))
        raw_insert(self.path, 'INSERT INTO verified_analysis_results VALUES(?,?,?,?,?)',
                   ('NBA', new['canonical_id'], 'REGULATION_ONLY', json.dumps(r, sort_keys=True), digest(r)))
        with self.assertRaises(ValueError) as official:
            self.reader.read('NBA')
        report = self.run_inventory()
        bad = self.by(report, inv.EXCLUDED)
        self.assertEqual(len(bad), 1)
        self.assertEqual(bad[0]['stage'], 'sonuç')
        self.assertTrue(bad[0]['reason'].startswith(str(official.exception)), bad[0]['reason'])
        self.assertEqual(report['results_not_in_report'], [new['canonical_id']])
        self.assertEqual(len(self.by(report, inv.SETTLED)), 3)
        self.assertNotEqual(g['canonical_id'], new['canonical_id'])

    def test_unconfirmed_snapshot_is_counted_not_reported(self):
        p = payload_for(self.games[1], B)
        p.update(created_at_utc=START - 100, cutoff_utc=START - 100)
        raw_insert(self.path, 'INSERT INTO live_analysis_snapshots VALUES(?,?,?,?,?,?)',
                   ('NBA', p['fixture_id'], B, START - 100, json.dumps(p, sort_keys=True), digest(p)))
        self.reader.read('NBA')                                             # the report ignores it by design
        report = self.run_inventory()
        self.assertEqual([r['reason'] for r in self.by(report, inv.UNCONFIRMED)], ['NO_COMMIT_RECEIPT'])
        self.assertIn('kayıt makbuzu olmayan 1', inv.render(report, A))

    def test_result_without_committed_forecast(self):
        r = dict(record_type='VERIFIED_FINAL_RESULT', league='NBA', fixture_id='z' * 64, scope='REGULATION_ONLY')
        raw_insert(self.path, 'INSERT INTO verified_analysis_results VALUES(?,?,?,?,?)',
                   ('NBA', 'z' * 64, 'REGULATION_ONLY', json.dumps(r), digest(r)))
        report = self.run_inventory()
        self.assertEqual(report['results_without_committed_forecast'], ['z' * 64])
        self.assertIn('Sonucu olup kayıtlı (makbuzlu) tahmini olmayan maç: 1', inv.render(report, A))

    def test_identity_mismatch_across_versions(self):
        p = payload_for(self.games[0], 'c' * 64)
        p.update(created_at_utc=START - 100, cutoff_utc=START - 100, fixture_start_utc=START + 3600,
                 record_deadline_utc=START)
        raw_insert(self.path, 'INSERT INTO live_analysis_snapshots VALUES(?,?,?,?,?,?)',
                   ('NBA', p['fixture_id'], 'c' * 64, START - 100, json.dumps(p, sort_keys=True), digest(p)))
        raw_insert(self.path, 'INSERT INTO live_analysis_commit_receipts VALUES(?,?,?,?,?)',
                   ('NBA', p['fixture_id'], 'c' * 64, digest(p), START - 99))
        report = self.run_inventory()
        self.assertEqual([(m['fixture'], m['fields']) for m in report['identity_mismatches']],
                         [(self.games[0]['canonical_id'], ['fixture_start_utc'])])
        self.assertIn('FIXTURE_IDENTITY_MISMATCH', inv.render(report, A))
        self.assertIn('cccccccc', {r['model'][:8] for r in self.by(report, inv.EXCLUDED)})  # NBA identity check fails too


class FailClosedTests(Base):
    def test_reader_type_is_restricted(self):
        for reader in (LedgerReports(self.path), object()):
            with self.subTest(reader=type(reader).__name__):
                with self.assertRaisesRegex(ValueError, '^INVENTORY_READER_UNSUPPORTED$'):
                    inv.inventory(reader, 'NBA')

    def test_unverified_archive_is_not_counted(self):
        missing = inv.inventory(RuntimeLedgerReports(self.path.parent / 'none.sqlite'), 'NBA')
        self.assertEqual(missing, dict(status='ARCHIVE_UNAVAILABLE', league='NBA'))
        empty = self.path.parent / 'empty.sqlite'
        sqlite3.connect(empty).close()
        schema = inv.inventory(RuntimeLedgerReports(empty), 'NBA')
        self.assertEqual(schema['status'], 'NO_VERIFIED_LIVE_SCHEMA')
        self.assertIn('arşiv envanteri üretilemedi: NO_VERIFIED_LIVE_SCHEMA', inv.render(schema))
        self.assertNotIn('Tahmin kaydı', inv.render(schema))

    def test_scan_limit_fails_closed_without_partial_counts(self):
        with patch.object(inv, 'MAX_ROWS', 2), self.assertRaisesRegex(ValueError, '^REPORT_SCAN_LIMIT$'):
            self.run_inventory()


class CommandTests(Base):
    def run_command(self, args, reader='default', user_id=42, env='42', loop=None):
        reply = AsyncMock()
        update = SimpleNamespace(effective_message=SimpleNamespace(reply_text=reply),
                                 effective_user=SimpleNamespace(id=user_id))
        data = {} if reader is None else dict(accuracy_reports=self.reader if reader == 'default' else reader)
        context = SimpleNamespace(args=args, application=SimpleNamespace(bot_data=data))
        import os
        with patch.dict('os.environ', {}, clear=False):
            os.environ.pop('ZEYNAL_RESULT_SETTLEMENT_USER_IDS', None)
            if env is not None:
                os.environ['ZEYNAL_RESULT_SETTLEMENT_USER_IDS'] = env
            if loop is None:
                asyncio.run(inv.telegram_command(update, context))
            else:                                                       # one long-lived loop, as in the bot
                loop.run_until_complete(inv.telegram_command(update, context))
        return '\n'.join(c.args[0] for c in reply.await_args_list)

    def test_only_authorised_users(self):
        self.assertIn('/arsiv_envanteri kapalı: yetkili kullanıcı yapılandırılmadı', self.run_command(['NBA'], env=None))
        self.assertIn('/arsiv_envanteri kapalı', self.run_command(['NBA'], env='42,'))     # malformed list: closed
        self.assertEqual(self.run_command(['NBA'], user_id=7), '/arsiv_envanteri için yetkiniz yok.')
        self.assertIn('ARŞİV ENVANTERİ', self.run_command(['NBA'], user_id=42))

    def test_usage_and_unconfigured(self):
        for args in ([], ['ALL'], ['NBA', 'X'], ['TAM'], ['NBA', 'tam', 'x'], ['NBA', 'dogrula']):
            with self.subTest(args=args):
                self.assertEqual(self.run_command(args), 'Kullanım: /arsiv_envanteri NBA|EUROLEAGUE|EUROCUP [tam] | EUROLEAGUE|EUROCUP dogrula')
        self.assertIn('PRODUCTION_LEDGER_NOT_CONFIGURED', self.run_command(['NBA'], reader=None))

    def test_report_and_controlled_failure(self):
        self.assertIn('ZEYNAL | ARŞİV ENVANTERİ | NBA | salt okunur', self.run_command(['nba']))
        text = self.run_command(['NBA'], reader=LedgerReports(self.path))
        self.assertIn('arşiv envanteri üretilemedi: INVENTORY_READER_UNSUPPORTED', text)
        self.assertIn('hiçbir şey yazılmadı', text)
        self.assertFalse(inv._RUNNING.locked())                             # released after a failure too

    def test_timeout_blocks_new_runs_until_the_read_really_ends(self):
        gate, started = threading.Event(), threading.Event()
        real = inv.inventory
        def slow(reader, league, **kw):
            started.set()
            gate.wait(5)
            return real(reader, league, **kw)
        loop = asyncio.new_event_loop()
        self.addCleanup(loop.close)
        with patch.object(inv, 'inventory', slow), patch.object(inv, 'TIMEOUT_SECONDS', 0.05):
            first = self.run_command(['NBA'], loop=loop)
            self.assertTrue(started.is_set())
            self.assertIn('REPORT_TIMEOUT', first)
            self.assertIn('Arka plandaki okuma bitene kadar yeni çalıştırma başlatılmaz', first)
            self.assertIn('zaten çalışıyor (önceki okuma henüz bitmedi)', self.run_command(['NBA'], loop=loop))
            gate.set()
            for _ in range(200):
                if not inv._RUNNING.locked():
                    break
                time.sleep(0.01)
        self.assertFalse(inv._RUNNING.locked())
        self.assertIn('ARŞİV ENVANTERİ', self.run_command(['NBA'], loop=loop))
        loop.run_until_complete(loop.shutdown_default_executor())

    def test_timeout_while_queued_still_releases_the_guard(self):
        # Executor saturated: the inventory job is queued, not running, when the
        # timeout fires. It must not be cancelled (its finally would never release).
        from concurrent.futures import ThreadPoolExecutor
        loop = asyncio.new_event_loop()
        self.addCleanup(loop.close)
        pool = ThreadPoolExecutor(max_workers=1)
        loop.set_default_executor(pool)
        gate = threading.Event()
        pool.submit(gate.wait, 5)                                           # occupies the only worker
        with patch.object(inv, 'TIMEOUT_SECONDS', 0.05):
            self.assertIn('REPORT_TIMEOUT', self.run_command(['NBA'], loop=loop))
        self.assertTrue(inv._RUNNING.locked())
        gate.set()
        for _ in range(300):
            if not inv._RUNNING.locked():
                break
            time.sleep(0.01)
        self.assertFalse(inv._RUNNING.locked())                             # the queued job ran and released
        loop.run_until_complete(loop.shutdown_default_executor())


def empty_source_result(test, pid, team_base, models):
    """A committed match (one forecast per model) whose stored result has an empty native source."""
    event = nba(pid)
    for i, t in enumerate(event['competitions'][0]['competitors']):
        t['team']['id'] = str(i + team_base)
    with patch('time.time', return_value=NOW):
        g = archive_catalog({'events': [event]}, provider='ESPN', observed_at_utc=NOW - 1,
                            ingested_at_utc=NOW)['payload']['fixtures'][0]
    for model in models:
        test.commit(g, model)
    r = dict(record_type='VERIFIED_FINAL_RESULT', league='NBA', fixture_id=g['canonical_id'], scope='REGULATION_ONLY',
             actual=[115, 109], final_with_ot=[115, 109], periods=dict(home=[25, 30, 30, 30], away=[25, 28, 28, 28]),
             source_catalog_sha256='0' * 64, observed_at_utc=NOW - 1, ingested_at_utc=NOW,
             source_fixture=[], source_fixture_sha256=digest([]))
    raw_insert(test.path, 'INSERT INTO verified_analysis_results VALUES(?,?,?,?,?)',
               ('NBA', g['canonical_id'], 'REGULATION_ONLY', json.dumps(r, sort_keys=True), digest(r)))
    return g


def verify_listing(text):
    """What the reviewer does with a pasted listing: numbering, totals and summary hash."""
    lines = text.splitlines()
    rows = [l for l in lines if l[:1].isdigit() and '/' in l.split(' ', 1)[0]]
    total_line = next(l for l in lines if l.startswith('TOPLAM: '))
    total = int(total_line.split()[1])
    summary = total_line.rsplit(' ', 1)[1]
    numbers = [l.split(' ', 1)[0] for l in rows]
    width = max(2, len(str(total)))
    expected = [f"{i:0{width}d}/{total:0{width}d}" for i in range(1, total + 1)]
    return numbers == expected and hashlib.sha256('\n'.join(rows).encode()).hexdigest() == summary


class FullIdsTests(Base):
    def setUp(self):
        super().setUp()
        self.settle()
        self.g1 = empty_source_result(self, '401000125', 7, (A, B))
        self.g2 = empty_source_result(self, '401000126', 11, (A,))
        # An excluded record with another code (stored hash does not match): counted, never listed.
        p = payload_for(self.games[1], 'c' * 64)
        p.update(created_at_utc=START - 100, cutoff_utc=START - 100)
        raw_insert(self.path, 'INSERT INTO live_analysis_snapshots VALUES(?,?,?,?,?,?)',
                   ('NBA', p['fixture_id'], 'c' * 64, START - 100, json.dumps(p, sort_keys=True), 'f' * 64))
        raw_insert(self.path, 'INSERT INTO live_analysis_commit_receipts VALUES(?,?,?,?,?)',
                   ('NBA', p['fixture_id'], 'c' * 64, 'f' * 64, START - 99))

    def test_lists_exact_code_records_with_stored_hashes(self):
        text = inv.render_full_ids(self.run_inventory())
        with sqlite3.connect(self.path) as db:
            stored = {(f, m): (s, o) for f, m, s, o in db.execute(
                "SELECT s.fixture_id,s.model_digest,s.sha256,o.sha256 FROM live_analysis_snapshots s "
                "JOIN verified_analysis_results o USING(league,fixture_id) WHERE o.scope='REGULATION_ONLY'")}
        expected = sorted([(self.g1['canonical_id'], A), (self.g1['canonical_id'], B), (self.g2['canonical_id'], A)])
        rows = [l for l in text.splitlines() if l[:3] in ('01/', '02/', '03/')]
        self.assertEqual(len(rows), 3)
        for i, (row, key) in enumerate(zip(rows, expected), 1):
            self.assertEqual(row.split(), [f'{i:02d}/03', 'NBA', key[0], key[1], *stored[key], inv.EMPTY_PAYLOAD_CODE])
        self.assertIn('Başka kodla rapor dışı kalan ve listelenmeyen kayıt: LIVE_SNAPSHOT_HASH_MISMATCH=1', text)
        self.assertNotIn('c' * 64, text)
        self.assertTrue(verify_listing(text))

    def test_lost_repeated_or_reordered_lines_are_detectable(self):
        text = inv.render_full_ids(self.run_inventory())
        lines = text.splitlines()
        rows = [i for i, l in enumerate(lines) if l[:3] in ('01/', '02/', '03/')]
        lost = lines[:rows[1]] + lines[rows[1] + 1:]
        repeated = lines[:rows[1]] + [lines[rows[1]]] + lines[rows[1]:]
        swapped = list(lines)
        swapped[rows[0]], swapped[rows[1]] = swapped[rows[1]], swapped[rows[0]]
        edited = list(lines)
        edited[rows[2]] = edited[rows[2]].replace(edited[rows[2]].split()[4], '0' * 64)
        for name, variant in (('lost', lost), ('repeated', repeated), ('swapped', swapped), ('edited', edited)):
            with self.subTest(name):
                self.assertFalse(verify_listing('\n'.join(variant)))

    def test_rows_are_never_split_across_messages(self):
        from hybrid_engine.predictions_command import split_plain
        report = self.run_inventory()
        row = next(r for r in report['records'] if r['reason'] == inv.EMPTY_PAYLOAD_CODE)
        report = dict(report, records=[dict(row, model=f'{i:064x}') for i in range(37)])
        text = inv.render_full_ids(report)
        chunks = list(split_plain(text))
        self.assertGreater(len(chunks), 1)
        rows = [l for l in text.splitlines() if l[:1].isdigit()]
        for r in rows:
            self.assertEqual(sum(r in c.splitlines() for c in chunks), 1)
        self.assertTrue(verify_listing(''.join(chunks)))

    def test_unverified_archive_lists_nothing(self):
        text = inv.render_full_ids(dict(status='NO_VERIFIED_LIVE_SCHEMA', league='EUROLEAGUE'))
        self.assertEqual(text, 'EUROLEAGUE tam kimlik çıktısı üretilemedi: NO_VERIFIED_LIVE_SCHEMA. '
                               'Arşiv doğrulanmadığı için kayıt listelenmedi; hiçbir şey yazılmadı.')

    def test_command_option(self):
        text = CommandTests.run_command(self, ['NBA', 'tam'])
        self.assertIn('ZEYNAL | TAM KİMLİK ÇIKTISI | NBA | salt okunur', text)
        self.assertTrue(verify_listing(text))
