"""Pure ASR v1 comparison of supplied worker evidence; never runs ASR/decoding.

The sidecar binds the unchanged asr_worker.py receipt to an audio/track/model.
Caller bindings are checked for equality, not authenticated by this framework.
"""
from __future__ import annotations

from decimal import Decimal, localcontext
import math
import re
import unicodedata
from .evidence_contract import BINDING_FIELDS, _binding

VERSION = "asr-evaluation-v1"
NORMALIZATION = "nfkc-punctuation-canonical-han-integer-v1"
PROPERTIES = {key: {"type": "object"} for key in ("audio", "asr", "reference", "current_binding")}
REQUIRED = list(PROPERTIES)
DIGITS = "零一二三四五六七八九"
NUMBERS = re.compile(r"[零〇一二三四五六七八九十百千两]+")


def _spell(n):
    if n == 0:
        return "零"
    text, pending_zero = "", False
    for unit, glyph in ((1000, "千"), (100, "百"), (10, "十"), (1, "")):
        count, n = divmod(n, unit)
        if count:
            if pending_zero:
                text += "零"
            text += ("" if unit == 10 and count == 1 and not text else DIGITS[count]) + glyph
            pending_zero = False
        elif text and n:
            pending_zero = True
    return text


def normalize(text):
    """Conservative numbers: digit strings and canonical integers 0..9999.

    Ambiguous shorthand ('二百三'), mixed Arabic/Han quantities and colloquial
    magnitude/decimal forms remain unknown. Raw wording is always retained.
    This does not alter the older dialogue-normalization/approval code.
    """
    text = unicodedata.normalize("NFKC", text)
    ambiguous = []
    def number(match):
        token = match.group().replace("〇", "零").replace("两", "二")
        if all(c in DIGITS for c in token):
            return "".join(str(DIGITS.index(c)) for c in token)
        total, digit = 0, 0
        for c in token:
            if c in DIGITS:
                digit = DIGITS.index(c)
            else:
                total += (digit or 1) * {"十": 10, "百": 100, "千": 1000}[c]
                digit = 0
        total += digit
        if total <= 9999 and _spell(total) == token:
            return str(total)
        ambiguous.append(match.group())
        return match.group()
    # Don't silently certify an unsupported quantity normalization.
    if re.search(r"[0-9][零〇一二三四五六七八九十百千两万亿]|[零〇一二三四五六七八九十百千两][0-9万亿点]|[0-9][.,][0-9]|[+\-−][0-9]|[负負][0-9零〇一二三四五六七八九十百千两]", text):
        ambiguous.append("unsupported_numeric_form")
    text = NUMBERS.sub(number, text)
    # Retain letters/symbols, including meaningful non-punctuation emoji.
    text = "".join(c for c in text if not c.isspace() and not unicodedata.category(c).startswith("P"))
    return text, ambiguous


def _distance(left, right):
    previous = [(i, 0, 0, i) for i in range(len(right) + 1)]
    for i, a in enumerate(left, 1):
        row = [(i, 0, i, 0)]
        for j, b in enumerate(right, 1):
            diag, delete, insert = previous[j - 1], previous[j], row[j - 1]
            choices = [(diag[0] + (a != b), diag[1] + (a != b), diag[2], diag[3]),
                       (delete[0] + 1, delete[1], delete[2] + 1, delete[3]),
                       (insert[0] + 1, insert[1], insert[2], insert[3] + 1)]
            row.append(min(choices, key=lambda item: item[0]))
        previous = row
    return previous[-1]


def _number(value):
    return type(value) in (int, float) and math.isfinite(value)


def _result(current, code="unknown"):
    return {"protocol": VERSION, "receipt_type": code, "binding": {k: current.get(k) for k in BINDING_FIELDS} if isinstance(current, dict) else {k: None for k in BINDING_FIELDS},
            "technical_usability": "unknown", "text_usability": "unknown", "boundary_usability": "unknown",
            "quality": "unknown", "speaker_identity": "unknown", "production_gate_enabled": False,
            "media_approval_changed": False, "current_binding_authenticated": False,
            "normalization": NORMALIZATION, "cer": None, "boundary_error_ms": None,
            "issues": [code], "asr_executed": False}


def assess(audio, asr, reference, current_binding):
    result = _result(current_binding)
    issues = []
    for label, value, required in (("audio", audio, {"binding", "sample_count", "duration_seconds", "track_index", "time_origin_seconds", "condition"}),
                                    ("asr", asr, {"binding", "status", "worker_receipt"}),
                                    ("reference", reference, {"binding", "text", "start_seconds", "end_seconds"})):
        if not isinstance(value, dict) or set(value) != required:
            result.update(receipt_type="invalid_input", issues=[label + ":invalid_fields"])
            return result
        _binding(value["binding"], label + ".binding", issues)
    _binding(current_binding, "current_binding", issues)
    if not issues:
        for label, value in (("audio", audio), ("asr", asr), ("reference", reference)):
            issues.extend(label + ":binding_changed:" + k for k in BINDING_FIELDS if value["binding"][k] != current_binding[k])
    if issues:
        result.update(receipt_type="binding_invalid_or_changed", issues=issues)
        return result
    if (type(audio["sample_count"]) is not int or audio["sample_count"] < 0
            or type(audio["track_index"]) is not int or audio["track_index"] < 0
            or not _number(audio["duration_seconds"]) or not 0 <= audio["duration_seconds"] <= 600
            or not _number(audio["time_origin_seconds"]) or not 0 <= audio["time_origin_seconds"] <= 100_000_000
            or audio["condition"] not in {"normal", "silence", "reversed", "wrong_track", "unknown"}):
        result.update(receipt_type="invalid_audio", issues=["invalid_audio"])
        return result
    if audio["condition"] != "normal" or audio["sample_count"] == 0 or audio["duration_seconds"] == 0:
        code = "empty_audio" if audio["sample_count"] == 0 or audio["duration_seconds"] == 0 else "refusal_" + audio["condition"]
        result.update(receipt_type=code, issues=[code])
        return result
    if asr["status"] != "transcribed":
        code = "asr_timeout" if asr["status"] == "timeout" else "asr_error" if asr["status"] == "error" else "asr_unknown"
        result.update(receipt_type=code, issues=[code])
        return result
    worker = asr["worker_receipt"]
    # The raw worker lacks these fields; the existing transcribe_media_audio
    # adapter supplies them. Sidecars must never override contrary raw evidence.
    if isinstance(worker, dict):
        if "source_sha256" in worker and worker["source_sha256"] != current_binding["source_sha"]:
            result.update(receipt_type="worker_source_changed", issues=["worker_source_changed"])
            return result
        if worker.get("status", "transcribed") != "transcribed":
            result.update(receipt_type="asr_unknown", issues=["worker_status_not_transcribed"])
            return result
        signal = worker.get("signal")
        if isinstance(signal, dict) and signal.get("digital_silence") is True:
            result.update(receipt_type="refusal_silence", issues=["worker_reports_digital_silence"])
            return result
        if isinstance(signal, dict) and signal.get("decoded_samples") == 0:
            result.update(receipt_type="empty_audio", issues=["worker_reports_zero_samples"])
            return result
    if (not isinstance(worker, dict) or worker.get("kind") != "asr_evidence"
            or worker.get("model") != "Systran/faster-whisper-small" or worker.get("device") != "cpu"
            or worker.get("precision") != "int8" or not _number(worker.get("duration"))
            or abs(worker["duration"] - audio["duration_seconds"]) > .02
            or not isinstance(worker.get("transcript"), str) or not isinstance(worker.get("segments"), list)):
        result.update(receipt_type="invalid_worker_receipt", issues=["invalid_worker_receipt_or_model_changed"])
        return result
    text, transcript = reference["text"], worker["transcript"]
    if not isinstance(text, str) or max(len(text), len(transcript)) > 2000:
        result.update(receipt_type="invalid_text", issues=["invalid_text"])
        return result
    expected, expected_numeric = normalize(text)
    observed, observed_numeric = normalize(transcript)
    result["comparison"] = {"reference_raw": text, "asr_raw": transcript, "reference_normalized": expected, "asr_normalized": observed}
    if not expected or not observed or expected_numeric or observed_numeric:
        code = "numeric_normalization_unknown" if expected_numeric or observed_numeric else "empty_text_or_transcript"
        result.update(receipt_type=code, issues=[code])
        return result
    edits, substitutions, deletions, insertions = _distance(expected, observed)
    length = len(expected)
    result.update(cer=edits / length, reference_character_count=length, edits=edits,
                  substitutions=substitutions, deletions=deletions, insertions=insertions,
                  short_sentence_exception=length <= 10 and edits <= 1)
    text_status = "usable" if (length <= 10 and edits <= 1) or edits * 10 <= length else "unusable" if edits * 5 > length else "unknown"
    result.update(text_usability=text_status, issues=[])
    if text_status == "unknown":
        result["issues"].append("cer_between_thresholds")
    words, segment_text = [], ""
    try:
        for segment in worker["segments"]:
            if (not isinstance(segment, dict) or not isinstance(segment.get("text"), str) or not isinstance(segment.get("words"), list)
                    or not _number(segment.get("start")) or not _number(segment.get("end"))
                    or not 0 <= segment["start"] < segment["end"] <= audio["duration_seconds"]):
                raise ValueError
            segment_text += segment["text"]
            for word in segment["words"]:
                if (not isinstance(word, dict) or not isinstance(word.get("word"), str)
                        or not _number(word.get("start")) or not _number(word.get("end"))
                        or not segment["start"] <= word["start"] < word["end"] <= segment["end"]
                        or (words and word["start"] < words[-1]["end"])):
                    raise ValueError
                words.append(word)
        if (not words or segment_text != transcript or normalize("".join(w["word"] for w in words))[0] != observed):
            raise ValueError
        start, end = reference["start_seconds"], reference["end_seconds"]
        if not _number(start) or not _number(end) or not 0 <= start < end:
            raise ValueError
        with localcontext() as context:
            context.prec = 50
            origin = Decimal(str(audio["time_origin_seconds"]))
            actual_start, actual_end = origin + Decimal(str(words[0]["start"])), origin + Decimal(str(words[-1]["end"]))
            if not origin <= Decimal(str(start)) < Decimal(str(end)) <= origin + Decimal(str(audio["duration_seconds"])):
                raise ValueError
            error = max(abs(actual_start - Decimal(str(start))), abs(actual_end - Decimal(str(end)))) * 1000
        boundary = "usable" if error <= 120 else "unusable" if error > 200 else "unknown"
        result.update(boundary_error_ms=float(error), boundary_usability=boundary,
                      measured_boundaries_seconds=[float(actual_start), float(actual_end)],
                      reference_boundaries_seconds=[start, end])
        if boundary == "unknown":
            result["issues"].append("boundary_between_thresholds")
    except (ValueError, TypeError, KeyError):
        result["issues"].append("boundary_evidence_missing_or_invalid")
    values = (result["text_usability"], result["boundary_usability"])
    combined = "unusable" if "unusable" in values else "usable" if values == ("usable", "usable") else "unknown"
    result.update(technical_usability=combined, receipt_type="comparison_complete")
    return result


def assess_native(args):
    if not isinstance(args, dict) or set(args) != set(REQUIRED):
        return _result(None, "invalid_input")
    try:
        return assess(**args)
    except (TypeError, ValueError, OverflowError, RecursionError):
        return _result(args.get("current_binding"), "invalid_input")
