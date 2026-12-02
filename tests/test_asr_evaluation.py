import asyncio
import copy
import json
from pathlib import Path
from types import SimpleNamespace

from jsonschema import validate
import pytest
from director_v2 import asr_evaluation as a
from director_v2.autonomous import AutonomousDirector
from director_v2.capabilities import BY_NAME, DirectorCapabilities
from director_v2.evidence_contract import BINDING_FIELDS


def case(text=None, observed=None, start=1, end=2):
    f = json.loads((Path(__file__).parent / "fixtures/asr_evaluation_v1.json").read_text(encoding="utf-8"))
    text = f["text"] if text is None else text; observed = text if observed is None else observed
    b = {"source_sha": "a" * 64, "shot_id": f["shot_id"], "script_version": f["script_version"],
         "board_version": f["board_version"], "predicate_id": "P-ASR-V1@v1", "tool_version": "host-fixture+faster-whisper-small@asr-worker-v1"}
    worker = {"kind": "asr_evidence", "model": "Systran/faster-whisper-small", "device": "cpu", "precision": "int8",
              "language": "zh", "duration": 3, "transcript": observed,
              "segments": [{"start": start, "end": end, "text": observed, "avg_logprob": -.2, "no_speech_prob": .1,
              "words": [{"start": start, "end": end, "word": observed, "probability": .9}]}]}
    return {"current_binding": copy.deepcopy(b), "audio": {"binding": copy.deepcopy(b), "sample_count": 24000,
             "duration_seconds": 3, "track_index": 0, "time_origin_seconds": 0, "condition": "normal"},
            "asr": {"binding": copy.deepcopy(b), "status": "transcribed", "worker_receipt": worker},
            "reference": {"binding": copy.deepcopy(b), "text": text, "start_seconds": 1, "end_seconds": 2}}


def scope(result):
    assert result["quality"] == result["speaker_identity"] == "unknown" and result["asr_executed"] is False
    assert not result["media_approval_changed"] and not result["production_gate_enabled"]
    assert result["current_binding_authenticated"] is False


def test_full_report_raw_words_timestamps_and_repeatability():
    inputs = case(); before = copy.deepcopy(inputs); result = a.assess_native(inputs)
    scope(result)
    assert result["technical_usability"] == "usable" and result["cer"] == result["boundary_error_ms"] == 0
    assert result["comparison"]["reference_raw"] == "没做过，但看过。"
    assert result == a.assess_native(inputs) and inputs == before


def test_decimal_ambient_context_does_not_change_boundary_result():
    from decimal import localcontext
    inputs = case(start=1.1201)
    expected = a.assess_native(inputs)
    with localcontext() as ctx:
        ctx.prec = 1
        assert a.assess_native(inputs) == expected


@pytest.mark.parametrize("errors,status", [(0, "usable"), (1, "usable"), (2, "usable"), (3, "unknown"), (4, "unknown"), (5, "unusable")])
def test_cer_thresholds_exact_and_middle_unknown(errors, status):
    text = "甲乙丙丁戊己庚辛壬癸abcdefghij"; observed = "z" * errors + text[errors:]
    result = a.assess_native(case(text, observed)); scope(result)
    assert result["text_usability"] == status and result["edits"] == errors and result["cer"] == errors / 20


@pytest.mark.parametrize("text,observed,status,edits", [("甲", "乙", "usable", 1), ("甲乙", "甲丙", "usable", 1),
    ("abcdefghij", "abcxefghij", "usable", 1), ("甲乙", "丙丁", "unusable", 2),
    ("甲乙丙", "甲乙", "usable", 1), ("甲乙", "甲乙丙", "usable", 1)])
def test_short_sentence_one_edit_exception(text, observed, status, edits):
    result = a.assess_native(case(text, observed)); assert result["text_usability"] == status and result["edits"] == edits


@pytest.mark.parametrize("start,error,status", [(1, 0, "usable"), (1.12, 120, "usable"), (1.1201, 120.1, "unknown"),
    (1.2, 200, "unknown"), (1.2001, 200.1, "unusable"), (.8, 200, "unknown"), (.799, 201, "unusable")])
def test_boundary_thresholds_have_no_floating_point_edge_reversal(start, error, status):
    result = a.assess_native(case(start=start)); assert result["boundary_usability"] == status
    assert result["boundary_error_ms"] == pytest.approx(error)


def test_end_boundary_and_time_origin_are_explicit():
    inputs = case(end=2.201); inputs["audio"]["time_origin_seconds"] = 10
    inputs["reference"].update(start_seconds=11, end_seconds=12)
    result = a.assess_native(inputs); assert result["boundary_error_ms"] == 201 and result["technical_usability"] == "unusable"


@pytest.mark.parametrize("text,expected", [("ＡＢＣ，１２３！", "ABC123"), ("十二个", "12个"), ("二〇二六年", "2026年"),
    ("一百零二", "102"), ("两百", "200"), ("一千零一十", "1010"), (" ", "")])
def test_normalization_is_explicit_and_conservative(text, expected):
    actual, issues = a.normalize(text); assert actual == expected and not issues


@pytest.mark.parametrize("text", ["二百三", "3万", "一亿", "一点二", "1百", "1.2", "1,000", "-1", "负一"])
def test_ambiguous_numbers_are_unknown_even_when_identical(text):
    result = a.assess_native(case(text)); assert result["technical_usability"] == "unknown"
    assert result["receipt_type"] == "numeric_normalization_unknown"


@pytest.mark.parametrize("condition", ["silence", "reversed", "wrong_track", "unknown"])
def test_refusal_set_never_certifies_transcript(condition):
    inputs = case(); inputs["audio"]["condition"] = condition
    result = a.assess_native(inputs); scope(result)
    assert result["technical_usability"] == "unknown" and result["receipt_type"] == "refusal_" + condition


@pytest.mark.parametrize("role", ["audio", "asr", "reference"])
@pytest.mark.parametrize("field", BINDING_FIELDS)
def test_each_sidecar_binding_change_including_model_has_explicit_receipt(role, field):
    inputs = case(); inputs[role]["binding"][field] = "b" * 64 if field == "source_sha" else "changed"
    result = a.assess_native(inputs); assert result["receipt_type"] == "binding_invalid_or_changed"
    assert role + ":binding_changed:" + field in result["issues"]


@pytest.mark.parametrize("field", BINDING_FIELDS)
def test_missing_or_unknown_binding_rejected(field):
    inputs = case(); inputs["current_binding"][field] = "unknown"
    assert a.assess_native(inputs)["receipt_type"] == "binding_invalid_or_changed"


@pytest.mark.parametrize("status,code", [("timeout", "asr_timeout"), ("error", "asr_error"), ("pending", "asr_unknown")])
def test_asr_failure_timeout_and_missing_execution_are_unknown(status, code):
    inputs = case(); inputs["asr"]["status"] = status
    result = a.assess_native(inputs); assert result["receipt_type"] == code and result["technical_usability"] == "unknown"


@pytest.mark.parametrize("field,value", [("sample_count", 0), ("duration_seconds", 0), ("sample_count", -1),
    ("sample_count", True), ("track_index", -1), ("duration_seconds", float("nan")), ("time_origin_seconds", -1)])
def test_invalid_or_empty_audio_metadata_never_passes(field, value):
    inputs = case(); inputs["audio"][field] = value
    result = a.assess_native(inputs); assert result["technical_usability"] == "unknown" and result["cer"] is None


@pytest.mark.parametrize("change", [lambda w: w.update(model="other"), lambda w: w.update(duration=4),
    lambda w: w.update(device="cuda"), lambda w: w.update(precision="float32"), lambda w: w.update(transcript=None)])
def test_worker_model_or_scope_change_is_explicit(change):
    inputs = case(); change(inputs["asr"]["worker_receipt"])
    assert a.assess_native(inputs)["receipt_type"] == "invalid_worker_receipt"


@pytest.mark.parametrize("change", [lambda w: w["segments"][0].update(words=[]), lambda w: w["segments"][0].update(text="different"),
    lambda w: w["segments"][0]["words"][0].update(start=-1), lambda w: w["segments"][0]["words"][0].update(end=4),
    lambda w: w["segments"][0]["words"][0].update(word="different"), lambda w: w["segments"][0]["words"][0].update(start=True),
    lambda w: w["segments"][0]["words"].append({"start": 1.5, "end": 2.2, "word": "overlap"})])
def test_missing_or_invalid_timestamp_truth_cannot_be_derived_from_container(change):
    inputs = case(); change(inputs["asr"]["worker_receipt"])
    result = a.assess_native(inputs); assert result["boundary_usability"] == "unknown" and result["technical_usability"] == "unknown"


@pytest.mark.parametrize("text,observed", [("", ""), ("甲", ""), ("。", "，"), ("x" * 2001, "x")])
def test_empty_or_oversized_text_is_unknown(text, observed):
    result = a.assess_native(case(text, observed)); assert result["technical_usability"] == "unknown"


def test_director_native_dispatch_reuses_pure_framework_without_asr_or_db():
    args = case(); cap = object.__new__(DirectorCapabilities)
    director = object.__new__(AutonomousDirector); director.capabilities = cap
    director.store = SimpleNamespace(get=lambda _: {"session_id": "fixture-session"})
    validate(args, BY_NAME["assess_asr_alignment"]["function"]["parameters"])
    call = {"function": {"name": "assess_asr_alignment", "arguments": json.dumps(args)}}
    result = asyncio.run(director._invoke("fixture-root", call, {}))
    assert result == a.assess_native(args) and result["technical_usability"] == "usable"


@pytest.mark.parametrize("extra,code", [({"source_sha256": "b" * 64}, "worker_source_changed"),
    ({"status": "uncertain"}, "asr_unknown"), ({"status": "unavailable"}, "asr_unknown"),
    ({"signal": {"digital_silence": True}}, "refusal_silence"), ({"signal": {"decoded_samples": 0}}, "empty_audio")])
def test_native_enriched_receipt_cannot_be_overridden_by_sidecar(extra, code):
    inputs = case(); inputs["asr"]["worker_receipt"].update(extra)
    result = a.assess_native(inputs)
    assert result["receipt_type"] == code and result["technical_usability"] == "unknown"


def test_existing_native_enrichment_with_matching_source_stays_usable():
    inputs = case(); inputs["asr"]["worker_receipt"].update(source_sha256=inputs["current_binding"]["source_sha"],
        status="transcribed", signal={"digital_silence": False, "decoded_samples": 48000})
    assert a.assess_native(inputs)["technical_usability"] == "usable"


@pytest.mark.parametrize("args", [None, {}, {"unexpected": True}, {"audio": [], "asr": None, "reference": {}, "current_binding": None}])
def test_malformed_input_returns_receipt_not_exception(args):
    assert a.assess_native(args)["technical_usability"] == "unknown"
