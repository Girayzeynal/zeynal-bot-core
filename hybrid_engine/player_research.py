"""Oyuncu modeli araştırması (30.12.2026): does player availability improve the frozen model? Research only.

Never imported by production. /analyze, MODEL_DIGEST 954b2082 and the seal are untouched; player data
stays out of the live model (model_input=False). The question measured here, on the same games:

    Does knowing which players play, valued from their pre-game box scores, improve ABL_BASE
    (the production means re-derived and checked against PRODUCTION_V1)?

Player value: Hollinger Game Score per minute from every pre-cutoff game of the season, pulled toward
the replacement level with RATE_PRIOR_MINUTES pseudo-minutes. Replacement level: the per-minute Game
Score of pre-cutoff players averaging under REPLACEMENT_MAX_AVG_MINUTES. A player's value per game is
(rate - replacement) x his minutes.

Team change: the window average already contains a player in the share of window games he played, so
only the difference counts: delta = sum over players of (plays tonight - window games played / n) x value.
A player who missed every window game and is out again adds nothing (already absent from the average);
one who played all ten and is out subtracts his full value.

Who plays tonight (two pre-declared variants):
- PLY_LAST_GAME  the team's most recent pre-cutoff game: who played there. Known before tip-off.
- PLY_ORACLE     who actually played in the target game. Post-game information: an upper bound on
                 what perfect lineup knowledge could add, never a usable live forecast.

Mapping to points: residuals of ABL_BASE (total and margin) regressed on the team deltas (sum and
difference) through the origin, ridge-shrunk toward zero effect with RIDGE_PSEUDO_GAMES pseudo-games,
fitted on each fold's train + validation games only (labels available before the test cutoff). With
no signal the coefficients go to zero and the variant becomes ABL_BASE.

Every constant below is declared before any player data were fetched and is not tuned on evaluated games.
"""
from collections import Counter, defaultdict
import math
from statistics import mean
import time

from hybrid_engine import component_ablation as ca
from hybrid_engine.data import ASSUMED, Abstain, available_at, feature_cut, regulation
from hybrid_engine.distributions import gaussian_forecast, quarter_weights
from hybrid_engine.evaluation import serialize_forecast, summarize
from hybrid_engine.statistics import paired_cluster_interval
from hybrid_engine.walkforward import production_v1_forecast, rolling_folds

LABEL = 'PLAYER_RESEARCH_AVAILABILITY_ASSUMED'
ARCHIVE_FORMAT = 'PLAYER_BOX_ARCHIVE_V1'
REPORT_FORMAT = 'PLAYER_RESEARCH_WALK_FORWARD_V1'
DECLARED_AT_UTC = 1798628400          # 30.12.2026 14:00 TSİ, before any player box was fetched
BASE, REFERENCE = ca.BASE, ca.REFERENCE
PRIMARY, ORACLE = 'PLY_LAST_GAME', 'PLY_ORACLE'
VARIANTS = (PRIMARY, ORACLE)
RATE_PRIOR_MINUTES = 300.0
REPLACEMENT_MAX_AVG_MINUTES = 12.0
RIDGE_PSEUDO_GAMES = 100.0
MIN_FIT_GAMES = 30
CONSTANTS = dict(value='HOLLINGER_GAME_SCORE_PER_MINUTE', rate_prior_minutes=RATE_PRIOR_MINUTES,
                 replacement_max_avg_minutes=REPLACEMENT_MAX_AVG_MINUTES, ridge_pseudo_games=RIDGE_PSEUDO_GAMES,
                 minimum_fit_games=MIN_FIT_GAMES, window=ca.WINDOW, declared_at_utc=DECLARED_AT_UTC,
                 declared='BEFORE_ANY_PLAYER_DATA_NOT_TUNED_ON_EVALUATED_GAMES')
ASSUMPTIONS = dict(final_score_and_box_available_after_tipoff_seconds=86400, fixture_known_before_tipoff=True,
                   oracle='PLY_ORACLE uses the target game box score: post-game lineup, upper bound only')
ALWAYS_BLOCKED = ['AVAILABILITY_ASSUMED_NOT_PROVEN', 'NO_PROVEN_STRICT_OUT_OF_SAMPLE_IMPROVEMENT',
                  'PLY_ORACLE_USES_POSTGAME_LINEUP', 'NO_PREGAME_INJURY_REPORT_IN_HISTORY',
                  'LIVE_USE_REQUIRES_NEW_MODEL_DIGEST_AND_SEPARATE_APPROVAL']

# --------------------------------------------------------------------------- ESPN player box extraction

STATS = ('minutes', 'points', 'fg', 'fg3', 'ft', 'oreb', 'dreb', 'ast', 'stl', 'blk', 'tov', 'pf')
KEYS = {'minutes': 'minutes', 'points': 'points', 'fieldGoalsMade-fieldGoalsAttempted': 'fg',
        'threePointFieldGoalsMade-threePointFieldGoalsAttempted': 'fg3', 'freeThrowsMade-freeThrowsAttempted': 'ft',
        'offensiveRebounds': 'oreb', 'defensiveRebounds': 'dreb', 'assists': 'ast', 'steals': 'stl',
        'blocks': 'blk', 'turnovers': 'tov', 'fouls': 'pf'}
NAMES = {'MIN': 'minutes', 'PTS': 'points', 'FG': 'fg', '3PT': 'fg3', 'FT': 'ft', 'OREB': 'oreb', 'DREB': 'dreb',
         'AST': 'ast', 'STL': 'stl', 'BLK': 'blk', 'TO': 'tov', 'PF': 'pf'}


def _count(value, high=200):
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        raise ValueError('PLAYER_STAT_NOT_INTEGER')
    text = str(value).strip()
    if not text.isdigit() or int(text) > high:
        raise ValueError('PLAYER_STAT_NOT_INTEGER')
    return int(text)


def _pair(value):
    if not isinstance(value, str) or value.count('-') != 1:
        raise ValueError('PLAYER_MADE_ATTEMPTED_INVALID')
    made, attempted = (_count(v) for v in value.split('-'))
    if made > attempted:
        raise ValueError('PLAYER_MADE_EXCEEDS_ATTEMPTED')
    return made, attempted


def _columns(group):
    keys, names = group.get('keys'), group.get('names')
    if isinstance(keys, list) and any(k in KEYS for k in keys):
        return [KEYS.get(k) for k in keys]
    if isinstance(names, list):
        return [NAMES.get(n) for n in names]
    raise ValueError('PLAYER_STAT_COLUMNS_MISSING')


def player_rows(document, row):
    """Per-player box lines of one validated ESPN summary; any inconsistency rejects the whole game.

    Call only after hybrid_engine.boxes.normalize_box(row, receipt) accepted the same receipt (identity,
    final status, team ids, period scores). Checks here: every column present, made <= attempted, each
    player's points = 2 FGM + 3PM + FTM, each team's player points = its final score, no player twice.
    """
    teams = {row['home_team_id'], row['away_team_id']}
    out, seen, points = [], set(), Counter()
    for team in document['boxscore']['players']:
        tid = str(team['team']['id'])
        if tid not in teams:
            raise ValueError('PLAYER_TEAM_NOT_IN_FIXTURE')
        groups = team.get('statistics') or []
        if not groups:
            raise ValueError('PLAYER_STAT_GROUP_MISSING')
        for group, athlete in ((g, a) for g in groups for a in (g.get('athletes') or [])):
            columns = _columns(group)
            if not set(STATS) <= set(c for c in columns if c):
                raise ValueError('PLAYER_STAT_FIELD_MISSING')
            pid = str(athlete['athlete']['id'])
            if not pid.isdigit() or pid in seen:
                raise ValueError('PLAYER_ID_INVALID_OR_DUPLICATE')
            seen.add(pid)
            stats = athlete.get('stats') or []
            if athlete.get('didNotPlay') is True or not stats:
                if any(s not in ('', '0', '0-0', '--', '-') for s in stats):
                    raise ValueError('PLAYER_DNP_WITH_STATS')
                out.append(dict(player_id=pid, team_id=tid, played=False, minutes=0, **dict.fromkeys(
                    ('pts', 'fgm', 'fga', 'fg3m', 'fg3a', 'ftm', 'fta', 'oreb', 'dreb', 'ast', 'stl', 'blk', 'tov', 'pf'), 0)))
                continue
            if len(stats) != len(columns):
                raise ValueError('PLAYER_STAT_LENGTH_MISMATCH')
            v = {c: s for c, s in zip(columns, stats) if c}
            fgm, fga = _pair(v['fg']); fg3m, fg3a = _pair(v['fg3']); ftm, fta = _pair(v['ft'])
            if fg3m > fgm or fg3a > fga:
                raise ValueError('PLAYER_THREES_EXCEED_FIELD_GOALS')
            line = dict(player_id=pid, team_id=tid, minutes=_count(v['minutes'], 75), pts=_count(v['points']),
                        fgm=fgm, fga=fga, fg3m=fg3m, fg3a=fg3a, ftm=ftm, fta=fta,
                        **{k: _count(v[k]) for k in ('oreb', 'dreb', 'ast', 'stl', 'blk', 'tov', 'pf')})
            if line['pts'] != 2 * fgm + fg3m + ftm:
                raise ValueError('PLAYER_POINTS_ARITHMETIC_CONFLICT')
            line['played'] = line['minutes'] > 0
            points[tid] += line['pts']
            out.append(line)
    finals = dict(zip((row['home_team_id'], row['away_team_id']), row['final_scores']))
    if any(points[t] != finals[t] for t in teams):
        raise ValueError('PLAYER_POINTS_TEAM_TOTAL_CONFLICT')
    if not all(any(p['played'] and p['team_id'] == t for p in out) for t in teams):
        raise ValueError('PLAYER_TEAM_WITHOUT_PLAYERS')
    return out


def collect_players(cohort, fetcher, *, interval=0.6, sleep=time.sleep):
    """Fetch and validate one ESPN summary per NBA cohort game; raw documents are never kept.

    Stops (fail-closed) when the source denies or rate-limits, and when the first ten requests all fail.
    """
    from hybrid_engine.boxes import normalize_box, url_for
    games, failures, stopped = [], [], None
    rows = sorted((v[0] for v in cohort if v[0]['league'] == 'NBA' and v[0].get('provider') == 'ESPN'),
                  key=lambda r: (r['fixture_start_utc'], r['fixture_id']))
    for index, row in enumerate(rows):
        if stopped:
            failures.append(dict(fixture_id=row['fixture_id'], reason='NOT_REQUESTED_AFTER_' + stopped))
            continue
        if index and interval:
            sleep(interval)
        try:
            receipt = fetcher('ESPN', url_for(row))
            if receipt.get('status') != 'DOCUMENT_RECEIVED':
                failures.append(dict(fixture_id=row['fixture_id'], reason=str(receipt.get('status', 'SOURCE_ERROR')),
                                     http_status=receipt.get('http_status')))
                if receipt.get('http_status') in (401, 403, 429):
                    stopped = 'SOURCE_DENIED_OR_RATE_LIMITED'
            else:
                normalize_box(row, receipt)
                games.append(dict(fixture_id=row['fixture_id'], document_sha256=receipt['document_sha256'],
                                  observed_at_utc=receipt['observed_at_utc'],
                                  players=player_rows(receipt['document'], row)))
        except (ValueError, KeyError, TypeError, AttributeError, IndexError) as exc:
            failures.append(dict(fixture_id=row['fixture_id'], reason=str(exc) if isinstance(exc, ValueError)
                                 and str(exc).isupper() else type(exc).__name__))
        if index == 9 and not games:
            stopped = 'FIRST_TEN_REQUESTS_FAILED'
    return dict(format=ARCHIVE_FORMAT, games=games, failures=failures, requested=len(rows),
                raw_documents_kept=False, source='ESPN game summary (public, terms of storage NOT_ESTABLISHED)',
                source_attestation='LOCAL_HASH_NOT_INDEPENDENT_ATTESTATION', data_kind='POSTGAME_BOX_SCORE')


def load_archive(document):
    if document.get('format') != ARCHIVE_FORMAT:
        raise ValueError('PLAYER_ARCHIVE_FORMAT_REQUIRED')
    boxes = {}
    for game in document['games']:
        if game['fixture_id'] in boxes:
            raise ValueError('PLAYER_ARCHIVE_DUPLICATE_GAME')
        boxes[game['fixture_id']] = game
    return boxes

# --------------------------------------------------------------------------- features


def game_score(p):
    """Hollinger Game Score (box-score composite)."""
    return (p['pts'] + .4 * p['fgm'] - .7 * p['fga'] - .4 * (p['fta'] - p['ftm']) + .7 * p['oreb'] + .3 * p['dreb']
            + p['stl'] + .7 * p['ast'] + .7 * p['blk'] - .4 * p['pf'] - p['tov'])


class Ratings:
    """Pre-cutoff per-minute Game Score of every player, shrunk toward the replacement level."""

    def __init__(self, history, boxes, start):
        minutes, score, games = Counter(), Counter(), Counter()
        self.box_games = self.missing_games = 0
        for r in history:
            if r['fixture_start_utc'] >= start:
                raise ValueError('PLAYER_HISTORY_AFTER_CUTOFF')
            game = boxes.get(r['fixture_id'])
            if game is None:
                self.missing_games += 1
                continue
            self.box_games += 1
            for p in game['players']:
                if p['played']:
                    minutes[p['player_id']] += p['minutes']; score[p['player_id']] += game_score(p); games[p['player_id']] += 1
        bench = [pid for pid in minutes if minutes[pid] / games[pid] < REPLACEMENT_MAX_AVG_MINUTES]
        bench_minutes = sum(minutes[pid] for pid in bench)
        if not bench_minutes:
            raise Abstain('PLAYER_REPLACEMENT_LEVEL_UNAVAILABLE')
        self.replacement = sum(score[pid] for pid in bench) / bench_minutes
        self.minutes, self.score, self.games = minutes, score, games

    def rate(self, pid):
        return (self.score[pid] + RATE_PRIOR_MINUTES * self.replacement) / (self.minutes[pid] + RATE_PRIOR_MINUTES)

    def average_minutes(self, pid):
        return self.minutes[pid] / self.games[pid] if self.games[pid] else 0.0


def _played(game, team):
    return {p['player_id']: p['minutes'] for p in game['players'] if p['team_id'] == team and p['played']}


def team_delta(cut, boxes, ratings, side, variant):
    """(delta in Game Score units, players whose share changed) for one team and one availability variant."""
    team, start = cut.target[side + '_team_id'], cut.target['fixture_start_utc']
    games = ca._window(cut.history, team, start)                      # exactly the ABL_BASE window
    if any(g['fixture_id'] not in boxes for g in games):
        raise Abstain('PLAYER_WINDOW_BOX_MISSING')
    window = [_played(boxes[g['fixture_id']], team) for g in games]
    if variant == PRIMARY:
        tonight = set(window[-1])
    elif variant == ORACLE:
        target = boxes.get(cut.target['fixture_id'])
        if target is None:
            raise Abstain('PLAYER_TARGET_BOX_MISSING')
        tonight = set(_played(target, team))
    else:
        raise ValueError('UNKNOWN_PLAYER_VARIANT')
    n, delta, changed = len(window), 0.0, 0
    for pid in set().union(*window) | tonight:
        played = [w[pid] for w in window if pid in w]
        share = (pid in tonight) - len(played) / n
        if share == 0:
            continue
        minutes = mean(played) if played else ratings.average_minutes(pid)
        delta += share * (ratings.rate(pid) - ratings.replacement) * minutes
        changed += 1
    return delta, changed


def ridge(xs, residuals):
    """Coefficient through the origin, shrunk toward 0 with RIDGE_PSEUDO_GAMES pseudo-games of no effect."""
    if len(xs) != len(residuals) or len(xs) < MIN_FIT_GAMES:
        raise Abstain('PLAYER_FIT_INSUFFICIENT_GAMES')
    sxx = sum(x * x for x in xs)
    if sxx == 0:
        return 0.0
    return sum(x * r for x, r in zip(xs, residuals)) / (sxx + RIDGE_PSEUDO_GAMES * sxx / len(xs))

# --------------------------------------------------------------------------- walk-forward


class _Game:
    """Everything one example needs, computed once: reference, ABL_BASE law and the player deltas."""

    def __init__(self, cut, boxes):
        self.cut = cut
        self.reference = production_v1_forecast(cut)
        means, self.stds, _ = ca.variant_means(cut, ca._rest_deltas(self.reference))
        if max(abs(m - s) for m, s in zip(means[BASE], self.reference.scores)) > 1e-6:
            raise Abstain('ABLATION_BASE_DOES_NOT_REPRODUCE_PRODUCTION')
        if min(self.stds) <= 0:
            raise Abstain('ABLATION_NO_OBSERVED_SCORE_DISPERSION')
        self.base, self.weights = means[BASE], quarter_weights(cut)
        self.deltas, self.reasons, self.changed = {}, Counter(), {}
        try:
            ratings = Ratings(cut.history, boxes, cut.target['fixture_start_utc'])
        except Abstain as exc:
            self.reasons[str(exc)] += 1
            return
        for variant in VARIANTS:
            try:
                (home, home_changed), (away, away_changed) = (team_delta(cut, boxes, ratings, s, variant)
                                                              for s in ('home', 'away'))
            except Abstain as exc:
                self.reasons[variant + ':' + str(exc)] += 1
                continue
            self.deltas[variant] = (home, away)
            self.changed[variant] = home_changed + away_changed

    def features(self, variant):
        home, away = self.deltas[variant]
        return home + away, home - away

    def forecast(self, name, coefficients=None):
        means = list(self.base)
        if name in VARIANTS:
            x_total, x_margin = self.features(name)
            total, margin = coefficients[0] * x_total, coefficients[1] * x_margin
            means = [means[0] + (total + margin) / 2, means[1] + (total - margin) / 2]
        return gaussian_forecast(means, self.stds, self.weights, method='ANALYTIC', model=name)


def _examples(cohort):
    groups, rejected = {}, Counter()
    for versions in cohort:
        native = [r for r in versions if r.get('_native_truth', True)]
        row = max(native, key=lambda r: r['ingested_at_utc'])
        if row['league'] != 'NBA':
            rejected['PLAYER_RESEARCH_NBA_ONLY'] += 1
            continue
        try:
            cut = feature_cut(cohort, row, mode=ASSUMED)
        except Abstain as exc:
            rejected[str(exc)] += 1
            continue
        groups.setdefault(row['league'] + ' ' + row['season'], []).append(dict(
            cut=cut, row=row, label=regulation(row), label_available_utc=available_at(row, ASSUMED)))
    return groups, dict(rejected)


def _gates(paired, base_metrics, candidate_metrics, base_count):
    """Pre-declared: margin MAE is the claim; total MAE and winner Brier must not get worse."""
    margin = paired.get('metrics', {}).get('margin_mae', {})
    total = paired.get('metrics', {}).get('total_mae', {})
    interval = margin.get('interval')
    brier = lambda m: (m.get('winner') or {}).get('brier')
    return dict(
        paired_games_at_least_50=paired.get('n', 0) >= 50,
        day_clusters_at_least_20=paired.get('day_clusters', 0) >= 20,
        coverage_at_least_80_percent=base_count > 0 and paired.get('n', 0) >= .8 * base_count,
        margin_interval_upper_below_zero=interval is not None and interval[1] < 0,
        margin_mae_improvement_at_least_2_percent='candidate' in margin and margin['candidate'] <= .98 * margin['baseline'],
        total_mae_not_worse='candidate' in total and total['candidate'] <= total['baseline'],
        winner_brier_not_worse=None not in (brier(candidate_metrics), brier(base_metrics))
        and brier(candidate_metrics) <= brier(base_metrics))


def evaluate(cohort, boxes, provenance, *, progress=None):
    report = dict(format=REPORT_FORMAT, label=LABEL, evaluation_class=ASSUMED, generated_at_utc=int(time.time()),
                  assumptions=ASSUMPTIONS, constants=CONSTANTS, reference_model=REFERENCE, base_model=BASE,
                  primary_variant=PRIMARY, upper_bound_variant=ORACLE, model_input=False, production_changed=False,
                  data_class=provenance.get('data_class', 'UNVERIFIED'),
                  source_permission=provenance.get('source_permission', 'NOT_ESTABLISHED'), cohorts={})
    groups, report['abstentions'] = _examples(cohort)
    for key, examples in groups.items():
        rows = {n: [] for n in (REFERENCE, BASE) + VARIANTS}
        target = dict(folds=[], model_rows=rows)
        report['cohorts'][key] = target
        reasons, cache, changed = Counter(), {}, {v: [] for v in VARIANTS}
        try:
            folds = list(rolling_folds(examples))
        except Abstain as exc:
            target.update(status='ABSTAIN', reason=str(exc))
            continue

        def game(e):
            fid = e['cut'].target['fixture_id']
            if fid not in cache:
                try:
                    cache[fid] = _Game(e['cut'], boxes)
                    reasons.update(cache[fid].reasons)
                except Abstain as exc:
                    cache[fid] = None
                    reasons['BASE:' + str(exc)] += 1
            return cache[fid]

        for fold in folds:
            if not fold['test'] or not (fold['train'] or fold['validation']):
                reasons['EMPTY_FOLD_AFTER_AVAILABILITY_PURGE'] += 1
                continue
            fit = fold['train'] + fold['validation']
            ids = {e['cut'].target['fixture_id'] for e in fit}
            assert not ids & {e['cut'].target['fixture_id'] for e in fold['test']}
            assert all(e['label_available_utc'] <= fold['test_cutoff'] for e in fit)
            trace = dict(fold=fold['fold'], test_cutoff=fold['test_cutoff'], fit_games=len(fit), test=len(fold['test']),
                         coefficients={})
            coefficients = {}
            for variant in VARIANTS:
                usable = [(g, e['label']) for e in fit if (g := game(e)) is not None and variant in g.deltas]
                try:
                    totals = [g.features(variant)[0] for g, _ in usable]; margins = [g.features(variant)[1] for g, _ in usable]
                    res_total = [sum(label) - sum(g.base) for g, label in usable]
                    res_margin = [(label[0] - label[1]) - (g.base[0] - g.base[1]) for g, label in usable]
                    coefficients[variant] = (ridge(totals, res_total), ridge(margins, res_margin))
                    trace['coefficients'][variant] = dict(total=coefficients[variant][0], margin=coefficients[variant][1],
                                                          games=len(usable))
                except Abstain as exc:
                    reasons[variant + ':' + str(exc)] += 1
                    trace['coefficients'][variant] = dict(status=str(exc), games=len(usable))
            target['folds'].append(trace)
            for e in fold['test']:
                g = game(e)
                if g is None:
                    continue
                began = time.perf_counter()
                rows[REFERENCE].append(serialize_forecast(e['cut'], g.reference, e['row'], 0.0, 'TEST'))
                rows[BASE].append(serialize_forecast(e['cut'], g.forecast(BASE), e['row'], time.perf_counter() - began, 'TEST'))
                for variant in VARIANTS:
                    if variant in coefficients and variant in g.deltas:
                        began = time.perf_counter()
                        forecast = g.forecast(variant, coefficients[variant])
                        rows[variant].append(serialize_forecast(e['cut'], forecast, e['row'], time.perf_counter() - began, 'TEST'))
                        changed[variant].append(g.changed[variant])
            if progress:
                progress(dict(cohort=key, fold=fold['fold'], test_games=len(fold['test'])))
        target['abstentions'] = dict(reasons)
        target['test_games'] = {n: len(v) for n, v in rows.items()}
        target['players_with_changed_share'] = {v: dict(games=len(c), mean=mean(c) if c else None,
                                                        games_with_any_change=sum(1 for x in c if x))
                                                for v, c in changed.items()}
        target['comparisons'] = {}
        for variant in VARIANTS:
            common = {r['fixture_id'] for r in rows[variant]} & {r['fixture_id'] for r in rows[BASE]}
            pick = lambda name: [r for r in rows[name] if r['fixture_id'] in common]
            metrics = {n: summarize(pick(n)) for n in (REFERENCE, BASE, variant)}
            paired = paired_cluster_interval(pick(BASE), pick(variant))
            gates = _gates(paired, metrics[BASE], metrics[variant], len(rows[BASE]))
            target['comparisons'][variant] = dict(common_games=len(common), metrics=metrics, paired_vs_base=paired,
                                                  paired_vs_reference=paired_cluster_interval(pick(REFERENCE), pick(variant)),
                                                  gates=dict(gates, all_met=all(gates.values())))
    met = sorted(f'{k} {v}' for k, c in report['cohorts'].items() for v, comp in c.get('comparisons', {}).items()
                 if comp['gates']['all_met'])
    report['acceptance'] = dict(status='PLAYER_RESEARCH_ONLY', blockers=list(ALWAYS_BLOCKED), gates_met_under_assumption=met,
                                production_deploy_permitted=False, main_merge_permitted=False,
                                live_switch_permitted=False)
    if not groups:
        report['acceptance']['blockers'].append('NO_ASSUMED_FIXTURE_AND_HISTORY_COHORT')
    return report


def finite_report(report):
    """Reject NaN or infinity anywhere before publication."""
    def walk(value):
        if isinstance(value, float) and not math.isfinite(value):
            raise ValueError('PLAYER_REPORT_NOT_FINITE')
        if isinstance(value, dict):
            for v in value.values():
                walk(v)
        elif isinstance(value, (list, tuple)):
            for v in value:
                walk(v)
    walk(report)
    return report
