"""Pure validation of explicitly supplied evidence; no IO or production approval."""
from __future__ import annotations

import hashlib
import json
import math
import re

VERSION = "readonly-evidence-v1"
BINDING_FIELDS = (
    "source_sha", "shot_id", "script_version", "board_version", "predicate_id", "tool_version",
)
QUALITY = ("pass", "fail", "unknown")
PROPERTIES = {
    "record": {"type": "object"},
    "current_binding": {"type": "object"},
    "expected_scope": {"type": "object"},
    "raw_receipt": {"type": "string", "maxLength": 2_000_000},
}
REQUIRED = list(PROPERTIES)
_SHA = re.compile(r"[0-9a-f]{64}\Z")
_UNKNOWN = {"unknown", "null", "none", "n/a", "na", "unset", "undefined", "desensitized", "<unknown>"}


def _known(value):
    return isinstance(value, str) and bool(value) and value == value.strip() and value.casefold() not in _UNKNOWN


def _keys(value, required, optional=()):
    return isinstance(value, dict) and set(required) <= value.keys() <= set(required) | set(optional)


def _binding(value, label, issues):
    if not isinstance(value, dict):
        issues.append(f"{label}:object_required")
        return False
    valid = True
    for key in BINDING_FIELDS:
        if key not in value:
            issues.append(f"{label}.{key}:missing")
            valid = False
    if set(value) - set(BINDING_FIELDS):
        issues.append(f"{label}:unexpected_fields")
        valid = False
    for key in BINDING_FIELDS:
        if key not in value:
            continue
        if not _known(value[key]):
            issues.append(f"{label}.{key}:unknown_or_invalid")
            valid = False
    if "source_sha" in value and (not isinstance(value["source_sha"], str) or not _SHA.fullmatch(value["source_sha"])):
        issues.append(f"{label}.source_sha:invalid_sha256")
        valid = False
    return valid


def _number(value):
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        return False


def _scope(value, label, issues):
    if not _keys(value, ("method", "unit", "sample_range", "sample_count")):
        issues.append(f"{label}:scope_fields_required")
        return False
    valid = True
    for key in ("method", "unit"):
        if not _known(value[key]):
            issues.append(f"{label}.{key}:unknown_or_invalid")
            valid = False
    if type(value["sample_count"]) is not int or value["sample_count"] < 0:
        issues.append(f"{label}.sample_count:nonnegative_integer_required")
        valid = False
    span = value["sample_range"]
    if not _keys(span, ("start", "end", "unit", "end_exclusive")):
        issues.append(f"{label}.sample_range:range_fields_required")
        return False
    if not (_number(span["start"]) and _number(span["end"]) and 0 <= span["start"] <= span["end"]):
        issues.append(f"{label}.sample_range:invalid_bounds")
        valid = False
    if not _known(span["unit"]) or type(span["end_exclusive"]) is not bool:
        issues.append(f"{label}.sample_range:unit_and_boundary_required")
        valid = False
    if (_number(span["start"]) and _number(span["end"]) and span["start"] == span["end"]
            and span["end_exclusive"] is True and type(value["sample_count"]) is int
            and value["sample_count"] > 0):
        issues.append(f"{label}.sample_range:empty_range_with_samples")
        valid = False
    return valid


def assess(record, current_binding, expected_scope, raw_receipt):
    """Check a v1 record against explicit caller expectations and exact UTF-8 receipt.

    ``valid`` describes the supplied record and receipt; ``expectations_valid``
    describes caller expectations. A changed target leaves a structurally valid
    historical record valid, but makes it non-reusable for that target.
    A matching receipt hash verifies supplied bytes, not the truth or provenance of
    a tool execution or the declared request/response IDs. Current bindings/scope
    must come from a trusted host caller.
    Legacy records require an explicit adapter; no version/hash aliases are guessed.
    A reusable measurement may still have unknown quality and is never approval.
    """
    issues = []
    record_issues = []
    expectation_issues = []
    result = {
        "protocol": VERSION, "valid": False, "binding_matches": False,
        "expectations_valid": False,
        "scope_matches": False, "receipt_matches": False, "reusable": False,
        "recorded_quality": "unknown", "quality": "unknown", "issues": issues,
        "overall_passed": False, "media_approval_changed": False,
        "production_gate_enabled": False, "execution_verified": False,
        "receipt_association_verified": False, "quality_verified": False,
        "current_state_verified": False, "receipt_kind": "unknown",
        "reuse_scope": "supplied_contract_only",
    }
    if not _keys(record, ("protocol", "binding", "quality", "scope", "receipt"), ("values",)):
        issues.append("record:record_fields_required")
        return result
    try:
        json.dumps(record, allow_nan=False)
    except (ValueError, TypeError, OverflowError, RecursionError):
        issues.append("record:finite_json_required")
        return result
    if record["protocol"] != VERSION:
        record_issues.append("record:unsupported_protocol")
    quality = record["quality"]
    if not isinstance(quality, str) or quality not in QUALITY:
        record_issues.append("record.quality:scalar_pass_fail_unknown_required")
    else:
        result["recorded_quality"] = quality
    recorded_binding_valid = _binding(record["binding"], "record.binding", record_issues)
    current_binding_valid = _binding(current_binding, "current_binding", expectation_issues)
    if recorded_binding_valid and current_binding_valid:
        changed = [key for key in BINDING_FIELDS if record["binding"][key] != current_binding[key]]
        result["binding_matches"] = not changed
        issues.extend(f"binding_changed:{key}" for key in changed)
    recorded_scope_valid = _scope(record["scope"], "record.scope", record_issues)
    expected_scope_valid = _scope(expected_scope, "expected_scope", expectation_issues)
    if recorded_scope_valid and expected_scope_valid:
        # Type validation above prevents bool/int equality masking changed bounds.
        result["scope_matches"] = record["scope"] == expected_scope
        if not result["scope_matches"]:
            issues.append("scope_changed")
    receipt = record["receipt"]
    kind = receipt.get("kind") if isinstance(receipt, dict) else None
    if kind == "tool_call":
        association = ("request_id", "response_id", "tool_name")
    elif kind == "file_copy":
        association = ("record_name",)
    else:
        association = ()
    receipt_valid = kind in ("tool_call", "file_copy") and _keys(receipt, ("kind", "sha256", *association))
    if receipt_valid:
        receipt_valid = (
            isinstance(receipt["sha256"], str) and bool(_SHA.fullmatch(receipt["sha256"]))
            and all(_known(receipt[key]) for key in association)
        )
    if kind in ("tool_call", "file_copy"):
        result["receipt_kind"] = kind
    if not receipt_valid:
        record_issues.append("record.receipt:hash_and_association_required")
    if not isinstance(raw_receipt, str) or not raw_receipt or len(raw_receipt) > 2_000_000:
        record_issues.append("raw_receipt:nonempty_bounded_text_required")
    else:
        try:
            raw = raw_receipt.encode("utf-8", errors="strict")
        except UnicodeEncodeError:
            record_issues.append("raw_receipt:invalid_utf8")
        else:
            if receipt_valid:
                result["receipt_matches"] = hashlib.sha256(raw).hexdigest() == receipt["sha256"]
                if not result["receipt_matches"]:
                    record_issues.append("raw_receipt:sha256_mismatch")
    issues.extend(record_issues)
    issues.extend(expectation_issues)
    result["valid"] = not record_issues
    result["expectations_valid"] = not expectation_issues
    result["reusable"] = (result["valid"] and result["expectations_valid"]
                          and result["binding_matches"] and result["scope_matches"]
                          and result["receipt_matches"])
    if result["reusable"]:
        result["quality"] = result["recorded_quality"]
    return result
