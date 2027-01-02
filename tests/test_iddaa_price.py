"""İddaa fiyat karşılaştırması: same line only, both margins removed, nothing requested or changed."""
import ast
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, patch

from hybrid_engine import iddaa_price as ip
from hybrid_engine.universal_premium_ui import present
from tests.test_live_evaluation import quote
from tests.test_strength_rating import snapshot as sealed_snapshot

ROOT = Path(__file__).resolve().parents[1]


def q(market, line, first, second, *, source='THE_ODDS_API', book='FanDuel', **extra):
    names = ('over', 'under') if source != 'IDDAA' or market == 'TOTAL' else ('home', 'away')
    p = dict(market=market, period='FULL', line=line, bookmaker=book, source_provider=source, prices=dict(zip(names, (first, second))))
    p.update(dict(declared_scope='INCLUDING_OVERTIME', handicap_orientation_verified=False) if source == 'IDDAA'
             else dict(handicap_orientation_verified=True), **extra)
    return dict(payload=p, sha256='x')


def iddaa(market, line, first, second, **extra):
    return q(market, line, first, second, source='IDDAA', book='İddaa', **extra)


def snap(*quotes):
    return dict(market_snapshot=list(quotes), home=dict(official_name='Charlotte <b>'), away=dict(official_name='Cleveland'),
                created_at_utc=1000, prediction_generated_at_utc=990)


class CompareTests(TestCase):
    def test_same_line_gives_fair_price_cost_and_needed_hit_rate(self):
        text = ip.block(snap(iddaa('TOTAL', 217.5, 1.65, 1.61), q('TOTAL', 217.5, 1.9, 1.9), q('TOTAL', 217.5, 1.8, 2.0, book='BetMGM')), 1000)
        row, = ip.compare(snap(iddaa('TOTAL', 217.5, 1.65, 1.61), q('TOTAL', 217.5, 1.9, 1.9), q('TOTAL', 217.5, 1.8, 2.0, book='BetMGM'))['market_snapshot'])
        self.assertAlmostEqual(row['chance'], (.5 + 2.0 / 3.8) / 2); self.assertEqual(row['books'], 2)
        self.assertIn('İddaa %23 · diğerleri %5 (en çok 2 şirket)', text)
        self.assertIn('ÜST: 1,65 · adil 1,95 · 100 TL’de −15', text.replace('-', '−'))
        self.assertIn('ALT: 1,61 · adil 2,05 · 100 TL’de −22', text.replace('-', '−'))
        self.assertIn('1,61 oranda %62', text); self.assertIn('Bahis önerisi değildir.', text)
        self.assertNotIn('❗', text); self.assertNotIn('değişmiş olabilir', text)

    def test_the_handicap_needs_the_sign_and_neighbourhood_of_the_others(self):
        other = q('HOME_HANDICAP', 3.5, 1.9, 1.9)
        self.assertEqual(ip.compare([iddaa('HOME_HANDICAP', 3.5, 1.55, 1.72), other])[0]['chance'], .5)
        for line in (-3.5, 7.5, 0.0):
            self.assertEqual(ip.compare([iddaa('HOME_HANDICAP', line, 1.55, 1.72), other]), [])
        self.assertEqual(ip.compare([iddaa('HOME_HANDICAP', 3.5, 1.55, 1.72)]), [])
        self.assertEqual(ip.compare([iddaa('HOME_HANDICAP', 3.5, 1.55, 1.72), q('HOME_HANDICAP', 3.5, 1.9, 1.9, handicap_orientation_verified=None)]), [])

    def test_another_line_is_named_but_never_converted(self):
        for line, typical, market, side in ((226.5, 225.5, 'TOTAL', 'ALT'), (224.5, 225.5, 'TOTAL', 'ÜST'),
                                            (2.5, 1.5, 'HOME_HANDICAP', 'Charlotte'), (-13.5, -12.5, 'HOME_HANDICAP', 'Cleveland +13,5')):
            text = ip.block(snap(iddaa(market, line, 1.65, 1.61), q(market, typical, 1.9, 1.9)), 1000)
            self.assertRegex(text, rf'fark 1,0 sayı, {side.replace("+", "[+]")}.* lehine')
            self.assertNotIn('adil', text); self.assertIn('payını kapatmaz', text)

    def test_one_book_through_two_feeds_counts_once_and_the_shared_line_is_preferred(self):
        espn = q('TOTAL', 217.5, 1.9, 1.9, source='ESPN', book='Draft Kings')
        espn['payload'].pop('prices'); espn['payload'].update(decimal_over_or_home_cover=1.9, decimal_under_or_away_cover=1.9)
        rows = ip.compare([iddaa('TOTAL', 219.5, 1.63, 1.63), iddaa('TOTAL', 217.5, 1.5, 1.8), q('TOTAL', 217.5, 1.9, 1.9, book='DraftKings'), espn])
        self.assertEqual((rows[0]['line'], rows[0]['books']), (217.5, 1))

    def test_a_better_price_is_flagged_as_something_to_check(self):
        text = ip.block(snap(iddaa('WINNER', 0., 2.3, 1.45), q('WINNER', 0., 1.9, 1.9)), 99999)
        self.assertIn('100 TL’de +15 ❗', text); self.assertIn('hatalı oran da olabilir', text)
        self.assertIn('Charlotte &lt;b&gt;', text); self.assertIn('değişmiş olabilir', text)

    def test_unusable_offers_give_no_text(self):
        for bad in ([], None, [quote(market='TOTAL', line=220.5)], [iddaa('TOTAL', 217.5, 1.65, 1.61, declared_scope='REGULATION_ONLY')],
                    [iddaa('TOTAL', 217.5, 1.65, 1.0)], [iddaa('TOTAL', 217.5, 1.65, True)], [iddaa('TOTAL', 217.5, 1.6, 1.6, period='1H')], [{}, 1]):
            self.assertIsNone(ip.block(dict(snap(), market_snapshot=bad), 1000))


class DeliveryTests(IsolatedAsyncioTestCase):
    async def deliver(self, **patched):
        from tests.test_second_source_shadow import load_main
        main, sent, result = load_main(), [], dict(status='ANALYSIS_OK', new_record=False, html='x', snapshot=sealed_snapshot())

        async def analyze(*args):
            return deepcopy(result)
        ctx = SimpleNamespace(application=SimpleNamespace(bot_data=dict(verified_analysis_service=SimpleNamespace(analyze=analyze))))
        message = SimpleNamespace(text='/analyze NBA 2027-01-03 Detroit Pistons vs Minnesota', reply_text=AsyncMock())
        with patch.object(main, 'reply_analysis', AsyncMock(side_effect=lambda u, c, report, s: sent.append(report))), patch.object(ip, 'block', **patched):
            await main.analyze_command(SimpleNamespace(message=message), ctx)
        return sent[0]

    async def test_the_analysis_is_the_same_with_or_without_the_block(self):
        plain = await self.deliver(return_value=None)
        self.assertNotIn('price_block', plain)
        self.assertEqual(await self.deliver(return_value='💰'), dict(plain, price_block='💰'))
        with self.assertLogs('zeynal-core', 'WARNING'):
            self.assertEqual(await self.deliver(side_effect=RuntimeError('boom')), plain)

    async def test_it_follows_the_cards_and_the_rating_but_never_an_archived_one(self):
        report = dict(status='ANALYSIS_OK', new_record=False, html='x', snapshot=sealed_snapshot())
        shown = '\n\n'.join(present(dict(report, strength_block='⚖️ GÜÇ', price_block='💰 FİYAT'), {}, 1)['html_parts'])
        self.assertTrue(shown.endswith('⚖️ GÜÇ\n\n💰 FİYAT'))
        self.assertNotIn('FİYAT', ''.join(present(dict(report, status='ABSTAIN', archived_snapshot=True, price_block='💰 FİYAT'), {}, 1)['html_parts']))


class ContractTests(TestCase):
    def test_read_only_without_any_source(self):
        tree = ast.parse((ROOT / 'hybrid_engine/iddaa_price.py').read_text())
        self.assertEqual({n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}, {'datetime', 'statistics', 'zoneinfo', 'hybrid_engine.market_scorecard'})
