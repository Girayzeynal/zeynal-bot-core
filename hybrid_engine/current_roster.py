"""Append-only current NBA availability observations, never old forecast inputs.

NBA PDF text is a parsed source observation, not an independently verified
medical/eligibility fact. ESPN IDs and publication/actual retrieval clocks stay
explicit. No player effect, lineup, model adjustment or calibration occurs.
"""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
import hashlib
import html
import importlib.util
import json
import os
import re
import subprocess
import sys
import threading
import time
from zoneinfo import ZoneInfo

from core.league_identity import normalize_name
from core.team_identity import digest
from hybrid_engine.boxes import publish_json
from hybrid_engine.data import local_path
from hybrid_engine.nba_injury_source import official_nba_injury_report_reference
from telegram_delivery import tsi


TTL = 300
MAX_BYTES = 8*1024*1024
# Player model-input gate (PR-2). Official injury-report rows become model inputs only through
# official_pdf_clock_verified. Until player data passes an out-of-sample test and an explicit
# release, the clock flag is never granted, even when the official PDF is reachable and its title
# verifies. Not an environment variable on purpose; changing it is a reviewed code change.
PLAYER_MODEL_INPUT_ENABLED = False
GATE_CLOSED_CODE = 'PLAYER_MODEL_GATE_CLOSED_BY_CODE'
GATE_CLOSED_CANDIDATE_CODE = 'PLAYER_MODEL_GATE_CLOSED_CANDIDATE_WITHHELD'
PREFIX = 'https://site.api.espn.com/apis/site/v2/sports/basketball/nba/'
NBA_COM_INJURY_URL = 'https://www.nba.com/players/injury-report'
# Direct official PDF (decision 30.12.2026, "Resmî rapor 403"): when both official index pages answer
# HTTP 403, the report PDF is requested directly from the NBA's own CDN at the published file name of the
# most recent quarter-hour slots. Same publisher, same file; no index page, no other provider. Only slots
# inside the existing 30-minute freshness rule (official_report_link.MAX_AGE) are tried; never asserted
# as the latest report.
DIRECT_SLOT_MINUTES = 15
DIRECT_SLOT_COUNT = 3
CDN_REPORT_PREFIX = 'https://ak-static.cms.nba.com/referee/injury/Injury-Report_'
# Season index answers that lead to the NBA's own injury-report page (decision 30.12.2026): access denied
# (403) and moved (301/302/307/308; redirects are never followed). Any other code fails as before.
INDEX_FALLBACK_STATUSES = (301, 302, 307, 308, 403)
_CDN_TEXT_URL = re.compile(r'https:(?:\\?/){2}ak-static\.cms\.nba\.com(?:\\?/)referee(?:\\?/)injury(?:\\?/)'
                           r'Injury-Report_20[0-9]{2}-[0-9]{2}-[0-9]{2}_[0-9]{2}_[0-9]{2}(?:AM|PM)\.pdf')
# Honest identification (no browser imitation), for the NBA's own pages only: ESPN answers HTTP 403 to this
# User-Agent (#293 -> #294, 27.12.2026), so every ESPN request keeps the library default. So does the PDF host
# ak-static.cms.nba.com (02.01.2027): it never answers a User-Agent with the word "bot", while the library's
# own name gets the file at once. Its robots.txt leaves /referee/injury/ open to every agent (Crawl-Delay: 1).
REQUEST_HEADERS = {'User-Agent': 'ZeynalBot/1.0 (personal non-commercial basketball analysis)',
                   'Accept': 'application/pdf,application/json,text/html;q=0.8,*/*;q=0.5'}
STATUS = {'Out': 'Oynamayacak', 'Questionable': 'Oynaması belirsiz', 'Doubtful': 'Oynaması zor',
          'Probable': 'Oynaması muhtemel', 'Available': 'Oynayabilir',
          'Day-To-Day': 'Gün gün izleniyor', 'Suspended': 'Cezalı'}


def utc(text):
    value = datetime.fromisoformat(text.replace('Z', '+00:00'))
    if value.tzinfo is None:
        raise ValueError('EXPLICIT_SOURCE_UTC_REQUIRED')
    return int(value.timestamp())


_NBA_CITY_TO_FRANCHISE = {
    normalize_name(city): normalize_name(franchise)
    for city, franchise in (
        ('Atlanta', 'Atlanta Hawks'), ('Boston', 'Boston Celtics'),
        ('Brooklyn', 'Brooklyn Nets'), ('Charlotte', 'Charlotte Hornets'),
        ('Chicago', 'Chicago Bulls'), ('Cleveland', 'Cleveland Cavaliers'),
        ('Dallas', 'Dallas Mavericks'), ('Denver', 'Denver Nuggets'),
        ('Detroit', 'Detroit Pistons'), ('Golden State', 'Golden State Warriors'),
        ('Houston', 'Houston Rockets'), ('Indiana', 'Indiana Pacers'),
        ('LA Clippers', 'Los Angeles Clippers'), ('LA Lakers', 'Los Angeles Lakers'),
        ('Memphis', 'Memphis Grizzlies'), ('Miami', 'Miami Heat'),
        ('Milwaukee', 'Milwaukee Bucks'), ('Minnesota', 'Minnesota Timberwolves'),
        ('New Orleans', 'New Orleans Pelicans'), ('New York', 'New York Knicks'),
        ('Oklahoma City', 'Oklahoma City Thunder'), ('Orlando', 'Orlando Magic'),
        ('Philadelphia', 'Philadelphia 76ers'), ('Phoenix', 'Phoenix Suns'),
        ('Portland', 'Portland Trail Blazers'), ('Sacramento', 'Sacramento Kings'),
        ('San Antonio', 'San Antonio Spurs'), ('Toronto', 'Toronto Raptors'),
        ('Utah', 'Utah Jazz'), ('Washington', 'Washington Wizards'),
    )
}


def team_key(text):
    key = normalize_name(text)
    key = _NBA_CITY_TO_FRANCHISE.get(key, key)
    return 'laclippers' if key == 'losangelesclippers' else key


def player_key(text):
    if ',' in text:
        last, first = text.split(',', 1)
        text = first.strip()+' '+last.strip()
    return normalize_name(text)


_NBA_ABBREVIATIONS = {
    team_key(name): code for name,code in (
        ('Atlanta Hawks','ATL'),('Boston Celtics','BOS'),('Brooklyn Nets','BKN'),
        ('Charlotte Hornets','CHA'),('Chicago Bulls','CHI'),('Cleveland Cavaliers','CLE'),
        ('Dallas Mavericks','DAL'),('Denver Nuggets','DEN'),('Detroit Pistons','DET'),
        ('Golden State Warriors','GSW'),('Houston Rockets','HOU'),('Indiana Pacers','IND'),
        ('Los Angeles Clippers','LAC'),('Los Angeles Lakers','LAL'),('Memphis Grizzlies','MEM'),
        ('Miami Heat','MIA'),('Milwaukee Bucks','MIL'),('Minnesota Timberwolves','MIN'),
        ('New Orleans Pelicans','NOP'),('New York Knicks','NYK'),('Oklahoma City Thunder','OKC'),
        ('Orlando Magic','ORL'),('Philadelphia 76ers','PHI'),('Phoenix Suns','PHX'),
        ('Portland Trail Blazers','POR'),('Sacramento Kings','SAC'),('San Antonio Spurs','SAS'),
        ('Toronto Raptors','TOR'),('Utah Jazz','UTA'),('Washington Wizards','WAS'))}


def teams_from_verified_context(context):
    """Use only the already preflight-verified fixture/team IDs when ESPN summary is down."""
    teams={}
    for side in ('home','away'):
        item=context[side];pid=str(item.get('provider_id',''))
        name=item.get('official_name')
        abbreviation=_NBA_ABBREVIATIONS.get(team_key(name)) if isinstance(name,str) else None
        if (not re.fullmatch(r'[0-9]{1,15}',pid) or not abbreviation or
                not isinstance(name,str) or not name.strip()):
            raise ValueError('ROSTER_CONTEXT_TEAM_IDENTITY_UNAVAILABLE')
        teams[side]=dict(id=pid,name=name,abbreviation=abbreviation)
    if teams['home']['id']==teams['away']['id']:
        raise ValueError('ROSTER_CONTEXT_DUPLICATE_TEAM')
    return teams


def context_for(snapshot):
    result = {key: deepcopy(snapshot[key]) for key in ('league', 'season', 'fixture_id',
        'provider_fixture_ids', 'fixture_start_utc', 'prediction_generated_at_utc', 'model_digest', 'home', 'away')}
    result['original_snapshot_sha256'] = digest(snapshot)
    if (result['league'] != 'NBA' or len(result['provider_fixture_ids']) != 1 or
            re.fullmatch(r'[0-9]{1,15}', result['provider_fixture_ids'][0]) is None or
            type(result['prediction_generated_at_utc']) is not int or type(result['fixture_start_utc']) is not int or
            not 0 < result['prediction_generated_at_utc'] < result['fixture_start_utc']):
        raise ValueError('NBA_ROSTER_FORECAST_CONTEXT_REQUIRED')
    for side in ('home', 'away'):
        team = result[side]
        if not re.fullmatch(r'[0-9]{1,8}', team.get('provider_id', '')):
            raise ValueError('EXPLICIT_ESPN_TEAM_ID_REQUIRED')
        team_key(team['official_name'])
    if result['home']['provider_id'] == result['away']['provider_id']:
        raise ValueError('DISTINCT_ROSTER_TEAMS_REQUIRED')
    return result


def season_index(season):
    match = re.fullmatch(r'(20[0-9]{2})/(20[0-9]{2})', season)
    if match is None or int(match[2]) != int(match[1])+1:
        raise ValueError('EXPLICIT_ROSTER_SEASON_REQUIRED')
    return f'https://official.nba.com/nba-injury-report-{match[1]}-{match[2][-2:]}-season/'


def allowed_url(url):
    if re.fullmatch(re.escape(PREFIX)+r'(summary\?event=[0-9]{1,15}|teams/[0-9]{1,8}/roster\?season=20[0-9]{2})', url):
        return True
    if re.fullmatch(r'https://official\.nba\.com/nba-injury-report-20[0-9]{2}-[0-9]{2}-season/', url):
        return True
    if url == NBA_COM_INJURY_URL:
        return True
    return bool(re.fullmatch(r'https://ak-static\.cms\.nba\.com/referee/injury/Injury-Report_20[0-9]{2}-[0-9]{2}-[0-9]{2}_[0-9]{2}_[0-9]{2}(AM|PM)\.pdf', url))


def direct_report_urls(now_utc, *, count=DIRECT_SLOT_COUNT, minutes=DIRECT_SLOT_MINUTES):
    """Official CDN file names of the latest quarter-hour slots (US Eastern), newest first."""
    from zoneinfo import ZoneInfo
    zone = ZoneInfo('America/New_York')
    now = datetime.fromtimestamp(now_utc, zone).replace(second=0, microsecond=0)
    slot = now.replace(minute=now.minute - now.minute % minutes)
    urls = []
    for i in range(count):
        t = slot - timedelta(minutes=minutes * i)
        urls.append(f"{CDN_REPORT_PREFIX}{t:%Y-%m-%d}_{t:%I}_{t:%M}{t:%p}.pdf")
    return urls


def request_headers(url):
    """The bot's identification for nba.com pages; None (library default) for the PDF host and every other source."""
    from urllib.parse import urlsplit
    host = urlsplit(url).hostname or ''
    return dict(REQUEST_HEADERS) if host != 'ak-static.cms.nba.com' and (host == 'nba.com' or host.endswith('.nba.com')) else None


READ_TIMEOUT_SECONDS = 4


def native_get(url, *, deadline, read_timeout=READ_TIMEOUT_SECONDS):
    """Free fixed public origins; no keys, redirects, unbounded body or retries."""
    import requests
    if not allowed_url(url):
        raise ValueError('ROSTER_SOURCE_URL_REFUSED')
    began = int(time.time())
    remaining = deadline-time.monotonic()
    if remaining <= 0:
        raise TimeoutError('ROSTER_REQUEST_BUDGET')
    try:
        with requests.get(url, timeout=(min(2, remaining), min(read_timeout, remaining)), headers=request_headers(url),
                          stream=True, allow_redirects=False) as response:
            if response.status_code != 200:
                retry = response.headers.get('Retry-After', '')
                failure = dict(url=url, status='SOURCE_HTTP_ERROR', http_status=response.status_code,
                               retry_after=min(3600, int(retry)) if retry.isascii() and retry.isdigit() else 300)
                location = response.headers.get('Location')
                if 300 <= response.status_code < 400 and isinstance(location, str):
                    failure['location'] = location[:300]          # diagnosis only; never followed
                return failure
            chunks = bytearray()
            for block in response.iter_content(65536):
                chunks.extend(block)
                if len(chunks) > MAX_BYTES or time.monotonic() > deadline:
                    raise ValueError('ROSTER_SOURCE_BUDGET')
    except requests.RequestException as exc:
        return dict(url=url, status='SOURCE_UNAVAILABLE', error=type(exc).__name__)
    completed = int(time.time())
    body = bytes(chunks)
    return dict(url=url, status='RECEIVED', started_at_utc=began, observed_at_utc=completed,
                body_sha256=hashlib.sha256(body).hexdigest(), body=body)


class Links(HTMLParser):
    def __init__(self):
        super().__init__(); self.urls = []

    def handle_starttag(self, tag, attrs):
        if tag == 'a':
            self.urls.extend(value for key, value in attrs if key == 'href' and value and
                             value.startswith('https://ak-static.cms.nba.com/referee/injury/'))


def report_links(body):
    """Official CDN PDF links of an index page: <a href> links and, for pages that carry them in embedded
    page data, the same strict file-name pattern in the text (escaped slashes undone)."""
    text = body.decode('utf-8')
    parser = Links(); parser.feed(text)
    return set(parser.urls) | {m.replace('\\/', '/') for m in _CDN_TEXT_URL.findall(text)}


def latest_report(body, now, season, fixture_start_utc=None):
    """Select the newest timestamped official PDF link for this fixture's ET date."""
    urls = report_links(body)
    candidates = []
    fixture_day = (datetime.fromtimestamp(fixture_start_utc, ZoneInfo('America/New_York')).date()
                   if type(fixture_start_utc) is int else None)
    for url in urls:
        try:
            ref = official_nba_injury_report_reference(url, retrieved_at_utc=now, prediction_utc=now)
            report_day = datetime.fromtimestamp(ref['report_timestamp_utc'], ZoneInfo('America/New_York')).date()
            year = report_day.year
            if (int(season[:4]) <= year <= int(season[-4:]) and
                    now-ref['report_timestamp_utc'] <= 6*3600 and
                    (fixture_day is None or report_day == fixture_day)):
                candidates.append(ref)
        except ValueError:
            continue
    return max(candidates, key=lambda r: r['report_timestamp_utc']) if candidates else None


def bind_summary(document, context, now):
    header = document['header']; comps = header['competitions']
    fid = context['provider_fixture_ids'][0]
    if header['id'] != fid or len(comps) != 1 or comps[0]['id'] != fid:
        raise ValueError('ROSTER_FIXTURE_ID_MISMATCH')
    comp = comps[0]
    if utc(comp['date']) != context['fixture_start_utc'] or header['season']['year'] != int(context['season'][-4:]):
        raise ValueError('ROSTER_FIXTURE_CLOCK_OR_SEASON_MISMATCH')
    state = comp['status']['type']
    if state.get('name') != 'STATUS_SCHEDULED' or state.get('completed') is not False or now >= context['fixture_start_utc']:
        raise ValueError('ROSTER_FIXTURE_NOT_PREMATCH')
    teams = {}
    if len(comp['competitors']) != 2:
        raise ValueError('ROSTER_FIXTURE_PAIR_REQUIRED')
    for row in comp['competitors']:
        side = row['homeAway']; team = row['team']; expected = context[side]
        if (side not in ('home', 'away') or side in teams or team['id'] != expected['provider_id'] or
                row['id'] != team['id'] or team_key(team['displayName']) != team_key(expected['official_name']) or
                re.fullmatch('[A-Z]{2,4}', team['abbreviation']) is None):
            raise ValueError('ROSTER_FIXTURE_TEAM_MISMATCH')
        teams[side] = dict(id=team['id'], name=team['displayName'], abbreviation=team['abbreviation'])
    return teams


def espn_rows_detailed(document, teams, now):
    """Bind each ESPN injury to its source group and exact fixture team identity.

    ESPN's group-level team object is the authoritative association for its
    athlete rows. If an athlete/item also carries a team object, every supplied
    identity field must agree with that group. Foreign groups are counted and
    skipped individually; they cannot abort the whole fixture review.
    """
    rows = []; rejected = 0; cross_team_rejected = 0; seen = set()
    groups = document.get('injuries')
    if not isinstance(groups, list) or len(groups) > 30:
        return [], 1, 0
    ids = {str(v['id']): v for v in teams.values()}
    for group in groups:
        source_rows = group.get('injuries') if isinstance(group, dict) else None
        if not isinstance(source_rows, list) or len(source_rows) > 50:
            rejected += 1
            continue
        source_team = group.get('team') if isinstance(group, dict) else None
        tid = str(source_team.get('id', '')) if isinstance(source_team, dict) else ''
        expected = ids.get(tid)
        abbreviation = source_team.get('abbreviation') if isinstance(source_team, dict) else None
        display_name = source_team.get('displayName') if isinstance(source_team, dict) else None
        group_matches = bool(expected and tid not in seen and isinstance(display_name, str)
            and team_key(display_name) == team_key(expected['name'])
            and isinstance(abbreviation, str)
            and abbreviation.upper() == str(expected.get('abbreviation', '')).upper())
        if not group_matches:
            cross_team_rejected += len(source_rows)
            continue
        seen.add(tid)
        for item in source_rows:
            try:
                if not isinstance(item, dict):
                    raise ValueError('INVALID_INJURY_ROW')
                athlete = item['athlete']; pid = athlete['id']; name = athlete['displayName']
                # ESPN versions may repeat the team on the athlete or injury row.
                # If present, it must match the enclosing group on ID, name and abbreviation.
                nested_team = athlete.get('team') or item.get('team')
                if nested_team is not None:
                    if not isinstance(nested_team, dict):
                        raise ValueError('INVALID_PLAYER_TEAM_IDENTITY')
                    nested_id = str(nested_team.get('id', tid))
                    nested_name = nested_team.get('displayName', display_name)
                    nested_abbr = nested_team.get('abbreviation', abbreviation)
                    if (nested_id != tid or not isinstance(nested_name, str) or
                        team_key(nested_name) != team_key(display_name) or
                        not isinstance(nested_abbr, str) or nested_abbr.upper() != abbreviation.upper()):
                        cross_team_rejected += 1
                        continue
                at = utc(item['date']); status = item['status']
                if not isinstance(pid, str) or not re.fullmatch('[0-9]{1,15}', pid) or status not in STATUS or not 0 < at <= now:
                    raise ValueError('INVALID_STATUS')
                normalize_name(name)
                detail = item.get('details', {})
                note = ' · '.join(str(detail.get(k) or '') for k in ('type', 'detail', 'side')).strip(' ·')[:300]
                rows.append(dict(team_id=tid, team_name=expected['name'], team_abbreviation=abbreviation.upper(),
                                 player_id=pid, player_name=name, status=status, source='ESPN',
                                 status_updated_at_utc=at, note=note,
                                 identity_status='SOURCE_PLAYER_ID', independent_status_verified=False))
            except (KeyError, ValueError, TypeError):
                rejected += 1
    return rows, rejected, cross_team_rejected


def espn_rows(document, teams, now):
    rows, rejected, cross_team_rejected = espn_rows_detailed(document, teams, now)
    return rows, rejected + cross_team_rejected


def roster_ids(document, team, season):
    if (document['team']['id'] != team['id'] or
            team_key(document['team']['displayName']) != team_key(team['name']) or
            document['season']['year'] != int(season[-4:])):
        raise ValueError('ROSTER_DIRECTORY_TEAM_OR_SEASON_MISMATCH')
    athletes = document['athletes']
    if not isinstance(athletes, list) or len(athletes) > 100:
        raise ValueError('ROSTER_DIRECTORY_BUDGET')
    result = {}; duplicate_keys = set(); id_keys = {}
    for athlete in athletes:
        pid = athlete['id']; key = player_key(athlete['displayName'])
        if not re.fullmatch('[0-9]{1,15}', pid):
            raise ValueError('ROSTER_DIRECTORY_PLAYER_ID')
        if key in result:
            duplicate_keys.add(key)
        if pid in id_keys:
            duplicate_keys.update((key, id_keys[pid]))
        result[key] = pid; id_keys[pid] = key
    for key in duplicate_keys:
        result.pop(key, None)
    return result


def nba_rows(extraction, teams, directories, context, report_at):
    start = datetime.fromtimestamp(context['fixture_start_utc'], ZoneInfo('America/New_York'))
    # The report prints the NBA's own codes (GSW, NYK, UTA); ESPN's differ for several teams (GS, NY, UTAH).
    matchup = '@'.join(_NBA_ABBREVIATIONS.get(team_key(teams[side]['name'])) or teams[side]['abbreviation'] for side in ('away', 'home'))
    result = []; rejected = 0
    for row in extraction.get('rows', []):
        if row.get('matchup') != matchup:
            continue
        try:
            # Check the game date and clock too, not just a recurring team pair.
            day = datetime.strptime(row['game_date'], '%m/%d/%Y').date()
            clock = re.fullmatch(r'(\d{1,2}):(\d{2})(?:\s*(AM|PM))?(?:\s*\(ET\))?', row['game_time'], re.I)
            if clock is None:
                raise ValueError('NBA_GAME_CLOCK')
            hour, minute = int(clock[1]), int(clock[2])
            if clock[3]:
                if not 1 <= hour <= 12: raise ValueError('NBA_GAME_CLOCK')
                hour = hour % 12 + (12 if clock[3].upper() == 'PM' else 0)
            precision = 'EXPLICIT_24H_OR_MERIDIEM'
            if not clock[3] and 1 <= hour <= 12:
                # NBA tables use 07:00(ET) without an AM/PM marker. Do not
                # pretend this proves a UTC clock; date+ordered pair binds the
                # observation and the display exposes the clock limitation.
                precision = 'MERIDIEM_NOT_STATED'
                matches_clock = (hour % 12, minute) == (start.hour % 12, start.minute)
            else:
                matches_clock = (hour, minute) == (start.hour, start.minute)
            if day != start.date() or not matches_clock:
                raise ValueError('NBA_GAME_CLOCK_MISMATCH')
            found = [t for t in teams.values() if team_key(t['name']) == team_key(row['team'])]
            if len(found) != 1 or row['status'] not in STATUS:
                raise ValueError('NBA_TEAM_OR_STATUS')
            team = found[0]; key = player_key(row['player_name'])
            pid = directories.get(team['id'], {}).get(key)
            result.append(dict(team_id=team['id'], team_name=team['name'], player_id=pid,
                player_name=row['player_name'], status=row['status'], source='NBA_OFFICIAL_PDF',
                status_updated_at_utc=report_at, note=row['reason'][:300],
                source_clock_precision=precision,
                identity_status='EXACT_ESPN_ROSTER_MATCH' if pid else 'PLAYER_ID_NOT_VERIFIED',
                independent_status_verified=False))
        except (KeyError, ValueError, TypeError):
            rejected += 1
    return result, rejected


PDF_MEMORY_MIB = 90                 # the reading process needs about 50 MiB (real reports of 01.01.2027)


def available_memory_mib(path='/proc/meminfo'):
    """Free memory of the machine, or None where it is not stated."""
    try:
        with open(path) as lines:
            return next(int(line.split()[1]) // 1024 for line in lines if line.startswith('MemAvailable:'))
    except (OSError, ValueError, IndexError, StopIteration):
        return None


def pdf_extract(path, *, deadline):
    if importlib.util.find_spec('pdfplumber') is None:
        return dict(status='PDF_DEPENDENCY_MISSING', rows=[], extraction_verified=False)
    free = available_memory_mib()
    if free is not None and free < PDF_MEMORY_MIB:
        return dict(status='PDF_MEMORY_LOW', rows=[], extraction_verified=False)
    remaining = min(6, deadline-time.monotonic())
    if remaining <= 0: raise TimeoutError('ROSTER_PDF_BUDGET')
    # The parser needs no credentials or network configuration. An explicit
    # allowlist also excludes provider aliases such as API_BASKETBALL_KEY.
    env = {k: os.environ[k] for k in ('PATH','PYTHONPATH','LANG','LC_ALL','TMPDIR') if k in os.environ}
    env.update(OPENBLAS_NUM_THREADS='1', OMP_NUM_THREADS='1', MALLOC_ARENA_MAX='1', PYTHONDONTWRITEBYTECODE='1')
    run = subprocess.run([sys.executable, '-m', 'hybrid_engine.roster_pdf_worker', str(path)],
                         capture_output=True, timeout=remaining, env=env, check=False)
    if run.returncode or len(run.stdout) > 512*1024:
        return dict(status='PDF_WORKER_RESOURCE_OR_PARSE_FAILURE', rows=[], extraction_verified=False)
    return json.loads(run.stdout)


def review_diagnostics(review):
    """Safe bounded evidence summary; not an eligibility or playing assessment."""
    grouped={}
    for r in review.get('records',[]):
        if r.get('status') not in ('Out','Suspended'): continue
        key=(r.get('team_id'),r.get('player_id') or 'UNMAPPED:'+str(r.get('player_name','')))
        item=grouped.setdefault(key,dict(team=str(r.get('team_name',''))[:160],
            player=str(r.get('player_name',''))[:160],player_id=r.get('player_id'),sources=set()))
        item['sources'].add(r['source'])
    missing=[]
    for item in grouped.values():
        absent={'ESPN','NBA_OFFICIAL_PDF'}-item['sources']
        if absent:
            missing.append(dict(item,sources=sorted(item['sources']),missing_sources=sorted(absent)))
    return dict(official_stage=review.get('official_stage'),official_code=review.get('official_code'),
        official_http_status=review.get('official_http_status'),
        official_extraction_status=review.get('official_extraction_status'),
        official_parsed_rows=review.get('official_parsed_rows'),
        official_fixture_rows=review.get('official_fixture_rows'),
        official_note_scope=review.get('official_note_scope'),
        official_discovery_mode=review.get('official_discovery_mode'),
        latest_report_verified=review.get('latest_report_verified'),
        official_pdf_clock_verified=review.get('official_pdf_clock_verified'),
        index_failure=review.get('index_failure'),
        successful_source_urls=[s.get('url') for s in review.get('sources',[])],
        missing_absence_corroboration=missing[:20],missing_absence_count=len(missing),
        diagnostic_only=True,confidence_index=None)


def inspect_review(directory,fixture_id):
    """Read old source observations without API requests, rewrites or backfill."""
    root=local_path(directory); selected=None; scanned=0
    for path in root.glob('review-*.json'):
        scanned+=1
        if scanned>1000 or path.is_symlink() or path.stat().st_size>1024*1024:
            raise ValueError('ROSTER_INSPECTION_ARCHIVE_BUDGET')
        w=json.loads(path.read_text()); p=w['payload']
        if digest(p)!=w['sha256'] or path.stem!='review-'+w['sha256']:
            raise ValueError('ROSTER_INSPECTION_PIN')
        if fixture_id not in p['provider_fixture_ids']: continue
        if selected is None or (p['observed_at_utc'],w['sha256'])>(selected['payload']['observed_at_utc'],selected['sha256']):
            selected=w
    if selected is None:
        return dict(status='ARCHIVE_UNAVAILABLE',diagnostic_only=True,api_requests_made=0,forecast_changed=False)
    p=selected['payload']
    return dict(status='READ_ONLY_ARCHIVED_ROSTER_DIAGNOSTIC',provider_fixture_ids=p['provider_fixture_ids'],
        observed_at_utc=p['observed_at_utc'],source_review_sha256=selected['sha256'],
        details=review_diagnostics(p),legacy_failure_stage_unknown=bool(p.get('warnings') and not p.get('official_stage')),
        api_requests_made=0,forecast_changed=False,online_training=False,production_changed=False)


def official_error_code(exc):
    known={'ROSTER_SOURCE_UNAVAILABLE','ROSTER_SOURCE_COOLDOWN','ROSTER_SOURCE_PIN_OR_CLOCK',
        'INVALID_OFFICIAL_PDF','ROSTER_PDF_ARCHIVE_CONFLICT','ROSTER_EXTRACTION_PIN',
        'INCONSISTENT_INJURY_REPORT_PAGE_TITLE','UNVERIFIED_INJURY_CONTINUATION_LAYOUT',
        'EXPLICIT_REPORT_TOO_OLD','EXPLICIT_REPORT_TITLE_NOT_VERIFIED','EXPLICIT_REPORT_TITLE_CLOCK_MISMATCH',
        'EXPLICIT_REPORT_BODY_CHANGED'}
    if str(exc) in known: return str(exc)
    if isinstance(exc,(TimeoutError,subprocess.TimeoutExpired)): return 'OFFICIAL_SOURCE_OR_PARSE_TIMEOUT'
    if isinstance(exc,OSError): return 'OFFICIAL_ARCHIVE_IO_ERROR'
    return 'OFFICIAL_SCHEMA_OR_EXTRACTION_ERROR'


def gate_candidates(records):
    """Players OUT in both ESPN and the official report for the same team and player id.

    The same pairing rule the model's candidate admission uses; rotation and eligibility gates are
    not evaluated here, so this only says a candidate would have been formed, not that it would
    have changed the score.
    """
    espn = {(str(r.get('team_id')), r.get('player_id')) for r in records
            if r.get('source') == 'ESPN' and r.get('status') == 'Out' and r.get('player_id')}
    return sum(1 for r in records if r.get('source') == 'NBA_OFFICIAL_PDF' and r.get('status') == 'Out'
               and r.get('player_id') and (str(r.get('team_id')), r.get('player_id')) in espn)


# Statuses ESPN lists that the seal's roster evidence has no value for (verified_analysis keeps five). They
# are counted for the display only; the seal and the model are unchanged.
NOT_SEALED_STATUSES = ('Day-To-Day', 'Suspended')


class CurrentRosterReview:
    def __init__(self, directory, *, getter=native_get, extractor=pdf_extract, clock=time.time, report_archive=None,
                 player_model_input_enabled=PLAYER_MODEL_INPUT_ENABLED):
        if type(player_model_input_enabled) is not bool:
            raise ValueError('PLAYER_MODEL_GATE_FLAG')
        # Production never passes this argument (a static test enforces it); tests open it explicitly.
        self.player_model_input_enabled = player_model_input_enabled
        self.directory = local_path(directory); self.directory.mkdir(parents=True, exist_ok=True)
        self.getter = getter; self.extractor = extractor; self.clock = clock
        self.lock = threading.Lock(); self.cache = {}; self.sources = {}; self.cooldowns = {}
        self.last_source_failure=None
        self.report_archive=None if report_archive is None else local_path(report_archive)
        self.failure_codes={}
        # ESPN injury list per event id, this process only (display annotation, never part of the seal).
        self.espn_listings={}

    def _remember_listing(self, event_id, **listing):
        self.espn_listings.pop(event_id, None)
        while len(self.espn_listings) >= 32:
            self.espn_listings.pop(next(iter(self.espn_listings)))
        self.espn_listings[event_id] = dict(listing, observed_at_utc=int(self.clock()))

    def espn_listing(self, event_id):
        listing = self.espn_listings.get(event_id)
        return deepcopy(listing) if listing else None

    def _get(self, url, deadline):
        self.last_source_failure=None
        if not allowed_url(url): raise ValueError('ROSTER_SOURCE_URL_REFUSED')
        now = int(self.clock())
        prior = self.sources.get(url)
        if prior and 0 <= now-prior['observed_at_utc'] < TTL:
            return prior
        if now < self.cooldowns.get(url, 0):
            self.last_source_failure=self.failure_codes.get(url)
            raise ValueError('ROSTER_SOURCE_COOLDOWN')
        r = self.getter(url, deadline=deadline)
        if r.get('status') != 'RECEIVED':
            self.cooldowns[url] = now + min(3600, max(30, r.get('retry_after', 300)))
            status=r.get('http_status')
            self.last_source_failure=dict(url=url,http_status=status if type(status) is int and 100<=status<=599 else None,
                                          error=r['error'] if isinstance(r.get('error'), str) else None)
            self.failure_codes[url]=deepcopy(self.last_source_failure)
            raise ValueError('ROSTER_SOURCE_UNAVAILABLE')
        now = int(self.clock()); body = r['body']
        if (r['url'] != url or type(body) is not bytes or len(body) > MAX_BYTES or
                hashlib.sha256(body).hexdigest() != r['body_sha256'] or
                type(r['started_at_utc']) is not int or type(r['observed_at_utc']) is not int or
                not 0 < r['started_at_utc'] <= r['observed_at_utc'] <= now or now-r['observed_at_utc'] > TTL):
            raise ValueError('ROSTER_SOURCE_PIN_OR_CLOCK')
        # Content-addressed JSON envelope stores exact bytes via hex, never overwrite.
        pin = digest({k: v for k, v in r.items() if k != 'body'})
        publish_json(self.directory/('source-'+pin+'.json'), {**{k: v for k, v in r.items() if k != 'body'}, 'body_hex': body.hex()})
        while self.sources and (len(self.sources) >= 16 or sum(len(x['body']) for x in self.sources.values())+len(body) > MAX_BYTES):
            self.sources.pop(next(iter(self.sources)))
        if len(body) <= MAX_BYTES: self.sources[url] = r
        return r

    def _direct_report(self, deadline):
        """The newest fresh official CDN PDF by its published file name, or None; failures restore the
        index failure so every existing 403 outcome and code stays as it was."""
        index_failure = deepcopy(self.last_source_failure)
        now = int(self.clock())
        for url in direct_report_urls(now):
            from hybrid_engine.official_report_link import MAX_AGE
            from hybrid_engine.nba_injury_source import official_nba_injury_report_reference
            try:
                if now - official_nba_injury_report_reference(url, retrieved_at_utc=now, prediction_utc=now)[
                        'report_timestamp_utc'] > MAX_AGE:
                    continue
                received = self._get(url, deadline)
            except (ValueError, OSError):
                continue
            if received['body'].startswith(b'%PDF-'):
                return url
        self.last_source_failure = index_failure
        return None

    def review(self, context):
        now = int(self.clock()); key = digest(context)
        base = dict(format='CURRENT_NBA_ROSTER_REVIEW_V1', fixture_id=context['fixture_id'],
            season=context['season'], provider_fixture_ids=list(context['provider_fixture_ids']),
            model_digest=context.get('model_digest'),
            original_snapshot_sha256=context['original_snapshot_sha256'], prediction_utc=context['prediction_generated_at_utc'],
            fixture_start_utc=context['fixture_start_utc'], observed_at_utc=now,
            record_class='SOURCE_ACCESS_PROBE_NOT_FORECAST_LINKED' if context.get('source_probe') is True else 'CURRENT_OBSERVATION_NOT_FORECAST_INPUT', forecast_changed=False,
            model_adjustment_applied=False, lineup_verified=False, confidence_index=None,
            actual_telegram_delivery_verified=False, records=[], sources=[], warnings=[])
        if now >= context['fixture_start_utc']:
            return dict(base, status='POST_TIPOFF_NO_CURRENT_BACKFILL')
        cached = self.cache.get(key)
        if cached and 0 <= now-cached['observed_at_utc'] < TTL and now < cached['valid_until_utc']:
            return deepcopy(cached)
        if not self.lock.acquire(blocking=False): return dict(base, status='REVIEW_BUSY')
        deadline = time.monotonic()+18
        try:
            fid = context['provider_fixture_ids'][0]
            stage='ESPN_FIXTURE_FETCH'
            try:
                r = self._get(PREFIX+'summary?event='+fid, deadline)
            except (ValueError,OSError) as exc:
                failure=self.last_source_failure or {}
                self._remember_listing(fid, status='UNAVAILABLE', http_status=failure.get('http_status'),
                                       error=failure.get('error') or str(exc)[:60])
                # Only transport/cooldown failure triggers the alternate source.
                # A returned but mismatched fixture/team/clock is a hard conflict.
                if isinstance(exc,ValueError) and str(exc) not in (
                        'ROSTER_SOURCE_UNAVAILABLE','ROSTER_SOURCE_COOLDOWN'):
                    raise
                teams=teams_from_verified_context(context)
                base['espn_summary_status']='ESPN_UNAVAILABLE_CONTEXT_BOUND_FALLBACK'
                base['espn_summary_error']=official_error_code(exc)
                base['warnings'].append('ESPN_SUMMARY_UNAVAILABLE_OFFICIAL_REPORT_FALLBACK')
            else:
                self._remember_listing(fid, status='INVALID')        # replaced below once the fixture is bound
                document = json.loads(r['body']); teams = bind_summary(document, context, int(self.clock()))
                rows, rejected, cross_team_rejected = espn_rows_detailed(document, teams, int(self.clock()))
                self._remember_listing(fid, status='READ', rows=len(rows), rejected=rejected,
                                       not_sealed=sum(x['status'] in NOT_SEALED_STATUSES for x in rows))
                base['records'] = rows; base['rejected_rows'] = rejected + cross_team_rejected
                base['cross_team_rejected_count'] = cross_team_rejected
                base['sources'].append({k: v for k, v in r.items() if k != 'body'})
                base['espn_summary_status']='VERIFIED_EXACT_FIXTURE'
            stage='INDEX_FETCH'
            title_verified=False; pdf_fetched=False; parsed_rows=0
            try:
                explicit=None
                try:
                    index = self._get(season_index(context['season']), deadline)
                except ValueError:
                    # First fallback is the NBA's own public injury-report page.
                    # It links the timestamped official CDN PDFs directly. This is
                    # the same publisher/source identity, not a new injury provider.
                    original_index_failure=deepcopy(self.last_source_failure)
                    if not original_index_failure or original_index_failure.get('http_status') not in INDEX_FALLBACK_STATUSES:
                        raise
                    index_status=original_index_failure['http_status']
                    direct=None;nba_com_failed=False
                    try:
                        index = self._get(NBA_COM_INJURY_URL, deadline)
                    except ValueError:
                        # Both official index surfaces return HTTP 403: first the direct official
                        # CDN file (same publisher), then the existing opt-in explicit-link fallback.
                        if not self.last_source_failure or self.last_source_failure.get('http_status')!=403:
                            raise
                        nba_com_failed=True
                        direct=self._direct_report(deadline)
                    if direct is not None:
                        from hybrid_engine.official_report_link import reference
                        ref=reference(direct,int(self.clock()))
                        base.update(official_discovery_mode='DIRECT_OFFICIAL_CDN_SLOT',latest_report_verified=False,
                            index_failure=dict(stage='INDEX_FETCH',http_status=index_status,fallback='DIRECT_OFFICIAL_CDN_SLOT'))
                        base['warnings'].append('INDEX_403_DIRECT_SLOT_NOT_ASSERTED_LATEST')
                    elif nba_com_failed:
                        if self.report_archive is None or not self.report_archive.is_dir():
                            base['index_failure']=dict(stage='INDEX_FETCH',http_status=403,
                                fallback='OFFICIAL_SEASON_INDEX_AND_NBA_COM_INDEX_HTTP_403')
                            raise
                        from hybrid_engine.official_report_link import select_link,reference,MAX_AGE
                        selected=select_link(self.report_archive,context['season'],int(self.clock()))
                        if selected is None:
                            base['index_failure']=dict(stage='INDEX_FETCH',http_status=403,
                                fallback='NO_FRESH_HASH_PINNED_EXPLICIT_OFFICIAL_PDF')
                            raise
                        explicit,entry_pin=selected
                        ref=reference(explicit['url'],int(self.clock()))
                        base.update(official_discovery_mode='EXPLICIT_OFFICIAL_CDN_LINK',latest_report_verified=False,
                            explicit_report_entry_sha256=entry_pin,
                            explicit_report_expires_at_utc=ref['report_timestamp_utc']+MAX_AGE,
                            index_failure=dict(stage='INDEX_FETCH',http_status=403,
                                fallback='OFFICIAL_SEASON_INDEX_AND_NBA_COM_INDEX_HTTP_403'))
                        base['warnings'].append('INDEX_403_EXPLICIT_LINK_NOT_ASSERTED_LATEST')
                    else:
                        base['sources'].append({k: v for k, v in index.items() if k != 'body'})
                        stage='INDEX_DISCOVERY'
                        ref=latest_report(index['body'],int(self.clock()),context['season'],
                                          context['fixture_start_utc'])
                        base.update(official_discovery_mode='NBA_COM_OFFICIAL_INDEX_FALLBACK',
                            latest_report_verified=ref is not None,
                            index_failure=dict(stage='INDEX_FETCH',http_status=index_status,
                                fallback='NBA_COM_OFFICIAL_INDEX'))
                        if ref is None:
                            base['warnings'].append('NBA_COM_INDEX_NO_FRESH_FIXTURE_DATE_PDF')
                            # The page answered but listed no fresh fixture-day file: the direct
                            # official file name is tried; never claimed as the latest report.
                            slot=self._direct_report(deadline)
                            if slot is not None:
                                from hybrid_engine.official_report_link import reference
                                ref=reference(slot,int(self.clock()))
                                base.update(official_discovery_mode='DIRECT_OFFICIAL_CDN_SLOT',latest_report_verified=False)
                                base['warnings'].append('NBA_COM_INDEX_EMPTY_DIRECT_SLOT_NOT_ASSERTED_LATEST')
                else:
                    base['sources'].append({k: v for k, v in index.items() if k != 'body'})
                    stage='INDEX_DISCOVERY'
                    ref = latest_report(index['body'], int(self.clock()), context['season'],
                                        context['fixture_start_utc'])
                    base.update(official_discovery_mode='LIVE_OFFICIAL_INDEX',latest_report_verified=ref is not None)
                base['official_report'] = ref
                base.update(official_stage=stage,official_code='NO_RECENT_PUBLISHED_REPORT')
                if ref:
                    stage='PDF_FETCH'
                    pdf = self._get(ref['source_url'], deadline)
                    if explicit and pdf['body_sha256']!=explicit['pdf_sha256']:
                        raise ValueError('EXPLICIT_REPORT_BODY_CHANGED')
                    base['sources'].append({k: v for k, v in pdf.items() if k != 'body'})
                    pdf_fetched=True
                    stage='PDF_ARCHIVE'
                    path = self.directory/('pdf-'+pdf['body_sha256']+'.pdf')
                    if not pdf['body'].startswith(b'%PDF-'): raise ValueError('INVALID_OFFICIAL_PDF')
                    try:
                        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
                    except FileExistsError:
                        if path.is_symlink() or hashlib.sha256(path.read_bytes()).hexdigest() != pdf['body_sha256']:
                            raise ValueError('ROSTER_PDF_ARCHIVE_CONFLICT')
                    else:
                        with os.fdopen(fd, 'wb') as stream: stream.write(pdf['body']); stream.flush(); os.fsync(stream.fileno())
                    stage='PDF_EXTRACTION'
                    extraction = self.extractor(path, deadline=deadline)
                    parsed_rows=len(extraction.get('rows',[])) if isinstance(extraction.get('rows'),list) else 0
                    if explicit or extraction.get('report_titles'):
                        from hybrid_engine.official_report_link import assert_report_title,reference
                        if explicit: reference(ref['source_url'],int(self.clock()))
                        assert_report_title(extraction,ref)
                        title_verified=True
                        base['official_pdf_title_verified']=True
                        if self.player_model_input_enabled:
                            base['official_pdf_clock_verified']=True
                    base['official_extraction_status'] = extraction['status']
                    base.update(official_stage=stage,official_code=extraction['status'],
                        official_parsed_rows=len(extraction.get('rows',[])),
                        official_parser_rejected_count=extraction.get('rejected_count'),
                        official_parser_version=extraction.get('parser_version'),
                        official_note_scope='ROW_FRAGMENTS_NOT_FULL_MEDICAL_REASONS' if
                            any(row.get('reason_fragment') for row in extraction.get('rows',[])) else 'SOURCE_TABLE_CELLS')
                    if extraction.get('rows'):
                        if (extraction.get('source_pdf_sha256') != pdf['body_sha256'] or
                                extraction.get('rows_sha256') != digest(extraction['rows']) or
                                len(extraction['rows']) > 500):
                            raise ValueError('ROSTER_EXTRACTION_PIN')
                        directories = {}
                        stage='PLAYER_IDENTITIES'
                        for team in teams.values():
                            try:
                                dr = self._get(PREFIX+'teams/'+team['id']+'/roster?season='+context['season'][-4:], deadline)
                                directories[team['id']] = roster_ids(json.loads(dr['body']), team, context['season'])
                                base['sources'].append({k: v for k, v in dr.items() if k != 'body'})
                            except (ValueError, KeyError, TypeError, OSError):
                                base['warnings'].append('PLAYER_DIRECTORY_UNVERIFIED')
                        stage='FIXTURE_ROWS'
                        official, rejected = nba_rows(extraction, teams, directories, context, ref['report_timestamp_utc'])
                        base['records'].extend(official); base['rejected_rows'] += rejected
                        base.update(official_stage=stage,official_fixture_rows=len(official),
                            official_code='SOURCE_ROWS_MATCHED_NOT_MEDICALLY_VERIFIED' if official else 'NO_MATCHING_OFFICIAL_ROWS')
                    if title_verified and not self.player_model_input_enabled:
                        # The sealed roster diagnostics copy official_code, so the gate is visible
                        # there; the code it replaces is kept in this review record.
                        candidates=gate_candidates(base['records'])
                        base['official_code_before_gate']=base['official_code']
                        base['official_code']=GATE_CLOSED_CANDIDATE_CODE if candidates else GATE_CLOSED_CODE
                        base['gate_possible_candidates']=candidates
            except (ValueError, KeyError, TypeError, OSError, subprocess.TimeoutExpired) as exc:
                base.update(official_stage=stage,official_code=official_error_code(exc))
                if stage in ('INDEX_FETCH','PDF_FETCH') and self.last_source_failure:
                    base['official_http_status']=self.last_source_failure['http_status']
                    if stage=='INDEX_FETCH' and self.last_source_failure['http_status'] in (401,403):
                        status=self.last_source_failure['http_status']
                        base['official_code']=(
                            'ROSTER_INDEX_HTTP_401_AUTHENTICATION_FAILED' if status==401 else
                            'ROSTER_INDEX_HTTP_403_ACCESS_DENIED')
                        base.setdefault('index_failure',dict(
                            stage='INDEX_FETCH',http_status=status,
                            fallback=('NOT_ATTEMPTED_NON_403' if status==401 else
                                      'NO_VERIFIED_FALLBACK_USED')))
                base['warnings'].append('OFFICIAL_REPORT_UNAVAILABLE_OR_UNVERIFIED')
            # Three separate counts and one status keep a closed gate apart from an invalid source.
            base.update(
                player_model_gate=('OPEN_TEST_ONLY' if self.player_model_input_enabled else
                                   'CLOSED_BY_CODE' if title_verified else
                                   'PDF_UNVERIFIED' if pdf_fetched else
                                   'PDF_HTTP_ERROR' if base.get('official_http_status') is not None else
                                   'PDF_NOT_REACHED'),
                official_rows_parsed=parsed_rows,
                official_rows_title_verified=parsed_rows if title_verified else 0,
                official_rows_withheld_by_gate=(parsed_rows if title_verified and
                                                not self.player_model_input_enabled else 0))
            now = int(self.clock()); base['observed_at_utc'] = now
            base['valid_until_utc'] = min([context['fixture_start_utc'], now+TTL]+
                                         [s['observed_at_utc']+TTL for s in base['sources']])
            if base.get('explicit_report_expires_at_utc') is not None:
                base['valid_until_utc']=min(base['valid_until_utc'],base['explicit_report_expires_at_utc'])
            if now >= context['fixture_start_utc']:
                base.update(status='TIPOFF_DURING_REVIEW', records=[])
            else:
                base['status'] = 'CURRENT_SOURCE_OBSERVATIONS' if base['records'] else 'NO_SOURCE_STATUS_RECORDS'
                if now >= base['valid_until_utc']:
                    base['status'] = 'SOURCE_OBSERVATIONS_STALE'
            base['source_available_after_original_forecast'] = (None if base['prediction_utc'] is None else
                any(s['observed_at_utc'] > base['prediction_utc'] for s in base['sources']))
            wrapped = dict(payload=base, sha256=digest(base))
            publish_json(self.directory/('review-'+wrapped['sha256']+'.json'), wrapped)
            if len(self.cache) >= 32: self.cache.pop(next(iter(self.cache)))
            self.cache[key] = deepcopy(base)
            return base
        except (ValueError, KeyError, TypeError, OSError):
            return dict(base, status='SOURCE_OR_FIXTURE_REVIEW_FAILED', records=[])
        finally:
            self.lock.release()


def render_review(review):
    esc = html.escape
    lines = ['🏥 <b>GÜNCEL KADRO / SAKATLIK GÖZLEMİ</b>',
             'İlk tahminin girdisi değildir; skor ve eski kayıt değiştirilmedi.',
             'Kontrol: '+tsi(review['observed_at_utc'])]
    if review['status'] in ('POST_TIPOFF_NO_CURRENT_BACKFILL', 'TIPOFF_DURING_REVIEW'):
        lines.append('Maç başladı; güncel bilgiler geçmiş maç öncesi kadrosu olarak toplanmadı.')
    elif review['status'] in ('SOURCE_OR_FIXTURE_REVIEW_FAILED', 'REVIEW_BUSY'):
        lines.append('Kaynak/maç denetimi tamamlanamadı; bu, sakat veya cezalı oyuncu yok demek değildir.')
    elif review['status'] == 'SOURCE_OBSERVATIONS_STALE':
        lines.append('Kaynak gözlemi inceleme sırasında eskidi; güncel kadro onayı değildir.')
    rows = review['records']; groups = {}
    source_names=sorted({str(r.get('source')) for r in rows if r.get('source')})[:16]
    lines.append('Kaynak doğrulama: '+('MULTI_SOURCE' if len(source_names)>1 else
        'SINGLE_SOURCE_UNCONFIRMED' if source_names else 'VERİ YOK')+
        ' | '+str(len(source_names))+'/16 | '+(', '.join(source_names) if source_names else 'kaynak kaydı yok'))
    for row in rows:
        key = (row['team_id'], row.get('player_id') or player_key(row['player_name']))
        groups.setdefault(key, []).append(row)
    for entries in groups.values():
        statuses={r['status'] for r in entries}; independent={r.get('source') for r in entries if r.get('source')}
        if len(statuses) > 1:
            lines.append('⚠️ CONFLICT: Kaynak durumları uyuşmuyor; taraf seçilmedi.')
        elif len(independent)>=2:
            lines.append('Kaynak uzlaşması: CONSENSUS | '+str(len(independent))+' bağımsız kaynak.')
        else:
            lines.append('Kaynak durumu: SINGLE_SOURCE_UNCONFIRMED.')
        for row in entries:
            lines.extend(['', '<b>'+esc(row['team_name'])+' · '+esc(row['player_name'])+'</b>',
                esc(STATUS[row['status']])+' · '+('NBA resmî rapor metni' if row['source'] == 'NBA_OFFICIAL_PDF' else 'ESPN maç kaydı'),
                'Kaynak durum zamanı: '+tsi(row['status_updated_at_utc'])])
            if row['note']: lines.append('Kaynak notu: '+esc(row['note']))
            if review['observed_at_utc']-row['status_updated_at_utc']>24*3600:
                lines.append('Durum kaydının tarihi eski; bugünkü oynama durumunun onayı değildir.')
            if re.search(r'\bsuspend|\bsuspension', row['note'], re.I) or row['status'] == 'Suspended':
                lines.append('Kaynakta ceza bildirimi var; bağımsız uygunluk denetimi yapılmadı.')
            if row['identity_status'] == 'PLAYER_ID_NOT_VERIFIED':
                lines.append('Oyuncu kimliği bağımsız eşleşmedi; ham rapor satırı.')
            if row.get('source_clock_precision') == 'MERIDIEM_NOT_STATED':
                lines.append('NBA raporunda AM/PM yok; tarih/takım eşleştirmesi ESPN maç kaydına bağlı.')
    if not rows:
        lines.append('Gösterilebilir oyuncu durum kaydı yok. Boş liste, tam kadro veya ceza yokluğu kanıtı değildir.')
    ref = review.get('official_report')
    if ref:
        lines.extend(['', 'NBA rapor yayını: '+tsi(ref['report_timestamp_utc']), esc(ref['source_url'])])
        if review.get('official_extraction_status') == 'PDF_DEPENDENCY_MISSING':
            lines.append('NBA PDF ayrıştırıcısı kurulu değil; resmî rapor içeriği doğrulanmadı.')
        elif not any(r['source'] == 'NBA_OFFICIAL_PDF' for r in rows):
            lines.append('Bu maç için resmî rapor satırı eşleştirilemedi; rapor verilmiş sayılmadı.')
    if review.get('warnings'): lines.append('Bazı kaynaklar veya oyuncu kimlikleri doğrulanamadı.')
    if review.get('official_discovery_mode')=='EXPLICIT_OFFICIAL_CDN_LINK':
        lines.append('NBA dizini 403 verdi; açıkça eklenen taze resmî PDF bağlantısı kullanıldı. En güncel rapor olduğu doğrulanmadı.')
    if review.get('official_stage'):
        stages={'INDEX_FETCH':'NBA sayfasına erişim','INDEX_DISCOVERY':'Yayımlanmış rapor seçimi',
            'PDF_FETCH':'PDF indirme','PDF_ARCHIVE':'PDF bütünlüğü ve arşiv',
            'PDF_EXTRACTION':'PDF ayrıştırma','PLAYER_IDENTITIES':'Oyuncu kimliği',
            'FIXTURE_ROWS':'Rapordaki maç eşleştirmesi'}
        lines.append('Resmî kaynak aşaması: '+stages.get(review['official_stage'],'Kaynak denetimi'))
        lines.append('Tanı kodu: '+esc(review.get('official_code')))
        if review.get('official_http_status') is not None:
            lines.append('Kaynak HTTP yanıtı: '+str(review['official_http_status']))
        if review.get('official_note_scope')=='ROW_FRAGMENTS_NOT_FULL_MEDICAL_REASONS':
            lines.append('Resmî rapor notları satır parçaları olabilir; tıbbi neden veya oyuncu etkisi çıkarılmadı.')
    for source in review['sources']:
        lines.append(esc(source['url']))
        lines.append('Kaynak SHA: '+source['body_sha256'][:12]+' · Erişim: '+tsi(source['observed_at_utc']))
    lines.extend(['', 'Kayıtlar kaynak gözlemidir; bağımsız tıbbi/ceza uygunluğu doğrulaması değildir.',
        'İlk beş, dakika/rotasyon ve oyuncu etkisi doğrulanmadı; modele uygulanmadı.',
        'NOT_CALIBRATED · Güven endeksi yok'])
    return '\n'.join(lines)


def main():
    """Public access probe without inventing a forecast or old prediction time."""
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--fixture-id', required=True)
    parser.add_argument('--output-directory', required=True)
    parser.add_argument('--inspect',action='store_true',help='Read last archived source review; no network or writes')
    args = parser.parse_args()
    if re.fullmatch('[0-9]{1,15}', args.fixture_id) is None:
        parser.error('ESPN maç kimliği sayısal olmalıdır')
    if args.inspect:
        print(json.dumps(inspect_review(args.output_directory,args.fixture_id),sort_keys=True)); return
    service = CurrentRosterReview(args.output_directory)
    receipt = service._get(PREFIX+'summary?event='+args.fixture_id, time.monotonic()+10)
    document = json.loads(receipt['body']); header = document['header']; comp = header['competitions'][0]
    teams = {c['homeAway']: dict(provider_id=c['team']['id'], official_name=c['team']['displayName'])
             for c in comp['competitors']}
    year = header['season']['year']
    context = dict(league='NBA', season=f'{year-1}/{year}', fixture_id='ESPN:'+args.fixture_id,
        provider_fixture_ids=[args.fixture_id], fixture_start_utc=utc(comp['date']),
        prediction_generated_at_utc=None, model_digest=None, original_snapshot_sha256=None,
        source_probe=True, **teams)
    review = service.review(context)
    print(json.dumps(dict(status=review['status'], record_class=review['record_class'],
        records=len(review['records']), sources=len(review['sources']),
        official_extraction_status=review.get('official_extraction_status'),
        forecast_changed=False, actual_telegram_delivery_verified=False, sha256=digest(review))))


if __name__ == '__main__':
    main()