"""/piyasa_karnesi: sealed line vs sealed forecast on settled games; read-only, no versions pooled silently."""
import ast
import asyncio
import hashlib
import os
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import AsyncMock, patch

import hybrid_engine.market_scorecard as ms
from tests.test_archive_inventory import Base, payload_for
from tests.test_live_evaluation import quote
from tests.test_season_archive_audit import START

ROOT = Path(__file__).resolve().parents[1]
DAY = 86400


def row(i=0, *, model=(110, 100), line=(205, 5), actual=(112, 98), final=None, digest='a' * 64, fixture=None, day=None, archived=0):
    final = final or actual
    return dict(league='NBA', fixture_id=fixture or f'g{i}', model_digest=digest, archived=archived,
                day=day or f'd{i:03d}', overtime=final != actual, line=dict(total=line[0], margin=line[1]),
                model=dict(total=sum(model), margin=model[0] - model[1]), actual=dict(total=sum(actual), margin=actual[0] - actual[1]),
                final=dict(total=sum(final), margin=final[0] - final[1]))


class MetricTests(TestCase):
    def test_direction_and_error_of_model_and_line_on_the_same_games(self):
        # model 210, line 205: over. Results 212 (hit), 200 (miss), 205 (on the line), 208 (hit)
        rows = [row(0, actual=(112, 100)), row(1, actual=(100, 100)), row(2, actual=(105, 100)), row(3, actual=(106, 102))]
        c = ms.cell(rows, 'total')
        self.assertEqual((c['n'], c['hits'], c['decided'], c['equal']), (4, 2, 3, 1))
        self.assertAlmostEqual(c['model_mae'], (2 + 10 + 5 + 2) / 4)
        self.assertAlmostEqual(c['line_mae'], (7 + 5 + 0 + 3) / 4)
        self.assertAlmostEqual(c['difference'], c['model_mae'] - c['line_mae'])
        self.assertAlmostEqual(c['bias'], (-2 + 10 + 5 + 2) / 4)
        self.assertEqual((c['low'], c['high']), (None, None))                   # four days: no interval
        self.assertEqual(ms.verdict(c), 'Hüküm yok: en az 30 maç ve 10 ayrı gün gerekir.')

    def test_margin_uses_the_home_minus_away_line(self):
        c = ms.cell([row(line=(205, 5), model=(110, 100), actual=(108, 100))], 'margin')     # model +10, line +5, result +8
        self.assertEqual((c['hits'], c['decided'], c['model_mae'], c['line_mae']), (1, 1, 2, 3))
        c = ms.cell([row(line=(205, 5), model=(100, 99), actual=(108, 100))], 'margin')      # model +1: under the line
        self.assertEqual((c['hits'], c['decided']), (0, 1))

    def test_overtime_games_never_enter_the_main_numbers(self):
        rows = [row(0), row(1, actual=(100, 100), final=(112, 108))]             # 200 in regulation, 220 with overtime
        c = ms.cell(rows, 'total')
        self.assertEqual((c['n'], c['overtime'], c['hits'], c['decided']), (1, 1, 1, 1))
        self.assertEqual(c['overtime_hits'], (1, 1, 0))                          # judged against 220, not 200

    def test_games_without_a_line_are_counted_not_guessed(self):
        c = ms.cell([row(0, line=(None, 5)), row(1)], 'total')
        self.assertEqual((c['settled'], c['no_line'], c['n']), (2, 1, 1))
        self.assertEqual(ms.cell([row(0, line=(None, None))], 'total')['n'], 0)

    def test_gap_buckets_are_half_open_and_cover_every_game(self):
        rows = [row(i, model=(105 + g, 100)) for i, g in enumerate((1.99, 2, 4.99, 5, 30))]
        buckets = ms.cell(rows, 'total')['buckets']
        self.assertEqual([b[2] for b in buckets], [1, 2, 2])

    def test_the_interval_resamples_days_and_is_reproducible(self):
        rows = [row(i, day=f'd{(i * i) % 23}', actual=(100 + (7 * i) % 17, 101 + (i * i) % 5)) for i in range(61)]
        first = ms.difference_interval(rows, 'total')
        self.assertEqual(first, ms.difference_interval(list(reversed(rows)), 'total'))
        self.assertLessEqual(first[1], first[0]); self.assertGreaterEqual(first[2], first[0])
        one_night = [dict(r, day='d0') for r in rows]
        self.assertEqual(ms.difference_interval(one_night, 'total')[1:], (None, None))

    def test_rows_take_regulation_and_final_scores_from_the_verified_result_and_skip_pending(self):
        base = dict(league='NBA', model_digest='a' * 64, prediction=[110, 100], first_archived_at_utc=1, fixture_start_utc=1798765200)
        report = dict(forecasts=[dict(base, fixture_id='ot', actual=[100, 100], final_with_ot=[112, 108]),
                                 dict(base, fixture_id='reg', actual=[101, 99], final_with_ot=[101, 99]),
                                 dict(base, fixture_id='wait', actual=None)])
        notes = {('NBA', f, 'a' * 64): dict(total=205, margin=None) for f in ('ot', 'reg')}
        rows = ms.rows_from(report, notes)
        self.assertEqual([(r['fixture_id'], r['overtime'], r['actual']['total'], r['final']['total']) for r in rows],
                         [('ot', True, 200, 220), ('reg', False, 200, 200)])
        self.assertEqual(rows[0]['day'], '2026-12-31')                   # 20:00 New York on New Year's Eve, 04:00 TSI on 01.01
        with self.assertRaisesRegex(ValueError, 'REPORT_EVALUATION_COUNT_SET_MISMATCH'):
            ms.rows_from(report, {})

    def test_one_forecast_per_game_the_earliest_over_versions(self):
        rows = [row(fixture='g', digest='b' * 64, archived=5), row(fixture='g', digest='a' * 64, archived=9), row(1)]
        self.assertEqual(sorted((r['fixture_id'], r['archived']) for r in ms.first_per_game(rows)), [('g', 5), ('g1', 0)])


class BlendTests(TestCase):
    def test_the_midpoint_is_scored_on_the_same_games_with_weight_one_half(self):
        # total: model 210, line 205, midpoint 207.5; results 212 and 200
        c = ms.cell([row(0, actual=(112, 100)), row(1, actual=(100, 100))], 'total')
        self.assertAlmostEqual(c['blend_mae'], (4.5 + 7.5) / 2)
        self.assertAlmostEqual(c['blend'], c['blend_mae'] - c['line_mae'])
        self.assertEqual((c['blend_low'], c['blend_high']), (None, None))
        self.assertEqual(ms.blend_verdict(c), '')
        self.assertAlmostEqual(ms.cell([row(model=(110, 100), line=(205, 5), actual=(108, 100))], 'margin')['blend_mae'], .5)

    def test_two_opposite_errors_cancel_so_the_midpoint_can_beat_both(self):
        rows = [row(i, model=(110, 100), line=(200, 5), actual=(105, 100)) for i in range(40)]        # 210 and 200, result 205
        c = ms.cell(rows, 'total')
        self.assertEqual((c['model_mae'], c['line_mae'], c['blend_mae']), (5, 5, 0))
        self.assertLess(c['blend_high'], 0)
        self.assertIn('Orta nokta piyasadan iyi', ms.blend_verdict(c))

    def test_only_the_interval_and_the_minimums_decide(self):
        says = lambda low, high, n=100: ms.blend_verdict(dict(n=n, blend_low=low, blend_high=high))
        self.assertIn('ayırt edilemiyor', says(-.3, .2)); self.assertIn('ayırt edilemiyor', says(-.3, 0))
        self.assertIn('piyasadan iyi', says(-.5, -.1)); self.assertIn('piyasadan kötü', says(.1, .5))
        self.assertEqual(says(-.5, -.1, n=29), ''); self.assertEqual(says(None, None), '')

    def test_the_card_shows_the_midpoint_and_the_handicap_side_counts(self):
        rows = RenderTests().rows()
        rows[0]['line'].update(total=None, margin=None, side_unproven=True)           # the handicap note is not repeated under TOPLAM
        rows[1]['line'].update(side_agreement=True); rows[2]['line'].update(side_agreement=False)
        text = ms.render('NBA', dict(pending=0), rows, 'a' * 64)
        self.assertEqual(text.count('• Orta nokta (yarı model, yarı piyasa): hata '), 2)
        self.assertEqual(text.count('bunların 1 tanesinde handikap vardı'), 1)
        self.assertIn('tarafı bilinen 2 maçın 1 tanesinde doğru tarafı buldu', text)


class VerdictTests(TestCase):
    def verdict(self, wilson, low, high, decided=100):
        return ms.verdict(dict(decided=decided, wilson=wilson, low=low, high=high))

    def test_only_the_intervals_decide(self):
        self.assertEqual(self.verdict((.45, .62), -.4, .5), 'Yön yazı turadan ayırt edilemiyor. Model ile piyasanın yakınlığı ayırt edilemiyor.')
        self.assertEqual(self.verdict((.51, .62), -.9, -.1), 'Yön yazı turadan iyi. Model sonuca piyasadan daha yakın.')
        self.assertEqual(self.verdict((.30, .49), .1, .9), 'Yön yazı turadan kötü. Piyasa sonuca modelden daha yakın.')
        self.assertTrue(self.verdict((.6, .9), -2, -1, decided=29).startswith('Hüküm yok'))


class EndToEndTests(Base):
    def setUp(self):
        super().setUp()
        self.settle()
        p = payload_for(self.games[1], 'c' * 64)
        p['prediction'].update(home=118, away=110)
        p['market_snapshot'] = [quote(line=210.5), quote(line=220.5), quote(line=221.5), quote(line=99.5, period='1H'),
                                quote(market='HOME_HANDICAP', line=-3.5, handicap_orientation_verified=True),
                                quote(market='HOME_HANDICAP', line=9.5)]                      # orientation unknown: not used
        with patch('time.time', return_value=START - 100):
            self.ledger.commit(p)

    def sha(self):
        return hashlib.sha256(self.path.read_bytes()).hexdigest(), self.path.stat().st_mtime_ns

    def test_the_line_is_the_median_of_the_seals_own_full_game_quotes_and_nothing_is_written(self):
        before = self.sha()
        report, notes = ms.ScorecardReader(self.path).read('NBA')
        rows = ms.rows_from(report, notes)
        r = next(r for r in rows if r['model_digest'] == 'c' * 64)
        self.assertEqual(r['line'], dict(total=220.5, margin=3.5, side_unproven=False, side_agreement=None))
        self.assertEqual(r['model'], dict(total=228, margin=8))
        self.assertTrue(all((x['line']['total'], x['line']['margin'], x['line']['side_unproven']) == (None, None, False) for x in rows if x is not r))
        text = ms.build(self.path, 'NBA')
        self.assertIn('PİYASA KARNESİ · NBA · yalnızca okuma', text)
        self.assertIn('CLV_NOT_VERIFIED', text); self.assertIn('NOT_CALIBRATED', text)
        self.assertIn('(çalışan sürüm): sonuçlanmış tahmin yok', text)
        self.assertEqual(self.sha(), before)

    def test_command_access_usage_and_one_league_failure(self):
        def run(args, user_id=42, env='42', path=self.path):
            reply = AsyncMock()
            update = SimpleNamespace(effective_message=SimpleNamespace(reply_text=reply), effective_user=SimpleNamespace(id=user_id))
            context = SimpleNamespace(args=args, application=SimpleNamespace(bot_data=dict(
                accuracy_reports=None if path is None else SimpleNamespace(path=path))))
            with patch.dict('os.environ', {}, clear=False):
                os.environ.pop('ZEYNAL_RESULT_SETTLEMENT_USER_IDS', None)
                if env is not None:
                    os.environ['ZEYNAL_RESULT_SETTLEMENT_USER_IDS'] = env
                asyncio.run(ms.telegram_command(update, context))
            return '\n'.join(c.args[0] for c in reply.await_args_list)
        self.assertIn('yetkili kullanıcı yapılandırılmadı', run(['NBA'], env=None))
        self.assertEqual(run(['NBA'], user_id=7), '/piyasa_karnesi için yetkiniz yok.')
        self.assertEqual(run(['WNBA']), ms.USAGE); self.assertEqual(run(['NBA', 'X']), ms.USAGE)
        self.assertIn('PRODUCTION_LEDGER_NOT_CONFIGURED', run(['NBA'], path=None))
        self.assertIn('PİYASA KARNESİ · NBA', run(['nba']))
        real = ms.build
        with patch.object(ms, 'build', lambda path, league: real(path, league) if league == 'NBA' else (_ for _ in ()).throw(
                ValueError('REPORT_READ_DEADLINE'))), self.assertLogs(ms.LOG, 'WARNING'):
            text = run([])
        self.assertIn('PİYASA KARNESİ · NBA · yalnızca okuma', text)
        self.assertIn('EUROLEAGUE: okunamadı (REPORT_READ_DEADLINE)', text)
        self.assertFalse(ms._RUNNING.locked())


class RenderTests(TestCase):
    def rows(self):
        rows = [row(i, day=f'd{i % 15}', actual=(105 + i % 12, 101), archived=i) for i in range(45)]
        rows += [row(i, digest='b' * 64, archived=100 + i) for i in range(12)] + [row(99, digest='c' * 64)]
        return rows

    def test_versions_stay_apart_small_ones_are_only_counted_and_no_identifiers_appear(self):
        text = ms.render('NBA', dict(pending=3, excluded_count=0), self.rows(), 'a' * 64)
        self.assertIn('Sonuçlanan: 58 tahmin, 46 maç · bekleyen 3', text)
        self.assertIn('• aaaaaaaa (çalışan sürüm) · TOPLAM: 45 maç', text)
        self.assertIn('• bbbbbbbb · TOPLAM: 12 maç', text)
        self.assertNotIn('cccccccc', text); self.assertIn('1 sürümde 10 tahminden az var (toplam 1)', text)
        self.assertNotIn('g1', text)
        self.assertIn('→ ', text)

    def test_nothing_settled(self):
        self.assertIn('Sonuçlanmış tahmin yok; karne çıkarılmadı.', ms.render('EUROCUP', dict(pending=2), [], 'a' * 64))


class ContractTests(TestCase):
    def test_module_only_reads(self):
        source = (ROOT / 'hybrid_engine/market_scorecard.py').read_text()
        names = {n.id for n in ast.walk(ast.parse(source)) if isinstance(n, ast.Name)} | {
            n.attr for n in ast.walk(ast.parse(source)) if isinstance(n, ast.Attribute)}
        self.assertFalse(names & {'commit', 'execute', 'connect', 'fetch', 'write_text', 'write_bytes', 'open', 'requests'})
