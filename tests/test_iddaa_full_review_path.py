"""A matched İddaa fixture must reach the quote parser: the full success path, end to end."""
import importlib.util
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from hybrid_engine import iddaa_bulletin as ib
from hybrid_engine.production_markets import iddaa_quotes
from tests.test_season_archive_audit import NOW

START = NOW + 3 * 3600
CODE, TITLE = ib.LEAGUES['NBA']
CONFIG = {
    '2_114': dict(st=2, mt=2, mst=114, n='Toplam Sayı Alt/Üst (Uzt. Dahil) {0}'),
    '1_2': dict(st=2, mt=1, mst=2, n='Maç Sonucu (Uzt. Dahil)'),
}
MARKETS = [
    dict(i=11, t=2, st=114, s=1, sov='221.5', o=[dict(n='Alt', odd=1.85), dict(n='Üst', odd=1.95)]),
    dict(i=12, t=1, st=2, s=1, o=[dict(n='1', odd=1.70), dict(n='2', odd=2.10)]),
]


def ctx():
    return dict(league='NBA', fixture_id='SYNTHETIC-FULL-PATH', fixture_start_utc=START,
                home=dict(official_name='Boston Celtics'), away=dict(official_name='Orlando Magic'))


def bulletin(root):
    b = ib.Bulletin(Path(root), clock=lambda: NOW)
    event = dict(i=77, ci=CODE, sid=2, s=0, d=START, hn='Boston', an='Orlando', m=MARKETS)
    docs = {ib.COMPETITIONS: [dict(i=CODE, si='2', n=TITLE)], ib.MARKETS: dict(m=CONFIG),
            ib.EVENTS: dict(isdiff=False, events=[event])}
    b.document = lambda url, lifetime, deadline: (NOW, docs[url], 'd' * 64)
    return b


class FullReviewPathTests(TestCase):
    def test_comparison_module_is_absent_in_this_release(self):
        # The regression: this optional module was imported unconditionally.
        self.assertIsNone(importlib.util.find_spec('hybrid_engine.iddaa_comparison'))

    def test_matched_fixture_returns_a_record_and_quotes(self):
        with TemporaryDirectory() as tmp, patch('time.time', return_value=NOW):
            b = bulletin(tmp)
            record = b.review('NBA', ctx(), return_observation=True)
            self.assertIsInstance(record, dict, (record, b.last_failure))
            self.assertIsNone(b.last_failure)
            self.assertEqual(record['fixture_id'], 'SYNTHETIC-FULL-PATH')
            self.assertEqual(len(record['events']), 1)
            quotes = iddaa_quotes(record, ctx(), ctx(), NOW)
        kinds = sorted((q['payload']['market'], q['payload']['period'], q['payload']['line']) for q in quotes)
        self.assertEqual(kinds, [('TOTAL', 'FULL', 221.5), ('WINNER', 'FULL', 0.0)])
        total = next(q for q in quotes if q['payload']['market'] == 'TOTAL')
        self.assertEqual(total['payload']['prices'], dict(under=1.85, over=1.95))
        self.assertEqual(total['payload']['source_provider'], 'IDDAA')

    def test_bulletin_observation_is_still_published(self):
        with TemporaryDirectory() as tmp, patch('time.time', return_value=NOW):
            record = bulletin(tmp).review('NBA', ctx(), return_observation=True)
            files = list(Path(tmp).glob('bulletin-*.json'))
            self.assertEqual(len(files), 1)
            self.assertEqual(json.loads(files[0].read_text())['fixture_id'], record['fixture_id'])

    def test_background_first_half_capture_reports_the_missing_index(self):
        with TemporaryDirectory() as tmp, patch('time.time', return_value=NOW):
            b = bulletin(tmp)
            out = b.review('NBA', first_only=True)
        self.assertIn('karşılaştırma dizini', out)
        self.assertEqual(b.last_failure['code'], 'IDDAA_COMPARISON_INDEX_NOT_INSTALLED')

    def test_index_is_used_when_installed(self):
        calls = []

        class Index:
            @staticmethod
            def first_path(root, league, e):
                return Path(root) / 'none'

            @staticmethod
            def indexable(e, now):
                return True

            @staticmethod
            def remember(root, record, pin, now):
                calls.append(pin)
        with TemporaryDirectory() as tmp, patch('time.time', return_value=NOW), \
                patch.dict('sys.modules', {'hybrid_engine.iddaa_comparison': Index}):
            record = bulletin(tmp).review('NBA', ctx(), return_observation=True)
        self.assertIsInstance(record, dict)
        self.assertEqual(len(calls), 1)
