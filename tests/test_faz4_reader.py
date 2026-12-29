"""Faz 4 step 2: read-only reader, U status and coverage report (/kalibrasyon)."""
import asyncio
from datetime import date
import hashlib
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import AsyncMock, patch

from hybrid_engine import calibration_guard as cg
from hybrid_engine import faz4_reader as fr
from tests.test_simulation_replay_command import Harness, file_sha

D = cg.FAZ4_PLAN_DEFAULTS['model_digest']
Q = dict(p05=190, p10=195, p25=200, p50=210, p75=220, p90=225, p95=230)


def item(**kw):
    base = dict(fixture_id='f1', league='NBA', season='2026/2027', model_digest=D, snapshot_sha256='s1',
                winner=[.6, .1, .3], intervals=dict(markets=dict(TOTAL=dict(Q, narrow=1))), prediction_generated_at_utc=1000,
                fixture_start_utc=5000, actual=None, label_available_utc=None, provider_fixture_ids=['401'])
    base.update(kw)
    return base


def side(prefix, n=6):
    return dict(game_ids=[f'{prefix}{i}' for i in range(n)], provider_game_ids=[[f'9{prefix}{i}'] for i in range(n)], n_games=n)


def extra(**kw):
    base = dict(created_at_utc=1100, observed=[900, 990, 1050], history=dict(home=side('h'), away=side('a')))
    base.update(kw)
    return base


class GuardRecordTests(TestCase):
    def test_inputs_split_at_the_prediction_time_and_later_receipts_must_precede_the_seal(self):
        r, code = fr.guard_record(item(), extra())
        self.assertIsNone(code)
        self.assertEqual((r['inputs_available_max_utc'], r['post_forecast_receipts']), (990, 1))
        self.assertEqual((r['prediction_utc'], r['model_fit_cutoff_utc'], r['tipoff_utc']), (1000, 1000, 5000))
        self.assertEqual(r['model_training_ids'], sorted([f'h{i}' for i in range(6)] + [f'a{i}' for i in range(6)]))
        self.assertEqual(r['total_quantiles'], Q)
        self.assertEqual((r['result_status'], r['label_available_utc'], r['outcome']), ('PENDING_RESULT', None, None))
        self.assertEqual(fr.guard_record(item(), extra(observed=[900, 1200]))[1], 'POST_FORECAST_RECEIPT_AFTER_SEAL')
        self.assertEqual(fr.guard_record(item(), extra(observed=[1050]))[1], 'NO_MODEL_INPUT_RECEIPT')
        self.assertEqual(fr.guard_record(item(), extra(observed=[1000]))[0]['inputs_available_max_utc'], 1000)   # at the clock: input

    def test_a_verified_result_is_final_and_nothing_missing_is_defaulted(self):
        r, _ = fr.guard_record(item(actual=[100, 100], label_available_utc=9000), extra())
        self.assertEqual((r['result_status'], r['outcome'], r['actual_total'], r['label_available_utc']), ('FINAL', 1, 200, 9000))
        for kw, code in ((dict(prediction_generated_at_utc=None), 'PREDICTION_TIME_MISSING'),
                         (dict(winner=None), 'WINNER_FIELD_MISSING'),
                         (dict(intervals=None), 'TOTAL_INTERVALS_MISSING')):
            with self.subTest(code=code):
                self.assertEqual(fr.guard_record(item(**kw), extra()), (None, code))
        self.assertEqual(fr.guard_record(item(), extra(observed=[]))[1], 'INPUT_CLOCKS_INVALID')


class HistoryEvidenceTests(TestCase):
    def test_missing_or_thin_history_is_excluded_never_passed(self):
        bad = {'no home list': dict(home={}, away=side('a')),
               'five games': dict(home=side('h', 5), away=side('a')),
               'n_games mismatch': dict(home=dict(side('h'), n_games=7), away=side('a')),
               'provider list short': dict(home=dict(side('h'), provider_game_ids=[['1']]), away=side('a')),
               'duplicate ids': dict(home=dict(side('h'), game_ids=['h0'] * 6), away=side('a'))}
        for name, history in bad.items():
            with self.subTest(name):
                self.assertEqual(fr.guard_record(item(), extra(history=history)), (None, 'MODEL_HISTORY_EVIDENCE_MISSING'))

    def test_the_target_in_game_ids_or_provider_ids_is_excluded(self):
        with_id = dict(home=dict(side('h'), game_ids=['f1'] + side('h')['game_ids'][1:]), away=side('a'))
        with_provider = dict(home=side('h'), away=dict(side('a'), provider_game_ids=[['401']] + side('a')['provider_game_ids'][1:]))
        for history in (with_id, with_provider):
            self.assertEqual(fr.guard_record(item(), extra(history=history)), (None, 'TARGET_IN_MODEL_HISTORY'))


class CancellationTests(TestCase):
    def records(self, n=101):
        out = []
        for i in range(n):
            r, _ = fr.guard_record(item(fixture_id=f'f{i}', snapshot_sha256=f's{i}', provider_fixture_ids=[f'40{i}'],
                                        prediction_generated_at_utc=cg.FAZ4_PLAN_DEFAULTS['production_start_utc'] + 3600 * i,
                                        fixture_start_utc=cg.FAZ4_PLAN_DEFAULTS['production_start_utc'] + 3600 * i + 7200),
                                   extra(observed=[cg.FAZ4_PLAN_DEFAULTS['production_start_utc'] + 3600 * i - 10],
                                         created_at_utc=cg.FAZ4_PLAN_DEFAULTS['production_start_utc'] + 3600 * i + 5))
            out.append(r)
        return out

    def test_every_unsettled_candidate_started_or_not_is_checked_and_only_canceled_leaves_u(self):
        records = self.records()
        statuses = {'f3': 'STATUS_CANCELED', 'f4': 'STATUS_POSTPONED'}
        seen = []

        def fake_schedule(fetch, days):
            seen.append(days[0])
            return [dict(source_id=f'40{i}', start_utc=0, regular=True, observed_at_utc=10 ** 10,
                         status=statuses.get(f'f{i}', 'STATUS_SCHEDULED')) for i in range(101)]
        now = cg.FAZ4_PLAN_DEFAULTS['production_start_utc'] + 3600                 # most candidates have not started
        with patch.object(fr, 'nba_schedule', fake_schedule):
            checked, cancelled, latest = fr.check_nba_cancellations(records, object(), now)
        self.assertEqual((checked, cancelled, latest), (101, 1, 10 ** 10))         # f100 moved up and was checked too
        r3, r4 = records[3], records[4]
        self.assertEqual((r3['result_status'], r3['cancellation_source']), ('OFFICIALLY_CANCELLED', 'ESPN_SCOREBOARD_EVENT_403'))
        self.assertEqual(r4['result_status'], 'PENDING_RESULT')
        fit = cg.faz4_fit_status(records, asof_utc=latest)['NBA']
        ids = [r['fixture_id'] for r in fit['fit']]
        self.assertNotIn('f3', ids)
        self.assertIn('f100', ids)
        self.assertEqual(fit['cancelled'], 1)

    def test_the_nba_window_limit_is_written_in_the_coverage_line(self):
        rows = [dict(source_id='999', start_utc=0, regular=True, status='STATUS_FINAL', observed_at_utc=1)]
        with patch.object(fr, 'read_records', return_value=([], {})), patch.object(fr, 'nba_schedule', return_value=rows), \
                patch.object(fr, 'europe_schedule', return_value=[]):
            nba = fr.render(fr.build('x', 'NBA', object(), first=date(2027, 1, 1), last=date(2027, 1, 2), now_utc=10))
            eu = fr.render(fr.build('x', 'EUROCUP', object(), first=date(2027, 1, 1), last=date(2027, 1, 2), now_utc=10))
        self.assertIn(f'NBA maç listesi tek çalıştırmada en fazla {fr.NBA_MAX_DAYS} gün', nba)
        self.assertNotIn('NBA maç listesi', eu)

    def test_europe_never_cancels_and_a_missing_source_is_reported(self):
        records = self.records(3)
        with patch.object(fr, 'read_records', return_value=(records, {})):
            eu = fr.build('x', 'EUROCUP', object())
            nba = fr.build('x', 'NBA', None)
        self.assertEqual(eu['cancellation'], dict(performed=False, reason='NO_VERIFIED_CANCELLATION_FIELD_IN_CATALOG'))
        self.assertEqual(nba['cancellation'], dict(performed=False, reason='SOURCE_ACCESS_NOT_CONFIGURED'))
        self.assertIn('katalogda doğrulanmış iptal alanı yok', fr.render(eu))
        self.assertIn('İptal kontrolü yapılamadı', fr.render(nba))


class PlanRegistrationTests(TestCase):
    """Step 3: the reader loads the registration file; nothing is registered in the repository by this change."""
    START = cg.FAZ4_PLAN_DEFAULTS['production_start_utc']

    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.file = Path(tmp.name) / 'faz4_plan_registration.json'
        where = patch.object(fr, 'REGISTRATION_FILE', self.file)
        where.start()
        self.addCleanup(where.stop)

    def register(self, at):
        with patch('time.time', return_value=at):
            self.file.write_text(cg.Faz4Plan.register().to_json(), encoding='utf-8')

    def records(self, n, settled=True, first_hour=0):
        out = []
        for i in range(first_hour, first_hour + n):
            t = self.START + 3600 * i
            r, _ = fr.guard_record(item(fixture_id=f'f{i}', snapshot_sha256=f's{i}', provider_fixture_ids=[f'40{i}'],
                                        prediction_generated_at_utc=t, fixture_start_utc=t + 7200,
                                        actual=[100, 90] if settled else None, label_available_utc=t + 20000),
                                   extra(observed=[t - 10], created_at_utc=t + 5))
            out.append(r)
        return out

    def test_without_a_file_nothing_changes(self):
        self.assertEqual(fr.load_plan(), dict(status='NOT_REGISTERED'))
        self.assertFalse(self.file.exists())

    def test_a_valid_file_is_loaded_and_a_broken_one_is_rejected_with_its_code(self):
        self.register(self.START + 50)
        with patch('time.time', return_value=self.START + 60):
            loaded = fr.load_plan()
        self.assertEqual((loaded['status'], loaded['registered_at_utc']), ('REGISTERED', self.START + 50))
        real = cg.Path.read_bytes
        with patch('time.time', return_value=self.START + 60), \
                patch.object(cg.Path, 'read_bytes', lambda p: b'x' if p.name == 'faz4_reader.py' else real(p)):
            self.assertEqual(fr.load_plan(), dict(status='REJECTED', code='PREDECLARED_CALIBRATION_IMPLEMENTATION_CHANGED'))
        self.file.write_text('not json', encoding='utf-8')
        self.assertEqual(fr.load_plan(), dict(status='REJECTED', code='PLAN_REGISTRATION_FILE_INVALID'))

    def test_a_rejected_plan_applies_neither_d_nor_the_scope_rule(self):
        self.file.write_text('{}', encoding='utf-8')
        with patch.object(fr, 'read_records', return_value=(self.records(3), {})):
            r = fr.build('x', 'EUROCUP', object(), now_utc=self.START + 10 ** 6)
        self.assertIsNone(r['audit'])
        text = fr.render(r)
        self.assertIn('plan kaydı: REDDEDİLDİ (PLAN_REGISTRATION_FILE_INVALID) · D ve kapsam kuralı uygulanmadı', text)
        self.assertIn('D: geçerli plan kaydı olmadan tanımlı değil', text)

    def test_d_opens_only_after_the_registration_and_the_closed_u(self):
        records = self.records(100) + self.records(5, settled=False, first_hour=200)
        self.register(self.START + 3600 * 150)                          # after U closed, before the later records
        now = self.START + 3600 * 300
        with patch('time.time', return_value=now), patch.object(fr, 'read_records', return_value=(records, {})):
            r = fr.build('x', 'NBA', None, now_utc=now)
        self.assertEqual(r['plan']['status'], 'REGISTERED')
        self.assertEqual((r['fit']['members'], r['fit']['closed']), (100, True))
        self.assertEqual(r['audit']['start_after_utc'], self.START + 3600 * 150)
        self.assertEqual((r['audit']['settled'], r['audit']['pending'], r['audit']['fit_before_plan']), (0, 5, 100))
        text = fr.render(r)
        self.assertIn('doğrulandı (guard + okuyucu özeti)', text)
        self.assertIn('sonuçlanmış 0 · sonuçlanmamış 5', text)

    def test_while_u_is_open_d_is_not_opened(self):
        self.register(self.START + 30)
        with patch('time.time', return_value=self.START + 10 ** 6), \
                patch.object(fr, 'read_records', return_value=(self.records(3, settled=False), {})):
            r = fr.build('x', 'EUROLEAGUE', None, now_utc=self.START + 10 ** 6)
        self.assertIsNone(r['audit']['start_after_utc'])
        self.assertIn("D: U kapanmadan açılmaz", fr.render(r))

    def test_unsettled_d_records_are_checked_for_cancellation_too(self):
        records = self.records(100) + self.records(2, settled=False, first_hour=200)
        self.register(self.START + 3600 * 150)
        seen = []

        def fake_schedule(fetch, days):
            seen.append(days[0])
            return [dict(source_id='40201', start_utc=0, regular=True, observed_at_utc=self.START + 3600 * 300,
                         status='STATUS_CANCELED')]
        now = self.START + 3600 * 300
        with patch('time.time', return_value=now), patch.object(fr, 'nba_schedule', fake_schedule), \
                patch.object(fr, 'read_records', return_value=(records, {})):
            r = fr.build('x', 'NBA', object(), now_utc=now)
        self.assertEqual((r['cancellation']['checked'], r['cancellation']['cancelled']), (2, 1))
        self.assertEqual((r['audit']['pending'], r['cancelled']), (1, 1))

    def test_with_a_plan_the_scope_starts_at_the_registration(self):
        self.register(self.START + 100)
        schedule = [dict(source_id='401', start_utc=self.START + 50, regular=True, status='STATUS_FINAL'),
                    dict(source_id='402', start_utc=self.START + 150, regular=True, status='STATUS_FINAL')]
        with patch('time.time', return_value=self.START + 10 ** 5), \
                patch.object(fr, 'read_records', return_value=([], {})), patch.object(fr, 'nba_schedule', return_value=schedule):
            r = fr.build('x', 'NBA', object(), first=date(2026, 12, 30), last=date(2026, 12, 30), now_utc=self.START + 10 ** 5)
        c = r['coverage']
        self.assertEqual((c['eligible'], c['not_analysed'], c['before_registration']), (1, 1, 1))
        text = fr.render(r)
        self.assertIn('(kapsam kuralı yürürlükte', text)
        self.assertIn('kayıttan önce başlamış: 1', text)


class CoverageTests(TestCase):
    def test_only_started_regular_season_fixtures_count_and_reasons_are_kept_apart(self):
        records = [dict(fixture_id='f1', provider_fixture_ids=['401'])]
        schedule = [dict(source_id='401', start_utc=10, regular=True, status='STATUS_FINAL'),
                    dict(source_id='402', start_utc=10, regular=True, status='STATUS_FINAL'),
                    dict(source_id='403', start_utc=10, regular=True, status='STATUS_POSTPONED'),
                    dict(source_id='404', start_utc=10, regular=True, status='STATUS_CANCELED'),
                    dict(source_id='405', start_utc=10, regular=False, status='STATUS_FINAL'),
                    dict(source_id='406', start_utc=99, regular=True, status='STATUS_SCHEDULED'),
                    dict(fixture_id='f1', source_ids=[], start_utc=10, regular=True, status='COMPLETED')]
        c = fr.coverage(schedule, records, now_utc=50)
        self.assertEqual((c['eligible'], c['analysed'], c['not_analysed'], c['non_regular'], c['not_started']), (5, 2, 3, 1, 1))
        self.assertEqual(c['reasons'], {fr.NO_SEAL: 1, 'SOURCE_STATUS_CANCELLED': 1, 'SOURCE_STATUS_POSTPONED': 1})

    def test_arguments_bound_the_nba_window(self):
        self.assertEqual(fr.parse_args(['nba']), ('NBA', None, None))
        self.assertEqual(fr.parse_args(['EUROCUP', '01.01.2027', '31.03.2027'])[1:], (date(2027, 1, 1), date(2027, 3, 31)))
        self.assertEqual(fr.parse_args(['NBA', '01.01.2027', '14.01.2027'])[2], date(2027, 1, 14))
        for args in (['NBA', '01.01.2027', '15.01.2027'], ['NBA', '02.01.2027', '01.01.2027'], ['NHL'], ['NBA', 'x', 'y']):
            with self.subTest(args=args), self.assertRaises(ValueError):
                fr.parse_args(args)


class SealHarness(Harness):
    """The shared harness seal, with the model history the real seal stores (verified_analysis series)."""
    def commit(self, game, model=D, mutate=None):
        def full(payload):
            payload['history'] = dict(home=dict(payload['history']['home'], **side('h')),
                                      away=dict(payload['history']['away'], **side('a')))
            if mutate:
                mutate(payload)
        super().commit(game, model=model, mutate=full)


class ArchiveTests(SealHarness):
    def setUp(self):
        super().setUp()
        # The test archive's clock is before the real production start of the frozen digest.
        start = patch.dict(cg.FAZ4_PLAN_DEFAULTS, production_start_utc=0)
        start.start()
        self.addCleanup(start.stop)
        # These tests cover the unregistered state; the real registration file is tested on its own.
        unregistered = patch.object(fr, 'REGISTRATION_FILE', self.path.with_name('no_registration.json'))
        unregistered.start()
        self.addCleanup(unregistered.stop)

    def test_the_frozen_digest_is_read_without_writing_and_reported_with_the_guard_rule(self):
        self.commit(self.games[0])
        self.commit(self.games[1], model='b' * 64)                         # another version: never read
        before = (file_sha(self.path), self.path.stat().st_mtime_ns)
        records, excluded = fr.read_records(self.path, 'NBA')
        self.assertEqual((len(records), dict(excluded)), (1, {}))
        self.assertEqual(records[0]['model_digest'], D)
        self.assertEqual(records[0]['result_status'], 'PENDING_RESULT')
        report = fr.build(self.path, 'NBA', None)
        self.assertEqual((report['fit']['members'], report['fit']['pending'], report['fit']['closed']), (1, 1, False))
        text = fr.render(report)
        for line in ('KALİBRASYON DURUMU (Faz 4) | NBA', 'plan kaydı: YOK · NOT_CALIBRATED',
                     'Uyum seti U: aday 1/100 · sonuçlanmamış 1 · kapanmadı', 'D: geçerli plan kaydı olmadan tanımlı değil',
                     'Geçmiş kanıtı (mühürden)', 'Makbuz zamanı (kod sırasından)',
                     'mühürde ayrı bir model girdisi alanı yok', 'Salt okunur: hiçbir kayıt yazılmadı.'):
            self.assertIn(line, text)
        self.assertEqual((file_sha(self.path), self.path.stat().st_mtime_ns), before)

    def test_a_real_seal_without_the_model_history_lists_is_excluded(self):
        Harness.commit(self, self.games[0])                                # harness seal: no game_ids
        self.assertEqual(fr.read_records(self.path, 'NBA'), ([], {'MODEL_HISTORY_EVIDENCE_MISSING': 1}))

    def test_command_access_usage_and_reply(self):
        self.commit(self.games[0])

        def run(args, user_id=42, env='42'):
            reply = AsyncMock()
            update = SimpleNamespace(effective_message=SimpleNamespace(reply_text=reply), effective_user=SimpleNamespace(id=user_id))
            context = SimpleNamespace(args=args, application=SimpleNamespace(bot_data=dict(
                accuracy_reports=SimpleNamespace(path=self.path))))
            with patch.dict('os.environ', {}, clear=False):
                os.environ.pop('ZEYNAL_RESULT_SETTLEMENT_USER_IDS', None)
                if env is not None:
                    os.environ['ZEYNAL_RESULT_SETTLEMENT_USER_IDS'] = env
                asyncio.run(fr.telegram_command(update, context))
            return '\n'.join(c.args[0] for c in reply.await_args_list)
        self.assertIn('yetkili kullanıcı yapılandırılmadı', run(['NBA'], env=None))
        self.assertEqual(run(['NBA'], user_id=7), '/kalibrasyon için yetkiniz yok.')
        self.assertEqual(run(['NBA', '01.01.2027', '20.01.2027']), fr.USAGE)
        self.assertIn('PRODUCTION_LEDGER_NOT_CONFIGURED', run(['NBA', '01.01.2027', '02.01.2027']))   # no service to fetch
        self.assertIn('Uyum seti U: aday 1/100', run(['nba']))
        self.assertFalse(fr._RUNNING.locked())


class PreProductionTests(SealHarness):
    def test_records_before_the_digest_went_live_are_excluded_and_counted(self):
        self.commit(self.games[0])
        records, excluded = fr.read_records(self.path, 'NBA')
        self.assertEqual((records, dict(excluded)), ([], {'BEFORE_PRODUCTION_START': 1}))


class NbaScheduleTests(TestCase):
    def test_scoreboard_rows_of_the_tsi_day_with_season_type_and_status(self):
        import time
        from core.team_identity import digest
        now = int(time.time())

        def event(i, when, season_type, status):
            return dict(id=i, date=when, season=dict(type=season_type), status=dict(type=dict(name=status)))
        documents = {'20261231': dict(events=[event('1', '2026-12-31T17:30Z', 2, 'STATUS_FINAL'),     # 20:30 TSI, 31.12
                                              event('2', '2026-12-31T22:00Z', 2, 'STATUS_POSTPONED')]),  # 01:00 TSI, 01.01
                     '20270101': dict(events=[event('3', '2027-01-01T01:00Z', 3, 'STATUS_FINAL')])}    # 04:00 TSI, 01.01

        def fetch(provider, url):
            key = url.split('dates=')[1][:8]
            doc = documents.get(key, dict(events=[]))
            return dict(status='DOCUMENT_RECEIVED', provider=provider, source_url=url, http_status=200, document=doc,
                        document_sha256=digest(doc), observed_at_utc=now, ingested_at_utc=now)
        rows = {r['source_id']: r for r in fr.nba_schedule(fetch, [date(2027, 1, 1)])}
        self.assertEqual(set(rows), {'2', '3'})
        self.assertEqual((rows['2']['regular'], rows['2']['status'], rows['3']['regular']), (True, 'STATUS_POSTPONED', False))
