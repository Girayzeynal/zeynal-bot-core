"""On-request İddaa name coverage report: read-only, same resolution rules as matching."""
import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from hybrid_engine import europe_market_identity as emi
from hybrid_engine import iddaa_bulletin as ib
from hybrid_engine import iddaa_name_coverage as cov
from tests.test_europe_market_identity import ClubSource
from tests.test_season_archive_audit import NOW

START = NOW + 7200
CODE, TITLE = ib.LEAGUES['EUROCUP']


class FakeEvents:
    def __init__(self, events=(), failure=None):
        self.events, self.failure, self.calls = list(events), failure, 0

    def league_events(self, league):
        self.calls += 1
        return ([], self.failure) if self.failure else (list(self.events), None)


def ev(home, away, start=START):
    return dict(home=home, away=away, start=start)


class CoverageTests(TestCase):
    def setUp(self):
        clock = patch('time.time', return_value=NOW)
        clock.start()
        self.addCleanup(clock.stop)
        emi.clear_cache()
        self.addCleanup(emi.clear_cache)

    def run_cov(self, events=(), failure=None, source=None, league='EUROCUP'):
        return cov.coverage(league, bulletin=FakeEvents(events, failure), fetcher=source or ClubSource(),
                            clock=lambda: NOW, season='2026/2027')

    def test_observed_labels_resolve_by_catalog_or_explicit_table_only(self):
        report = self.run_cov([ev('Tofaş', 'Napoli Basket'), ev('BC Siauliai', 'Türk Telekom'),
                               ev('Unknown Club', 'Napoli Basketball')])
        self.assertEqual(report['status'], 'OK')
        rows = report['fixtures']
        self.assertEqual((rows[0]['home_code'], rows[0]['home_how']), ('BUR', 'CATALOG'))
        self.assertEqual((rows[0]['away_code'], rows[0]['away_how']), ('NAP', 'IDDAA_TABLE'))
        self.assertEqual((rows[1]['home_code'], rows[1]['home_how']), ('SIA', 'IDDAA_TABLE'))
        self.assertEqual((rows[1]['away_code'], rows[1]['away_how']), ('TTK', 'CATALOG'))
        self.assertIsNone(rows[2]['home_code'])
        self.assertEqual(report['unresolved'], {'Unknown Club': 'TEAM_ALIAS_NOT_REGISTERED'})
        self.assertEqual((report['resolved_labels'], report['total_labels']), (5, 6))

    def test_all_labels_from_the_23_dec_reports_now_resolve(self):
        cup = [ev('BC Siauliai', 'Türk Telekom'), ev('Rigas Zelli', 'Hapoel Jerusalem'), ev('Tofaş', 'Napoli Basket'),
               ev('Ratiopharm Ulm', 'PAOK'), ev('Le Mans', 'Olimp Ljubljana'), ev('Reyer Venezia', 'Maxima Roma'),
               ev('London Lions', 'U-BT Cluj-Napoca'), ev('Tenerife', 'Frankfurt')]
        report = self.run_cov(cup)
        self.assertEqual((report['resolved_labels'], report['total_labels'], report['unresolved']), (16, 16, {}))
        self.assertEqual([(r['home_code'], r['away_code']) for r in report['fixtures']],
                         [('SIA', 'TTK'), ('RIG', 'JER'), ('BUR', 'NAP'), ('ULM', 'PAO'), ('LEM', 'LJU'),
                          ('VNC', 'MRO'), ('LLI', 'CLU'), ('TNF', 'FRA')])
        league = [ev('BC Dubai', 'Panathinaikos'), ev('Zalgiris Kaunas', 'Valencia Basket'), ev('Kızıl Yıldız', 'Baskonia'),
                  ev('Maccabi Tel Aviv', 'Anadolu Efes'), ev('Olimpia Milano', 'Paris')]
        report = self.run_cov(league, league='EUROLEAGUE')
        self.assertEqual((report['resolved_labels'], report['total_labels'], report['unresolved']), (10, 10, {}))
        self.assertEqual([(r['home_code'], r['away_code']) for r in report['fixtures']],
                         [('DUB', 'PAN'), ('ZAL', 'PAM'), ('RED', 'BAS'), ('TEL', 'IST'), ('MIL', 'PRS')])

    def test_no_generic_or_fuzzy_resolution(self):
        report = self.run_cov([ev('Basket Napoli', 'KK Siauliai'), ev('Napoli Bask', 'Siauliai BC')])
        self.assertEqual(report['resolved_labels'], 0)
        self.assertEqual(set(report['unresolved']), {'Basket Napoli', 'KK Siauliai', 'Napoli Bask', 'Siauliai BC'})

    def test_table_is_league_scoped(self):
        report = self.run_cov([ev('Napoli Basket', 'BC Siauliai')], league='EUROLEAGUE')
        self.assertEqual(report['resolved_labels'], 0)

    def test_catalog_or_bulletin_failure_is_reported_not_guessed(self):
        self.assertEqual(self.run_cov([ev('Tofaş', 'Napoli Basket')], source=ClubSource(fail=True))['status'],
                         'OFFICIAL_CATALOG_UNAVAILABLE')
        report = self.run_cov(failure='IDDAA_HTTP_429_RATE_LIMITED')
        self.assertEqual((report['status'], report['iddaa_code']), ('IDDAA_UNAVAILABLE', 'IDDAA_HTTP_429_RATE_LIMITED'))
        self.assertEqual(cov.coverage('NBA', bulletin=FakeEvents(), fetcher=ClubSource())['status'],
                         'LEAGUE_NOT_SUPPORTED')

    def test_render_marks_table_entries_escapes_names_and_says_nothing_was_added(self):
        text = cov.render(self.run_cov([ev('Tofaş', 'Napoli Basket'), ev('<b>X</b>', 'Türk Telekom')]))
        self.assertIn('Bültende başlamamış maç: 2 | çözülen ad: 3/4', text)
        self.assertIn('Tofaş → BUR – Napoli Basket → NAP (tablo)', text)
        self.assertIn('&lt;b&gt;X&lt;/b&gt; → EŞLEŞMEDİ', text)
        self.assertIn('• &lt;b&gt;X&lt;/b&gt; (TEAM_ALIAS_NOT_REGISTERED)', text)
        self.assertIn('hiçbir ad otomatik eklenmedi', text)
        self.assertIn('Saat uyumu bu raporda kontrol edilmez', text)

    def test_season_for(self):
        self.assertEqual(cov.season_for(1798000000), '2026/2027')     # Dec 2026
        self.assertEqual(cov.season_for(1783000000), '2026/2027')     # 2 Jul 2026
        self.assertEqual(cov.season_for(1782000000), '2025/2026')     # 21 Jun 2026
        self.assertEqual(cov.season_for(1777000000), '2025/2026')     # Apr 2026


class LeagueEventsTests(TestCase):
    def bulletin(self, tmp, board, competitions=None):
        b = ib.Bulletin(Path(tmp), clock=lambda: NOW)
        docs = {ib.COMPETITIONS: competitions or [dict(i=CODE, si='2', n=TITLE)], ib.EVENTS: board}
        b.document = lambda url, lifetime, deadline: (NOW, docs[url], 'x' * 64)
        return b

    def test_lists_prematch_league_fixtures_without_writing_files(self):
        events = [dict(i=1, ci=CODE, sid=2, s=0, d=START, hn='Tofaş', an='Napoli Basket'),
                  dict(i=2, ci=CODE, sid=2, s=1, d=START, hn='Live', an='Game'),          # started
                  dict(i=3, ci=CODE, sid=2, s=0, d=NOW - 1, hn='Old', an='Game'),         # past
                  dict(i=4, ci=999, sid=2, s=0, d=START, hn='Other', an='League'),        # other league
                  dict(i=5, ci=CODE, sid=1, s=0, d=START, hn='Foot', an='Ball')]          # other sport
        with TemporaryDirectory() as tmp:
            b = self.bulletin(tmp, dict(isdiff=False, events=events))
            found, failure = b.league_events('EUROCUP')
            self.assertIsNone(failure)
            self.assertEqual(found, [dict(home='Tofaş', away='Napoli Basket', start=START)])
            self.assertEqual(list(Path(tmp).iterdir()), [])
            self.assertTrue(b.lock.acquire(blocking=False))

    def test_league_identity_and_errors_are_typed(self):
        with TemporaryDirectory() as tmp:
            b = self.bulletin(tmp, dict(isdiff=False, events=[]), competitions=[dict(i=CODE, si='2', n='Other')])
            self.assertEqual(b.league_events('EUROCUP'), ([], 'IDDAA_LEAGUE_IDENTITY_CONFLICT'))
            b = self.bulletin(tmp, dict(isdiff=True, events=[]))
            self.assertEqual(b.league_events('EUROCUP'), ([], 'IDDAA_SOURCE_RESPONSE_INVALID'))
            self.assertEqual(b.league_events('EUROCUP'), ([], 'IDDAA_COOLDOWN_OR_BUSY'))
            self.assertEqual(b.league_events('NBA2'), ([], 'IDDAA_REQUEST_CONTEXT_INVALID'))


class TelegramCommandTests(TestCase):
    def reply(self, args, fetcher=None):
        sent = []

        async def reply_text(text, parse_mode=None):
            sent.append(text)
        update = SimpleNamespace(effective_message=SimpleNamespace(reply_text=reply_text))
        with patch.object(emi, '_live_fetcher', fetcher):
            asyncio.run(cov.telegram_command(update, SimpleNamespace(args=args)))
        return '\n'.join(sent)

    def test_usage_and_disabled_catalog(self):
        self.assertIn('Kullanım: /eslesme', self.reply([]))
        self.assertIn('Kullanım: /eslesme', self.reply(['NBA']))
        self.assertIn('kataloğu bu süreçte etkin değil', self.reply(['EUROCUP'], fetcher=None))

    def test_command_runs_the_report(self):
        with patch.object(cov, 'coverage', return_value=dict(status='IDDAA_UNAVAILABLE', league='EUROCUP',
                                                             season='2026/2027', iddaa_code='IDDAA_HTTP_ERROR')) as c:
            text = self.reply(['eurocup'], fetcher=ClubSource())
        self.assertEqual(c.call_args.args[0], 'eurocup')
        self.assertIn('İddaa bülteni okunamadı: IDDAA_HTTP_ERROR', text)
