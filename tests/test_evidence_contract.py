"""Synthetic offline contract tests; no media, models, DB, or services."""
import copy
import hashlib
import json
import socket
import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch

from director_v2.capabilities import BY_NAME, DirectorCapabilities
from director_v2.evidence_contract import BINDING_FIELDS, VERSION, assess


def fixture():
    raw = '{"source":"synthetic", "values":[0.1,0.2]}\r\n'
    binding = {
        "source_sha": "a" * 64, "shot_id": "synthetic-shot",
        "script_version": "script-fixture-v1", "board_version": "board-fixture-v1",
        "predicate_id": "fixture-ratio-v1", "tool_version": "synthetic-tool-v1",
    }
    scope = {
        "method": "synthetic-ratio", "unit": "ratio", "sample_count": 2,
        "sample_range": {"start": 0, "end": 2, "unit": "frame_index", "end_exclusive": True},
    }
    record = {
        "protocol": VERSION, "binding": copy.deepcopy(binding), "quality": "unknown",
        "scope": copy.deepcopy(scope), "values": [0.1, 0.2],
        "receipt": {
            "kind": "tool_call",
            "sha256": hashlib.sha256(raw.encode()).hexdigest(),
            "request_id": "fixture-request", "response_id": "fixture-response", "tool_name": "fixture-tool",
        },
    }
    return record, binding, scope, raw


class EvidenceContractTests(unittest.TestCase):
    def test_matching_unknown_measurement_is_reusable_without_approval(self):
        args = fixture()
        before = copy.deepcopy(args)
        result = assess(*args)
        self.assertTrue(result["reusable"])
        self.assertEqual(result["quality"], "unknown")
        self.assertFalse(result["overall_passed"])
        self.assertFalse(result["execution_verified"])
        self.assertEqual(args, before)

    def test_each_binding_change_invalidates_reuse_and_preserves_original(self):
        for key in BINDING_FIELDS:
            with self.subTest(field=key):
                record, current, scope, raw = fixture()
                record["quality"] = "pass"
                before = copy.deepcopy(record)
                current[key] = "b" * 64 if key == "source_sha" else "changed-version"
                result = assess(record, current, scope, raw)
                self.assertTrue(result["valid"])
                self.assertTrue(result["expectations_valid"])
                self.assertFalse(result["reusable"])
                self.assertEqual(result["quality"], "unknown")
                self.assertEqual(result["recorded_quality"], "pass")
                self.assertIn("binding_changed:" + key, result["issues"])
                self.assertEqual(record, before)

    def test_missing_or_unknown_bindings_are_never_wildcards(self):
        for key in BINDING_FIELDS:
            for bad in (None, "unknown", "UNKNOWN", "", " unknown ", "null", "None", "N/A", "DESENSITIZED", 0, []):
                for target in ("record", "current"):
                    with self.subTest(field=key, bad=bad, target=target):
                        record, current, scope, raw = fixture()
                        (record["binding"] if target == "record" else current)[key] = bad
                        self.assertFalse(assess(record, current, scope, raw)["reusable"])
            record, current, scope, raw = fixture()
            del record["binding"][key]
            self.assertFalse(assess(record, current, scope, raw)["reusable"])

    def test_digest_does_not_strip_bom_whitespace_or_normalize_newlines(self):
        record, current, scope, raw = fixture()
        for changed in (raw.strip(), raw.replace("\r\n", "\n"), "\ufeff" + raw, raw + " "):
            with self.subTest(raw=changed):
                self.assertFalse(assess(record, current, scope, changed)["receipt_matches"])

    def test_scope_changes_and_invalid_sample_boundaries(self):
        for key in ("unit", "method", "sample_count"):
            record, current, scope, raw = fixture()
            scope[key] = 3 if key == "sample_count" else "different-unit-or-method"
            result = assess(record, current, scope, raw)
            self.assertIn("scope_changed", result["issues"])
            self.assertTrue(result["valid"])
        for bad in (True, float("nan"), float("inf"), -1, "0"):
            record, current, scope, raw = fixture()
            record["scope"]["sample_range"]["start"] = bad
            self.assertFalse(assess(record, current, scope, raw)["reusable"])
        record, current, scope, raw = fixture()
        scope["sample_range"]["end_exclusive"] = False
        self.assertFalse(assess(record, current, scope, raw)["reusable"])
        record, current, scope, raw = fixture()
        scope["sample_range"]["end"] = 10 ** 1000
        self.assertFalse(assess(record, current, scope, raw)["reusable"])

    def test_zero_samples_are_explicit_without_inferred_verdict(self):
        record, current, scope, raw = fixture()
        scope["sample_count"] = record["scope"]["sample_count"] = 0
        record["values"] = []
        result = assess(record, current, scope, raw)
        self.assertTrue(result["valid"])
        self.assertEqual(result["quality"], "unknown")

    def test_only_scalar_quality_is_accepted_and_no_value_becomes_approval(self):
        for status in (True, None, [], ["pass"], {"status": "pass"}, "not_applicable", "PASS"):
            record, current, scope, raw = fixture()
            record["quality"] = status
            self.assertFalse(assess(record, current, scope, raw)["reusable"])
        for status in ("pass", "fail", "unknown"):
            record, current, scope, raw = fixture()
            record["quality"] = status
            result = assess(record, current, scope, raw)
            self.assertEqual(result["quality"], status)
            self.assertFalse(result["overall_passed"])
            self.assertFalse(result["production_gate_enabled"])

    def test_malformed_record_returns_unknown_instead_of_crashing(self):
        for malformed in (None, [], True, {}, {"quality": "pass"}):
            _, current, scope, raw = fixture()
            self.assertFalse(assess(malformed, current, scope, raw)["reusable"])
        for target in ("receipt", "scope", "binding"):
            record, current, scope, raw = fixture()
            record[target] = None
            self.assertFalse(assess(record, current, scope, raw)["reusable"])

    def test_receipt_association_and_protocol_are_required(self):
        for key in ("kind", "request_id", "response_id", "tool_name", "sha256"):
            record, current, scope, raw = fixture()
            del record["receipt"][key]
            self.assertFalse(assess(record, current, scope, raw)["reusable"])
        record, current, scope, raw = fixture()
        record["protocol"] = "unknown-legacy-protocol"
        self.assertFalse(assess(record, current, scope, raw)["reusable"])

    def test_dispatch_uses_existing_native_path_without_any_io(self):
        record, current, scope, raw = fixture()
        params = {"record": record, "current_binding": current, "expected_scope": scope, "raw_receipt": raw}
        # Bypass constructor: validation requires neither DB nor filesystem setup.
        cap = object.__new__(DirectorCapabilities)
        def forbidden(*args, **kwargs):
            raise AssertionError("IO is forbidden in read-only contract validation")
        with patch("builtins.open", forbidden), patch.object(socket.socket, "connect", forbidden), \
                patch.object(subprocess, "Popen", forbidden), patch.object(DirectorCapabilities, "db", forbidden), \
                patch.object(DirectorCapabilities, "archive_result", forbidden), \
                patch.object(DirectorCapabilities, "project_write", forbidden), \
                patch.object(Path, "open", forbidden), patch.object(Path, "mkdir", forbidden), \
                patch.object(DirectorCapabilities, "project_read", forbidden), \
                patch.object(DirectorCapabilities, "manage", forbidden):
            result = cap.call("synthetic-session", "validate_readonly_evidence", params)
        self.assertEqual(result, assess(**params))
        self.assertEqual(set(BY_NAME["validate_readonly_evidence"]["function"]["parameters"]["required"]), set(params))
        # Ensures schema and result remain transportable JSON, without NaN.
        json.dumps(result, allow_nan=False)

    def test_invalid_expectations_do_not_relabel_or_modify_history(self):
        for current, scope in ((None, {}), ({}, None), ([], [])):
            record, _, _, raw = fixture()
            before = copy.deepcopy(record)
            result = assess(record, current, scope, raw)
            self.assertTrue(result["valid"])
            self.assertFalse(result["expectations_valid"])
            self.assertFalse(result["reusable"])
            self.assertEqual(record, before)

    def test_diagnostic_does_not_certify_fabricated_receipt_or_quality(self):
        record, current, scope, raw = fixture()
        record["quality"] = "pass"
        result = assess(record, current, scope, raw)
        # Exact integrity is deliberately distinct from authenticated execution.
        self.assertTrue(result["reusable"])
        self.assertEqual(result["quality"], "pass")
        for key in ("execution_verified", "receipt_association_verified", "quality_verified", "current_state_verified", "overall_passed"):
            self.assertFalse(result[key])
        self.assertEqual(result["reuse_scope"], "supplied_contract_only")

    def test_empty_half_open_range_cannot_contain_samples(self):
        record, current, scope, raw = fixture()
        record["scope"]["sample_range"]["end"] = 0
        result = assess(record, current, scope, raw)
        self.assertFalse(result["valid"])
        self.assertIn("record.scope.sample_range:empty_range_with_samples", result["issues"])
        record["scope"]["sample_count"] = 0
        scope = copy.deepcopy(record["scope"])
        self.assertTrue(assess(record, current, scope, raw)["reusable"])

    def test_malformed_raw_receipt_and_nonfinite_values(self):
        record, current, scope, raw = fixture()
        for bad in (None, b"bytes", "", "\ud800", "x" * 2_000_001):
            with self.subTest(raw_type=type(bad).__name__, length=len(bad) if bad is not None else None):
                result = assess(record, current, scope, bad)
                self.assertFalse(result["valid"])
                self.assertEqual(result["quality"], "unknown")
        record["values"] = [float("nan")]
        self.assertIn("record:finite_json_required", assess(record, current, scope, raw)["issues"])

    def test_protocol_extra_fields_and_sha_are_not_silently_normalized(self):
        record, current, scope, raw = fixture()
        for changed in ("A" * 64, "a" * 63, "g" * 64, " " + "a" * 64):
            current["source_sha"] = changed
            self.assertFalse(assess(record, current, scope, raw)["reusable"])
        record, current, scope, raw = fixture()
        record["binding"]["source_sha256"] = record["binding"]["source_sha"]
        self.assertFalse(assess(record, current, scope, raw)["valid"])
        record, current, scope, raw = fixture()
        record["overall_passed"] = True
        self.assertFalse(assess(record, current, scope, raw)["valid"])

    def test_native_schema_has_only_four_required_args_and_no_approval_action(self):
        schema = BY_NAME["validate_readonly_evidence"]["function"]["parameters"]
        self.assertEqual(set(schema["properties"]), {"record", "current_binding", "expected_scope", "raw_receipt"})
        self.assertEqual(set(schema["required"]), set(schema["properties"]))
        self.assertIs(schema["additionalProperties"], False)

    def test_file_copy_receipt_is_distinct_and_never_invents_call_ids(self):
        record, current, scope, raw = fixture()
        record["receipt"] = {"kind": "file_copy", "sha256": record["receipt"]["sha256"], "record_name": "existing-record.json"}
        result = assess(record, current, scope, raw)
        self.assertTrue(result["reusable"])
        self.assertEqual(result["receipt_kind"], "file_copy")
        self.assertFalse(result["execution_verified"])
        record["receipt"]["request_id"] = "invented"
        self.assertFalse(assess(record, current, scope, raw)["valid"])

    def test_unknown_or_structured_receipt_kind_is_rejected(self):
        for kind in (None, "unknown", "file", [], {}, True):
            record, current, scope, raw = fixture()
            record["receipt"]["kind"] = kind
            self.assertFalse(assess(record, current, scope, raw)["valid"])


def sc3_fixture():
    folder = Path(__file__).parent / "fixtures/evidence_contract"
    raw_bytes = (folder / "sc3_04_audio_measurement.json").read_bytes()
    provenance = json.loads((folder / "sc3_04_version_source.json").read_text(encoding="utf-8"))
    evidence = json.loads(raw_bytes)
    # This is a test-only envelope over unchanged historical files, NOT a
    # production legacy adapter or fresh verification of the working machine.
    scope = {
        "method": evidence["binding"]["predicate_id"], "unit": "dBFS",
        "sample_count": evidence["decoded_pcm"]["sample_frames"],
        "sample_range": {"start": 0, "end": evidence["decoded_pcm"]["duration_s"],
                         "unit": "seconds", "end_exclusive": True},
    }
    record = {
        "protocol": VERSION, "binding": copy.deepcopy(evidence["binding"]),
        "quality": evidence["quality"], "scope": copy.deepcopy(scope),
        "receipt": {"kind": "file_copy", "sha256": hashlib.sha256(raw_bytes).hexdigest(),
                    "record_name": "当前原音轨完整测量.json"},
        "values": {"rms_dbfs": evidence["rms_dbfs"], "peak_dbfs": evidence["peak_dbfs"]},
    }
    return record, provenance["binding"], scope, raw_bytes.decode("utf-8"), provenance


class SC3HistoricalSampleTests(unittest.TestCase):
    def test_g01_sc3_binding_matches_explicit_captured_version_sources(self):
        record, current, scope, raw, provenance = sc3_fixture()
        self.assertEqual(current["shot_id"], "SC3-04")
        self.assertEqual(provenance["project_revision"], 317)
        self.assertEqual(set(provenance["version_source"]), set(BINDING_FIELDS))
        self.assertEqual(provenance["version_source"]["board_version"], "实际production_pipeline.plan_id")
        result = assess(record, current, scope, raw)
        self.assertTrue(result["valid"])
        self.assertTrue(result["binding_matches"])
        self.assertTrue(result["reusable"])
        self.assertFalse(result["current_state_verified"])

    def test_g01_sc3_each_missing_or_unknown_field_returns_explicit_reason(self):
        for field in BINDING_FIELDS:
            for missing in (True, False):
                record, current, scope, raw, _ = sc3_fixture()
                if missing:
                    del record["binding"][field]
                else:
                    record["binding"][field] = "unknown"
                result = assess(record, current, scope, raw)
                self.assertFalse(result["reusable"])
                reason = "missing" if missing else "unknown_or_invalid"
                self.assertIn(f"record.binding.{field}:{reason}", result["issues"])
                record, current, scope, raw, _ = sc3_fixture()
                if missing:
                    del current[field]
                else:
                    current[field] = "unknown"
                result = assess(record, current, scope, raw)
                self.assertTrue(result["valid"])
                self.assertFalse(result["reusable"])
                self.assertIn(f"current_binding.{field}:{reason}", result["issues"])

    def test_g02_sc3_each_changed_binding_refuses_reuse_without_rewriting(self):
        for field in BINDING_FIELDS:
            record, current, scope, raw, _ = sc3_fixture()
            before = copy.deepcopy(record)
            current[field] = "b" * 64 if field == "source_sha" else "new-binding"
            result = assess(record, current, scope, raw)
            self.assertTrue(result["valid"])
            self.assertFalse(result["reusable"])
            self.assertIn("binding_changed:" + field, result["issues"])
            self.assertEqual(record, before)

    def test_g03_sc3_signal_record_stays_unknown_without_machine_execution(self):
        record, current, scope, raw, provenance = sc3_fixture()
        result = assess(record, current, scope, raw)
        self.assertEqual(result["recorded_quality"], "unknown")
        self.assertEqual(result["quality"], "unknown")
        for key in ("overall_passed", "execution_verified", "current_state_verified", "quality_verified", "media_approval_changed"):
            self.assertFalse(result[key])
        self.assertIn("未重新测量", provenance["scope_note"])
        self.assertEqual(result["receipt_kind"], "file_copy")


if __name__ == "__main__":
    unittest.main()
