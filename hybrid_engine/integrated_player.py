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
