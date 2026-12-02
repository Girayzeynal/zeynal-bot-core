"""European player-minute association candidate. Never a confirmed lineup.
Only observed regulation boxes and pinned season registration; 40/200 rules.
The paired estimate can be applied once to V5 when its registration and box evidence is admitted. It is not verified availability or calibrated performance.
"""
from collections import Counter,defaultdict
import math
import numpy as np
from core.team_identity import digest
from hybrid_engine.availability import effective_box_time
from hybrid_engine.data import Abstain,STRICT,available_at,regulation
from hybrid_engine.boxes import checked_stats
from hybrid_engine.player_minutes import capped_rotation
from hybrid_engine.rotation_efficiency import ridge,POLICY

SIDES=('home','away')
DURATION=40
TEAM_MINUTES=200
MIN_HISTORY=6
MIN_RETAINED=.85


def exact_minutes(box,side):
    team=box[side+'_team_id'];out={}
    for p in box['players']:
        if p.get('side')!=side:continue
        pid=p['player_id'];seconds=p.get('seconds_played')
        if (p.get('team_id')!=team or not isinstance(pid,str) or not pid or pid in out
            or p.get('data_kind')!='POSTGAME_ACTUAL_NOT_PREMATCH_LINEUP'
            or type(seconds) is not int or not 0<=seconds<=2400):
            raise ValueError('EURO_PLAYER_BOX_ID_OR_SECONDS')
        out[pid]=seconds/60
    if not 5<=len(out)<=30 or abs(sum(out.values())-TEAM_MINUTES)>1/6 or sum(v>0 for v in out.values())<6:
        raise ValueError('EURO_PLAYER_BOX_MINUTES_NOT_200')
    return out


def euro_rotation(weights):
    # capped_rotation is a dimensionless proportional allocation when all
    # duration/cap units scale together. 240/48 -> 200/40, exactly five players.
    values=np.asarray(capped_rotation(weights),dtype=float)*(DURATION/48)
    if (not np.isfinite(values).all() or abs(values.sum()-TEAM_MINUTES)>1e-7
        or np.any(values<0) or np.any(values>DURATION+1e-8) or np.count_nonzero(values>0)<6):
        raise ValueError('EURO_ROTATION_CONSERVATION')
    return values.tolist()


def candidate(cut,registration,participation=None,*,allow_official_out=False,require_verified_reports=False):
    target=cut.target;now=cut.cutoff_utc
    if target['league'] not in ('EuroLeague','EuroCup') or not registration:
        raise Abstain('EURO_REGISTRATION_UNAVAILABLE')
    if (any(registration.get(k)!=target[k] for k in ('league','season','fixture_id'))
        or registration.get('scope')!='SEASON_REGISTRATION_NOT_MATCH_AVAILABILITY'):
        raise ValueError('EURO_REGISTRATION_TARGET')
    directories={}
    for side in SIDES:
        x=registration['teams'][side];ids=x['players']
        if (x['team_id']!=target[side+'_team_id'] or not 6<=len(ids)<=30
            or len(set(ids))!=len(ids) or any(not isinstance(p,str) or not p for p in ids)
            or not 0<x['observed_at_utc']<=x['ingested_at_utc']<=now
            or now-x['observed_at_utc']>3600):
            raise Abstain('EURO_DIRECTORY_IDENTITY_OR_AGE')
        directories[side]=set(ids)
    if directories['home']&directories['away']:raise ValueError('EURO_SHARED_REGISTERED_PLAYER')
    games={}
    for row in cut.history:
        b=row.get('box')
        if (not b or row['league']!=target['league'] or row['season']!=target['season']
            or row['fixture_id']==target['fixture_id'] or not row['fixture_start_utc']<effective_box_time(b)<=now
            or available_at(row,STRICT)>now or not b['regulation_eligible']
            or any(b[k]!=row[k] for k in ('league','season','fixture_id','fixture_start_utc','home_team_id','away_team_id'))
            or digest(b['source'])!=b['source_digest']):continue
        try:
            if [b['teams'][s]['points'] for s in SIDES]!=regulation(row):continue
            stats=[checked_stats(b['teams'][s]) for s in SIDES]
            if any(stats[i]!=b['teams'][s] for i,s in enumerate(SIDES)):continue
            minutes={s:exact_minutes(b,s) for s in SIDES}
            if set(minutes['home'])&set(minutes['away']):continue
            pace=sum(x['possessions_estimate'] for x in stats)/2
            if not math.isfinite(pace) or pace<=0:continue
        except (ValueError,KeyError,TypeError):continue
        games[row['fixture_id']]=dict(fixture_id=row['fixture_id'],fixture_start_utc=row['fixture_start_utc'],
            home_team_id=row['home_team_id'],away_team_id=row['away_team_id'],minutes=minutes,
            pace=pace,ratings=[100*x['points']/pace for x in stats],source_sha256=b['source_digest'])
    games=sorted(games.values(),key=lambda g:(g['fixture_start_utc'],g['fixture_id']))
    if not games:raise Abstain('EURO_NO_COMPLETE_PAST_PLAYER_BOXES')
    rotations={};coverage={};unknown={};history_counts={};history_fixture_ids={}
    for side in SIDES:
        team=target[side+'_team_id']
        recent=[g for g in games if team in (g['home_team_id'],g['away_team_id'])][-MIN_HISTORY:]
        if len(recent)<MIN_HISTORY or now-recent[-1]['fixture_start_utc']>21*86400:
            raise Abstain('EURO_INSUFFICIENT_RECENT_TEAM_MINUTES')
        totals=defaultdict(float)
        for g in recent:
            own='home' if g['home_team_id']==team else 'away'
            for pid,m in g['minutes'][own].items():totals[pid]+=m/len(recent)
        ids=sorted(p for p in directories[side] if totals[p]>0)
        retained=sum(totals[p] for p in ids)/sum(totals.values())
        if retained<MIN_RETAINED or len(ids)<6:raise Abstain('EURO_INSUFFICIENT_REGISTERED_ROTATION_COVERAGE')
        rotations[side]=dict(zip(ids,euro_rotation([totals[p] for p in ids])))
        coverage[side]=retained
        unknown[side]=sorted(directories[side]-set(ids))
        history_counts[side]=len(recent)
        history_fixture_ids[side]=[g['fixture_id'] for g in recent]
    teams=sorted({g[s+'_team_id'] for g in games for s in SIDES})
    counts=Counter(p for g in games for r in g['minutes'].values() for p,m in r.items() if m>0)
    players=sorted(sorted(counts,key=lambda p:(-counts[p],p))[:240])
    ix={t:i for i,t in enumerate(teams)};pix={p:i for i,p in enumerate(players)}
    if any(not set(rotations[s])<=set(pix) for s in SIDES):
        raise Abstain('EURO_HISTORICAL_ROTATION_PLAYER_NOT_IN_FIT')
    n,m=len(teams),len(players);width=1+2*n
    def vector(h,a,own,other,home):
        x=np.zeros(width+2*m);x[0]=int(home);x[1+ix[h]]=1;x[1+n+ix[a]]=1
        for offset,rotation in ((width,own),(width+m,other)):
            for p,minutes in rotation.items():
                if p in pix:x[offset+pix[p]]=minutes/DURATION
        return x
    x=[];y=[];xp=[];yp=[]
    for g in games:
        h,a=(g[s+'_team_id'] for s in SIDES);r,q=(g['minutes'][s] for s in SIDES)
        v,w=vector(h,a,r,q,True),vector(a,h,q,r,False)
        x.extend((v,w));y.extend(g['ratings']);xp.append((v+w)/2);yp.append(g['pace'])
    x=np.asarray(x);xp=np.asarray(xp);y=np.asarray(y);yp=np.asarray(yp)
    h,a=(target[s+'_team_id'] for s in SIDES);r,q=(rotations[s] for s in SIDES)
    v,w=vector(h,a,r,q,True),vector(a,h,q,r,False)
    def fit_pair(include):
        k=width+2*m if include else width
        ps=np.r_[1.,np.full(2*n,POLICY['pace_prior_team']),np.full(2*m,POLICY['pace_prior_player'])][:k]
        rs=np.r_[3.,np.full(2*n,POLICY['rating_prior_team']),np.full(2*m,POLICY['rating_prior_player'])][:k]
        return k,ridge(xp[:,:k],yp,ps),ridge(x[:,:k],y,rs)
    def predict_pair(fitted,v,w):
        k,pf,rf=fitted
        pace=float(pf['center']+np.dot((v[:k]+w[:k])/2,pf['coefficients']))
        ratings=np.asarray([rf['center']+np.dot(z[:k],rf['coefficients']) for z in (v,w)])
        score=pace*ratings/100
        if not np.isfinite(score).all() or not 0<pace<=150 or np.any(score<=0):
            raise Abstain('EURO_PLAYER_SCORE_INVALID')
        return score
    fitted=fit_pair(True)
    control=predict_pair(fit_pair(False),v,w);player=predict_pair(fitted,v,w)
    cases=[];official_out={s:set() for s in SIDES};official_evidence=[]
    historical_rotations={s:dict(rotations[s]) for s in SIDES};historical_player=player.copy()
    if participation is not None:
        # Optional news cannot invalidate a valid historical rotation. Refuse
        # the entire unbound packet and retain the same fitted primary score.
        if (not isinstance(participation,dict)
            or str(participation.get('league','')).upper()!=str(target['league']).upper()
            or any(participation.get(k)!=target[k] for k in ('fixture_id','season','fixture_start_utc','home_team_id','away_team_id'))
            or participation.get('asof_utc')!=now or participation.get('actual_participation_verified') is not False
            or participation.get('availability_probability') is not None
            or participation.get('model_input')!='CONDITIONAL_SENSITIVITY_ONLY'
            or not isinstance(participation.get('players'),list)
            or not isinstance(participation.get('source_rows'),list)
            or not isinstance(participation.get('status'),str)):
            participation=dict(status='EURO_PARTICIPATION_CONTEXT_REFUSED',source_rows=[],players=[],
                actual_participation_verified=False,availability_probability=None,model_input='CONDITIONAL_SENSITIVITY_ONLY')
        for item in participation.get('players',[]):
            if not isinstance(item,dict):continue
            side=item.get('side');pid=item.get('player_id')
            if not isinstance(pid,str) or item.get('resolved_status') not in ('OUT','QUESTIONABLE','CONFLICT'):continue
            evidence=item.get('evidence_sha256')
            if not isinstance(evidence,str) or len(evidence)!=64 or any(c not in '0123456789abcdef' for c in evidence):continue
            if (side not in SIDES or item.get('team_id')!=target[side+'_team_id']
                or pid not in directories[side] or item.get('availability_probability') is not None
                or item.get('actual_participation_verified') is not False or item.get('reported_absence_candidate') is not True):continue
            # A hash-looking string is not evidence. Require the linked rows,
            # their exact fixture/clock identity and the same resolved status.
            reports=[r for r in participation['source_rows'] if isinstance(r,dict) and
                r.get('side')==side and r.get('player_id')==pid]
            try:
                if not reports or any(
                    str(r.get('league','')).upper()!=str(target['league']).upper()
                    or any(r.get(k)!=target[k] for k in ('fixture_id','season','fixture_start_utc','home_team_id','away_team_id'))
                    or r.get('team_id')!=target[side+'_team_id']
                    or r.get('actual_participation_verified') is not False
                    or r.get('availability_probability') is not None
                    or r.get('reported_status') not in ('OUT','QUESTIONABLE','CLEARED')
                    or type(r.get('priority')) is not int or not isinstance(r.get('source'),str)
                    or any(type(r.get(k)) is not int for k in ('observed_at_utc','ingested_at_utc'))
                    or not 0<r['observed_at_utc']<=r['ingested_at_utc']<=now
                    or now-r['observed_at_utc']>1800 for r in reports):continue
                reports.sort(key=lambda r:(r['priority'],-r['ingested_at_utc'],r['source']))
                statuses={r['reported_status'] for r in reports}
                if (digest(reports)!=evidence or not statuses & {'OUT','QUESTIONABLE'}
                    or item['resolved_status']!=('CONFLICT' if len(statuses)>1 else reports[0]['reported_status'])):continue
            except (ValueError,KeyError,TypeError,OverflowError):continue
            # A publisher's explicit match-specific OUT is not proof of actual
            # appearance. Only exact official, timely, unanimous OUT can be selected.
            if (statuses=={'OUT'} and item.get('official_match_out_candidate') is True
                and type(participation.get('native_round')) is int):
                eligible=[r for r in reports if r.get('priority')==0 and r.get('source_http_status')==200
                    and r.get('source_round')==participation['native_round']
                    and type(r.get('source_published_at_utc')) is int
                    and 0<=r['observed_at_utc']-r['source_published_at_utc']<=48*3600
                    and isinstance(r.get('source_document_sha256'),str)
                    and len(r['source_document_sha256'])==64
                    and all(c in '0123456789abcdef' for c in r['source_document_sha256'])
                    and ((r['source']=='OFFICIAL_LEAGUE' and r.get('source_kind')=='OFFICIAL_LEAGUE'
                          and isinstance(r.get('source_url'),str)
                          and (r.get('source_url')=='https://www.euroleaguebasketball.net/en/euroleague/injury-report/'
                               or (require_verified_reports and r.get('official_report_verified') is True
                                   and r['source_url'].startswith('https://www.euroleaguebasketball.net/')))
                          and r.get('source_scope')=='ROUND_REPORT_MATCHED_NOT_LINEUP')
                         or (r['source'].startswith(('euroleague_','eurocup_')) and r.get('source_kind')=='OFFICIAL_CLUB_INDEX'
                             and isinstance(r.get('source_url'),str) and r['source_url'].startswith('https://')
                             and r.get('source_scope')=='OFFICIAL_CLUB_MATCH_OUT_REPORTED'))]
                if require_verified_reports:
                    pins=participation.get('archive_receipt_pins')
                    eligible=[r for r in eligible if isinstance(pins,list)
                        and r.get('source_receipt_sha256') in pins
                        and r.get('official_report_verified') is True
                        and r.get('player_identity_verified') is True
                        and r.get('fixture_scope_verified') is True
                        and r.get('publication_time_verified') is True]
                if eligible and pid in rotations[side]:
                    official_out[side].add(pid)
                    official_evidence.append(dict(side=side,player_id=pid,player_name=item.get('player_name'),
                        evidence_sha256=evidence,source_rows=eligible))
            case=dict(side=side,player_id=pid,player_name=item.get('player_name'),reported_status=item['resolved_status'],
                      evidence_sha256=item['evidence_sha256'],assumption='PLAYER_ABSENT_HYPOTHESIS',
                      availability_probability=None,primary_changed=False,
                      active_for_primary_score=False,rotation_policy='ABSENT_HYPOTHESIS_ONLY')
            original=rotations[side]
            if pid not in original:
                cases.append(dict(case,status='NO_POSITIVE_HISTORICAL_MINUTES'));continue
            try:
                ids=sorted(p for p in original if p!=pid)
                replacement=dict(zip(ids,euro_rotation([original[p] for p in ids])))
                alternate=dict(rotations);alternate[side]=replacement
                rr,qq=(alternate[s] for s in SIDES)
                score=predict_pair(fitted,vector(h,a,rr,qq,True),vector(a,h,qq,rr,False))
                cases.append(dict(case,status='CONDITIONAL_ONLY',expected_minutes=dict(replacement,**{pid:0.}),
                    score_delta_from_selected=dict(zip(SIDES,map(float,score-player)))))
            except (Abstain,ValueError,np.linalg.LinAlgError):
                cases.append(dict(case,status='INSUFFICIENT_KNOWN_REPLACEMENT_ROTATION'))
    applied=False;out_status='NO_ADMITTED_OFFICIAL_MATCH_OUT';joint=None
    if any(official_out.values()):
        try:
            alternate={}
            for side in SIDES:
                ids=sorted(set(rotations[side])-official_out[side])
                if len(ids)<6 or not (set(ids)|official_out[side])<=set(pix):
                    raise Abstain('EURO_OUT_REPLACEMENT_UNSUPPORTED_BY_FIT')
                alternate[side]=dict(zip(ids,euro_rotation([rotations[side][pid] for pid in ids])))
                alternate[side].update({pid:0. for pid in sorted(official_out[side])})
            for side in SIDES:
                if len([m for m in alternate[side].values() if m>0])<6 or any(not 0<=m<=DURATION+1e-8 for m in alternate[side].values()) or abs(sum(alternate[side].values())-TEAM_MINUTES)>1e-7:
                    raise Abstain('EURO_OUT_ROTATION_CONSERVATION')
            rr,qq=(alternate[s] for s in SIDES)
            selected=predict_pair(fitted,vector(h,a,rr,qq,True),vector(a,h,qq,rr,False))
            joint=dict(expected_minutes=alternate,score=dict(zip(SIDES,map(float,selected))),
                score_delta=dict(zip(SIDES,map(float,selected-historical_player))),
                excluded_player_ids={s:sorted(official_out[s]) for s in SIDES},evidence=official_evidence,
                valid_until_utc=min([r['observed_at_utc']+1800 for e in official_evidence for r in e['source_rows']]
                    +[r['source_published_at_utc']+48*3600 for e in official_evidence for r in e['source_rows']]
                    +[registration['teams'][s]['observed_at_utc']+3600 for s in SIDES]))
            out_status='OFFICIAL_OUT_JOINT_SHADOW_READY'
            if allow_official_out is True:
                rotations=alternate;player=selected;applied=True
                out_status='OFFICIAL_OUT_JOINT_APPLIED_NOT_CALIBRATED'
        except (Abstain,ValueError,KeyError,TypeError,np.linalg.LinAlgError):
            out_status='OFFICIAL_OUT_JOINT_ROTATION_REFUSED'
    s0=dict(zip(SIDES,map(float,control)));s1=dict(zip(SIDES,map(float,historical_player)))
    s2=joint['score'] if joint is not None else None
    return dict(participation=participation,participation_scenarios=cases,
        paired_score_models=dict(S0_team_control=s0,S1_historical_rotation=s1,S2_official_out_rotation=s2,
            delta_historical={s:s1[s]-s0[s] for s in SIDES},
            delta_injury={s:s2[s]-s1[s] for s in SIDES} if s2 is not None else None,
            delta_total={s:s2[s]-s0[s] for s in SIDES} if s2 is not None else None),
        verified_report_gate_required=require_verified_reports is True,
        historical_expected_minutes=historical_rotations,
        historical_player_model=dict(zip(SIDES,map(float,historical_player))),
        official_out_status=out_status,official_out_joint=joint,official_out_opt_in=allow_official_out is True,
        primary_rotation_policy='OFFICIAL_OUT_JOINT_ROTATION' if applied else 'HISTORICAL_MINUTE_REFERENCE',
        secondary_rotation_policy='ABSENT_HYPOTHESIS_ONLY',
        participation_changes_primary=applied,status='EURO_CONDITIONAL_PLAYER_SHADOW_NOT_CALIBRATED',active_for_primary_score=False,
        duration_minutes=DURATION,minutes_total={s:sum(rotations[s].values()) for s in SIDES},
        expected_minutes=rotations,registered_minute_coverage=coverage,
        unknown_current_minutes_player_ids=unknown,history_games=history_counts,history_fixture_ids=history_fixture_ids,
        training_games=len(games),training_box_pins=[dict(fixture_id=g['fixture_id'],source_sha256=g['source_sha256']) for g in games],
        training_sha256=digest(games),registration=registration,
        team_control=dict(zip(SIDES,map(float,control))),player_model=dict(zip(SIDES,map(float,player))),
        player_delta=dict(zip(SIDES,map(float,player-control))),
        lineup_verified=False,injury_status_verified=False,availability_probability=None,
        rotation_input_kind='CONDITIONAL_REGISTERED_HISTORICAL_MINUTE_PRIOR',calibration_status='NOT_CALIBRATED')


def attach(primary,result):
    """Same original primary score, signed candidate difference only once.
    No probability or market recommendation generated from this point shadow.
    """
    candidate_quarters={}
    for s in SIDES:
        raw=np.asarray(primary['quarters'][s],dtype=float);delta=result['player_delta'][s]
        after=raw+raw/raw.sum()*delta
        if not np.isfinite(after).all() or np.any(after<0):raise Abstain('EURO_SHADOW_INVALID_QUARTERS')
        candidate_quarters[s]=after.tolist()
    scores={s:sum(candidate_quarters[s]) for s in SIDES}
    return dict(result,shadow_quarters=candidate_quarters,shadow_score=dict(scores,total=sum(scores.values())),
                primary_score={s:primary[s] for s in SIDES},primary_unchanged=True)
