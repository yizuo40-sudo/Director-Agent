"""Pure joins of existing detector/PCM receipts; no decoding, model or IO.

Expected bindings and complete frame/sample metadata are caller-supplied.
Matching them verifies receipt consistency, never the current host or quality.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
import statistics
from fractions import Fraction

VERSION = "inspection-receipt-join-v1"
BINDING_FIELDS = ("source_sha", "shot_id", "script_version", "board_version", "predicate_id", "tool_version")
PROPERTIES = {"evidence": {"type": "object"}, "expected": {"type": "object"},
              "verify_workbench_metadata": {"type": "boolean", "default": False}}
REQUIRED = ["evidence", "expected"]


class ReceiptProblem(ValueError):
    def __init__(self, code, detail, status="error"):
        super().__init__(detail)
        self.code, self.status = code, status


def receipt(status, code, **values):
    return {**values, "protocol": VERSION, "status": status, "code": code,
            "quality": "unknown", "overall_passed": False,
            "production_gate_enabled": False, "media_approval_changed": False,
            "production_threshold": None, "automatic_threshold_enabled": False,
            "source_verified_on_host": False, "measurement_executed_here": False}


def require(condition, code, detail, status="error"):
    if not condition:
        raise ReceiptProblem(code, detail, status)


def number(value):
    return type(value) in (int, float) and math.isfinite(value)


def integer(value, minimum=0):
    return type(value) is int and value >= minimum


def digest_string(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def binding_check(actual, expected):
    require(isinstance(actual, dict) and isinstance(expected, dict), "binding_missing", "Two six-field bindings required", "unknown")
    for field in BINDING_FIELDS:
        left, right = actual.get(field), expected.get(field)
        require(isinstance(left, str) and isinstance(right, str) and left.strip() and right.strip()
                and left.strip().lower() != "unknown" and right.strip().lower() != "unknown",
                "binding_unknown", "Missing/unknown binding: " + field, "unknown")
        require(left == right, "source_changed" if field == "source_sha" else "binding_changed",
                "Binding differs: " + field, "invalidated")
    require(digest_string(actual["source_sha"]), "invalid_binding", "source_sha must be full SHA256")


def canonical_sha(value):
    # This hashes canonical supplied data, NOT original receipt file bytes.
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
                                    separators=(",", ":"), allow_nan=False).encode("utf-8")).hexdigest()


def presentation_time(row):
    require(integer(row.get("pts")) and isinstance(row.get("time_base"), str),
            "invalid_pts", "Integer PTS and rational time_base required")
    try:
        base = Fraction(row["time_base"])
    except (ValueError, ZeroDivisionError):
        raise ReceiptProblem("invalid_pts", "Invalid rational time_base") from None
    require(base > 0, "invalid_pts", "Positive time_base required")
    at = float(row["pts"] * base)
    value = row.get("timestamp", row.get("time_s"))
    require(number(value) and math.isclose(at, value, rel_tol=0, abs_tol=1e-9),
            "invalid_pts", "PTS does not match seconds")
    return at


def union_ratio(boxes, width, height):
    """Reused sweep from A's sc1-01-person-v2.py::union_ratio (lines 16–27).

    Only the isolated numeric function is reused; that script is never imported.
    """
    rects = []
    for x0, y0, x1, y1 in boxes:
        x0, x1 = max(0, x0), min(width, x1)
        y0, y1 = max(0, y0), min(height, y1)
        if x0 < x1 and y0 < y1:
            rects.append((x0, y0, x1, y1))
    area = 0
    xs = sorted({v for r in rects for v in (r[0], r[2])})
    for left, right in zip(xs, xs[1:]):
        spans = sorted((y0, y1) for x0, y0, x1, y1 in rects if x0 < right and x1 > left)
        length, end = 0, -float("inf")
        for a, b in spans:
            length += max(0, b - max(a, end))
            end = max(end, b)
        area += (right - left) * length
    return area / (width * height)


def _person(evidence, expected):
    binding_check(evidence.get("binding"), expected.get("binding"))
    for key, code in (("model_sha256", "model_changed"), ("worker_sha256", "worker_changed")):
        require(digest_string(expected.get(key)), "version_unknown", "Expected " + key + " required", "unknown")
        require(evidence.get(key) == expected[key], code, key + " differs", "invalidated")
    parameters, runtime = expected.get("parameters"), expected.get("runtime")
    require(isinstance(parameters, dict) and parameters and isinstance(runtime, dict)
            and all(isinstance(runtime.get(k), str) and runtime[k].strip() and runtime[k].strip().lower() != "unknown"
                    for k in ("ultralytics", "torch", "av")),
            "version_unknown", "Pinned detector parameters and runtime required", "unknown")
    window = evidence.get("window_s")
    require(isinstance(window, list) and len(window) == 2 and all(number(x) for x in window)
            and 0 <= window[0] < window[1], "invalid_window", "Use half-open nonnegative seconds")
    manifest = evidence.get("frame_manifest")
    require(isinstance(manifest, list) and len(manifest) <= 6000, "invalid_manifest", "Bounded full-window manifest required")
    require(integer(expected.get('frame_count')) and digest_string(expected.get('frame_manifest_sha256')),
            'coverage_unknown', 'Expected frame count and canonical manifest SHA required', 'unknown')
    require(expected.get('window_s') == window and len(manifest) == expected['frame_count'],
            'coverage_mismatch', 'Window/count differs from supplied producer expectations')
    require(canonical_sha(manifest) == expected['frame_manifest_sha256'],
            'frame_manifest_changed', 'Canonical complete-window manifest differs', 'invalidated')
    require(evidence.get("complete_window") is True, "coverage_unknown", "Caller must supply complete-window metadata", "unknown")
    if not manifest:
        return receipt("unknown", "zero_samples", binding=evidence["binding"], frames=0,
                       median_all_person_box_union_ratio=None, median_target_ratio=None)
    indices, reference = [], {}
    prior = None
    for row in manifest:
        require(isinstance(row, dict) and integer(row.get("frame_index")), "invalid_manifest", "Frame index required")
        index, at = row["frame_index"], presentation_time(row)
        require(window[0] <= at < window[1] and (prior is None or at > prior),
                "coverage_mismatch", "Ordered PTS must stay inside half-open window")
        require(digest_string(row.get("frame_rgb_sha256")), "invalid_manifest", "Original RGB SHA required")
        require(index not in reference, "coverage_mismatch", "Duplicate manifest frame")
        if "binding" in row:
            binding_check(row["binding"], expected["binding"])
        indices.append(index)
        reference[index], prior = row, at
    require(indices == list(range(indices[0], indices[0] + len(indices))),
            "coverage_mismatch", "Manifest must enumerate consecutive encoded frames")
    measurements = evidence.get("measurements")
    require(isinstance(measurements, list) and measurements, "receipt_missing", "Worker receipts required", "unknown")
    frames = []
    for raw in measurements:
        require(isinstance(raw, dict), "invalid_receipt", "Worker receipt object required")
        require(raw.get("source_sha256") == expected["binding"]["source_sha"], "source_changed", "Detector source differs", "invalidated")
        require(raw.get("model_sha256") == expected["model_sha256"], "model_changed", "Detector model differs", "invalidated")
        require(raw.get("parameters") == parameters and raw.get("runtime") == runtime,
                "model_changed", "Detector parameters/runtime differ", "invalidated")
        require(raw.get("gpu_initialized") is False and raw.get("production_gate_enabled") is False
                and raw.get("unique_people_count") is None and isinstance(raw.get("checks"), dict)
                and raw["checks"] == {key: "unknown" for key in
                                       ("continuous_action", "identity", "audio", "emotion", "lipsync", "artistic_quality")},
                "approval_boundary_changed", "Worker must retain unknown/non-gate scope")
        require(isinstance(raw.get("frames"), list), "invalid_receipt", "Frames list required")
        frames.extend(raw["frames"])
    require([f.get("frame_index") for f in frames] == indices, "coverage_mismatch", "Missing, repeated or reordered worker frames")
    ratios, detected, geometry = [], 0, None
    for frame in frames:
        require(integer(frame.get('frame_index')), 'invalid_receipt', 'Encoded frame index must be an integer')
        ref = reference[frame["frame_index"]]
        require(presentation_time(frame) == presentation_time(ref)
                and frame.get("original_rgb_sha256") == ref["frame_rgb_sha256"],
                "frame_changed", "PTS/RGB binding differs", "invalidated")
        size = frame.get("resolution")
        require(isinstance(size, list) and len(size) == 2 and all(integer(v, 1) for v in size),
                "invalid_geometry", "Full-canvas pixel dimensions required")
        require(geometry is None or geometry == size, "frame_changed", "Canvas changed", "invalidated")
        geometry = size
        boxes = frame.get("person_boxes")
        require(isinstance(boxes, list), "invalid_receipt", "person_boxes list required")
        for box in boxes:
            coords = box.get("xyxy") if isinstance(box, dict) else None
            require(isinstance(coords, list) and len(coords) == 4 and all(number(x) for x in coords)
                    and coords[0] < coords[2] and coords[1] < coords[3]
                    and number(box.get("confidence")) and parameters.get("conf", 0) <= box["confidence"] <= 1,
                    "invalid_geometry", "Invalid detector box or confidence")
            area = union_ratio([coords], *size)
            require(number(box.get("clipped_box_area_ratio")) and math.isclose(area, box["clipped_box_area_ratio"], abs_tol=1e-9),
                    "invalid_geometry", "Box ratio differs from clipped pixel rectangle")
        # Zero detection contributes to the explicitly exploratory union only.
        # Never interpret it as target absence, or omit it from a target median.
        ratios.append(union_ratio([b["xyxy"] for b in boxes], *size))
        detected += bool(boxes)
    return receipt("ready", "numeric_only", binding=evidence["binding"],
                   canonical_input_sha256=canonical_sha(evidence), window_s=window,
                   frames=len(frames), detected_frames=detected, resolution=geometry,
                   coverage_verified_against_supplied_manifest=True,
                   median_all_person_box_union_ratio=statistics.median(ratios),
                   minimum_ratio=min(ratios), maximum_ratio=max(ratios), ratios=ratios,
                   median_target_ratio=None, target_instance_status="unknown",
                   unique_people_count=None, missing_detection_frames=len(frames) - detected,
                   model_sha256=expected["model_sha256"], worker_sha256=expected["worker_sha256"],
                   parameters=parameters, runtime=runtime,
                   units="clipped_rectangle_union_area/full_canvas_area",
                   scope="All detected rectangles only; target foreground needs separate instance evidence. No face thresholds, segmentation, absence or whole-shot verdict.")


def _audio(evidence, expected):
    binding_check(evidence.get("binding"), expected.get("binding"))
    pcm, pinned = evidence.get("decoded_pcm"), expected.get("decoded_pcm")
    require(isinstance(pcm, dict) and isinstance(pinned, dict), "sample_metadata_missing", "PCM metadata required", "unknown")
    for key in ("sample_rate", "channels", "sample_frames", "sha256"):
        require(key in pinned, "version_unknown", "Expected PCM " + key + " required", "unknown")
        require(pcm.get(key) == pinned[key], "source_changed", "Decoded PCM " + key + " differs", "invalidated")
    rate, channels, count = pcm.get("sample_rate"), pcm.get("channels"), pcm.get("sample_frames")
    require(integer(rate, 1) and integer(channels, 1) and integer(count) and digest_string(pcm.get("sha256")),
            "invalid_samples", "PCM rate/channel/sample-frame count/SHA required")
    require(expected.get("units") == {"rms_dbfs": "dBFS", "peak_dbfs": "dBFS", "time": "seconds"},
            "units_unknown", "Explicit sample-peak/RMS/time units required", "unknown")
    require(expected.get("complete_track") is True, "coverage_unknown", "Full-track producer metadata required", "unknown")
    if count == 0:
        require(not evidence.get("decode_frames") and not evidence.get("bins"), "coverage_mismatch", "Zero samples cannot carry time windows")
        return receipt("unknown", "zero_samples", binding=evidence["binding"], sample_frames=0, candidates=[])
    duration = count / rate
    require(number(pcm.get("duration_s")) and math.isclose(pcm["duration_s"], duration, abs_tol=1e-9),
            "invalid_samples", "Decoded duration must equal sample_frames/sample_rate")
    decoded = evidence.get("decode_frames")
    require(isinstance(decoded, list) and decoded, "coverage_unknown", "Decoded sample-block PTS required", "unknown")
    position = 0
    for index, row in enumerate(decoded):
        require(isinstance(row, dict) and row.get("index") == index and integer(row.get("samples"), 1),
                "coverage_mismatch", "Ordered decoded sample blocks required")
        at = presentation_time(row)
        require(math.isclose(at, position / rate, abs_tol=1e-9), "coverage_mismatch", "Sample-block gap/overlap/offset")
        position += row["samples"]
    require(position == count, "coverage_mismatch", "Decoded blocks do not cover PCM")
    bins = evidence.get("bins")
    require(isinstance(bins, list) and bins, "coverage_unknown", "Measured time bins required", "unknown")
    levels, cursor, weighted_power, sample_peaks = [], 0.0, 0.0, []
    for row in bins:
        start, end = row.get("start_s"), row.get("end_s")
        require(number(start) and number(end) and math.isclose(start, cursor, abs_tol=1e-9)
                and start < end <= duration + 1e-9, "coverage_mismatch", "Bin gap/overlap/out-of-range")
        rms, peak = row.get("rms_dbfs"), row.get("peak_dbfs")
        require((rms is None or number(rms)) and (peak is None or number(peak)),
                "invalid_measurement", "Use finite dBFS or null for digital silence")
        if rms is not None:
            require(peak is not None and rms <= peak + 1e-9, "invalid_measurement", "RMS exceeds sample peak")
            levels.append(rms)
            weighted_power += 10 ** (rms / 10) * (end - start)
            sample_peaks.append(peak)
        else:
            require(row.get("digital_silence") is True and peak is None,
                    "invalid_measurement", "Null dBFS requires explicit digital silence")
        if "per_channel" in row:
            channel_rows = row["per_channel"]
            require(isinstance(channel_rows, list) and len(channel_rows) == channels
                    and [x.get("channel") for x in channel_rows] == list(range(channels)),
                    "invalid_channels", "Channel order/coverage differs")
            for channel in channel_rows:
                crms, cpeak = channel.get("rms_dbfs"), channel.get("peak_dbfs")
                require((number(crms) and number(cpeak) and crms <= cpeak + 1e-9)
                        or (crms is None and cpeak is None and channel.get('digital_silence') is True),
                        "invalid_channels", "Invalid channel dBFS")
        cursor = end
    require(math.isclose(cursor, duration, abs_tol=1e-9), "coverage_mismatch", "Bins do not cover entire decoded PCM")
    if levels:
        require(weighted_power > 0 and number(evidence.get('rms_dbfs'))
                and number(evidence.get('peak_dbfs'))
                and math.isclose(10 * math.log10(weighted_power / duration), evidence['rms_dbfs'], abs_tol=1e-5)
                and math.isclose(max(sample_peaks), evidence['peak_dbfs'], abs_tol=1e-5),
                'inconsistent_measurement', 'Full-track RMS/sample peak differs from complete bins')
    median = statistics.median(levels) if levels else None
    mad = statistics.median([abs(x - median) for x in levels]) if levels else None
    # SC3-04 report's robust energy proposal; detector/quality approval unchanged.
    threshold = median + max(6, 3 * 1.4826 * mad) if levels else None
    candidates = [{"start_s": b["start_s"], "end_s": b["end_s"], "rms_dbfs": b["rms_dbfs"],
                   "peak_dbfs": b["peak_dbfs"], "kind": "energy_candidate", "quality": "unknown"}
                  for b in bins if threshold is not None and b["rms_dbfs"] is not None and b["rms_dbfs"] > threshold]
    for key in ("rms_dbfs", "peak_dbfs"):
        value = evidence.get(key)
        require(number(value) or (value is None and not levels), "invalid_measurement", "Invalid full-track " + key)
    return receipt("ready", "numeric_only", binding=evidence["binding"],
                   canonical_input_sha256=canonical_sha(evidence), sample_frames=count,
                   sample_rate=rate, channels=channels, duration_s=duration,
                   time_domain="decoded_PCM_PTS; AAC padding retained; not container duration",
                   rms_dbfs=evidence["rms_dbfs"], peak_dbfs=evidence["peak_dbfs"],
                   median_bin_rms_dbfs=median, mad_bin_rms_dbfs=mad,
                   candidate_threshold_dbfs=threshold, candidate_threshold_scope="technical_proposal_only",
                   candidates=candidates, bins=bins, units=expected["units"],
                   coverage_verified_against_supplied_sample_metadata=True,
                   spectral_localization="unknown_no_supplied_spectral_measurements",
                   perceptual_identity="unknown", speech_content="unknown", quality_review="unknown",
                   scope="Existing full-track numeric bins only. No new FFT/decoder/ASR; energy candidates are not noise, music, speech or quality decisions.")


def assess(kind, evidence, expected):
    """Public total receipt boundary: every invalid binding/input has a code."""
    try:
        require(isinstance(evidence, dict) and isinstance(expected, dict), "invalid_input", "Objects required")
        if kind == "person_window":
            return _person(evidence, expected)
        if kind == "audio_track":
            return _audio(evidence, expected)
        return receipt("error", "unsupported_kind")
    except ReceiptProblem as exc:
        return receipt(exc.status, exc.code, detail=str(exc))
    except (TypeError, ValueError, KeyError, AttributeError, OverflowError) as exc:
        return receipt("error", "invalid_input", exception_type=type(exc).__name__)
