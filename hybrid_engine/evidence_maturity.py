"""Evidence maturity labels for current roster and market observations.

Diagnostics are source- and fixture-bound. They never change a frozen forecast,
apply player effects, or promote preliminary evidence into a verified quote.
"""


def roster_maturity(*, now_utc, tipoff_utc, observations, official_clock_verified=False,
                    conflict=False, consensus_status=None):
    if type(now_utc) is not int or type(tipoff_utc) is not int or tipoff_utc <= now_utc:
        return dict(status="VERİ YOK", tier="NO_PREMATCH_WINDOW", delta_seconds=None,
                    uncertainty="HIGH", model_effect_applied=False,
                    calibration_status="NOT_CALIBRATED")
    rows = [r for r in (observations or []) if isinstance(r, dict)]
    delta = tipoff_utc - now_utc
    sources = {str(r.get("source", "")).upper() for r in rows if r.get("source")}
    if conflict or consensus_status == "CONFLICT":
        status, tier, uncertainty = "ÇELİŞKİ", "CONFLICT", "HIGH"
    elif official_clock_verified and rows and consensus_status == "CONSENSUS" and len(sources) >= 2:
        status, tier, uncertainty = "ÇOKLU KAYNAK DOĞRULANDI", "CONFIRMED_EVIDENCE", "EVIDENCE_DEPENDENT"
    elif rows:
        tier = "PRE_SIGNAL_EARLY" if delta > 6 * 3600 else "PRE_SIGNAL_LATE"
        status, uncertainty = "SINGLE_SOURCE_UNCONFIRMED", "HIGH"
    else:
        status, tier, uncertainty = "VERİ YOK", "NO_OBSERVATION", "HIGH"
    return dict(status=status, tier=tier, delta_seconds=delta,
                independent_source_count=len(sources), sources=sorted(sources),
                consensus_status=consensus_status or "SINGLE_SOURCE_UNCONFIRMED",
                uncertainty=uncertainty, model_effect_applied=False,
                calibration_status="NOT_CALIBRATED")


def _quote_payload(row):
    if not isinstance(row, dict):
        return {}
    payload = row.get("payload")
    return payload if isinstance(payload, dict) else row


def market_evidence_state(*, quotes, provider_statuses=(), fixture_conflict=False):
    """Classify broad provider coverage separately from exact line consensus."""
    from hybrid_engine.evidence_consensus import summarize_market_coverage
    rows = [_quote_payload(q) for q in (quotes or [])]
    rows = [p for p in rows if p]
    statuses = [str(s).upper() for s in (provider_statuses or [])]
    providers = {str(p.get("source_provider")).strip().upper() for p in rows
                 if isinstance(p.get("source_provider"), str) and p.get("source_provider").strip()}
    total_providers = set()
    handicap_providers = set()
    for payload in rows:
        source = payload.get("source_provider")
        if isinstance(source, str) and source.strip() and payload.get("period", "FULL") == "FULL":
            if payload.get("market") == "TOTAL":
                total_providers.add(source.strip().upper())
            elif payload.get("market") == "HOME_HANDICAP":
                handicap_providers.add(source.strip().upper())
    paired = total_providers & handicap_providers
    line_consensus = summarize_market_coverage(quotes)
    conflict = fixture_conflict or any("CONFLICT" in s or "IDENTITY" in s for s in statuses)
    if conflict:
        state, code = "ÇELİŞKİ", "FIXTURE_OR_MARKET_CONFLICT"
    elif line_consensus["status"] == "VERIFIED_MULTI_SOURCE_LINE":
        state, code = "ÇOKLU KAYNAK DOĞRULANDI", "VERIFIED_MULTI_SOURCE_LINE"
    elif len(providers) > 1:
        state, code = "ÇOKLU KAYNAK KAPSAMI · AYNI BAREM TEYİDİ YOK", "MULTI_SOURCE_COVERAGE_NO_EXACT_LINE_CONSENSUS"
    elif providers:
        state, code = "TEK KAYNAK", "SINGLE_SOURCE_UNCONFIRMED"
    else:
        state, code = "VERİ YOK", "NO_VERIFIED_EXACT_MARKET_QUOTE"
    if conflict:
        pair_state = "ÇELİŞKİ"
    elif not paired:
        pair_state = "VERİ YOK"
    elif len(paired) == 1:
        pair_state = "TEK KAYNAK"
    else:
        pair_state = "ÇOKLU KAYNAK KAPSAMI"
    return dict(status=state, code=code, quote_count=len(rows),
                provider_count=len(providers), providers=sorted(providers),
                line_consensus_status=line_consensus["status"],
                line_consensus_entities=line_consensus["entities"],
                full_game_total_provider_count=len(total_providers),
                full_game_total_providers=sorted(total_providers),
                full_game_home_handicap_provider_count=len(handicap_providers),
                full_game_home_handicap_providers=sorted(handicap_providers),
                full_game_pair_provider_count=len(paired),
                full_game_pair_providers=sorted(paired),
                full_game_total_and_home_handicap=pair_state,
                provider_statuses=statuses[:8], fail_closed=True,
                invented_line=False, invented_price=False,
                invented_probability=False)
