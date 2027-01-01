"""Regressions for the production hardening pass: delivery fitting, scoped reconcile, playoff catalogs."""
import html
import json
import re
import sqlite3
from contextlib import closing
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, patch

from telegram.error import RetryAfter, TimedOut

import telegram_delivery as td
from hybrid_engine import report_exclusions as rx
from hybrid_engine.europe_settlement import settle_europe
from hybrid_engine.message_fit import split_html, units
from hybrid_engine.universal_premium_ui import present
from identity_guarded_ledger import IdentityGuardedLiveAnalysisLedger
from live_analysis_ledger import LiveAnalysisLedger
from season_archive_inventory import archive_catalog
from tests.test_europe_result_writer import commit_snapshot, completed, europe_bundle, europe_document
from tests.test_handoff_hardening import receipt, snapshot_ledger
from tests.test_season_archive_audit import NOW, nba


def plain(text):
    return re.sub(r'\s', '', html.unescape(re.sub(r'<[^<>]+>', '', text)))


class MessageFitTests(TestCase):
    def assert_valid(self, pieces, source, limit):
        self.assertEqual(''.join(map(plain, pieces)), plain(source))      # nothing lost, nothing reordered
        for piece in pieces:
            self.assertLessEqual(units(piece), limit)
            stack = []
            for closing_tag, name in re.findall(r'<(/?)(\w+)[^<>]*>', piece):
                if closing_tag:
                    self.assertEqual(stack.pop(), name)
                else:
                    stack.append(name)
            self.assertEqual(stack, [])

    def test_text_that_fits_is_returned_unchanged(self):
        text = '<b>a</b>\n\n b '
        self.assertEqual(split_html(text, 100), [text])

    def test_lines_tags_and_entities_stay_whole(self):
        source = '<pre>' + '\n'.join(f'satır {i} &amp; 🏀' for i in range(40)) + '</pre>\n<b>' + '&lt;x' * 50 + '</b>'
        self.assert_valid(split_html(source, 90), source, 90)

    def test_one_line_longer_than_a_message(self):
        source = '<b>' + '🏀' * 5000 + '</b>'
        self.assert_valid(split_html(source), source, 4096)


class DeliveryTests(IsolatedAsyncioTestCase):
    def call(self, reply):
        update = SimpleNamespace(update_id=1, message=SimpleNamespace(text='/analyze', reply_text=reply))
        return update, SimpleNamespace(application=SimpleNamespace(bot_data={}))

    async def test_an_over_long_part_is_divided_instead_of_losing_the_reply(self):
        reply = AsyncMock()
        text = '\n'.join(f'<b>satır {i}</b> ' + 'x' * 60 for i in range(120))
        await td.reply_analysis(*self.call(reply), dict(status='OTHER', html=text), SimpleNamespace())
        sent = [c.args[0] for c in reply.await_args_list]
        self.assertGreater(len(sent), 1)
        self.assertTrue(all(units(part) <= 4096 for part in sent))
        self.assertEqual(''.join(map(plain, sent)), plain(text))

    async def test_flood_control_is_waited_out_once_per_refusal(self):
        reply = AsyncMock(side_effect=[RetryAfter(2), SimpleNamespace(message_id=7)])
        with patch.object(td.asyncio, 'sleep', AsyncMock()) as sleep:
            sent = await td.reply_analysis(*self.call(reply), dict(status='OTHER', html='x'), SimpleNamespace())
        self.assertEqual((sent.message_id, reply.await_count), (7, 2))
        sleep.assert_awaited_once_with(2.5)

    async def test_long_or_repeated_flood_control_and_timeouts_are_raised(self):
        for error, calls in ((RetryAfter(td.SEND_RETRY_MAX_SECONDS + 1), 1), (RetryAfter(1), td.SEND_RETRY_LIMIT + 1),
                             (TimedOut(), 1)):                    # a timed-out message may have arrived: never resent
            reply = AsyncMock(side_effect=error)
            with self.subTest(error=error), patch.object(td.asyncio, 'sleep', AsyncMock()), \
                    self.assertRaises(type(error)):
                await td.reply_analysis(*self.call(reply), dict(status='OTHER', html='x'), SimpleNamespace())
            self.assertEqual(reply.await_count, calls)


class PresentationFitTests(TestCase):
    def test_a_crowded_roster_card_is_still_presented(self):
        signals = [dict(player='Oyuncu ' + 'Ç' * 90 + str(i), team_name='Takım ' + 'T' * 90, status='OUT',
                        source_status='INJURY_DATA_UNVERIFIED', sources=['ESPN', 'NBA_OFFICIAL_PDF', 'S' * 90])
                   for i in range(8)]
        snapshot = dict(league='NBA', fixture_id='f', prediction=dict(home=110., away=100., total=210., margin=10.),
                        home=dict(official_name='A'), away=dict(official_name='B'),
                        roster_evidence=dict(pre_signals=signals))
        cache = {}
        report = present(dict(status='ANALYSIS_OK', snapshot=snapshot), cache, 5, 'Üretim: x')
        self.assertTrue(all(units(part) <= 3600 for part in report['html_parts']))     # the five cards' own limit
        joined = '\n'.join(report['html_parts'])
        for signal in signals:
            self.assertIn(signal['player'], joined)

    def test_a_long_abstain_reason_is_paged(self):
        report = present(dict(status='ABSTAIN', requested_league='NBA', html='satır\n' * 1500), {}, 5, '')
        self.assertGreater(len(report['html_parts']), 1)
        self.assertTrue(all(units(part) <= 3200 for part in report['html_parts']))


class ScopedReconcileTests(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        clock = patch('time.time', return_value=NOW)
        clock.start()
        self.addCleanup(clock.stop)
        self.events = [nba(), self.other('401000099')]
        self.bundle = self.catalog([self.events[0]])

    @staticmethod
    def other(identifier):
        event = json.loads(json.dumps(nba()).replace(nba()['id'], identifier))
        for team in event['competitions'][0]['competitors']:
            team['team']['id'] = str(int(team['team']['id']) + 2)
            team['id'] = team['team']['id'] if 'id' in team else None
        return event

    @staticmethod
    def catalog(events):
        return archive_catalog({'events': events}, provider='ESPN', observed_at_utc=NOW - 1, ingested_at_utc=NOW)

    @staticmethod
    def rows(path):
        with closing(sqlite3.connect(path)) as db:
            return (db.execute('SELECT * FROM verified_analysis_results ORDER BY 1,2').fetchall(),
                    db.execute('SELECT type,name,sql FROM sqlite_master ORDER BY 2').fetchall())

    def test_same_rows_as_the_registered_writer_and_idempotent(self):
        paths = [self.dir / 'registered.sqlite', self.dir / 'guarded.sqlite']
        for path in paths:
            snapshot_ledger(path, self.events)
        schema = self.rows(paths[1])[1]
        bundle = self.catalog(self.events)
        self.assertEqual(LiveAnalysisLedger(paths[0]).reconcile(bundle, trusted_sha256=bundle['sha256']), 2)
        guarded = IdentityGuardedLiveAnalysisLedger(paths[1])
        self.assertEqual(guarded.reconcile(bundle, trusted_sha256=bundle['sha256']), 2)
        self.assertEqual(self.rows(paths[0])[0], self.rows(paths[1])[0])
        self.assertEqual(guarded.reconcile(bundle, trusted_sha256=bundle['sha256']), 0)
        self.assertEqual(self.rows(paths[1])[1], schema)                      # temporary view never persisted
        self.assertEqual(guarded.integrity()['snapshots'], 2)                 # the ledger itself is not scoped

    def test_only_the_catalogs_fixture_is_decoded(self):
        path = self.dir / 'a.sqlite'
        snapshot_ledger(path, self.events)
        ledger, real, seen = IdentityGuardedLiveAnalysisLedger(path), LiveAnalysisLedger._decode, []

        def decode(raw, pin, expected=None):
            seen.append(pin)
            return real(raw, pin, expected)
        with patch.object(LiveAnalysisLedger, '_decode', staticmethod(decode)):
            self.assertEqual(ledger.reconcile(self.bundle, trusted_sha256=self.bundle['sha256']), 1)
        self.assertEqual(len(seen), 1)

    def test_a_conflicting_final_is_still_refused(self):
        path = self.dir / 'b.sqlite'
        snapshot_ledger(path, self.events)
        ledger = IdentityGuardedLiveAnalysisLedger(path)
        ledger.reconcile(self.bundle, trusted_sha256=self.bundle['sha256'])
        changed = deepcopy(self.events[0])
        for team in changed['competitions'][0]['competitors']:
            team['score'] = str(int(team['score']) + 1)
            team['linescores'][0]['value'] += 1
            if 'displayValue' in team['linescores'][0]:
                team['linescores'][0]['displayValue'] = str(int(team['linescores'][0]['value']))
        bundle = self.catalog([changed])
        with self.assertRaisesRegex(ValueError, 'CONFLICTING_VERIFIED_FINAL_RESULT'):
            ledger.reconcile(bundle, trusted_sha256=bundle['sha256'])


class PlayoffCatalogTests(TestCase):
    def test_playoff_rows_do_not_block_regular_season_settlement(self):
        with TemporaryDirectory() as tmp, patch.multiple(rx, _LISTS=(), EXPECTED_COUNTS={}, EXPECTED_TOTAL=0):
            path = Path(tmp) / 'e.sqlite'
            document = europe_document()
            commit_snapshot(path, completed(europe_bundle(document), 'E2026_2'))
            playoff = deepcopy(document['data'][0])
            code = 1 + max(row['gameCode'] for row in document['data'])
            playoff.update(gameCode=code, identifier=f'E2026_{code}')
            playoff['phaseType'] = dict(playoff['phaseType'], code='PO')
            document['data'].append(playoff)
            document['total'] = len(document['data'])
            with patch('time.time', return_value=NOW):
                result = settle_europe(LiveAnalysisLedger(path), 'EUROLEAGUE',
                                       fetcher=lambda p, u: receipt(document, u, provider=p))
            self.assertEqual((result['settled'], result['pending'], result['status']), (1, 0, 'CHECKED'))
