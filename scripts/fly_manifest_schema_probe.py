#!/usr/bin/env python3
"""Read-only, value-free schema summary for the production V3 manifest."""
import hashlib
import json
import stat
import sys
from pathlib import Path

ROOT = Path("/data")
RELATIVE_MANIFEST = Path("v3-compact/incoming/zeynal-fly-shadow.KdK85L/package/manifest.json")
MAX_BYTES = 1024 * 1024
MAX_KEYS = 200
MAX_LIST_SAMPLES = 5


def type_name(value):
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, str):
        return "string"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    if isinstance(value, dict):
        return "object"
    if isinstance(value, list):
        return "array"
    return "unknown"


def summarize_document(document):
    summary = {"top_level_type": type_name(document)}
    if isinstance(document, dict):
        keys = sorted(document.keys(), key=lambda item: str(item))
        summary["top_level_keys"] = [
            {"key": key, "type": type_name(document[key])}
            for key in keys[:MAX_KEYS]
        ]
        summary["top_level_key_count"] = len(keys)
        summary["top_level_keys_truncated"] = len(keys) > MAX_KEYS
    elif isinstance(document, list):
        summary["top_level_item_count"] = len(document)
        counts = {}
        for item in document:
            kind = type_name(item)
            counts[kind] = counts.get(kind, 0) + 1
        summary["top_level_item_type_counts"] = counts
        samples = []
        for item in document[:MAX_LIST_SAMPLES]:
            sample = {"type": type_name(item)}
            if isinstance(item, dict):
                keys = sorted(item.keys(), key=lambda key: str(key))
                sample["keys"] = [
                    {"key": key, "type": type_name(item[key])}
                    for key in keys[:MAX_KEYS]
                ]
                sample["key_count"] = len(keys)
                sample["keys_truncated"] = len(keys) > MAX_KEYS
            samples.append(sample)
        summary["list_item_shape_samples"] = samples
    return summary


def summarize_node(value, depth=0, budget=None):
    """Return a bounded structural schema; never include scalar values."""
    if budget is None:
        budget = {"nodes": 0, "truncated": False}
    budget["nodes"] += 1
    if budget["nodes"] > 1000:
        budget["truncated"] = True
        return {"type": type_name(value), "truncated": True}
    result = {"type": type_name(value)}
    if depth >= 8:
        if isinstance(value, (dict, list)):
            result["children_truncated"] = True
            budget["truncated"] = True
        return result
    if isinstance(value, dict):
        keys = sorted(value.keys(), key=lambda item: str(item))
        result["key_count"] = len(keys)
        result["keys"] = []
        for key in keys[:MAX_KEYS]:
            result["keys"].append({
                "key": key,
                "schema": summarize_node(value[key], depth + 1, budget),
            })
        if len(keys) > MAX_KEYS:
            result["keys_truncated"] = True
            budget["truncated"] = True
    elif isinstance(value, list):
        counts = {}
        for item in value:
            kind = type_name(item)
            counts[kind] = counts.get(kind, 0) + 1
        result["item_count"] = len(value)
        result["item_type_counts"] = counts
        result["item_schema_samples"] = [
            summarize_node(item, depth + 1, budget)
            for item in value[:MAX_LIST_SAMPLES]
        ]
        if len(value) > MAX_LIST_SAMPLES:
            result["samples_truncated"] = True
            budget["truncated"] = True
    return result


def main():
    candidate = ROOT / RELATIVE_MANIFEST
    cursor = ROOT
    for part in RELATIVE_MANIFEST.parts:
        cursor = cursor / part
        if cursor.is_symlink():
            raise RuntimeError("MANIFEST_PATH_CONTAINS_SYMLINK")
    resolved = candidate.resolve(strict=True)
    if ROOT.resolve() not in resolved.parents or not resolved.is_file():
        raise RuntimeError("MANIFEST_PATH_OUTSIDE_DATA_ROOT_OR_NOT_FILE")
    metadata = resolved.stat()
    if not stat.S_ISREG(metadata.st_mode) or metadata.st_size <= 0 or metadata.st_size > MAX_BYTES:
        raise RuntimeError("MANIFEST_SIZE_LIMIT_OR_NOT_REGULAR_FILE")
    raw = resolved.read_bytes()
    document = json.loads(raw.decode("utf-8"))
    if not isinstance(document, (dict, list)):
        raise RuntimeError("MANIFEST_TOP_LEVEL_TYPE_UNSUPPORTED")
    schema_budget = {"nodes": 0, "truncated": False}
    payload_schema = summarize_node(document.get("payload"), budget=schema_budget) if isinstance(document, dict) and "payload" in document else None
    result = {
        "status": "MANIFEST_SCHEMA_SUMMARY",
        "path": str(RELATIVE_MANIFEST),
        "bytes": len(raw),
        "sha256": hashlib.sha256(raw).hexdigest(),
        **summarize_document(document),
        "payload_schema": payload_schema,
        "payload_schema_truncated": schema_budget["truncated"],
        "manifest_values_emitted": False,
        "production_data_modified": False,
    }
    print("MANIFEST_SCHEMA_PROBE_JSON:" + json.dumps(result, ensure_ascii=False, sort_keys=True))


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(json.dumps({
            "status": "MANIFEST_SCHEMA_PROBE_FAILED",
            "error_type": type(exc).__name__,
            "error": str(exc),
            "production_data_modified": False,
        }, sort_keys=True), file=sys.stderr)
        raise SystemExit(1)
