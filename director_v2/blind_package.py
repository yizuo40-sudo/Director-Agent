"""Pure import of the existing B handoff formats, never a threshold fitter.

The caller supplies exact UTF-8 texts plus independently selected expectations.
Hashes/bindings prove consistency with those expectations, not host authenticity,
current media validity, reviewer signatures, or statistical independence.
"""
from __future__ import annotations

import collections
import csv
import hashlib
import io
import json
import math
import re
import statistics
from decimal import Context, Decimal, localcontext

from .inspection_receipts import (BINDING_FIELDS, ReceiptProblem, binding_check,
                                  canonical_sha, digest_string, integer, number,
                                  receipt, require)

VERSION = "B-readonly-group-statistics@v1"
ROLES = ("parameters", "feedback", "mapping", "groups", "bindings", "audit")
MAX_BYTES = 16 * 1024 * 1024
MAX_ROWS = 300
LABEL = {"不行": 0, "边界": 1, "能用": 2}
PROPERTIES = {
    "documents": {"type": "object", "additionalProperties": False,
                  "properties": {key: {"type": "string", "maxLength": MAX_BYTES} for key in ROLES},
                  "required": list(ROLES)},
    "expected": {"type": "object", "description":
                 "Caller-selected file_sha256 by role, exact group_ids and rows by stable ID; "
                 "each row pins shot_group_id, parent_source_sha, human/person/audio six-field "
                 "bindings and person_model_sha/person_worker_sha. Not authenticated here."},
}
REQUIRED = ["documents", "expected"]

# Names/units retain the original int16 and A float32 measurements separately.
# key -> (source document, original field, binding domain, unit, value kind)
METRICS = {
    "person_box_union_median": ("audit", "person_box_union_median", "person", "rectangle_union/whole_frame", "ratio"),
    "person_detected_frames": ("audit", "person_detected_frames", "person", "frames_with_boxes", "count"),
    "person_measured_frames": ("audit", "person_measured_frames", "person", "frames", "count"),
    "whole_frame_sharpness_proxy": ("parameters", "whole_frame_sharpness_proxy", "person", "whole_frame_Laplacian_variance", "nonnegative"),
    "audio_f32_rms_dbfs": ("audit", "audio_rms_dbfs", "audio", "dBFS;float32_PCM_multichannel_RMS", "number"),
    "audio_f32_sample_peak_dbfs": ("audit", "audio_sample_peak_dbfs", "audio", "dBFS;float32_PCM_sample_peak", "number"),
    "integrated_lufs": ("audit", "integrated_lufs", "audio", "LUFS;ebur128", "number"),
    "true_peak_dbfs": ("audit", "true_peak_dbfs", "audio", "original_ebur128_log_dBFS_label;true_peak", "number"),
    "audio_f32_abs_ge_1_scalar_count": ("audit", "decoded_abs_ge_1_sample_count", "audio", "cross_channel_scalar_samples", "count"),
    "audio_f32_abs_ge_1_scalar_fraction": ("audit", "decoded_abs_ge_1_fraction", "audio", "count/cross_channel_scalar_samples", "ratio"),
    "audio_f32_clipped_100ms_windows": ("audit", "decoded_clipped_0_1s_windows", "audio", "100ms_windows", "count"),
}


def _result(status, code, **values):
    return {**receipt(status, code, **values), "protocol": VERSION,
            "statistical_independence": "unknown", "independent_sample_count": None,
            "production_body_label": None, "production_body_quality": "unknown",
            "production_audio_quality": "unknown", "production_text_quality": "unknown",
            "approval_validated": False, "approval_state": "not_evaluated_in_M02",
            "threshold_proposals": [], "threshold_proposals_reason": "not_computed_in_M02",
            "native_reviews_imported": False, "current_media_validity": "unknown"}


def _object(pairs):
    value = {}
    for key, item in pairs:
        require(key not in value, "duplicate_json_key", "Duplicate JSON key: " + key)
        value[key] = item
    return value


def _parse(text, role, expected_sha):
    require(isinstance(text, str), "invalid_document", role + " must be exact UTF-8 text")
    raw = text.encode("utf-8")  # BOM/newline bytes preserved; no path is opened.
    require(len(raw) <= MAX_BYTES, "input_too_large", role + " exceeds limit")
    require(digest_string(expected_sha), "expected_hash_missing", role, "unknown")
    require(hashlib.sha256(raw).hexdigest() == expected_sha, "document_changed", role, "invalidated")
    if role == "feedback":
        reader = csv.DictReader(io.StringIO(text.removeprefix("\ufeff"), newline=""), strict=True)
        columns = ["编号", "结论_能用_不行_边界", "备注", "审阅者", "已完整看听", "提交时间"]
        require(reader.fieldnames == columns, "invalid_csv_columns", "Existing feedback CSV columns required")
        rows = []
        for row in reader:
            require(None not in row and None not in row.values(), "invalid_csv_row", "CSV row width differs")
            rows.append(row)
            require(len(rows) <= MAX_ROWS, "too_many_rows", role)
        return rows
    def invalid_constant(value):
        raise ReceiptProblem("invalid_numeric", "Nonfinite JSON constant: " + value)
    return json.loads(text.removeprefix("\ufeff"), object_pairs_hook=_object, parse_constant=invalid_constant)


def _index(rows, key, role):
    require(isinstance(rows, list) and len(rows) <= MAX_ROWS, "invalid_rows", role)
    indexed = {}
    for row in rows:
        require(isinstance(row, dict), "invalid_row", role)
        ident = row.get(key)
        require(isinstance(ident, str) and re.fullmatch(r"S\d{2,3}", ident), "invalid_row_id", role)
        require(ident not in indexed, "duplicate_row_id", role + ":" + ident)
        indexed[ident] = row
    return indexed


def _same(left, right, code, detail):
    require(left == right, code, detail, "invalidated")


def _spearman(xs, ys):
    """Reuse fit-b-blind-feedback-v2.py ranks/spearman, without fit/predict/IO."""
    if len(xs) < 2:
        return None
    def ranks(xs):
        out = [0.] * len(xs)
        for value in set(xs):
            ids = [i for i, x in enumerate(xs) if x == value]
            rank = 1 + sum(x < value for x in xs) + (len(ids) - 1) / 2
            for i in ids:
                out[i] = rank
        return out
    a, b = ranks(xs), ranks(ys)
    am, bm = statistics.mean(a), statistics.mean(b)
    den = math.sqrt(sum((x-am)**2 for x in a) * sum((y-bm)**2 for y in b))
    return sum((x-am)*(y-bm) for x, y in zip(a, b))/den if den else None


def _describe(rows):
    """Rows remain the descriptive unit; groups/hash counts imply no independence."""
    metrics = {}
    for name, (_, _, domain, unit, _) in METRICS.items():
        contributors = [{"row_id": r["row_id"], "value": r["metrics"][name],
                         "binding": r["bindings"][domain], "parent_source_sha": r["parent_source_sha"]}
                        for r in rows if r["metrics"][name] is not None]
        values = [r["value"] for r in contributors]
        # Stable row ordering and decimal addition avoid order-dependent sums.
        # Context is local and explicit: caller Decimal settings cannot alter
        # reproducibility. 1024 digits cover finite float exponents and 300 rows.
        with localcontext(Context(prec=1024)):
            total = sum((Decimal(str(v)) for v in values), Decimal(0))
            mean = float(total / len(values)) if values else None
            median = float(statistics.median([Decimal(str(v)) for v in values])) if values else None
        require(all(v is None or number(v) for v in (mean, median)), "statistic_overflow", name)
        metrics[name] = {"unit": unit, "n_rows": len(values), "missing_rows": len(rows)-len(values),
                         "min": min(values) if values else None, "max": max(values) if values else None,
                         "mean": mean, "median": median, "contributors": contributors,
                         "spearman_with_historical_overall_ordinal": _spearman(
                             values, [r["historical_label"]["ordinal"] for r in rows
                                      if r["metrics"][name] is not None]),
                         "interpretation": "descriptive_only; no component attribution or inference"}
    return {"row_ids": [r["row_id"] for r in rows], "row_count": len(rows),
            "historical_overall_label_counts": {k: sum(r["historical_label"]["original"] == k for r in rows)
                                              for k in LABEL},
            "metrics": metrics, "statistical_independence": "unknown", "independent_sample_count": None}


def _import(documents, expected):
    require(isinstance(documents, dict) and set(documents) == set(ROLES), "invalid_documents", "Six existing formats required")
    require(isinstance(expected, dict) and set(expected) == {"file_sha256", "rows", "group_ids"},
            "invalid_expectations", "Explicit file hashes/rows/group IDs required")
    hashes, pinned = expected["file_sha256"], expected["rows"]
    require(isinstance(hashes, dict) and set(hashes) == set(ROLES), "expected_hash_missing", "All roles required", "unknown")
    require(isinstance(pinned, dict) and len(pinned) <= MAX_ROWS, "invalid_expectations", "Bounded pinned rows required")
    require(isinstance(expected["group_ids"], list) and all(isinstance(g, str) and g.strip() and
            g.strip().casefold() != "unknown" for g in expected["group_ids"])
            and len(expected["group_ids"]) == len(set(expected["group_ids"])), "invalid_groups", "Unique known group IDs required")
    require(all(isinstance(v, str) for v in documents.values()) and
            sum(len(v.encode("utf-8")) for v in documents.values()) <= MAX_BYTES, "input_too_large", "Bounded exact text required")
    data = {key: _parse(documents[key], key, hashes[key]) for key in ROLES}
    for key, container in (("mapping", "items"), ("groups", "rows"), ("bindings", "rows"), ("audit", "rows")):
        require(isinstance(data[key], dict), "invalid_document", key)
        data[key] = {**data[key], container: _index(data[key].get(container), "id" if key in {"mapping", "audit"} else "row_id", key)}
    indexes = {"parameters": _index(data["parameters"], "id", "parameters"),
               "feedback": _index(data["feedback"], "编号", "feedback"),
               **{key: data[key][container] for key, container in
                  (("mapping", "items"), ("groups", "rows"), ("bindings", "rows"), ("audit", "rows"))}}
    require(all(set(rows) == set(pinned) for rows in indexes.values()), "row_set_mismatch", "No silently dropped or unmatched rows")
    require(digest_string(data["audit"].get("feedback_sha")), "feedback_hash_missing", "Audit feedback reference required", "unknown")
    _same(data["audit"]["feedback_sha"], hashes["feedback"], "feedback_changed", "Audit references another CSV")
    _same(data["audit"].get("prior_parameter_file_sha"), hashes["parameters"], "parameters_changed", "Audit references another parameter file")
    rows = []
    for ident in sorted(pinned):
        p, f, m, g, b, a = (indexes[key][ident] for key in ROLES)
        e = pinned[ident]
        require(isinstance(e, dict), "invalid_expectations", ident)
        binding = m.get("binding_v1")
        binding_check(binding, e.get("human"))
        binding_check(p.get("human_review_binding_v1"), binding)
        binding_check(a.get("human_binding"), binding)
        binding_check(b.get("human_blind_clip_binding_from_map"), binding)
        bindings = {"human": binding, "person": a.get("person_binding"), "audio": a.get("audio_binding")}
        for domain, source_keys in (("person", ("person_binding_original_receipt", "person_binding_existing_A_audit")),
                                    ("audio", ("audio_binding_existing_A_audit",))):
            binding_check(bindings[domain], e.get(domain))
            for key in source_keys:
                binding_check(b.get(key), bindings[domain])
            for key in ("source_sha", "shot_id", "script_version", "board_version"):
                _same(bindings[domain][key], binding[key], "binding_changed", ident + ":" + domain + ":" + key)
        binding_check(p.get("parameter_binding_v1"), bindings["person"])
        for key in ("person_model_sha", "person_worker_sha"):
            require(digest_string(a.get(key)) and digest_string(e.get(key)), "model_binding_unknown", ident + ":" + key, "unknown")
            _same(a[key], e[key], "model_changed", ident + ":" + key)
        group = binding["shot_id"]
        _same(group, e.get("shot_group_id"), "group_changed", ident)
        _same(group, g.get("shot_group_id"), "group_changed", ident)
        _same(group, p.get("shot_id"), "group_changed", ident)
        parent = m.get("parent_source_sha")
        require(digest_string(parent), "parent_source_unknown", ident, "unknown")
        for value in (e.get("parent_source_sha"), p.get("parent_source_sha"), a.get("parent_source_sha"),
                      g.get("parent_source_sha"), b.get("parent_original_source_binding", {}).get("source_sha")):
            _same(value, parent, "source_changed", ident + ":parent")
        for key in ("shot_id", "script_version", "board_version"):
            _same(b["parent_original_source_binding"].get(key), binding[key], "binding_changed", ident + ":parent:" + key)
        for value in (p.get("blind_source_sha"), g.get("blind_source_sha")):
            _same(value, binding["source_sha"], "source_changed", ident + ":clip")
        start, end = m.get("source_in_s"), m.get("source_out_s")
        require(number(start) and number(end) and 0 <= start < end, "invalid_source_interval", ident)
        _same((g.get("source_in_s"), g.get("source_out_s")), (start, end), "source_interval_changed", ident)
        _same(p.get("feedback_file_sha"), hashes["feedback"], "feedback_changed", ident)
        label, note = f["结论_能用_不行_边界"], f["备注"]
        require(label in LABEL, "invalid_label", ident)
        require(f["审阅者"] == "总导演" and f["已完整看听"] == "是", "review_attestation_missing", ident, "unknown")
        for value in (p.get("human_judgment"), a.get("human_original_label")):
            _same(value, label, "label_conflict", ident)
        for value in (p.get("human_notes"), a.get("human_notes")):
            _same(value, note, "label_conflict", ident + ":original_words")
        require(type(p.get("ordinal")) is int and type(a.get("ordinal")) is int and
                p["ordinal"] == a["ordinal"] == LABEL[label], "label_conflict", ident + ":ordinal")
        require(p.get("human_complete_watch_listen_attestation") is True and a.get("human_full_watch_listen") == "是",
                "review_attestation_missing", ident, "unknown")
        metrics = {}
        for name, (source, field, _, _, kind) in METRICS.items():
            value = (a if source == "audit" else p).get(field)
            require(value is None or number(value), "invalid_numeric", ident + ":" + field)
            if value is not None:
                require(kind != "count" or integer(value), "invalid_numeric", ident + ":" + field)
                require(kind not in {"ratio", "nonnegative"} or value >= 0, "invalid_numeric", ident + ":" + field)
                require(kind != "ratio" or value <= 1, "invalid_numeric", ident + ":" + field)
            metrics[name] = value
        require(a.get("person_detected_frames") is None or a.get("person_measured_frames") is None or
                a["person_detected_frames"] <= a["person_measured_frames"], "invalid_numeric", ident + ":frame_counts")
        for left, right in (("person_box_union_median", "person_box_union_median"), ("measured_frames", "person_measured_frames"),
                            ("person_detected_frames", "person_detected_frames"), ("whole_frame_sharpness_proxy", "whole_frame_sharpness_proxy"),
                            ("integrated_lufs", "integrated_lufs"), ("true_peak_dbfs", "true_peak_dbfs")):
            _same(p.get(left), a.get(right), "numeric_conflict", ident + ":" + left)
        require(integer(a.get("audio_sample_rate"), 1) and integer(a.get("audio_channels"), 1)
                and integer(a.get("audio_sample_count"), 1) and digest_string(a.get("audio_pcm_sha")),
                "audio_scope_unknown", ident + ":PCM scope", "unknown")
        require(a["audio_sample_count"] % a["audio_channels"] == 0, "invalid_numeric", ident + ":scalar_sample_count")
        clipped, fraction = a.get("decoded_abs_ge_1_sample_count"), a.get("decoded_abs_ge_1_fraction")
        if clipped is not None:
            require(clipped <= a["audio_sample_count"], "invalid_numeric", ident + ":clipped_count")
            require(fraction is None or math.isclose(fraction, clipped/a["audio_sample_count"], rel_tol=0, abs_tol=1e-12),
                    "numeric_conflict", ident + ":clipping_fraction")
        rows.append({"row_id": ident, "shot_group_id": group, "parent_source_sha": parent,
                     "source_in_s": start, "source_out_s": end,
                     "bindings": bindings, "parent_binding": b.get("parent_original_source_binding"),
                     "parent_binding_status": "unknown; original parent predicate/tool not supplied",
                     "historical_label": {"original": label, "ordinal": LABEL[label], "original_words": note,
                                          "reviewer": f["审阅者"], "submitted_date_original": f["提交时间"],
                                          "full_watch_listen_attestation": f["已完整看听"],
                                          "scope": "overall_clip_only", "component_attribution": "unknown",
                                          "binding": binding, "feedback_sha256": hashes["feedback"],
                                          "provenance": "CSV ID joined through packaging map; not reviewer-signed SHA"},
                     "metrics": metrics,
                     "legacy_int16_metrics": {key: p.get(key) for key in
                                               ("rms_dbfs", "sample_peak_dbfs", "fullscale_samples", "fullscale_fraction")},
                     "legacy_metrics_binding_status": "unknown; cache/parent measurement provenance incomplete",
                     "existing_regex_flags": {key: p.get(key) for key in
                                              ("human_note_text_problem", "human_bubble_recommendation")},
                     "regex_flags_are_human_attribution": False,
                     "person_model_sha": a["person_model_sha"], "person_worker_sha": a["person_worker_sha"],
                     "audio_pcm_metadata": {key: a[key] for key in
                                            ("audio_sample_rate", "audio_channels", "audio_sample_count", "audio_pcm_sha")},
                     "production_body_label": None, "production_threshold": None,
                     "body_quality": "unknown", "audio_quality": "unknown", "text_quality": "unknown",
                     "CER": None, "text_roi_legibility": None})
    grouped = collections.defaultdict(list)
    same_source = collections.defaultdict(list)
    same_clip = collections.defaultdict(list)
    for row in rows:
        grouped[row["shot_group_id"]].append(row)
        same_source[row["parent_source_sha"]].append(row)
        same_clip[row["bindings"]["human"]["source_sha"]].append(row)
    actual_groups = {key: [r["row_id"] for r in values] for key, values in sorted(grouped.items())}
    declared_groups = data["groups"].get("groups")
    require(isinstance(declared_groups, dict) and all(isinstance(v, list) and len(v) <= MAX_ROWS and all(isinstance(i, str) for i in v)
            and len(v) == len(set(v)) for v in declared_groups.values()), "invalid_groups", "Group members must be unique IDs")
    _same({k: sorted(v) for k, v in declared_groups.items()}, actual_groups, "group_changed", "Declared groups disagree with rows")
    _same(sorted(grouped), sorted(expected["group_ids"]), "group_changed", "Expected group coverage differs")
    for key, count in (("row_count", len(rows)), ("shot_group_count", len(grouped)),
                       ("distinct_parent_byte_hashes_in_records", len(same_source)),
                       ("distinct_blind_clip_byte_hashes_in_records", len(same_clip))):
        if key in data["groups"]:
            require(type(data["groups"][key]) is int and data["groups"][key] == count,
                    "group_count_conflict", key)
    if "group_ids" in data["groups"]:
        _same(sorted(data["groups"]["group_ids"]), sorted(grouped), "group_changed", "Extract group IDs disagree")
    for row in rows:
        declared = indexes["groups"][row["row_id"]]
        for key, actual in (("same_parent_byte_source_row_ids", same_source[row["parent_source_sha"]]),
                            ("same_shot_related_row_ids", grouped[row["shot_group_id"]])):
            _same(sorted(declared.get(key, [])), [r["row_id"] for r in actual], "group_changed", row["row_id"] + ":" + key)
    return _result("ok" if rows else "unknown", "imported" if rows else "no_samples",
                   document_sha256=hashes, expected_canonical_sha256=canonical_sha(expected),
                   row_count=len(rows), shot_group_count=len(grouped),
                   distinct_parent_byte_hash_count=len(same_source), distinct_clip_byte_hash_count=len(same_clip),
                   group_unit="same_shot_related_versions; not independent physical sources",
                   statistics_unit="supplied_rows; duplicates retained and explicitly listed",
                   rows=rows, overall=_describe(rows),
                   shot_groups={key: _describe(values) for key, values in sorted(grouped.items())},
                   same_parent_byte_source_groups={key: _describe(values) for key, values in sorted(same_source.items())},
                   same_clip_byte_source_groups={key: [r["row_id"] for r in values] for key, values in sorted(same_clip.items())},
                   conflicting_historical_labels_by_clip_sha={key: [r["row_id"] for r in values] for key, values in sorted(same_clip.items())
                                                              if len({r["historical_label"]["original"] for r in values}) > 1},
                   method="min/max/decimal mean/median + tied-rank Spearman; no fit, CV, inference or threshold decision")


def assess(documents, expected):
    """Total diagnostic for malformed, unknown or changed supplied B records."""
    try:
        # Return only detached JSON data: input dictionaries cannot mutate receipts.
        return json.loads(json.dumps(_import(documents, expected), ensure_ascii=False, allow_nan=False))
    except ReceiptProblem as error:
        return _result(error.status, error.code, detail=str(error))
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError, RecursionError, csv.Error) as error:
        return _result("error", "invalid_input", detail=type(error).__name__)
