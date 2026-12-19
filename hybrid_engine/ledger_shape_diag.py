"""Counts-only, read-only labels for the /accuracy diagnostic.

Never emits values, payloads, ids or free text. Helpers never raise; failures
return a fixed label so the authoritative report verdict remains untouched.
"""
import re
from collections import Counter

_VERSION = re.compile(r"[A-Za-z0-9_.-]{1,40}")
_TYPE_NAME = re.compile(r"[A-Za-z0-9_]{1,30}")
_ID = re.compile(r"[A-Za-z0-9_.-]{1,64}")
_MISSING = object()
_LIMIT = 16
_MAX_IDS = 64
UNAVAILABLE = "DIAGNOSTIC_UNAVAILABLE"
_FIELDS = (
    "provider", "league", "season_start_year", "start_ts_utc",
    "home_team_id", "away_team_id",
)


def _num(value):
    return type(value) in (int, float)


def _dig(obj, *path):
    for key in path:
        if not isinstance(obj, dict) or key not in obj:
            return _MISSING
        obj = obj[key]
    return obj


def _type_label(value):
    name = type(value).__name__
    return name if _TYPE_NAME.fullmatch(name) else "other"


def _seq(value):
    kind = type(value).__name__
    size = len(value)
    if not size:
        return f"{kind}:empty"
    head = value[:_LIMIT]
    truncated = size > _LIMIT
    if any(isinstance(item, dict) for item in head):
        return f"{kind}:of_dict" + (":truncated" if truncated else "")
    if all(isinstance(item, (list, tuple)) for item in head):
        widths = {len(item) for item in head}
        if len(widths) != 1:
            return f"{kind}:ragged" + (":truncated" if truncated else "")
        width = next(iter(widths))
        numeric = all(_num(number) for item in head
                      for number in item[:_LIMIT])
        inner_truncated = any(len(item) > _LIMIT for item in head)
        suffix = "" if numeric else ":non_int_float"
        if truncated or inner_truncated:
            suffix += ":truncated"
        return f"{kind}[{size}x{width}]{suffix}"
    if all(_num(item) for item in head):
        return f"{kind}[{size}]:flat" + (":truncated" if truncated else "")
    return f"{kind}:mixed" + (":truncated" if truncated else "")


def quarters_shape(value):
    """Return a bounded type/shape label, never the source value."""
    if value is None:
        return "None"
    if isinstance(value, dict):
        if set(value) == {"home", "away"}:
            inner = [
                _seq(value[side]) if isinstance(value[side], (list, tuple))
                else _type_label(value[side])
                for side in ("home", "away")
            ]
            return f"dict:home_away({inner[0]},{inner[1]})"
        return f"dict:{min(len(value), 99)}keys"
    if isinstance(value, (list, tuple)):
        return _seq(value)
    return _type_label(value)


def shape_key(model_version, value):
    """'<model_version>|<shape>'; bounded and exception-safe."""
    try:
        valid = (
            isinstance(model_version, str)
            and _VERSION.fullmatch(model_version) is not None
        )
        return f"{model_version if valid else 'OTHER'}|{quarters_shape(value)}"
    except Exception:
        return f"OTHER|{UNAVAILABLE}"


def _id_set(value):
    """Accept only a bounded, unique list/tuple of short provider-id strings."""
    if not isinstance(value, (list, tuple)) or not 1 <= len(value) <= _MAX_IDS:
        return None
    if any(
        not isinstance(item, str) or not _ID.fullmatch(item)
        for item in value
    ):
        return None
    if len(set(value)) != len(value):
        return None
    return set(value)


def _identity_diff(fixtures, forecast, context):
    if not isinstance(fixtures, (list, tuple)) or not fixtures:
        return "EMPTY_PAYLOAD", {"payload_fixtures": 0}
    ids = _id_set(_dig(forecast, "provider_fixture_ids"))
    if ids is None:
        return "FORECAST_PROVIDER_IDS_MALFORMED", {
            "payload_fixtures": len(fixtures),
        }

    expected = {
        "provider": context["provider"],
        "league": context["league"],
        "season_start_year": context["season_start_year"],
        "start_ts_utc": _dig(forecast, "fixture_start_utc"),
        "home_team_id": _dig(forecast, "home", "provider_id"),
        "away_team_id": _dig(forecast, "away", "provider_id"),
    }
    missing = [field for field, value in expected.items()
               if value is _MISSING]
    detail = {"payload_fixtures": len(fixtures)}
    if missing:
        detail["forecast_fields_missing"] = missing

    linked = []
    unreadable = 0
    for game in fixtures:
        provider_ids = _id_set(_dig(game, "provider_fixture_ids"))
        if provider_ids is None:
            unreadable += 1
        elif provider_ids & ids:
            linked.append(game)
    detail["provider_id_candidates"] = len(linked)
    if unreadable:
        detail["fixtures_unreadable"] = unreadable
    if not linked:
        return (
            "CANDIDATE_FIELDS_MISSING" if unreadable
            else "PROVIDER_IDS_ABSENT"
        ), detail

    comparable = [field for field in _FIELDS if expected[field] is not _MISSING]
    per_candidate = []
    incomparable = 0
    type_mismatches = Counter()
    differences = Counter()
    for game in linked:
        observed = {field: _dig(game, field) for field in comparable}
        if any(value is _MISSING for value in observed.values()):
            incomparable += 1
            continue
        type_diff = [
            field for field in comparable
            if type(observed[field]) is not type(expected[field])
        ]
        value_diff = [
            field for field in comparable
            if type(observed[field]) is type(expected[field])
            and observed[field] != expected[field]
        ]
        for field in type_diff:
            type_mismatches[field] += 1
        for field in value_diff:
            differences[field] += 1
        per_candidate.append((type_diff, value_diff))

    if incomparable:
        detail["candidates_incomparable"] = incomparable
    if type_mismatches:
        detail["type_mismatches"] = dict(sorted(type_mismatches.items()))
    if differences:
        detail["candidates_differing"] = dict(sorted(differences.items()))
    if not per_candidate:
        return "CANDIDATE_FIELDS_MISSING", detail

    best_types, best_values = min(
        per_candidate,
        key=lambda pair: (
            len(pair[0]) + len(pair[1]), len(pair[1]), pair[0], pair[1]
        ),
    )
    if best_types:
        return "TYPE_MISMATCH_" + "_".join(best_types), detail
    if best_values:
        return "DIFFERS_" + "_".join(best_values), detail
    return (
        "COMPARED_FIELDS_INCOMPLETE" if missing
        else "COMPARED_FIELDS_EQUAL_UNEXPLAINED"
    ), detail


def identity_diff(fixtures, forecast, context):
    """Compare all six canonical-id inputs on provider-id-linked candidates.

    No identifiers or raw values are returned. Context contains only the
    expected provider, normalized league and season-start year.
    """
    try:
        return _identity_diff(fixtures, forecast, context)
    except Exception:
        return UNAVAILABLE, {}
