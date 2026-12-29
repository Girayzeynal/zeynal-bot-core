"""Faz 3.0 option A: assumed-availability walk-forward research. Never a strict out-of-sample proof.

The strict walk-forward (walkforward.evaluate) and audit.py are unchanged and keep refusing
start-plus-delay imputation. This separate runner exists because retrospectively collected
results carry today's observation clock, so no strict cut can see them. It states two explicit
assumptions instead: every final score was available 24 h after tip-off (data.ASSUMED) and every
fixture was known before tip-off. Every output carries AVAILABILITY_ASSUMED_RESEARCH.
"""
from collections import Counter
import time

from hybrid_engine.component_ablation import PREDECLARED, VARIANTS, ablation_forecasts, component_report
ABLATION_VARIANTS = VARIANTS + PREDECLARED
from hybrid_engine.simulation_comparison import compare_game, comparison_report
from hybrid_engine import parameter_uncertainty
from hybrid_engine.data import ASSUMED, Abstain, available_at, feature_cut, regulation
from hybrid_engine.distributions import Forecast
from hybrid_engine.evaluation import serialize_forecast, summarize
from hybrid_engine.models import BoostedScores, HierarchicalStrength
from hybrid_engine.statistics import paired_cluster_interval
from hybrid_engine.walkforward import BASELINES, MODELS, REFERENCE_MODELS, forecast_all, rolling_folds

LABEL = 'AVAILABILITY_ASSUMED_RESEARCH'
REFERENCE = 'PRODUCTION_V1'
ASSUMPTIONS = dict(final_score_available_after_tipoff_seconds=86400, fixture_known_before_tipoff=True,
                   source='data.ASSUMED (explicit research assumption, never an availability attestation)')
ALWAYS_BLOCKED = ['NO_PROVEN_STRICT_OUT_OF_SAMPLE_IMPROVEMENT', 'AVAILABILITY_ASSUMED_NOT_PROVEN',
                  'NO_VERIFIED_MARKET_CALIBRATION_PROFILE']


def _examples(cohort):
    groups, rejected = {}, Counter()
    for versions in cohort:
        native = [r for r in versions if r.get('_native_truth', True)]
        row = max(native, key=lambda r: r['ingested_at_utc'])
        try:
            cut = feature_cut(cohort, row, mode=ASSUMED)
        except Abstain as exc:
            rejected[str(exc)] += 1
            continue
        # No label_versions: rolling_folds then gates labels on label_available_utc (assumed).
        groups.setdefault(row['league'] + ' ' + row['season'], []).append(dict(
            cut=cut, row=row, label=regulation(row), label_available_utc=available_at(row, ASSUMED)))
    return groups, dict(rejected)


def _gates(comparison, metric, reference_count):
    """The walk-forward acceptance thresholds, unchanged; met here only under the assumption."""
    interval = metric.get('interval')
    return dict(
        paired_games_at_least_50=comparison.get('n', 0) >= 50,
        day_clusters_at_least_20=comparison.get('day_clusters', 0) >= 20,
        coverage_at_least_80_percent=reference_count > 0 and comparison.get('n', 0) >= .8 * reference_count,
        interval_upper_below_zero=interval is not None and interval[1] < 0,
        mae_improvement_at_least_2_percent=('candidate' in metric and metric['candidate'] <= .98 * metric['baseline']))


def evaluate_assumed(cohort, provenance, *, progress=None):
    report = dict(format='ASSUMED_HYBRID_WALK_FORWARD_V1', label=LABEL, evaluation_class=ASSUMED,
                  generated_at_utc=int(time.time()), assumptions=ASSUMPTIONS, reference_model=REFERENCE,
                  data_class=provenance.get('data_class', 'UNVERIFIED'),
                  source_permission=provenance.get('source_permission', 'NOT_ESTABLISHED'),
                  market_comparison='NOT_PERFORMED_NO_BOOKMAKER_QUOTES', production_changed=False, cohorts={})
    groups, report['abstentions'] = _examples(cohort)
    for key, examples in groups.items():
        simulation_rows = []
        uncertainty_rows = []
        target = dict(folds=[], model_rows={n: [] for n in MODELS + BASELINES + ('VALIDATION_SELECTED',) + ABLATION_VARIANTS})
        report['cohorts'][key] = target
        reasons = Counter()
        try:
            folds = list(rolling_folds(examples))
        except Abstain as exc:
            target.update(status='ABSTAIN', reason=str(exc))
            continue
        for fold in folds:
            if not fold['validation'] or not fold['test'] or not fold['train']:
                reasons['EMPTY_FOLD_AFTER_AVAILABILITY_PURGE'] += 1
                continue
            trace = dict(fold=fold['fold'], validation_cutoff=fold['validation_cutoff'], test_cutoff=fold['test_cutoff'],
                         train=len(fold['train']), validation=len(fold['validation']), test=len(fold['test']))
            ids = {r: {e['cut'].target['fixture_id'] for e in fold[r]} for r in ('train', 'validation', 'test')}
            assert not ids['train'] & ids['test'] and not ids['validation'] & ids['test']
            target['folds'].append(trace)
            bayes, boosted = None, {}
            try:
                history = [r for r in fold['validation'][0]['cut'].history if available_at(r, ASSUMED) <= fold['validation_cutoff']]
                bayes = HierarchicalStrength().fit(history, cutoff_utc=fold['validation_cutoff'], mode=ASSUMED)
            except Abstain as exc:
                reasons['BAYES:' + str(exc)] += 1
            for backend in ('LIGHTGBM', 'CATBOOST'):
                try:
                    boosted[backend] = BoostedScores(backend).fit(fold['train'], cutoff_utc=fold['validation_cutoff'])
                except (Abstain, ImportError) as exc:
                    reasons[backend + ':' + str(exc)] += 1
            validation = []
            for e in fold['validation']:
                forecasts, _ = forecast_all(e['cut'], bayes, boosted, reasons)
                validation.append(dict(label=e['label'], forecasts={n: Forecast(f.model, f.quarter_means) for n, f in forecasts.items()}))
            names = set.intersection(*(set(v['forecasts']) for v in validation))
            candidates = names - {'FAZ13_MC', 'FAZ13_QMC', 'FAZ13_ANALYTIC'} - set(BASELINES) - set(REFERENCE_MODELS)
            mae = {n: float(sum(abs(v['forecasts'][n].scores - v['label']).mean() for v in validation) / len(validation))
                   for n in sorted(candidates)}
            selected = min(mae, key=mae.get) if candidates and len(validation) >= 30 else None
            trace.update(validation_selected=selected, validation_candidate_mae=mae)
            for e in fold['test']:
                forecasts, elapsed = forecast_all(e['cut'], bayes, boosted, reasons)
                try:                                   # Faz 3.1 components: measured, never selected
                    ablation, seconds = ablation_forecasts(e['cut'], forecasts.get(REFERENCE))
                    forecasts.update(ablation); elapsed.update(dict.fromkeys(ablation, seconds))
                except Abstain as exc:
                    reasons['ABLATION:' + str(exc)] += 1
                try:                                   # Faz 3.2: coupled vs independent, same draws; measured only
                    simulation_rows.append(compare_game(e['cut'], forecasts.get(REFERENCE), e['row']))
                except Abstain as exc:
                    reasons['SIMULATION:' + str(exc)] += 1
                try:                                   # Paket B1: parameter uncertainty, same draws; measured only
                    uncertainty_rows.append(parameter_uncertainty.compare_game(e['cut'], forecasts.get(REFERENCE), e['row']))
                except Abstain as exc:
                    reasons['PARAMETER:' + str(exc)] += 1
                for name, forecast in forecasts.items():
                    saved = serialize_forecast(e['cut'], forecast, e['row'], elapsed[name], 'TEST')
                    target['model_rows'][name].append(saved)
                    if name == selected:
                        target['model_rows']['VALIDATION_SELECTED'].append(saved)
            if progress:
                progress(dict(cohort=key, fold=fold['fold'], test_games=len(fold['test'])))
        target['abstentions'] = dict(reasons)
        rows = target['model_rows']
        produced = [n for n in MODELS + BASELINES if rows[n]]
        common = set.intersection(*(set(r['fixture_id'] for r in rows[n]) for n in produced)) if produced else set()
        target['models_with_test_rows'] = produced
        target['common_games'] = len(common)
        target['common_cohort_metrics'] = {n: summarize([r for r in rows[n] if r['fixture_id'] in common]) for n in produced}
        target['per_model_metrics_not_rankable'] = {n: summarize(v) for n, v in rows.items()}
        target['paired_vs_reference'] = {n: paired_cluster_interval(rows[REFERENCE], v)
                                         for n, v in rows.items() if n != REFERENCE and n not in ABLATION_VARIANTS and v and rows[REFERENCE]}
        target['component_ablation'] = component_report(rows, summarize, paired_cluster_interval)
        target['simulation_comparison'] = comparison_report(simulation_rows)
        target['parameter_uncertainty'] = parameter_uncertainty.uncertainty_report(uncertainty_rows)
        comparison = target['paired_vs_reference'].get('VALIDATION_SELECTED', {})
        gates = _gates(comparison, comparison.get('metrics', {}).get('team_mae', {}), len(rows[REFERENCE]))
        target['gates_under_assumption'] = dict(gates, all_met=all(gates.values()))
    report['acceptance'] = dict(status='ASSUMED_RESEARCH_ONLY', blockers=list(ALWAYS_BLOCKED),
                                production_deploy_permitted=False, main_merge_permitted=False,
                                cohorts_meeting_gates_under_assumption=sorted(
                                    k for k, c in report['cohorts'].items() if c.get('gates_under_assumption', {}).get('all_met')))
    if not groups:
        report['acceptance']['blockers'].append('NO_ASSUMED_FIXTURE_AND_HISTORY_COHORT')
    return report
