"""Exact, reviewed historical transfer exclusion. Not a generic DNP heuristic.

Official public source review is a separate evidence class, not a native
HTTP attestation. No forecast or original ESPN document is overwritten.
"""
import json
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo
from core.team_identity import digest
from hybrid_engine.player_minutes import historical_minutes

def registry():
    data=json.loads(Path(__file__).with_name('rotation_transfer_evidence.json').read_text(encoding='utf-8'))
    if data['format']!='REVIEWED_HISTORICAL_TRANSFER_EXCLUSION_V1':raise ValueError('TRANSFER_REGISTRY_FORMAT')
    return data['entries']

def exclude(old,raw,err,entries=None):
    from hybrid_engine.rotation_minute_recovery import native_flags
    entries=registry() if entries is None else entries
    choices=[e for e in entries if e['fixture_id']==old['fixture_id'] and e['player_id']==err.detail['player']
             and e['old_team_id']==err.detail['team'] and old['provider_fixture_ids']==[e['provider_event']]]
    if not choices:return None
    if len(choices)!=1:raise ValueError('TRANSFER_EVIDENCE_AMBIGUOUS')
    e=choices[0]
    date=datetime.fromtimestamp(old['fixture_start_utc'],ZoneInfo('America/New_York')).date().isoformat()
    if not (old['league']==e['league']=='NBA' and old['season']==e['season']
        and digest(old).startswith(e['original_box_sha256_prefix'])
        and len(e['original_box_sha256_prefix'])>=16
        and old['regulation_eligible'] is True and old['scope']=='FINAL_WITH_OT'
        and old['home_team_id']==e['opponent_id'] and old['away_team_id']==e['old_team_id']
        and old['teams']['home']['points']==e['home_points'] and old['teams']['away']['points']==e['away_points']
        and e['trade_date']<date==e['historical_game_date_et']<=e['review_date']
        and e['new_team_id'] not in (old['home_team_id'],old['away_team_id'])
        and e['finding']=='TRADED_BEFORE_HISTORICAL_GAME_PLAYED_FOR_OTHER_TEAM_SAME_DATE'
        and e['method']=='HUMAN_REVIEWED_PUBLIC_SOURCES_NOT_NATIVE_HTTP_REPLAY'):
        raise ValueError('TRANSFER_EVIDENCE_SCOPE_CONFLICT')
    if native_flags(raw,e['old_team_id'],e['player_id'])!=dict(minutes="'--'",points="'0'",did_not_play='False',active='False',starter='False'):
        raise ValueError('TRANSFER_NATIVE_FLAGS_CONFLICT')
    names=[]
    for t in raw['document']['boxscore']['players']:
        if t['team']['id']!=e['old_team_id']:continue
        for g in t['statistics']:
            for p in g['athletes']:
                a=p['athlete']
                if a['id']==e['player_id']:
                    names.append(a.get('displayName') or a.get('fullName'))
    if names!=[e['player_name']]:raise ValueError('TRANSFER_NATIVE_PLAYER_NAME_CONFLICT')
    matches=[p for p in old['players'] if p['team_id']==e['old_team_id'] and p['player_id']==e['player_id']]
    if len(matches)!=1:raise ValueError('TRANSFER_PLAYER_ROW_CONFLICT')
    p=matches[0]
    if (p['minutes_display']!='--' or p['points']!=0 or p['did_not_play'] is not False
        or p['historical_starter'] is not False):raise ValueError('TRANSFER_ROW_STATE_CONFLICT')
    # Exclude only the wrong-team ghost row. Never create a fake DNP or zero minute.
    new=dict(old,players=[v for v in old['players'] if v is not p])
    if len(new['players'])!=len(old['players'])-1:raise ValueError('TRANSFER_EXCLUSION_COUNT')
    for team,side in ((new['home_team_id'],'home'),(new['away_team_id'],'away')):
        rows=[v for v in new['players'] if v['team_id']==team]
        if len({v['player_id'] for v in rows})!=len(rows):raise ValueError('TRANSFER_DUPLICATE_PLAYER')
        mins=[historical_minutes(v) for v in rows]
        if abs(sum(mins)-240)>3 or sum(m>0 for m in mins)<6:raise ValueError('TRANSFER_TEAM_MINUTES_INCOMPLETE')
        if any(type(v.get('points')) is not int for v in rows if v['did_not_play'] is not True):
            raise ValueError('TRANSFER_PLAYER_POINTS_MISSING')
        if sum(v.get('points') or 0 for v in rows)!=new['teams'][side]['points']:
            raise ValueError('TRANSFER_TEAM_POINTS_CONFLICT')
    new['reviewed_transfer_exclusion']=dict(evidence=e,evidence_sha256=digest(e),
        original_box_sha256=digest(old),original_native_document_sha256=raw['document_sha256'],
        excluded_player_id=p['player_id'],excluded_team_id=p['team_id'],kind='EXCLUDED_WRONG_TEAM_ROW_NOT_IMPUTED')
    return new
