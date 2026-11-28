"""Isolated recovery of malformed historical ESPN minute rows.

The original box cache and successful forecasts remain immutable. A new
native observation must replay against the exact frozen historical fixture.
No synthetic zero, older-game substitution, or score/model coefficient change.
"""
import json
import time
from core.team_identity import digest
from hybrid_engine.boxes import normalize_box,publish_json,url_for
from hybrid_engine.data import local_path
from hybrid_engine.player_minutes import historical_minutes
from hybrid_engine.rotation_minutes_audit import HistoricalMinuteError,display_value,safe_id
from hybrid_engine.time_policy import PREMATCH_MINIMUM_LEAD_SECONDS

RETRY_SECONDS=1800
MAX_ATTEMPTS=3
MAX_RECEIPT_BYTES=4*1024*1024

def player_key(p):
    return (p['team_id'],p['player_id'])

def compatible(old,new):
    """Reject changes to known player rows or team statistics."""
    for k in ('league','season','fixture_id','fixture_start_utc','home_team_id','away_team_id',
              'provider_fixture_ids','teams','scope','regulation_eligible'):
        if old[k]!=new[k]:raise ValueError('MINUTE_REPAIR_BOX_SCOPE_CONFLICT')
    a={player_key(p):p for p in old['players']};b={player_key(p):p for p in new['players']}
    if len(a)!=len(old['players']) or len(b)!=len(new['players']) or a.keys()!=b.keys():
        raise ValueError('MINUTE_REPAIR_PLAYER_IDENTITY_CONFLICT')
    changed=0
    for k,p in a.items():
        try:historical_minutes(p)
        except ValueError:
            historical_minutes(b[k])
            # Only the provider minute display, explicit participation and
            # newly known points may differ for the formerly invalid row.
            allowed={'minutes_display','did_not_play','points'}
            if any(p.get(key)!=b[k].get(key) for key in (p.keys()|b[k].keys())-allowed):
                raise ValueError('MINUTE_REPAIR_PLAYER_SCOPE_CONFLICT')
            if p.get('points') is not None and p['points']!=b[k].get('points'):
                raise ValueError('MINUTE_REPAIR_KNOWN_POINTS_CONFLICT')
            if b[k].get('did_not_play') is True and b[k].get('points') not in (0,None):
                raise ValueError('MINUTE_REPAIR_DNP_POINTS_CONFLICT')
            changed+=1
        else:
            if p!=b[k]:raise ValueError('MINUTE_REPAIR_KNOWN_ROW_CONFLICT')
    if not changed:raise ValueError('MINUTE_REPAIR_NO_INVALID_ROW')
    for team in (new['home_team_id'],new['away_team_id']):
        minutes=[historical_minutes(p) for p in new['players'] if p['team_id']==team]
        if abs(sum(minutes)-240)>3 or sum(m>0 for m in minutes)<6:
            raise ValueError('MINUTE_REPAIR_TEAM_MINUTES_INCOMPLETE')
    return new

def native_flags(receipt,team,player):
    matches=[]
    for t in receipt.get('document',{}).get('boxscore',{}).get('players',[]):
        if t.get('team',{}).get('id')!=team:continue
        for g in t.get('statistics',[]):
            for p in g.get('athletes',[]):
                if p.get('athlete',{}).get('id')==player:
                    stats=dict(zip(g.get('names',[]),p.get('stats',[])))
                    matches.append(dict(minutes=display_value(stats.get('MIN')),points=display_value(stats.get('PTS')),
                        did_not_play=display_value(p.get('didNotPlay')),active=display_value(p.get('active')),
                        starter=display_value(p.get('starter'))))
    return matches[0] if len(matches)==1 else {}

def load_native(folder,row):
    path=local_path(folder/'box-receipts'/(digest(dict(provider=row['provider'],url=url_for(row)))+'.json'))
    if path.stat().st_size>MAX_RECEIPT_BYTES:raise ValueError('MINUTE_REPAIR_RECEIPT_SIZE')
    return json.loads(path.read_bytes())

def repair(root,old,row,err,box_collector,tip):
    root=local_path(root);now=int(time.time())
    if row['provider']!='ESPN' or row['fixture_id']!=old['fixture_id'] or now>=tip-PREMATCH_MINIMUM_LEAD_SECONDS:
        raise err
    # Expose the original native flags without inferring DNP from "--".
    original_native=None
    try:
        raw=load_native(root/'past-boxes',row)
        if digest(normalize_box(row,raw))==digest(old):
            err.detail['native_flags']=native_flags(raw,err.detail['team'],err.detail['player'])
            original_native=raw
    except (OSError,ValueError,KeyError,TypeError):pass
    # Independently reviewed official transfer evidence precedes repeated
    # fetching of an unchanged ESPN ghost row. Exact frozen box only.
    if original_native is not None:
        try:
            from hybrid_engine.rotation_transfer_exclusion import exclude
            repaired=exclude(old,original_native,err)
            if repaired is not None:
                if int(time.time())>=tip-PREMATCH_MINIMUM_LEAD_SECONDS:raise ValueError('TRANSFER_REPAIR_WINDOW_CLOSED')
                pin=digest(repaired)
                publish_json(root/('transfer-recovery-'+pin+'.json'),dict(payload=repaired,sha256=pin))
                return repaired
        except (OSError,ValueError,KeyError,TypeError,AttributeError) as exc:
            from hybrid_engine.sqlite_read_guard import error_reason
            err.detail['transfer_recovery']=error_reason(exc)
    base=local_path(root/'minute-recovery'/digest(old))
    base.mkdir(parents=True,exist_ok=True)
    attempts=sorted(base.glob('attempt-*'))
    if len(attempts)>MAX_ATTEMPTS:raise err
    next_at=0
    for folder in attempts:
        try:
            stamp=int(folder.name.removeprefix('attempt-'))
            if not 0<stamp<=now:raise ValueError('MINUTE_REPAIR_ATTEMPT_CLOCK')
            next_at=max(next_at,stamp+RETRY_SECONDS)
            for p in folder.glob('cooldown-*.json'):
                state=json.loads(p.read_bytes())
                if state.get('provider')=='ESPN' and type(state.get('until_utc')) is int:
                    next_at=max(next_at,state['until_utc'])
            raw=load_native(folder,row)
            new=normalize_box(row,raw)
            if not stamp<=new['source']['observed_at_utc'] or new['source']['observed_at_utc']<=old['source']['observed_at_utc']:
                raise ValueError('MINUTE_REPAIR_NOT_FRESH')
            err.detail['fresh_native_flags']=native_flags(raw,err.detail['team'],err.detail['player'])
            return compatible(old,new)
        except (OSError,ValueError,KeyError,TypeError,AttributeError):continue
    if len(attempts)>=MAX_ATTEMPTS or now<next_at:
        err.detail['recovery']='HOLD_RETRY_LIMIT' if len(attempts)>=MAX_ATTEMPTS else 'HOLD_RECOVERY_COOLDOWN'
        raise err
    folder=base/('attempt-'+str(now))
    try:folder.mkdir(exist_ok=False)
    except FileExistsError:raise err
    try:
        _,report=box_collector([[row]],folder,workers=1,interval=.1)
        if report['failures'] or len(report['games'])!=1:raise ValueError('MINUTE_REPAIR_SOURCE_UNAVAILABLE')
        raw=load_native(folder,row);new=normalize_box(row,raw)
        if (digest(new)!=digest(report['games'][0]) or not now<=new['source']['observed_at_utc']
            or new['source']['observed_at_utc']<=old['source']['observed_at_utc']):raise ValueError('MINUTE_REPAIR_NOT_FRESH')
        err.detail['fresh_native_flags']=native_flags(raw,err.detail['team'],err.detail['player'])
        repaired=compatible(old,new)
        if int(time.time())>=tip-PREMATCH_MINIMUM_LEAD_SECONDS:raise ValueError('MINUTE_REPAIR_WINDOW_CLOSED')
        return repaired
    except (OSError,ValueError,KeyError,TypeError,AttributeError) as exc:
        from hybrid_engine.sqlite_read_guard import error_reason
        err.detail['recovery']=error_reason(exc)
        raise err from exc
