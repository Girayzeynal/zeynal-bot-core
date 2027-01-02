"""EuroLeague güç modeli (shadow): home margin only, no look-ahead, nothing written or changed."""
from copy import deepcopy
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
import re
from unittest import TestCase
from unittest.mock import patch

import numpy as np

import hybrid_engine.europe_strength as es
import hybrid_engine.strength_rating as sr
from tests.test_live_evaluation import quote

D0 = date(2026, 11, 2)


def game(i, day, home, away, score=(85, 80), neutral=False):
    return dict(id=str(i), day=D0 + timedelta(days=day), start=i, home=home, away=away, neutral=neutral, score=score)


def forecasts(games):
    return es.replay(es.fresh_state([]), games)[0]


def margin(f):
    return f['home'] - f['away']


class ReplayTests(TestCase):
    def test_a_result_reaches_only_later_days(self):
        games = [game(1, 0, 'A', 'B'), game(2, 0, 'A', 'C'), game(3, 1, 'A', 'D'), game(4, 5, 'A', 'E')]
        a, b = forecasts(games), forecasts([dict(g, score=(120, 60)) if g['id'] == '3' else g for g in games])
        for i in '123':
            self.assertEqual(margin(a[i]), margin(b[i]))
        self.assertGreater(margin(b['4']), margin(a['4']))

    def test_home_court_neutral_floor_and_a_game_two_days_before(self):
        f = forecasts([game(1, 0, 'A', 'B', None), game(2, 2, 'A', 'C', None), game(3, 5, 'A', 'D', None), game(4, 5, 'E', 'F', None, True)])
        self.assertAlmostEqual(margin(f['1']), es.START_HOME)
        self.assertEqual((f['2']['tired'], f['3']['tired']), ((True, False), (False, False)))
        self.assertAlmostEqual(margin(f['2']), es.START_HOME + es.PARAMETERS['tired'])
        self.assertAlmostEqual(margin(f['4']), 0)

    def test_same_arithmetic_as_the_nba_filter(self):
        names = dict(tired='back_to_back')
        p = {names.get(k, k): v for k, v in es.PARAMETERS.items()}
        rows = [game(i, 3 * i, str(1 + i % 5), str(6 + i % 7), (80 + i % 9, 78 + i % 4)) for i in range(1, 30)]
        start = sr.fresh_state()
        start['covariance'][range(60), range(60)] = 2 * es.PARAMETERS['season_variance']
        start['mean'][60:] = es.START_LEAGUE, es.START_HOME
        nba = sr.replay(start, rows, p)[0]
        own = es.replay(es.fresh_state([str(i) for i in range(1, 31)]), rows)[0]
        for i in nba:
            self.assertAlmostEqual(margin(nba[i]), margin(own[i]), 9)
            self.assertAlmostEqual(nba[i]['margin_sd'], own[i]['margin_sd'], 9)

    def test_an_unknown_club_joins_at_average_strength_without_moving_the_others(self):
        seed = es.load_seed()
        wide = es.with_clubs(seed, ['NEW', seed['clubs'][0]])
        self.assertEqual(wide['clubs'], seed['clubs'] + ['NEW'])
        target = [game(1, 0, seed['clubs'][0], seed['clubs'][1], None)]
        self.assertAlmostEqual(margin(es.replay(seed, target)[0]['1']), margin(es.replay(wide, target)[0]['1']))
        self.assertIs(es.with_clubs(seed, seed['clubs'][:3]), seed)

    def test_the_seed(self):
        seed = es.load_seed()
        self.assertEqual((seed['season'], seed['day'], len(seed['clubs'])), (2025, date(2026, 5, 24), 38))
        self.assertGreater(np.linalg.eigvalsh(seed['covariance']).min(), 0)
        with patch.dict(es.PARAMETERS, tired=-9.0), self.assertRaisesRegex(ValueError, 'STRENGTH_SEED_PARAMETERS_DIFFER'):
            es.load_seed()


START = int(datetime(2027, 1, 7, 19, 30, tzinfo=timezone.utc).timestamp())
NOW = START - 6 * 3600


def row(i, start, home, away, score=None, *, extra=None, phase='RS', status='Confirmed'):
    def side(code, n):
        quarters = [n - 60, 20, 20, 20] if n else [0] * 4
        return dict(club=dict(code=code), score=(n or 0) + sum((extra or {}).values()),
                    partials=dict({f'partials{q + 1}': v for q, v in enumerate(quarters)}, extraPeriods=extra or {}))
    home_points, away_points = score or (None, None)
    return dict(identifier=f'E2026_{i}', season=dict(code='E2026'), played=score is not None, gameStatus=status,
                utcDate=datetime.fromtimestamp(start, timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'), isNeutralVenue=False,
                phaseType=dict(code=phase), local=side(home, home_points), road=side(away, away_points))


def catalog(*rows):
    return dict(total=len(rows), data=list(rows))


def season():
    day = 86400
    return [row(1, START - 9 * day, 'MAD', 'OLY', (95, 70)), row(2, START - 2 * day, 'OLY', 'BAR', (80, 84)), row(3, START, 'MAD', 'OLY'),
            row(4, START + 2 * day, 'OLY', 'MAD')]


class Source:
    def __init__(self, *answers):
        self.answers, self.urls = list(answers), []

    def __call__(self, provider, url):
        self.urls.append((provider, url))
        document = self.answers.pop(0)
        return dict(status='SOURCE_HTTP_ERROR') if document is None else dict(status='DOCUMENT_RECEIVED', document=document)


class CatalogTests(TestCase):
    def test_regulation_points_neutral_final_four_and_cancelled_games(self):
        rows = es.parse_catalog(catalog(row(1, START, 'A', 'B', (80, 80), extra={'1': 9}), row(2, START, 'C', 'D', phase='FF'),
                                        row(3, START, 'E', 'F', status='Cancelled')), 2026)
        self.assertEqual([(r['id'], r['score'], r['neutral']) for r in rows], [('E2026_1', (80, 80), False), ('E2026_2', None, True)])
        self.assertEqual(rows[0]['day'], date(2027, 1, 7))

    def test_contradictions_are_refused(self):
        wrong = row(1, START, 'A', 'B', (80, 70)); wrong['local']['score'] = 99
        for bad in (dict(catalog(row(1, START, 'A', 'B')), total=2), catalog(wrong), catalog(row(1, START, 'A', 'A')),
                    catalog(row(1, START, 'A', 'B'), row(1, START, 'C', 'D')), catalog(dict(row(1, START, 'A', 'B'), season=dict(code='U2026')))):
            with self.assertRaises(ValueError):
                es.parse_catalog(bad, 2026)


class StoreTests(TestCase):
    def ask(self, store, i=3, start=START, home='MAD', away='OLY', now=NOW):
        return store.forecast(f'E2026_{i}', start, home, away, now)

    def test_one_request_serves_ten_minutes_and_later_results_change_nothing(self):
        later = season(); later[2] = row(3, START, 'MAD', 'OLY', (60, 99)); later[3] = row(4, START + 2 * 86400, 'OLY', 'MAD', (99, 60))
        source = Source(catalog(*season()), catalog(*later))
        store = es.Store(source)
        first = self.ask(store)
        self.assertEqual((first['tired'], first['unfinished']), ((False, True), 0))
        self.ask(store, now=NOW + es.FRESH_SECONDS - 1)
        self.assertEqual(source.urls, [('EUROLEAGUE_LIVE', 'https://api-live.euroleague.net/v2/competitions/E/seasons/E2026/games')])
        self.assertEqual(margin(self.ask(store, now=NOW + es.FRESH_SECONDS)), margin(first))
        self.assertEqual(len(source.urls), 2)

    def test_a_failed_request_keeps_the_copy_and_counts_missing_results(self):
        late = season(); late[1] = row(2, START - 2 * 86400, 'OLY', 'BAR')
        store = es.Store(Source(None, catalog(*late), None))
        with self.assertRaisesRegex(ValueError, 'STRENGTH_RESULTS_NOT_LOADED'):
            self.ask(store)
        self.assertEqual(self.ask(store)['unfinished'], 1)
        self.assertEqual(self.ask(store, now=NOW + 7200)['unfinished'], 1)

    def test_identity(self):
        store = es.Store(Source(catalog(*season())))
        for change, code in ((dict(i=77), 'NOT_IN_CATALOG'), (dict(away='BAR'), 'CONFLICT'), (dict(start=START + 60), 'CONFLICT')):
            with self.assertRaisesRegex(ValueError, code):
                self.ask(store, **change)
        with self.assertRaisesRegex(ValueError, 'STRENGTH_CATALOG_INVALID'):
            self.ask(es.Store(Source(dict(total=1, data=[{}]))))


def snapshot(**changes):
    return dict(dict(league='EUROLEAGUE', provider_fixture_ids=['E2026_3'], fixture_start_utc=START, home=dict(provider_id='MAD'),
                     away=dict(provider_id='OLY'), prediction=dict(home=84.0, away=85.0), market_snapshot=[
                         quote(line=165.5), quote(market='HOME_HANDICAP', line=-3.5, handicap_orientation_verified=True)]), **changes)


class BlockTests(TestCase):
    def test_home_margin_only_and_an_unchanged_snapshot(self):
        value = snapshot(); before = deepcopy(value)
        text = es.block(value, NOW, es.Store(Source(catalog(*season()))))
        self.assertEqual(value, before)
        self.assertRegex(text, r'Ev farkı · piyasa \+3,5 · güç [+−]\d+,\d · mühürlü model −1,0')
        self.assertIn('resmî tahmin değildir', text); self.assertIn('oynayan: deplasman', text)
        home, away = re.search(r'kazanma: ev %(\d+) · deplasman %(\d+)', text).groups()
        self.assertEqual(int(home) + int(away), 100); self.assertIn('eksi sayı deplasman önde', text)
        self.assertNotIn('165', text); self.assertNotIn('sonucu eksik', text)
        self.assertNotIn('piyasa +', es.block(snapshot(market_snapshot=[]), NOW, es.Store(Source(catalog(*season())))))

    def test_a_failure_is_named_and_other_leagues_are_silent(self):
        self.assertIn('resmî sonuçlar okunamadı', es.block(snapshot(), NOW, es.Store(Source(None))))
        for league in ('EUROCUP', 'NBA'):
            self.assertIsNone(es.block(snapshot(league=league), NOW))

    def test_the_analysis_hook_reaches_it_only_while_the_shadow_is_on(self):
        with patch.object(es, 'block', return_value='GÜÇ EL') as block:
            self.assertEqual(sr.block(object(), snapshot(), NOW), 'GÜÇ EL')
            self.assertIsNone(sr.block(None, snapshot(), NOW))
            self.assertIsNone(sr.block(object(), snapshot(league='EUROCUP'), NOW))
        self.assertEqual(block.call_count, 1)

    def test_nothing_is_written(self):
        source = Path(es.__file__).read_text()
        for word in ('write_text', 'open(', 'sqlite3', 'commit('):
            self.assertNotIn(word, source)
