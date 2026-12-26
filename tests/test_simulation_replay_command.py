"""/simulasyon_dogrula: replay of a sealed forecast's two simulations; read only, scratch archives."""
import asyncio
from contextlib import closing
import copy
from dataclasses import asdict
import hashlib
import os
import platform
import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import AsyncMock, patch

import hybrid_engine.simulation_replay_command as cmd
from hybrid_engine.period_decision_layer import covariance_simulation
from live_analysis_ledger import LiveAnalysisLedger
from prematch_monte_carlo import PrematchMonteCarloEngine, PrematchSimulationInput
from season_archive_inventory import archive_catalog
from tests.test_archive_inventory import payload_for
from tests.test_season_archive_audit import NOW, START, nba
from verified_analysis import MODEL_DIGEST

OTHER = 'b' * 64


def file_sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def sealed_prediction(rho=0.35):
    """What verified_analysis.project_scores stores, built with the same calls and constants."""
    home, away = 112.9, 113.95
    history = {'home': {'points_for_std': 11.2}, 'away': {'points_for_std': 10.4}}
    sim_a = asdict(PrematchMonteCarloEngine().simulate(PrematchSimulationInput(
        home_mean=home, away_mean=away, home_std=11.2, away_std=10.4,
        score_correlation=0.0, shared_pace_std=0.0, simulations=10000, seed=20261108)))
    hq, aq = [28.45, 28.75, 29.6, 26.1], [29.95, 26.45, 30.05, 27.5]
    hv = [[26 + (i * 3 + q) % 7, 27 + (i + q * 2) % 6, 28 + (i * 2 + q) % 5, 25 + (i + q) % 8] for i in range(10) for q in [i % 4]]
    av = [[27 + (i * 5 + q) % 6, 26 + (i + q) % 7, 29 + (i * 3 + q) % 4, 26 + (i * 2 + q) % 6] for i in range(10) for q in [i % 3]]
    sim_b = covariance_simulation(hq, aq, hv, av, simulations=10000, seed=20261211, cross_team_pace_correlation=rho)
    sim_b.update(cross_team_pace_observations=20, cross_team_pace_method='PAIRED_GAME_SCORE_TOTAL_PROXY')
    layer = dict(injury_rotation={'home': {'adjusted_quarters': hq}, 'away': {'adjusted_quarters': aq}},
                 historical_profile={'teams': {'home': {'game_vectors': hv}, 'away': {'game_vectors': av}}},
                 covariance_simulation=sim_b)
    return dict(home=home, away=away, simulation=sim_a, multilayer=layer), history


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
        self.fixture = self.games[0]['canonical_id']

    def commit(self, game, model=MODEL_DIGEST, mutate=None):
        payload = payload_for(game, model)
        payload['prediction'], payload['history'] = sealed_prediction()
        payload['runtime_python'] = platform.python_version()        # as verified_analysis records it
        if mutate:
            mutate(payload)
        with patch('time.time', return_value=START - 100):
            self.ledger.commit(payload)

    def replay(self, fixture=None, league='NBA'):
        self.assertTrue(cmd._RUNNING.acquire(blocking=False))
        return cmd.run(self.path, league, fixture or self.fixture)      # run() releases the lock

    def run_command(self, args, user_id=42, env='42', reader='default'):
        reply = AsyncMock()
        update = SimpleNamespace(effective_message=SimpleNamespace(reply_text=reply),
                                 effective_user=SimpleNamespace(id=user_id))
        data = {} if reader is None else dict(
            accuracy_reports=SimpleNamespace(path=self.path) if reader == 'default' else reader)
        context = SimpleNamespace(args=list(args), application=SimpleNamespace(bot_data=data))
        with patch.dict('os.environ', {}, clear=False):
            os.environ.pop('ZEYNAL_RESULT_SETTLEMENT_USER_IDS', None)
            if env is not None:
                os.environ['ZEYNAL_RESULT_SETTLEMENT_USER_IDS'] = env
            asyncio.run(cmd.telegram_command(update, context))
        return '\n'.join(c.args[0] for c in reply.await_args_list)


class ReplayTests(Harness):
    def test_both_simulations_replay_exactly(self):
        self.commit(self.games[0])
        report = self.replay()
        self.assertEqual(report['a']['status'], cmd.MATCH)
        self.assertEqual(report['b']['status'], cmd.MATCH)
        self.assertEqual((report['a']['seed'], report['b']['seed']), (20261108, 20261211))
        self.assertEqual(report['record'], 'VERIFIED_HASH')
        text = cmd.render(report)
        self.assertIn('Simülasyon A · P05–P95 (tohum 20261108, 10,000 senaryo): BİREBİR UYUMLU', text)
        self.assertIn('Simülasyon B · senaryolar (tohum 20261211, 10,000 senaryo): BİREBİR UYUMLU', text)
        self.assertIn('project_scores: yeniden hesaplanamaz', text)
        self.assertIn('tahmin isabeti veya kalibrasyon kanıtı değildir', text)
        self.assertIn(f"sürüm {MODEL_DIGEST[:8]} = çalışan sürüm", text)
        self.assertFalse(cmd._RUNNING.locked())

    def test_a_unique_prefix_finds_the_fixture(self):
        self.commit(self.games[0])
        self.assertEqual(self.replay(self.fixture[:8])['fixture_id'], self.fixture)
        with self.assertRaisesRegex(cmd.Unverifiable, '^FIXTURE_NOT_FOUND$'):
            self.replay('0' * 8 if not self.fixture.startswith('0' * 8) else 'f' * 8)
        self.assertFalse(cmd._RUNNING.locked())

    def test_an_ambiguous_prefix_is_refused(self):
        self.commit(self.games[0])
        twin = self.fixture[:8] + '0' * 56          # scratch archive only: a second id sharing the first 8 hex
        with sqlite3.connect(self.path) as db:
            row = db.execute('SELECT * FROM live_analysis_snapshots WHERE fixture_id=?', (self.fixture,)).fetchone()
            db.execute('INSERT INTO live_analysis_snapshots VALUES(?,?,?,?,?,?)', (row[0], twin, *row[2:]))
        with self.assertRaisesRegex(cmd.Unverifiable, '^FIXTURE_PREFIX_AMBIGUOUS$'):
            self.replay(self.fixture[:8])
        self.assertEqual(self.replay(self.fixture[:9] if self.fixture[8] != '0' else self.fixture)['a']['status'],
                         cmd.MATCH)
        self.assertFalse(cmd._RUNNING.locked())

    def test_a_changed_stored_output_is_reported_with_its_fields(self):
        def tamper(p):
            p['prediction']['simulation']['home_regulation_win_probability'] += 0.001
            p['prediction']['multilayer']['covariance_simulation']['simulations'] += 0   # unchanged
            scenarios = p['prediction']['multilayer']['covariance_simulation']
            key = next(k for k, v in scenarios.items() if isinstance(v, (int, float)) and not isinstance(v, bool)
                       and k not in ('seed', 'simulations', 'cross_team_pace_correlation', 'cross_team_pace_observations'))
            scenarios[key] = scenarios[key] + 1
        self.commit(self.games[0], mutate=tamper)
        report = self.replay()
        self.assertEqual(report['a']['status'], cmd.DIFFERENT)
        self.assertEqual(report['a']['differences'], ['home_regulation_win_probability'])
        self.assertEqual(report['b']['status'], cmd.DIFFERENT)
        self.assertEqual(len(report['b']['differences']), 1)
        self.assertIn('FARKLI · farklı alan 1: home_regulation_win_probability', cmd.render(report))

    def test_missing_input_is_never_defaulted_and_the_other_simulation_still_runs(self):
        self.commit(self.games[0], mutate=lambda p: p['history']['home'].pop('points_for_std'))
        report = self.replay()
        self.assertEqual(report['a'], dict(status=cmd.UNVERIFIABLE, reason='INPUT_MISSING:history.home.points_for_std'))
        self.assertEqual(report['b']['status'], cmd.MATCH)
        self.assertIn('Simülasyon A · P05–P95: DOĞRULANAMADI · INPUT_MISSING:history.home.points_for_std',
                      cmd.render(report))

    def test_unrecorded_or_invalid_inputs(self):
        cases = {
            'SIMULATION_A_NOT_RECORDED': lambda p: p['prediction'].update(simulation=None),
            'INPUT_INVALID:history.away.points_for_std': lambda p: p['history']['away'].update(points_for_std='10.4'),
            'INPUT_MISSING:simulations': lambda p: p['prediction']['simulation'].pop('simulations'),
        }
        for i, (reason, mutate) in enumerate(cases.items()):
            with self.subTest(reason=reason):
                self.setUp()
                self.commit(self.games[0], mutate=mutate)
                self.assertEqual(self.replay()['a'], dict(status=cmd.UNVERIFIABLE, reason=reason))
        self.setUp()
        self.commit(self.games[0], mutate=lambda p: p['prediction']['multilayer']['historical_profile']['teams'].pop('away'))
        self.assertEqual(self.replay()['b'], dict(
            status=cmd.UNVERIFIABLE, reason='INPUT_MISSING:historical_profile.teams.away.game_vectors'))

    def test_other_model_version_is_not_replayed(self):
        self.commit(self.games[0], model=OTHER)
        with patch.object(cmd, 'replay_a', side_effect=AssertionError('must not run')), \
                patch.object(cmd, 'replay_b', side_effect=AssertionError('must not run')):
            report = self.replay()
        self.assertEqual(report['record'], cmd.UNVERIFIABLE)
        self.assertEqual(report['reason'], 'RUNNING_MODEL_VERSION_NOT_RECORDED')
        self.assertEqual(report['versions'], [OTHER])
        text = cmd.render(report)
        self.assertIn(f'çalışan sürümün ({MODEL_DIGEST[:8]}) bu maç için kaydı yok', text)
        self.assertIn('Kayıtlı sürümler: bbbbbbbb', text)

    def test_a_hash_mismatch_is_refused(self):
        self.commit(self.games[0])
        with sqlite3.connect(self.path) as db:          # scratch archive only: drop the trigger, alter the payload
            db.execute('DROP TRIGGER live_analysis_no_update')
            db.execute("UPDATE live_analysis_snapshots SET payload=replace(payload, '112.9', '113.9')")
        with self.assertRaisesRegex(cmd.Unverifiable, '^SNAPSHOT_HASH_OR_RECORD_INVALID:'):
            self.replay()
        self.assertFalse(cmd._RUNNING.locked())

    def test_read_only_and_never_uses_ledger_get(self):
        self.commit(self.games[0])
        before = (file_sha(self.path), self.path.stat().st_mtime_ns)
        with patch.object(LiveAnalysisLedger, 'get', side_effect=AssertionError('get() may confirm receipts')):
            report = self.replay()
        self.assertEqual(report['a']['status'], cmd.MATCH)
        self.assertEqual((file_sha(self.path), self.path.stat().st_mtime_ns), before)

    def test_the_connection_is_read_only(self):
        self.commit(self.games[0])
        opened, statements = [], []
        real = sqlite3.connect

        def connect(target, *args, **kwargs):
            opened.append((target, kwargs.get('uri')))
            db = real(target, *args, **kwargs)
            db.set_trace_callback(statements.append)
            return db
        with patch.object(cmd.sqlite3, 'connect', connect):
            self.assertEqual(self.replay()['a']['status'], cmd.MATCH)
        self.assertEqual(len(opened), 1)
        self.assertTrue(opened[0][0].endswith('?mode=ro') and opened[0][1] is True)
        self.assertEqual(statements[0], 'PRAGMA query_only=ON')
        writes = [s for s in statements if s.split()[0].upper() in ('INSERT', 'UPDATE', 'DELETE', 'REPLACE', 'CREATE', 'DROP')]
        self.assertEqual(writes, [])

    def test_the_connection_refuses_writes(self):
        self.commit(self.games[0])
        before = file_sha(self.path)
        for statement in ("DELETE FROM live_analysis_snapshots",
                          "UPDATE live_analysis_snapshots SET sha256='x'",
                          "CREATE TABLE intruder(x)",
                          "INSERT INTO live_analysis_snapshots SELECT * FROM live_analysis_snapshots"):
            with self.subTest(statement=statement), closing(cmd._open_read_only(self.path)) as db:
                with self.assertRaisesRegex(sqlite3.OperationalError, 'readonly|query_only|read-only'):
                    db.execute(statement)
        # Even with query_only switched off again, the file mode still refuses the write.
        with closing(cmd._open_read_only(self.path)) as db:
            db.execute('PRAGMA query_only=OFF')
            with self.assertRaisesRegex(sqlite3.OperationalError, 'readonly'):
                db.execute("DELETE FROM live_analysis_snapshots")
        self.assertEqual(file_sha(self.path), before)

    def test_equality_keeps_types_null_order_and_refuses_nan(self):
        d = cmd._differences
        self.assertEqual(d(cmd._canonical({'x': None}), cmd._canonical({'x': 0})), ['x'])
        self.assertEqual(d(cmd._canonical({'x': 0}), cmd._canonical({'x': 0.0})), ['x'])
        self.assertEqual(d(cmd._canonical({'x': True}), cmd._canonical({'x': 1})), ['x'])
        self.assertEqual(d(cmd._canonical({'x': [1, 2]}), cmd._canonical({'x': [2, 1]})), ['x[0]', 'x[1]'])
        self.assertEqual(d(cmd._canonical({'x': 0.1 + 0.2}), cmd._canonical({'x': 0.3})), ['x'])
        self.assertEqual(d(cmd._canonical({'x': 0.30000000000000004}), cmd._canonical({'x': 0.1 + 0.2})), [])
        with self.assertRaises(ValueError):
            cmd._canonical({'x': float('nan')})
        # A NaN in a replayed output is reported as not verifiable, never as equal.
        self.commit(self.games[0])
        with patch.object(cmd, '_canonical', side_effect=ValueError('Out of range float values are not JSON compliant')):
            report = self.replay()
        self.assertEqual(report['a'], dict(status=cmd.UNVERIFIABLE, reason='REPLAY_FAILED:ValueError'))

    def test_recorded_and_running_python_are_shown(self):
        import platform
        running = platform.python_version()
        self.commit(self.games[0], mutate=lambda p: p.update(runtime_python=running))
        self.assertIn(f'Python: kayıt {running} · şimdi {running} · aynı', cmd.render(self.replay()))
        self.setUp()
        self.commit(self.games[0], mutate=lambda p: p.update(runtime_python='3.0.0'))
        report = self.replay()
        self.assertIn(f'Python: kayıt 3.0.0 · şimdi {running} · sürüm farklı', cmd.render(report))
        self.assertEqual(report['a']['status'], cmd.MATCH)     # equal output: reproduced, whatever the version
        self.setUp()
        self.commit(self.games[0], mutate=lambda p: p.pop('runtime_python', None))
        self.assertIn(f'Python: kayıtta sürüm yok · şimdi {running}', cmd.render(self.replay()))
        for empty in ('', None, 311):
            with self.subTest(recorded=empty):
                self.setUp()
                self.commit(self.games[0], mutate=lambda p, v=empty: p.update(runtime_python=v))
                self.assertIn(f'Python: kayıtta sürüm yok · şimdi {running}', cmd.render(self.replay()))

    def test_a_difference_counts_as_farkli_only_with_the_same_python(self):
        import platform
        running = platform.python_version()

        def tamper(version):
            def mutate(p):
                p['prediction']['simulation']['home_regulation_win_probability'] += 0.001
                if version is None:
                    p.pop('runtime_python', None)
                else:
                    p['runtime_python'] = version
            return mutate
        expected = {running: (cmd.DIFFERENT, None), '3.0.0': (cmd.UNVERIFIABLE, 'PYTHON_VERSION_MISMATCH'),
                    running + '1': (cmd.UNVERIFIABLE, 'PYTHON_VERSION_MISMATCH'),    # patch level counts
                    None: (cmd.UNVERIFIABLE, 'PYTHON_VERSION_UNRECORDED'),           # field missing
                    '': (cmd.UNVERIFIABLE, 'PYTHON_VERSION_UNRECORDED'),             # field empty
                    311: (cmd.UNVERIFIABLE, 'PYTHON_VERSION_UNRECORDED')}            # not a string
        for version, (status, reason) in expected.items():
            with self.subTest(version=version):
                self.setUp()
                self.commit(self.games[0], mutate=tamper(version))
                report = self.replay()
                self.assertEqual(report['a']['status'], status)
                self.assertEqual(report['a'].get('reason'), reason)
                self.assertEqual(report['a']['differences'], ['home_regulation_win_probability'])
                self.assertEqual(report['b']['status'], cmd.MATCH)
                text = cmd.render(report)
                if reason:
                    self.assertIn(f'Simülasyon A · P05–P95: DOĞRULANAMADI · {reason} · çıktı farkı 1 alan '
                                  '(neden kod mu Python mı ayırt edilemez)', text)
                    self.assertNotIn('FARKLI · farklı alan', text)
                else:
                    self.assertIn('FARKLI · farklı alan 1: home_regulation_win_probability', text)

    def test_differences_walk_nested_values_and_types(self):
        self.assertEqual(cmd._differences({'a': [1, 2], 'b': {'c': 1.0}}, {'a': [1, 3], 'b': {'c': 1}}), ['a[1]', 'b.c'])
        self.assertEqual(cmd._differences({'a': 1}, {'b': 1}), ['a', 'b'])
        self.assertEqual(cmd._differences([1], [1, 2]), ['(kök)'])
        self.assertEqual(cmd._canonical({'t': (1, 2)}), {'t': [1, 2]})


class TelegramTests(Harness):
    def test_usage_access_and_configuration(self):
        self.commit(self.games[0])
        self.assertIn('kapalı: yetkili kullanıcı yapılandırılmadı', self.run_command(['NBA', self.fixture], env=None))
        self.assertEqual(self.run_command(['NBA', self.fixture], user_id=7), '/simulasyon_dogrula için yetkiniz yok.')
        for args in ([], ['NBA'], ['NHL', self.fixture], ['NBA', 'xyz'], ['NBA', 'abc1234'], ['NBA', self.fixture, 'x']):
            with self.subTest(args=args):
                self.assertEqual(self.run_command(args), cmd.USAGE)
        self.assertIn('PRODUCTION_LEDGER_NOT_CONFIGURED', self.run_command(['NBA', self.fixture], reader=None))

    def test_end_to_end_reply(self):
        self.commit(self.games[0])
        text = self.run_command(['nba', self.fixture.upper()])
        self.assertIn('ZEYNAL | SİMÜLASYON TEKRAR ÜRETİMİ | NBA | salt okunur', text)
        self.assertEqual(text.count('BİREBİR UYUMLU'), 3)          # A, B and the scope sentence
        self.assertIn('Salt okunur: hiçbir kayıt yazılmadı, ağ isteği yapılmadı.', text)
        self.assertFalse(cmd._RUNNING.locked())

    def test_not_found_and_concurrency(self):
        self.commit(self.games[0])
        missing = 'f' * 64 if self.fixture != 'f' * 64 else 'e' * 64
        self.assertEqual(self.run_command(['NBA', missing]),
                         '/simulasyon_dogrula: DOĞRULANAMADI · FIXTURE_NOT_FOUND. Hiçbir şey yazılmadı.')
        self.assertTrue(cmd._RUNNING.acquire(blocking=False))
        try:
            self.assertEqual(self.run_command(['NBA', self.fixture]),
                             '/simulasyon_dogrula zaten çalışıyor; ikinci çalıştırma başlatılmadı.')
        finally:
            cmd._RUNNING.release()

    def test_unexpected_error_is_reported_without_a_result(self):
        self.commit(self.games[0])
        with patch.object(cmd, '_running_digest', side_effect=RuntimeError('x')):
            text = self.run_command(['NBA', self.fixture])
        self.assertEqual(text, '/simulasyon_dogrula çalıştırılamadı: RuntimeError. Hiçbir şey yazılmadı.')
        self.assertFalse(cmd._RUNNING.locked())
