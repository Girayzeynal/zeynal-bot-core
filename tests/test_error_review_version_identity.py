"""Error review version identity: group headings carry MODEL_DIGEST and model version; values unchanged."""
import re
from unittest import TestCase
from unittest.mock import patch

from hybrid_engine.accuracy_view import ERROR_REVIEW_GROUPS, render_error_review, render_versioned_accuracy
from hybrid_engine.forecast_error_review import render_summary
from hybrid_engine.predictions_command import split_plain
from tests.test_archive_inventory import A, B, Base
from tests.test_season_archive_audit import NOW

HEADING = re.compile(r'(\S+) · Sonuç (\d+) · Gün kümesi (\d+)')


def group(i, n=3, digest=None, version='V_TEST', league='NBA', share=.5):
    digest = digest or f'{i:02x}' * 32
    cases = [dict(home=f'Ev{i}-{k}', away=f'Dep{i}-{k}', signed_total_error=(-1) ** k * (10.25 - k)) for k in range(n)]
    return dict(cohort=dict(league=league, season='2026/2027', model_version=version, model_digest=digest),
                n=n, day_clusters=min(n, 2), cases=cases, top_three_squared_error_share=share if n else None)


def report(groups):
    return dict(groups=groups)


class RenderTests(TestCase):
    def test_values_and_order_match_the_pinned_summary_apart_from_headings(self):
        groups = [group(1), group(2, n=0), group(3, n=1, share=1.0), group(4, n=5, share=.331)]
        pinned = render_summary(report(groups)).splitlines()
        view = render_error_review(report(groups)).splitlines()
        self.assertEqual(len(view), len(pinned))
        shown = [g for g in groups if g['n']]
        k = 0
        for a, b in zip(view, pinned):
            m = HEADING.fullmatch(b)
            if m is None:
                self.assertEqual(a, b)                                    # case lines, shares, notes identical
                continue
            g = shown[k]; k += 1
            self.assertEqual(a, f"NBA · {g['cohort']['model_digest'][:8]} · V_TEST · "
                                f"Sonuç {m[2]} · Gün kümesi {m[3]}")
        self.assertEqual(k, 3)                                            # the n=0 group is skipped, as before

    def test_groups_beyond_the_first_twelve_are_counted_in_one_line(self):
        groups = [group(i) for i in range(ERROR_REVIEW_GROUPS)] + [group(20, n=4), group(21, n=0), group(22, n=2)]
        text = render_error_review(report(groups))
        self.assertEqual(len([l for l in text.splitlines() if ' · Sonuç ' in l]), ERROR_REVIEW_GROUPS)
        self.assertIn('… gösterilmeyen 2 grup (6 sonuçlanmış kayıt)', text)       # the n=0 group is not counted
        self.assertNotIn('Ev20-', text)
        self.assertNotIn('Ev22-', text)
        self.assertTrue(text.endswith('otomatik kalibrasyon yapılmadı.'))
        exactly = render_error_review(report(groups[:ERROR_REVIEW_GROUPS]))
        self.assertNotIn('gösterilmeyen', exactly)

    def test_same_twelve_groups_as_the_pinned_summary(self):
        self.assertEqual(ERROR_REVIEW_GROUPS, 12)
        groups = [group(i, n=1 + i % 3) for i in range(15)]
        pinned = [HEADING.fullmatch(l) for l in render_summary(report(groups)).splitlines()]
        pinned = [(m[2], m[3]) for m in pinned if m]
        view = [re.search(r'Sonuç (\d+) · Gün kümesi (\d+)$', l) for l in render_error_review(report(groups)).splitlines()]
        self.assertEqual([(m[1], m[2]) for m in view if m], pinned)
        self.assertEqual(len(pinned), 12)

    def test_heading_is_only_digest_and_model_version(self):
        text = render_error_review(report([group(1)]))
        self.assertIn('NBA · 01010101 · V_TEST · Sonuç 3 · Gün kümesi 2', text.splitlines())
        for word in ('ÇALIŞAN', 'ESKİ', 'SÜRÜM'):                         # no role interpretation (user decision)
            self.assertNotIn(word, text)

    def test_long_model_version_is_truncated_and_the_reply_still_splits_into_sendable_messages(self):
        groups = [group(i, version='X' * 400) for i in range(20)]
        text = render_error_review(report(groups))
        heading = next(l for l in text.splitlines() if ' · Sonuç ' in l)
        self.assertIn(' · ' + 'X' * 100 + ' · Sonuç', heading)
        self.assertNotIn('X' * 101, text)
        self.assertTrue(all(len(l.encode('utf-16-le')) // 2 < 300 for l in text.splitlines()))
        chunks = list(split_plain(text))
        self.assertEqual(''.join(chunks), text)
        self.assertTrue(all(len(c.encode('utf-16-le')) // 2 <= 3500 for c in chunks))


class LedgerTests(Base):
    """Real temporary ledger: the same match sealed by two versions shows under two labelled headings."""

    def test_same_match_in_two_versions_has_two_headings(self):
        self.settle()
        rep = self.reader.read('NBA')
        with patch('time.time', return_value=NOW + 86400):
            text = render_versioned_accuracy(rep, A)
        review = text[text.index('HATA İNCELEMESİ'):]
        lines = review.splitlines()
        heads = [l for l in lines if ' · Sonuç ' in l]
        self.assertEqual(len(heads), 2)
        self.assertEqual(sorted(h[:14] for h in heads), sorted([f'NBA · {A[:8]}', f'NBA · {B[:8]}']))
        self.assertFalse(any('ÇALIŞAN' in h or 'ESKİ' in h for h in heads))
        b = next(i for i, l in enumerate(lines) if l.startswith(f'NBA · {B[:8]} · '))
        a = next(i for i, l in enumerate(lines) if l.startswith(f'NBA · {A[:8]} · '))
        under_b = lines[b + 1]                                            # B sealed one match
        self.assertIn(' | Toplam hata ', under_b)
        block_a = lines[a + 1:b] if a < b else lines[a + 1:]
        self.assertIn(under_b.split(' | ')[0], [l.split(' | ')[0] for l in block_a])   # same match under A too

    def test_no_section_when_no_group_has_a_settled_record(self):
        import hybrid_engine.forecast_error_review as fer
        self.settle()
        rep = self.reader.read('NBA')
        with patch('time.time', return_value=NOW + 86400), \
                patch.object(fer, 'review', lambda forecasts, asof_utc: dict(groups=[group(1, n=0)])):
            text = render_versioned_accuracy(rep, A)
        self.assertNotIn('HATA İNCELEMESİ', text)
