"""Bounded descriptive detail summaries; never an admission or calibration rule."""
from collections import Counter

DETAIL_FIELDS = ("predicted_quarters", "predicted_halves", "winner", "intervals")
MAX_DETAIL_EXAMPLES = 100


def fixture_key(row):
    return (row["league"], row["season"], row["fixture_id"])


def detail_bits(row):
    return tuple(bool(row.get(name)) and
                 not (name == "intervals" and isinstance(row.get(name), dict)
                      and row[name].get("status") == "UNSUPPORTED")
                 for name in DETAIL_FIELDS)


def describe_fixture(rows):
    """Classify observed optional fields, not forecast correctness."""
    bits = [detail_bits(row) for row in rows]
    if not bits or not any(any(b) for b in bits):
        return "MINIMAL_DETAIL"
    if all(all(b) for b in bits):
        return "DETAILED"
    return "PARTIAL"


def collect_fixture_details(pairs, density):
    fixtures = {}
    for rows in pairs.values():
        for candidate, base in rows:
            key = fixture_key(base)
            item = fixtures.setdefault(key, dict(fields_present=0, fields_missing=0, pairs=0))
            count = sum(detail_bits(candidate))
            item["fields_present"] += count
            item["fields_missing"] += len(DETAIL_FIELDS) - count
            item["pairs"] += 1
    for key, item in fixtures.items():
        item.update(density.get(key, {}))
    return fixtures


def merge_fixture_details(target, source):
    for key, fields in source.items():
        item = target.setdefault(key, Counter())
        item.update(fields)


def summarize_details(fixtures, *, example_limit=MAX_DETAIL_EXAMPLES, coverage_state="PENDING",
                      limit_reasons=()):
    counts = Counter()
    examples = []
    # Deterministic, bounded presentation. No match or mandatory evidence
    # is dropped from the paired calculations by this display budget.
    for key, row in sorted(fixtures.items()):
        present = row.get("fields_present", 0)
        missing = row.get("fields_missing", 0)
        state = "MINIMAL_DETAIL" if not present else ("PARTIAL" if missing else "DETAILED")
        counts[state] += 1
        if len(examples) < example_limit:
            examples.append(dict(league=key[0],season=key[1],fixture_id=key[2],
                                 detail_state=state,paired_rows=row.get("pairs",0),
                                 publications=row.get("publications",0),
                                 evidence_refs=row.get("evidence_refs",0)))
    omitted = len(fixtures) - len(examples)
    reasons = set(limit_reasons)
    if omitted:
        reasons.add("A3_DETAIL_DISPLAY_ROW_LIMIT")
    return dict(scope="OBSERVED_PAIRED_OPTIONAL_FIELDS_ONLY",coverage_state=coverage_state,
                fixture_counts={k:counts[k] for k in ("MINIMAL_DETAIL","PARTIAL","DETAILED")},
                unique_fixtures=len(fixtures),examples=examples,omitted_examples=omitted,
                example_limit=example_limit,detail_fields=list(DETAIL_FIELDS),
                limit_reasons=sorted(reasons),mandatory_evidence_skipped=False,
                full_archive_acceptance=False)
