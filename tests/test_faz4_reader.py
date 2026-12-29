"""Faz 4 step 2: read-only reader, U status and coverage report (/kalibrasyon)."""
import asyncio
from datetime import date
import hashlib
import os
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


def extra(**kw):
    base = dict(created_at_utc=1100, observed=[900, 990, 1050], training_ids=['g1', 'g2'])
    base.update(kw)
    return base


class GuardRecordTests(TestCase):
    def test_inputs_split_at_the_prediction_time_and_later_receipts_must_precede_the_seal(self):
        r, code = fr.guard_record(item(), extra())
        self.assertIsNone(code)
        self.assertEqual((r['inputs_available_max_utc'], r['post_forecast_receipts']), (990, 1))
        self.assertEqual((r['prediction_utc'], r['model_fit_cutoff_utc'], r['tipoff_utc']), (1000, 1000, 5000))
        self.assertEqual(r['model_training_ids'], ['g1', 'g2'])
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


class ArchiveTests(Harness):
    def setUp(self):
        super().setUp()
        # The test archive's clock is before the real production start of the frozen digest.
        start = patch.dict(cg.FAZ4_PLAN_DEFAULTS, production_start_utc=0)
        start.start()
        self.addCleanup(start.stop)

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
        for line in ('KALİBRASYON DURUMU (Faz 4) | NBA', 'plan kaydı: YOK (adım 3) · NOT_CALIBRATED',
                     'Uyum seti U: aday 1/100 · sonuçlanmamış 1 · kapanmadı', 'D: plan kaydı olmadan tanımlı değil',
                     'mühürde ayrı bir model girdisi alanı yok', 'Salt okunur: hiçbir kayıt yazılmadı.'):
            self.assertIn(line, text)
        self.assertEqual((file_sha(self.path), self.path.stat().st_mtime_ns), before)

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


class PreProductionTests(Harness):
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
