"""Historical text-only fixtures + explicitly synthetic mutations; no media IO."""
import builtins
import asyncio
import copy
import csv
import hashlib
import io
import json
import math
import os
from pathlib import Path
import socket
import sqlite3
import statistics
import subprocess
from decimal import localcontext
from unittest.mock import patch

import pytest
from jsonschema import validate

from director_v2 import blind_package as bp
from director_v2.capabilities import DirectorCapabilities, TOOLS

FIXTURES = Path(__file__).parent / "fixtures" / "blind_package"
GROUPS = {
    "SC1-01": ["S16", "S19", "S24"], "SC1-02": ["S10", "S23"], "SC1-04": ["S29"],
    "SC2-06": ["S07", "S08", "S20", "S22"], "SC3-03": ["S15"], "SC3-04": ["S01", "S06"],
    "SC3-07": ["S02", "S03"], "SC3-11": ["S04"], "SC4-01": ["S11", "S18"],
    "SC4-04": ["S12", "S28"], "SC4-06": ["S14", "S25"], "SC4-08": ["S21", "S26"],
    "SC4-09": ["S13"], "SC6-04": ["S09", "S30"], "SC6-05": ["S27"],
    "SC6-09": ["S05"], "SC6-10": ["S17"],
}


def digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def load():
    # read_bytes/decode preserves BOM and original CRLF for exact document SHA.
    documents = {k: (FIXTURES / (k + (".csv" if k == "feedback" else ".json"))).read_bytes().decode("utf-8")
                 for k in bp.ROLES}
    audit = json.loads(documents["audit"])
    bindings = {r["row_id"]: r for r in json.loads(documents["bindings"])["rows"]}
    groups = json.loads(documents["groups"])
    expected = {"file_sha256": {k: digest(v) for k, v in documents.items()}, "group_ids": sorted(GROUPS),
                "rows": {r["id"]: {"shot_group_id": r["human_binding"]["shot_id"],
                                    "parent_source_sha": r["parent_source_sha"],
                                    "human": bindings[r["id"]]["human_blind_clip_binding_from_map"],
                                    "person": bindings[r["id"]]["person_binding_original_receipt"],
                                    "audio": bindings[r["id"]]["audio_binding_existing_A_audit"],
                                    "person_model_sha": r["person_model_sha"], "person_worker_sha": r["person_worker_sha"]}
                         for r in audit["rows"]}}
    assert groups["groups"] == GROUPS
    return documents, expected


def rewrite(documents, expected, role, value):
    documents[role] = json.dumps(value, ensure_ascii=False)
    expected["file_sha256"][role] = digest(documents[role])


def audit_mutation(change):
    documents, expected = load()
    value = json.loads(documents["audit"])
    change(value["rows"][0])
    rewrite(documents, expected, "audit", value)
    return bp.assess(documents, expected)


def assert_safety(result):
    assert result["quality"] == "unknown"
    assert result["production_body_label"] is None
    assert result["production_threshold"] is None
    assert result["independent_sample_count"] is None
    assert result["statistical_independence"] == "unknown"
    assert result["threshold_proposals"] == []
    assert result["approval_validated"] is False
    for key in ("automatic_threshold_enabled", "production_gate_enabled", "overall_passed", "native_reviews_imported"):
        assert result[key] is False


def test_30_rows_17_exact_related_version_groups():
    result = bp.assess(*load())
    assert result["status"] == "ok", result
    assert result["row_count"] == 30 and result["shot_group_count"] == 17
    assert {k: v["row_ids"] for k, v in result["shot_groups"].items()} == GROUPS
    assert result["distinct_parent_byte_hash_count"] == result["distinct_clip_byte_hash_count"] == 30
    assert result["overall"]["historical_overall_label_counts"] == {"能用": 18, "边界": 8, "不行": 4}
    assert_safety(result)
    assert all(row["body_quality"] == row["audio_quality"] == row["text_quality"] == "unknown"
               and row["production_body_label"] is None for row in result["rows"])


def test_original_feedback_and_all_contributor_bindings():
    documents, expected = load()
    result = bp.assess(documents, expected)
    feedback = {r["编号"]: r for r in csv.DictReader(io.StringIO(documents["feedback"].removeprefix("\ufeff")))}
    for row in result["rows"]:
        label = row["historical_label"]
        assert label["original_words"] == feedback[row["row_id"]]["备注"]
        assert label["original"] == feedback[row["row_id"]]["结论_能用_不行_边界"]
        assert label["scope"] == "overall_clip_only" and label["component_attribution"] == "unknown"
    for group in [result["overall"], *result["shot_groups"].values(), *result["same_parent_byte_source_groups"].values()]:
        for name, metric in group["metrics"].items():
            domain = bp.METRICS[name][2]
            for contributor in metric["contributors"]:
                assert contributor["binding"] == expected["rows"][contributor["row_id"]][domain]
                assert set(bp.BINDING_FIELDS) <= set(contributor["binding"])


def test_descriptive_stats_recompute_and_existing_correlation_reference():
    documents, expected = load()
    result = bp.assess(documents, expected)
    audit = json.loads(documents["audit"])
    for name, (source, field, _, _, _) in bp.METRICS.items():
        original = audit["rows"] if source == "audit" else json.loads(documents["parameters"])
        values = [r[field] for r in original if r.get(field) is not None]
        stat = result["overall"]["metrics"][name]
        assert stat["n_rows"] == len(values)
        assert stat["mean"] == pytest.approx(statistics.mean(values), abs=1e-12)
        assert stat["median"] == pytest.approx(statistics.median(values), abs=1e-12)
        assert stat["min"] == min(values) and stat["max"] == max(values)
    for field, fit in audit["fits"].items():
        name = "audio_f32_rms_dbfs" if field == "audio_rms_dbfs" else field
        assert result["overall"]["metrics"][name]["spearman_with_historical_overall_ordinal"] == pytest.approx(fit["spearman"], abs=1e-12)
    # Int16 cache and float32 PCM are explicitly separate; neither is body/text truth.
    row = result["rows"][0]
    assert row["legacy_int16_metrics"]["rms_dbfs"] != row["metrics"]["audio_f32_rms_dbfs"]
    assert row["legacy_metrics_binding_status"].startswith("unknown")
    assert row["CER"] is None and row["text_roi_legibility"] is None


@pytest.mark.parametrize("role", bp.ROLES)
def test_changed_file_fail_closed(role):
    documents, expected = load()
    documents[role] += " "
    result = bp.assess(documents, expected)
    assert result["code"] == "document_changed" and result["status"] == "invalidated"
    assert_safety(result)


@pytest.mark.parametrize("domain", ["human", "person", "audio"])
@pytest.mark.parametrize("field", bp.BINDING_FIELDS)
def test_every_six_field_binding_change_invalidates(domain, field):
    documents, expected = load()
    expected["rows"]["S01"][domain][field] = "0" * 64 if field == "source_sha" else "changed-version"
    result = bp.assess(documents, expected)
    assert result["status"] == "invalidated", result
    assert result["code"] in {"binding_changed", "source_changed"}


@pytest.mark.parametrize("unknown", [None, "", "unknown", " UNKNOWN "])
def test_unknown_binding_never_wildcard(unknown):
    documents, expected = load()
    expected["rows"]["S01"]["person"]["tool_version"] = unknown
    result = bp.assess(documents, expected)
    assert result["status"] == "unknown" and result["code"] == "binding_unknown"


@pytest.mark.parametrize("key", ["person_model_sha", "person_worker_sha"])
def test_changed_model_or_worker(key):
    result = audit_mutation(lambda row: row.update({key: "0" * 64}))
    assert result["status"] == "invalidated" and result["code"] == "model_changed"


@pytest.mark.parametrize("field,value", [("audio_rms_dbfs", True), ("person_box_union_median", -1),
                                        ("person_box_union_median", 1.1), ("person_detected_frames", 49),
                                        ("person_detected_frames", 1.5), ("audio_rms_dbfs", "-50"),
                                        ("decoded_abs_ge_1_fraction", -0.1), ("audio_rms_dbfs", float("inf"))])
def test_invalid_numbers(field, value):
    result = audit_mutation(lambda row: row.update({field: value}))
    assert result["status"] == "error", result
    assert result["code"] == "invalid_numeric"


def test_null_metrics_are_missing_not_zero():
    documents, expected = load()
    data = json.loads(documents["audit"])
    for row in data["rows"]:
        row["audio_rms_dbfs"] = None
    rewrite(documents, expected, "audit", data)
    result = bp.assess(documents, expected)
    stat = result["overall"]["metrics"]["audio_f32_rms_dbfs"]
    assert stat["n_rows"] == 0 and stat["missing_rows"] == 30
    assert stat["mean"] is None and stat["median"] is None and stat["contributors"] == []
    assert stat["spearman_with_historical_overall_ordinal"] is None
    assert result["overall"]["metrics"]["audio_f32_abs_ge_1_scalar_count"]["n_rows"] == 30


@pytest.mark.parametrize("role,key,container", [("parameters", "id", None), ("feedback", "编号", None),
    ("mapping", "id", "items"), ("groups", "row_id", "rows"), ("bindings", "row_id", "rows"), ("audit", "id", "rows")])
def test_duplicate_or_missing_rows(role, key, container):
    documents, expected = load()
    if role == "feedback":
        documents[role] += documents[role].splitlines(keepends=True)[1]
        expected["file_sha256"][role] = digest(documents[role])
    else:
        value = json.loads(documents[role]); rows = value[container] if container else value
        rows.append(copy.deepcopy(rows[0]));rewrite(documents, expected, role, value)
    assert bp.assess(documents, expected)["code"] == "duplicate_row_id"


def test_no_silent_intersection():
    documents, expected = load()
    data = json.loads(documents["audit"]);data["rows"].pop()
    rewrite(documents, expected, "audit", data)
    assert bp.assess(documents, expected)["code"] == "row_set_mismatch"


@pytest.mark.parametrize("key,value", [("human_original_label", "不行"), ("human_notes", "rewritten"), ("ordinal", True)])
def test_conflicting_labels_rejected(key, value):
    assert audit_mutation(lambda row: row.update({key: value}))["code"] == "label_conflict"


def test_group_mismatch_not_independent_source():
    documents, expected = load()
    value = json.loads(documents["groups"])
    value["groups"]["SC1-01"].remove("S16");value["groups"]["SC1-02"].append("S16")
    rewrite(documents, expected, "groups", value)
    result = bp.assess(documents, expected)
    assert result["code"] == "group_changed"


def test_same_parent_in_different_shot_groups_remains_one_byte_source():
    documents, expected = load()
    roles = {k: json.loads(v) for k, v in documents.items() if k != "feedback"}
    parent = expected["rows"]["S01"]["parent_source_sha"]
    expected["rows"]["S02"]["parent_source_sha"] = parent
    for role, container, id_key in (("parameters", None, "id"), ("mapping", "items", "id"),
                                   ("audit", "rows", "id"), ("groups", "rows", "row_id")):
        rows = roles[role][container] if container else roles[role]
        for row in rows:
            if row[id_key] == "S02": row["parent_source_sha"] = parent
            if role == "groups" and row[id_key] in {"S01", "S02"}:
                row["same_parent_byte_source_row_ids"] = ["S01", "S02"]
    for row in roles["bindings"]["rows"]:
        if row["row_id"] == "S02": row["parent_original_source_binding"]["source_sha"] = parent
    roles["groups"]["distinct_parent_byte_hashes_in_records"] = 29
    for role, value in roles.items(): rewrite(documents, expected, role, value)
    roles["audit"]["prior_parameter_file_sha"] = expected["file_sha256"]["parameters"]
    rewrite(documents, expected, "audit", roles["audit"])
    result = bp.assess(documents, expected)
    assert result["status"] == "ok", result
    assert result["same_parent_byte_source_groups"][parent]["row_ids"] == ["S01", "S02"]
    assert result["distinct_parent_byte_hash_count"] == 29 and result["shot_group_count"] == 17
    assert_safety(result)


def test_no_samples_explicit():
    documents, expected = load()
    for role in bp.ROLES:
        if role == "feedback": documents[role] = documents[role].splitlines(keepends=True)[0]
        else:
            data = json.loads(documents[role])
            if role == "parameters": data = []
            else:
                data["items" if role == "mapping" else "rows"] = []
                if role == "groups":
                    data["groups"] = {};data["group_ids"] = []
                    for key in ("row_count", "shot_group_count", "distinct_parent_byte_hashes_in_records",
                                "distinct_blind_clip_byte_hashes_in_records"): data[key] = 0
            documents[role] = json.dumps(data, ensure_ascii=False)
        expected["file_sha256"][role] = digest(documents[role])
    value = json.loads(documents["audit"])
    value["feedback_sha"] = expected["file_sha256"]["feedback"]
    value["prior_parameter_file_sha"] = expected["file_sha256"]["parameters"]
    rewrite(documents, expected, "audit", value)
    expected["rows"] = {};expected["group_ids"] = []
    result = bp.assess(documents, expected)
    assert result["code"] == "no_samples" and result["status"] == "unknown"
    assert result["row_count"] == 0 and result["overall"]["metrics"]["person_box_union_median"]["mean"] is None


def test_unordered_rows_fixed_descriptive_output_and_input_unchanged():
    documents, expected = load();before = copy.deepcopy((documents, expected))
    result = bp.assess(documents, expected)
    assert (documents, expected) == before
    assert result == bp.assess(documents, expected)
    data = json.loads(documents["audit"]);data["rows"].reverse()
    rewrite(documents, expected, "audit", data)
    reordered = bp.assess(documents, expected)
    for key in ("rows", "overall", "shot_groups", "same_parent_byte_source_groups"):
        assert reordered[key] == result[key]
    result["rows"][0]["bindings"]["human"]["source_sha"] = "mutated output"
    assert before[1]["rows"] == expected["rows"]


@pytest.mark.parametrize("xs,ys,want", [([1,2,3],[1,2,3],1), ([1,2,3],[3,2,1],-1),
    ([1,1],[1,2],None), ([],[],None), ([1],[2],None), ([1,1,2],[2,2,3],1)])
def test_reused_tied_rank_statistic(xs, ys, want):
    assert bp._spearman(xs, ys) == want


def test_no_io_in_native_hook_schema_and_forbidden_approval_options():
    documents, expected = load()
    schema = next(t["function"]["parameters"] for t in TOOLS if t["function"]["name"] == "import_blind_package_statistics")
    validate({"documents": documents, "expected": expected}, schema)
    host = object.__new__(DirectorCapabilities)  # avoids constructor's SQLite setup
    def denied(*args, **kwargs): raise AssertionError("pure handler attempted IO")
    with patch.object(builtins, "open", denied), patch.object(io, "open", denied), \
         patch.object(os, "open", denied), patch.object(sqlite3, "connect", denied), \
         patch.object(socket.socket, "connect", denied), patch.object(subprocess, "Popen", denied), \
         patch.object(DirectorCapabilities, "archive_result", denied), patch.object(DirectorCapabilities, "project_write", denied):
        result = host.call("offline", "import_blind_package_statistics", {"documents": documents, "expected": expected})
        assert result["status"] == "ok", result
        assert host.call("offline", "import_blind_package_statistics", {"documents": documents, "expected": expected,
                          "approval": {"approved": True}})["code"] == "invalid_input"
        assert_safety(result)


@pytest.mark.parametrize("documents,expected", [(None,None), ({},{}), ({"parameters": 1},{}), ([],[]),
    ({k:"" for k in bp.ROLES}, {"file_sha256":{},"rows":{},"group_ids":[]})])
def test_malformed_inputs_have_receipts(documents, expected):
    result = bp.assess(documents, expected)
    assert result["status"] in {"error", "unknown"}
    assert_safety(result)


def test_duplicate_json_key():
    documents, expected = load()
    documents["mapping"] = '{"items":[],"items":[]}'
    expected["file_sha256"]["mapping"] = digest(documents["mapping"])
    assert bp.assess(documents, expected)["code"] == "duplicate_json_key"


def test_malformed_csv_row_rejected():
    documents, expected = load()
    documents["feedback"] += "S99,能用\n"
    expected["file_sha256"]["feedback"] = digest(documents["feedback"])
    assert bp.assess(documents, expected)["code"] == "invalid_csv_row"


def test_missing_reviewer_attestation():
    documents, expected = load()
    documents["feedback"] = documents["feedback"].replace("总导演,是,", "总导演,否,", 1)
    expected["file_sha256"]["feedback"] = digest(documents["feedback"])
    value = json.loads(documents["audit"]);value["feedback_sha"] = expected["file_sha256"]["feedback"]
    rewrite(documents, expected, "audit", value)
    value = json.loads(documents["parameters"])
    for row in value: row["feedback_file_sha"] = expected["file_sha256"]["feedback"]
    rewrite(documents, expected, "parameters", value)
    value = json.loads(documents["audit"]);value["prior_parameter_file_sha"] = expected["file_sha256"]["parameters"]
    rewrite(documents, expected, "audit", value)
    assert bp.assess(documents, expected)["code"] == "review_attestation_missing"


@pytest.mark.parametrize("key", ["shot_group_id", "parent_source_sha"])
def test_pinned_group_or_parent_change(key):
    documents, expected = load()
    expected["rows"]["S01"][key] = "0" * 64 if key == "parent_source_sha" else "other-group"
    assert bp.assess(documents, expected)["status"] == "invalidated"


@pytest.mark.parametrize("key", ["shot_id", "script_version", "board_version"])
def test_parent_partial_binding_change(key):
    documents, expected = load()
    data = json.loads(documents["bindings"]);data["rows"][0]["parent_original_source_binding"][key] = "changed"
    rewrite(documents, expected, "bindings", data)
    assert bp.assess(documents, expected)["code"] == "binding_changed"


@pytest.mark.parametrize("start,end", [(-1,2), (0,0), (2,1), (True,2)])
def test_invalid_source_interval(start, end):
    documents, expected = load()
    data = json.loads(documents["mapping"]);data["items"][0].update(source_in_s=start, source_out_s=end)
    rewrite(documents, expected, "mapping", data)
    assert bp.assess(documents, expected)["code"] == "invalid_source_interval"


def test_pcm_fraction_denominator_conflict():
    result = audit_mutation(lambda row: row.update(decoded_abs_ge_1_sample_count=1, decoded_abs_ge_1_fraction=0))
    assert result["code"] == "numeric_conflict"


def test_pcm_scope_missing_unknown():
    assert audit_mutation(lambda row: row.pop("audio_pcm_sha"))["code"] == "audio_scope_unknown"


def test_existing_fits_and_apparent_approvals_never_effective():
    documents, expected = load()
    data = json.loads(documents["audit"])
    data["fits"] = {"person": {"production_threshold": .15, "approved": True, "quality": "pass"}}
    data["production_thresholds_auto_applied"] = True
    rewrite(documents, expected, "audit", data)
    result = bp.assess(documents, expected)
    assert result["status"] == "ok", result
    assert_safety(result)
    assert all(row["production_threshold"] is None and row["body_quality"] == "unknown" for row in result["rows"])


def test_oversized_text_rejected_before_parsing():
    with patch.object(bp, "MAX_BYTES", 100):
        assert bp.assess(*load())["code"] == "input_too_large"


def test_corrupt_json_has_explicit_error():
    documents, expected = load();documents["mapping"] = "{broken"
    expected["file_sha256"]["mapping"] = digest(documents["mapping"])
    assert bp.assess(documents, expected)["status"] == "error"


def test_same_clip_conflicting_overall_labels_retained_not_resolved():
    documents, expected = load()
    # Synthetic S04 uses S01 bytes and shot while retaining S04's '不行' label.
    data = {k: json.loads(v) for k, v in documents.items() if k != "feedback"}
    first = expected["rows"]["S01"];second = expected["rows"]["S04"]
    for domain in ("human", "person", "audio"):
        for key in ("source_sha", "shot_id"):
            second[domain][key] = first[domain][key]
    second["shot_group_id"] = first["shot_group_id"]
    clip, shot = first["human"]["source_sha"], first["shot_group_id"]
    p = next(row for row in data["parameters"] if row["id"] == "S04")
    p.update(blind_source_sha=clip, shot_id=shot)
    for domain in ("human_review_binding_v1", "parameter_binding_v1"):
        p[domain].update(source_sha=clip, shot_id=shot)
    m = next(row for row in data["mapping"]["items"] if row["id"] == "S04")
    m["binding_v1"].update(source_sha=clip, shot_id=shot)
    a = next(row for row in data["audit"]["rows"] if row["id"] == "S04")
    for domain in ("human_binding", "person_binding", "audio_binding"):
        a[domain].update(source_sha=clip, shot_id=shot)
    b = next(row for row in data["bindings"]["rows"] if row["row_id"] == "S04")
    for domain in ("human_blind_clip_binding_from_map", "person_binding_original_receipt", "person_binding_existing_A_audit", "audio_binding_existing_A_audit"):
        b[domain].update(source_sha=clip, shot_id=shot)
    b["parent_original_source_binding"]["shot_id"] = shot
    g = next(row for row in data["groups"]["rows"] if row["row_id"] == "S04")
    g.update(blind_source_sha=clip, shot_group_id=shot)
    del data["groups"]["groups"]["SC3-11"]
    data["groups"]["groups"][shot].append("S04")
    for row in data["groups"]["rows"]:
        if row["shot_group_id"] == shot: row["same_shot_related_row_ids"] = ["S01", "S04", "S06"]
    expected["group_ids"].remove("SC3-11")
    data["groups"]["group_ids"].remove("SC3-11")
    data["groups"]["shot_group_count"] = 16
    data["groups"]["distinct_blind_clip_byte_hashes_in_records"] = 29
    for role, value in data.items(): rewrite(documents, expected, role, value)
    data["audit"]["prior_parameter_file_sha"] = expected["file_sha256"]["parameters"]
    rewrite(documents, expected, "audit", data["audit"])
    result = bp.assess(documents, expected)
    assert result["status"] == "ok", result
    assert result["same_clip_byte_source_groups"][clip] == ["S01", "S04"]
    assert result["conflicting_historical_labels_by_clip_sha"][clip] == ["S01", "S04"]
    assert_safety(result)


def test_caller_decimal_context_cannot_change_statistics():
    documents, expected = load()
    original = bp.assess(documents, expected)
    with localcontext() as context:
        context.prec = 2
        context.Emax = 5
        assert bp.assess(documents, expected) == original


def test_existing_autonomous_native_route_without_workbench_call():
    from director_v2.autonomous import AutonomousDirector
    documents, expected = load()
    director = object.__new__(AutonomousDirector)
    director.capabilities = object.__new__(DirectorCapabilities)
    class OfflineStore:
        def get(self, root_id): return {"session_id": "synthetic-offline"}
    class ForbiddenWorkbench:
        def __getattr__(self, key): raise AssertionError("M02 must not call workbench")
    director.store = OfflineStore();director.workbench = ForbiddenWorkbench()
    result = asyncio.run(director._invoke("synthetic-root", {"function": {
        "name": "import_blind_package_statistics", "arguments": json.dumps({"documents": documents, "expected": expected})}}, {}))
    assert result["status"] == "ok", result
    assert_safety(result)
