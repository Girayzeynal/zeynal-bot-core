"""C3: use the unchanged V3 numerical engine with a compact model and target.

No fitting on the production inference path; no raw data or provider access.
These predictions are research/shadow only. A frozen fixture is not a current
native schedule verification or authorization to publish.
"""
import time
from hybrid_engine import nba_dynamic
from hybrid_engine.intervals import prediction_intervals, market_values
from hybrid_engine.time_policy import PREMATCH_MINIMUM_LEAD_SECONDS

from hybrid_engine.compact_generation_reader import MAX_AGE as MAX_GENERATION_AGE_SECONDS

def predict_compact(reader, fixture_key, *, cutoff_utc=None):
    cutoff = int(time.time()) if cutoff_utc is None else cutoff_utc
    model = reader.model()
    record = reader.fixture(fixture_key)
    target = record["target"]
    if (type(cutoff) is not int or not reader.manifest["created_at_utc"] <= cutoff <= int(time.time())
        or cutoff - reader.manifest["cutoff_utc"] > MAX_GENERATION_AGE_SECONDS
        or record["fixture_evidence"] != "FROZEN_NATIVE_PREMATCH_NOT_CURRENT_STATUS"
        or target["fixture_id"] != fixture_key
        or target["fixture_start_utc"] - PREMATCH_MINIMUM_LEAD_SECONDS <= cutoff):
        raise ValueError("COMPACT_STALE_OR_FIXTURE_SCOPE")
    forecast = nba_dynamic.predict(model, target, cutoff_utc=cutoff, method="RQMC_HALTON_8D")
    reader.check_stable()
    return forecast

def numerical_signature(forecast):
    import numpy as np
    paths = forecast.samples
    if paths is None or paths.shape != (10000, 4, 2):
        raise ValueError("COMPACT_RQMC_SAMPLE_COUNT")
    bands = prediction_intervals(forecast)
    values = market_values(paths)
    # All regulation markets, team and period dispersion, three-way probabilities
    # on deterministic reference lines; no market provider data is substituted.
    markets = {}
    for k, v in values.items():
        line = float(np.median(v))
        markets[k] = dict(mean=float(v.mean()), std=float(v.std(ddof=0)), line=line,
                          probabilities=[float(np.mean(v < line)),float(np.mean(v == line)),
                                         float(np.mean(v > line))])
    return dict(model_sha256=forecast.metadata["model_sha256"], scenarios=len(paths),
                sample_sha256=bands["sample_sha256"], summary=forecast.summary(),
                mean=paths.mean(axis=0).tolist(), std=paths.std(axis=0,ddof=0).tolist(),
                winner=forecast.probabilities(), markets=markets, intervals=bands)

def assert_parity(original, compact):
    import numpy as np
    if not np.array_equal(original.samples, compact.samples):
        raise ValueError("COMPACT_RQMC_PATH_PARITY_FAIL")
    a, b = numerical_signature(original), numerical_signature(compact)
    if a != b:
        raise ValueError("COMPACT_NUMERICAL_PARITY_FAIL")
    return a
