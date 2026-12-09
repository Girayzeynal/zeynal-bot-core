"""Fit only genuinely archived prematch rotations, never target box-score minutes."""
from hybrid_engine.data import STRICT,Abstain,available_at
from hybrid_engine.models import HierarchicalStrength
from hybrid_engine.player_minutes import MinutesArchive,validate_minutes
from hybrid_engine.player_inputs import validate_witness


def paired_player(cut,cohort,directory):
    if cut.target['league']!='NBA':
        raise Abstain('NATIVE_EURO_MINUTE_WITNESS_NOT_CONNECTED')
    folder=directory/'minutes'
    if not folder.is_dir():
        raise Abstain('NO_PROSPECTIVE_MINUTE_ARCHIVE')
    now=cut.cutoff_utc
    publications={p['projection']['payload']['fixture_id']:p for p in MinutesArchive(folder).first()
        if p['projection']['payload']['season']==cut.target['season']
        and p['first_archived_at_utc']<=now}
    target=publications.get(cut.target['fixture_id'])
    if target is None:
        raise Abstain('NO_MATCHED_PREMATCH_ROTATION')
    current=validate_minutes(target['projection'],asof_utc=now,fixture=cut.target)
    validate_witness(target,directory)
    if now-current['generated_at_utc']>3600:
        raise Abstain('STALE_PREMATCH_ROTATION')
    rows=[];exposures={};support={}
    for row in cut.history:
        if row['fixture_id']==cut.target['fixture_id'] or available_at(row,STRICT)>now:
            raise ValueError('PLAYER_TRAINING_CUTOFF')
        publication=publications.get(row['fixture_id'])
        if publication is None:continue
        p=validate_minutes(publication['projection'],asof_utc=now,fixture=row)
        validate_witness(publication,directory)
        rows.append(row)
        exposures[row['fixture_id']]={k:p[k] for k in ('observed_at_utc','ingested_at_utc','home','away')}
        for side in ('home','away'):
            team=row[side+'_team_id']
            for player in p[side]:
                support.setdefault((team,player['player_id']),[]).append(player['expected_minutes'])
    if len(rows)<2:
        raise Abstain('NO_IDENTIFIABLE_PAIRED_PLAYER_TRAINING')
    # No arbitrary 100-game waiting rule: require real variation and overlap
    # for the specific rotations; a constant or unseen exposure is not learned.
    for side in ('home','away'):
        for player in current[side]:
            values=support.get((current[side+'_team_id'],player['player_id']),[])
            minutes=player['expected_minutes']
            if minutes==0 and not values:continue
            if not values or max(values)-min(values)<1e-6 or not min(values)-1e-6<=minutes<=max(values)+1e-6:
                raise Abstain('PLAYER_EXPOSURE_VARIATION_OR_OVERLAP_MISSING')
    control=HierarchicalStrength(minimum_games=2).fit(rows,cutoff_utc=now,mode=STRICT)
    fitted=HierarchicalStrength(minimum_games=2).fit(rows,cutoff_utc=now,mode=STRICT,projected_exposures=exposures)
    if not fitted.players:raise Abstain('NO_PLAYER_COEFFICIENTS_FITTED')
    baseline=control.predict(cut,method='RQMC_HALTON',bounded_workspace=True)
    mc=fitted.predict(cut,method='MC',projected_exposure=current,bounded_workspace=True)
    qmc=fitted.predict(cut,method='RQMC_HALTON',projected_exposure=current,bounded_workspace=True)
    return dict(status='PAIRED_PLAYER_MODEL_COMPUTED_NOT_EMPIRICALLY_SELECTED',
        active_for_primary_score=False,training_games=len(rows),
        minutes_sha256=target['projection']['sha256'],minutes_total={s:sum(p['expected_minutes'] for p in current[s]) for s in ('home','away')},
        training_digest=fitted.training_digest,baseline=baseline.summary(),mc=mc.summary(),prediction=qmc.summary(),
        player_delta=dict(home=float(qmc.scores[0]-baseline.scores[0]),away=float(qmc.scores[1]-baseline.scores[1])),
        effect_scope='JOINT_TEAM_AND_OWN_PLAYER_SCORING_COEFFICIENTS_NOT_CAUSAL_DEFENSE',
        availability_probability=None,calibration_status='NOT_CALIBRATED')


def observed_rotation_inputs(report,catalogs,receipts,reviewer):
    """Collect native preforecast sources, not a fabricated archived prediction.
    The existing rotation API's original_snapshot_sha256 field is a context
    pin here; it is NOT published into the prospective forecast archive.
    """
    import json,time
    from core.team_identity import digest
    from historical_research import historical_rows
    from hybrid_engine.boxes import normalize_box,url_for
    from hybrid_engine.current_roster import PREFIX,roster_ids
    from hybrid_engine.conditional_rotation import conditional_rotation
    from hybrid_engine.player_minutes import projection
    g=report['fixture'];now=int(time.time())
    if report['league']!='NBA' or now>=g['start_ts_utc']:
        raise Abstain('NBA_PREMATCH_ROTATION_REQUIRED')
    by_url={r['source_url']:r for r in receipts}
    boxes={}
    for versions in historical_rows([(c,c['sha256']) for c in catalogs]):
        for row in versions:
            if row['fixture_id']==g['canonical_id'] or row['fixture_start_utc']>=now or available_at(row,STRICT)>now:continue
            try:
                receipt=by_url.get(url_for(row))
                if receipt is not None and receipt['ingested_at_utc']<=now:
                    box=normalize_box(row,receipt)
                    if box['regulation_eligible']:boxes[box['fixture_id']]=box
            except (ValueError,KeyError,TypeError):continue
    if any(sum(report[s]['provider_id'] in (b['home_team_id'],b['away_team_id']) for b in boxes.values())<6
           for s in ('home','away')):
        raise Abstain('INSUFFICIENT_NATIVE_ROTATION_HISTORY')
    ctx=dict(league='NBA',season=report['season_id'],fixture_id=g['canonical_id'],
        provider_fixture_ids=g['provider_fixture_ids'],fixture_start_utc=g['start_ts_utc'],
        prediction_generated_at_utc=None,home=report['home'],away=report['away'],
        source_probe=True,context_kind='PREFORECAST_SOURCE_BINDING_NOT_ARCHIVED_PREDICTION')
    ctx['original_snapshot_sha256']=digest(ctx)
    review=reviewer.review(ctx)
    if review.get('status')!='CURRENT_SOURCE_OBSERVATIONS':
        raise Abstain('CURRENT_ROSTER_SOURCE_REVIEW_UNAVAILABLE')
    directories={};deadline=time.monotonic()+15
    for side in ('home','away'):
        team=ctx[side]
        receipt=reviewer._get(PREFIX+'teams/'+team['provider_id']+'/roster?season='+ctx['season'][-4:],deadline)
        raw=json.loads(receipt['body'])
        ids=roster_ids(raw,dict(id=team['provider_id'],name=team['official_name']),ctx['season'])
        if len(ids)!=len(raw['athletes']):raise Abstain('AMBIGUOUS_PLAYER_DIRECTORY')
        directories[side]=dict(team_id=team['provider_id'],season=ctx['season'],players=sorted(ids.values()),
            observed_at_utc=receipt['observed_at_utc'],source_sha256=receipt['body_sha256'])
    now=int(time.time())
    scenarios=conditional_rotation(ctx,review,directories,list(boxes.values()),now=now)
    minutes=None;reason=None
    try:
        minutes=projection(ctx,review,directories,list(boxes.values()),generated_at_utc=now)
    except (Abstain,ValueError,KeyError,TypeError) as exc:
        reason=str(exc) if isinstance(exc,Abstain) else 'MINUTE_PROJECTION_INVALID'
    return dict(context=ctx,review=review,rosters=directories,scenarios=scenarios,minutes=minutes,
        minute_reason=reason,generated_at_utc=now,valid_until_utc=review['valid_until_utc'],
        box_pins=sorted(digest(b) for b in boxes.values()))


def rotation_score_delta(cut,cohort,inputs):
    """Fit existing own/opponent player exposure design on historical boxes.
    Compare a same-cohort team-only control, historical player rotation,
    and selected rotation. Unknown availability stays conditional.
    """
    import numpy as np
    from collections import Counter
    from core.team_identity import digest
    from hybrid_engine.rotation_efficiency import training_rows,design,ridge,POLICY
    from hybrid_engine.player_minutes import capped_rotation,nba_participation_gate,checked_scenario_minutes
    if not inputs or not inputs['generated_at_utc']<=cut.cutoff_utc<inputs['valid_until_utc']:
        raise Abstain('CURRENT_ROTATION_INPUT_EXPIRED')
    ctx=inputs['context'];review=inputs['review']
    if ctx['fixture_id']!=cut.target['fixture_id'] or ctx['season']!=cut.target['season']:
        raise ValueError('PREFORECAST_ROTATION_TARGET_MISMATCH')
    if cut.target['league']!='NBA' or review.get('status')!='CURRENT_SOURCE_OBSERVATIONS':
        raise Abstain('CURRENT_NBA_ROTATION_REVIEW_REQUIRED')
    games,excluded=training_rows(cohort,cut.cutoff_utc)
    games=[g for g in games if g['season']==cut.target['season'] and g['fixture_id']!=cut.target['fixture_id']]
    if len(games)<2:raise Abstain('INSUFFICIENT_VERIFIED_PLAYER_BOX_PAIRS')
    if any(sum(cut.target[s+'_team_id'] in (g['home_team_id'],g['away_team_id']) for g in games)<6 for s in ('home','away')):
        raise Abstain('INSUFFICIENT_MATCHED_TEAM_PLAYER_HISTORY')
    teams=sorted({g[s+'_team_id'] for g in games for s in ('home','away')})
    counts=Counter(p for g in games for r in g['minutes'].values() for p,v in r.items() if v>0)
    players=sorted(sorted(counts,key=lambda p:(-counts[p],p))[:POLICY['maximum_players']])
    n,m=len(teams),len(players);x=[];y=[];xp=[];yp=[]
    for g in games:
        a,b=(g[s+'_team_id'] for s in ('home','away'))
        h,v=(g['minutes'][s] for s in ('home','away'))
        pair=[design(teams,players,a,b,h,v,True),design(teams,players,b,a,v,h,False)]
        x.extend(pair);y.extend(g['ratings']);xp.append((pair[0]+pair[1])/2);yp.append(g['pace'])
    pfit=ridge(np.asarray(xp),np.asarray(yp),np.r_[1.,np.full(2*n,POLICY['pace_prior_team']),np.full(2*m,POLICY['pace_prior_player'])])
    rfit=ridge(np.asarray(x),np.asarray(y),np.r_[3.,np.full(2*n,POLICY['rating_prior_team']),np.full(2*m,POLICY['rating_prior_player'])])
    width=1+2*n
    control_p=ridge(np.asarray(xp)[:,:width],np.asarray(yp),np.r_[1.,np.full(2*n,POLICY['pace_prior_team'])])
    control_r=ridge(np.asarray(x)[:,:width],np.asarray(y),np.r_[3.,np.full(2*n,POLICY['rating_prior_team'])])
    a,b=(cut.target[s+'_team_id'] for s in ('home','away'))
    def predict(rotations,*,control=False):
        if set(rotations[0])&set(rotations[1]):raise Abstain('SAME_PLAYER_ON_BOTH_CURRENT_TEAMS')
        # The ridge design already omits unseen terms. Treat these terms as
        # neutral population priors, not zero actual playing ability.
        # Do not discard learned player effects because one player is unseen.
        if not control and any(sum(v for pid,v in r.items() if pid in players)<=0 for r in rotations):
            raise Abstain('NO_REPRESENTED_ROTATION_MINUTES')
        v=design(teams,players,a,b,*rotations,True)
        w=design(teams,players,b,a,rotations[1],rotations[0],False)
        pf,rf=pfit,rfit
        if control:v,w,pf,rf=v[:width],w[:width],control_p,control_r
        pace=float(pf['center']+np.dot((v+w)/2,pf['coefficients']))
        rating=np.array([rf['center']+np.dot(i,rf['coefficients']) for i in (v,w)])
        scores=pace*rating/100
        if not 50<=pace<=150 or not np.all((rating>=50)&(rating<=180)) or not np.isfinite(scores).all():
            raise Abstain('INVALID_PLAYER_SCORE')
        return scores,pace,rating
    sides=('home','away')
    rotations=inputs['scenarios']['teams']
    # Retain every directory ID. Unseen players get no allocated historical
    # role (not a DNP inference); the missing support is explicitly reported.
    # Current production packets carry an explicit roster directory. Older
    # archived/synthetic rotation inputs may predate that envelope; retain
    # their complete baseline key set rather than failing or dropping players.
    directories=inputs.get('rosters') or {}
    base=[]
    for s in sides:
        players_for_side=(directories.get(s) or {}).get('players')
        if not isinstance(players_for_side,(list,tuple)):
            players_for_side=sorted(rotations[s]['baseline_hypothetical_minutes'])
        base.append({pid:rotations[s]['baseline_hypothetical_minutes'].get(pid,0.)
                     for pid in players_for_side})
    control,control_pace,control_rating=predict(base,control=True)
    baseline,baseline_pace,baseline_rating=predict(base)
    gate=nba_participation_gate(review,cut.cutoff_utc)
    confirmed=[];uncertain=[];official_only=[];priors=[{},{}]
    from hybrid_engine.player_minutes import _official_only_diagnostic_permission
    from hybrid_engine.availability_status_prior import status_prior
    for i,s in enumerate(sides):
        grouped={}
        for row in review['records']:
            if row['team_id']==cut.target[s+'_team_id']:
                grouped.setdefault(row.get('player_id'),[]).append(row)
        out=set()
        for pid,rows in grouped.items():
            if pid not in base[i]:continue
            if ({'ESPN','NBA_OFFICIAL_PDF'}<={r['source'] for r in rows}
                    and len({r['source'] for r in rows})>=2
                    and all(r['status'] in ('Out','Suspended') for r in rows)
                    and all(r.get('team_id')==cut.target[s+'_team_id'] and r.get('player_id')==pid for r in rows)):

                out.add(pid)
            elif (_official_only_diagnostic_permission(review,rows,cut.cutoff_utc) and
                  any(src.get('url')==review['official_report']['source_url'] and
                      isinstance(src.get('body_sha256'),str) and len(src['body_sha256'])==64
                      for src in review.get('sources',[]))):
                # Exact fixture-bound, fresh first-party Out designation is
                # sufficient for this conditional forecast, not medical confirmation.
                out.add(pid);official_only.append(pid)
            elif not all(r['status']=='Available' for r in rows):
                uncertain.append((i,pid))
                prior=status_prior(review,rows,cut.cutoff_utc)
                if prior is not None:
                    # Estimate minutes conditional on playing from recent
                    # observed appearances on this team, not from DNP zeros.
                    team=cut.target[s+'_team_id'];active=[]
                    for game in sorted(games,key=lambda g:g.get('fixture_start_utc',0),reverse=True):
                        for side in sides:
                            if game[side+'_team_id']==team:
                                minutes=game['minutes'][side].get(pid,0)
                                if minutes>0:active.append(minutes)
                    if active:
                        priors[i][pid]=dict(prior,minutes_when_playing=float(np.mean(active[:6])))
        confirmed.append(out)
    current=[checked_scenario_minutes(base[i],confirmed[i]) for i in range(2)]
    # Apply each validated status prior exactly once to conditional minutes,
    # then renormalize the complete team rotation to 240 regulation minutes.
    # The probability is a historical status prior, not a target-calibrated
    # availability probability and never opens the production participation gate.
    prior_applied=False
    for i in range(2):
        weighted=dict(current[i])
        for pid,prior in priors[i].items():
            if pid in weighted:
                weighted[pid]=float(prior['minutes_when_playing'])*float(prior['probability'])
                prior_applied=True
        if any(weighted.get(pid)!=current[i].get(pid) for pid in priors[i]):
            current[i]=dict(zip(sorted(weighted),capped_rotation([weighted[k] for k in sorted(weighted)])))
    # S2 is an explicit OUT scenario. Uncertain players retain historical
    # roles except for the single-pass, probability-weighted minute prior.
    if inputs['minutes'] is not None and not official_only and not uncertain and gate['eligible']:
        packet=validate_minutes(inputs['minutes'],asof_utc=cut.cutoff_utc,fixture=cut.target)
        current=[{p['player_id']:p['expected_minutes'] for p in packet[s]} for s in sides]
    if any(current[i].get(p,0)>1e-8 for i in range(2) for p in confirmed[i]):
        raise Abstain('CONFIRMED_ABSENCE_MINUTES_CONFLICT')
    candidate,candidate_pace,candidate_rating=predict(current)
    # A known conflict or unresolved availability never silently becomes
    # an unconditional current rotation. Official-only rows remain held.
    if official_only or uncertain:
        gate['eligible']=False
        gate['reasons'].append('UNRESOLVED_OR_SINGLE_SOURCE_PARTICIPATION')
    if inputs['minutes'] is None:
        gate['eligible']=False
        gate['reasons'].append('VALIDATED_FULL_MINUTE_PACKET_UNAVAILABLE')
    selected=current if gate['eligible'] else base
    adjusted,selected_pace,selected_rating=predict(selected)
    delta=adjusted-control
    pace_delta=(selected_pace-control_pace)*control_rating/100
    rating_delta=selected_pace*(selected_rating-control_rating)/100
    def by_side(values):return dict(zip(sides,map(float,values)))
    sensitivity=[]
    for i,p in uncertain:
        hypothetical=list(current)
        try:
            hypothetical[i]=checked_scenario_minutes(base[i],confirmed[i]|{p})
            candidate,_,_=predict(hypothetical)
            sensitivity.append(dict(player_id=p,side=sides[i],assumption='OUT_IF_NOT_AVAILABLE',
                score_delta_from_selected=(candidate-adjusted).tolist(),
                probability=(1.0-priors[i][p]['probability']) if p in priors[i] else None))
        except (ValueError,KeyError,TypeError):continue
    # Recompute after sensitivity loop (which uses its own candidate).
    candidate,candidate_pace,candidate_rating=predict(current)
    return dict(status='FITTED_ROTATION_DELTA_FROM_OBSERVED_PAST_BOXES',active_for_primary_score=True,
        participation_gate=gate,primary_scenario='S2' if gate['eligible'] else 'S1',
        conditional_prediction=by_side(candidate),conditional_delta=by_side(candidate-control),
        conditional_rotation_delta=by_side(candidate-baseline),
        conditional_expected_minutes={s:current[i] for i,s in enumerate(sides)},
        historical_expected_minutes={s:base[i] for i,s in enumerate(sides)},
        training_games=len(games),training_sha256=digest(games),minutes_total={s:sum(selected[i].values()) for i,s in enumerate(sides)},
        player_delta=by_side(delta),prediction=by_side(adjusted),
        team_control=by_side(control),historical_player_baseline=by_side(baseline),
        historical_player_delta=by_side(baseline-control),rotation_delta=by_side(adjusted-baseline),
        pace_score_delta=by_side(pace_delta),rating_score_delta=by_side(rating_delta),
        pace_control=control_pace,pace_historical=baseline_pace,pace_selected=selected_pace,
        rating_control=by_side(control_rating),rating_historical=by_side(baseline_rating),rating_selected=by_side(selected_rating),
        rotation_input_kind=('VALIDATED_MINUTE_PRIOR' if gate['eligible'] and inputs['minutes'] is not None else 'HISTORICAL_STATUS_WEIGHTED_MINUTE_PRIOR' if prior_applied else 'CONDITIONAL_HISTORICAL_ANCHOR'),
        availability_priors={s:priors[i] for i,s in enumerate(sides)},
        expected_minutes={s:current[i] for i,s in enumerate(sides)},
        primary_expected_minutes={s:selected[i] for i,s in enumerate(sides)},
        prior_applied=prior_applied,
        official_only_out_player_ids=sorted(official_only) if gate['eligible'] else [],
        conditional_official_only_out_player_ids=sorted(official_only),
        represented_minutes={s:sum(v for pid,v in selected[i].items() if pid in players) for i,s in enumerate(sides)},
        neutral_prior_player_ids={s:sorted(pid for pid,v in selected[i].items() if v>0 and pid not in players) for i,s in enumerate(sides)},
        unresolved_player_ids=sorted({p for _,p in uncertain}),
        lineup_verified=False,training_exclusions=excluded,
        confirmed_absences={s:sorted(confirmed[i]-set(official_only)) for i,s in enumerate(sides)},conditional_sensitivity=sensitivity,
        source_review_sha256=digest(review),source_valid_until_utc=inputs['valid_until_utc'],
        source_review=review,rotation_inputs=inputs['scenarios'],minutes=inputs['minutes'],
        model_input_context=ctx,box_pins=inputs['box_pins'],minute_reason=inputs['minute_reason'],
        effect_scope='REGULARIZED_OWN_AND_OPPONENT_MINUTE_ASSOCIATIONS_NOT_CAUSAL',
        availability_probability=None,calibration_status='NOT_CALIBRATED')
