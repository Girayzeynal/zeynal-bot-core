"""Anonymous, read-only observations from the basketball bulletin on iddaa.com."""
import hashlib
import html
import json
import math
import re
import threading
import time
from urllib.robotparser import RobotFileParser

import requests

from core.league_identity import normalize_name
from core.team_identity import digest
from hybrid_engine.boxes import publish_json
from hybrid_engine.data import local_path
from telegram_delivery import tsi

HOST = 'https://sportsbookv2.iddaa.com'
EVENTS = HOST + '/sportsbook/events?st=2&type=0&version=0&live=true'
COMPETITIONS = HOST + '/sportsbook/competitions'
MARKETS = HOST + '/sportsbook/get_market_config'
AGENT = 'ZeynalMarketResearch/1.0'
LEAGUES = {'NBA': (138, 'ABD Amerika Basketbol Ligi'), 'EUROLEAGUE': (251000, 'Euroleague'),
           'EUROCUP': (666, 'Eurocup')}
TOTALS = {114: ('FULL_OT', 'Toplam Sayı Alt/Üst (Uzt. Dahil) {0}'),
          116: ('1H', '1. Yarı Toplam Sayı Alt/Üst {0}')}
# Native basketball labels and outcome schemas observed together.
# These scopes describe the bulletin. Settlement and publisher clocks need separate evidence.
MARKET_SCHEMAS = {
    (1, 2): ('Maç Sonucu (Uzt. Dahil)', 'FULL', 'WINNER', True),
    (2, 113): ('Handikaplı Maç Sonucu (Uzt. Dahil) {h}', 'FULL', 'HANDICAP', True),
    (2, 114): (TOTALS[114][1], 'FULL', 'TOTAL', True),
    (2, 115): ('Handikaplı 1. Yarı Sonucu {h}', '1H', 'HANDICAP', False),
    (2, 116): (TOTALS[116][1], '1H', 'TOTAL', False),
    (2, 619): ('Ev Sahibi Alt/Üst (Uzt. Dahil) {0}', 'FULL', 'HOME', True),
    (2, 620): ('Deplasman Alt/Üst (Uzt. Dahil) {0}', 'FULL', 'AWAY', True),
    (2, 621): ('1. Yarı Sonucu', '1H', 'WINNER', False),
    (2, 622): ('Maç Sonucu ve Alt/Üst (Uzt. Dahil) {0}', 'FULL', 'WINNER_TOTAL', True),
    (2, 746): ('Ev Sahibi 1. Yarı Altı/Üstü {0}', '1H', 'HOME', False),
    (2, 747): ('Deplasman 1. Yarı Altı/Üstü {0}', '1H', 'AWAY', False),
    (2, 739): ('1. Çeyrek Sonucu', '1Q', 'WINNER', False),
    (2, 749): ('1. Çeyrek Altı/Üstü {0}', '1Q', 'TOTAL', False),
    (2, 755): ('2. Çeyrek Sonucu', '2Q', 'WINNER', False),
    (2, 756): ('3. Çeyrek Sonucu', '3Q', 'WINNER', False),
    (2, 757): ('4. Çeyrek Sonucu', '4Q', 'WINNER', False),
    (2, 758): ('2. Çeyrek Altı/Üstü {0}', '2Q', 'TOTAL', False),
    (2, 759): ('3. Çeyrek Altı/Üstü {0}', '3Q', 'TOTAL', False),
    (2, 760): ('4. Çeyrek Altı/Üstü {0}', '4Q', 'TOTAL', False),
    (2, 776): ('{0}. Çeyrek Sonucu', None, 'WINNER', False),
}
# Public rules are references for the matching native offer, not price
# publication timestamps or settlement receipts for a particular fixture.
HELP_BASE = 'https://www.iddaa.com/yardim/basketbol/detay/'
MARKET_HELP = {
    (1,2): 'mac-sonucu-283',
    (2,113): 'handikapli-mac-sonucu-291',
    (2,114): 'toplam-sayi-a-u-284',
    (2,115): 'handikapli-ilk-yari-sonucu-285',
    (2,116): 'ilk-yari-toplam-sayi-a-u-290',
    (2,619): 'ev-sahibi-takim-alti-ustu-toplam-sayi-292',
    (2,620): 'deplasman-takim-alti-ustu-toplam-sayi-293',
    (2,621): 'ilk-yari-sonucu-286',
    (2,622): 'mac-sonucu-ve-a-u-295',
    (2,746): 'ev-sahibi-ilk-yari-alti-ustu-7463',
    (2,747): 'deplasman-ilk-yari-alti-ustu-7464',
    (2,776): '-0-ceyrek-sonucu-24602',
}
# Only explicit native city labels. Never use prefixes or an unordered team match.
# 'Oklahoma' was observed in the live bulletin on 25.12.2026 ("Minnesota – Oklahoma", same start
# as the fixture); it is used only for NBA fixtures, per side, with the exact start and the
# other team also matching (Oklahoma City Thunder is the only NBA team in Oklahoma).
NBA_CITIES = dict(pair.split('|') for pair in (
    'Atlanta|Atlanta Hawks', 'Boston|Boston Celtics', 'Brooklyn|Brooklyn Nets',
    'Charlotte|Charlotte Hornets', 'Chicago|Chicago Bulls', 'Cleveland|Cleveland Cavaliers',
    'Dallas|Dallas Mavericks', 'Denver|Denver Nuggets', 'Detroit|Detroit Pistons',
    'Golden State|Golden State Warriors', 'Houston|Houston Rockets', 'Indiana|Indiana Pacers',
    'LA Clippers|Los Angeles Clippers', 'LA Lakers|Los Angeles Lakers', 'Memphis|Memphis Grizzlies',
    'Miami|Miami Heat', 'Milwaukee|Milwaukee Bucks', 'Minnesota|Minnesota Timberwolves',
    'New Orleans|New Orleans Pelicans', 'New York|New York Knicks', 'Oklahoma City|Oklahoma City Thunder',
    'Oklahoma|Oklahoma City Thunder',
    'Orlando|Orlando Magic', 'Philadelphia|Philadelphia 76ers', 'Phoenix|Phoenix Suns',
    'Portland|Portland Trail Blazers', 'Sacramento|Sacramento Kings', 'San Antonio|San Antonio Spurs',
    'Toronto|Toronto Raptors', 'Utah|Utah Jazz', 'Washington|Washington Wizards'))


class SourceError(ValueError):
    def __init__(self, message, wait=60, *, http_status=None, failure_code=None):
        super().__init__(message)
        self.wait = wait
        self.http_status = http_status
        self.failure_code = failure_code


def read(url, deadline, *, robots=False):
    with requests.get(url, headers={'User-Agent': AGENT}, timeout=(2, 3),
                      allow_redirects=False, stream=True) as response:
        if robots and response.status_code in (404, 410):
            return b''
        if response.status_code != 200:
            from email.utils import parsedate_to_datetime
            raw = response.headers.get('Retry-After', '')
            try:
                wait = int(raw) if raw.isdigit() else int(parsedate_to_datetime(raw).timestamp() - time.time())
            except (ValueError, TypeError, OverflowError):
                wait = 300
            status = response.status_code
            code = ('IDDAA_HTTP_403_ACCESS_DENIED' if status == 403 else
                    'IDDAA_HTTP_429_RATE_LIMITED' if status == 429 else
                    'IDDAA_HTTP_401_AUTHENTICATION_FAILED' if status == 401 else
                    'IDDAA_HTTP_ERROR')
            raise SourceError('HTTP ' + str(status), max(60, wait),
                               http_status=status, failure_code=code)
        mime = response.headers.get('Content-Type', '').split(';')[0].lower().strip()
        if mime != ('text/plain' if robots else 'application/json'):
            raise SourceError('Beklenmeyen belge türü')
        body = bytearray()
        for block in response.iter_content(32768):
            body.extend(block)
            if len(body) > (65536 if robots else 2 * 1024 * 1024) or time.monotonic() >= deadline:
                raise SourceError('Kaynak okuma sınırı')
        return bytes(body)


def lines(event, config):
    found = {}
    for m in event.get('m') or []:
        if not isinstance(m, dict) or m.get('t') != 2 or m.get('st') not in TOTALS or m.get('s') != 1:
            continue
        kind, label = TOTALS[m['st']]
        spec = config.get('2_' + str(m['st']), {})
        if (spec.get('st'), spec.get('mt'), spec.get('mst')) != (2, 2, m['st']):
            continue
        if ' '.join(spec.get('n', '').split()) != label:
            continue
        try:
            if type(m.get('i')) is not int or m['i'] <= 0 or type(m.get('sov')) not in (str, int, float):
                continue
            point = float(m['sov'])
            outcomes = m['o']
            if not isinstance(outcomes, list) or len(outcomes) != 2 or not 0 < point < 1000:
                continue
            prices = {o['n']: o['odd'] for o in outcomes}
            if set(prices) != {'Alt', 'Üst'} or not all(type(v) in (float, int) and 1 < v <= 1001 for v in prices.values()):
                continue
        except (KeyError, ValueError, TypeError):
            continue
        key = (kind, point)
        value = dict(period=kind, line=point, native_market_id=m.get('i'), native_odd=prices)
        if key not in found:
            found[key] = value
        elif found[key] != value:
            found[key] = None
    return [v for v in found.values() if v is not None]


def raw_market_rows(event, config):
    """Discover active market labels from the native catalog without guessing contracts."""
    rows={}
    conflicts=set()
    markets = event.get('m')
    if not isinstance(markets,list):
        return []
    # The upstream JSON reader already caps the complete document at 2 MiB.
    for m in markets:
        if not isinstance(m,dict) or m.get('s')!=1 or type(m.get('i')) is not int or m['i']<=0:continue
        t,st=m.get('t'),m.get('st')
        if type(t) is not int or type(st) is not int:continue
        spec=config.get(f'{t}_{st}',{})
        if (not isinstance(spec,dict)
                or (spec.get('st'),spec.get('mt'),spec.get('mst'))!=(2,t,st)):
            continue
        label=spec.get('n')
        if not isinstance(label,str) or not 0<len(label.strip())<=160:continue
        raw=m.get('sov')
        if raw is not None and (type(raw) not in (str,int,float) or len(str(raw))>40):continue
        outcomes=m.get('o')
        if not isinstance(outcomes,list) or not 1<=len(outcomes)<=32:continue
        prices=[]
        for o in outcomes:
            if not isinstance(o,dict):continue
            name,price=o.get('n'),o.get('odd')
            if (isinstance(name,str) and 0<len(name.strip())<=100 and
                type(price) in (int,float) and math.isfinite(price) and 1<price<=1001):
                prices.append(dict(label=name,price=price))
        if not prices:continue
        row=dict(id=m['i'],type=t,subtype=st,label=label,line=None if raw is None else str(raw),
                 outcomes=prices,native_outcome_count=len(outcomes))
        key=m['i']
        if key in rows and rows[key]!=row:conflicts.add(key)
        else:rows[key]=row
    return [v for k,v in rows.items() if k not in conflicts]


def normalized_markets(rows, config):
    """Normalize witnessed schemas, keeping the draw and the native handicap line."""
    offers = []
    for row in rows:
        key = (row['type'],row['subtype'])
        schema = MARKET_SCHEMAS.get(key)
        if schema is None:
            continue
        label, period, market, ot = schema
        definition = config.get(f'{key[0]}_{key[1]}', {})
        if ((definition.get('st'),definition.get('mt'),definition.get('mst')) != (2,*key)
                or ' '.join(row['label'].split()) != label):
            continue
        native = row['line']
        line = None
        if period is None:
            if native not in ('1','2','3','4'):
                continue
            period = native+'Q'
        elif market != 'WINNER':
            try:
                line = float(native)
            except (ValueError,TypeError):
                continue
            if not math.isfinite(line) or abs(line) >= 1000 or (market != 'HANDICAP' and line <= 0):
                continue
        elif native is not None:
            continue
        if market in ('TOTAL','HOME','AWAY'):
            side_map = {'Alt':'under','Üst':'over'}
        elif market == 'WINNER_TOTAL':
            side_map = {'1 ve Alt':'home_under','1 ve Üst':'home_over','2 ve Alt':'away_under','2 ve Üst':'away_over'}
        elif market == 'WINNER' and period != 'FULL':
            side_map = {'1':'home','0':'draw','2':'away'}
        else:
            side_map = {'1':'home','2':'away'}
        prices = {o['label']:o['price'] for o in row['outcomes']}
        if (set(prices) != set(side_map) or len(row['outcomes']) != len(side_map)
                or row.get('native_outcome_count') != len(side_map)):
            continue
        offers.append(dict(native_market_id=row['id'],native_type=key[0],native_subtype=key[1],
            period=period,market=market,line=line,prices={side_map[k]:v for k,v in prices.items()},
            include_overtime=ot,handicap_orientation='UNVERIFIED' if market=='HANDICAP' else None,
            price_published_at_utc=None,settlement_status='UNVERIFIED',model_matched=False))
    return offers


def fixture_pages(record, *, mapped_ids=(), comparison=None):
    """Paginate one fixture without repeating the same observed price."""
    from hybrid_engine.elite_render import split_blocks,units
    event, = record['events']
    heading = ('🇹🇷 <b>İddaa · '+html.escape(record['league'])+'</b>\n'+
               html.escape(event['home'])+' – '+html.escape(event['away'])+' · '+tsi(event['start'])+'\n'+
               'Son okuma '+tsi(record['observed_at_utc'])+' · Fiyat yayın saati bilinmiyor.')
    known = {offer['native_market_id']:offer for offer in event.get('normalized_markets', [])}
    skipped = set(mapped_ids)
    blocks = []
    for row in event.get('raw_markets', []):
        native_id = row['id']
        if native_id in skipped:
            continue
        offer = known.get(native_id)
        status = 'Ödeme kapsamı teyitsiz'
        if offer is not None:
            if offer['include_overtime'] is True:
                status = 'Uzatma dahil'
            elif offer['include_overtime'] is False:
                status = 'Normal süre bölümü'
            help_path = MARKET_HELP.get((offer.get('native_type'),offer.get('native_subtype')))
            if not help_path and offer['period'].endswith('Q'):
                help_path = {'WINNER':'ceyrek-sonucu-7462','TOTAL':'-0-ceyrek-toplam-sayi-alti-ustu-1-24603'}.get(offer['market'])
            if help_path:
                status += f' · <a href="{HELP_BASE + help_path}">İddaa oyun kuralı</a>'
            if offer['market'] == 'HANDICAP':
                status += ' · Barem tarafı teyitsiz'
        label, = raw_market_text([row])
        if units(label)<=2450:
            blocks.append(label+f' · {status} · #{native_id}')
        else:
            title, = raw_market_text([dict(row,outcomes=[])])
            blocks.append(title+f'{status} · #{native_id}')
            outcomes = row['outcomes']
            for start in range(0,len(outcomes),2):
                prices = ' / '.join(o['label']+' '+format(o['price'],'g') for o in outcomes[start:start+2])
                blocks.append(html.escape(prices))
        if offer is not None and comparison is not None:
            reference = comparison(offer)
            if reference:
                blocks.append(reference)
    return [heading+'\n\n'+page for page in split_blocks(blocks,limit=2750)]


def raw_market_text(rows, *, mapped_ids=()):
    """Raw observed labels only; the publisher has not attested time or settlement."""
    mapped=set(mapped_ids)
    out=[]
    for row in rows:
        if row['id'] in mapped:continue
        label=row['label']
        if row['line'] is not None:
            placeholder = next((p for p in ('{0}','{h}') if p in label), None)
            label = label.replace(placeholder,row['line'],1) if placeholder else label+' · '+row['line']
        prices=' / '.join(o['label']+' '+format(o['price'],'g') for o in row['outcomes'])
        out.append(html.escape(label+' · '+prices))
    return out


# Explicit İddaa bulletin labels observed on 23 and 29 Dec 2026 (fixture diagnostics and the
# /eslesme coverage report) whose official EuroLeague catalog name differs. Each maps to an official catalog *name*, which must still
# resolve at run time to exactly one current club on the correct side of the
# fixture (verified catalog only). No prefix/suffix stripping, no fuzzy matching,
# no clock change; add a label only from observed bulletin evidence.
IDDAA_OFFICIAL_NAMES = {
    ('EUROCUP', 'Napoli Basket'): 'Napoli Basketball',
    ('EUROCUP', 'BC Siauliai'): 'Siauliai Basketball',
    ('EUROCUP', 'Rigas Zelli'): 'Riga Zelli',
    ('EUROCUP', 'Hapoel Jerusalem'): 'Hapoel Midtown Jerusalem',
    ('EUROCUP', 'Olimp Ljubljana'): 'Cedevita Olimpija Ljubljana',
    ('EUROCUP', 'Reyer Venezia'): 'Umana Reyer Venice',
    # Observed 29 Dec 2026 (/eslesme EUROCUP; iddaa.com program page). 'BC Roma Spqr' plays Bosna on
    # 30 Dec while Maxima Roma plays on 29 Dec; the catalog's only other Roma club is Roma Basketball (BCR).
    ('EUROCUP', 'Aquila Basket Trento'): 'Dolomiti Energia Trento',
    ('EUROCUP', 'Derthona Basket'): 'Baglietto Derthona Tortona',
    ('EUROCUP', 'Balkan Bot'): 'Balkan Botevgrad',
    ('EUROCUP', 'San Pablo Burgos'): 'Recoletas Salud San Pablo Burgos',
    ('EUROCUP', 'KK Bosna Royal Sarajevo'): 'BOSNA BH Telecom Sarajevo',
    ('EUROCUP', 'Neptunas K'): 'Neptunas Klaipeda',
    ('EUROCUP', 'BC Roma Spqr'): 'Roma Basketball',
    ('EUROLEAGUE', 'BC Dubai'): 'Dubai Basketball',
    ('EUROLEAGUE', 'Kızıl Yıldız'): 'Crvena Zvezda Meridianbet Belgrade',
    # Observed 29 Dec 2026 (/eslesme EUROLEAGUE).
    ('EUROLEAGUE', 'Asvel Villeurbanne'): 'LDLC ASVEL Villeurbanne',
    ('EUROLEAGUE', 'Bayern Münih'): 'FC Bayern Munich',
}
_IDDAA_OFFICIAL_KEYS = {(league, normalize_name(label)): official
                        for (league, label), official in IDDAA_OFFICIAL_NAMES.items()}


def matching(event, ctx):
    if event.get('d') != ctx['fixture_start_utc']:
        return False
    for native, side in [('hn', 'home'), ('an', 'away')]:
        name = event[native]
        official = ctx[side]['official_name']
        if normalize_name(name) == normalize_name(official):
            continue
        if ctx['league'] == 'NBA':
            from hybrid_engine.current_roster import team_key
            if team_key(NBA_CITIES.get(name, name)) == team_key(official):
                continue
        elif ctx.get('european_team_catalog') is not None:
            from hybrid_engine.europe_provider_identity import side_for
            from core.team_identity import IdentityRefusal
            try:
                if side_for(name,ctx)==side:continue
            except (ValueError,KeyError,TypeError,IdentityRefusal):pass
            mapped = _IDDAA_OFFICIAL_KEYS.get((ctx['league'], normalize_name(name)))
            if mapped is not None:
                try:
                    if side_for(mapped,ctx)==side:continue
                except (ValueError,KeyError,TypeError,IdentityRefusal):pass
        return False
    return True


def _exception_class(exc):
    """Bounded class name only; never the exception text."""
    return re.sub(r'[^A-Z0-9]', '', type(exc).__name__.upper())[:40] or 'UNKNOWN'


class Bulletin:
    @staticmethod
    def _miss_reason(league_events, matched, ctx):
        """Why a fixture-bound review found no single event; identity rules unchanged."""
        catalog = (ctx.get('current_team_identity') or {}).get('status') or 'NOT_REQUESTED'
        detail = dict(league_event_count=len(league_events), matched_event_count=len(matched),
                      team_catalog_status=str(catalog)[:80],
                      # Nearest public bulletin fixtures, for a human to compare names; never matched.
                      candidates=[dict(home=e['hn'][:80], away=e['an'][:80], delta_seconds=e['d']-ctx['fixture_start_utc'])
                                  for e in sorted(league_events, key=lambda e: abs(e['d']-ctx['fixture_start_utc']))[:3]])
        if len(matched) > 1:
            return 'IDDAA_FIXTURE_MATCH_AMBIGUOUS', detail
        if not league_events:
            return 'IDDAA_LEAGUE_HAS_NO_PREMATCH_EVENTS', detail
        deltas = []
        for e in league_events:
            try:
                if matching(dict(e, d=ctx['fixture_start_utc']), ctx):
                    deltas.append(e['d'] - ctx['fixture_start_utc'])
            except (ValueError, KeyError, TypeError):
                continue
        if deltas:
            detail['start_delta_seconds'] = sorted(deltas, key=abs)[:3]
            return 'IDDAA_TEAMS_FOUND_START_DIFFERS', detail
        if catalog == 'OFFICIAL_CURRENT_TEAM_CATALOG_VERIFIED':
            return 'IDDAA_TEAMS_NOT_FOUND_CATALOG_VERIFIED', detail
        if ctx.get('league') in ('EUROLEAGUE', 'EUROCUP'):
            return 'IDDAA_TEAMS_NOT_FOUND_CATALOG_UNAVAILABLE', detail
        return 'IDDAA_TEAMS_NOT_FOUND', detail

    def _quote_check(self, record, ctx):
        """Run the caller's own quote parser once so a parse failure keeps a typed reason.

        The caller (verified analysis) re-parses the returned record; when that parse
        raised anything but its two binding errors, only a generic source/schema
        state survived. Binding/clock errors are left to the caller unchanged.
        """
        from hybrid_engine.production_markets import iddaa_quotes
        target = {k: v for k, v in ctx.items() if k not in ('european_team_catalog', 'current_team_identity')}
        try:
            iddaa_quotes(record, ctx, target, int(self.clock()))
        except ValueError as exc:
            name = str(exc)
            if name in ('IDDAA_FIXTURE_BINDING', 'IDDAA_FIXTURE_OR_CLOCK'):
                return None
            return 'IDDAA_QUOTE_CHECK_' + (name if re.fullmatch(r'[A-Z][A-Z0-9_]{2,60}', name)
                                           else _exception_class(exc))
        except Exception as exc:
            return 'IDDAA_QUOTE_CHECK_' + _exception_class(exc)
        return None

    def __init__(self, root, *, getter=read, clock=time.time):
        self.root = local_path(root)
        self.getter = getter
        self.clock = clock
        self.cache = {}
        self.lock = threading.Lock()
        self.retry_at = 0
        self.last_failure = None

    def document(self, url, lifetime, deadline):
        now = int(self.clock())
        cached = self.cache.get(url)
        if cached and 0 <= now - cached[0] < lifetime:
            return cached
        if time.monotonic() >= deadline:
            raise SourceError('Kaynak zaman sınırı')
        robots_url = HOST + '/robots.txt'
        if url == robots_url:
            raw = self.getter(url, deadline, robots=True)
            policy = RobotFileParser()
            policy.parse(raw.decode('utf-8-sig').splitlines())
            if raw.strip() and not any(line.lower().lstrip().startswith(('user-agent:', 'sitemap:'))
                                       for line in raw.decode('utf-8-sig').splitlines()):
                raise SourceError('Robots kuralı okunamadı')
            value = policy
        else:
            _, policy, _ = self.document(robots_url, 3600, deadline)
            if not policy.can_fetch(AGENT, url):
                raise SourceError('Robots erişim kısıtı', 3600)
            raw = self.getter(url, deadline)
            obj = json.loads(raw)
            if not isinstance(obj, dict) or obj.get('isSuccess') is not True:
                raise SourceError('Kaynak yanıtı geçersiz')
            value = obj['data']
        entry = (int(self.clock()), value, hashlib.sha256(raw).hexdigest())
        self.cache[url] = entry
        return entry

    def _outcome(self, code, message, **detail):
        """Typed reason next to the unchanged user text; no native names or raw text."""
        self.last_failure = dict(dict(http_status=None, retry_after_seconds=None), code=code, **detail)
        return message

    def league_events(self, league):
        """Read-only list of a league's pre-match bulletin fixtures (no file writes).

        Same robots, cache, cooldown and lock rules as review(); used only by the
        on-request name coverage report. Returns (events, None) or ([], failure code).
        """
        self.last_failure = None
        now = int(self.clock())
        if league not in LEAGUES:
            return [], 'IDDAA_REQUEST_CONTEXT_INVALID'
        if self.retry_at > now or not self.lock.acquire(blocking=False):
            return [], 'IDDAA_COOLDOWN_OR_BUSY'
        try:
            deadline = time.monotonic() + 10
            _, competitions, _ = self.document(COMPETITIONS, 3600, deadline)
            _, board, _ = self.document(EVENTS, 60, deadline)
            code, title = LEAGUES[league]
            if [r.get('n') for r in competitions if r.get('i') == code and r.get('si') == '2'] != [title]:
                return [], 'IDDAA_LEAGUE_IDENTITY_CONFLICT'
            if board.get('isdiff') is not False or not isinstance(board['events'], list):
                raise SourceError('Tam bülten alınamadı')
            now = int(self.clock())
            events = [dict(home=e['hn'], away=e['an'], start=e['d']) for e in board['events']
                      if isinstance(e, dict) and e.get('ci') == code and e.get('sid') == 2 and e.get('s') == 0
                      and type(e.get('d')) is int and e['d'] > now and type(e.get('i')) is int
                      and all(isinstance(e.get(k), str) and 0 < len(e[k]) <= 100 for k in ('hn', 'an'))]
            return sorted(events, key=lambda e: (e['start'], e['home'], e['away'])), None
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            self.retry_at = int(self.clock()) + getattr(exc, 'wait', 60)
            if isinstance(exc, SourceError):
                return [], exc.failure_code or 'IDDAA_SOURCE_RESPONSE_INVALID'
            return [], 'IDDAA_SCHEMA_OR_TRANSPORT_ERROR_' + _exception_class(exc)
        except Exception as exc:
            self.retry_at = int(self.clock()) + 60
            return [], 'IDDAA_UNEXPECTED_' + _exception_class(exc)
        finally:
            self.lock.release()

    def review(self, league, ctx=None, *, first_only=False, return_observation=False):
        self.last_failure = None
        now = int(self.clock())
        if league not in LEAGUES or (ctx is not None and (
                ctx.get('league') != league or type(ctx.get('fixture_start_utc')) is not int
                or not ctx.get('fixture_id'))):
            return self._outcome('IDDAA_REQUEST_CONTEXT_INVALID', 'İddaa · Lig veya maç kimliği doğrulanamadı.')
        if ctx and now >= ctx['fixture_start_utc']:
            return self._outcome('IDDAA_PREMATCH_CUTOFF', 'İddaa · Maç başladı. Yeni bülten sorgusu yapılmadı.')
        if self.retry_at > now or not self.lock.acquire(blocking=False):
            return self._outcome('IDDAA_COOLDOWN_OR_BUSY', 'İddaa · Kaynak beklemede. Daha sonra tekrar deneyin.',
                                 retry_after_seconds=max(0, self.retry_at-now) or None)
        try:
            if ctx is not None and ctx.get('league') in ('EUROLEAGUE', 'EUROCUP') and ctx.get('european_team_catalog') is None:
                # Same official club catalog as the Odds API path (shared, cached); no fuzzy match.
                from hybrid_engine.europe_market_identity import with_official_catalog
                ctx = with_official_catalog(ctx, clock=self.clock)
            deadline = time.monotonic() + 10
            _, competitions, cp = self.document(COMPETITIONS, 3600, deadline)
            _, config, mp = self.document(MARKETS, 3600, deadline)
            # A fixture-bound observation is re-checked by iddaa_quotes with a strict
            # <60 s freshness rule; a 45 s cache keeps that check from racing the cache.
            stamp, board, bp = self.document(EVENTS, 45 if return_observation else 60, deadline)
            code, title = LEAGUES[league]
            if [r.get('n') for r in competitions if r.get('i') == code and r.get('si') == '2'] != [title]:
                return self._outcome('IDDAA_LEAGUE_IDENTITY_CONFLICT', 'İddaa · Lig kimliği bültende doğrulanamadı.')
            if board.get('isdiff') is not False or not isinstance(board['events'], list):
                raise SourceError('Tam bülten alınamadı')
            now = int(self.clock())
            league_events = [e for e in board['events'] if isinstance(e, dict) and e.get('ci') == code
                             and e.get('sid') == 2 and e.get('s') == 0 and type(e.get('d')) is int and e['d'] > now
                             and all(isinstance(e.get(k), str) and 0 < len(e[k]) <= 100 for k in ('hn','an'))
                             and type(e.get('i')) is int]
            events = [e for e in league_events if not ctx or matching(e, ctx)]
            if ctx and len(events) != 1:
                miss, detail = self._miss_reason(league_events, events, ctx)
                return self._outcome(miss, 'İddaa · Aynı lig, iki takım ve başlangıç saatiyle tekil maç eşleşmedi.', **detail)
            if len({e['i'] for e in events}) != len(events):
                raise SourceError('Çakışan maç kimliği')
            observed = []
            for e in sorted(events, key=lambda e: (e['d'], e['i'])):
                quotes = lines(e, config['m'])
                raw=raw_market_rows(e,config['m']) if ctx is not None and not first_only else []
                if quotes or raw:
                    event_record=dict(id=e['i'], home=e['hn'], away=e['an'], start=e['d'], quotes=quotes)
                    if raw:
                        event_record['raw_markets']=raw
                        event_record['normalized_markets']=normalized_markets(raw,config['m'])
                    observed.append(event_record)
            if not observed:
                return self._outcome('IDDAA_FIXTURE_HAS_NO_SUPPORTED_MARKET',
                                     'İddaa · '+league+' için eşleşmiş maç öncesi toplam baremi bulunamadı.')
            if int(self.clock()) >= min(e['start'] for e in observed):
                return self._outcome('IDDAA_PREMATCH_CUTOFF', 'İddaa · Bülten okunurken maç başladı. Bülteni yeniden açın.')
            # The optional first-line comparison index (hybrid_engine.iddaa_comparison) was
            # never shipped with this release; importing it unconditionally raised
            # ModuleNotFoundError on every matched fixture and dropped all İddaa quotes.
            # The index only serves the background first-half capture, not quotes.
            try:
                from hybrid_engine.iddaa_comparison import first_path, indexable, remember
            except ImportError:
                first_path = indexable = remember = None
            if first_only:
                if indexable is None:
                    return self._outcome('IDDAA_COMPARISON_INDEX_NOT_INSTALLED',
                                         'İddaa · İlk yarı karşılaştırma dizini bu sürümde yok.')
                if not any(indexable(e, now) and not first_path(self.root, league, e).exists()
                           for e in observed):
                    return 'İddaa · Kaydedilecek yeni ilk yarı baremi yok.'
            record = dict(platform='İddaa', league=league, url=EVENTS, observed_at_utc=stamp,
                          price_published_at_utc=None, opening_verified=False, events=observed,
                          fixture_id=ctx['fixture_id'] if ctx else None, source_sha256={'competitions': cp, 'market_definitions': mp, 'events': bp})
            self.root.mkdir(parents=True, exist_ok=True)
            pin = digest(record)
            target = self.root / ('bulletin-'+pin+'.json')
            if not target.exists() and sum(1 for _ in self.root.glob('bulletin-*.json')) >= 2048:
                return self._outcome('IDDAA_LOCAL_ARCHIVE_CAPACITY', 'İddaa · Gözlem arşivinin kapasitesi doldu.')
            publish_json(target, record)
            if remember is not None:
                remember(self.root, record, pin, int(self.clock()))
            out = ['🇹🇷 <b>İddaa · '+league+' basketbol bülteni</b>', 'Okuma '+tsi(stamp),
                   'İlk açılış ve fiyat yayın saati bilinmiyor.']
            shown = 0
            for event in observed[:8]:
                section = ['\n<b>'+html.escape(event['home'])+' – '+html.escape(event['away'])+'</b> · '+tsi(event['start'])]
                for quote in event['quotes'][:4]:
                    point = quote['line']
                    label = 'Maç toplamı (uzatma dahil)' if quote['period'] == 'FULL_OT' else 'İlk yarı toplamı'
                    section.append(label+' · '+format(point, 'g').replace('.',','))
                    mean = ctx.get('first_half_total') if ctx and quote['period'] == '1H' else None
                    if type(mean) in (int, float) and math.isfinite(mean) and mean > 0:
                        gap = mean - point
                        relation = ('baremle aynı' if gap == 0 else
                                    f"baremin {abs(gap):.1f} sayı {'üstünde' if gap > 0 else 'altında'}")
                        section.append(f'İlk kayıtlı model · İlk yarı {mean:.1f} · {relation}'.replace('.', ','))
                extra=raw_market_text(event.get('raw_markets',[]),mapped_ids=[q['native_market_id'] for q in event['quotes']])
                if extra:
                    section.append('Diğer kaynak baremleri · ham gözlem, model/ödeme kapsamı henüz eşlenmedi:')
                    for i,line in enumerate(extra):
                        if len('\n'.join(out+section+[line]).encode('utf-16-le'))//2>3400:
                            section.append(f'Gösterilen ek barem {i}/{len(extra)}; tamamı yapılandırılmış gözlemde korunur.')
                            break
                        section.append(line)
                if len('\n'.join(out + section).encode('utf-16-le')) // 2 > 3650:
                    break
                out.extend(section)
                shown += 1
            if shown < len(observed):
                out.append(f'Gösterilen maç {shown}/{len(observed)}')
            if int(self.clock()) >= min(e['start'] for e in observed):
                return self._outcome('IDDAA_PREMATCH_CUTOFF', 'İddaa · Bülten okunurken maç başladı. Bülteni yeniden açın.')
            if return_observation:
                failure = self._quote_check(record, ctx) if ctx is not None else None
                if failure:
                    return self._outcome(failure, 'İddaa · Kaynak doğrulanamadı.')
                return record
            return '\n'.join(out)
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            self.retry_at = int(self.clock()) + getattr(exc, 'wait', 60)
            if isinstance(exc, SourceError):
                self.last_failure = dict(
                    code=exc.failure_code or 'IDDAA_SOURCE_RESPONSE_INVALID',
                    http_status=exc.http_status, retry_after_seconds=exc.wait)
            else:
                self.last_failure = dict(code='IDDAA_SCHEMA_OR_TRANSPORT_ERROR_'+_exception_class(exc),
                                         http_status=None, retry_after_seconds=60)
            return 'İddaa · '+(str(exc) if isinstance(exc, SourceError) else 'Kaynak doğrulanamadı.')
        except Exception as exc:
            # Previously escaped to the caller and surfaced only as a generic
            # source/schema failure. Same outcome (no quotes), typed class name.
            self.retry_at = int(self.clock()) + 60
            self.last_failure = dict(code='IDDAA_UNEXPECTED_'+_exception_class(exc),
                                     http_status=None, retry_after_seconds=60)
            return 'İddaa · Kaynak doğrulanamadı.'
        finally:
            self.lock.release()


async def collect_bulletins(bulletin):
    import asyncio
    from hybrid_engine.isolated_execution import optional_source_thread
    # Give the initial fixture and model checks a head start on UserLAnd.
    await asyncio.sleep(60)
    while True:
        for league in LEAGUES:
            await optional_source_thread(bulletin.review, league, first_only=True)
        await asyncio.sleep(1800)
