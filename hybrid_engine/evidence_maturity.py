"""Evidence maturity labels for current roster and market observations.

These diagnostics never change a frozen forecast, apply player effects, or
promote preliminary evidence into a verified quote. Time-to-tipoff is continuous
input; labels are presentation states, not calibrated weights.
"""
from math import isfinite


def roster_maturity(*, now_utc, tipoff_utc, observations, official_clock_verified=False,
                    conflict=False):
    if type(now_utc) is not int or type(tipoff_utc) is not int or tipoff_utc <= now_utc:
        return dict(status="VERİ YOK", tier="NO_PREMATCH_WINDOW", delta_seconds=None,
                    uncertainty="HIGH", model_effect_applied=False)
    rows = [r for r in (observations or []) if isinstance(r, dict)]
    delta = tipoff_utc - now_utc
    sources = {str(r.get("source", "")).upper() for r in rows if r.get("source")}
    if conflict:
        status, tier, uncertainty = "ÇELİŞKİ", "CONFLICT", "HIGH"
    elif official_clock_verified and rows:
        status, tier, uncertainty = "TEYİTLİ KANIT", "CONFIRMED_EVIDENCE", "EVIDENCE_DEPENDENT"
    elif rows:
        # Preliminary observations remain visible, but never become model inputs.
        tier = "PRE_SIGNAL_EARLY" if delta > 6 * 3600 else "PRE_SIGNAL_LATE"
        status, uncertainty = "ÖN SİNYAL", "HIGH" if delta > 6 * 3600 else "MEDIUM_HIGH"
    else:
        status, tier, uncertainty = "VERİ YOK", "NO_OBSERVATION", "HIGH"
    return dict(status=status, tier=tier, delta_seconds=delta,
                independent_source_count=len(sources), sources=sorted(sources),
                uncertainty=uncertainty, model_effect_applied=False,
                calibration_status="NOT_CALIBRATED")


def market_evidence_state(*, quotes, provider_statuses=(), fixture_conflict=False):
    rows = [q for q in (quotes or []) if isinstance(q, dict)]
    statuses = [str(s).upper() for s in (provider_statuses or [])]
    if fixture_conflict or any("CONFLICT" in s or "IDENTITY" in s for s in statuses):
        state = "ÇELİŞKİ"
        code = "FIXTURE_OR_MARKET_CONFLICT"
    elif rows:
        state = "DOĞRULANMIŞ TEKLİF"
        code = "EXACT_FIXTURE_QUOTES_ADMITTED"
    else:
        state = "VERİ YOK"
        code = "NO_VERIFIED_EXACT_MARKET_QUOTE"
    return dict(status=state, code=code, quote_count=len(rows),
                provider_statuses=statuses[:8], fail_closed=True,
                invented_line=False, invented_price=False,
                invented_probability=False)
