"""Observation-only checkpoints and an explicitly offline, versioned shadow candidate."""
from dataclasses import dataclass
import hashlib
import json
import math
from pathlib import Path
import time

import numpy as np

from core.team_identity import digest
from hybrid_engine.evaluation import probability_metrics

PLAN_DEFAULTS=dict(format='CALIBRATION_REVIEW_PLAN_V1',candidate_version='SHADOW_DIRICHLET_RELIABILITY_V1',
    checkpoints=[100,250,500],minimum_past_fit=100,minimum_oos_audit=100,minimum_day_clusters=8,
    evaluation_block=25,dirichlet_prior_per_class=1.,probability_bins=10,
    minimum_brier_advantage=.01,maximum_log_loss_difference=0.,family_size=66,
    bootstrap_iterations=100000,seed=20261113,brier_drift_delta=.05,
    automatic_refit=False,automatic_promotion=False)


@dataclass(frozen=True)
class CalibrationPlan:
    payload:dict
    sha256:str

    @classmethod
    def register(cls,*,registered_at_utc=None):
        now=int(time.time());stamp=now if registered_at_utc is None else registered_at_utc
        if type(stamp) is not int or stamp!=now or stamp<=0:raise ValueError('ACTUAL_PLAN_REGISTRATION_CLOCK_REQUIRED')
        p=dict(PLAN_DEFAULTS,registered_at_utc=stamp,implementation_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest())
        return cls(p,digest(p))

    def validate(self):
        if digest(self.payload)!=self.sha256 or any(self.payload.get(k)!=v for k,v in PLAN_DEFAULTS.items()):
            raise ValueError('PREDECLARED_PLAN_POLICY_MUTATED')
        if type(self.payload.get('registered_at_utc')) is not int or not 0<self.payload['registered_at_utc']<=int(time.time()):
            raise ValueError('PLAN_REGISTRATION_CLOCK_INVALID')
        if self.payload.get('implementation_sha256')!=hashlib.sha256(Path(__file__).read_bytes()).hexdigest():
            raise ValueError('PREDECLARED_CALIBRATION_IMPLEMENTATION_CHANGED')


def read_or_register_plan(directory):
    import json
    from hybrid_engine.data import local_path
    from hybrid_engine.boxes import publish_json
    root=local_path(directory);root.mkdir(parents=True,exist_ok=True);files=list(root.glob('plan-*.json'))
    if len(files)>1:raise ValueError('MULTIPLE_CALIBRATION_PLANS_REQUIRE_EXPLICIT_REVIEW')
    if files:
        d=json.loads(files[0].read_text());plan=CalibrationPlan(d['payload'],d['sha256'])
        if files[0].stem!='plan-'+plan.sha256:raise ValueError('PLAN_FILE_PIN')
        plan.validate();return plan
    plan=CalibrationPlan.register();publish_json(root/('plan-'+plan.sha256+'.json'),dict(payload=plan.payload,sha256=plan.sha256))
    return plan


def cohort_key(r):
    line=0. if r['market']=='WINNER' else r['line']
    if isinstance(line,bool) or not isinstance(line,(int,float)) or not math.isfinite(line):raise ValueError('EXACT_CALIBRATION_LINE_REQUIRED')
    return (r['league'],r['model_version'],r['period'],r['market'],r['settlement_scope'],float(line),r.get('bookmaker_id',''))


def eligible_records(records,*,asof_utc):
    first={}
    for r in records:
        p=np.asarray(r['probabilities'],dtype=float)
        if (p.shape!=(3,) or not np.isfinite(p).all() or np.any(p<0) or np.any(p>1) or abs(p.sum()-1)>1e-8 or
            type(r['outcome']) is not int or r['outcome'] not in (0,1,2)):
            raise ValueError('VALID_RAW_THREE_CLASS_OBSERVATION_REQUIRED')
        if (any(type(r[k]) is not int for k in ('inputs_available_max_utc','prediction_utc','tipoff_utc','label_available_utc','model_fit_cutoff_utc')) or
            not 0<r['inputs_available_max_utc']<=r['prediction_utc']<r['tipoff_utc']<r['label_available_utc']<=asof_utc or
            r['model_fit_cutoff_utc']>r['prediction_utc'] or r['fixture_id'] in r['model_training_ids'] or
            r['data_class'] not in ('REAL_CAPTURED_PREMATCH','SYNTHETIC_TEST')):
            raise ValueError('STRICT_PREMATCH_OOS_OBSERVATION_REQUIRED')
        key=(*cohort_key(r),r['fixture_id']);old=first.get(key)
        if old and (old['outcome']!=r['outcome'] or old['tipoff_utc']!=r['tipoff_utc']):raise ValueError('CONFLICTING_INDEPENDENT_OBSERVATION')
        # Fixed first-issued policy. Later model-digest/operational variants cannot
        # add independent forecasts or replace an inconvenient first prediction.
        if old is None or (r['prediction_utc'],r['snapshot_sha256'])<(old['prediction_utc'],old['snapshot_sha256']):first[key]=r
    return sorted(first.values(),key=lambda r:(r['prediction_utc'],r['fixture_id']))


def review_checkpoints(records,*,asof_utc,plan=None):
    plan=plan or CalibrationPlan.register();plan.validate();rows=eligible_records(records,asof_utc=asof_utc);groups={}
    for r in rows:groups.setdefault(cohort_key(r),[]).append(r)
    output=[]
    for key,items in sorted(groups.items()):
        n=len(items);reached=[v for v in plan.payload['checkpoints'] if n>=v]
        output.append(dict(cohort=list(key),independent_forecasts=n,reached_review_checkpoints=reached,
            next_checkpoint=next((v for v in plan.payload['checkpoints'] if v>n),None),
            status='REVIEW_CHECKPOINT_AVAILABLE' if reached else 'INSUFFICIENT_DATA',
            automatic_refit=False,automatic_promotion=False,confidence_index=None))
    return dict(plan_sha256=plan.sha256,groups=output,automatic_refit=False,automatic_promotion=False,
        independent_unit='FIXTURE_WITHIN_LEAGUE_MODEL_VERSION_AND_EXACT_SCOPE_NOT_SNAPSHOT_OR_LINE')


def drift_monitor(records,*,asof_utc,reference=None):
    rows=eligible_records(records,asof_utc=asof_utc)
    if not rows:return dict(status='INSUFFICIENT_DATA',n=0,alerts=[],model_update=False)
    if len({cohort_key(r) for r in rows})!=1:raise ValueError('SINGLE_DRIFT_COHORT_REQUIRED')
    raw=probability_metrics([r['probabilities'] for r in rows],[r['outcome'] for r in rows])
    result=dict(status='INSUFFICIENT_DATA' if len(rows)<100 else 'NO_VERIFIED_PRIOR_REFERENCE',n=len(rows),
        raw_brier=raw['brier'],alerts=[],model_update=False,calibration_fit=False)
    if len(rows)<100:return result
    if (not reference or reference.get('role')!='PRIOR_DISJOINT_AUDIT' or reference.get('n',0)<100 or
        reference.get('cohort')!=list(cohort_key(rows[0])) or
        reference.get('available_max_utc',asof_utc)>=min(r['prediction_utc'] for r in rows)):
        return result
    baseline=reference['brier']
    if not math.isfinite(baseline) or not 0<=baseline<=2:raise ValueError('VALID_DRIFT_REFERENCE_REQUIRED')
    result['status']='OBSERVATION_ONLY'
    if raw['brier']-baseline>PLAN_DEFAULTS['brier_drift_delta']:
        result['alerts']=['HEURISTIC_BRIER_DRIFT_REVIEW_NOT_AN_AUTOMATIC_CALIBRATION']
    return result


def paired_uncertainty(rows,plan):
    p=plan.payload;days=sorted({(r['tipoff_utc']+10800)//86400 for r in rows})
    result=dict(n=len(rows),day_clusters=len(days),unit='TSI_GAME_DAY_CLUSTER',family_size=p['family_size'],
        interval=None,status='INSUFFICIENT_DATA',cross_day_team_dependence_not_fully_corrected=True)
    if len(rows)<p['minimum_oos_audit'] or len(days)<p['minimum_day_clusters']:return result
    diffs=[]
    for r in rows:
        truth=np.eye(3)[r['outcome']];raw=np.asarray(r['raw']);candidate=np.asarray(r['candidate']);y=r['outcome']
        diffs.append([float(np.sum((candidate-truth)**2)-np.sum((raw-truth)**2)),
            -math.log(max(1e-15,candidate[y]))+math.log(max(1e-15,raw[y]))])
    differences=np.asarray(diffs);groups=[np.flatnonzero([(r['tipoff_utc']+10800)//86400==d for r in rows]) for d in days]
    rng=np.random.default_rng(p['seed']);values=[]
    totals=np.array([differences[g].sum(axis=0) for g in groups]);counts=np.array([len(g) for g in groups])
    # Stream multinomial cluster weights. This resolves the corrected tail
    # probabilities without allocating iterations × game-count arrays.
    batch=max(1,min(1024,1000000//len(groups)));remaining=p['bootstrap_iterations']
    while remaining:
        n=min(batch,remaining);weights=rng.multinomial(len(groups),np.full(len(groups),1/len(groups)),size=n)
        numerator=np.einsum('ij,jk->ik',weights,totals,optimize=False);denominator=weights@counts
        values.append(numerator/denominator[:,None]);remaining-=n
    alpha=.05/(2*p['family_size'])
    bounds=np.quantile(np.concatenate(values),[alpha/2,1-alpha/2],axis=0)
    result.update(status='EXPLORATORY_PAIRED_CLUSTER_INTERVAL',difference=differences.mean(axis=0).tolist(),
        interval={'brier':bounds[:,0].tolist(),'log_loss':bounds[:,1].tolist()},bootstrap_iterations=p['bootstrap_iterations'],
        corrected_tail_probability=alpha/2,expected_bootstrap_samples_per_corrected_tail=p['bootstrap_iterations']*alpha/2)
    return result


def shadow_walk_forward(records,plan,*,asof_utc):
    """Explicit offline call only. No live parameters, points or intervals are fitted."""
    plan.validate();p=plan.payload;rows=eligible_records(records,asof_utc=asof_utc);groups={}
    for row in rows:groups.setdefault(cohort_key(row),[]).append(row)
    if len(groups)>p['family_size']:raise ValueError('PREDECLARED_COHORT_FAMILY_BUDGET')
    reports=[]
    for key,cohort in sorted(groups.items()):
        # A plan written after these predictions cannot claim confirmatory OOS.
        targets=[r for r in cohort if r['prediction_utc']>p['registered_at_utc']];evaluated=[];folds=[]
        for i in range(0,len(targets),p['evaluation_block']):
            block=targets[i:i+p['evaluation_block']];cut=min(r['prediction_utc'] for r in block)
            target_ids={r['fixture_id'] for r in block}
            past=[r for r in cohort if r['label_available_utc']<cut and r['fixture_id'] not in target_ids]
            if len(past)<p['minimum_past_fit']:continue
            bins={}
            for r in past:
                raw=r['probabilities'];cell=(int(np.argmax(raw)),min(9,int(max(raw)*10)))
                bins.setdefault(cell,[]).append(r)
            predictions=[]
            for r in block:
                raw=r['probabilities'];cell=(int(np.argmax(raw)),min(9,int(max(raw)*10)));fit=bins.get(cell,[])
                if len(fit)<30:continue
                counts=np.bincount([v['outcome'] for v in fit],minlength=3)+p['dirichlet_prior_per_class']
                candidate=(counts/counts.sum()).tolist()
                item=dict(fixture_id=r['fixture_id'],snapshot_sha256=r['snapshot_sha256'],tipoff_utc=r['tipoff_utc'],
                    prediction_utc=r['prediction_utc'],raw=raw,candidate=candidate,outcome=r['outcome'],
                    fit_ids=sorted(v['fixture_id'] for v in fit),fit_available_max_utc=max(v['label_available_utc'] for v in fit))
                evaluated.append(item);predictions.append(r['fixture_id'])
            folds.append(dict(cutoff_utc=cut,fit_count=len(past),evaluation_ids=predictions,fit_digest=digest(past)))
        uncertainty=paired_uncertainty(evaluated,plan)
        advantages=uncertainty['interval']
        thresholds_met=bool(advantages and uncertainty['difference'][0]<=-p['minimum_brier_advantage'] and
            advantages['brier'][1]<0 and advantages['log_loss'][1]<=p['maximum_log_loss_difference'])
        reports.append(dict(cohort=list(key),observed_count=len(cohort),post_plan_target_count=len(targets),
            evaluated_count=len(evaluated),folds=folds,evaluations=evaluated,uncertainty=uncertainty,
            predeclared_thresholds_met=thresholds_met,
            real_data_only=all(r['data_class']=='REAL_CAPTURED_PREMATCH' for r in cohort),
            eligible_for_explicit_user_review=thresholds_met and all(r['data_class']=='REAL_CAPTURED_PREMATCH' for r in cohort)))
    return dict(format='OFFLINE_SHADOW_CALIBRATION_REPORT_V1',candidate_version=p['candidate_version'],plan_sha256=plan.sha256,
        registration_attestation='LOCAL_APPEND_ONLY_PLAN_NOT_INDEPENDENT_PUBLIC_PREREGISTRATION',
        groups=reports,automatic_model_update=False,score_and_interval_models_changed=False,
        deployment_decision='NO_GO_EXPLICIT_RELEASE_APPROVAL_REQUIRED',explicit_approval_present=False,
        candidate_sha256=digest(dict(plan=plan.sha256,reports=reports)))


# ---------------------------------------------------------------------------
# Faz 4 (plan approved 29.12.2026 17:19): strict fit / disjoint-audit split for the frozen
# production model. The V1 functions above keep their behaviour; nothing here fits live
# parameters, changes a forecast, a label or the archive.
#   * cohort = league x season x MODEL_DIGEST; leagues are never pooled.
#   * U (fit) = the FIT_RECORDS valid records of a league with the earliest prediction time
#     (prediction_utc = the seal's prediction_generated_at_utc; ties by fixture_id, then snapshot).
#     The settlement time is used only to decide whether a record is settled: U closes when all
#     of its members are settled, at the latest member's settlement time. Until then an earlier
#     prediction that is still pending keeps U open, so a closed U never changes.
#   * D (disjoint audit) = records predicted after both the plan registration and U's closure.
#     A D record never enters U; records that are in neither are counted as the gap.
#   * The Dirichlet candidate is fitted from U only; a cell needs MINIMUM_CELL_FIT U records.
#     Thin cells are never merged and the threshold is never lowered: their D records carry
#     no candidate and are counted.
#   * TOTAL intervals are reported only (coverage, interval score, PIT); no acceptance rule.
# ---------------------------------------------------------------------------
FAZ4_PLAN_DEFAULTS=dict(format='FAZ4_CALIBRATION_PLAN_V2',candidate_version='SHADOW_DIRICHLET_RELIABILITY_V1',
    model_digest='954b2082243695956aeb41acfbd81d30e1d560d0e56e19f3372e8de7888713d2',
    production_start_utc=1798535400,leagues=['NBA','EUROLEAGUE','EUROCUP'],season='2026/2027',
    scope='REGULAR_SEASON_REGULATION_ONLY',split='STRICT_FIT_THEN_DISJOINT_AUDIT',
    fit_records=100,minimum_oos_audit=100,minimum_day_clusters=8,minimum_cell_fit=30,
    checkpoints=[100,250,500],dirichlet_prior_per_class=1.,probability_bins=10,
    minimum_brier_advantage=.01,maximum_log_loss_difference=0.,family_size=66,
    bootstrap_iterations=100000,seed=20261113,
    brier_definition='MEAN_SUM_OF_THREE_SQUARED_CLASS_ERRORS_RANGE_0_TO_2',
    interval_bands=[['P25_P75','p25','p75',.5],['P10_P90','p10','p90',.8],['P05_P95','p05','p95',.9]],
    pit_levels=['p05','p10','p25','p50','p75','p90','p95'],pit_masses=[.05,.05,.15,.25,.25,.15,.05,.05],
    interval_bootstrap_iterations=2000,total_interval_acceptance=None,
    automatic_refit=False,automatic_promotion=False)


# Sealed Faz 4 implementation (decision 29.12.2026): the guard decides U/D and the metrics; the reader decides
# which forecasts become records (history evidence, input time, cancellations). A change to either voids the plan.
FAZ4_IMPLEMENTATION_FILES=('calibration_guard.py','faz4_reader.py')


def faz4_implementation_sha256():
    here=Path(__file__).resolve().parent
    return {name:hashlib.sha256((here/name).read_bytes()).hexdigest() for name in FAZ4_IMPLEMENTATION_FILES}


def _canonical(value):
    return json.loads(json.dumps(value,sort_keys=True))


@dataclass(frozen=True)
class Faz4Plan:
    payload:dict
    sha256:str

    @classmethod
    def register(cls,*,registered_at_utc=None):
        now=int(time.time());stamp=now if registered_at_utc is None else registered_at_utc
        if type(stamp) is not int or stamp!=now or stamp<=0:raise ValueError('ACTUAL_PLAN_REGISTRATION_CLOCK_REQUIRED')
        p=_canonical(dict(FAZ4_PLAN_DEFAULTS,registered_at_utc=stamp,implementation_sha256=faz4_implementation_sha256()))
        return cls(p,digest(p))

    def to_json(self):
        return json.dumps(dict(payload=self.payload,sha256=self.sha256),sort_keys=True,indent=1,ensure_ascii=False)+'\n'

    @classmethod
    def from_json(cls,text):
        try:
            data=json.loads(text)
        except ValueError:
            raise ValueError('PLAN_REGISTRATION_FILE_INVALID') from None
        if (not isinstance(data,dict) or set(data)!={'payload','sha256'} or not isinstance(data['payload'],dict)
                or not isinstance(data['sha256'],str)):
            raise ValueError('PLAN_REGISTRATION_FILE_INVALID')
        return cls(data['payload'],data['sha256'])

    def validate(self):
        expected=_canonical(FAZ4_PLAN_DEFAULTS)
        if (digest(self.payload)!=self.sha256 or set(self.payload)!=set(expected)|{'registered_at_utc','implementation_sha256'}
                or any(_canonical(self.payload.get(k))!=v for k,v in expected.items())):
            raise ValueError('PREDECLARED_PLAN_POLICY_MUTATED')
        if type(self.payload.get('registered_at_utc')) is not int or not 0<self.payload['registered_at_utc']<=int(time.time()):
            raise ValueError('PLAN_REGISTRATION_CLOCK_INVALID')
        if self.payload.get('implementation_sha256')!=faz4_implementation_sha256():
            raise ValueError('PREDECLARED_CALIBRATION_IMPLEMENTATION_CHANGED')


RESULT_STATUSES=('FINAL','PENDING_RESULT','OFFICIALLY_CANCELLED','UNKNOWN')


def _faz4_validate(r,asof_utc):
    """'FINAL', 'PENDING' or 'CANCELLED' at asof_utc; raises on any invalid or leaking record.

    Result-status contract (the reader of step 2 fills ``result_status``):
      FINAL                verified regulation result with a settlement time after tip-off.
      PENDING_RESULT       keeps its place among the U candidates and keeps U open.
      UNKNOWN              the same as PENDING_RESULT: never removed.
      OFFICIALLY_CANCELLED removed from U candidacy (the next eligible candidate moves up) and from D,
                           only with a non-empty ``cancellation_source`` and ``cancellation_verified_at_utc``.
    Without the field: a settlement time at or before asof means FINAL, otherwise PENDING_RESULT;
    a missing field never means a cancellation. Knowledge after asof is never used."""
    p=np.asarray(r['probabilities'],dtype=float)
    if p.shape!=(3,) or not np.isfinite(p).all() or np.any(p<0) or np.any(p>1) or abs(p.sum()-1)>1e-8:
        raise ValueError('VALID_RAW_THREE_CLASS_OBSERVATION_REQUIRED')
    q=r['total_quantiles'];levels=FAZ4_PLAN_DEFAULTS['pit_levels']
    values=[q.get(k) for k in levels] if isinstance(q,dict) else []
    if len(values)!=7 or not all(type(v) in (int,float) and math.isfinite(v) for v in values) or values!=sorted(values):
        raise ValueError('ORDERED_SEVEN_TOTAL_QUANTILES_REQUIRED')
    if (any(type(r[k]) is not int for k in ('inputs_available_max_utc','prediction_utc','tipoff_utc','model_fit_cutoff_utc')) or
        not 0<r['inputs_available_max_utc']<=r['prediction_utc']<r['tipoff_utc'] or r['model_fit_cutoff_utc']>r['prediction_utc'] or
        r['fixture_id'] in r['model_training_ids'] or r['data_class'] not in ('REAL_CAPTURED_PREMATCH','SYNTHETIC_TEST')):
        raise ValueError('STRICT_PREMATCH_OOS_OBSERVATION_REQUIRED')
    status=r.get('result_status')
    label=r.get('label_available_utc')
    if status is None:
        status='PENDING_RESULT' if label is None else 'FINAL' if type(label) is not int or label<=asof_utc else 'PENDING_RESULT'
    if status not in RESULT_STATUSES:
        raise ValueError('RESULT_STATUS_UNSUPPORTED')
    if status in ('PENDING_RESULT','UNKNOWN'):
        return 'PENDING'
    if status=='OFFICIALLY_CANCELLED':
        source,verified=r.get('cancellation_source'),r.get('cancellation_verified_at_utc')
        if not isinstance(source,str) or not source.strip() or type(verified) is not int or verified<=0:
            raise ValueError('VERIFIED_CANCELLATION_SOURCE_REQUIRED')
        return 'CANCELLED' if verified<=asof_utc else 'PENDING'
    if (type(label) is not int or label<=r['tipoff_utc'] or type(r['outcome']) is not int or r['outcome'] not in (0,1,2) or
        type(r['actual_total']) is not int or r['actual_total']<0):
        raise ValueError('VERIFIED_REGULATION_OUTCOME_REQUIRED')
    return 'FINAL' if label<=asof_utc else 'PENDING'


def faz4_split(records,plan,*,asof_utc):
    """Per league: U, D (settled and pending), the gap and cancelled records; deterministic at any later asof."""
    plan.validate()
    return _faz4_split(records,plan.payload,plan.payload['registered_at_utc'],asof_utc)


def faz4_fit_status(records,*,asof_utc):
    """U alone, before any plan is registered: the same rule, and D is not defined (no registration time)."""
    return _faz4_split(records,FAZ4_PLAN_DEFAULTS,None,asof_utc)


def _faz4_split(records,p,registered_at,asof_utc):
    out={}
    for league in p['leagues']:
        rows=[r for r in records if r['league']==league and r['season']==p['season'] and r['model_digest']==p['model_digest']
              and r['prediction_utc']>=p['production_start_utc']]
        first={}
        for r in rows:            # first-issued per fixture: a later variant never replaces it
            state=_faz4_validate(r,asof_utc);old=first.get(r['fixture_id'])
            if old is None or (r['prediction_utc'],r['snapshot_sha256'])<(old[0]['prediction_utc'],old[0]['snapshot_sha256']):
                first[r['fixture_id']]=(r,state)
        ordered=sorted((x for x in first.values() if x[1]!='CANCELLED'),
                       key=lambda x:(x[0]['prediction_utc'],x[0]['fixture_id'],x[0]['snapshot_sha256']))
        cancelled=[r for r,s in first.values() if s=='CANCELLED']
        members=ordered[:p['fit_records']];fit=[r for r,_ in members]
        fit_pending=sum(1 for _,s in members if s!='FINAL')
        closed=len(members)==p['fit_records'] and not fit_pending
        closed_at=max(r['label_available_utc'] for r in fit) if closed else None
        start=None if not closed or registered_at is None else max(registered_at,closed_at)
        fit_ids={r['fixture_id'] for r in fit}
        audit=[(r,s) for r,s in ordered if start is not None and r['prediction_utc']>start]
        gap=[r for r,s in ordered if r['fixture_id'] not in fit_ids and not (start is not None and r['prediction_utc']>start)]
        out[league]=dict(fit=fit,fit_pending=fit_pending,fit_closed=closed,fit_closed_at_utc=closed_at,audit_start_after_utc=start,
            audit_settled=sorted((r for r,s in audit if s=='FINAL'),key=lambda r:(r['prediction_utc'],r['fixture_id'])),
            audit_pending=sum(1 for _,s in audit if s!='FINAL'),audit_unsettled=[r for r,s in audit if s!='FINAL'],
            gap=len(gap),cancelled=len(cancelled),
            fit_before_plan=None if registered_at is None else sum(1 for r in fit if r['prediction_utc']<=registered_at))
    return out


def _cell(probabilities):
    return int(np.argmax(probabilities)),min(9,int(max(probabilities)*10))


def _candidate_map(fit,plan):
    p=plan.payload;cells={}
    for r in fit:cells.setdefault(_cell(r['probabilities']),[]).append(r)
    out={}
    for cell,rows in cells.items():
        if len(rows)>=p['minimum_cell_fit']:        # thin cells: no merge, no lower threshold, no candidate
            counts=np.bincount([r['outcome'] for r in rows],minlength=3)+p['dirichlet_prior_per_class']
            out[cell]=(counts/counts.sum()).tolist()
    return out


def class_reliability(probabilities,outcomes):
    """One-vs-rest per class, ten equal-width bins; a value on a boundary goes to the upper bin."""
    from hybrid_engine.markets import wilson
    out={}
    for j,label in enumerate(('home','regulation_tie','away')):
        bins=[]
        for i in range(10):
            idx=[k for k,p in enumerate(probabilities) if min(9,int(p[j]*10))==i]
            hits=sum(outcomes[k]==j for k in idx);n=len(idx)
            bins.append(dict(bin=i,low=i/10,high=(i+1)/10,n=n,sufficient=n>=10,
                mean_probability=None if not n else float(np.mean([probabilities[k][j] for k in idx])),
                observed_rate=None if not n else hits/n,wilson_95=None if not n else wilson(hits,n)))
        out[label]=bins
    return out


def class_cox(probabilities,outcomes):
    """y ~ a + b logit(p) per class (one-vs-rest); only with n >= 50 and >= 10 of each outcome."""
    out={}
    for j,label in enumerate(('home','regulation_tie','away')):
        y=np.array([float(o==j) for o in outcomes]);n=len(y);pos=int(y.sum())
        if n<50 or pos<10 or n-pos<10:
            out[label]=dict(status='NOT_COMPUTED',n=n,positives=pos);continue
        x=np.log(np.clip([p[j] for p in probabilities],1e-6,1-1e-6)/(1-np.clip([p[j] for p in probabilities],1e-6,1-1e-6)))
        X=np.column_stack([np.ones(n),x]);beta=np.zeros(2)
        for _ in range(50):                          # Newton-Raphson logistic fit
            mu=1/(1+np.exp(-X@beta));w=mu*(1-mu)
            step=np.linalg.solve(X.T@(X*w[:,None])+1e-9*np.eye(2),X.T@(y-mu));beta+=step
            if np.max(np.abs(step))<1e-10:break
        out[label]=dict(status='COMPUTED',n=n,positives=pos,intercept=float(beta[0]),slope=float(beta[1]))
    return out


def pit_shares(actual,quantiles):
    """Eight PIT intervals from seven quantiles; a value equal to quantiles is split over the touching intervals."""
    q=[quantiles[k] for k in FAZ4_PLAN_DEFAULTS['pit_levels']];shares=[0.]*8
    equal=[i for i,v in enumerate(q) if v==actual]
    if not equal:
        shares[sum(v<actual for v in q)]=1.
    else:
        touching=list(range(equal[0],equal[-1]+2))
        for i in touching:shares[i]=1/len(touching)
    return shares


def total_interval_report(rows,plan):
    """Coverage, interval score and PIT of the TOTAL intervals: report only, never an acceptance rule."""
    from hybrid_engine.markets import wilson
    p=plan.payload;n=len(rows)
    if not n:return dict(status='INSUFFICIENT_DATA',n=0,acceptance=None)
    days=sorted({(r['tipoff_utc']+10800)//86400 for r in rows})
    groups=[np.flatnonzero([(r['tipoff_utc']+10800)//86400==d for r in rows]) for d in days]
    rng=np.random.default_rng(p['seed']);picks=[np.concatenate([groups[j] for j in rng.integers(0,len(groups),len(groups))])
                                                 for _ in range(p['interval_bootstrap_iterations'])]
    bands={}
    for name,lo,hi,mass in p['interval_bands']:
        alpha=1-mass
        hit=np.array([float(r['total_quantiles'][lo]<=r['actual_total']<=r['total_quantiles'][hi]) for r in rows])
        score=np.array([r['total_quantiles'][hi]-r['total_quantiles'][lo]
                        +2/alpha*max(0.,r['total_quantiles'][lo]-r['actual_total'])
                        +2/alpha*max(0.,r['actual_total']-r['total_quantiles'][hi]) for r in rows])
        boot=lambda v:np.quantile([v[idx].mean() for idx in picks],[.025,.975]).tolist()
        bands[name]=dict(nominal_mass=mass,alpha=round(alpha,10),coverage=float(hit.mean()),hits=int(hit.sum()),
            wilson_95=wilson(int(hit.sum()),n),coverage_day_cluster_95=boot(hit),
            mean_interval_score=float(score.mean()),interval_score_day_cluster_95=boot(score))
    pit=np.array([pit_shares(r['actual_total'],r['total_quantiles']) for r in rows]).sum(axis=0)
    return dict(status='DESCRIPTIVE_REPORT_ONLY',n=n,day_clusters=len(days),acceptance=None,bands=bands,
        pit=[dict(interval=i,nominal_mass=m,observed_share=float(pit[i]/n),observed_minus_nominal=float(pit[i]/n-m),
                  wilson_95=wilson(float(pit[i]),n)) for i,m in enumerate(p['pit_masses'])])


def faz4_review(records,plan,*,asof_utc):
    """Per league: the strict split, raw-model metrics on D, the U-fitted candidate on D, TOTAL interval report."""
    plan.validate();p=plan.payload;split=faz4_split(records,plan,asof_utc=asof_utc);leagues=[]
    for league in p['leagues']:
        s=split[league];audit=s['audit_settled']
        item=dict(league=league,season=p['season'],model_digest=p['model_digest'],
            fit=dict(records=len(s['fit']),pending=s['fit_pending'],required=p['fit_records'],closed=s['fit_closed'],
                     closed_at_utc=s['fit_closed_at_utc'],
                     before_plan_registration=s['fit_before_plan'],after_plan_registration=len(s['fit'])-s['fit_before_plan']),
            audit=dict(start_after_utc=s['audit_start_after_utc'],settled=len(audit),pending=s['audit_pending'],
                       day_clusters=len({(r['tipoff_utc']+10800)//86400 for r in audit}),
                       reached_review_checkpoints=[c for c in p['checkpoints'] if len(audit)>=c]),
            gap_records=s['gap'],cancelled_records=s['cancelled'],calibration_status='NOT_CALIBRATED',automatic_refit=False,automatic_promotion=False,
            predeclared_thresholds_met=False,eligible_for_explicit_user_review=False)
        if audit:
            probs=[r['probabilities'] for r in audit];ys=[r['outcome'] for r in audit]
            item['raw']=dict(probability_metrics(probs,ys),reliability=class_reliability(probs,ys),cox=class_cox(probs,ys))
            item['raw'].pop('home_or_under_calibration',None)
            cells=_candidate_map(s['fit'],plan) if s['fit_closed'] else {}
            evaluated=[dict(fixture_id=r['fixture_id'],tipoff_utc=r['tipoff_utc'],raw=r['probabilities'],
                            candidate=cells[_cell(r['probabilities'])],outcome=r['outcome'])
                       for r in audit if _cell(r['probabilities']) in cells]
            uncertainty=paired_uncertainty(evaluated,plan)
            met=bool(uncertainty['interval'] and uncertainty['difference'][0]<=-p['minimum_brier_advantage'] and
                     uncertainty['interval']['brier'][1]<0 and uncertainty['interval']['log_loss'][1]<=p['maximum_log_loss_difference'])
            real=all(r['data_class']=='REAL_CAPTURED_PREMATCH' for r in s['fit']+audit)
            item.update(candidate=dict(cells_with_candidate=sorted([list(c) for c in cells]),audit_with_candidate=len(evaluated),
                                       audit_without_candidate=len(audit)-len(evaluated),uncertainty=uncertainty),
                        predeclared_thresholds_met=met,eligible_for_explicit_user_review=met and real)
            item['total_intervals']=total_interval_report(audit,plan)
        leagues.append(item)
    return dict(format='FAZ4_CALIBRATION_REVIEW_V2',plan_sha256=plan.sha256,leagues=leagues,
        unit='FIXTURE_WITHIN_LEAGUE_SEASON_AND_MODEL_DIGEST',calibration_applied_to_forecasts=False,
        automatic_model_update=False,deployment_decision='NO_GO_EXPLICIT_RELEASE_APPROVAL_REQUIRED',confidence_index=None)
