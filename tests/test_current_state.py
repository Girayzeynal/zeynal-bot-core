"""Güncel durum: market and roster read again beside a forecast that was sealed earlier."""
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, patch

from hybrid_engine import current_state as cs
from hybrid_engine.universal_premium_ui import present
from tests.card_fixture_pr3 import TIMELINE, quote, snapshot

NOW = 1_899_990_000                                # 10,000 seconds before the fixture's start
START = 1_900_000_000


def sealed(**options):
    s = snapshot(**{'quotes': [], **options})
    s.update(season='2026/2027', provider_fixture_ids=['401'])
    s['prediction']['multilayer']['market_decision'] = {}
    return s


def page(*rows, start=START, home='5'):
    """ESPN's page of the game with its injury list."""
    team = lambda i, name, short: dict(id=i, displayName=name, abbreviation=short)
    cle, was = team(home, 'Cleveland Cavaliers', 'CLE'), team('27', 'Washington Wizards', 'WSH')
    groups = [dict(team=t, injuries=[dict(athlete=dict(id=pid, displayName=name), status=status, date='2029-01-01T12:00Z')
                                     for side, pid, name, status in rows if side == t['id']]) for t in (cle, was)]
    when = datetime.fromtimestamp(start, timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    return dict(header=dict(id='401', competitions=[dict(date=when, competitors=[dict(homeAway='home', team=cle), dict(homeAway='away', team=was)])]), injuries=groups)


def signal(name, pid, team='5', status='OUT'):
    return dict(player=name, player_id=pid, team_id=team, team_abbreviation='CLE', status=status, sources=['ESPN'])


class CurrentStateTests(TestCase):
    def collect(self, s, document=None, quotes=(), now=NOW):
        self.urls = []

        def checked(fetch, provider, url):
            self.urls.append(url)
            if document is None:
                raise ValueError('SOURCE_HTTP_ERROR')
            return dict(document=document)
        with patch('verified_history.checked_fetch', checked), patch.object(cs, '_quotes', lambda *a: list(quotes)):
            return cs.collect(s, SimpleNamespace(fetch=None), lambda: now)

    lines = (quote('ESPN', 'TOTAL', 216.5, {}), quote('ESPN', 'HOME_HANDICAP', 1.5, {}))

    def test_lines_opened_after_the_seal_are_shown_and_the_seal_stays(self):
        s = sealed()
        before = deepcopy(s)
        state = self.collect(s, page(), self.lines)
        text = cs.text(s, state)
        self.assertEqual(s, before)
        self.assertIn('Toplam · model 221,9 · piyasa: tahmin anında yok, şimdi <b>216,5</b> · model ▲ ÜST tarafında (+5,4)', text)
        self.assertIn('Ev farkı · model −1,4 · piyasa: tahmin anında yok, şimdi <b>−1,5</b> · model EV tarafında (+0,1)', text)
        self.assertIn('mühürlendi ve değişmedi', text)

    def test_both_moments_are_named_when_the_line_moved(self):
        text = cs.text(s := sealed(quotes=[quote('ESPN', 'TOTAL', 228.5, {})]), self.collect(s, page(), self.lines))
        self.assertIn('tahmin anında 228,5, şimdi <b>216,5</b>', text)

    def test_who_was_ruled_out_or_cleared_since(self):
        s = sealed(pre_signals=[signal('A Star', '11'), signal('B Bench', '12')])
        state = self.collect(s, page(('5', '12', 'B Bench', 'Out'), ('5', '13', 'C <New>', 'Suspended'), ('27', '14', 'D Day', 'Day-To-Day')), self.lines)
        text = cs.text(s, state)
        self.assertIn('Oynamıyor (ESPN): B Bench, C &lt;New&gt;\n', text)
        self.assertIn('Tahminden sonra eklenen: C &lt;New&gt;', text)
        self.assertIn('Artık oynamıyor denmeyen: A Star', text)
        self.assertNotIn('D Day', text)

    def test_a_silent_source_leaves_the_sealed_moment_and_is_named(self):
        s = sealed(pre_signals=[signal('A Star', '11')], quotes=[quote('ESPN', 'TOTAL', 228.5, {})])
        with self.assertLogs(cs.LOG, 'WARNING'):
            state = self.collect(s)
        self.assertEqual((state['market'], state['roster'], state['snapshot']), (False, False, s))
        text = cs.text(s, state)
        self.assertIn('tahmin anında 228,5, şimdi <b>yok</b>', text)
        self.assertIn('Piyasa şu anda da okunamadı', text)
        self.assertIn('Kadro şu anda okunamadı', text)

    def test_another_game_or_an_unclear_row_is_not_a_roster(self):
        self.assertTrue(self.collect(sealed(), page(('5', '11', 'A Star', 'Out')))['roster'])
        for document in (page(start=START + 60), page(home='6'), page(('5', '11', 'A Star', 'Unknown word'))):
            with self.subTest(), patch.object(cs.LOG, 'warning'):
                self.assertFalse(self.collect(sealed(), document)['roster'])

    def test_not_in_the_last_minutes_and_no_roster_source_in_europe(self):
        self.assertIsNone(self.collect(sealed(), page(), now=START - 300))
        state = self.collect(sealed(league='EUROLEAGUE'), page(), self.lines)
        self.assertEqual((state['market'], state['roster'], self.urls), (True, False, []))
        self.assertNotIn('Kadro', cs.text(sealed(league='EUROLEAGUE'), state).split('okundu.')[1])

    def test_only_free_sources(self):
        source = Path(cs.__file__).read_text()
        for word in ('ProviderBridge', 'shared_provider_access', 'ledger', 'commit('):
            self.assertNotIn(word, source)

    def test_the_reply_and_the_card_show_it_first(self):
        from hybrid_engine.candidate import view
        s = sealed(pre_signals=[signal('A Star', '11')])
        state = self.collect(s, page(('5', '13', 'C New', 'Out')), self.lines)
        cache = {}
        report = dict(status='ANALYSIS_OK', snapshot=s, html='x', current_state=state, strength_block='GÜÇ', strength_values=dict(margin=1.0, candidate=view(1.0)))
        shown = present(report, cache, 42, TIMELINE)
        self.assertTrue(shown['html_parts'][0].startswith('🔄 <b>GÜNCEL DURUM</b>'))
        self.assertIn('1/5', shown['html_parts'][0])
        card = next(iter(cache.values()))['card_view']
        self.assertEqual((card['line'], card['now']['then']), (dict(total=216.5, margin=-1.5), dict(total=None, margin=None)))
        self.assertEqual(([p['name'] for p in card['players']], card['compared'][0]['total'], card['score']['home']), (['C New'], 216.5, 110.24))
        plain = {}
        present(dict(status='ANALYSIS_OK', snapshot=s, html='x'), plain, 42, TIMELINE)
        self.assertIsNone(next(iter(plain.values()))['card_view']['now'])


class AnalyzeTests(IsolatedAsyncioTestCase):
    async def test_only_an_earlier_forecast_is_read_again_and_a_failure_changes_nothing(self):
        from tests.test_second_source_shadow import load_main
        main, s = load_main(), sealed()

        async def deliver(new, collect):
            sent = []

            async def analyze(*args):
                return dict(status='ANALYSIS_OK', new_record=new, html='x', snapshot=deepcopy(s))
            ctx = SimpleNamespace(application=SimpleNamespace(bot_data=dict(verified_analysis_service=SimpleNamespace(analyze=analyze), strength_store=object())))
            message = SimpleNamespace(text='/analyze NBA 2027-01-03 Cleveland Cavaliers vs Washington Wizards', reply_text=AsyncMock())
            used = []
            with patch.object(main, 'reply_analysis', AsyncMock(side_effect=lambda u, c, report, service: sent.append(report))), \
                    patch.object(cs, 'collect', collect), patch('hybrid_engine.second_source_shadow.shadow_line', lambda *a: None), \
                    patch('hybrid_engine.strength_rating.block', lambda store, snap, **k: used.append(snap['market_snapshot']) or 'GÜÇ'):
                await main.analyze_command(SimpleNamespace(message=message), ctx)
            return sent[0], used[0]
        state = dict(at=NOW, snapshot=dict(s, market_snapshot=['now']), market=True, roster=True)
        report, used = await deliver(False, lambda *a: state)
        self.assertEqual((report['current_state'], report['snapshot'], used), (state, s, ['now']))
        report, used = await deliver(True, lambda *a: self.fail('a new forecast is not read again'))
        self.assertEqual(('current_state' in report, used), (False, []))

        def broken(*args):
            raise RuntimeError('x')
        report, used = await deliver(False, broken)
        self.assertEqual(('current_state' in report, report['snapshot'], used), (False, s, []))
