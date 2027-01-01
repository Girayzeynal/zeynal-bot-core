"""Roster sources: one retry for a dropped connection, and a visible reason when no row is shown."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from hybrid_engine import current_roster as cr
from hybrid_engine.current_roster import CurrentRosterReview, context_for, PREFIX
from tests import test_current_roster as f


class TransportTests(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory(); self.addCleanup(tmp.cleanup); self.root = Path(tmp.name)
        self.fake = f.FixtureSources(); self.context = context_for(f.snapshot())
        self.calls = []; self.drops = {}; self.error = 'ReadTimeout'
        self.summary = PREFIX + 'summary?event=' + self.context['provider_fixture_ids'][0]

    def getter(self, url, *, deadline):
        self.calls.append(url)
        if self.drops.get(url, 0):
            self.drops[url] -= 1
            return dict(url=url, status='SOURCE_UNAVAILABLE', error=self.error)
        return self.fake(url, deadline=deadline)

    def review(self):
        return CurrentRosterReview(self.root / 'r', getter=self.getter, clock=lambda: self.fake.now,
                                   extractor=lambda path, deadline: f.extraction()).review(self.context)

    def test_a_single_dropped_pdf_connection_is_recovered(self):
        expected = self.review(); self.assertEqual(len(expected['records']), 2)
        self.root = self.root / 'second'; self.calls.clear()
        self.drops = {f.PDF_URL: 1}; r = self.review()
        self.assertEqual(self.calls.count(f.PDF_URL), 2)
        self.assertEqual(r['records'], expected['records'])

    def test_a_dead_connection_is_tried_twice_and_named(self):
        self.drops = {f.PDF_URL: 99}; r = self.review()
        self.assertEqual(self.calls.count(f.PDF_URL), 2)
        self.assertEqual((r['official_stage'], r['official_code'], r['official_http_status']),
                         ('PDF_FETCH', 'ROSTER_SOURCE_UNAVAILABLE:ReadTimeout', None))
        self.assertEqual(len(r['records']), 1)                       # ESPN rows remain

    def test_unknown_error_text_is_never_shown(self):
        self.drops = {f.PDF_URL: 99}; self.error = 'SECRET_DO_NOT_SHOW'; r = self.review()
        self.assertEqual(r['official_code'], 'ROSTER_SOURCE_UNAVAILABLE:OTHER')
        self.assertNotIn('SECRET', json.dumps(r))

    def test_http_answers_are_not_retried(self):
        self.fake.fail.add(f.PDF_URL); r = self.review()
        self.assertEqual(self.calls.count(f.PDF_URL), 1)
        self.assertEqual((r['official_code'], r['official_http_status']), ('ROSTER_SOURCE_UNAVAILABLE', 429))

    def test_no_retry_without_time_budget(self):
        self.drops = {f.PDF_URL: 99}
        with patch.object(cr, 'TRANSPORT_RETRY_MIN_SECONDS', 10**9):
            self.review()
        self.assertEqual(self.calls.count(f.PDF_URL), 1)

    def teams(self):
        return cr.bind_summary(f.summary(), self.context, self.fake.now)

    def test_official_rows_keep_their_own_code_while_espn_is_down(self):
        self.drops = {self.summary: 99}
        with patch.object(cr, 'teams_from_verified_context', return_value=self.teams()):
            r = self.review()
        self.assertEqual([x['source'] for x in r['records']], ['NBA_OFFICIAL_PDF'])
        self.assertEqual(r['official_code'], 'SOURCE_ROWS_MATCHED_NOT_MEDICALLY_VERIFIED')

    def test_no_records_names_the_reason(self):
        self.drops = {self.summary: 99, f.PDF_URL: 99}
        with patch.object(cr, 'teams_from_verified_context', return_value=self.teams()):
            self.assertEqual(self.review()['status'], 'NO_SOURCE_STATUS_RECORDS:ESPN_UNAVAILABLE')
        base = dict(espn_summary_status='VERIFIED_EXACT_FIXTURE', rejected_rows=0)
        self.assertEqual(cr.no_records_status(base), 'NO_SOURCE_STATUS_RECORDS:ESPN_LIST_EMPTY')
        self.assertEqual(cr.no_records_status(dict(base, rejected_rows=7)),
                         'NO_SOURCE_STATUS_RECORDS:ROWS_REJECTED_7')
