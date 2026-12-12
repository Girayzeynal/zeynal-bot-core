"""Bounded, source-independent consensus diagnostics for existing evidence adapters.

This module performs no I/O and registers no providers. Callers supply only
fixture-bound observations already obtained through existing source adapters.
The hard cap is 16 distinct source identities per evidence packet.
"""
from collections import defaultdict

MAX_EVIDENCE_SOURCES = 16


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
    return dict(status="MULTI_SOURCE" if len(allowed) > 1 else
                "SINGLE_SOURCE_UNCONFIRMED" if allowed else "VERI YOK",
                source_count=len(allowed), sources=allowed,
                rejected_source_count=max(0, len(seen)-maximum),
                source_limit=maximum)


def summarize_observations(observations, *, entity_fields, value_field,
                           source_field="source", maximum=MAX_EVIDENCE_SOURCES):
    """Group exact entity observations and classify agreement without majority voting.

    Different values are always CONFLICT; one source never becomes consensus.
    Duplicate rows from the same source count as one independent observation.
    """
    rows = [r for r in observations or () if isinstance(r, dict)]
    inventory = source_inventory(rows, source_field=source_field, maximum=maximum)
    allowed = set(inventory["sources"])
    grouped = defaultdict(dict)
    rejected = 0
    for row in rows:
        source = _source(row, source_field)
        if source is None or source not in allowed:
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
                entity_count=len(results), counts=counts, entities=results)
