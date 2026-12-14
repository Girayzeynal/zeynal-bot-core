""""Bounded, source-independent consensus diagnostics for existing evidence adapters.

This module performs no I/O and registers no providers. Callers supply only
fixture-bound observations already obtained through existing source adapters.
The hard cap is 16 distinct source identities per evidence packet.
"""
from collections import defaultdict

MAX_EVIDENCE_SOURCES = 16
# This summarizer is currently consumed by the NBA roster bridge. Keep the
# authority boundary explicit: source labels supplied by an observation are
# data, not credentials to vote. Extend only alongside a verified adapter.
APPROVED_OBSERVATION_SOURCES = frozenset({"ESPN", "NBA_OFFICIAL_PDF"})


def _source(row, source_field):
    value = row.get(source_field)
    if not isinstance(value, str) or not value.strip():
        return None
    value = value.strip().upper()
    return value[:64]


def source_inventory(observations, *, source_field="source", maximum=MAX_EVIDENCE_SOURCES):
    """Return a deterministic bounded source inventory without adding adapters."""
    seen = []
    for row in observations or ():
        if not isinstance(row, dict):
            continue
        name = _source(row, source_field)
        if name and name not in seen:
            seen.append(name)
    allowed = seen[:maximum]
    # Inventory breadth is not entity-level corroboration. Only
    # summarize_observations / summarize_market_coverage may emit consensus.
    return dict(status=("SOURCE_INVENTORY_ONLY" if len(allowed) > 1 else
                         "SINGLE_SOURCE_UNCONFIRMED" if allowed else "VERI YOK"),
                source_count=len(allowed), sources=allowed,
                rejected_source_count=max(0, len(seen)-maximum),
                source_limit=maximum)


def summarize_observations(observations, *, entity_fields, value_field,
                           source_field="source", maximum=MAX_EVIDENCE_SOURCES,
                           approved_sources=APPROVED_OBSERVATION_SOURCES):
    """Group exact entity observations from approved sources only.

    Different values are always CONFLICT; one source never becomes consensus.
    Duplicate rows from the same source count as one independent observation.
    Unapproved source labels are rejected and cannot supply a second vote.
    """
    rows = [r for r in observations or () if isinstance(r, dict)]
    approved = {str(name).strip().upper() for name in approved_sources
                if isinstance(name, str) and name.strip()}
    eligible = [row for row in rows if _source(row, source_field) in approved]
    inventory = source_inventory(eligible, source_field=source_field, maximum=maximum)
    allowed = set(inventory["sources"])
    grouped = defaultdict(dict)
    rejected = 0
    unapproved = 0
    for row in rows:
        source = _source(row, source_field)
        if source is None:
            rejected += 1
            continue
        if source not in approved:
            unapproved += 1
            continue
        if source not in allowed:
            rejected += 1
            continue
        key = tuple(row.get(field) for field in entity_fields)
        value = row.get(value_field)
        if any(v is None or v == "" for v in key) or value is None:
            rejected += 1
            continue
        # A source can contribute only one value for an exact entity. If it
        # contradicts itself, retain both values and classify the entity CONFLICT.
        prior = grouped[key].get(source)
        if prior is None:
            grouped[key][source] = {value}
        else:
            prior.add(value)
    results = []
    for key, by_source in sorted(grouped.items(), key=lambda item: repr(item[0])):
        values = {value for source_values in by_source.values() for value in source_values}
        independent = len(by_source)
        if len(values) > 1:
            status = "CONFLICT"
        elif independent >= 2:
            status = "CONSENSUS"
        else:
            status = "SINGLE_SOURCE_UNCONFIRMED"
        results.append(dict(entity=dict(zip(entity_fields, key)), status=status,
                            value=next(iter(values)) if len(values) == 1 else None,
                            source_count=independent, sources=sorted(by_source),
                            conflicting_values=sorted((str(v) for v in values)) if status == "CONFLICT" else []))
    counts = {name: sum(row["status"] == name for row in results)
              for name in ("CONSENSUS", "CONFLICT", "SINGLE_SOURCE_UNCONFIRMED")}
    overall = ("CONFLICT" if counts["CONFLICT"] else
               "MULTI_SOURCE_CONSENSUS" if counts["CONSENSUS"] else
               "SINGLE_SOURCE_UNCONFIRMED" if counts["SINGLE_SOURCE_UNCONFIRMED"] else "VERI YOK")
    return dict(status=overall, source_count=inventory["source_count"],
                sources=inventory["sources"], source_limit=maximum,
                rejected_observation_count=rejected,
                rejected_source_count=inventory["rejected_source_count"],
                unapproved_source_count=unapproved,
                entity_count=len(results), counts=counts, entities=results)


def summarize_market_coverage(quotes, *, maximum=MAX_EVIDENCE_SOURCES):
    """Count independent providers on exact fixture/period/market/line identities.

    Prices from different bookmakers are not expected to be equal. This reports
    multi-provider line coverage, not a probability consensus or betting edge.
    """
    rows = []
    for wrapped in quotes or ():
        payload = (wrapped.get("payload", {}) if isinstance(wrapped, dict)
                   else getattr(wrapped, "payload", {}))
        source = payload.get("source_provider") if isinstance(payload,dict) else None
        if not isinstance(source,str) or not source.strip():
            from urllib.parse import urlsplit
            host=urlsplit(str(payload.get("source_url") or "")).hostname or ""
            source=({"api.the-odds-api.com":"THE_ODDS_API",
                     "v1.basketball.api-sports.io":"API_BASKETBALL",
                     "www.iddaa.com":"IDDAA","iddaa.com":"IDDAA"}.get(host,host.upper()))
        if not isinstance(source, str) or not source.strip():
            continue
        rows.append(dict(fixture_id=payload.get("fixture_id"),
                         period=payload.get("period", "FULL"),
                         market=payload.get("market"), line=payload.get("line"),
                         source=source.strip().upper(),
                         bookmaker=str(payload.get("bookmaker_id") or payload.get("bookmaker") or "")))
    inventory = source_inventory(rows, maximum=maximum)
    allowed = set(inventory["sources"])
    grouped = defaultdict(set)
    for row in rows:
        if row["source"] not in allowed or any(row[k] is None for k in ("fixture_id", "market", "line")):
            continue
        key = (row["fixture_id"], row["period"], row["market"], row["line"])
        grouped[key].add(row["source"])
    entities = []
    for key, sources in sorted(grouped.items(), key=lambda item: repr(item[0])):
        entities.append(dict(identity=dict(zip(("fixture_id", "period", "market", "line"), key)),
            status="VERIFIED_MULTI_SOURCE_LINE" if len(sources) >= 2 else "SINGLE_SOURCE_UNCONFIRMED",
            source_count=len(sources), sources=sorted(sources)))
    verified = any(x["status"] == "VERIFIED_MULTI_SOURCE_LINE" for x in entities)
    multi_coverage = len(inventory["sources"]) > 1
    status = ("VERIFIED_MULTI_SOURCE_LINE" if verified else
              "MULTI_SOURCE_COVERAGE_NO_EXACT_LINE_CONSENSUS" if multi_coverage else
              "SINGLE_SOURCE_UNCONFIRMED" if entities else "VERI YOK")
    return dict(status=status, source_count=inventory["source_count"], sources=inventory["sources"],
                source_limit=maximum, entity_count=len(entities), entities=entities,
                note="Exact fixture/period/market/line identity is required. Bookmaker prices are not averaged or treated as consensus probabilities.")
