"""Kadro kaydı: the official report and ESPN's list an hour and half an hour before NBA games (shadow)."""
import ast
from datetime import datetime
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch
from zoneinfo import ZoneInfo

import hybrid_engine.absence_effect as ae
import hybrid_engine.auto_analysis as aa
import hybrid_engine.auto_scorecard as ac
import hybrid_engine.current_roster as cr
from hybrid_engine.nba_injury_pdf_parser import _coordinate_rows
import hybrid_engine.roster_watch as rw
from verified_analysis import MODEL_DIGEST

ROOT = Path(__file__).resolve().parents[1]
NY = ZoneInfo('America/New_York')
START = int(datetime(2027, 1, 3, 19, 0, tzinfo=NY).timestamp())
HOME, AWAY = '9', '18'                            # Golden State, New York: ESPN's own codes are GS and NY
NAMES = {HOME: ('Golden State Warriors', 'GS'), AWAY: ('New York Knicks', 'NY')}
KEYS = ['minutes', 'points', 'fieldGoalsMade-fieldGoalsAttempted', 'freeThrowsMade-freeThrowsAttempted', 'offensiveRebounds',
        'defensiveRebounds', 'steals', 'assists', 'blocks', 'fouls', 'turnovers']


def game(i, days, score=(110, 100)):
    start = START - days * 86400
    return dict(id=str(i), day=datetime.fromtimestamp(start, NY).date(), start=start, home=HOME, away=AWAY, score=score)


GAMES = [game(i, 2 * (11 - i)) for i in range(1, 11)] + [game(99, 0, None)]


def summary(game_id, start=START, injuries=()):
    """An ESPN summary: star (id team+1) and bench (team+2) played 30 and 10 minutes."""
    box = [dict(team=dict(id=t), statistics=[dict(keys=KEYS, athletes=[
        dict(athlete=dict(id=t + n, displayName=f'{who} Team{t}'), stats=[str(minutes), str(points), '8-16', '4-5', '1', '5', '1', '5', '1', '2', '2'])
        for n, who, minutes, points in (('1', 'Star', 30, 28), ('2', 'Bench', 10, 9))])]) for t in (HOME, AWAY)]
    competitors = [dict(homeAway=s, team=dict(id=t, displayName=NAMES[t][0], abbreviation=NAMES[t][1])) for s, t in (('home', HOME), ('away', AWAY))]
    groups = [dict(team=dict(id=t, displayName=NAMES[t][0], abbreviation=NAMES[t][1]), injuries=[
        dict(athlete=dict(id=pid, displayName=name), status=status, date='2027-01-03T12:00Z') for team, pid, name, status in injuries if team == t]) for t in (HOME, AWAY)]
    return dict(header=dict(id=game_id, competitions=[dict(date=datetime.fromtimestamp(start, NY).isoformat(), competitors=competitors)]),
                boxscore=dict(players=box), injuries=groups)


def line(team, player, status):
    return dict(game_date='01/03/2027', game_time='07:00(ET)', matchup='NYK@GSW', team=NAMES[team][0].replace(' ', ''), player_name=player, status=status, reason='x')


class RosterTests(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for module in (rw, ac):                        # the reading itself stays tested; the switch is off in the code
            on = patch.object(module, 'OFFICIAL_REPORT', True)
            on.start()
            self.addCleanup(on.stop)
        self.notebook = aa.Notebook(Path(tmp.name) / aa.FILE_NAME)
        self.notebook.prepare()
        self.notebook.add(dict(game_id='99', day='2027-01-03', start_utc=START, created_utc=START - 9000, home=HOME, away=AWAY, home_name='GS',
                               away_name='NY', model_digest=MODEL_DIGEST, model_home=110, model_away=105, rating_home=112, rating_away=108,
                               book='b', line_total=220.5, line_margin=3.5))
        self.now, self.injuries, self.rows, self.waiting, self.urls, self.gets = START - 3580, [], [], [], [], []
        self.pdf, self.espn_ok = 'RECEIVED', True

    def watch(self):
        def fetch(provider, url):
            self.urls.append(url)
            i = url.split('=')[1]
            if i == '99' and not self.espn_ok:
                return dict(status='SOURCE_HTTP_ERROR')
            start = next(g['start'] for g in GAMES if g['id'] == i)
            return dict(status='DOCUMENT_RECEIVED', document=summary(i, start, self.injuries if i == '99' else ()))

        def get(url, deadline):
            self.gets.append(url)
            return dict(status='RECEIVED', body=b'%PDF-x') if self.pdf == 'RECEIVED' else dict(status='SOURCE_UNAVAILABLE', error=self.pdf)

        def extract(path, deadline):
            stamp = datetime.strptime(self.gets[-1][-22:-4], '%Y-%m-%d_%I_%M%p')
            return dict(status='PARSED_TABLE_ROWS_REQUIRE_ID_VERIFICATION', rows=self.rows, not_submitted=self.waiting,
                        report_titles=[f'InjuryReport:{stamp:%m/%d/%y%I:%M%p}'])
        return rw.RosterWatch(self.notebook, fetch, lambda s: None, clock=lambda: self.now, get=get, extract=extract)

    def value(self, minutes, points):
        stats = dict(points=points, field_goals_made=8, field_goals_attempted=16, free_throws_missed=1, offensive_rebounds=1, defensive_rebounds=5,
                     steals=1, assists=5, blocks=1, fouls=2, turnovers=2)
        return ae.POINTS * ae.value(10, 10 * minutes, 10 * ae.game_score(stats))

    def test_the_official_list_decides_and_both_are_kept(self):
        self.rows = [line(HOME, 'Team9,Star', 'Out'), line(AWAY, 'Team18,Bench', 'Questionable')]
        self.injuries = [(HOME, '91', 'Star Team9', 'Day-To-Day'), (AWAY, '182', 'Bench Team18', 'Out')]
        self.watch().read(GAMES[-1], '60', GAMES)
        r, = self.notebook.rosters()
        self.assertEqual((r['stage'], r['official_code'], r['espn_code'], r['observed_utc']), ('60', 'READ', 'READ', self.now))
        self.assertEqual(r['official_report_utc'], START - 3600)
        self.assertAlmostEqual(r['margin_shift'], self.value(30, 28))                # only the home star is out officially
        self.assertLess(r['margin_shift'], -1)
        self.assertEqual({(p['side'], p['id'], p['official'], p['espn']) for p in json.loads(r['players'])},
                         {('home', '91', 'Out', 'Day-To-Day'), ('away', '182', 'Questionable', 'Out')})

    def test_espn_fills_in_for_a_team_that_has_not_sent_its_list(self):
        self.rows = [line(HOME, 'Team9,Star', 'Probable')]
        self.waiting = [dict(game_date='01/03/2027', matchup='NYK@GSW', team='NewYorkKnicks')]
        self.injuries = [(HOME, '91', 'Star Team9', 'Out'), (AWAY, '181', 'Star Team18', 'Out')]
        self.watch().read(GAMES[-1], '60', GAMES)
        r, = self.notebook.rosters()
        self.assertEqual(r['official_code'], 'TEAM_NOT_SUBMITTED')
        self.assertAlmostEqual(r['margin_shift'], -self.value(30, 28))

    def test_a_silent_file_server_leaves_espn_and_is_tried_again(self):
        self.pdf, self.injuries = 'ReadTimeout', [(HOME, '91', 'Star Team9', 'Suspended')]
        w = self.watch()
        self.assertEqual(w.due(GAMES, {'99'}, self.now), [(GAMES[-1], '60')])
        w.read(GAMES[-1], '60', GAMES)
        r, = self.notebook.rosters()
        self.assertEqual((r['official_code'], r['official_report_utc']), ('ReadTimeout', None))
        self.assertAlmostEqual(r['margin_shift'], self.value(30, 28))
        self.assertEqual(w.due(GAMES, {'99'}, self.now + 60), [])
        self.now, self.pdf, self.rows = self.now + 120, 'RECEIVED', [line(HOME, 'Team9,Bench', 'Out')]
        self.assertEqual(len(w.due(GAMES, {'99'}, self.now)), 1)
        w.read(GAMES[-1], '60', GAMES)
        r, = self.notebook.rosters()
        self.assertEqual(r['official_code'], 'READ')
        self.assertEqual(w.due(GAMES, {'99'}, self.now + 120), [])
        self.assertEqual(self.watch().due(GAMES, {'99'}, self.now + 120), [])        # also after a restart

    def test_three_attempts_and_nothing_known(self):
        self.pdf, self.espn_ok = 'ReadTimeout', False
        w = self.watch()
        for _ in range(3):
            w.read(GAMES[-1], '60', GAMES)
            self.now += 120
        self.assertEqual(w.due(GAMES, {'99'}, self.now), [])
        r, = self.notebook.rosters()
        self.assertEqual((r['espn_code'], r['margin_shift'], r['players']), ('SOURCE_HTTP_ERROR', None, '[]'))

    def test_switched_off_only_espn_is_read_and_once(self):
        self.injuries, self.rows = [(HOME, '91', 'Star Team9', 'Out')], [line(AWAY, 'Team18,Star', 'Out')]
        with patch.object(rw, 'OFFICIAL_REPORT', False), patch.object(ac, 'OFFICIAL_REPORT', False):
            w = self.watch()
            w.read(GAMES[-1], '60', GAMES)
            self.assertEqual((self.gets, w.done), ([], {('99', '60')}))
            row, = self.notebook.rosters()
            self.assertEqual((row['official_code'], row['espn_code']), ('CLOSED', 'READ'))
            self.assertAlmostEqual(row['margin_shift'], self.value(30, 28))
            text = '\n'.join(ac.roster_lines(ac.joined(self.notebook.rows(), [dict(id='99', score=(110, 100))], MODEL_DIGEST), [row], START + 1))
        self.assertIn('ESPN listesi', text)
        self.assertNotIn('esmî', text)
        self.assertNotIn('okunamama', text)

    def test_stages_follow_the_clock(self):
        w = self.watch()
        for left, stages in ((3700, []), (3590, ['60']), (2000, []), (1790, ['30']), (600, [])):
            self.assertEqual([s for _, s in w.due(GAMES, {'99'}, START - left)], stages)
        self.assertEqual(w.due(GAMES, set(), START - 3590), [])

    def test_one_download_per_report_and_box_scores_are_reused(self):
        self.rows = [line(HOME, 'Team9,Star', 'Out')]
        w = self.watch()
        for g in GAMES[:-1]:
            w.remember(summary(g['id'], g['start']))
        w.read(GAMES[-1], '60', GAMES)
        w.read(GAMES[-1], '60', GAMES)
        self.assertEqual((len(self.gets), len(self.urls)), (1, 2))

    def test_a_missing_box_score_gives_no_number(self):
        self.rows = [line(HOME, 'Team9,Star', 'Out')]
        w = self.watch()
        with patch.object(w, 'remember', lambda document: None):
            w.read(GAMES[-1], '60', GAMES)
        r, = self.notebook.rosters()
        self.assertEqual((r['official_code'], r['margin_shift']), ('READ', None))

    def test_after_a_restart_names_of_the_report_still_find_their_player(self):
        self.rows = [line(HOME, 'Team9,Star', 'Out'), line(HOME, 'Newcomer,A', 'Out')]
        self.watch().read(GAMES[-1], '60', GAMES)
        r, = self.notebook.rosters()
        self.assertAlmostEqual(r['margin_shift'], self.value(30, 28))
        self.assertEqual([(p['name'], p['id']) for p in json.loads(r['players'])], [('Team9,Star', '91'), ('Newcomer,A', None)])

    def test_a_failure_stays_inside(self):
        w = self.watch()
        with patch.object(w, 'espn', side_effect=RuntimeError('x')), self.assertLogs(rw.LOG, 'WARNING'):
            w.read(GAMES[-1], '60', GAMES)
        self.assertEqual((w.error, self.notebook.rosters()), ('RuntimeError', []))

    def test_the_report_shows_coverage_and_error(self):
        self.rows = [line(HOME, 'Team9,Star', 'Out')]
        self.watch().read(GAMES[-1], '60', GAMES)
        rows = ac.joined(self.notebook.rows(), [dict(id='99', score=(100, 100 + 2))], MODEL_DIGEST)
        text = '\n'.join(ac.roster_lines(rows, self.notebook.rosters(), START + 9999))
        self.assertIn('60 dakika kala: son 1 maç gününde 1/1 maç · etkisi hesaplanan 1 · resmî rapor okunan 1', text)
        self.assertIn('30 dakika kala: son 1 maç gününde 0/1 maç', text)
        plain, shift = 6.0, self.value(30, 28)
        self.assertIn(f'Güç ev farkı hatası, 1 maç: 6,00 → eksiklerle {plain + shift:.2f}'.replace('.', ','), text)
        self.assertIn('Henüz kayıt yok', '\n'.join(ac.roster_lines(rows, [], START)))

    def test_the_automatic_loop_reads_it_without_touching_the_forecasts(self):
        store = SimpleNamespace(schedule=lambda: GAMES, forecast=lambda *a: dict(home=1, away=1))
        worker = aa.AutoAnalysis(store, self.notebook, lambda p, u: self.fail(u), clock=lambda: self.now, pause=lambda s: None)
        worker.roster = self.watch()
        worker.step()
        self.assertEqual((worker.last['error'], worker.roster.error), (None, None))
        self.assertEqual([r['stage'] for r in self.notebook.rosters()], ['60'])


class SourceTests(TestCase):
    def test_the_report_uses_the_nba_codes(self):
        teams = {s: dict(id=t, name=NAMES[t][0], abbreviation=NAMES[t][1]) for s, t in (('home', HOME), ('away', AWAY))}
        rows, rejected = cr.nba_rows(dict(rows=[line(HOME, 'Team9,Star', 'Out')]), teams, {HOME: {cr.player_key('Star Team9'): '91'}},
                                     dict(fixture_start_utc=START), START - 3600)
        self.assertEqual(([r['player_id'] for r in rows], rejected), (['91'], 0))

    def test_no_reading_process_without_memory(self):
        with patch.object(cr.importlib.util, 'find_spec', lambda name: object()), patch.object(cr, 'available_memory_mib', lambda: 60), \
                patch.object(cr.subprocess, 'run', side_effect=AssertionError):
            self.assertEqual(cr.pdf_extract('x', deadline=10 ** 9)['status'], 'PDF_MEMORY_LOW')
        self.assertIsNone(cr.available_memory_mib('/nonexistent'))

    def test_teams_that_have_not_sent_a_list_are_named(self):
        place = dict(GameDate=0, GameTime=100, Matchup=200, Team=300, PlayerName=400, CurrentStatus=500, Reason=600)
        word = lambda text, x, top: dict(text=text, x0=x, top=top)
        words = [word('InjuryReport:', 0, 0), word('01/03/2706:00PM', 90, 0), *(word(k, x, 20) for k, x in place.items()),
                 *(word(t, x, 40) for t, x in (('01/03/2027', 0), ('07:00(ET)', 100), ('NYK@GSW', 200), ('NewYorkKnicks', 300), ('NOTYETSUBMITTED', 600))),
                 *(word(t, x, 60) for t, x in (('GoldenStateWarriors', 300), ('Curry,Stephen', 400), ('Out', 500), ('Rest', 600)))]
        waiting = []
        rows, _ = _coordinate_rows(SimpleNamespace(pages=[SimpleNamespace(extract_words=lambda: words, width=1, height=1)]), [], waiting)
        self.assertEqual(waiting, [dict(game_date='01/03/2027', matchup='NYK@GSW', team='NewYorkKnicks')])
        self.assertEqual([(r['team'], r['player_name']) for r in rows], [('GoldenStateWarriors', 'Curry,Stephen')])

    def test_the_model_gate_stays_closed_and_nothing_sealed_knows_the_record(self):
        self.assertIs(cr.PLAYER_MODEL_INPUT_ENABLED, False)
        self.assertEqual((rw.OFFICIAL_REPORT, ac.OFFICIAL_REPORT), (False, False))
        for name in ('verified_analysis.py', 'live_analysis_ledger.py', 'hybrid_engine/period_decision_layer.py'):
            self.assertNotIn('roster_watch', (ROOT / name).read_text())
        tree = ast.parse((ROOT / 'hybrid_engine/roster_watch.py').read_text())
        self.assertFalse({n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)} & {'send_message', 'reply_text', 'commit'})
