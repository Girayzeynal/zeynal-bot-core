"""EuroLeague güç modeli: opponent-adjusted home margin beside the sealed forecast (shadow only).

Approval: FAZ ONAY — EuroLeague güç modeli, yalnızca ev farkı (02.01.2027). The filter of
hybrid_engine/strength_rating.py with a club list instead of the 30 NBA teams and its own parameters, fitted on
2016/17-2023/24 and measured on 712 later games (docs/europe-strength-20270102.md): the home margin is closer
than the sealed one, the total is not proven closer and therefore not shown. EuroCup did not pass: no block there.

The official season catalog is one free request; it is read when an EuroLeague analysis is asked for, at most
once per FRESH_SECONDS, and kept in this process. Nothing here feeds the sealed forecast, the ledger, the
simulation or MODEL_DIGEST, and nothing is written. The seed files hold the state after 2025/26.

The EuroCup rating exists for /otomatik_karne and /guc_karnesi only, where later games decide about it.
"""
from datetime import date, datetime, timezone
import json
import math
from pathlib import Path
import threading
import time

import numpy as np

from hybrid_engine.strength_rating import FINISHED_AFTER_SECONDS, _num, win_probability

CATALOG = 'https://api-live.euroleague.net/v2/competitions/{0}/seasons/{0}{1}/games'
# Fitted once on 2016/17-2023/24; "tired": a EuroLeague game within the two days before.
PARAMETERS = dict(team_drift=0.01069, league_drift=0.027413, season_carry=0.678889, season_variance=4.106023,
                  noise_sd=9.293797, noise_correlation=0.279431, tired=-0.492199, home_drift=0.000591)
EUROCUP_PARAMETERS = dict(team_drift=0.014071, league_drift=0.007092, season_carry=0.61949, season_variance=8.601821,
                          noise_sd=9.361139, noise_correlation=0.315265, tired=-1.205872, home_drift=0.000188)
# Overtime adds this many points to an average game's total (2016/17-2023/24), for totals lines that include it.
LEAGUES = dict(
    EUROLEAGUE=dict(code='E', parameters=PARAMETERS, overtime=1.23, seed=Path(__file__).with_name('europe_strength_seed.json')),
    EUROCUP=dict(code='U', parameters=EUROCUP_PARAMETERS, overtime=1.13, seed=Path(__file__).with_name('eurocup_strength_seed.json')))
START_LEAGUE, START_HOME = 77.0, 4.0
SEASON_LEAGUE_VARIANCE, SEASON_HOME_VARIANCE = 6.0, 0.1
TIRED_DAYS = 2
FRESH_SECONDS = 600
TITLE = '⚖️ <b>GÜÇ MODELİ (GÖLGE)</b> · EuroLeague'


def season_of(day):
    """The catalog number: 2026 for July 2026 to June 2027."""
    return day.year - (day.month < 7)


def utc_day(timestamp):
    return datetime.fromtimestamp(timestamp, timezone.utc).date()


def fresh_state(clubs, parameters=PARAMETERS):
    n = 2 * len(clubs)
    return dict(season=None, day=None, clubs=list(clubs), mean=np.array([0.0] * n + [START_LEAGUE, START_HOME]),
                covariance=np.diag([2 * parameters['season_variance']] * n + [16.0, 1.0]))


def with_clubs(state, clubs, parameters=PARAMETERS):
    """The state plus clubs it has never seen: average strength, the uncertainty of a club absent for years."""
    new = sorted(set(clubs) - set(state['clubs']))
    if not new:
        return state
    old, n = len(state['clubs']), len(state['clubs']) + len(new)
    place = np.array([*range(old), *range(n, n + old), 2 * n, 2 * n + 1])
    mean = np.zeros(2 * n + 2)
    mean[place] = state['mean']
    cov = np.diag([parameters['season_variance'] / (1 - parameters['season_carry'] ** 2)] * (2 * n) + [0.0, 0.0])
    cov[np.ix_(place, place)] = state['covariance']
    return dict(state, clubs=state['clubs'] + new, mean=mean, covariance=cov)


def replay(state, games, parameters=PARAMETERS):
    """(forecasts by game id, final state). Each game is forecast from earlier UTC days only, then used.

    A game: id, day (date), start, home, away (club codes), neutral, score ((home, away) regulation points or None).
    """
    p = parameters
    state = with_clubs(state, {g[side] for g in games for side in ('home', 'away')}, p)
    clubs = {club: i for i, club in enumerate(state['clubs'])}
    n, each = len(clubs), np.arange(2 * len(clubs))
    league, court = 2 * n, 2 * n + 1
    mean, cov = state['mean'].copy(), state['covariance'].copy()
    season, previous = state['season'], state['day']
    noise = p['noise_sd'] ** 2 * np.array([[1, p['noise_correlation']], [p['noise_correlation'], 1]])
    last, out, by_day = {}, {}, {}
    for game in games:
        by_day.setdefault(game['day'], []).append(game)
    for day in sorted(by_day):
        if season_of(day) != season:
            if season is not None:
                mean[:league] *= p['season_carry']
                cov[:league, :] *= p['season_carry']
                cov[:, :league] *= p['season_carry']
                cov[each, each] += p['season_variance']
                cov[league, league] += SEASON_LEAGUE_VARIANCE
                cov[court, court] += SEASON_HOME_VARIANCE
            season, last = season_of(day), {}
        else:
            gap = (day - previous).days
            cov[each, each] += p['team_drift'] * gap
            cov[league, league] += p['league_drift'] * gap
            cov[court, court] += p['home_drift'] * gap
        previous, pending = day, []
        for game in sorted(by_day[day], key=lambda g: (g['start'], g['id'])):
            h, a, half = clubs[game['home']], clubs[game['away']], 0.0 if game['neutral'] else 0.5
            index = np.array([h, n + a, a, n + h, league, court])
            design = np.array([[1, -1, 0, 0, 1, half], [0, 0, 1, -1, 1, -half]], float)
            tired = tuple(game[s] in last and (day - last[game[s]]).days <= TIRED_DAYS for s in ('home', 'away'))
            shift = p['tired'] * np.array(tired, float)
            points, spread = design @ mean[index] + shift, design @ cov[np.ix_(index, index)] @ design.T + noise
            out[game['id']] = dict(home=float(points[0]), away=float(points[1]), day=day, tired=tired, spread=spread,
                                   margin_sd=math.sqrt(spread[0, 0] + spread[1, 1] - 2 * spread[0, 1]),
                                   total_sd=math.sqrt(spread[0, 0] + spread[1, 1] + 2 * spread[0, 1]))
            pending.append((game, index, design, shift))
        for game, index, design, shift in pending:
            last[game['home']] = last[game['away']] = day
            if game['score'] is None:
                continue
            gain = cov[:, index] @ design.T
            k = np.linalg.solve(design @ gain[index] + noise, gain.T).T
            mean = mean + k @ (np.array(game['score'], float) - shift - design @ mean[index])
            cov = cov - k @ gain.T
            cov = (cov + cov.T) / 2
    return out, dict(season=season, day=previous, clubs=state['clubs'], mean=mean, covariance=cov)


def parse_catalog(document, season, code='E'):
    """Every game of one official season catalog that was or will be played. Anything unclear raises."""
    if type(document['total']) is not int or document['total'] != len(document['data']):
        raise ValueError('STRENGTH_CATALOG_INCOMPLETE')
    games = []
    for row in document['data']:
        if row['season']['code'] != f'{code}{season}' or type(row['played']) is not bool:
            raise ValueError('STRENGTH_CATALOG_IDENTITY')
        if not row['played'] and row['gameStatus'] == 'Cancelled':
            continue
        sides = [row['local'], row['road']]
        home, away = (s['club']['code'] for s in sides)
        start = datetime.fromisoformat(row['utcDate'].replace('Z', '+00:00'))
        if type(home) is not str or type(away) is not str or not home or not away or home == away or start.tzinfo is None:
            raise ValueError('STRENGTH_CATALOG_IDENTITY')
        score = None
        if row['played']:
            periods = [[s['partials'][f'partials{i}'] for i in range(1, 5)] for s in sides]
            extra = [list((s['partials'].get('extraPeriods') or {}).values()) for s in sides]
            if (any(type(v) is not int or not 0 <= v <= 100 for v in sum(periods + extra, []))
                    or [sum(p) + sum(e) for p, e in zip(periods, extra)] != [s['score'] for s in sides]):
                raise ValueError('STRENGTH_PERIODS_INVALID')
            score = tuple(map(sum, periods))
        start = int(start.timestamp())
        games.append(dict(id=row['identifier'], day=utc_day(start), start=start, home=home, away=away, score=score,
                          names=dict(home=str(sides[0]['club'].get('name') or home), away=str(sides[1]['club'].get('name') or away)),
                          short={k: str(s['club'].get('abbreviatedName') or s['club']['code'])[:40] for k, s in zip(('home', 'away'), sides)},
                          regular=row['phaseType']['code'] == 'RS',
                          neutral=row['isNeutralVenue'] is True or row['phaseType']['code'] == 'FF'))
    if len({g['id'] for g in games}) != len(games):
        raise ValueError('STRENGTH_CATALOG_IDENTITY')
    return games


def load_seed(league='EUROLEAGUE'):
    raw = json.loads(LEAGUES[league]['seed'].read_text())
    if raw['parameters'] != LEAGUES[league]['parameters']:
        raise ValueError('STRENGTH_SEED_PARAMETERS_DIFFER')
    size = 2 * len(raw['clubs']) + 2
    cov = np.zeros((size, size))
    cov[np.triu_indices(size)] = raw['covariance_upper']
    return dict(season=raw['season'], day=date.fromisoformat(raw['day']), clubs=raw['clubs'], mean=np.array(raw['mean']),
                covariance=cov + np.triu(cov, 1).T)


class Store:
    """Seed plus the official catalogs of one league read in this process."""

    def __init__(self, fetcher=None, league='EUROLEAGUE', fresh_seconds=FRESH_SECONDS, retry_seconds=0):
        self.league, self.code, self.parameters = league, LEAGUES[league]['code'], LEAGUES[league]['parameters']
        self.state, self.fetcher = load_seed(league), fetcher
        self.fresh_seconds, self.retry_seconds = fresh_seconds, retry_seconds
        self.catalogs = {}                                   # season -> (read at, games)
        self.failed = {}                                     # season -> time of the last failed request
        self._lock = threading.Lock()

    def games(self, season, now):
        """Games since the seed. A failed re-read keeps the copy of this process: its gaps are counted as missing results."""
        rows = []
        for year in range(self.state['season'] + 1, season + 1):
            read_at, games = self.catalogs.get(year, (None, None))
            over = games is not None and year < season and all(g['score'] is not None for g in games)
            stale = not over and (read_at is None or not 0 <= now - read_at < self.fresh_seconds)
            if stale and now - self.failed.get(year, -math.inf) >= self.retry_seconds:
                fetcher = self.fetcher
                if fetcher is None:
                    from season_archive_collect import fetch_document as fetcher
                receipt = fetcher('EUROLEAGUE_LIVE', CATALOG.format(self.code, year))
                self.failed[year] = now
                if receipt.get('status') == 'DOCUMENT_RECEIVED':
                    try:
                        games = parse_catalog(receipt['document'], year, self.code)
                    except (KeyError, TypeError, AttributeError) as exc:
                        raise ValueError('STRENGTH_CATALOG_INVALID') from exc
                    self.catalogs[year] = (now, games)
                    del self.failed[year]
            if games is None:
                raise ValueError('STRENGTH_RESULTS_NOT_LOADED')
            rows += games
        return rows

    def current(self, now=None):
        """All games since the seed; none in the summer, when the next catalog is not complete."""
        now = time.time() if now is None else now
        day = utc_day(now)
        with self._lock:
            return self.games(season_of(day), now) if day.month not in (7, 8, 9) else []

    def forecasts(self, now=None):
        return replay(self.state, self.current(now), self.parameters)[0]

    def forecast(self, game_id, start, home, away, now=None):
        """One fixture's forecast, or a ValueError naming why there is none."""
        now = time.time() if now is None else now
        day = utc_day(start)
        with self._lock:
            games = self.games(season_of(day), now)
        row = next((g for g in games if g['id'] == game_id), None)
        if row is None:
            raise ValueError('STRENGTH_FIXTURE_NOT_IN_CATALOG')
        if (row['home'], row['away'], row['start']) != (home, away, start):
            raise ValueError('STRENGTH_FIXTURE_CONFLICT')
        found = replay(self.state, [g for g in games if g['day'] <= day], self.parameters)[0][game_id]
        return dict(found, unfinished=sum(g['score'] is None and g['day'] < day and g['start'] < now - FINISHED_AFTER_SECONDS for g in games))


def render(forecast, sealed_margin, market_margin):
    margin, half = forecast['home'] - forecast['away'], 0.674490 * forecast['margin_sd']
    home = round(100 * win_probability(margin, forecast['margin_sd']))
    market = f'piyasa {_num(market_margin, sign=True)} · ' if market_margin is not None else ''
    out = [TITLE + ' · resmî tahmin değildir, mühre girmez',
           f'Ev farkı · {market}güç {_num(margin, sign=True)} · mühürlü model {_num(sealed_margin, sign=True)}',
           f"Yarı ihtimalle {_num(margin - half, 0, sign=True)} ile {_num(margin + half, 0, sign=True)} arasında · "
           f'kazanma: ev %{home} · deplasman %{100 - home}',
           'Artı sayı ev sahibi önde, eksi sayı deplasman önde demektir.',
           'Mühürlü model ev avantajını hesaba katmaz. Geçmiş 712 maçta ortalama ev farkı hatası: mühürlü 10,1 · güç 9,4; piyasayla karşılaştırılmadı.',
           'Toplam sayı gösterilmez: orada daha iyi olduğu kanıtlanmadı.']
    notes = ['sakatlıklar ve ulusal lig maçları hesapta yok']
    if any(forecast['tired']):
        notes.append('son iki günde EuroLeague maçı oynayan: ' + ' ve '.join(
            n for n, t in zip(('ev sahibi', 'deplasman'), forecast['tired']) if t))
    if forecast['unfinished']:
        notes.append(f"{forecast['unfinished']} maçın sonucu eksik")
    return '\n'.join(out + ['Not: ' + ' · '.join(notes) + '.'])


_STORES = {}
_STORE_LOCK = threading.Lock()


def shared_store(league='EUROLEAGUE'):
    """The copy read for the user's own commands; the automatic notebook has another one."""
    with _STORE_LOCK:
        if league not in _STORES:
            _STORES[league] = Store(league=league)
        return _STORES[league]


def block(snapshot, now=None, store=None, values=None):
    """Text for one EuroLeague snapshot, or None. Reads the snapshot; never changes it."""
    if snapshot.get('league') != 'EUROLEAGUE':
        return None
    from hybrid_engine.period_decision_layer import market_consensus
    try:
        forecast = (store or shared_store()).forecast(
            str(snapshot['provider_fixture_ids'][0]), snapshot['fixture_start_utc'],
            str(snapshot['home']['provider_id']), str(snapshot['away']['provider_id']), now)
        market = market_consensus(snapshot.get('market_snapshot') or ()).get('market_implied_home_margin')
        if values is not None:
            values.update(margin=forecast['home'] - forecast['away'], absence=None)
        return render(forecast, snapshot['prediction']['home'] - snapshot['prediction']['away'], market)
    except ValueError as exc:
        reason = {'STRENGTH_RESULTS_NOT_LOADED': 'resmî sonuçlar okunamadı, birkaç dakika sonra yeniden deneyin'}.get(str(exc))
        return f'{TITLE}: hesaplanmadı · ' + (reason or (str(exc) if str(exc).startswith('STRENGTH_') else 'ValueError'))
