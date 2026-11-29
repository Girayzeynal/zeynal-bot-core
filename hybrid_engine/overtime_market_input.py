"""Prepare and replay an explicitly enabled overtime research attachment."""
import time

from core.team_identity import digest
from hybrid_engine.overtime_archive_audit import earliest_rows
from hybrid_engine.overtime_research import fit, simulate

FORMAT = 'CURRENT_OVERTIME_RESEARCH_INPUT_V1'
METHOD = 'RQMC_HALTON'
FIT_SLOT_SECONDS = 6 * 3600


def prepare(store, target, regulation, *, asof_utc, cache):
    league = target['league'].upper()
    key = (target['season'], asof_utc // FIT_SLOT_SECONDS)
    saved = cache.get(league)
    if saved is None or saved[:2] != key:
        rows, _, _ = earliest_rows(store, league, int(target['season'].split('/')[0]),
                                    asof_utc, deadline=time.monotonic()+2)
        model = fit(rows, cutoff_utc=asof_utc)
        saved = (*key, model)
        cache[league] = saved
    model = saved[2]
    sim = simulate(model, regulation, target, asof_utc=asof_utc, method=METHOD)
    return dict(format=FORMAT, model=model, asof_utc=asof_utc, method=METHOD,
                overtime_sample_sha256=digest(sim['overtime_paths'].tolist()),
                calibrated=False, recommendation_enabled=False)


def replay(evidence, target, regulation, *, regulation_issued_utc):
    if (evidence['format'] != FORMAT or evidence['method'] != METHOD
            or evidence['calibrated'] is not False or evidence['recommendation_enabled'] is not False
            or evidence['asof_utc'] > regulation_issued_utc):
        raise ValueError('OVERTIME_RESEARCH_INPUT_SCOPE')
    sim = simulate(evidence['model'], regulation, target, asof_utc=evidence['asof_utc'], method=METHOD)
    paths = sim['overtime_paths']
    if digest(paths.tolist()) != evidence['overtime_sample_sha256']:
        raise ValueError('OVERTIME_RESEARCH_INPUT_PATH_PIN')
    return paths
