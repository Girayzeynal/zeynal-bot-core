"""Explicit native NBA event-clock binding; never rewrites an ESPN fixture.

The measured +600s provider offset is a local research association, not an
assertion that two publishers use identical scheduled start times. Every bound
quote retains both clocks, the event ID, the discovery pin and earliest cutoff.
"""
from datetime import datetime, timedelta, timezone
import re
import time
from urllib.parse import urlsplit

from core.team_identity import digest

RULE='NBA_ORDERED_UNIQUE_PAIR_WITHIN_900S_V1'


def pair(event,snapshot):
    from hybrid_engine.provider_bridge import team_side
    try:
        return (team_side(event['home_team'],snapshot)=='home' and
                team_side(event['away_team'],snapshot)=='away')
    except (KeyError,ValueError,TypeError):return False


def pair_unordered(event,snapshot):
    from hybrid_engine.provider_bridge import team_side
    try:
        sides={team_side(event['home_team'],snapshot),team_side(event['away_team'],snapshot)}
        return sides=={'home','away'}
    except (KeyError,ValueError,TypeError):return False


def bind(receipt,snapshot,*,asof_utc=None):
    from hybrid_engine.provider_bridge import SPORTS,utc,matches,team_side
    now=int(time.time()) if asof_utc is None else asof_utc
    sport=SPORTS.get(snapshot['league'])
    expected='https://api.the-odds-api.com/v4/sports/'+str(sport)+'/events'
    source_url=receipt.get('source_url')
    from urllib.parse import parse_qs, urlsplit
    parsed=urlsplit(source_url or '')
    query=parse_qs(parsed.query,keep_blank_values=True)
    target_start=datetime.fromtimestamp(snapshot['fixture_start_utc'],timezone.utc)
    expected_window={
        'commenceTimeFrom':[(target_start-timedelta(minutes=15)).isoformat(timespec='seconds').replace('+00:00','Z')],
        'commenceTimeTo':[(target_start+timedelta(minutes=15)).isoformat(timespec='seconds').replace('+00:00','Z')]}
    valid_url=(parsed.scheme=='https' and parsed.netloc=='api.the-odds-api.com' and
        parsed.path==urlsplit(expected).path and not parsed.fragment and
        (query==expected_window if snapshot.get('league')=='NBA' else True))
    if (receipt.get('provider')!='THE_ODDS_API' or not valid_url or
            receipt.get('status')!='DOCUMENT_RECEIVED' or receipt.get('http_status')!=200 or
            digest(receipt.get('document'))!=receipt.get('document_sha256') or
            not isinstance(receipt.get('document'),list) or len(receipt['document'])>1000):
        raise ValueError('NATIVE_EVENT_DISCOVERY_PROOF_REQUIRED')
    if (type(now) is not int or type(receipt.get('observed_at_utc')) is not int or
            type(receipt.get('ingested_at_utc')) is not int or
            not 0<receipt['observed_at_utc']<=receipt['ingested_at_utc']<=now<=int(time.time()) or
            now-receipt['observed_at_utc']>120):
        raise ValueError('FRESH_EVENT_DISCOVERY_CLOCK_REQUIRED')
    events=receipt['document']
    exact=[e for e in events if matches(e,snapshot)]
    eligible=([e for e in events if matches(e,snapshot,tolerance_seconds=900)]
              if snapshot.get('league')=='NBA' else exact)
    if len(exact)>1 or len(eligible)>1:
        raise ValueError('AMBIGUOUS_NATIVE_EVENT_DISCOVERY')
    mode='EXACT_SCHEDULE_MATCH'
    if len(exact)==1:
        event=exact[0]
    else:
        same=[e for e in events if pair(e,snapshot)]
        reversed_candidates=[]
        for other in events:
            try:
                reversed_pair=(team_side(other['home_team'],snapshot)=='away' and
                               team_side(other['away_team'],snapshot)=='home')
                if reversed_pair and abs(utc(other['commence_time'])-snapshot['fixture_start_utc'])<=86400:
                    reversed_candidates.append(other)
            except (KeyError,TypeError,ValueError):
                continue
        # European competitions require the season-scoped official identity
        # binding and the original ordered fixture pair. Never normalize a reversed
        # EuroLeague/EuroCup event through the NBA/native generic fallback.
        if reversed_candidates and snapshot['league'] in ('EUROLEAGUE','EUROCUP'):
            raise ValueError('EUROPE_REVERSED_ORDER_IDENTITY_CONFLICT')
        # NBA-only reversed order normalization requires one unique exact-time event.
        reversed_exact=[e for e in reversed_candidates
                        if utc(e['commence_time'])==snapshot['fixture_start_utc']]
        if reversed_exact:
            if len(reversed_exact)!=1 or len(reversed_candidates)!=1 or same:
                raise ValueError('AMBIGUOUS_NATIVE_EVENT_DISCOVERY')
            event=reversed_exact[0]
            mode='REVERSED_ORDER_EXACT_SCHEDULE_NORMALIZED'
        elif reversed_candidates:
            raise ValueError('REVERSED_NATIVE_EVENT_CONFLICT')
        elif snapshot['league'] in ('EUROLEAGUE','EUROCUP'):
            raise ValueError('OFFICIAL_TEAM_ALIAS_OR_EXACT_START_REQUIRED')
        else:
            if snapshot['league']!='NBA':
                raise ValueError('EXACT_OR_UNIQUE_NBA_WITHIN_900S_MATCH_REQUIRED')
            eligible=[e for e in events
                      if matches(e,snapshot,tolerance_seconds=900)]
            if len(eligible)>1:
                raise ValueError('AMBIGUOUS_NATIVE_EVENT_DISCOVERY')
            if len(eligible)!=1:
                raise ValueError('EXACT_OR_UNIQUE_NBA_WITHIN_900S_MATCH_REQUIRED')
            event=eligible[0]
            delta=utc(event['commence_time'])-snapshot['fixture_start_utc']
            if event.get('sport_key')!='basketball_nba' or abs(delta)>900:
                raise ValueError('NBA_EVENT_CLOCK_OUTSIDE_900S')
            mode='UNIQUE_NBA_WITHIN_900S_ASSOCIATION'
    eid=event.get('id');provider_start=utc(event['commence_time']);official_start=snapshot['fixture_start_utc']
    if (not isinstance(eid,str) or not re.fullmatch('[a-zA-Z0-9_-]{1,80}',eid) or
            event.get('sport_key',sport)!=sport):
        raise ValueError('NATIVE_EVENT_ID_OR_COMPETITION_CONFLICT')
    cutoff=min(provider_start,official_start)
    if now>=cutoff:raise ValueError('EARLIEST_NATIVE_START_ALREADY_REACHED')
    payload=dict(format='NATIVE_PROVIDER_EVENT_CLOCK_BINDING_V1',rule=RULE,mode=mode,
        canonical_fixture_id=snapshot['fixture_id'],league=snapshot['league'],season=snapshot['season'],
        original_snapshot_sha256=digest(snapshot),provider_event_id=eid,
        archived_start_utc=official_start,provider_start_utc=provider_start,
        delta_seconds=provider_start-official_start,prematch_deadline_utc=cutoff,
        discovery_receipt_sha256=digest(receipt),discovery_document_sha256=receipt['document_sha256'],
        discovery_event_sha256=digest(event),available_at_utc=receipt['ingested_at_utc'],
        native_home_team=event.get('home_team'),native_away_team=event.get('away_team'),
        canonical_order_normalized=mode=='REVERSED_ORDER_EXACT_SCHEDULE_NORMALIZED',
        forecast_changed=False,scheduled_times_are_identical=provider_start==official_start)
    if snapshot.get('league') in ('EUROLEAGUE','EUROCUP') and snapshot.get('european_team_catalog') is not None:
        from hybrid_engine.europe_provider_identity import binding_evidence,RULE as EUROPE_RULE
        payload['team_identity']=binding_evidence(snapshot)
        payload['rule']=EUROPE_RULE
        payload['mode']='OFFICIAL_TEAM_ALIASES_EXACT_START'
    return event,dict(payload=payload,sha256=digest(payload))


def verify_detail(discovery,detail,snapshot):
    from hybrid_engine.provider_bridge import utc
    if (detail.get('status')!='DOCUMENT_RECEIVED' or detail.get('provider')!='THE_ODDS_API' or
            detail.get('http_status')!=200 or digest(detail.get('document'))!=detail.get('document_sha256')):
        raise ValueError('NATIVE_ODDS_DETAIL_PROOF_REQUIRED')
    event,binding=bind(discovery,snapshot)
    d=detail['document'];b=binding['payload'];uri=urlsplit(detail['source_url'])
    if (uri.scheme!='https' or uri.netloc!='api.the-odds-api.com' or
            uri.path!=f"/v4/sports/{event.get('sport_key')}/events/{event['id']}/odds" or
            not isinstance(d,dict) or d.get('id')!=event['id'] or not pair_unordered(d,snapshot) or
            d.get('sport_key')!=event.get('sport_key') or utc(d['commence_time'])!=b['provider_start_utc']):
        raise ValueError('DISCOVERY_AND_ODDS_DETAIL_IDENTITY_CONFLICT')
    observed=detail.get('observed_at_utc');ingested=detail.get('ingested_at_utc')
    if (type(observed) is not int or type(ingested) is not int or
            not discovery['observed_at_utc']<=observed<=ingested<=int(time.time())<b['prematch_deadline_utc']):
        raise ValueError('ODDS_DETAIL_AFTER_EARLIEST_START_OR_INVALID_CLOCK')
    return binding


def clock_text(binding):
    p=binding['payload']
    def iso(ts):return datetime.fromtimestamp(ts,timezone.utc).isoformat()
    return ('ESPN/arşiv UTC: '+iso(p['archived_start_utc'])+
            ' | Sağlayıcı UTC: '+iso(p['provider_start_utc'])+
            ' | Fark: '+str(p['delta_seconds'])+' sn'+
            ' | Maç öncesi son sınır UTC: '+iso(p['prematch_deadline_utc']))
