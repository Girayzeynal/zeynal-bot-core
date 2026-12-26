"""/sure_olcumu: analysis durations from sealed clocks; read only, scratch archives."""
import asyncio
from contextlib import closing
import hashlib
import os
import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import AsyncMock, patch

import hybrid_engine.analysis_timing_command as cmd
from hybrid_engine.runtime_reports import RuntimeLedgerReports
from live_analysis_ledger import LiveAnalysisLedger
from season_archive_inventory import archive_catalog
from tests.test_archive_inventory import payload_for
from tests.test_season_archive_audit import NOW, START, nba
from verified_analysis import MODEL_DIGEST

ESPN = 'https://site.api.espn.com/apis/site/v2/sports/basketball/nba/'
CREATED = START - 100


def pin(offset, url, provider='ESPN'):
    """A source receipt observed `offset` seconds before the write."""
    return dict(provider=provider, source_url=url, observed_at_utc=CREATED - offset, ingested_at_utc=CREATED - offset)


def nba_clocks(span=60):
    """One scoreboard lookup, two schedules, three summaries, one participants pin; first at -span."""
    return [pin(span, ESPN + 'scoreboard?dates=20261226'),
            pin(span - 2, ESPN + 'teams/1/schedule?season=2027&seasontype=2'),
            pin(span - 3, ESPN + 'summary?event=401000001'),
            pin(span - 10, ESPN + 'summary?event=401000002'),            # longest gap: 7 s
            pin(span - 12, ESPN + 'teams/2/schedule?season=2027&seasontype=2'),
            pin(span - 14, ESPN + 'summary?event=401000003'),
            pin(span - 20, 'https://example.invalid/participants', provider='SEASON_PARTICIPANTS')]


def cmd_url(tail):
    return ESPN + tail


def file_sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


class Harness(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / 'nba.sqlite'
        self.ledger = LiveAnalysisLedger(self.path)
        events = [nba('401000123'), nba('401000124')]
        for i, t in enumerate(events[1]['competitions'][0]['competitors']):
            t['team']['id'] = str(i + 3)
        with patch('time.time', return_value=NOW):
            self.games = archive_catalog({'events': events}, provider='ESPN', observed_at_utc=NOW - 1,
                                         ingested_at_utc=NOW)['payload']['fixtures']

    def commit(self, game, clocks, *, created=CREATED, release='9102b7016c3832de5b237516a7f126f5ab96fd7c'):
        payload = payload_for(game, MODEL_DIGEST)
        payload['prediction_generated_at_utc'] = created - 1
        payload['input_clocks'] = clocks
        payload['release_sha'] = release
        with patch('time.time', return_value=created):
            self.ledger.commit(payload)

    def measure_league(self, league='NBA', reader=None):
        self.assertTrue(cmd._RUNNING.acquire(blocking=False))
        return cmd.run(reader or RuntimeLedgerReports(self.path), league)     # run() releases the lock

    def run_command(self, args, user_id=42, env='42', reader='default'):
        reply = AsyncMock()
        update = SimpleNamespace(effective_message=SimpleNamespace(reply_text=reply),
                                 effective_user=SimpleNamespace(id=user_id))
        data = {} if reader is None else dict(
            accuracy_reports=RuntimeLedgerReports(self.path) if reader == 'default' else reader)
        context = SimpleNamespace(args=list(args), application=SimpleNamespace(bot_data=data))
        with patch.dict('os.environ', {}, clear=False):
            os.environ.pop('ZEYNAL_RESULT_SETTLEMENT_USER_IDS', None)
            if env is not None:
                os.environ['ZEYNAL_RESULT_SETTLEMENT_USER_IDS'] = env
            asyncio.run(cmd.telegram_command(update, context))
        return '\n'.join(c.args[0] for c in reply.await_args_list)


class MeasurementTests(Harness):
    def test_one_record_spans_history_and_stages(self):
        self.commit(self.games[0], nba_clocks(60))
        report = self.measure_league()
        self.assertEqual((report['measured'], report['refused'], report['classification_error']), (1, {}, None))
        main = report[cmd.REPORT]
        self.assertEqual((main['measured'], report[cmd.EXCLUDED], report[cmd.UNCLASSIFIED]),
                         (1, dict(measured=0), dict(measured=0)))               # pending: in the report
        self.assertEqual(main['span'], dict(median=60, p90=60, max=60))
        self.assertEqual(main['narrowest_margin'], 240)
        self.assertEqual(main['tail'], dict(median=40, max=40))               # last pin at -40
        self.assertEqual(main['history'], dict(records=1, count=5, span=12, span_max=12, gap_max=7))
        self.assertEqual(main['stages'], [('FIXTURE_LOOKUP', 0, 0, 1), ('TEAM_SCHEDULE', 12, 12, 1),
                                            ('GAME_SUMMARY', 14, 14, 1), ('SEASON_PARTICIPANTS', 20, 20, 1)])
        self.assertEqual(main['releases'], [('9102b70', 1, 60, 60)])
        self.assertEqual(main['oldest'], [('FIXTURE_LOOKUP', 1)])                # scoreboard at -60
        self.assertEqual(main['lead'], dict(records=1, median=2, p90=2, max=2, over={60: 0, 120: 0}))
        self.assertFalse(cmd._RUNNING.locked())

    def test_two_records_median_p90_max_thresholds_and_releases_newest_first(self):
        self.commit(self.games[0], nba_clocks(60), release='a' * 40)
        self.commit(self.games[1], [pin(240, ESPN + 'scoreboard?dates=1'), pin(5, ESPN + 'summary?event=9')],
                    created=CREATED + 10, release='b' * 40)         # written 10 s later: span 240 + 10
        main = self.measure_league()[cmd.REPORT]
        self.assertEqual(main['measured'], 2)
        self.assertEqual(main['span'], dict(median=155.0, p90=250, max=250))
        self.assertEqual(main['narrowest_margin'], 50)
        self.assertEqual(main['over'], {200: 1, 250: 0, 300: 0})
        self.assertEqual([r[0] for r in main['releases']], ['bbbbbbb', 'aaaaaaa'])

    def test_render_states_figures_and_every_limit(self):
        self.commit(self.games[0], nba_clocks(60))
        text = cmd.render(self.measure_league())
        for expected in ('ZEYNAL | ANALİZ SÜRE ÖLÇÜMÜ | NBA | salt okunur',
                         'Ölçülen kayıt: 1 (rapora dahil 1 · rapor dışı 0 · sınıflandırılamayan 0) · ölçülemeyen: 0',
                         'ANA ÖLÇÜM · rapora dahil kayıtlar (sonuçlanmış veya bekleyen):',
                         'AYRI GRUP · rapor dışı kayıtlar (ana ölçüme karışmaz): 0 kayıt',
                         'AYRI GRUP · sınıflandırılamayan kayıtlar (ana ölçüme karışmaz): 0 kayıt',
                         'İlk kaynak yanıtı → kayıt: medyan 60 sn · %90 60 sn · en yüksek 60 sn',
                         '300 sn tazelik sınırına en dar pay: 240 sn · 200 sn üstü: 0 · 250 sn üstü: 0 · 300 sn üstü: 0 kayıt',
                         'Son kaynak yanıtı → kayıt: medyan 40 sn · en yüksek 40 sn',
                         'ESPN geçmiş verisi (takım takvimi + maç özeti): 1 kayıtta · kayıt başına medyan 5 yanıt · '
                         'süre medyan 12 sn · en yüksek 12 sn · en uzun tek aralık 7 sn',
                         '  TEAM_SCHEDULE: 12 sn / 12 sn · 1',
                         '  9102b70 · 1 kayıt · 60 sn / 60 sn',
                         'süreler olduğundan iyi görünür ve hata dağılımını göstermez',
                         'Komutun geldiği an, ilk isteğin kendi süresi ve hesaplama süreleri kayıtta yok',
                         'Önbellekten gelen yanıt eski zamanını taşır',
                         'tahmin, skor ve kaynak belgesi gösterilmez',
                         'Salt okunur: hiçbir kayıt yazılmadı, ağ isteği yapılmadı.'):
            self.assertIn(expected, text)

    def test_a_cached_participant_receipt_is_named_and_its_lead_measured(self):
        participants = dict(url='https://sports.core.api.espn.com/v2/x/teams', document_sha256='d' * 64,
                            observed_at_utc=CREATED - 250, ingested_at_utc=CREATED - 250)   # exact source_pins shape
        self.commit(self.games[0], [participants] + nba_clocks(40))
        main = self.measure_league()[cmd.REPORT]
        self.assertEqual(main['span']['max'], 250)
        self.assertEqual(main['oldest'], [('PARTICIPANTS', 1)])
        self.assertEqual(main['lead'], dict(records=1, median=210, p90=210, max=210, over={60: 1, 120: 1}))
        self.assertEqual(main['stages'][0], ('PARTICIPANTS', 0, 0, 1))
        text = cmd.render(self.measure_league())
        self.assertIn('En eski yanıtın aşaması (kayıt sayısı): PARTICIPANTS 1', text)
        self.assertIn('En eski aşama ile sonraki ilk farklı aşama arası: 1 kayıtta · medyan 210 sn · %90 210 sn · '
                      'en yüksek 210 sn · 60 sn üstü 1 · 120 sn üstü 1 kayıt', text)
        self.assertIn('kesin kanıt değildir. PARTICIPANTS = lig takım listesi yanıtları.', text)

    def test_lead_figures_over_several_records(self):
        def record(lead):
            return dict(created_at_utc=1000, input_clocks=[
                dict(url='u', document_sha256='d', observed_at_utc=700, ingested_at_utc=700),
                dict(provider='ESPN', source_url=cmd_url('scoreboard?d=1'), observed_at_utc=700 + lead)])
        keyed = [(i, record(lead)) for i, lead in enumerate((10, 20, 200))]
        lead = cmd.summarise('NBA', keyed, {}, {i: cmd.REPORT for i, _ in keyed})[cmd.REPORT]['lead']
        self.assertEqual(lead, dict(records=3, median=20, p90=200, max=200, over={60: 1, 120: 1}))

    def test_only_the_exact_participant_shape_is_labelled_participants(self):
        base = dict(url='u', document_sha256='d', observed_at_utc=990, ingested_at_utc=990)
        self.assertEqual(cmd._stage(base), 'PARTICIPANTS')
        for odd in (dict(base, extra=1), {k: v for k, v in base.items() if k != 'url'}, dict(base, provider=None)):
            with self.subTest(keys=sorted(odd)):
                self.assertEqual(cmd._stage(odd), 'OTHER')

    def test_ties_and_single_stage_records_are_reported_not_guessed(self):
        tie = dict(created_at_utc=1000, input_clocks=[
            dict(provider='ESPN', source_url=cmd_url('scoreboard?d=1'), observed_at_utc=900),
            dict(provider='EUROLEAGUE_LIVE', source_url='x', observed_at_utc=900),
            dict(provider='ESPN', source_url=cmd_url('summary?event=1'), observed_at_utc=950)])
        m = cmd.measure(tie)
        self.assertEqual((m['oldest'], m['lead']), ('EUROLEAGUE_LIVE+FIXTURE_LOOKUP', 50))
        single = dict(created_at_utc=1000, input_clocks=[dict(provider='EUROLEAGUE_LIVE', observed_at_utc=990)])
        report = cmd.summarise('EUROLEAGUE', [('k', single)], {}, {'k': cmd.REPORT})
        self.assertIsNone(report[cmd.REPORT]['lead'])
        self.assertIn('hesaplanamadı (kayıtlarda tek aşama var)', cmd.render(report))

    def test_release_lines_are_capped(self):
        figures = dict(measured=10, span=dict(median=10, p90=10, max=10), narrowest_margin=290,
                       over={200: 0, 250: 0, 300: 0}, tail=dict(median=1, max=1), stages=[],
                       releases=[(f'{i:07x}', 1, 10, 10) for i in range(10)])
        report = {'league': 'NBA', 'measured': 10, 'refused': {}, cmd.REPORT: figures,
                  cmd.EXCLUDED: dict(measured=0), cmd.UNCLASSIFIED: dict(measured=0)}
        text = cmd.render(report)
        self.assertIn('  +2 sürüm daha', text)
        self.assertNotIn('0000008 ·', text)

    def test_a_league_without_espn_history_says_so(self):
        payload = dict(created_at_utc=1000, release_sha='c' * 40,
                       input_clocks=[dict(provider='EUROLEAGUE_LIVE', source_url='x', observed_at_utc=990)])
        report = cmd.summarise('EUROLEAGUE', [('k', payload)], {}, {'k': cmd.REPORT})
        self.assertNotIn('history', report[cmd.REPORT])
        self.assertEqual(report[cmd.REPORT]['stages'], [('EUROLEAGUE_LIVE', 0, 0, 1)])
        self.assertIn('ESPN geçmiş verisi (takım takvimi + maç özeti): bu ligin kayıtlarında yok', cmd.render(report))

    def test_other_leagues_are_not_mixed_in(self):
        self.commit(self.games[0], nba_clocks(60))
        report = self.measure_league('EUROLEAGUE')
        self.assertEqual((report['measured'], report['refused']), (0, {}))
        text = cmd.render(report)
        self.assertIn('Ölçülen kayıt: 0 (rapora dahil 0 · rapor dışı 0 · sınıflandırılamayan 0) · ölçülemeyen: 0', text)
        self.assertIn('  ölçülecek kayıt yok', text)
        self.assertNotIn('İlk kaynak yanıtı', text)
        self.assertIn('Salt okunur', text)


class GroupTests(Harness):
    def test_a_record_the_inventory_excludes_is_kept_out_of_the_main_figures(self):
        self.commit(self.games[0], nba_clocks(60))
        self.commit(self.games[1], nba_clocks(200))
        reader = RuntimeLedgerReports(self.path)
        excluded = self.games[1]['canonical_id']
        real = cmd.classify

        def with_one_excluded(reader, league):        # the inventory's real classifier, one record flipped
            groups, error = real(reader, league)
            self.assertIsNone(error)
            self.assertEqual(set(groups.values()), {cmd.REPORT})
            return {k: (cmd.EXCLUDED if k[0] == excluded else v) for k, v in groups.items()}, None
        with patch.object(cmd, 'classify', with_one_excluded):
            report = self.measure_league(reader=reader)
        self.assertEqual(report[cmd.REPORT]['measured'], 1)
        self.assertEqual(report[cmd.REPORT]['span']['max'], 60)                  # 200 s record not mixed in
        self.assertEqual(report[cmd.EXCLUDED]['measured'], 1)
        self.assertEqual(report[cmd.EXCLUDED]['span']['max'], 200)
        text = cmd.render(report)
        self.assertIn('AYRI GRUP · rapor dışı kayıtlar (ana ölçüme karışmaz): 1 kayıt · ilk kaynak yanıtı → kayıt '
                      'medyan 200 sn · %90 200 sn · en yüksek 200 sn', text)
        self.assertIn('İlk kaynak yanıtı → kayıt: medyan 60 sn · %90 60 sn · en yüksek 60 sn', text)

    def test_the_real_inventory_excludes_an_oversized_record_and_the_main_figures_skip_it(self):
        self.commit(self.games[0], nba_clocks(60))
        self.commit(self.games[1], nba_clocks(200) + [pin(1, 'https://example.invalid/' + 'x' * 4000, 'BIG')])
        reader = RuntimeLedgerReports(self.path)
        reader.max_record_bytes = 3500                 # this reader excludes the larger snapshot itself
        report = self.measure_league(reader=reader)
        self.assertEqual((report[cmd.REPORT]['measured'], report[cmd.EXCLUDED]['measured']), (1, 1))
        self.assertEqual(report[cmd.REPORT]['span']['max'], 60)

    def test_when_the_inventory_cannot_classify_nothing_enters_the_main_figures(self):
        self.commit(self.games[0], nba_clocks(60))
        report = self.measure_league(reader=SimpleNamespace(path=self.path))      # not a runtime reader
        self.assertEqual(report['classification_error'], 'INVENTORY_FAILED:ValueError')
        self.assertEqual((report[cmd.REPORT]['measured'], report[cmd.UNCLASSIFIED]['measured']), (0, 1))
        text = cmd.render(report)
        self.assertIn('Rapor durumu belirlenemedi: INVENTORY_FAILED:ValueError — kayıtlar ana ölçüme alınmadı', text)
        self.assertIn('  ölçülecek kayıt yok', text)
        self.assertIn('AYRI GRUP · sınıflandırılamayan kayıtlar (ana ölçüme karışmaz): 1 kayıt', text)

    def test_a_record_missing_from_the_inventory_is_unclassified(self):
        self.commit(self.games[0], nba_clocks(60))
        with patch.object(cmd, 'classify', return_value=({}, None)):            # e.g. written between the reads
            report = self.measure_league()
        self.assertEqual((report[cmd.REPORT]['measured'], report[cmd.UNCLASSIFIED]['measured']), (0, 1))

    def test_inventory_statuses_map_to_groups(self):
        self.assertEqual(cmd.GROUP_OF_STATUS, {'SETTLED': cmd.REPORT, 'PENDING': cmd.REPORT, 'EXCLUDED': cmd.EXCLUDED})
        rows = [dict(fixture='f', model=m, status=s) for m, s in
                (('a', 'SETTLED'), ('b', 'PENDING'), ('c', 'EXCLUDED'), ('d', 'UNCONFIRMED'))]
        with patch('hybrid_engine.archive_inventory.inventory',
                   return_value=dict(status='READ_ONLY_ARCHIVE_INVENTORY', records=rows)):
            groups, error = cmd.classify(None, 'NBA')
        self.assertIsNone(error)
        self.assertEqual(groups, {('f', 'a'): cmd.REPORT, ('f', 'b'): cmd.REPORT, ('f', 'c'): cmd.EXCLUDED,
                                  ('f', 'd'): cmd.UNCLASSIFIED})
        with patch('hybrid_engine.archive_inventory.inventory', return_value=dict(status='ARCHIVE_UNAVAILABLE')):
            self.assertEqual(cmd.classify(None, 'NBA'), (None, 'INVENTORY_ARCHIVE_UNAVAILABLE'))
        # Records alone are not enough: without the inventory's success status nothing is classified.
        with patch('hybrid_engine.archive_inventory.inventory',
                   return_value=dict(status='NO_VERIFIED_LIVE_SCHEMA', records=rows)):
            self.assertEqual(cmd.classify(None, 'NBA'), (None, 'INVENTORY_NO_VERIFIED_LIVE_SCHEMA'))


class RefusalTests(Harness):
    def test_bad_clocks_are_counted_never_guessed(self):
        good = dict(created_at_utc=1000, input_clocks=[dict(provider='ESPN', observed_at_utc=990)])
        cases = {'CREATED_AT_INVALID': dict(good, created_at_utc=None),
                 'INPUT_CLOCKS_MISSING': dict(good, input_clocks=[]),
                 'OBSERVED_AT_INVALID': dict(good, input_clocks=[dict(observed_at_utc='990')]),
                 'SOURCE_AFTER_WRITE': dict(good, input_clocks=[dict(observed_at_utc=1001)])}
        cases['BOOL_IS_NOT_A_CLOCK'] = dict(good, input_clocks=[dict(observed_at_utc=True)])
        for code, payload in cases.items():
            with self.subTest(code=code), self.assertRaises(cmd.Unmeasurable) as caught:
                cmd.measure(payload)
            if code != 'BOOL_IS_NOT_A_CLOCK':
                self.assertEqual(str(caught.exception), code)
        keyed = [(i, p) for i, p in enumerate([good] + list(cases.values()))]
        report = cmd.summarise('NBA', keyed, {}, {i: cmd.REPORT for i, _ in keyed})
        self.assertEqual(report['measured'], 1)
        self.assertEqual(report['refused'], {'CREATED_AT_INVALID': 1, 'INPUT_CLOCKS_MISSING': 1,
                                             'OBSERVED_AT_INVALID': 2, 'SOURCE_AFTER_WRITE': 1})
        self.assertEqual(report[cmd.REPORT]['span']['max'], 10)             # only the good record

    def test_an_unknown_release_is_shown_as_unknown(self):
        payload = dict(created_at_utc=1000, release_sha='UNKNOWN', input_clocks=[dict(observed_at_utc=990)])
        self.assertEqual(cmd.measure(payload)['release'], 'BİLİNMİYOR')

    def test_a_hash_mismatch_is_counted_not_measured(self):
        self.commit(self.games[0], nba_clocks(60))
        self.commit(self.games[1], nba_clocks(30))
        with sqlite3.connect(self.path) as db:          # scratch archive only: drop the trigger, alter one payload
            db.execute('DROP TRIGGER live_analysis_no_update')
            db.execute("UPDATE live_analysis_snapshots SET payload=replace(payload, 'scoreboard', 'scorebored') "
                       "WHERE fixture_id=?", (self.games[0]['canonical_id'],))
        report = self.measure_league()
        self.assertEqual(report['measured'], 1)
        self.assertEqual(report['refused'], {'SNAPSHOT_HASH_OR_RECORD_INVALID:ValueError': 1})
        self.assertEqual(report[cmd.REPORT]['span']['max'], 30)

    def test_a_receipt_that_does_not_match_is_counted(self):
        self.commit(self.games[0], nba_clocks(60))
        with sqlite3.connect(self.path) as db:          # scratch archive only
            for (name,) in db.execute("SELECT name FROM sqlite_master WHERE type='trigger' "
                                      "AND tbl_name='live_analysis_commit_receipts'").fetchall():
                db.execute(f'DROP TRIGGER "{name}"')
            db.execute("UPDATE live_analysis_commit_receipts SET snapshot_sha256=?", ('f' * 64,))
        report = self.measure_league()
        self.assertEqual((report['measured'], report['refused']), (0, {'COMMIT_RECEIPT_CONFLICT': 1}))

    def test_the_scan_limit_refuses_instead_of_truncating(self):
        self.commit(self.games[0], nba_clocks(60))
        self.commit(self.games[1], nba_clocks(30))
        with patch.object(cmd, 'MAX_RECORDS', 1), self.assertRaisesRegex(cmd.Unmeasurable, '^SCAN_LIMIT$'):
            self.measure_league()
        self.assertFalse(cmd._RUNNING.locked())

    def test_an_archive_without_the_live_schema_is_refused(self):
        empty = self.path.with_name('empty.sqlite')
        sqlite3.connect(empty).close()
        self.assertTrue(cmd._RUNNING.acquire(blocking=False))
        with self.assertRaisesRegex(cmd.Unmeasurable, '^NO_VERIFIED_LIVE_SCHEMA$'):
            cmd.run(RuntimeLedgerReports(empty), 'NBA')
        self.assertFalse(cmd._RUNNING.locked())


class ReadOnlyTests(Harness):
    def test_the_file_is_unchanged_and_ledger_get_is_not_used(self):
        self.commit(self.games[0], nba_clocks(60))
        before = (file_sha(self.path), self.path.stat().st_mtime_ns)
        with patch.object(LiveAnalysisLedger, 'get', side_effect=AssertionError('get() may confirm receipts')):
            self.assertEqual(self.measure_league()['measured'], 1)
        self.assertEqual((file_sha(self.path), self.path.stat().st_mtime_ns), before)

    def test_the_connection_is_read_only(self):
        self.commit(self.games[0], nba_clocks(60))
        opened = []
        real = sqlite3.connect

        def connect(target, *args, **kwargs):          # every connection: this command's and the inventory's
            statements = []
            opened.append((target, kwargs.get('uri'), statements))
            db = real(target, *args, **kwargs)
            db.set_trace_callback(statements.append)
            return db
        with patch.object(cmd.sqlite3, 'connect', connect):
            self.assertEqual(self.measure_league()[cmd.REPORT]['measured'], 1)
        self.assertGreaterEqual(len(opened), 2)
        for target, uri, statements in opened:
            self.assertTrue(target.endswith('?mode=ro') and uri is True, target)
            self.assertEqual(statements[0], 'PRAGMA query_only=ON')
            writes = [s for s in statements
                      if s.split()[0].upper() in ('INSERT', 'UPDATE', 'DELETE', 'REPLACE', 'CREATE', 'DROP')]
            self.assertEqual(writes, [])

    def test_the_connection_refuses_writes(self):
        self.commit(self.games[0], nba_clocks(60))
        before = file_sha(self.path)
        for statement in ("DELETE FROM live_analysis_snapshots", "UPDATE live_analysis_snapshots SET sha256='x'",
                          "CREATE TABLE intruder(x)"):
            with self.subTest(statement=statement), closing(cmd._open_read_only(self.path)) as db:
                with self.assertRaisesRegex(sqlite3.OperationalError, 'readonly|query_only|read-only'):
                    db.execute(statement)
        with closing(cmd._open_read_only(self.path)) as db:
            db.execute('PRAGMA query_only=OFF')
            with self.assertRaisesRegex(sqlite3.OperationalError, 'readonly'):
                db.execute("DELETE FROM live_analysis_snapshots")
        self.assertEqual(file_sha(self.path), before)


class TelegramTests(Harness):
    def test_usage(self):
        for args in ([], ['NBA', 'extra'], ['ACB']):
            with self.subTest(args=args):
                self.assertEqual(self.run_command(args), cmd.USAGE)

    def test_authorisation(self):
        self.assertIn('yetkili kullanıcı yapılandırılmadı', self.run_command(['NBA'], env=None))
        self.assertIn('yetkiniz yok', self.run_command(['NBA'], user_id=7))

    def test_without_a_ledger_reader_nothing_runs(self):
        self.assertIn('PRODUCTION_LEDGER_NOT_CONFIGURED', self.run_command(['NBA'], reader=None))

    def test_a_running_measurement_blocks_a_second(self):
        self.assertTrue(cmd._RUNNING.acquire(blocking=False))
        try:
            self.assertIn('zaten çalışıyor', self.run_command(['NBA']))
        finally:
            cmd._RUNNING.release()

    def test_a_refusal_and_an_error_are_reported_and_release_the_lock(self):
        empty = self.path.with_name('empty.sqlite')
        sqlite3.connect(empty).close()
        self.assertIn('DOĞRULANAMADI · NO_VERIFIED_LIVE_SCHEMA. Hiçbir şey yazılmadı.',
                      self.run_command(['NBA'], reader=RuntimeLedgerReports(empty)))
        self.assertFalse(cmd._RUNNING.locked())
        with patch.object(cmd, '_read', side_effect=sqlite3.OperationalError('boom')):
            self.assertIn('çalıştırılamadı: OperationalError. Hiçbir şey yazılmadı.', self.run_command(['NBA']))
        self.assertFalse(cmd._RUNNING.locked())

    def test_a_measurement_is_rendered(self):
        self.commit(self.games[0], nba_clocks(60))
        text = self.run_command(['nba'])
        self.assertIn('ZEYNAL | ANALİZ SÜRE ÖLÇÜMÜ | NBA | salt okunur', text)
        self.assertIn('İlk kaynak yanıtı → kayıt: medyan 60 sn', text)
        self.assertFalse(cmd._RUNNING.locked())
