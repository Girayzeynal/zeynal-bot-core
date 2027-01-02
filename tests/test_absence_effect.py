"""Sakatlık etkisi (shadow): OUT players only, from the seal's own window, never a reason to lose the rating."""
from copy import deepcopy
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from core.team_identity import digest
from hybrid_engine import absence_effect as ae, strength_rating as sr
from hybrid_engine.roster_participation import SUMMARY_URL
from tests.test_strength_rating import NOW, Source, days, snapshot as rating_snapshot

KEYS = ['minutes', 'points', 'fieldGoalsMade-fieldGoalsAttempted', 'threePointFieldGoalsMade-threePointFieldGoalsAttempted',
        'freeThrowsMade-freeThrowsAttempted', 'rebounds', 'assists', 'turnovers', 'steals', 'blocks', 'offensiveRebounds',
        'defensiveRebounds', 'fouls', 'plusMinus']
STAR = ['36', '30', '11-20', '3-7', '5-6', '8', '7', '2', '1', '1', '2', '6', '2', '+15']
STAR_SCORE = 30 + .4 * 11 - .7 * 20 - .4 * 1 + .7 * 2 + .3 * 6 + 1 + .7 * 7 + .7 - .4 * 2 - 2
GAMES = {'8': [str(100 + i) for i in range(10)], '19': [str(200 + i) for i in range(10)]}


def player(pid, stats, **extra):
    return dict(dict(athlete=dict(id=pid, displayName='P' + pid), didNotPlay=not stats, stats=stats), **extra)


def summary(game, team, *players):
    return dict(header=dict(id=game), boxscore=dict(players=[
        dict(team=dict(id=team), statistics=[dict(keys=KEYS, athletes=list(players))]), dict(team=dict(id='99'), statistics=[])]))


class Box:
    """Ten summaries per team; player 1 (team 8) plays ``played`` of them, player 2 (team 19) all, player 3 none."""
    def __init__(self, played=10, broken=None):
        self.played, self.broken, self.urls = played, broken, []

    def __call__(self, provider, url):
        import time
        self.urls.append(url)
        game = url[len(SUMMARY_URL):]
        team = '8' if game[0] == '1' else '19'
        star = player('1', STAR if int(game[1:]) < self.played else []) if team == '8' else player('2', STAR)
        document = summary(game, team, star, player('50', STAR), player('3', []))
        if game == self.broken:
            document['boxscore']['players'][0]['statistics'][0]['athletes'][0]['stats'] = ['x'] * 14
        now = int(time.time())
        return dict(status='DOCUMENT_RECEIVED', provider=provider, source_url=url, http_status=200, document=document,
                    document_sha256=digest(document), observed_at_utc=now, ingested_at_utc=now)


def snapshot(*signals):
    value = rating_snapshot()
    value['home']['official_name'], value['away']['official_name'] = 'Detroit <b>', 'Minnesota'
    value['history'] = {side: dict(provider_game_ids=[[g] for g in GAMES[value[side]['provider_id']]]) for side in ('home', 'away')}
    value['roster_evidence'] = dict(records=[], pre_signals=[
        dict(team_id=team, player_id=pid, player=name, status=status) for team, pid, name, status in signals])
    return value


class EffectTests(TestCase):
    def test_box_line_and_value(self):
        lines = ae.box_lines(summary('5', '8', player('1', STAR), player('3', [])), '5', '8')
        self.assertEqual(list(lines), ['1']); self.assertEqual(lines['1'][0], 36); self.assertAlmostEqual(lines['1'][1], STAR_SCORE)
        self.assertAlmostEqual(ae.value(10, 360, 360 * ae.REPLACEMENT), 0)
        for bad in (summary('6', '8', player('1', STAR)), summary('5', '7', player('1', STAR)), summary('5', '8', player('3', [])),
                    summary('5', '8', player('1', STAR[:-1])), summary('5', '8', player('1', ['36', '--', *STAR[2:]]))):
            with self.assertRaises(ValueError):
                ae.box_lines(bad, '5', '8')

    def test_sides_statuses_and_a_partly_absorbed_absence(self):
        home = ae.effect(snapshot(('8', '1', 'Star', 'OUT'), ('19', '2', 'Other', 'QUESTIONABLE')), Box())
        expected = ae.POINTS * ae.value(10, 360, 10 * STAR_SCORE)
        self.assertAlmostEqual(home['margin'], expected); self.assertLess(expected, -3)
        away = ae.effect(snapshot(('19', '2', 'Other', 'OUT')), Box())
        self.assertAlmostEqual(away['margin'], -expected)
        self.assertAlmostEqual(away['players'][0][2], expected)
        part = ae.effect(snapshot(('8', '1', 'Star', 'OUT')), Box(played=3))
        self.assertTrue(expected < part['margin'] < 0)
        absent = ae.effect(snapshot(('8', '3', 'Long', 'OUT'), ('8', None, 'Nameless', 'OUT')), Box())
        self.assertEqual((absent['margin'], absent['players'], absent['out'], absent['unknown']), (0, [], 2, 1))

    def test_no_out_player_asks_nothing_and_missing_data_is_named(self):
        box = Box()
        for none in (snapshot(), snapshot(('8', '1', 'Star', 'PROBABLE')), dict(snapshot(('8', '1', 'Star', 'OUT')), league='EUROLEAGUE')):
            self.assertIsNone(ae.effect(none, box))
        self.assertEqual(box.urls, [])
        out = snapshot(('8', '1', 'Star', 'OUT'))
        short = deepcopy(out); short['history']['home']['provider_game_ids'] = [['100']] * 5
        for value, fetch in ((out, None), (out, Box(broken='104')), (short, Box()), (dict(out, history={}), Box())):
            self.assertEqual(ae.effect(value, fetch), dict(status='UNAVAILABLE'))
        self.assertEqual(ae.effect(out, Box(), budget=-1), dict(status='UNAVAILABLE'))

    def test_only_the_team_with_an_out_player_is_read(self):
        box = Box()
        ae.effect(snapshot(('8', '1', 'Star', 'OUT')), box)
        self.assertEqual([u[len(SUMMARY_URL):] for u in box.urls], GAMES['8'])


class BlockTests(TestCase):
    def setUp(self):
        self.store = sr.Store()
        self.store.refresh(Source(days()), NOW, lambda seconds: None)

    def text(self, value, fetch):
        before = deepcopy(value)
        text = sr.block(self.store, value, NOW, fetch=fetch)
        self.assertEqual(value, before)
        return text

    def test_the_line_is_added_and_the_rating_stays(self):
        plain = self.text(snapshot(), Box())
        self.assertNotIn('🏥', plain); self.assertIn('sakatlıklar hesapta yok', plain)
        text = self.text(snapshot(('8', '1', 'A & B', 'OUT'), ('8', '3', 'Long', 'OUT'), ('8', None, 'Nameless', 'OUT')), Box())
        self.assertEqual(text.split('🏥')[0], plain.split('🎯')[0])
        self.assertIn('eksik oyuncu bilgisi yok', plain); self.assertNotIn('eksik oyuncu bilgisi yok', text)
        self.assertRegex(text, r'🏥 Eksiklerle ev farkı · güç [+−]\d+,\d → <b>[+−]\d+,\d</b>')
        self.assertRegex(text, r'Detroit &lt;b&gt; eksikleri \(kendi takımına etkisi\): A &amp; B −\d,\d')
        self.assertIn('son 10 maçta oynamamış OUT: 1', text); self.assertIn('hesaba katılmayan OUT: 1', text)

    def test_a_failure_leaves_the_rating(self):
        value = snapshot(('8', '1', 'Star', 'OUT'))
        self.assertIn('etkisi hesaplanamadı', self.text(value, None))
        with patch.object(ae, 'effect', side_effect=RuntimeError('boom')), self.assertLogs(sr.LOG, 'WARNING'):
            text = self.text(value, Box())
        self.assertIn('etkisi hesaplanamadı', text); self.assertIn('Normal süre', text); self.assertIn('sakatlıklar hesapta yok', text)

    def test_nothing_is_written(self):
        source = Path(ae.__file__).read_text()
        for word in ('write_text', 'open(', 'sqlite3', 'commit('):
            self.assertNotIn(word, source)
