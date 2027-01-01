"""/resmi_rapor: status-only reachability probe of the official NBA injury report (no content, no writes)."""
import asyncio
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from hybrid_engine import official_report_probe as probe
from hybrid_engine import current_roster as cr
from tests.test_official_report_direct import SLOTS
from tests.test_official_report_link import NOW


def http(status):
    return dict(status='SOURCE_HTTP_ERROR', http_status=status, retry_after=300)


class ProbeTests(TestCase):
    def run_probe(self, answers, late=None):
        calls = []

        def getter(url, *, deadline, read_timeout=None):
            calls.append(url if read_timeout is None else (url, read_timeout))
            return (late or {}).get(url, answers.get(url, http(404))) if read_timeout else answers.get(url, http(404))
        return probe.probe(NOW, getter), calls

    def test_reports_each_surface_and_stops_at_the_first_pdf(self):
        answers = {cr.season_index('2026/2027'): http(403), cr.NBA_COM_INJURY_URL: http(403),
                   SLOTS[1]: dict(status='RECEIVED', body=b'%PDF-1.7 x')}
        rows, calls = self.run_probe(answers)
        self.assertEqual([r['result'] for r in rows], ['403', '403', '404', '200 · 10 bayt · PDF'])
        self.assertNotIn(SLOTS[2], calls)
        text = probe.render(rows, NOW)
        self.assertIn('resmî PDF dosya sunucusundan doğrudan alınabiliyor', text)
        self.assertIn('içerik okunmadı, hiçbir şey yazılmadı', text)

    def test_a_cdn_403_is_reported_as_a_limit_not_bypassed(self):
        rows, _ = self.run_probe({url: http(403) for url in [cr.season_index('2026/2027'), cr.NBA_COM_INJURY_URL] + SLOTS})
        self.assertIn('dosya sunucusu da 403 veriyor; erişim kontrolü aşılmaz', probe.render(rows, NOW))

    def test_a_non_pdf_answer_is_not_called_a_pdf(self):
        rows, _ = self.run_probe({SLOTS[0]: dict(status='RECEIVED', body=b'<html>')})
        self.assertEqual(rows[2]['result'], '200 · 6 bayt')
        self.assertNotIn('doğrudan alınabiliyor', probe.render(rows, NOW))

    def test_redirect_target_linked_pdf_and_error_type_are_shown(self):
        from tests.test_official_report_link import URL
        page = ('<a href="' + SLOTS[2] + '">a</a><a href="' + URL + '">b</a>').encode()
        answers = {cr.season_index('2026/2027'): dict(http(301), location='https://official.nba.com/new/?q=1'),
                   cr.NBA_COM_INJURY_URL: dict(status='RECEIVED', body=page),
                   URL: dict(status='SOURCE_UNAVAILABLE', error='ReadTimeout')}
        rows, calls = self.run_probe(answers)
        results = {r['label']: r['result'] for r in rows}
        self.assertEqual(results['Sezon sayfası (official.nba.com)'], '301 → official.nba.com/new/')
        self.assertEqual(results['nba.com sayfasındaki resmî PDF linki'], '2')
        self.assertEqual(results['En son linkli PDF 2026-11-16_10_45AM.pdf'], 'SOURCE_UNAVAILABLE · ReadTimeout')
        # one file is asked again with the long wait; still nothing: the short limit is not the reason
        self.assertEqual(calls[-1], (URL, probe.LONG_READ_SECONDS))
        self.assertEqual(sum(isinstance(c, tuple) for c in calls), 1)
        self.assertTrue(rows[-1]['label'].startswith('Uzun bekleme (25 sn) PDF '))
        self.assertIn('25 saniyede de yanıt vermiyor', probe.render(rows, NOW))

    def test_a_slow_file_that_answers_the_long_wait_is_reported_as_reachable(self):
        slow = {SLOTS[0]: dict(status='SOURCE_UNAVAILABLE', error='ReadTimeout')}
        rows, calls = self.run_probe(slow, late={SLOTS[0]: dict(status='RECEIVED', body=b'%PDF-1.7')})
        self.assertEqual(calls[-1], (SLOTS[0], 25))
        self.assertRegex(rows[-1]['result'], r'^[0-9.]+ sn · 200 · 8 bayt · PDF$')
        self.assertIn('doğrudan alınabiliyor', probe.render(rows, NOW))

    def test_no_long_wait_for_other_failures(self):
        rows, calls = self.run_probe({SLOTS[0]: dict(status='SOURCE_UNAVAILABLE', error='ConnectTimeout')})
        self.assertFalse(any(isinstance(c, tuple) for c in calls))
        self.assertIn('dosya sunucusuna bağlantı kurulamadı', probe.render(rows, NOW))

    def test_a_linked_pdf_that_answers_ends_the_probe(self):
        from tests.test_official_report_link import URL
        answers = {cr.NBA_COM_INJURY_URL: dict(status='RECEIVED', body=('<a href="' + URL + '">b</a>').encode()),
                   URL: dict(status='RECEIVED', body=b'%PDF-1.7')}
        rows, calls = self.run_probe(answers)
        self.assertFalse(any(url in SLOTS and url != URL for url in calls))
        self.assertIn('doğrudan alınabiliyor', probe.render(rows, NOW))

    def test_season_string_turns_in_july(self):
        self.assertEqual(probe.current_season(NOW), '2026/2027')
        self.assertEqual(probe.current_season(1_783_000_000), '2026/2027')           # 2026-07 (after turn)
        self.assertEqual(probe.current_season(1_767_225_600), '2025/2026')           # 2026-01-01


class CommandTests(TestCase):
    def test_closed_without_an_authorised_list_and_refused_for_others(self):
        replies = []
        message = SimpleNamespace(reply_text=lambda text, **k: replies.append(text) or asyncio.sleep(0))
        update = SimpleNamespace(effective_message=message, effective_user=SimpleNamespace(id=5))
        with patch('hybrid_engine.manual_result_settlement.authorised_user_ids', return_value=frozenset()):
            asyncio.run(probe.telegram_command(update, SimpleNamespace()))
        with patch('hybrid_engine.manual_result_settlement.authorised_user_ids', return_value=frozenset({7})):
            asyncio.run(probe.telegram_command(update, SimpleNamespace()))
        self.assertIn('kapalı', replies[0])
        self.assertIn('yetkiniz yok', replies[1])
