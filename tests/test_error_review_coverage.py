"""Error review coverage line: settled records the pinned review covers vs leaves out (counted, not explained)."""
from unittest import TestCase
from unittest.mock import patch

from hybrid_engine.accuracy_view import render_error_review, render_versioned_accuracy
from tests.test_archive_inventory import A, Base, payload_for
from tests.test_season_archive_audit import NOW, START


def row(fixture, digest='a' * 64, actual=(100, 90), clock=START - 101):
    r = dict(fixture_id=fixture, model_digest=digest, actual=None if actual is None else list(actual))
    if clock is not None:
        r['prediction_generated_at_utc'] = clock
    return r


def review_of(*keys):
    groups = {}
    for digest, fixture in keys:
        g = groups.setdefault(digest, dict(cohort=dict(league='NBA', season='2026/2027', model_version='V',
                                                       model_digest=digest),
                                           n=0, day_clusters=1, cases=[], top_three_squared_error_share=1.0))
        g['cases'].append(dict(fixture_id=fixture, home='Ev', away='Dep', signed_total_error=1.0))
        g['n'] += 1
    return dict(groups=list(groups.values()))


def coverage(text):
    return [l for l in text.splitlines() if l.startswith('Hata incelemesi kapsamı:')]


class RenderTests(TestCase):
    def test_full_coverage(self):
        rows = [row('f1'), row('f2')]
        text = render_error_review(review_of(('a' * 64, 'f1'), ('a' * 64, 'f2')), rows)
        self.assertEqual(coverage(text), ['Hata incelemesi kapsamı: 2/2 sonuçlanmış kayıt'])
        self.assertEqual(text.splitlines()[-2], 'Hata incelemesi kapsamı: 2/2 sonuçlanmış kayıt')

    def test_records_left_out_are_counted_by_clock_field_only(self):
        rows = [row('f1'), row('f2', clock=None), row('f3', clock=None), row('f4'),
                row('f5', actual=None, clock=None)]                       # pending: never in the denominator
        text = render_error_review(review_of(('a' * 64, 'f1')), rows)
        self.assertEqual(coverage(text), ['Hata incelemesi kapsamı: 1/4 sonuçlanmış kayıt · dışarıda 3 '
                                          '(tahmin zamanı alanı yok 2 · diğer 1)'])

    def test_non_integer_clock_counts_as_missing(self):
        rows = [row('f1'), row('f2', clock='2026-12-01'), row('f3', clock=True)]
        rows[2]['prediction_generated_at_utc'] = 1.5
        text = render_error_review(review_of(('a' * 64, 'f1')), rows)
        self.assertIn('dışarıda 2 (tahmin zamanı alanı yok 2 · diğer 0)', text)

    def test_same_match_in_two_versions_is_two_records(self):
        rows = [row('f1'), row('f1', digest='b' * 64)]
        text = render_error_review(review_of(('a' * 64, 'f1')), rows)
        self.assertIn('Hata incelemesi kapsamı: 1/2 sonuçlanmış kayıt · dışarıda 1 '
                      '(tahmin zamanı alanı yok 0 · diğer 1)', text)

    def test_a_reviewed_record_missing_from_the_report_stops_the_render(self):
        with self.assertRaisesRegex(ValueError, 'ERROR_REVIEW_COVERAGE_MISMATCH'):
            render_error_review(review_of(('a' * 64, 'f9')), [row('f1')])
        with self.assertRaisesRegex(ValueError, 'ERROR_REVIEW_COVERAGE_MISMATCH'):   # reviewed but not settled
            render_error_review(review_of(('a' * 64, 'f1')), [row('f1', actual=None)])

    def test_records_in_groups_beyond_the_first_twelve_still_count_as_covered(self):
        keys = [(f'{i:02x}' * 32, f'f{i}') for i in range(14)]
        rows = [row(f, digest=d) for d, f in keys]
        text = render_error_review(review_of(*keys), rows)
        self.assertIn('… gösterilmeyen 2 grup (2 sonuçlanmış kayıt)', text)
        self.assertEqual(coverage(text), ['Hata incelemesi kapsamı: 14/14 sonuçlanmış kayıt'])

    def test_without_forecasts_no_line_is_added(self):
        self.assertEqual(coverage(render_error_review(review_of(('a' * 64, 'f1')))), [])


class LedgerTests(Base):
    """Real temporary ledger and the real pinned review."""

    def test_record_without_prediction_clock_is_outside_the_review_and_counted(self):
        p = payload_for(self.games[1], 'c' * 64)
        del p['prediction_generated_at_utc']                              # older seals may lack this field
        with patch('time.time', return_value=START - 100):
            self.ledger.commit(p)
        self.settle()
        rep = self.reader.read('NBA')
        settled = [f for f in rep['forecasts'] if f.get('actual') is not None]
        self.assertEqual(len(settled), 4)
        with patch('time.time', return_value=NOW + 86400):
            text = render_versioned_accuracy(rep, A)
        self.assertEqual(coverage(text), ['Hata incelemesi kapsamı: 3/4 sonuçlanmış kayıt · dışarıda 1 '
                                          '(tahmin zamanı alanı yok 1 · diğer 0)'])
        self.assertNotIn('cccccccc', text[text.index('HATA İNCELEMESİ'):])   # not reviewed, so no heading

    def test_full_coverage_on_a_clean_ledger(self):
        self.settle()
        with patch('time.time', return_value=NOW + 86400):
            text = render_versioned_accuracy(self.reader.read('NBA'), A)
        self.assertEqual(coverage(text), ['Hata incelemesi kapsamı: 3/3 sonuçlanmış kayıt'])
