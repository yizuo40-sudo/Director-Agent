"""Bounded VoiceStudio client. No workbench, ASR, approval or settings writes.

The host supplies exact mounted URLs and a pinned runtime manifest; no port,
router prefix, backend ID or job API is guessed. Model identity is host-declared,
not an attestation of the model actually loaded by the service.
"""
from __future__ import annotations

import asyncio
import base64
from email.parser import BytesParser
from email.policy import default as EMAIL_POLICY
import hashlib
import io
import json
import math
import os
from pathlib import Path
from urllib.parse import urlsplit
import wave

import httpx
from .evidence_contract import BINDING_FIELDS, _binding

VERSION = "voice-studio-adapter-v2"
VOICE_REF = os.environ.get("DIRECTOR_VOICE_CONFIG_REF", "user-configured-voice")
LOCKED_CONFIG_SHA = os.environ.get("DIRECTOR_VOICESTUDIO_LOCK_SHA256", "")
GENERATION_FIELDS = {"engine", "language", "num_step", "seed", "speed", "guidance_scale", "effect_preset",
                     "denoise", "postprocess_output", "duration", "instruct", "max_chunk_chars", "stream"}
REFERENCE_SHA = os.environ.get("DIRECTOR_VOICESTUDIO_REFERENCE_SHA256", "")
TOOL_VERSION = os.environ.get("DIRECTOR_VOICESTUDIO_TOOL_VERSION", "VoiceStudio@user-configured")
GENERATION_SHA = os.environ.get("DIRECTOR_VOICESTUDIO_GENERATION_SHA256", "")
WATERMARK_SHA = os.environ.get("DIRECTOR_VOICESTUDIO_WATERMARK_SHA256", "")
MAX_AUDIO_BYTES = 16_000_000
BINDING_SCHEMA = {"type": "object", "additionalProperties": False,
                  "properties": {k: {"type": "string", "minLength": 1} for k in BINDING_FIELDS},
                  "required": list(BINDING_FIELDS)}
PROPERTIES = {"text": {"type": "string", "minLength": 1, "maxLength": 2000},
              "voice_config_ref": {"type": "string", "enum": [VOICE_REF]},
              "section_id": {"type": "string", "minLength": 1, "maxLength": 100},
              "binding": BINDING_SCHEMA, "current_binding": BINDING_SCHEMA}
REQUIRED = list(PROPERTIES)


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def binding_issues(binding, current):
    issues = []
    _binding(binding, "binding", issues)
    _binding(current, "current_binding", issues)
    if not issues:
        issues.extend("binding_changed:" + k for k in BINDING_FIELDS if binding[k] != current[k])
    return issues


def receipt(args, code="unknown", attempts=None):
    args = args if isinstance(args, dict) else {}
    binding = args.get("binding") if isinstance(args.get("binding"), dict) else {}
    # A failed request has no generated-source SHA. Never borrow the reference SHA.
    return {"protocol": VERSION, "status": "degraded", "receipt_type": code,
            "provider": "VoiceStudio", "operation": "tts_reference_clone",
            "binding": {k: None if k == "source_sha" else binding.get(k) for k in BINDING_FIELDS},
            "request_binding": {k: binding.get(k) for k in BINDING_FIELDS},
            "section_id": args.get("section_id"), "complete": True,
            "quality": "unknown", "voice_identity": "unknown", "watermark_detected": "unknown",
            "param_application": "unknown", "form_serialization": "unknown",
            "parameters_verified_scope": "service_echo_only_not_signal_verification",
            "model_loaded_verified": False, "current_binding_authenticated": False,
            "production_gate_enabled": False, "media_approval_changed": False,
            "human_intervention_required": False, "attempts": attempts if attempts is not None else [],
            "problems": [{"section_id": args.get("section_id"), "shot_id": binding.get("shot_id"),
                          "code": code}], "audio": None}


def validate_request(args):
    if not isinstance(args, dict) or set(args) != set(REQUIRED):
        return ["invalid_input"]
    if (not isinstance(args["text"], str) or not args["text"].strip() or len(args["text"]) > 2000
            or not isinstance(args["section_id"], str) or not args["section_id"].strip()
            or len(args["section_id"]) > 100 or args["voice_config_ref"] != VOICE_REF):
        return ["invalid_input"]
    issues = binding_issues(args["binding"], args["current_binding"])
    if not issues and args["binding"]["tool_version"] != TOOL_VERSION:
        issues.append("tool_version_changed")
    return issues


def _url(value, suffix):
    if not isinstance(value, str):
        raise ValueError("invalid_service_url")
    parts = urlsplit(value)
    if (parts.scheme != "http" or parts.hostname not in {"127.0.0.1", "::1", "localhost"}
            or parts.username or parts.password or parts.query or parts.fragment
            or not parts.path.endswith(suffix)):
        raise ValueError("invalid_service_url")
    return parts


def validate_generation(generation):
    """Validate types, not frozen boolean literals. Authority comes from the pin."""
    if not isinstance(generation, dict) or set(generation) != GENERATION_FIELDS:
        raise ValueError("locked_generation_missing_or_invalid")
    for key in ("denoise", "postprocess_output", "stream"):
        if type(generation[key]) is not bool:
            raise ValueError("locked_generation_missing_or_invalid")
    for key in ("engine", "language", "effect_preset"):
        if not isinstance(generation[key], str) or not generation[key].strip() or len(generation[key]) > 100:
            raise ValueError("locked_generation_missing_or_invalid")
    for key, minimum, maximum in (("num_step", 1, 1024), ("seed", 0, 2**31 - 1), ("max_chunk_chars", 0, 10000)):
        if type(generation[key]) is not int or not minimum <= generation[key] <= maximum:
            raise ValueError("locked_generation_missing_or_invalid")
    for key, maximum in (("speed", 5), ("guidance_scale", 10)):
        value = generation[key]
        if type(value) not in (int, float) or not math.isfinite(value) or not 0 < value <= maximum:
            raise ValueError("locked_generation_missing_or_invalid")
    duration, instruct = generation["duration"], generation["instruct"]
    if duration is not None and (type(duration) not in (int, float) or not math.isfinite(duration) or not 0 < duration <= 600):
        raise ValueError("locked_generation_missing_or_invalid")
    if instruct is not None and (not isinstance(instruct, str) or len(instruct) > 2000):
        raise ValueError("locked_generation_missing_or_invalid")
    if generation["stream"]:
        raise ValueError("locked_streaming_not_supported")
    return generation


def load_config(path=None, *, approved_lock_sha256=None):
    """New adapter host config. Read only; never edit .env or VoiceStudio settings."""
    configured = path or os.environ.get("DIRECTOR_VOICESTUDIO_CONFIG")
    if not configured:
        raise ValueError("adapter_not_configured")
    if approved_lock_sha256 is None:
        approved_lock_sha256 = LOCKED_CONFIG_SHA or None
    if not approved_lock_sha256:
        raise ValueError("trusted_lock_sha_required")
    raw = Path(configured).read_bytes()
    if len(raw) > 100_000:
        raise ValueError("invalid_host_config")
    cfg = json.loads(raw)
    required = {"voice_config_ref", "generate_url", "watermark_status_url", "reference_path",
                "reference_text", "generation_source_path", "watermark_source_path",
                "runtime_manifest_path", "runtime_manifest_sha256", "max_attempts", "timeout_seconds",
                "backoff_seconds", "locked_voice_config_path"}
    if not isinstance(cfg, dict) or set(cfg) != required or cfg["voice_config_ref"] != VOICE_REF:
        raise ValueError("invalid_host_config")
    # The default pin is supplied by the human, not taken from status/approval
    # assertions in the JSON. A later approved revision can be pinned by the
    # trusted host loader argument; this is not a tool/config approval input.
    locked_raw = Path(cfg["locked_voice_config_path"]).read_bytes()
    if len(locked_raw) > 100_000 or digest(locked_raw) != approved_lock_sha256:
        raise ValueError("locked_config_sha_mismatch")
    locked = json.loads(locked_raw)
    if not isinstance(locked, dict):
        raise ValueError("locked_generation_missing_or_invalid")
    generation = validate_generation(locked.get("generation"))
    locked_ref = locked.get("reference")
    if (not isinstance(locked_ref, dict) or locked_ref.get("sha256") != REFERENCE_SHA
            or locked.get("tool_version") != TOOL_VERSION
            or locked.get("speaker_profile_id") is not None or locked.get("external_embedding_file") is not None):
        raise ValueError("locked_reference_or_tool_changed")
    if (locked_ref.get("must_preserve_matching_ref_text") is True
            and cfg["reference_text"] != locked_ref.get("reference_transcript_for_this_sample")):
        raise ValueError("locked_reference_text_mismatch")
    a = _url(cfg["generate_url"], "/generate")
    b = _url(cfg["watermark_status_url"], "/watermark/status")
    if (a.scheme, a.hostname, a.port) != (b.scheme, b.hostname, b.port):
        raise ValueError("service_origin_changed")
    if (type(cfg["max_attempts"]) is not int or not 1 <= cfg["max_attempts"] <= 5
            or any(type(cfg[k]) not in (int, float) or not math.isfinite(cfg[k]) for k in ("timeout_seconds", "backoff_seconds"))
            or not 0 < cfg["timeout_seconds"] <= 300 or not 0 <= cfg["backoff_seconds"] <= 5
            or not isinstance(cfg["reference_text"], str)
            or len(cfg["reference_text"]) > 2000):
        raise ValueError("invalid_host_config")
    reference = Path(cfg["reference_path"]).read_bytes()
    if not 0 < len(reference) <= MAX_AUDIO_BYTES or digest(reference) != REFERENCE_SHA:
        raise ValueError("reference_source_changed")
    for field, expected in (("generation_source_path", GENERATION_SHA), ("watermark_source_path", WATERMARK_SHA)):
        if digest(Path(cfg[field]).read_bytes()) != expected:
            raise ValueError("service_source_changed")
    runtime = Path(cfg["runtime_manifest_path"]).read_bytes()
    if len(runtime) > 100_000 or digest(runtime) != cfg["runtime_manifest_sha256"]:
        raise ValueError("runtime_manifest_changed")
    manifest = json.loads(runtime)
    if (not isinstance(manifest, dict) or set(manifest) != {"tool_version", "engine_id", "model_sha256"}
            or manifest["tool_version"] != TOOL_VERSION or not isinstance(manifest["engine_id"], str)
            or not manifest["engine_id"].strip() or not isinstance(manifest["model_sha256"], str)
            or len(manifest["model_sha256"]) != 64
            or any(c not in "0123456789abcdef" for c in manifest["model_sha256"])):
        raise ValueError("model_version_changed")
    if manifest["engine_id"] != generation["engine"]:
        raise ValueError("locked_engine_mismatch")
    return {**cfg, "reference_bytes": reference, "runtime": manifest,
            "snapshot_sha256": digest(raw + runtime + locked_raw), "reference_sha256": REFERENCE_SHA,
            "locked_generation": dict(generation), "locked_config_sha256": digest(locked_raw)}


def generation_form(cfg, text):
    generation = validate_generation(cfg.get("locked_generation"))
    if cfg["runtime"]["engine_id"] != generation["engine"]:
        raise ValueError("locked_engine_mismatch")
    data = {key: str(value).lower() if type(value) is bool else str(value)
            for key, value in generation.items() if value is not None}
    data.update(text=text, ref_text=cfg["reference_text"])
    # Null duration/instruct are omitted: the pinned route declares None.
    # All non-null values, including both processing booleans, are explicit.
    return data


def verify_multipart(request, cfg, expected):
    """Inspect the actual prepared httpx bytes before any POST is attempted."""
    content = request.read()
    header = ("Content-Type: " + request.headers["content-type"] + "\r\nMIME-Version: 1.0\r\n\r\n").encode("ascii")
    message = BytesParser(policy=EMAIL_POLICY).parsebytes(header + content)
    if not message.is_multipart() or message.defects:
        raise ValueError("locked_form_not_deliverable")
    fields, reference = {}, None
    for part in message.iter_parts():
        name = part.get_param("name", header="content-disposition")
        if not name or name in fields or (name == "ref_audio" and reference is not None) or part.defects:
            raise ValueError("locked_form_not_deliverable")
        raw = part.get_payload(decode=True)
        if name == "ref_audio":
            reference = raw
        else:
            fields[name] = raw.decode("utf-8", errors="strict")
    if fields != expected or reference != cfg["reference_bytes"]:
        raise ValueError("locked_form_not_deliverable")
    return {"form_parameters": fields, "wire_sha256": digest(content), "verification_scope": "prepared_multipart_bytes"}


def parameter_echo(reply, generation):
    """Compare known X-Seed and optional host-normalized applied parameters.

    `applied_parameters` is an INTERNAL adapter slot, not a claimed VoiceStudio
    HTTP field. The installed WAV route has no complete parameter echo; only a
    host extension with a verified header/body contract may populate this slot.
    No fictional header/body keys are probed by the built-in transport.
    """
    normalized = reply.get("applied_parameters", {})
    if not isinstance(normalized, dict) or set(normalized) - GENERATION_FIELDS:
        raise ValueError("invalid_parameter_echo")
    echoes = dict(normalized)
    headers = {k.lower(): value for k, value in reply["headers"].items()}
    if "x-seed" in headers:
        seed = int(headers["x-seed"])
        if "seed" in echoes and (type(echoes["seed"]) is not int or echoes["seed"] != seed):
            raise ValueError("conflicting_parameter_echo")
        echoes["seed"] = seed
    mismatches = []
    for key, value in echoes.items():
        wanted = generation[key]
        if type(wanted) is bool:
            equal = type(value) is bool and value == wanted
        elif type(wanted) in (int, float):
            equal = type(value) in (int, float) and math.isfinite(value) and value == wanted
        else:
            equal = type(value) is type(wanted) and value == wanted
        if not equal:
            mismatches.append(key)
    return {"param_application": "mismatch" if mismatches else "verified" if set(echoes) == GENERATION_FIELDS else "unknown",
            "applied_parameter_echo": echoes, "parameter_mismatches": sorted(mismatches),
            "parameters_without_echo": sorted(GENERATION_FIELDS - set(echoes))}


class HttpTransport:
    """Use verified Form/UploadFile contract. No redirects, proxies or settings calls."""
    def __init__(self, cfg):
        self.cfg = cfg
        self.prepared = None
        self.client = httpx.AsyncClient(timeout=cfg["timeout_seconds"], trust_env=False, follow_redirects=False)

    async def close(self):
        await self.client.aclose()

    async def watermark(self):
        response = await self.client.get(self.cfg["watermark_status_url"])
        response.raise_for_status()
        return response.json()

    def prepare(self, text):
        data = generation_form(self.cfg, text)
        # clone is inferred by the actual route from ref_audio. No fictional mode,
        # profile ID, fixed duration or speaker embedding is sent.
        self.prepared = self.client.build_request("POST", self.cfg["generate_url"], data=data,
                           files={"ref_audio": ("locked-reference.wav", self.cfg["reference_bytes"], "audio/wav")})
        self.prepared_text = text
        return verify_multipart(self.prepared, self.cfg, data)

    async def generate(self, text):
        if self.prepared is None or self.prepared_text != text:
            raise ValueError("locked_form_not_prepared")
        # Recheck immediately at send so a modified cached request cannot bypass
        # the preflight. There is no POST if serialization dropped a locked field.
        verify_multipart(self.prepared, self.cfg, generation_form(self.cfg, text))
        response = await self.client.send(self.prepared, stream=True)
        try:
            response.raise_for_status()
            chunks, size = [], 0
            async for chunk in response.aiter_bytes():
                size += len(chunk)
                if size > MAX_AUDIO_BYTES:
                    raise ValueError("audio_response_too_large")
                chunks.append(chunk)
            return {"headers": dict(response.headers), "content": b"".join(chunks)}
        finally:
            await response.aclose()


def _audio(reply, seed):
    if not isinstance(reply, dict) or not {"headers", "content"} <= set(reply) <= {"headers", "content", "applied_parameters"}:
        raise ValueError("invalid_generation_receipt")
    raw, headers = reply["content"], reply["headers"]
    if not isinstance(raw, bytes) or not 0 < len(raw) <= MAX_AUDIO_BYTES or not isinstance(headers, dict):
        raise ValueError("invalid_generation_receipt")
    headers = {k.lower(): v for k, v in headers.items()}
    if (headers.get("x-seed") != str(seed) or not headers.get("x-audio-id")
            or not headers.get("x-audio-path")):
        raise ValueError("invalid_generation_receipt")
    if int(headers.get("x-omnivoice-dropped-chunks", "0")) != 0:
        raise ValueError("partial_generation")
    with wave.open(io.BytesIO(raw), "rb") as wav:
        frames, rate, channels, width = wav.getnframes(), wav.getframerate(), wav.getnchannels(), wav.getsampwidth()
        if frames <= 0 or rate <= 0 or wav.getcomptype() != "NONE" or len(wav.readframes(frames)) != frames * channels * width:
            raise ValueError("empty_or_truncated_audio")
        duration = frames / rate
    declared = float(headers["x-audio-duration"])
    if not math.isfinite(declared) or abs(declared - duration) > .02:
        raise ValueError("audio_duration_mismatch")
    return {"source_sha": digest(raw), "id": headers["x-audio-id"], "service_filename": headers["x-audio-path"],
            "duration_seconds": duration, "sample_rate": rate, "sample_count": frames,
            "channels": channels, "pcm_bytes_per_sample": width,
            "routing_notice": headers.get("x-omnivoice-routing"), "content_base64": base64.b64encode(raw).decode("ascii")}


async def request(args, config_loader=load_config, transport_factory=HttpTransport, sleep=asyncio.sleep):
    result = receipt(args)
    issues = validate_request(args)
    if issues:
        result.update(receipt_type="invalid_input", problems=[{"section_id": result["section_id"], "code": x} for x in issues])
        return result
    try:
        cfg = config_loader()
        expected_form = generation_form(cfg, args["text"])
        # Production loader validates the config. Injected loader is a host/test seam.
        snapshot = cfg["snapshot_sha256"]
        attempts, timeout, backoff = cfg["max_attempts"], cfg["timeout_seconds"], cfg["backoff_seconds"]
    except Exception as exc:
        return receipt(args, str(exc) if isinstance(exc, ValueError) else "host_config_unavailable")
    stage = "preflight"
    for number in range(1, attempts + 1):
        entry = {"attempt": number, "stage": "preflight", "outcome": "unknown", "retry_delay_seconds": 0}
        result["attempts"].append(entry)
        transport = None
        retryable, code = False, "unknown"
        try:
            stage = "preflight"
            if config_loader()["snapshot_sha256"] != snapshot:
                raise ValueError("runtime_binding_changed")
            transport = transport_factory(cfg)
            prepared = transport.prepare(args["text"])
            if not isinstance(prepared, dict) or prepared.get("form_parameters") != expected_form:
                raise ValueError("locked_form_not_deliverable")
            result.update(form_serialization="verified", form_verification_scope=prepared.get("verification_scope", "host_transport_attestation"),
                          sent_form_parameters=dict(expected_form), locked_generation=dict(cfg["locked_generation"]),
                          locked_config_sha256=cfg["locked_config_sha256"])
            status = await asyncio.wait_for(transport.watermark(), timeout)
            if (not isinstance(status, dict) or status.get("invisible_enabled") is not True
                    or status.get("audioseal_available") is not True):
                raise ValueError("watermark_not_ready")
            stage = "generation"
            entry["stage"] = stage
            reply = await asyncio.wait_for(transport.generate(args["text"]), timeout)
            stage = "postflight"
            echo = parameter_echo(reply, cfg["locked_generation"])
            result.update(echo)
            if echo["parameter_mismatches"]:
                raise ValueError("locked_parameter_mismatch")
            audio = _audio(reply, cfg["locked_generation"]["seed"])
            # Byte-bound output is retained even if postflight cannot certify settings.
            result["audio"] = audio
            result["binding"]["source_sha"] = audio["source_sha"]
            if config_loader()["snapshot_sha256"] != snapshot:
                raise ValueError("runtime_binding_changed")
            status_after = await asyncio.wait_for(transport.watermark(), timeout)
            if status_after.get("invisible_enabled") is not True or status_after.get("audioseal_available") is not True:
                raise ValueError("watermark_changed")
            entry.update(stage=stage, outcome="generated")
            result.update(status="generated", receipt_type="generated", problems=[],
                          voice_config_ref=VOICE_REF, reference_sha256=REFERENCE_SHA,
                          runtime_manifest=cfg["runtime"], runtime_snapshot_sha256=snapshot,
                          watermark_settings_observed_on=True)
            raw = canonical({"request_binding": result["request_binding"], "binding": result["binding"],
                             "text": args["text"], "audio": {k: v for k, v in audio.items() if k != "content_base64"},
                             "attempts": result["attempts"], "runtime_snapshot_sha256": snapshot})
            raw = canonical({"generation_receipt": json.loads(raw), "locked_config_sha256": cfg["locked_config_sha256"],
                             "sent_form_parameters": expected_form, "parameter_echo": echo})
            result["raw_receipt"] = raw
            result["receipt_sha256"] = digest(raw.encode("utf-8"))
            result["evidence_record"] = {"protocol": "readonly-evidence-v1", "binding": dict(result["binding"]),
                "quality": "unknown", "scope": {"method": "VoiceStudio-reference-clone", "unit": "PCM_frame",
                "sample_count": audio["sample_count"], "sample_range": {"start": 0, "end": audio["sample_count"],
                "unit": "PCM_frame", "end_exclusive": True}},
                "receipt": {"kind": "tool_call", "sha256": result["receipt_sha256"],
                "request_id": digest(canonical(args).encode("utf-8")), "response_id": audio["id"],
                "tool_name": "VoiceStudio.generate"}}
            return result
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            code = "service_unreachable" if stage != "postflight" else "postflight_unavailable"
            retryable = stage in {"preflight", "generation"}
            entry["exception_type"] = type(exc).__name__
        except (TimeoutError, httpx.TimeoutException) as exc:
            code = "preflight_timeout" if stage == "preflight" else "submission_unknown" if stage == "generation" else "postflight_timeout"
            retryable = stage == "preflight"
            entry["exception_type"] = type(exc).__name__
        except httpx.HTTPStatusError as exc:
            code = "preflight_http_error" if stage == "preflight" else "submission_rejected" if 400 <= exc.response.status_code < 500 else "submission_unknown"
            entry["http_status"] = exc.response.status_code
            # A GET preflight error cannot have submitted a render. A POST 5xx
            # or unknown response is not proof that no audio was generated.
            retryable = stage == "preflight" and exc.response.status_code >= 500
        except Exception as exc:
            code = str(exc) if isinstance(exc, ValueError) else "invalid_generation_receipt" if stage == "postflight" else "adapter_error"
            entry["exception_type"] = type(exc).__name__
        finally:
            if transport is not None:
                try:
                    await asyncio.wait_for(transport.close(), timeout)
                except Exception as exc:
                    entry["close_error"] = True
                    entry["close_exception_type"] = type(exc).__name__
                    result["problems"].append({"section_id": args["section_id"], "code": "transport_cleanup_error"})
                    if result["status"] == "generated":
                        result.update(status="degraded", receipt_type="transport_cleanup_error")
        entry.update(stage=stage, outcome=code)
        result.update(receipt_type=code, problems=[{"section_id": args["section_id"], "shot_id": args["binding"]["shot_id"], "code": code}]
                      + ([{"section_id": args["section_id"], "code": "transport_cleanup_error"}] if entry.get("close_error") else []))
        if not retryable or number == attempts:
            return result
        delay = min(backoff * 2 ** (number - 1), 30)
        entry["retry_delay_seconds"] = delay
        try:
            await sleep(delay)
        except Exception:
            result.update(receipt_type="retry_backoff_error", problems=[{"section_id": args["section_id"], "code": "retry_backoff_error"}])
            return result
    return result


def persist_candidate(home, result):
    """Store only new content-addressed candidate bytes, never an approved edit."""
    if not result.get("audio"):
        return result
    audio = result["audio"]
    raw = base64.b64decode(audio.pop("content_base64"), validate=True)
    if digest(raw) != audio["source_sha"]:
        raise ValueError("candidate_sha_mismatch")
    root = Path(home).resolve() / "voiceover-candidates"
    if root.is_symlink():
        raise ValueError("unsafe_candidate_directory")
    root.mkdir(exist_ok=True)
    if root.resolve() != root:
        raise ValueError("unsafe_candidate_directory")
    path = root / (audio["source_sha"] + ".wav")
    try:
        with path.open("xb") as output:
            output.write(raw)
    except FileExistsError:
        if path.is_symlink() or digest(path.read_bytes()) != audio["source_sha"]:
            raise ValueError("candidate_conflict")
    audio["candidate_path"] = str(path)
    return result


async def request_native(capabilities, args):
    result = await request(args, getattr(capabilities, "voice_studio_config_loader", load_config),
                           getattr(capabilities, "voice_studio_transport_factory", HttpTransport))
    try:
        return await asyncio.to_thread(persist_candidate, capabilities.home, result)
    except Exception as exc:
        if result.get("audio"):
            result["audio"].pop("content_base64", None)
        result.update(status="degraded", receipt_type="candidate_storage_error")
        result["problems"].append({"section_id": result["section_id"], "code": "candidate_storage_error", "exception_type": type(exc).__name__})
        return result


async def request_director(director, args):
    """Reuse the existing Director GPU lock/release, with a bounded queue wait.

    Holding this lock through generation prevents another Director turn from
    reloading its model midway. No VoiceStudio unload API has been established;
    post-TTS residency/return-to-Director compatibility remains an A live check.
    """
    issues = validate_request(args)
    if issues:
        return await request(args)
    cap = director.capabilities
    loader = getattr(cap, "voice_studio_config_loader", load_config)
    try:
        cfg = loader()
        generation_form(cfg, args["text"])
    except Exception as exc:
        return receipt(args, str(exc) if isinstance(exc, ValueError) else "host_config_unavailable")
    acquired = False
    async def prepare():
        nonlocal acquired
        while True:
            while await director.busy():
                await asyncio.sleep(.1)
            await director.model_lock.acquire()
            acquired = True
            if await director.busy():
                director.model_lock.release(); acquired = False
                continue
            await director.service._release_model_for_render()
            return
    try:
        try:
            await asyncio.wait_for(prepare(), min(cfg["timeout_seconds"], 30))
        except TimeoutError:
            return receipt(args, "gpu_handoff_timeout")
        except Exception:
            return receipt(args, "gpu_handoff_error")
        result = await request_native(cap, args)
        result["director_gpu_handoff"] = "existing_model_lock_and_release"
        return result
    finally:
        if acquired:
            director.model_lock.release()
