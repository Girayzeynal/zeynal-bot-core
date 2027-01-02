"""Güç modeli: opponent-adjusted NBA team ratings, shown beside the sealed model (shadow only).

The sealed projection averages each team's last ten games. This module rates every team's offence and
defence together from all games of the season, so the strength of the opponents, home court, the league
level and back-to-backs are separated, early-season noise is shrunk, and last season counts a little.

    home points = league + offence(home) - defence(away) + home court/2 + back-to-back + noise

It is one Kalman filter over 62 numbers (30 offences, 30 defences, league level, home court). A forecast
for a game uses only games of earlier New York days. The parameters were fitted on seasons 2020/21-2024/25
and then left alone; 2025/26 and 2026/27 were used only to measure (docs/strength-rating-20270102.md).

Nothing here feeds the sealed forecast, the ledger, the simulation, MODEL_DIGEST or the calibration plan,
and nothing is written to disk. Injuries are not in these numbers; hybrid_engine/absence_effect.py adds its own
line. EuroLeague has its own parameters and block in hybrid_engine/europe_strength.py; EuroCup was measured and
did not pass.

Data: hybrid_engine/strength_seed.json holds the end-of-2025/26 state and the 2026/27 results up to its
last day; later days come from the ESPN scoreboard, one request per day, kept in this process.
"""
import asyncio
from datetime import date, datetime, timedelta
import html
import json
import logging
import math
from pathlib import Path
import threading
import time
from zoneinfo import ZoneInfo

import numpy as np

LOG = logging.getLogger(__name__)
ET = ZoneInfo('America/New_York')
SEED_PATH = Path(__file__).with_name('strength_seed.json')
SCOREBOARD = 'https://site.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard?dates={}&limit=1000'
TEAMS = 30                                         # ESPN ids 1..30
LEAGUE, HOME = 2 * TEAMS, 2 * TEAMS + 1
SIZE = 2 * TEAMS + 2
# Fitted once on 2020/21-2024/25 by the likelihood of the two scores; never on a later game.
PARAMETERS = dict(team_drift=0.083453, league_drift=0.081208, season_carry=0.444872, season_variance=5.65922,
                  noise_sd=10.734514, noise_correlation=0.244702, back_to_back=-1.611824, home_drift=0.001398)
START_LEAGUE, START_HOME = 112.0, 2.0
SEASON_LEAGUE_VARIANCE, SEASON_HOME_VARIANCE = 6.0, 0.1
# Overtime adds this many points to an average game's total (2020/21-2024/25), for totals lines that include it.
OVERTIME_POINTS = 1.27
POLL_SECONDS = 1800
RETRY_SECONDS = 300
START_DELAY_SECONDS = 10                          # let Telegram polling settle first
REQUEST_PAUSE_SECONDS = 0.6
FINISHED_AFTER_SECONDS = 4 * 3600


def et_day(timestamp):
    return datetime.fromtimestamp(timestamp, ET).date()


def season_of(day):
    """The ESPN season number: 2027 for October 2026 to June 2027."""
    return day.year + (day.month >= 7)


def fresh_state():
    mean = np.zeros(SIZE)
    mean[LEAGUE], mean[HOME] = START_LEAGUE, START_HOME
    return dict(season=None, day=None, mean=mean,
                covariance=np.diag([2 * PARAMETERS['season_variance']] * (2 * TEAMS) + [16.0, 1.0]))


def _design(game):
    home, away = int(game['home']) - 1, int(game['away']) - 1
    court = 0.0 if game['neutral'] else 0.5
    h = np.zeros((2, SIZE))
    h[0, home], h[0, TEAMS + away], h[0, LEAGUE], h[0, HOME] = 1, -1, 1, court
    h[1, away], h[1, TEAMS + home], h[1, LEAGUE], h[1, HOME] = 1, -1, 1, -court
    return h


def replay(state, games, parameters=None):
    """(forecasts by game id, final state). Each game is forecast from earlier days only, then used.

    A game: id, day (date), home, away (ESPN team ids), neutral, score ((home, away) regulation points or
    None when it has not been played). Unplayed games are forecast, count for back-to-backs, teach nothing.
    """
    p = dict(PARAMETERS, **(parameters or {}))
    mean, cov = state['mean'].copy(), state['covariance'].copy()
    season, previous = state['season'], state['day']
    teams = np.arange(2 * TEAMS)
    noise = p['noise_sd'] ** 2 * np.array([[1, p['noise_correlation']], [p['noise_correlation'], 1]])
    last, out, by_day = {}, {}, {}
    for game in games:
        by_day.setdefault(game['day'], []).append(game)
    for day in sorted(by_day):
        if season_of(day) != season:
            if season is not None:
                mean[:LEAGUE] *= p['season_carry']
                cov[:LEAGUE, :] *= p['season_carry']
                cov[:, :LEAGUE] *= p['season_carry']
                cov[teams, teams] += p['season_variance']
                cov[LEAGUE, LEAGUE] += SEASON_LEAGUE_VARIANCE
                cov[HOME, HOME] += SEASON_HOME_VARIANCE
            season, last = season_of(day), {}
        elif previous is not None:
            gap = (day - previous).days
            cov[teams, teams] += p['team_drift'] * gap
            cov[LEAGUE, LEAGUE] += p['league_drift'] * gap
            cov[HOME, HOME] += p['home_drift'] * gap
        previous = day
        today = sorted(by_day[day], key=lambda g: (g.get('start', 0), g['id']))
        pending = []
        for game in today:
            tired = [last.get(game[side]) == day - timedelta(days=1) for side in ('home', 'away')]
            h, shift = _design(game), p['back_to_back'] * np.array(tired, float)
            points, spread = h @ mean + shift, h @ cov @ h.T + noise
            out[game['id']] = dict(
                home=float(points[0]), away=float(points[1]), day=day, back_to_back=tuple(tired),
                margin_sd=math.sqrt(spread[0, 0] + spread[1, 1] - 2 * spread[0, 1]),
                total_sd=math.sqrt(spread[0, 0] + spread[1, 1] + 2 * spread[0, 1]))
            pending.append((game, h, shift))
        for game, h, shift in pending:
            last[game['home']] = last[game['away']] = day
            if game['score'] is None:
                continue
            gain = cov @ h.T
            k = np.linalg.solve(h @ gain + noise, gain.T).T
            mean = mean + k @ (np.array(game['score'], float) - shift - h @ mean)
            cov = cov - k @ gain.T
            cov = (cov + cov.T) / 2
    return out, dict(season=season, day=previous, mean=mean, covariance=cov)


def win_probability(margin, sd):
    """Home win including overtime: a regulation tie is split evenly."""
    return 0.5 * (1 + math.erf(margin / sd / math.sqrt(2)))


def load_seed(path=SEED_PATH):
    raw = json.loads(Path(path).read_text())
    if raw['parameters'] != PARAMETERS:
        raise ValueError('STRENGTH_SEED_PARAMETERS_DIFFER')
    cov = np.zeros((SIZE, SIZE))
    cov[np.triu_indices(SIZE)] = raw['state']['covariance_upper']
    state = dict(season=raw['state']['season'], day=date.fromisoformat(raw['state']['day']),
                 mean=np.array(raw['state']['mean']), covariance=cov + np.triu(cov, 1).T)
    games = [dict(id=i, day=date.fromisoformat(d), start=s, home=h, away=a, neutral=bool(n), score=(hp, ap))
             for i, d, s, h, a, n, hp, ap in raw['games']]
    return state, games, date.fromisoformat(raw['games_through'])


def _points(value):
    number = float(value)
    if number != int(number) or not 0 <= number <= 300:
        raise ValueError('STRENGTH_SCORE_INVALID')
    return int(number)


def parse_scoreboard(document):
    """Regular-season games of one scoreboard. Postponed games are left out; anything unclear raises."""
    games = []
    for event in document['events']:
        competition = event['competitions'][0]
        kind = (competition.get('type') or {}).get('abbreviation')
        if event['season']['type'] != 2 or kind not in (None, 'STD'):      # preseason, playoffs, cup final
            continue
        sides = {t['homeAway']: t for t in competition['competitors']}
        ids = {side: str(sides[side]['team']['id']) for side in ('home', 'away')}
        if any(not i.isascii() or not i.isdigit() or not 1 <= int(i) <= TEAMS for i in ids.values()) or ids['home'] == ids['away']:
            raise ValueError('STRENGTH_TEAM_ID_INVALID')
        start = datetime.fromisoformat(competition['date'].replace('Z', '+00:00'))
        if start.tzinfo is None:
            raise ValueError('STRENGTH_START_INVALID')
        status, score, final = competition['status']['type'], None, None
        if status['completed'] is True:
            score = []
            for side in ('home', 'away'):
                periods = [_points(p['value'] if 'value' in p else p['displayValue']) for p in sides[side]['linescores']]
                if len(periods) < 4 or sum(periods) != _points(sides[side]['score']):
                    raise ValueError('STRENGTH_PERIODS_INVALID')
                score.append(sum(periods[:4]))
            score, final = tuple(score), tuple(_points(sides[side]['score']) for side in ('home', 'away'))
        elif status.get('state') == 'post':
            continue
        games.append(dict(id=str(event['id']), day=et_day(start.timestamp()), start=int(start.timestamp()), **ids,
                          neutral=competition.get('neutralSite') is True, score=score, final=final))
    return games


class Store:
    """Seed plus the scoreboards read in this process. Forecasts are recomputed only when results change."""

    def __init__(self, seed_path=SEED_PATH):
        self.state, self.seed_games, self.through = load_seed(seed_path)
        self.days = {}                       # date -> games of that scoreboard
        self.closed = set()                  # past days whose games all have a result
        self.error = None
        self._lock = threading.Lock()
        self._cache = None

    def _wanted(self, today):
        day = self.through + timedelta(days=1)
        while day <= today + timedelta(days=1):
            if day.month not in (7, 8, 9):
                yield day
            day += timedelta(days=1)

    def refresh(self, fetcher, now=None, pause=time.sleep):
        """Read every day that is not final yet. Stops at the first failed request; True when complete."""
        now = time.time() if now is None else now
        today, first = et_day(now), True
        for day in self._wanted(today):
            if day in self.closed:
                continue
            if not first:
                pause(REQUEST_PAUSE_SECONDS)
            first = False
            receipt = fetcher('ESPN', SCOREBOARD.format(day.strftime('%Y%m%d')))
            if receipt.get('status') != 'DOCUMENT_RECEIVED':
                self.error = str(receipt.get('status') or 'SOURCE_RECEIPT_INVALID')
                return False
            try:
                games = parse_scoreboard(receipt['document'])
            except (KeyError, IndexError, TypeError, ValueError, AttributeError) as exc:
                self.error = 'STRENGTH_SCOREBOARD_INVALID_' + type(exc).__name__.upper()
                return False
            with self._lock:
                if self.days.get(day) != games:
                    self.days[day] = games
                    self._cache = None
                if day < today and all(g['score'] is not None for g in games):
                    self.closed.add(day)
        self.error = None
        return True

    def missing_days(self, before):
        """Days before ``before`` whose scoreboard has not been read: no forecast until they are."""
        return [d for d in self._wanted(before - timedelta(days=2)) if d < before and d not in self.days]

    def games(self):
        known = {g['id']: g for g in self.seed_games}
        for day in sorted(self.days):
            known.update((g['id'], g) for g in self.days[day])
        return list(known.values())

    def schedule(self):
        """games(), safe to call while another thread refreshes."""
        with self._lock:
            return self.games()

    def forecasts(self):
        with self._lock:
            if self._cache is None:
                self._cache = replay(self.state, self.games())[0]
            return self._cache

    def forecast(self, game_id, start, home, away, now=None):
        """One fixture's forecast, or a ValueError naming why there is none."""
        now = time.time() if now is None else now
        day = et_day(start)
        missing = self.missing_days(min(day, et_day(now)))
        if missing:
            raise ValueError('STRENGTH_RESULTS_NOT_LOADED')
        found = self.forecasts().get(game_id)
        with self._lock:
            games = self.games()
        if found is None:
            if day <= et_day(now) + timedelta(days=1):
                raise ValueError('STRENGTH_FIXTURE_NOT_ON_SCOREBOARD')
            target = dict(id=game_id, day=day, start=start, home=home, away=away, neutral=False, score=None)
            found = replay(self.state, games + [target])[0][game_id]
        else:
            row = next(g for g in games if g['id'] == game_id)
            if (row['home'], row['away'], row['day']) != (home, away, day):
                raise ValueError('STRENGTH_FIXTURE_CONFLICT')
        unfinished = sum(1 for g in games if g['score'] is None and g['day'] < day and g['start'] < now - FINISHED_AFTER_SECONDS)
        return dict(found, unfinished=unfinished, schedule_known=day <= et_day(now) + timedelta(days=2))


def _num(value, digits=1, sign=False):
    text = format(value, ('+' if sign else '') + f'.{digits}f')
    return ('0' + text[2:] if float(text) == 0 and text[0] in '+-' else text).replace('.', ',').replace('-', '−')


def _absence_lines(margin, absence, names):
    """The home margin with the OUT players taken out, and whose absence moves it."""
    if absence['status'] != 'OK':
        return ['Eksik oyuncuların etkisi hesaplanamadı: maç istatistikleri okunamadı.']
    moving, lines = [p for p in absence['players'] if abs(p[2]) >= 0.05], [
        f"🏥 Eksiklerle ev farkı · güç {_num(margin, sign=True)} → <b>{_num(margin + absence['margin'], sign=True)}</b>"]
    for side in ('home', 'away'):
        rows = [f'{html.escape(name)} {_num(points, sign=True)}' for name, at, points in moving if at == side]
        if rows:
            lines.append(f"{html.escape(names[side])} eksikleri (kendi takımına etkisi): {', '.join(rows[:4])}"
                         + (f' ve {len(rows) - 4} oyuncu daha' if len(rows) > 4 else ''))
    if absence['out'] - absence['unknown'] > len(moving):
        lines.append(f"Etkisi sıfıra yakın ya da son 10 maçta oynamamış OUT: {absence['out'] - absence['unknown'] - len(moving)}")
    if absence['unknown']:
        lines.append(f"Kimliği eşleşmediği için hesaba katılmayan OUT: {absence['unknown']}")
    return lines + ['Toplam değişmedi: orada kazanç kanıtlanmadı. Oynaması şüpheli ve geri dönen oyuncular hesapta yok.']


def render(forecast, sealed, line, absence=None, names=None, candidate=None):
    """The block under the cards. ``line``: the seal's own median market total and implied home margin."""
    margin, total = forecast['home'] - forecast['away'], forecast['home'] + forecast['away']
    half = 0.674490 * forecast['total_sd']
    out = ['⚖️ <b>GÜÇ MODELİ (GÖLGE)</b> · resmî tahmin değildir, mühre girmez',
           f"Normal süre: {_num(forecast['home'])} – {_num(forecast['away'])} · ev farkı {_num(margin, sign=True)} · toplam {_num(total)}"
           f" · ev kazanma %{100 * win_probability(margin, forecast['margin_sd']):.0f}",
           f"Toplam yarı ihtimalle {total - half:.0f}–{total + half:.0f} arasında"]
    market_margin, market_total = line.get('margin'), line.get('total')
    if market_margin is not None:
        out.append(f"Ev farkı · piyasa {_num(market_margin, sign=True)} · güç {_num(margin, sign=True)} · mühürlü model {_num(sealed['margin'], sign=True)}")
    if market_total is not None:
        out.append(f"Toplam · piyasa {_num(market_total)} · güç {_num(total + OVERTIME_POINTS)} (uzatma payı dahil) · mühürlü model {_num(sealed['total'])}")
    if market_margin is not None:
        out.append('Ev farkında esas alınacak sayı piyasanınki: 1.545 maçta iki modelden de isabetliydi, modellerin ayrıştığı yön kazandırmadı.')
    if absence:
        out += _absence_lines(margin, absence, names)
    if candidate:
        from hybrid_engine.candidate import line as candidate_line
        out.append(html.escape(candidate_line(candidate, names)))
    notes = ['sakatlıklar yalnızca 🏥 satırında' if absence and absence['status'] == 'OK' else 'sakatlıklar hesapta yok']
    if any(forecast['back_to_back']):
        notes.append('üst üste maç: ' + ' ve '.join(n for n, t in zip(('ev sahibi', 'deplasman'), forecast['back_to_back']) if t))
    if not forecast['schedule_known']:
        notes.append('önceki günün programı henüz okunmadı')
    if forecast['unfinished']:
        notes.append(f"{forecast['unfinished']} maçın sonucu eksik")
    return '\n'.join(out + ['Not: ' + ' · '.join(notes) + '.'])


def block(store, snapshot, now=None, fetch=None, values=None):
    """Text for one NBA or EuroLeague snapshot, or None. Reads the snapshot; never changes it.

    ``values``, when given, receives the home margin, its change by the absent players and the NBA candidate."""
    if store is not None and snapshot.get('league') == 'EUROLEAGUE':
        from hybrid_engine.europe_strength import block as europe_block
        return europe_block(snapshot, now, values=values)
    if store is None or snapshot.get('league') != 'NBA':
        return None
    from hybrid_engine.period_decision_layer import market_consensus
    try:
        forecast = store.forecast(str(snapshot['provider_fixture_ids'][0]), snapshot['fixture_start_utc'],
                                  str(snapshot['home']['provider_id']), str(snapshot['away']['provider_id']), now)
        lines = market_consensus(snapshot.get('market_snapshot') or ())
        prediction = snapshot['prediction']
        sealed = dict(total=prediction['home'] + prediction['away'], margin=prediction['home'] - prediction['away'])
        try:
            from hybrid_engine.absence_effect import effect
            absence = effect(snapshot, fetch)
        except Exception as exc:                          # the rating itself never depends on the roster
            LOG.warning('absence effect failed: %s', type(exc).__name__)
            absence = dict(status='UNAVAILABLE')
        names = {side: str(snapshot[side].get('official_name') or side) for side in ('home', 'away')}
        from hybrid_engine.candidate import view
        margin, change = forecast['home'] - forecast['away'], absence.get('margin') if absence and absence['status'] == 'OK' else None
        candidate = view(margin, change, lines.get('market_implied_home_margin'))
        if values is not None:
            values.update(margin=margin, absence=change, candidate=candidate)
        return render(forecast, sealed, dict(total=lines.get('market_total'), margin=lines.get('market_implied_home_margin')), absence, names, candidate)
    except ValueError as exc:
        reason = {'STRENGTH_RESULTS_NOT_LOADED': 'son maç sonuçları henüz okunmadı, birkaç dakika sonra yeniden deneyin'}.get(str(exc))
        return '⚖️ <b>GÜÇ MODELİ (GÖLGE)</b>: hesaplanmadı · ' + (reason or (str(exc) if str(exc).startswith('STRENGTH_') else 'ValueError'))


async def run(app, fetcher=None):
    """Keep the results current. A failure is logged and retried; it never reaches the analysis."""
    if fetcher is None:
        from season_archive_collect import fetch_document as fetcher
    await asyncio.sleep(START_DELAY_SECONDS)
    while True:
        complete = False
        try:
            store = app.bot_data.get('strength_store')
            if store is None:
                store = await asyncio.to_thread(Store)
                app.bot_data['strength_store'] = store
            complete = await asyncio.to_thread(store.refresh, fetcher)
            if not complete:
                LOG.warning('strength results incomplete: %s', store.error)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            LOG.warning('strength refresh failed: %s', type(exc).__name__)
        await asyncio.sleep(POLL_SECONDS if complete else RETRY_SECONDS)
