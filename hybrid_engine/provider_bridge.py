"""Isolated current-provider evidence, explicitly separate from frozen forecasts.

No refit, probability calibration, player adjustment, settlement-rule invention
or forecast write is performed. A current source never becomes historical PIT
evidence merely because the requested forecast is old.
"""
from datetime import datetime, timezone
import html
import json
import math
import re
import threading
import time
from urllib.parse import parse_qs,urlsplit

from core.league_identity import normalize_name
from core.team_identity import digest
from hybrid_engine.assessment_selection import UNBOUND
from hybrid_engine.boxes import publish_json
from hybrid_engine.data import local_path
from hybrid_engine.market_observations import VERSION, fixture_identity, quote_rows, validate
from hybrid_engine.provider_access import ProviderAccess

SPORTS = {'NBA': 'basketball_nba', 'EUROLEAGUE': 'basketball_euroleague', 'EUROCUP': 'basketball_eurocup'}
# Requests beyond the three featured markets require explicit local opt-in.
CORE_MARKETS = ('h2h', 'spreads', 'totals')
# Standard slate coverage is bounded; the full alternate catalogue remains explicit opt-in.
STANDARD_MARKETS = (*CORE_MARKETS, 'team_totals', 'totals_h1', 'totals_h2',
                    'totals_q1', 'totals_q2', 'totals_q3', 'totals_q4')
LEGACY_EXTRA_MARKETS = ('alternate_spreads', 'alternate_totals', 'team_totals',
                 'totals_h1', 'totals_h2', 'totals_q1', 'totals_q2', 'totals_q3', 'totals_q4')
# Documented native keys, not an assertion of league/book coverage.
PARTS=('h1','h2','q1','q2','q3','q4')
EXTRA_MARKETS=(*LEGACY_EXTRA_MARKETS,'alternate_team_totals',
    *(kind+'_'+part for kind in ('spreads','h2h','team_totals','alternate_totals',
                                 'alternate_spreads','alternate_team_totals') for part in PARTS))
ALLOWED_REGIONS={'us','us2','eu','uk','au'}

def odds_regions(value):
    regions=tuple(value.split(','))
    if not 1<=len(regions)<=2 or len(set(regions))!=len(regions) or not set(regions)<=ALLOWED_REGIONS:
        raise ValueError('ODDS_REGIONS_EXPLICIT_ONE_OR_TWO_SUPPORTED')
    return regions

def requested_market_keys(receipt):
    values=parse_qs(urlsplit(receipt.get('source_url','')).query).get('markets',[])
    return set(values[0].split(',')) if len(values)==1 else set()
ALIASES = {'losangelesclippers': 'laclippers'}
# Keep core receipts' historic parser behavior. Expanded native requests
# can retain more distinct scopes, within a fixed report/storage budget.
CORE_OBSERVATION_LIMIT=12
EXPANDED_OBSERVATION_LIMIT=32
EXPANDED_QUOTE_LIMIT=128

def expanded_request(receipt):
    return bool(requested_market_keys(receipt) & set(EXTRA_MARKETS))

def bounded_expanded_observations(rows):
    # Retain the exact previous first 12 for receipt replay compatibility.
    # Then cover previously unseen period/team market scopes before repeats.
    kept=list(rows[:CORE_OBSERVATION_LIMIT])
    remaining=list(rows[CORE_OBSERVATION_LIMIT:])
    def scopes(row):
        return {(q['period'],q['market']) for q in row['payload']['quotes']}
    seen=set().union(*(scopes(r) for r in kept))
    count=sum(len(r['payload']['quotes']) for r in kept)
    while remaining and len(kept)<EXPANDED_OBSERVATION_LIMIT:
        eligible=[(i,r) for i,r in enumerate(remaining)
                  if count+len(r['payload']['quotes'])<=EXPANDED_QUOTE_LIMIT]
        if not eligible:break
        i,r=max(eligible,key=lambda p:(len(scopes(p[1])-seen),-p[0]))
        kept.append(remaining.pop(i));seen.update(scopes(r))
        count+=len(r['payload']['quotes'])
    return kept


def native_market_coverage(document,requested,observations):
    """Distinct requested, returned and admitted scopes; no inferred prices."""
    books=document.get('bookmakers',[])
    if not isinstance(books,list):books=[]
    returned={m['key'] for b in books if isinstance(b,dict)
              for m in (b['markets'] if isinstance(b.get('markets'),list) else [])
              if isinstance(m,dict) and isinstance(m.get('key'),str)}
    scopes={}
    for o in observations:
        for q in o['payload']['quotes']:
            key=q['period']+'/'+q['market']
            scopes[key]=scopes.get(key,0)+1
    return dict(requested=list(requested),returned=sorted(returned),
                not_returned=sorted(set(requested)-returned),
                admitted_quote_counts=scopes,
                player_props_requested=False,coverage_is_not_guaranteed=True)


class EvidenceCapacityError(ValueError):
    pass


def name(value):
    key = normalize_name(value)
    return ALIASES.get(key, key)


def utc(value):
    if not isinstance(value, str):
        raise ValueError('EXPLICIT_PROVIDER_UTC_REQUIRED')
    dt = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if dt.tzinfo is None:
        raise ValueError('EXPLICIT_PROVIDER_UTC_REQUIRED')
    return int(dt.timestamp())


def team_side(value,snapshot):
    if snapshot.get('league') in ('EUROLEAGUE','EUROCUP') and snapshot.get('european_team_catalog') is not None:
        from hybrid_engine.europe_provider_identity import side_for
        return side_for(value,snapshot)
    sides=[side for side in ('home','away') if name(value)==name(snapshot[side]['official_name'])]
    return sides[0] if len(sides)==1 else None


def matches(event, snapshot, *, basketball=False):
    try:
        if basketball:
            h, a = event['teams']['home']['name'], event['teams']['away']['name']
            start = utc(event['date'])
        else:
            h, a = event['home_team'], event['away_team']
            start = utc(event['commence_time'])
        return (team_side(h,snapshot)=='home' and
                team_side(a,snapshot)=='away' and
                start == snapshot['fixture_start_utc'])
    except (KeyError, ValueError, TypeError):
        return False


def fixture_for(snapshot):
    from hybrid_engine.decision_audit import trace_for
    trace = trace_for(snapshot)
    return fixture_identity({k: trace[k] for k in
                             ('league', 'season', 'fixture_id', 'home_team_id', 'away_team_id', 'tipoff_utc')})


def native_objects(values,*,limit):
    """Isolate malformed/ambiguous siblings; never pick one conflicting price."""
    if not isinstance(values,list):raise ValueError('NATIVE_PRICE_COLLECTION_SCHEMA')
    unique={};conflicts=set();rejected=0
    for item in values[:limit]:
        if not isinstance(item,dict) or not isinstance(item.get('key'),str) or not item['key']:
            rejected+=1;continue
        key=item['key']
        if key in unique:
            rejected+=1
            if unique[key]!=item:conflicts.add(key)
        else:unique[key]=item
    return [v for k,v in unique.items() if k not in conflicts],rejected


def odds_observations(receipt, snapshot, *, discovery=None):
    """Match exact teams+tipoff; keep actual books, alternative lines and periods."""
    if digest(receipt['document']) != receipt['document_sha256']:
        raise ValueError('PROVIDER_DOCUMENT_PIN')
    event = receipt['document']
    binding=None
    if discovery is not None:
        from hybrid_engine.provider_identity import verify_detail
        binding=verify_detail(discovery,receipt,snapshot)
    elif not matches(event, snapshot) or event.get('sport_key') != SPORTS.get(snapshot['league']):
        raise ValueError('ODDS_EVENT_IDENTITY_CONFLICT')
    fixture = fixture_for(snapshot)
    receipt_pin = digest(receipt)
    result = []
    rejected = 0
    expanded=expanded_request(receipt)
    requested=requested_market_keys(receipt)
    full_scope=bool(requested-set(CORE_MARKETS)-set(LEGACY_EXTRA_MARKETS))
    books,bad=native_objects(event.get('bookmakers',[]),limit=6);rejected+=bad
    for book in books:
        if not isinstance(book.get('key'), str) or not isinstance(book.get('title'), str):
            rejected += 1
            continue
        try:markets,bad=native_objects(book.get('markets',[]),limit=64 if full_scope else 32)
        except ValueError:rejected+=1;continue
        rejected+=bad
        for market in markets:
            try:
                updated = utc(market.get('last_update') or book.get('last_update'))
                if not 0 <= receipt['observed_at_utc']-updated <= 300:
                    raise ValueError('STALE_OR_FUTURE_NATIVE_ODDS')
                key = market['key']
                period = 'FULL'
                # Decode newly requested alternate period keys, without changing
                # historical receipt replay for previously unrequested keys.
                if key.startswith('alternate_') and key in requested:
                    key=key.removeprefix('alternate_')
                match = re.fullmatch(r'(totals|spreads|h2h|team_totals)_(q[1-4]|h[12])', key)
                if match:
                    key, part = match.groups()
                    period = part[1]+part[0].upper()
                key = key.removeprefix('alternate_')
                if key not in ('totals', 'spreads', 'h2h', 'team_totals'):
                    continue
                grouped = {}
                outcomes=market.get('outcomes',[])
                if not isinstance(outcomes,list):raise ValueError('NATIVE_OUTCOME_COLLECTION_SCHEMA')
                for outcome in outcomes[:128]:
                    price = outcome['price']
                    if type(price) not in (int, float) or not math.isfinite(price) or not 1 < price <= 1001:
                        raise ValueError('DECIMAL_PRICE_REQUIRED')
                    if key in ('totals', 'team_totals'):
                        side = {'Under': 'under', 'Over': 'over'}[outcome['name']]
                        kind = 'TOTAL'
                        if key == 'team_totals':
                            target = team_side(outcome['description'],snapshot)
                            if target == 'home':
                                kind = 'HOME'
                            elif target == 'away':
                                kind = 'AWAY'
                            else:
                                raise ValueError('TEAM_TOTAL_IDENTITY')
                        line = outcome['point']
                    else:
                        target = team_side(outcome['name'],snapshot)
                        if target == 'home':
                            side = 'over'
                        elif target == 'away':
                            side = 'under'
                        else:
                            raise ValueError('WINNER_OR_SPREAD_TEAM_IDENTITY')
                        kind = 'WINNER' if key == 'h2h' else 'HOME_HANDICAP'
                        point = 0 if key == 'h2h' else outcome['point']
                        if type(point) not in (int, float) or not math.isfinite(point):
                            raise ValueError('LINE_REQUIRED')
                        line = point if side == 'over' else -point
                    if type(line) not in (int, float) or not math.isfinite(line):
                        raise ValueError('LINE_REQUIRED')
                    prices = grouped.setdefault((kind, float(line)), {})
                    if side in prices:
                        raise ValueError('CONFLICTING_DUPLICATE_SIDE')
                    prices[side] = price
                rows = [dict(period=period, market=kind, line=line, prices=prices)
                        for (kind, line), prices in grouped.items() if set(prices) == {'under', 'over'}]
                if not rows:
                    raise ValueError('BOTH_MATCHING_PRICE_SIDES_REQUIRED')
                for start in range(0, min(len(rows), 64), 32):
                    payload = dict(format=VERSION, fixture=fixture,
                        bookmaker=dict(id=book['key'], name=book['title']),
                        source=dict(provider_id='THE_ODDS_API', provider_name='The Odds API',
                            method='NATIVE_RETRIEVAL', url=receipt['source_url'],
                            captured_at_utc=receipt['observed_at_utc'], published_at_utc=updated,
                            receipt_sha256=receipt_pin, document_sha256=receipt['document_sha256'],
                            native_quote_sha256=digest(dict(bookmaker_id=book['key'], market=market)),
                            attestation='LOCAL_NATIVE_RECEIPT_NOT_PROVIDER_SIGNATURE'),
                        available_at_utc=receipt['ingested_at_utc'],
                        quotes=quote_rows(fixture, book['key'], rows[start:start+32]),
                        settlement_verification='NOT_VERIFIED_BY_OBSERVATION', calibration_status='NOT_CALIBRATED')
                    validate(payload)
                    if binding is not None:payload['source']['event_clock_binding']=binding
                    result.append(dict(payload=payload, sha256=digest(payload)))
                    if not expanded and len(result) >= CORE_OBSERVATION_LIMIT:
                        return result, rejected
            except (KeyError, TypeError, ValueError):
                rejected += 1
    if expanded:result=bounded_expanded_observations(result)
    return result, rejected


class ProviderBridge:
    def __init__(self, access, directory, *, extended=False, clock=time.time, diagnostic_only=False, rule_book=None,regions='us',player_props=False,compare_secondary=False, extended_profile='full'):
        if extended_profile not in ('standard','full'):
            raise ValueError('ODDS_EXTENDED_PROFILE_REQUIRED')
        self.extended_profile = extended_profile
        self.access = access
        self.root = local_path(directory)
        self.extended = extended
        self.player_props=bool(player_props)
        self.compare_secondary=bool(compare_secondary)
        self.regions=odds_regions(regions)
        self.diagnostic_only = diagnostic_only
        self.clock = clock
        self.lock = threading.Lock()
        self.coverage_blocks = {}
        from hybrid_engine.settlement_rules import RuleBook
        self.rule_book=rule_book if rule_book is not None else RuleBook.configured()
        self.assessments=None

    def _receipt_paths(self, pin):
        """Keep legacy root pins readable; new evidence is SHA-prefix sharded.

        Never relocate or rewrite old native receipts; no destructive rotation.
        Exact canonical filenames and local_path reject traversal and symlinks.
        """
        filename='provider-'+pin+'.json'
        return (local_path(self.root/filename),
                local_path(self.root/'segments'/pin[:2]/filename))

    def storage_status(self):
        legacy=list(self.root.glob('provider-*.json')) if self.root.exists() else []
        segmented=list(self.root.glob('segments/??/provider-*.json')) if self.root.exists() else []
        files=legacy+segmented
        size=sum(local_path(p).stat().st_size for p in files)
        # Legacy root is immutable; its full 256-file limit no longer blocks
        # new evidence. An individual segment still fails closed if full.
        segment_sizes={}
        for p in segmented:
            name=p.parent.name
            n,b=segment_sizes.get(name,(0,0))
            segment_sizes[name]=(n+1,b+local_path(p).stat().st_size)
        saturated=sum(n>=256 or b>=32*1024*1024 for n,b in segment_sizes.values())
        return dict(files=len(files),bytes=size,legacy_files=len(legacy),
                    segmented_files=len(segmented),segments=len(segment_sizes),
                    legacy_at_capacity=len(legacy)>=256,
                    segment_maximum_files=256,segment_maximum_bytes=32*1024*1024,
                    status=('LOCAL_EVIDENCE_STORAGE_FULL' if saturated==256 else 'AVAILABLE'))

    def _save(self, payload):
        pin=digest(payload)
        legacy,target=self._receipt_paths(pin)
        if legacy.exists() or target.exists():
            self.read_receipt(pin)  # authenticate either historic or sharded receipt
            return pin
        wrapper=dict(payload=payload,sha256=pin)
        body_bytes=len((json.dumps(wrapper,sort_keys=True,allow_nan=False)+'\n').encode())
        if body_bytes>3*1024*1024:
            raise EvidenceCapacityError('PROVIDER_RECEIPT_SIZE_LIMIT')
        if target.parent.exists():
            files=list(target.parent.glob('provider-*.json'))
            if (len(files)>=256 or
                sum(local_path(p).stat().st_size for p in files)+body_bytes>32*1024*1024):
                raise EvidenceCapacityError('PROVIDER_EVIDENCE_FILE_OR_STORAGE_BUDGET')
        target.parent.mkdir(parents=True,exist_ok=True)
        publish_json(target,wrapper)
        return pin

    def read_receipt(self, pin):
        """Authenticate immutable legacy or SHA-prefix segment native evidence."""
        if not isinstance(pin,str) or re.fullmatch('[0-9a-f]{64}',pin) is None:
            raise ValueError('PROVIDER_RECEIPT_PIN_REQUIRED')
        legacy,target=self._receipt_paths(pin)
        path=legacy if legacy.exists() or legacy.is_symlink() else target
        if path.stat().st_size>3*1024*1024:raise ValueError('PROVIDER_RECEIPT_SIZE_LIMIT')
        body=json.loads(path.read_text())
        if not isinstance(body,dict) or body.get('sha256')!=pin or 'payload' not in body or digest(body['payload'])!=pin:
            raise ValueError('PROVIDER_RECEIPT_PIN_CONFLICT')
        return body['payload']

    def _odds(self, snapshot, deadline, *, directions_only=False):
        access = self.access
        sport = SPORTS.get(snapshot['league'])
        if sport is None:
            return dict(status='LEAGUE_NOT_MAPPED', observations=[])
        sports = access.get('THE_ODDS_API', '/v4/sports/', deadline=deadline, ttl=3600)
        if sports['status'] != 'DOCUMENT_RECEIVED':
            return dict(status=sports['status'], observations=[],http_status=sports.get('http_status'),
                        error_codes=['PROVIDER_HTTP_503'] if sports.get('http_status')==503 else [])
        if not isinstance(sports['document'], list):
            return dict(status='INVALID_PROVIDER_SCHEMA', observations=[], catalog_source_pin=self._save(sports))
        if not any(
                x.get('key') == sport and x.get('active') is True for x in sports['document'] if isinstance(x, dict)):
            candidates=[dict(key=x['key'],title=str(x.get('title',''))[:120]) for x in sports.get('document',[])
                        if isinstance(x,dict) and isinstance(x.get('key'),str) and
                        re.fullmatch(r'basketball_[a-z0-9_]{1,60}',x['key']) and x.get('active') is True] if isinstance(sports.get('document'),list) else []
            return dict(status='LEAGUE_NOT_AVAILABLE_FROM_PROVIDER', observations=[],expected_sport_key=sport,
                        active_basketball_sports=candidates[:12],catalog_source_pin=self._save(sports))
        events = access.get('THE_ODDS_API', f'/v4/sports/{sport}/events', deadline=deadline)
        if events['status'] != 'DOCUMENT_RECEIVED':
            return dict(status=events['status'], observations=[],http_status=events.get('http_status'),
                        error_codes=['PROVIDER_HTTP_503'] if events.get('http_status')==503 else [])
        if not isinstance(events['document'], list):
            return dict(status='INVALID_PROVIDER_SCHEMA', observations=[])
        from hybrid_engine.provider_identity import bind
        slate={}
        if snapshot.get('european_team_catalog') is not None and snapshot['league'] in ('EUROLEAGUE','EUROCUP'):
            try:
                from hybrid_engine.europe_provider_identity import audit_slate
                slate={'slate_identity_audit':audit_slate(events,snapshot)}
            except (ValueError,KeyError,TypeError):
                slate={'slate_identity_audit':{'status':'SLATE_IDENTITY_AUDIT_REFUSED'}}
        try:
            event,binding=bind(events,snapshot,asof_utc=int(self.clock()))
        except (ValueError,KeyError,TypeError) as exc:
            from hybrid_engine.provider_diagnostics import fixture_diagnostic
            code=str(exc)
            codes={'NATIVE_EVENT_DISCOVERY_PROOF_REQUIRED','FRESH_EVENT_DISCOVERY_CLOCK_REQUIRED',
                'AMBIGUOUS_NATIVE_EVENT_DISCOVERY','EXACT_OR_UNIQUE_NBA_PLUS600_MATCH_REQUIRED',
                'EXPLICIT_NBA_PLUS600_ONLY','REVERSED_NATIVE_EVENT_CONFLICT',
                'NATIVE_EVENT_ID_OR_COMPETITION_CONFLICT','EARLIEST_NATIVE_START_ALREADY_REACHED',
                'OFFICIAL_TEAM_ALIAS_OR_EXACT_START_REQUIRED'}
            return dict(status='EXACT_FIXTURE_MATCH_REQUIRED', observations=[],
                        matching_events=sum(matches(e,snapshot) for e in events['document']),
                        error_codes=[code if code in codes else 'NATIVE_EVENT_BINDING_REFUSED'],
                        operation='EVENT_DISCOVERY',fixture_diagnostic=fixture_diagnostic(events['document'],snapshot),
                        source_pin=self._save(events),**slate)
        event_id = event.get('id')
        if not isinstance(event_id, str) or not re.fullmatch('[a-zA-Z0-9_-]{1,80}', event_id):
            return dict(status='PROVIDER_EVENT_ID_INVALID', observations=[])
        discovery_pin=self._save(events)
        if self.diagnostic_only:
            return dict(status='EXACT_FIXTURE_MATCH_CONFIRMED' if binding['payload']['delta_seconds']==0 else 'NBA_PROVIDER_OFFSET_BOUND',
                        observations=[],provider_fixture_id=event_id,event_clock_binding=binding,
                        odds_requests_made=0,source_pin=discovery_pin,**slate)
        markets = (STANDARD_MARKETS if self.extended_profile == 'standard' else (*CORE_MARKETS, *EXTRA_MARKETS)) if self.extended else CORE_MARKETS
        if directions_only:markets=('h2h','totals')
        # Query only the explicitly opted-in regions. Budget is checked against
        # the worst-case cost, never inferred from an earlier match.
        regions=','.join(self.regions)
        r = access.get('THE_ODDS_API', f'/v4/sports/{sport}/events/{event_id}/odds',
                       dict(regions=regions, markets=','.join(markets), oddsFormat='decimal'), deadline=deadline,
                       reuse_market_superset=directions_only,minimum_observed_at=events['ingested_at_utc'])
        # A conservative budget refusal may fall back to basic markets only.
        # It has spent no credits and is distinct from HTTP/provider failure.
        scope_reduced=False
        if r['status']=='ODDS_ESTIMATED_CREDIT_BUDGET' and self.extended and not directions_only:
            markets=CORE_MARKETS;scope_reduced=True
            r=access.get('THE_ODDS_API', f'/v4/sports/{sport}/events/{event_id}/odds',
                         dict(regions=regions,markets=','.join(markets),oddsFormat='decimal'),deadline=deadline,
                         minimum_observed_at=events['ingested_at_utc'])
        if r['status'] != 'DOCUMENT_RECEIVED':
            return dict(status=r['status'], observations=[],http_status=r.get('http_status'),
                        error_codes=['PROVIDER_HTTP_503'] if r.get('http_status')==503 else [],
                        requested_markets=list(markets),requested_regions=list(self.regions),
                        extended_reduced_for_credit_budget=scope_reduced)
        # Report the actual provider request scope, not the narrower consumer's.
        market_reuse=directions_only and requested_market_keys(r)>set(markets)
        if market_reuse:
            markets=tuple(parse_qs(urlsplit(r['source_url']).query)['markets'][0].split(','))
        try:
            observations, rejected = odds_observations(r, snapshot,discovery=events)
        except (ValueError,KeyError,TypeError) as exc:
            code=str(exc)
            codes={'NATIVE_ODDS_DETAIL_PROOF_REQUIRED','DISCOVERY_AND_ODDS_DETAIL_IDENTITY_CONFLICT',
                'ODDS_DETAIL_AFTER_EARLIEST_START_OR_INVALID_CLOCK','FRESH_EVENT_DISCOVERY_CLOCK_REQUIRED',
                'EARLIEST_NATIVE_START_ALREADY_REACHED'}
            return dict(status='ODDS_DETAIL_REJECTED',operation='ODDS_DETAIL_PARSING',observations=[],
                        error_codes=[code if code in codes else 'NATIVE_ODDS_DETAIL_VALIDATION_FAILED'],
                        event_clock_binding=binding,source_pin=self._save(r),discovery_source_pin=discovery_pin)
        # Persist the independently useful team prices before optional props.
        detail_pin=self._save(r)
        props=dict(status='NOT_REQUESTED',rows=[],model_input=False)
        if self.player_props and not directions_only:
            if snapshot['league']!='NBA':
                props['status']='LEAGUE_PLAYER_PROP_COVERAGE_NOT_ATTESTED'
            elif not observations and access.configuration()['API_BASKETBALL']!='KEY_NOT_AVAILABLE_IN_TEST_PROCESS':
                props['status']='PLAYER_PROP_DEFERRED_FOR_BACKUP_SOURCE'
            elif self.clock()>=deadline or int(self.clock())>=binding['payload']['prematch_deadline_utc']:
                props['status']='PLAYER_PROP_DEADLINE_REACHED'
            else:
                try:
                    from hybrid_engine.native_player_props import MARKETS,parse
                    pr=access.get('THE_ODDS_API',f'/v4/sports/{sport}/events/{event_id}/odds',
                        dict(regions=regions,markets=','.join(MARKETS),oddsFormat='decimal'),deadline=deadline)
                    props=dict(status=pr['status'],rows=[],model_input=False,requested_markets=list(MARKETS))
                    if pr['status']=='DOCUMENT_RECEIVED':
                        props=parse(events,pr,snapshot)
                        props['source_pin']=self._save(pr)
                    if pr.get('quota'):props['quota']=pr['quota']
                except (ValueError,KeyError,TypeError,OSError,TimeoutError):
                    props=dict(status='PLAYER_PROP_SOURCE_OR_IDENTITY_REFUSED',rows=[],model_input=False)
        return dict(status='OBSERVED_RULES_AND_CALIBRATION_PENDING' if observations else 'NO_FRESH_SUPPORTED_PRICES',
                    error_codes=[] if observations else ['EMPTY_OR_UNSUPPORTED_ODDS_ROWS'],
                    player_props=props,observations=observations, rejected_markets=rejected, requested_markets=list(markets),
                    market_coverage=native_market_coverage(r['document'],markets,observations),
                    market_superset_reused=market_reuse,
                    requested_regions=list(self.regions),extended_reduced_for_credit_budget=scope_reduced,
                    quota=props.get('quota',r.get('quota', {})), source_pin=detail_pin,
                    provider_fixture_id=event_id, event_clock_binding=binding,
                    discovery_source_pin=discovery_pin,forecast_inputs_changed=False,**slate)

    def _basketball(self, snapshot, deadline, *, backup_prices=False):
        access = self.access
        coverage_key=(snapshot['league'],snapshot['season'])
        old=self.coverage_blocks.get(coverage_key)
        if old is not None and int(self.clock())<old['coverage_block_until_utc']:
            return dict(old,coverage_cache='UNCHANGED_SEASON_RESTRICTION_REUSED')
        def blocked(receipt,operation,selection=None):
            from hybrid_engine.provider_diagnostics import failure
            row=dict(failure(receipt,operation),source_pin=self._save(receipt))
            if selection is not None:row.update(season_selection=selection,requested_season=selection['season_value'])
            codes=row['error_codes']
            if 'PLAN_OR_SUBSCRIPTION_RESTRICTION_REPORTED' in codes and 'SEASON_ERROR_REPORTED' in codes:
                row['coverage_block_until_utc']=int(self.clock())+3600
                self.coverage_blocks[coverage_key]=dict(row)
            return row
        league = {'NBA': 'NBA', 'EUROLEAGUE': 'Euroleague', 'EUROCUP': 'Eurocup'}.get(snapshot['league'])
        if league is None:
            return dict(status='LEAGUE_NOT_MAPPED')
        r = access.get('API_BASKETBALL', '/leagues', dict(name=league), deadline=deadline, ttl=3600)
        if r['status'] != 'DOCUMENT_RECEIVED':
            return dict(status=r['status'])
        if r['document'].get('errors'):
            return blocked(r,'LEAGUE_DISCOVERY')
        leagues = [x for x in r['document'].get('response', []) if name(x.get('name', '')) == name(league)]
        if len(leagues) != 1 or type(leagues[0].get('id')) is not int:
            return dict(status='EXACT_LEAGUE_MAPPING_REQUIRED')
        lid = leagues[0]['id']
        day = datetime.fromtimestamp(snapshot['fixture_start_utc'], timezone.utc).strftime('%Y-%m-%d')
        # All three leagues must use the actual provider-declared season.
        from hybrid_engine.provider_seasons import select_season
        selection=select_season(leagues[0],snapshot)
        selection['catalog_source_pin']=self._save(r)
        if selection['status']!='VERIFIED_PROVIDER_SEASON':
            return dict(status=selection['status'],operation='SEASON_DISCOVERY',season_selection=selection)
        season=selection['season_value']
        season_info=dict(season_selection=selection,requested_season=season)
        r = access.get('API_BASKETBALL', '/games',
                       dict(league=lid, season=season, date=day, timezone='UTC'), deadline=deadline)
        if r['status'] != 'DOCUMENT_RECEIVED':
            return dict(status=r['status'],**season_info)
        if r['document'].get('errors'):
            return blocked(r,'FIXTURE_QUERY',selection=selection)
        games = [x for x in r['document'].get('response', []) if matches(x, snapshot, basketball=True)]
        if len(games) != 1:
            from hybrid_engine.provider_diagnostics import fixture_diagnostic
            return dict(status='EXACT_FIXTURE_MATCH_REQUIRED', matching_events=len(games),operation='FIXTURE_QUERY',
                        fixture_diagnostic=fixture_diagnostic(r['document'].get('response',[]),snapshot,basketball=True),
                        source_pin=self._save(r),**season_info)
        g = games[0]
        if (g.get('status', {}).get('short') != 'NS' or g.get('league', {}).get('id') != lid or
                type(g.get('id')) is not int):
            return dict(status='PROVIDER_FIXTURE_NOT_VERIFIED_PREMATCH',**season_info)
        if int(self.clock()) >= snapshot['fixture_start_utc']:
            return dict(status='TIPOFF_REACHED_DURING_PROVIDER_REVIEW',**season_info)
        if self.diagnostic_only:
            return dict(status='PREMATCH_FIXTURE_CROSSCHECKED',provider_fixture_id=g['id'],
                        statistics_requests_made=0,source_pin=self._save(r),**season_info)
        fixture_pin=self._save(r)
        backup=dict(status='NOT_REQUESTED_PRIMARY_PRICES_PRESENT',rows=[],current_prices_verified=False)
        if backup_prices:
            if str(g.get('league',{}).get('season'))!=season:
                backup=dict(status='BACKUP_FIXTURE_SEASON_NOT_VERIFIED',rows=[],current_prices_verified=False)
            elif int(self.clock())>=snapshot['fixture_start_utc'] or self.clock()>=deadline:
                backup=dict(status='BACKUP_PRICE_DEADLINE_REACHED',rows=[],current_prices_verified=False)
            else:
                try:
                    from hybrid_engine.api_basketball_odds import inspect_receipt
                    pr=access.get('API_BASKETBALL','/odds',dict(game=g['id']),deadline=deadline,ttl=120)
                    backup=dict(status=pr['status'],rows=[],current_prices_verified=False)
                    if pr['status']=='DOCUMENT_RECEIVED':
                        backup=inspect_receipt(r,pr,snapshot,league_id=lid,season=season,game_id=g['id'],now=int(self.clock()))
                        backup['source_pin']=self._save(pr)
                    if pr.get('quota'):backup['quota']=pr['quota']
                    backup['fixture_source_pin']=fixture_pin
                except (ValueError,KeyError,TypeError,OSError,TimeoutError):
                    backup=dict(status='BACKUP_PRICE_EVIDENCE_REFUSED',rows=[],current_prices_verified=False)
        stats = []
        # A current season aggregate is an additional observation, not a PIT
        # training row and not proof of measured pace or a confirmed lineup.
        if str(g.get('league', {}).get('season')) == season:
            for side in ('home', 'away'):
                tid = g['teams'][side].get('id')
                if type(tid) is not int:
                    stats.append(dict(side=side, status='PROVIDER_TEAM_ID_MISSING'))
                    continue
                sr = access.get('API_BASKETBALL', '/statistics',
                                dict(league=lid, season=season, team=tid), deadline=deadline, ttl=300)
                state = sr['status']
                if state == 'DOCUMENT_RECEIVED':
                    doc = sr['document']
                    if not isinstance(doc, dict) or doc.get('errors') or not doc.get('response'):
                        state = 'STATISTICS_EMPTY_OR_PROVIDER_ERROR'
                    else:
                        data = doc['response']
                        bound = (isinstance(data, dict) and data.get('team', {}).get('id') == tid and
                                 data.get('league', {}).get('id') == lid and
                                 str(data.get('league', {}).get('season')) == season)
                        if bound:
                            stats.append(dict(side=side, status='CURRENT_STATISTICS_ARCHIVED_NOT_MODEL_INPUT',
                                              source_pin=self._save(sr), available_at_utc=sr['ingested_at_utc']))
                            continue
                        state = 'STATISTICS_TEAM_LEAGUE_SEASON_NOT_VERIFIED'
                stats.append(dict(side=side, status=state))
        else:
            stats.append(dict(status='STATISTICS_SEASON_NOT_VERIFIED'))
        return dict(status='PREMATCH_FIXTURE_CROSSCHECKED', provider_fixture_id=g['id'],
                    source_pin=fixture_pin, observed_at_utc=r['observed_at_utc'],backup_prices=backup,
                    # Fixture data cannot certify injuries, lineup or efficiency.
                    injuries_verified=False, lineups_verified=False, pace_verified=False,
                    forecast_inputs_changed=False, statistics=stats,**season_info)

    def collect(self, snapshot, *, primary_priority=False, directions_only=False, prematch_deadline=None):
        now = int(self.clock())
        config = self.access.configuration()
        report = dict(format='ISOLATED_PROVIDER_REVIEW_V1', fixture_id=snapshot['fixture_id'],
                      prediction_utc=snapshot['prediction_generated_at_utc'], evaluated_at_utc=now,
                      configuration=config, providers={}, forecast_changed=False,
                      calibration_status='NOT_CALIBRATED', confidence_index=None,diagnostic_only=self.diagnostic_only)
        if snapshot.get('current_team_identity'):report['current_team_identity']=snapshot['current_team_identity']
        if now >= snapshot['fixture_start_utc']:
            report['status'] = 'POST_TIPOFF_NO_CURRENT_API_BACKFILL'
            return report
        if prematch_deadline is not None and now>=prematch_deadline:
            report['status']='MARKET_AUTO_WINDOW_CLOSED';return report
        if not self.lock.acquire(blocking=False):
            report['status'] = 'PROVIDER_REVIEW_ALREADY_RUNNING'
            return report
        try:
            usage=self.storage_status()
            if usage['status']=='LOCAL_EVIDENCE_STORAGE_FULL':
                report.update(status='LOCAL_EVIDENCE_STORAGE_FULL',source_pin=None,storage=usage,
                              persistence='NOT_PERSISTED_LOCAL_CAPACITY_LIMIT')
                report['providers']={p:dict(status='LOCAL_EVIDENCE_STORAGE_FULL' if
                    state!='KEY_NOT_AVAILABLE_IN_TEST_PROCESS' else state,observations=[]) for p,state in config.items()}
                return report
            started=self.clock()
            deadline=min(started+12,prematch_deadline) if prematch_deadline is not None else started+12
            # Reserve up to three seconds for the other configured provider.
            # No promise that a cold three-endpoint backup fits this budget.
            # Never shorten the primary solely because an unconfigured key exists.
            primary_deadline=(min(started+9,deadline) if
                config['API_BASKETBALL']!='KEY_NOT_AVAILABLE_IN_TEST_PROCESS' and not self.diagnostic_only
                else deadline)
            # Interactive NBA pricing must not spend its primary time budget
            # on optional secondary statistics. Keep the legacy collector
            # contract for all other consumers.
            if primary_priority or directions_only:primary_deadline=deadline
            for provider, method in [('THE_ODDS_API', self._odds), ('API_BASKETBALL', self._basketball)]:
                if directions_only and provider=='API_BASKETBALL':continue
                if config[provider] == 'KEY_NOT_AVAILABLE_IN_TEST_PROCESS':
                    report['providers'][provider] = dict(status=config[provider])
                    continue
                try:
                    if provider=='API_BASKETBALL':
                        primary=report['providers'].get('THE_ODDS_API',{})
                        if primary_priority and primary.get('observations') and not self.compare_secondary:
                            report['providers'][provider]=dict(status='PRIMARY_PRICES_PRESENT_SECONDARY_DEFERRED',observations=[])
                            continue
                        # A cold backup receives its own bounded request window,
                        # rather than an unusable remainder of the primary's.
                        secondary_deadline=self.clock()+12 if primary_priority else deadline
                        report['providers'][provider]=method(snapshot,secondary_deadline,
                            backup_prices=not self.diagnostic_only and (self.compare_secondary or not primary.get('observations')))
                    else:
                        report['providers'][provider] = (method(snapshot,primary_deadline,directions_only=True)
                                                          if directions_only else method(snapshot,primary_deadline))
                except EvidenceCapacityError:
                    report['providers'][provider] = dict(status='LOCAL_EVIDENCE_STORAGE_FULL',observations=[])
                except Exception:
                    report['providers'][provider] = dict(status='PROVIDER_EVIDENCE_VALIDATION_FAILED')
            report['status'] = 'CURRENT_OBSERVATIONS_NOT_HISTORICAL_FORECAST_INPUTS'
            try:
                report['source_pin'] = self._save(report)
            except EvidenceCapacityError:
                report.update(status='LOCAL_EVIDENCE_STORAGE_FULL',source_pin=None,
                              persistence='NOT_PERSISTED_LOCAL_CAPACITY_LIMIT')
            return report
        finally:
            self.lock.release()


def render(report):
    from hybrid_engine.market_turkish import message
    lines = ['🔌 <b>VERİ SAĞLAYICI DENETİMİ</b>',
             'Eksik veri / doğrulanmamış kapsam, NO EDGE anlamına gelmez.',
             'Durum: '+html.escape(message(report['status']))]
    if report['status']=='LOCAL_EVIDENCE_STORAGE_FULL':
        lines.append('Yerel kanıt deposunun sınırına ulaşıldı; bu bir API erişim veya abonelik hatası değildir. Eski belgeler silinmedi.')
    if report.get('current_team_identity'):
        identity=report['current_team_identity']
        lines.append('Takım kimliği: '+html.escape(message(identity['status'])))
        if identity.get('catalog_sha256'):
            lines.append('Güncel resmî takım kataloğu SHA: '+identity['catalog_sha256'])
            lines.append('Bu kanıt güncel kaynak eşleştirmesidir; ilk tahmin girdisi değildir.')
    for provider, config in report['configuration'].items():
        row = report['providers'].get(provider, {})
        state = row.get('status', config)
        title={'THE_ODDS_API':'The Odds API','API_BASKETBALL':'API-Basketball'}.get(provider,provider)
        lines.append(html.escape(title+': '+message(state)))
        if row.get('operation'):lines.append('Aşama: '+html.escape(message(row['operation'])))
        if row.get('error_codes'):lines.append('Kaynak hata sınıfı: '+html.escape('; '.join(message(c) for c in row['error_codes'])))
        if ('PLAN_OR_SUBSCRIPTION_RESTRICTION_REPORTED' in row.get('error_codes',[]) and
                'SEASON_ERROR_REPORTED' in row.get('error_codes',[])):
            if row.get('season_selection',{}).get('status')=='VERIFIED_PROVIDER_SEASON':
                lines.append('İstek sezonu sağlayıcı kataloğundan doğrulandı; buna rağmen plan/sezon hatası bildirildi. kesin neden ayrıca doğrulanmalı.')
            else:
                lines.append('Plan veya sezon hatası bildirildi; kesin neden ayrıca doğrulanmalı. Tahmin verisi uydurulmadı.')
        if row.get('expected_sport_key'):
            lines.append('Beklenen lig kodu: '+html.escape(row['expected_sport_key']))
            active=row.get('active_basketball_sports',[])
            if active:lines.append('Aktif basketbol kodları: '+html.escape(', '.join(x['key'] for x in active)))
        selected=row.get('season_selection')
        if selected:
            lines.append('Sezon denetimi: '+html.escape(message(selected['status'])))
            if selected.get('season_value'):lines.append('Sağlayıcı sezon değeri: '+html.escape(selected['season_value']))
            if selected.get('available_seasons'):lines.append('Katalogdaki sezonlar: '+html.escape(', '.join(selected['available_seasons'])))
        if row.get('coverage_cache'):lines.append('Aynı sezon erişim reddi korunuyor; tekrar sorgulanmadı.')
        if row.get('event_clock_binding'):
            from hybrid_engine.provider_identity import clock_text
            lines.append('Saat bağı: '+html.escape(message(row['event_clock_binding']['payload']['mode'])))
            lines.append(html.escape(clock_text(row['event_clock_binding'])))
        detail=row.get('fixture_diagnostic')
        if detail:
            lines.append('Eşleşme nedeni: '+html.escape(message(detail['reason'])))
            lines.append('Arşiv UTC başlangıcı: '+html.escape(detail['target']['start_utc']))
            for candidate in detail['candidates'][:3]:
                lines.append(html.escape(candidate['home']+' – '+candidate['away']+' | '+candidate['start_utc']+
                                         ' | Saat farkı (sn): '+str(candidate['delta_seconds'])))
        slate=row.get('slate_identity_audit')
        if slate:
            if slate.get('status')=='OBSERVED_SLATE_IDENTITY_AUDIT_ONLY':
                lines.append('Lig listesi kimlik denetimi: '+str(slate['resolved_label_count'])+'/'+
                             str(slate['observed_label_count'])+' sağlayıcı etiketi; '+str(len(slate['observed_official_ids']))+
                             '/'+str(slate['official_participant_count'])+' resmî kulüp gözlendi.')
                for item in slate['unresolved'][:12]:
                    lines.append('Eşleşmeyen etiket: '+html.escape(item['label']+' · '+item['reason']))
                lines.append('Bu maç listesinin kapsamıdır; bütün sezon veya bütün baremler doğrulandı anlamına gelmez.')
            else:lines.append('Lig listesi kimlik denetimi doğrulanamadı.')
        if row.get('requested_regions'):
            lines.append('Sorgu bölgeleri: '+html.escape(', '.join(row['requested_regions'])))
        if row.get('extended_reduced_for_credit_budget'):
            lines.append('Kredi koruması: geniş kapsam yerine yalnız temel piyasa sorgulandı.')
        if provider=='THE_ODDS_API' and row.get('requested_markets'):
            requested=row['requested_markets']
            lines.append('Sorgu kapsamı: '+html.escape(', '.join(requested)))
            if set(requested)==set(CORE_MARKETS):
                lines.append('Temel sorgu: periyot, yarı ve takım toplamı baremleri bu istekte sorgulanmadı.')
            observed=sorted({q['period']+'/'+q['market'] for o in row.get('observations',[])
                             for q in o['payload']['quotes']})
            lines.append('Kabul edilen piyasa türleri: '+html.escape(', '.join(observed) if observed else 'yok'))
            if set(requested)&set(EXTRA_MARKETS):
                lines.append('Geniş kapsam: sağlayıcı kapsamı ve yerel gözlem sınırı nedeniyle eksik türler olabilir; '
                             'sorgulanmış olması fiyat alındığını kanıtlamaz.')
        coverage=row.get('market_coverage')
        if coverage:
            lines.append('Sağlayıcının döndürdüğü türler: '+html.escape(', '.join(coverage['returned']) or 'yok'))
            lines.append('Sorgulandığı halde dönmeyen türler: '+html.escape(', '.join(coverage['not_returned']) or 'yok'))
            lines.append('Kabul edilen satır sayıları: '+html.escape(', '.join(
                k+' '+str(v) for k,v in sorted(coverage['admitted_quote_counts'].items())) or 'yok'))
        props=row.get('player_props')
        if props and props['status']!='NOT_REQUESTED':
            from hybrid_engine.native_player_props import render as render_props
            lines.append(render_props(props))
        elif coverage:
            lines.append('Oyuncu performans baremleri bu adaptörde sorgulanmadı.')
        if row.get('quota'):
            lines.append('Kota (sağlayıcı yanıtı): '+html.escape(str(row['quota'])))
        backup=row.get('backup_prices')
        if backup and backup['status']!='NOT_REQUESTED_PRIMARY_PRICES_PRESENT':
            from hybrid_engine.api_basketball_odds import render as render_backup
            lines.append(render_backup(backup))
        for stat in row.get('statistics', []):
            side={'home':'ev sahibi','away':'deplasman'}.get(stat.get('side'),'takım')
            lines.append(html.escape('İstatistik '+side+': '+message(stat['status'])))
    lines.extend(['API gözlemleri mevcut tahminin girdilerini veya geçmiş kaydını değiştirmez.',
                  'Kadro, sakatlık, tempo ve ödeme kapsamı ayrıca doğrulanmalıdır.',
                  'NOT_CALIBRATED · Güven endeksi: yok'])
    return '\n'.join(lines)


def native_market_panel(snapshot, service, bridge, *, structured=False, source_report=None, cancel=None,
                       assessment_reference=UNBOUND, require_contract=False, prepared_assessment=None,
                       prematch_deadline=None, archive_directory=None):
    """Keep native retrieval evidence independent of downstream model failures."""
    from hybrid_engine.market_views import replay_nba
    from hybrid_engine.current_market_review import admit_odds_batch,CurrentReviewJournal
    from hybrid_engine.current_market_render import render_batch
    report=bridge.collect(snapshot) if source_report is None else source_report
    parts=[render(report)]
    direction_cards=[];market_candidate_snapshot=None
    row=report['providers'].get('THE_ODDS_API',{})
    observations=row.get('observations',[])
    source_state=row.get('status') or report.get('status','UNKNOWN')
    review_state='NO_NATIVE_OBSERVATIONS'
    contract_scopes=[]
    if observations:
        stage='NATIVE_PRICE_ADMISSION'
        try:
            discovery=bridge.read_receipt(row['discovery_source_pin'])
            detail=bridge.read_receipt(row['source_pin'])
            quotes=admit_odds_batch(observations,snapshot,discovery,detail)
            stage='MODEL_DISTRIBUTION'
            assessment=None
            reader=getattr(bridge,'assessments',None)
            if assessment_reference is not UNBOUND and assessment_reference is not None:
                if reader is None:
                    raise ValueError('CURRENT_MARKET_PINNED_READER_UNAVAILABLE')
                assessment=prepared_assessment if prepared_assessment is not None else reader.bound_market_context(snapshot,assessment_reference)
                if assessment is None:
                    raise ValueError('CURRENT_MARKET_SELECTED_DISTRIBUTION_UNAVAILABLE')
                if prepared_assessment is not None and (
                        assessment[0]['current_assessment_sha256']!=assessment_reference.sha256 or
                        assessment[0]['linked_original_snapshot_sha256']!=(snapshot.get('original_forecast_sha256') or digest(snapshot))):
                    raise ValueError('CURRENT_MARKET_PREPARED_BINDING')
            elif assessment_reference is UNBOUND and reader is not None:
                try:assessment=bridge.assessments.available_market_context(snapshot)
                except Exception:
                    # The external exception may contain a secret or private path.
                    parts.append('V3 fiyat bağlamı doğrulanamadı: V3_MARKET_CONTEXT_UNAVAILABLE.')
                if assessment is None:
                    parts.append('Güncel değerlendirme yolları hazır/güncel değil; ilk model ayrı referanstır.')
            if assessment is None and snapshot.get('league','NBA')!='NBA':
                raise ValueError('EUROPE_SELECTED_MARKET_CONTEXT_UNAVAILABLE')
            evaluation_snapshot,distribution=assessment if assessment else (snapshot,replay_nba(snapshot,service))
            stage='CONTRACT_EVALUATION'
            decision_utc=int(time.time())
            from hybrid_engine.settlement_rules import evaluate_bound
            reviews=[evaluate_bound(bridge,o,distribution,evaluation_snapshot,asof_utc=decision_utc,native_quotes=q)
                     for o,q in zip(observations,quotes)]
            stage='REVIEW_ARCHIVE'
            if (cancel is not None and cancel.is_set() or
                    prematch_deadline is not None and time.time()>=prematch_deadline):
                raise TimeoutError('MARKET_MODEL_REVIEW_CANCELLED')
            scopes={(review['bookmaker']['id'],v['market']) for review in reviews for v in review['rows']
                    if v.get('conditional_probability_is_contract_settlement') is True
                    and v['period']=='FULL' and v['market'] in ('WINNER','TOTAL')}
            if require_contract and not scopes:
                return dict(market_review_status='NO_NATIVE_SETTLEMENT_MATCH') if structured else '\n\n'.join(parts)
            journal=CurrentReviewJournal(archive_directory or bridge.root.parent/'current-market-reviews')
            batch=journal.record(
                evaluation_snapshot,distribution,reviews,decision_utc=decision_utc,native_context=snapshot)
            if require_contract and 'contract_sample_evidence' not in batch['payload']:
                return dict(market_review_status='CONTRACT_SAMPLE_EVIDENCE_MISSING') if structured else '\n\n'.join(parts)
            if require_contract and not journal.has_prematch_commit(snapshot,batch):
                return dict(market_review_status='NO_PREMATCH_DURABLE_COMMIT') if structured else '\n\n'.join(parts)
            if require_contract:
                contract_scopes=sorted(scopes)
            stage='REVIEW_RENDER'
            from hybrid_engine.market_direction_ui import cards
            rendered=render_batch(batch)
            ready=[]
            for review in reviews:
                ready.extend(cards(review,distribution.forecast,
                    tipoff_utc=snapshot['fixture_start_utc'],fixture_id=snapshot['fixture_id'],batch=batch))
            parts.append(rendered)
            direction_cards=ready
            if assessment is not None:market_candidate_snapshot=evaluation_snapshot
            review_state='REVIEW_ARCHIVED'
        except Exception:
            review_state={'NATIVE_PRICE_ADMISSION':'NATIVE_PRICE_ADMISSION_FAILED',
                'MODEL_DISTRIBUTION':'MODEL_DISTRIBUTION_UNAVAILABLE',
                'CONTRACT_EVALUATION':'CONTRACT_EVALUATION_FAILED',
                'REVIEW_ARCHIVE':'CURRENT_REVIEW_ARCHIVE_FAILED',
                'REVIEW_RENDER':'CURRENT_REVIEW_RENDER_FAILED'}[stage]
            parts.append('Piyasa inceleme aşaması: '+review_state+
                         '. Kaynak raporu korundu; doğrulanmamış yön yayımlanmadı.')
    full='\n\n'.join(parts)
    return (dict(html=full,cards=direction_cards,market_candidate_snapshot=market_candidate_snapshot,
                 market_source_status=source_state,market_native_observations=len(observations),
                 market_review_status=review_state,market_contract_scopes=contract_scopes)
            if structured else full)


# Existing interactive NBA callers keep their entry point and fallback rules.
nba_provider_panel=native_market_panel


async def nba_provider_review(snapshot,service,bridge,*,assessment_reference=UNBOUND,source_only=False):
    """Two independently bounded stages; never re-fetch a collected source report.

    Source access keeps the shared quota/cache/cooldown. If model computation
    runs late, the native observation remains visible and no direction is
    returned. Python cannot forcibly cancel an already-running worker thread.
    """
    import asyncio
    from hybrid_engine.isolated_execution import optional_source_thread
    report=await asyncio.wait_for(
        optional_source_thread(bridge.collect,snapshot,primary_priority=True),timeout=28)
    row=report.get('providers',{}).get('THE_ODDS_API',{})
    observations=row.get('observations',[])
    # Receipt locators survive a later V1/V3 distribution or journal failure.
    # Consumers independently re-admit the actual native documents.
    pins=(row.get('discovery_source_pin'),row.get('source_pin')) if observations else None
    source_summary=render(report)
    if source_only:
        # The caller has already pinned a rotation receipt. Do not calculate a
        # second V1/V3 distribution just to hand prices to that model.
        return dict(native_price_pins=pins,provider_report_pin=report.get('source_pin'),
                    provider_source_html=source_summary,html=source_summary,cards=[],
                    market_candidate_snapshot=None,market_source_status=row.get('status') or report.get('status','UNKNOWN'),
                    market_native_observations=len(observations),market_review_status='SOURCE_ONLY_SELECTED_ROTATION')
    if not observations:
        return dict(native_price_pins=pins,provider_report_pin=report.get('source_pin'),provider_source_html=source_summary,html=source_summary,cards=[],market_candidate_snapshot=None,
                    market_source_status=row.get('status') or report.get('status','UNKNOWN'),
                    market_native_observations=0,market_review_status='NO_NATIVE_OBSERVATIONS')
    cancel=threading.Event()
    binding={} if assessment_reference is UNBOUND else dict(assessment_reference=assessment_reference)
    try:
        result=await asyncio.wait_for(optional_source_thread(nba_provider_panel,snapshot,service,bridge,
            structured=True,source_report=report,cancel=cancel,**binding),timeout=20)
        return dict(result,native_price_pins=pins,provider_report_pin=report.get('source_pin'),provider_source_html=source_summary)
    except (asyncio.TimeoutError,TimeoutError):
        cancel.set()
        return dict(native_price_pins=pins,provider_report_pin=report.get('source_pin'),provider_source_html=source_summary,html=source_summary+'\n\nPiyasa dağılımı süre sınırına ulaştı; kaynak gözlemi korundu.',
                    cards=[],market_candidate_snapshot=None,
                    market_source_status=row.get('status') or report.get('status','UNKNOWN'),
                    market_native_observations=len(observations),market_review_status='MARKET_MODEL_REVIEW_TIMEOUT')
    except asyncio.CancelledError:
        cancel.set()
        raise
