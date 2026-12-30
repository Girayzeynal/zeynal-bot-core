"""Resmî rapor 403 (30.12.2026): the official PDF requested directly from the NBA CDN by its file name."""
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from hybrid_engine import current_roster as cr
from hybrid_engine.current_roster import CurrentRosterReview, NBA_COM_INJURY_URL, context_for, season_index
from tests import test_current_roster as f
from tests.test_official_report_link import NOW, URL, extract, receipt

SLOTS = ['https://ak-static.cms.nba.com/referee/injury/Injury-Report_2026-11-16_11_00AM.pdf',
         URL,                                                                          # 10:45 AM ET
         'https://ak-static.cms.nba.com/referee/injury/Injury-Report_2026-11-16_10_30AM.pdf']


class SlotTests(TestCase):
    def test_latest_quarter_hour_slots_newest_first_in_eastern_time(self):
        self.assertEqual(cr.direct_report_urls(NOW + 7 * 60), SLOTS)                  # 11:07 AM ET
        self.assertEqual(cr.direct_report_urls(NOW), SLOTS)

    def test_twelve_hour_names_and_daylight_saving(self):
        noon = int(datetime(2026, 7, 1, 16, 5, tzinfo=timezone.utc).timestamp())    # 12:05 PM EDT
        self.assertEqual(cr.direct_report_urls(noon, count=2),
                         ['https://ak-static.cms.nba.com/referee/injury/Injury-Report_2026-07-01_12_00PM.pdf',
                          'https://ak-static.cms.nba.com/referee/injury/Injury-Report_2026-07-01_11_45AM.pdf'])
        night = int(datetime(2026, 12, 30, 5, 20, tzinfo=timezone.utc).timestamp())  # 00:20 AM EST
        self.assertEqual(cr.direct_report_urls(night, count=2)[1],
                         'https://ak-static.cms.nba.com/referee/injury/Injury-Report_2026-12-30_12_00AM.pdf')
        for url in cr.direct_report_urls(NOW):
            self.assertTrue(cr.allowed_url(url))


class DirectFallbackTests(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory(); self.addCleanup(tmp.cleanup); self.root = Path(tmp.name)
        self.fake = f.FixtureSources(); self.context = context_for(f.snapshot()); self.calls = []
        self.published = {URL}

    def getter(self, url, *, deadline):
        self.calls.append(url)
        if url == season_index('2026/2027'):
            return dict(status='SOURCE_HTTP_ERROR', http_status=self.index_status, retry_after=300)
        if url in SLOTS:
            if url in self.published:
                return receipt(url)
            return dict(status='SOURCE_HTTP_ERROR', http_status=self.slot_status, retry_after=300)
        return self.fake(url, deadline=deadline)

    def review(self, index_status=403, slot_status=404):
        self.index_status, self.slot_status = index_status, slot_status
        return CurrentRosterReview(self.root / 'reviews', getter=self.getter, extractor=extract,
                                   clock=lambda: self.fake.now).review(self.context)

    def test_after_both_index_403s_the_newest_published_slot_file_is_read(self):
        r = self.review()
        self.assertEqual(r['official_discovery_mode'], 'DIRECT_OFFICIAL_CDN_SLOT')
        self.assertFalse(r['latest_report_verified'])                                # never asserted latest
        self.assertIn('INDEX_403_DIRECT_SLOT_NOT_ASSERTED_LATEST', r['warnings'])
        self.assertEqual(r['index_failure'], dict(stage='INDEX_FETCH', http_status=403, fallback='DIRECT_OFFICIAL_CDN_SLOT'))
        self.assertEqual(r['official_report']['source_url'], URL)
        self.assertTrue(r['official_pdf_title_verified'])
        self.assertEqual(r['official_fixture_rows'], 1)
        self.assertIn(NBA_COM_INJURY_URL, self.calls)
        self.assertEqual(self.calls.index(SLOTS[0]) < self.calls.index(URL), True)    # newest first

    def test_the_player_model_gate_stays_closed(self):
        r = self.review()
        self.assertFalse(cr.PLAYER_MODEL_INPUT_ENABLED)
        self.assertNotIn('official_pdf_clock_verified', r)
        self.assertFalse(r['model_adjustment_applied'])

    def test_no_published_slot_keeps_the_previous_403_outcome(self):
        self.published = set()
        for status in (403, 404):
            with self.subTest(status=status):
                r = self.review(slot_status=status)
                self.assertNotIn('official_discovery_mode', r)
                self.assertEqual(r['official_stage'], 'INDEX_FETCH')
                self.assertEqual(r['official_http_status'], 403)                     # the index failure, restored
                self.assertEqual(r['index_failure']['fallback'], 'OFFICIAL_SEASON_INDEX_AND_NBA_COM_INDEX_HTTP_403')

    def test_not_tried_when_the_index_answers_or_fails_otherwise(self):
        self.review(index_status=429)
        self.assertFalse(any(url in SLOTS for url in self.calls))

    def test_a_non_pdf_body_is_not_accepted(self):
        def html(url, *, deadline):
            r = self.getter(url, deadline=deadline)
            return dict(r, body=b'<html>denied</html>') if url == URL and r.get('status') == 'RECEIVED' else r
        self.index_status, self.slot_status = 403, 404
        r = CurrentRosterReview(self.root / 'html', getter=html, extractor=extract,
                                clock=lambda: self.fake.now).review(self.context)
        self.assertNotIn('official_discovery_mode', r)


class IdentityHeaderTests(TestCase):
    def test_requests_carry_an_honest_identification(self):
        seen = {}

        class Response:
            status_code = 404
            headers = {}
            def __enter__(self): return self
            def __exit__(self, *a): return False

        def get(url, **kwargs):
            seen.update(kwargs)
            return Response()
        with patch('requests.get', get):
            result = cr.native_get(SLOTS[0], deadline=10 ** 9)
        self.assertEqual(result['http_status'], 404)
        self.assertTrue(seen['headers']['User-Agent'].startswith('ZeynalBot/'))
        self.assertNotIn('Mozilla', seen['headers']['User-Agent'])                    # no browser imitation
        self.assertFalse(seen['allow_redirects'])
