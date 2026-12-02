import copy
import hashlib
import json
import math
import pathlib
import statistics
from unittest.mock import patch

import pytest
from director_v2.capabilities import DirectorCapabilities, BY_NAME
from director_v2.inspection_receipts import assess, union_ratio, canonical_sha

FIXTURES = pathlib.Path(__file__).parent / "fixtures" / "inspection"


def load(name):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8-sig"))


def person_case():
    recheck = load("sc1_recheck.json")
    raws = [load(f"window-{first:02}.json") for first in (0, 12, 24, 36)]
    evidence = {"binding": recheck["binding"], "window_s": [0, 2], "complete_window": True,
                "frame_manifest": recheck["rows"], "measurements": raws,
                "model_sha256": recheck["model_sha256"], "worker_sha256": recheck["worker_sha256"],
                "current_asset_id": "1190481c2177"}
    expected = {"binding": copy.deepcopy(recheck["binding"]), "model_sha256": recheck["model_sha256"],
                "worker_sha256": recheck["worker_sha256"], "parameters": copy.deepcopy(raws[0]["parameters"]),
                "runtime": copy.deepcopy(raws[0]["runtime"]), "asset_id": "1190481c2177",
                "frame_count":len(recheck["rows"]), "frame_manifest_sha256":canonical_sha(recheck["rows"]), "window_s":[0,2]}
    return evidence, expected


def audio_case():
    evidence = load("sc3_audio_measurement.json")
    expected = {"binding": copy.deepcopy(evidence["binding"]),
                "decoded_pcm": copy.deepcopy(evidence["decoded_pcm"]), "complete_track": True,
                "units": {"rms_dbfs": "dBFS", "peak_dbfs": "dBFS", "time": "seconds"},
                "asset_id": evidence["current_asset_id"]}
    return evidence, expected


def guard_scope(result):
    assert result["quality"] == "unknown"
    assert result["overall_passed"] is False and result["production_gate_enabled"] is False
    assert result["media_approval_changed"] is False and result["production_threshold"] is None
    assert result["measurement_executed_here"] is False and result["source_verified_on_host"] is False


def test_sc1_original_48_frames_reproduce_existing_numeric_receipt():
    evidence, expected = person_case()
    result = assess("person_window", evidence, expected)
    assert result["status"] == "ready" and result["frames"] == result["detected_frames"] == 48
    recheck = load("sc1_recheck.json")
    assert result["median_all_person_box_union_ratio"] == pytest.approx(recheck["median_person_box_area_ratio"], abs=1e-12)
    assert result["minimum_ratio"] == pytest.approx(recheck["minimum_ratio"], abs=1e-12)
    assert result["maximum_ratio"] == pytest.approx(recheck["maximum_ratio"], abs=1e-12)
    assert result["median_target_ratio"] is None and result["target_instance_status"] == "unknown"
    guard_scope(result)


@pytest.mark.parametrize("boxes,w,h,value", [([[0,0,10,10],[5,0,15,10]],20,10,.75),
                                               ([[-5,-5,5,5]],10,10,.25),([],10,10,0)])
def test_reused_union_geometry(boxes, w, h, value):
    assert union_ratio(boxes, w, h) == value


@pytest.mark.parametrize("field", ["source_sha", "shot_id", "script_version", "board_version", "predicate_id", "tool_version"])
def test_each_binding_change_invalidates(field):
    evidence, expected = person_case()
    expected["binding"][field] = "0" * 64 if field == "source_sha" else "changed"
    result = assess("person_window", evidence, expected)
    assert result["status"] == "invalidated"
    assert result["code"] == ("source_changed" if field == "source_sha" else "binding_changed")
    guard_scope(result)


@pytest.mark.parametrize("field", ["source_sha", "shot_id", "script_version", "board_version", "predicate_id", "tool_version"])
def test_unknown_binding_never_reuses(field):
    evidence, expected = person_case()
    expected["binding"][field] = "unknown"
    assert assess("person_window", evidence, expected)["code"] == "binding_unknown"


def test_unknown_whitespace_and_case_are_not_versions():
    evidence, expected = person_case()
    evidence['binding']['tool_version'] = expected['binding']['tool_version'] = ' UNKNOWN '
    assert assess('person_window',evidence,expected)['code'] == 'binding_unknown'


@pytest.mark.parametrize("fault,code", [("missing","coverage_mismatch"),("duplicate","coverage_mismatch"),
                                       ("order","coverage_mismatch"),("rgb","frame_changed"),
                                       ("pts","invalid_pts"),("end","coverage_mismatch"),
                                       ("model","model_changed"),("worker","worker_changed"),
                                       ("runtime","model_changed"),("parameter","model_changed"),
                                       ("source","source_changed"),("gate","approval_boundary_changed"),
                                       ("area","invalid_geometry"),("nan","invalid_geometry")])
def test_person_faults_are_explicit(fault, code):
    evidence, expected = person_case()
    raw, frame = evidence["measurements"][0], evidence["measurements"][0]["frames"][0]
    if fault == "missing": raw["frames"].pop()
    elif fault == "duplicate": raw["frames"].append(copy.deepcopy(frame))
    elif fault == "order": raw["frames"].reverse()
    elif fault == "rgb": frame["original_rgb_sha256"] = "0" * 64
    elif fault == "pts": frame["pts"] = 1
    elif fault == "end": evidence["window_s"] = [0, 1]
    elif fault == "model": raw["model_sha256"] = "0" * 64
    elif fault == "worker": evidence["worker_sha256"] = "0" * 64
    elif fault == "runtime": raw["runtime"]["torch"] = "changed"
    elif fault == "parameter": raw["parameters"]["conf"] = .5
    elif fault == "source": raw["source_sha256"] = "0" * 64
    elif fault == "gate": raw["production_gate_enabled"] = True
    elif fault == "area": frame["person_boxes"][0]["clipped_box_area_ratio"] = .9
    else: frame["person_boxes"][0]["xyxy"][0] = float("nan")
    result = assess("person_window", evidence, expected)
    assert result["code"] == code
    guard_scope(result)


def test_zero_frames_and_zero_detections_are_distinct():
    evidence, expected = person_case()
    evidence["frame_manifest"] = []; evidence["measurements"] = []
    expected['frame_count'] = 0; expected['frame_manifest_sha256'] = canonical_sha([])
    result = assess("person_window", evidence, expected)
    assert result["code"] == "zero_samples" and result["median_all_person_box_union_ratio"] is None
    evidence, expected = person_case()
    for raw in evidence["measurements"]:
        for frame in raw["frames"]: frame["person_boxes"] = []
    result = assess("person_window", evidence, expected)
    assert result["status"] == "ready" and result["median_all_person_box_union_ratio"] == 0
    assert result["missing_detection_frames"] == 48 and result["median_target_ratio"] is None
    guard_scope(result)


def test_partial_manifest_cannot_claim_complete_window():
    evidence, expected = person_case()
    evidence['frame_manifest'] = evidence['frame_manifest'][:12]
    evidence['measurements'] = evidence['measurements'][:1]
    assert assess('person_window',evidence,expected)['code'] == 'coverage_mismatch'


def test_multiple_people_never_become_automatic_target_or_census():
    evidence, expected = person_case()
    for raw in evidence["measurements"]:
        for frame in raw["frames"]:
            frame["person_boxes"].append(copy.deepcopy(frame["person_boxes"][0]))
    result = assess("person_window", evidence, expected)
    assert result["median_all_person_box_union_ratio"] == pytest.approx(load("sc1_recheck.json")["median_person_box_area_ratio"])
    assert result["median_target_ratio"] is None and result["unique_people_count"] is None


def test_full_sc3_sample_clock_and_numeric_fixtures_preserved():
    evidence, expected = audio_case()
    result = assess("audio_track", evidence, expected)
    assert result["status"] == "ready" and result["sample_frames"] == 98304
    assert result["sample_rate"] == 32000 and result["channels"] == 2
    assert result["duration_s"] == 3.072 and result["duration_s"] != evidence["streams"]["container_duration_s"]
    assert result["rms_dbfs"] == evidence["rms_dbfs"] and result["peak_dbfs"] == evidence["peak_dbfs"]
    assert len(result["bins"]) == 31 and result["spectral_localization"].startswith("unknown")
    guard_scope(result)


@pytest.mark.parametrize("fault,code", [("blocks","coverage_mismatch"),("gap","coverage_mismatch"),
                                       ("bin_gap","coverage_mismatch"),("bin_end","coverage_mismatch"),
                                       ("rate","source_changed"),("channels","source_changed"),
                                       ("pcm_sha","source_changed"),("version","binding_changed"),
                                       ("units","units_unknown"),("nan","invalid_measurement"),
                                       ("channel_order","invalid_channels"),("incomplete","coverage_unknown")])
def test_audio_faults_have_receipt_codes(fault, code):
    evidence, expected = audio_case()
    if fault == "blocks": evidence["decode_frames"].pop()
    elif fault == "gap": evidence["decode_frames"][0]["samples"] = 1000
    elif fault == "bin_gap": evidence["bins"][1]["start_s"] += .01
    elif fault == "bin_end": evidence["bins"][-1]["end_s"] -= .01
    elif fault == "rate": evidence["decoded_pcm"]["sample_rate"] = 16000
    elif fault == "channels": evidence["decoded_pcm"]["channels"] = 1
    elif fault == "pcm_sha": evidence["decoded_pcm"]["sha256"] = "0" * 64
    elif fault == "version": evidence["binding"]["tool_version"] = "changed"
    elif fault == "units": expected["units"]["peak_dbfs"] = "LUFS"
    elif fault == "nan": evidence["bins"][0]["rms_dbfs"] = float("nan")
    elif fault == "channel_order": evidence["bins"][0]["per_channel"].reverse()
    else: expected["complete_track"] = False
    result = assess("audio_track", evidence, expected)
    assert result["code"] == code
    guard_scope(result)


def test_zero_sample_audio_is_unknown_not_silence_pass():
    evidence, expected = audio_case()
    evidence["decoded_pcm"]["sample_frames"] = expected["decoded_pcm"]["sample_frames"] = 0
    evidence["decode_frames"] = []; evidence["bins"] = []
    result = assess("audio_track", evidence, expected)
    assert result["code"] == "zero_samples" and result["candidates"] == []
    guard_scope(result)


def test_nonempty_digital_silence_uses_null_dbfs():
    evidence, expected = audio_case()
    for row in evidence["bins"]:
        row.update(rms_dbfs=None, peak_dbfs=None, digital_silence=True)
        for channel in row["per_channel"]: channel.update(rms_dbfs=None, peak_dbfs=None, digital_silence=True)
    evidence.update(rms_dbfs=None, peak_dbfs=None)
    result = assess("audio_track", evidence, expected)
    assert result["status"] == "ready" and result["candidate_threshold_dbfs"] is None
    assert result["candidates"] == []
    guard_scope(result)


def test_energy_candidate_is_technical_and_never_quality_fail():
    evidence, expected = audio_case()
    evidence["bins"][15].update(rms_dbfs=-20, peak_dbfs=-10)
    evidence['rms_dbfs'] = 10*math.log10(sum(10**(b['rms_dbfs']/10)*(b['end_s']-b['start_s']) for b in evidence['bins'])/evidence['decoded_pcm']['duration_s'])
    evidence['peak_dbfs'] = max(b['peak_dbfs'] for b in evidence['bins'])
    result = assess("audio_track", evidence, expected)
    assert result["status"] == "ready" and result["candidates"]
    assert any(c["start_s"] == 1.5 and c["quality"] == "unknown" for c in result["candidates"])
    guard_scope(result)


def test_independent_synthetic_frames_and_sample_metadata():
    evidence, expected = person_case()
    manifest, frames = [], []
    for index in range(4):
        rgb = hashlib.sha256(f'synthetic-frame-{index}'.encode()).hexdigest()
        manifest.append({'frame_index':index,'pts':index,'time_base':'1/2','time_s':index/2,'frame_rgb_sha256':rgb})
        frames.append({'frame_index':index,'pts':index,'time_base':'1/2','timestamp':index/2,
                       'original_rgb_sha256':rgb,'resolution':[100,100],
                       'person_boxes':[{'xyxy':[0,0,50,50],'confidence':.9,'clipped_box_area_ratio':.25}]})
    evidence['frame_manifest'] = manifest
    raw = copy.deepcopy(evidence['measurements'][0]); raw['frames'] = frames
    evidence['measurements'] = [raw]
    expected.update(frame_count=4,frame_manifest_sha256=canonical_sha(manifest))
    result = assess('person_window',evidence,expected)
    assert result['frames'] == 4 and result['median_all_person_box_union_ratio'] == .25
    guard_scope(result)
    evidence, expected = audio_case()
    pcm = {'sample_rate':1000,'channels':2,'sample_frames':20,'duration_s':.02,
           'sha256':hashlib.sha256(b'synthetic-metadata-not-decoded-PCM').hexdigest()}
    evidence['decoded_pcm'] = pcm; expected['decoded_pcm'] = copy.deepcopy(pcm)
    evidence['decode_frames'] = [{'index':i,'pts':i*10,'time_base':'1/1000','time_s':i/100,'samples':10} for i in range(2)]
    levels = [-40,-40,-10,-40]
    evidence['bins'] = [{'start_s':i*.005,'end_s':(i+1)*.005,'rms_dbfs':value,'peak_dbfs':value+5} for i,value in enumerate(levels)]
    evidence['rms_dbfs'] = 10*math.log10(sum(10**(value/10) for value in levels)/4)
    evidence['peak_dbfs'] = -5
    result = assess('audio_track',evidence,expected)
    assert result['sample_frames'] == 20 and result['candidates'][0]['start_s'] == .01
    assert result['candidates'][0]['end_s'] == .015
    guard_scope(result)


def test_inconsistent_full_track_summary_is_not_consumed():
    evidence, expected = audio_case()
    evidence['rms_dbfs'] += 10
    assert assess('audio_track',evidence,expected)['code'] == 'inconsistent_measurement'


@pytest.mark.parametrize("name,kind", [("aggregate_person_window_evidence","person_window"),
                                      ("localize_audio_track_evidence","audio_track")])
def test_registered_native_handlers_are_pure_and_do_not_mutate_inputs(tmp_path, name, kind):
    cap = DirectorCapabilities(tmp_path / "home", [])
    evidence, expected = person_case() if kind == "person_window" else audio_case()
    before = copy.deepcopy((evidence, expected))
    assert name in BY_NAME
    def denied(*args, **kwargs): raise AssertionError("New native handler attempted IO")
    with patch("builtins.open", denied), patch.object(pathlib.Path,"open",denied), \
         patch.object(cap,"db",denied), patch.object(cap,"archive_result",denied):
        result = cap.call("fixture-session", name, {"evidence": evidence, "expected": expected})
    assert result["status"] == "ready" and before == (evidence, expected)
    assert cap.call("s", name, {"evidence":evidence,"expected":expected,"verify_workbench_metadata":True})["code"] == "async_adapter_required"
    assert cap.call("s", name, {"evidence":evidence,"expected":expected,"extra":1})["code"] == "invalid_input"


@pytest.mark.parametrize("evidence,expected", [(None,{}),({},None),([],{}),({},{}),({"binding":{}},{"binding":{}})])
def test_malformed_input_is_explicit(evidence, expected):
    result = assess("person_window", evidence, expected)
    assert result["status"] in ("error", "unknown") and result["code"]
    guard_scope(result)


def test_fixture_copies_match_recorded_payload_hashes():
    metadata = load("fixture_provenance.json")
    for row in metadata["files"]:
        assert hashlib.sha256((FIXTURES / row["fixture"]).read_bytes()).hexdigest() == row["source_payload_sha256"]
