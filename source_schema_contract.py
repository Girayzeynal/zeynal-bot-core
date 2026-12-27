"""Shadow schema contract for the source documents /analyze reads.

HTTP 200 and a matching SHA-256 prove that a document arrived intact, not that it still
has the fields the parsers read. For each source document this module names the first
required field that is missing or of the wrong type (SCHEMA_DRIFT), plus how many
fields failed. It is a diagnostic only: it never raises, never changes a receipt, never
stops an analysis, and nothing here feeds a forecast, a simulation or a sealed record.

Every rule mirrors a field the parser already indexes or type-checks, on the same rows and
under the same branch the parser takes, so a document the parser accepts reports no drift:
a row the parser refuses early (an NBA game outside the regular season, a EuroLeague game
outside phase RS) is held only to the fields read before that refusal, and a team schedule
only to what verified_history reads: every row's season and status, a completed row's date,
and the id, teams and score of the ten most recent completed games before now.
  ESPN scoreboard and game summary  -> season_archive_inventory._nba,
                                       providers.espn_completed_event, verified_history
  ESPN team schedule                -> verified_history.nba_history
  ESPN team directory / membership  -> providers.season_participants.parse_participants
  EuroLeague games / season / clubs -> season_archive_inventory._euro, archive_catalog,
                                       providers.season_participants.parse_participants
Not covered: player box scores (rotation), injuries and rosters, market providers.
"""
from datetime import datetime
import re
import time

_MISSING = object()
_MAX_COUNT = 999

_ESPN_SITE = 'https://site.api.espn.com/apis/site/v2/sports/basketball/nba/'
_CONTRACT_URLS = (
    ('ESPN', 'ESPN_SCOREBOARD', re.compile(re.escape(_ESPN_SITE) + r'scoreboard\?')),
    ('ESPN', 'ESPN_TEAM_SCHEDULE', re.compile(re.escape(_ESPN_SITE) + r'teams/[0-9]+/schedule\?')),
    ('ESPN', 'ESPN_GAME_SUMMARY', re.compile(re.escape(_ESPN_SITE) + r'summary\?')),
    ('ESPN', 'ESPN_TEAM_DIRECTORY', re.compile(re.escape(_ESPN_SITE) + r'teams\?')),
    ('ESPN', 'ESPN_SEASON_MEMBERSHIP',
     re.compile(r'https://sports\.core\.api\.espn\.com/v2/sports/basketball/leagues/nba/seasons/[0-9]{4}/teams\?')),
    ('EUROLEAGUE_LIVE', 'EUROLEAGUE_GAMES',
     re.compile(r'https://api-live\.euroleague\.net/v2/competitions/[EU]/seasons/[EU][0-9]{4}/games\Z')),
    ('EUROLEAGUE_LIVE', 'EUROLEAGUE_CLUBS',
     re.compile(r'https://api-live\.euroleague\.net/v2/competitions/[EU]/seasons/[EU][0-9]{4}/clubs\Z')),
    ('EUROLEAGUE_LIVE', 'EUROLEAGUE_SEASON',
     re.compile(r'https://api-live\.euroleague\.net/v2/competitions/[EU]/seasons/[EU][0-9]{4}\Z')),
)


def _is(kind, value):
    if value is _MISSING:
        return False
    if kind == 'str':
        return type(value) is str
    if kind == 'int':
        return type(value) is int
    if kind == 'bool':
        return type(value) is bool
    if kind == 'list':
        return type(value) is list
    if kind == 'dict':
        return type(value) is dict
    if kind == 'present':
        return value is not None
    if kind == 'linescore':      # verified_history fills a missing value from displayValue
        return type(value) is dict and (type(value.get('value')) in (int, float) or type(value.get('displayValue')) is str)
    raise ValueError(kind)


def _child(node, key):
    if type(key) is int:
        return node[key] if type(node) is list and 0 <= key < len(node) else _MISSING
    return node[key] if type(node) is dict and key in node else _MISSING


def _label(base, key):
    if type(key) is int:
        return f'{base}[{key}]'
    return key if not base else f'{base}.{key}'


def _expand(node, path, base=''):
    """(label, value) for every node the path reaches; '[]' means every list element."""
    if not path:
        yield base, node
        return
    key, rest = path[0], path[1:]
    if key == '[]':
        if type(node) is not list:
            yield base, _MISSING
            return
        for index, item in enumerate(node):
            yield from _expand(item, rest, f'{base}[{index}]')
        return
    yield from _expand(_child(node, key), rest, _label(base, key))


def _value(node, path):
    for key in path:
        node = _child(node, key)
    return node


# A rule is (path, kind) or (path, kind, condition); condition(element, document) says
# whether the parser reads that field on this element, so a field it reads only for
# completed games, regular-season rows or the history candidates is demanded only there.
_COMPETITION = ('competitions', 0)
_STATUS = _COMPETITION + ('status', 'type')
_COMPETITORS = _COMPETITION + ('competitors',)


def _regular(element, document=None):
    """season_archive_inventory._nba refuses a game outside the regular season before anything else."""
    return _value(element, ('season', 'type')) == 2 and type(_value(element, ('season', 'type'))) is int


def _espn_completed(element, document=None):
    return _regular(element) and _value(element, _STATUS + ('completed',)) is True


def _espn_not_completed(element, document=None):
    return _regular(element) and _value(element, _STATUS + ('completed',)) is False


def _completed_row(element, document=None):
    return _value(element, _STATUS + ('completed',)) is True


def _start(element):
    value = _value(element, ('date',))
    if type(value) is not str:
        return None
    try:
        start = datetime.fromisoformat(value.replace('Z', '+00:00'))
    except ValueError:
        return None
    return start.timestamp() if start.tzinfo is not None else None


def _history_candidate(element, document):
    """One of the ten most recent completed games before now: the rows nba_history reads in full."""
    events = _value(document, ('events',))
    if type(events) is not list:
        return False
    now = time.time()
    rows = [e for e in events if _completed_row(e) and (_start(e) or now) < now]
    rows.sort(key=lambda e: e['date'], reverse=True)
    return any(e is element for e in rows[:10])


def _euro_rs(element, document=None):
    """season_archive_inventory._euro refuses a game outside phase RS right after its season check."""
    return _value(element, ('phaseType', 'code')) == 'RS'


def _played(element, document=None):
    return _euro_rs(element) and _value(element, ('played',)) is True


def _has_partials(side):
    return lambda element, document=None: _played(element) and type(_value(element, (side, 'partials'))) is dict


_ESPN_GAME = (
    (('season', 'year'), 'int'),
    (('season', 'type'), 'int'),
    (('id',), 'str', _regular),
    (('competitions',), 'list', _regular),
    (_COMPETITORS, 'list', _regular),
    (_COMPETITORS + ('[]', 'homeAway'), 'str', _regular),
    (_COMPETITORS + ('[]', 'team', 'id'), 'str', _regular),
    (_STATUS + ('completed',), 'bool', _regular),
    (_STATUS + ('name',), 'str', _espn_completed),
    (_COMPETITORS + ('[]', 'score'), 'present', _espn_completed),
)

_EURO_GAME = (
    (('season', 'code'), 'str'),
    (('season', 'competitionCode'), 'str'),
    (('season', 'year'), 'int'),
    (('season', 'alias'), 'str'),
    (('phaseType', 'code'), 'str'),
    (('gameCode',), 'int', _euro_rs),
    (('identifier',), 'str', _euro_rs),
    (('confirmedDate',), 'bool', _euro_rs),
    (('confirmedHour',), 'bool', _euro_rs),
    (('gameStatus',), 'str', _euro_rs),
    (('utcDate',), 'str', _euro_rs),
    (('played',), 'bool', _euro_rs),
) + tuple(rule for side in ('local', 'road') for rule in (
    ((side, 'club', 'code'), 'str', _euro_rs),
    ((side, 'club', 'isVirtual'), 'bool', _euro_rs),
    ((side, 'score'), 'int', _played),
    ((side, 'partials', 'extraPeriods'), 'dict', _has_partials(side)),
) + tuple(((side, 'partials', f'partials{i}'), 'present', _has_partials(side)) for i in range(1, 5)))

# contract name -> list of (element path, rules); () is the document itself.
CONTRACTS = {
    'ESPN_SCOREBOARD': (
        ((), ((('events',), 'list'),)),
        # Summaries are fetched only for completed games, so a scheduled game's state is a
        # scoreboard rule alone.
        (('events', '[]'), _ESPN_GAME + ((('date',), 'str', _regular), (_STATUS + ('state',), 'str', _espn_not_completed))),
    ),
    'ESPN_GAME_SUMMARY': (
        ((), ((('header',), 'dict'),)),
        (('header',), _ESPN_GAME + (
            (_COMPETITION + ('id',), 'str', _regular),
            (_COMPETITION + ('date',), 'str', _regular),
            (_COMPETITORS + ('[]', 'linescores'), 'list', _espn_completed),
            (_COMPETITORS + ('[]', 'linescores', '[]'), 'linescore', _espn_completed),
        )),
    ),
    'ESPN_TEAM_SCHEDULE': (
        ((), ((('team', 'id'), 'str'), (('season', 'year'), 'int'), (('season', 'type'), 'int'),
              (('events',), 'list'))),
        (('events', '[]'), (
            (('season', 'year'), 'int'),
            (('seasonType', 'type'), 'int'),
            (('competitions',), 'list'),
            (_STATUS, 'dict'),
            (('date',), 'str', _completed_row),
            (('id',), 'str', _history_candidate),
            (_COMPETITORS, 'list', _history_candidate),
            (_COMPETITORS + ('[]', 'homeAway'), 'str', _history_candidate),
            (_COMPETITORS + ('[]', 'team', 'id'), 'str', _history_candidate),
            (_COMPETITORS + ('[]', 'score'), 'present', _history_candidate),
        )),
    ),
    'ESPN_TEAM_DIRECTORY': (
        ((), ((('sports',), 'list'), (('sports', 0, 'leagues'), 'list'),
              (('sports', 0, 'leagues', 0, 'slug'), 'str'), (('sports', 0, 'leagues', 0, 'year'), 'int'),
              (('sports', 0, 'leagues', 0, 'teams'), 'list'))),
        # displayName is read only for teams in the membership document, so it is not demanded here.
        (('sports', 0, 'leagues', 0, 'teams', '[]'), ((('team', 'id'), 'str'),)),
    ),
    'ESPN_SEASON_MEMBERSHIP': (
        ((), ((('count',), 'int'), (('pageCount',), 'int'), (('pageIndex',), 'int'), (('items',), 'list'))),
        (('items', '[]'), ((('$ref',), 'str'),)),
    ),
    'EUROLEAGUE_GAMES': (
        ((), ((('total',), 'int'), (('data',), 'list'))),
        (('data', '[]'), _EURO_GAME),
    ),
    'EUROLEAGUE_SEASON': (
        ((), ((('code',), 'str'), (('competitionCode',), 'str'), (('year',), 'int'))),
    ),
    'EUROLEAGUE_CLUBS': (
        ((), ((('total',), 'int'), (('data',), 'list'))),
        (('data', '[]'), ((('code',), 'str'), (('isVirtual',), 'bool'), (('name',), 'str'))),
    ),
}


def contract_for(provider, url):
    if type(url) is not str:
        return None
    for owner, name, pattern in _CONTRACT_URLS:
        if owner == provider and pattern.match(url):
            return name
    return None


def check_document(contract, document):
    """(first failing field path, number of failing fields), or None when the contract holds."""
    first, count = None, 0
    for root, rules in CONTRACTS[contract]:
        for base, element in _expand(document, root):
            if element is _MISSING:
                continue          # the parent rule already reported the missing container
            for rule in rules:
                path, kind = rule[0], rule[1]
                if len(rule) > 2 and not rule[2](element, document):
                    continue
                for label, value in _expand(element, path, base):
                    if not _is(kind, value):
                        count += 1
                        if first is None:
                            first = label or '(belge)'
                        if count >= _MAX_COUNT:
                            return first, count
    return None if first is None else (first, count)


def schema_drift(provider, url, receipt):
    """dict(contract, path, count) for a received document that breaks its contract, else None.

    Never raises: a document this module cannot read is reported as nothing, not as drift.
    """
    try:
        if not isinstance(receipt, dict) or receipt.get('status') != 'DOCUMENT_RECEIVED':
            return None
        contract = contract_for(provider, url)
        if contract is None:
            return None
        found = check_document(contract, receipt.get('document'))
        if found is None:
            return None
        return dict(contract=contract, path=found[0], count=found[1])
    except Exception:
        return None
