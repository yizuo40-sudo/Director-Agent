import asyncio
import base64
import copy
import io
import json
from pathlib import Path
from types import SimpleNamespace
import wave

import httpx
from jsonschema import validate
import pytest

from director_v2 import voice_studio_adapter as v
from director_v2.autonomous import AutonomousDirector
from director_v2.capabilities import BY_NAME, DirectorCapabilities
from director_v2.evidence_contract import assess as evidence_assess, BINDING_FIELDS


# Synthetic, non-production lock fixture. No voice sample or user approval is included.
LOCKED_SOURCE_B64 = 'ewogICJuYW1lIjogInN5bnRoZXRpYy12b2ljZS1yZWZlcmVuY2UtbG9jayIsCiAgInZlcnNpb24iOiAiMSIsCiAgInN0YXR1cyI6ICJhcHByb3ZlZF9sb2NrZWQiLAogICJjaGFyYWN0ZXIiOiAiRXhhbXBsZSIsCiAgImJpbmRpbmciOiB7CiAgICAic291cmNlX3NoYSI6ICJzeW50aGV0aWMtc291cmNlLWRpZ2VzdCIsCiAgICAic2hvdF9pZCI6ICJTWU5USC0wMSIsCiAgICAic2NyaXB0X3ZlcnNpb24iOiAic3ludGhldGljLXNjcmlwdC12MSIsCiAgICAiYm9hcmRfdmVyc2lvbiI6ICJzeW50aGV0aWMtYm9hcmQtdjEiLAogICAgInByZWRpY2F0ZV9pZCI6ICJzeW50aGV0aWMtdm9pY2UtdGVzdC12MSIsCiAgICAidG9vbF92ZXJzaW9uIjogIlZvaWNlU3R1ZGlvQHVzZXItY29uZmlndXJlZCIKICB9LAogICJyZWZlcmVuY2UiOiB7CiAgICAiZmlsZSI6ICJzeW50aGV0aWMvcmVmZXJlbmNlLndhdiIsCiAgICAic2hhMjU2IjogIjAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAiLAogICAgInJlZmVyZW5jZV90cmFuc2NyaXB0X2Zvcl90aGlzX3NhbXBsZSI6ICJTeW50aGV0aWMgcmVmZXJlbmNlIHBocmFzZS4iLAogICAgIm11c3RfcHJlc2VydmVfbWF0Y2hpbmdfcmVmX3RleHQiOiB0cnVlCiAgfSwKICAic3BlYWtlcl9wcm9maWxlX2lkIjogbnVsbCwKICAiZXh0ZXJuYWxfZW1iZWRkaW5nX2ZpbGUiOiBudWxsLAogICJnZW5lcmF0aW9uIjogewogICAgImVuZ2luZSI6ICJvbW5pdm9pY2UiLAogICAgImxhbmd1YWdlIjogIkNoaW5lc2UiLAogICAgIm51bV9zdGVwIjogNjQsCiAgICAic2VlZCI6IDIwMjYxMDAzLAogICAgInNwZWVkIjogMS4wLAogICAgImd1aWRhbmNlX3NjYWxlIjogMi4wLAogICAgImVmZmVjdF9wcmVzZXQiOiAicmF3IiwKICAgICJkZW5vaXNlIjogZmFsc2UsCiAgICAicG9zdHByb2Nlc3Nfb3V0cHV0IjogZmFsc2UsCiAgICAiZHVyYXRpb24iOiBudWxsLAogICAgImluc3RydWN0IjogbnVsbCwKICAgICJtYXhfY2h1bmtfY2hhcnMiOiAwLAogICAgInN0cmVhbSI6IGZhbHNlCiAgfSwKICAidG9vbF92ZXJzaW9uIjogIlZvaWNlU3R1ZGlvQHVzZXItY29uZmlndXJlZCIKfQo='

def locked_fixture():
    return json.loads(base64.b64decode(LOCKED_SOURCE_B64))


def fixture():
    return json.loads((Path(__file__).parent / "fixtures/audio_adapter_v1.json").read_text(encoding="utf-8"))


def wav_bytes():
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wav:
        wav.setnchannels(1); wav.setsampwidth(2); wav.setframerate(8000)
        wav.writeframes(b"\x01\x00" * 24000)
    return buffer.getvalue()


def case():
    f = fixture()
    binding = {k: f[k] for k in ("shot_id", "script_version", "board_version")}
    binding.update(source_sha=v.digest(b"synthetic source"), predicate_id="P-VOICESTUDIO-SINGLE-CLIP@v1", tool_version=v.TOOL_VERSION)
    args = {"text": f["text"], "voice_config_ref": v.VOICE_REF, "section_id": "SC6-dialogue",
            "binding": binding, "current_binding": copy.deepcopy(binding)}
    cfg = {"max_attempts": 3, "timeout_seconds": .02, "backoff_seconds": 1,
           "snapshot_sha256": v.digest(b"synthetic runtime snapshot"), "runtime": {"tool_version": v.TOOL_VERSION,
           "engine_id": "omnivoice", "model_sha256": v.digest(b"fixture-model")},
           "reference_bytes": b"synthetic reference", "reference_text": f["text"],
           "generate_url": "http://127.0.0.1:1/generate", "watermark_status_url": "http://127.0.0.1:1/watermark/status"}
    cfg.update(locked_generation=copy.deepcopy(locked_fixture()["generation"]), locked_config_sha256=v.LOCKED_CONFIG_SHA)
    reply = {"content": wav_bytes(), "headers": {"x-audio-id": "fixture-audio", "x-audio-path": "fixture.wav",
             "x-seed": "20261003", "x-audio-duration": "3"}}
    return args, cfg, reply


class Fake:
    def __init__(self, cfg, reply, mode="ok", calls=None):
        self.cfg, self.reply, self.mode = cfg, copy.deepcopy(reply), mode
        self.calls = calls if calls is not None else []
        self.watermarks = 0
    def prepare(self, text):
        return {"form_parameters": v.generation_form(self.cfg, text), "verification_scope": "synthetic_transport_fixture"}
    async def watermark(self):
        self.watermarks += 1; self.calls.append("watermark")
        if self.mode == "preflight_timeout":
            await asyncio.sleep(1)
        if self.mode == "preflight_error":
            raise httpx.ConnectError("synthetic preflight connection failure")
        return {"invisible_enabled": self.mode != "off" and not (self.mode == "post_off" and self.watermarks > 1),
                "audioseal_available": self.mode != "unavailable"}
    async def generate(self, text):
        assert text == fixture()["text"]
        self.calls.append("generate")
        if self.mode == "connect": raise httpx.ConnectError("synthetic pre-send failure")
        if self.mode == "timeout": raise httpx.ReadTimeout("synthetic accepted/unknown")
        if self.mode == "pending": await asyncio.sleep(1)
        if self.mode in {"400", "500"}:
            response = httpx.Response(int(self.mode), request=httpx.Request("POST", self.cfg["generate_url"]))
            response.raise_for_status()
        if self.mode == "error": raise RuntimeError("synthetic unknown submission failure")
        return self.reply
    async def close(self): self.calls.append("close")


def run(mode="ok", change_reply=None, change_cfg=None):
    args, cfg, reply = case(); calls, delays = [], []
    if change_reply: change_reply(reply)
    if change_cfg: change_cfg(cfg)
    async def sleep(delay): delays.append(delay)
    result = asyncio.run(v.request(args, lambda: copy.deepcopy(cfg), lambda c: Fake(c, reply, mode, calls), sleep))
    return result, calls, delays


def assert_scope(result):
    assert result["complete"] and result["human_intervention_required"] is False
    assert result["quality"] == result["voice_identity"] == result["watermark_detected"] == "unknown"
    assert not result["production_gate_enabled"] and not result["media_approval_changed"]
    assert not result["model_loaded_verified"] and not result["current_binding_authenticated"]
    assert set(result["binding"]) == set(BINDING_FIELDS)


def test_success_is_candidate_with_exact_pcm_sha_and_m00_contract():
    result, calls, delays = run(); assert_scope(result)
    assert result["status"] == "generated" and calls == ["watermark", "generate", "watermark", "close"] and not delays
    assert result["binding"]["source_sha"] == v.digest(wav_bytes())
    assert base64.b64decode(result["audio"]["content_base64"]) == wav_bytes()
    record = result["evidence_record"]
    check = evidence_assess(record, result["binding"], record["scope"], result["raw_receipt"])
    assert check["reusable"] and check["quality"] == "unknown" and not check["execution_verified"]


@pytest.mark.parametrize("mode,code,attempts,generations,delays", [
    ("connect", "service_unreachable", 3, 3, [1, 2]),
    ("preflight_error", "service_unreachable", 3, 0, [1, 2]),
    ("preflight_timeout", "preflight_timeout", 3, 0, [1, 2]),
    ("timeout", "submission_unknown", 1, 1, []), ("pending", "submission_unknown", 1, 1, []),
    ("400", "submission_rejected", 1, 1, []), ("500", "submission_unknown", 1, 1, []),
    ("off", "watermark_not_ready", 1, 0, []), ("unavailable", "watermark_not_ready", 1, 0, []),
    ("post_off", "watermark_changed", 1, 1, []), ("error", "adapter_error", 1, 1, [])])
def test_failures_complete_without_human_or_duplicate_unknown_submission(mode, code, attempts, generations, delays):
    result, calls, waited = run(mode); assert_scope(result)
    assert result["status"] == "degraded" and result["receipt_type"] == code
    assert len(result["attempts"]) == attempts and calls.count("generate") == generations and waited == delays
    assert result["problems"][0]["section_id"] == "SC6-dialogue"
    if mode == "post_off": assert result["binding"]["source_sha"] == v.digest(wav_bytes())
    else: assert result["binding"]["source_sha"] is None


def test_eventual_success_records_backoff_and_failed_attempts():
    args, cfg, reply = case(); calls, delays, modes = [], [], iter(["connect", "ok"])
    async def sleep(delay): delays.append(delay)
    result = asyncio.run(v.request(args, lambda: cfg, lambda c: Fake(c, reply, next(modes), calls), sleep))
    assert result["status"] == "generated" and delays == [1] and len(result["attempts"]) == 2


@pytest.mark.parametrize("field", BINDING_FIELDS)
def test_each_binding_change_is_explicit_and_no_transport(field):
    args, cfg, _ = case(); args["current_binding"][field] = "0" * 64 if field == "source_sha" else "changed"
    def forbidden(_): raise AssertionError("transport must not be created")
    result = asyncio.run(v.request(args, lambda: cfg, forbidden))
    assert result["receipt_type"] == "invalid_input" and any(field in p["code"] for p in result["problems"])


@pytest.mark.parametrize("field", BINDING_FIELDS)
def test_missing_binding_fields_never_accepted(field):
    args, cfg, _ = case(); del args["binding"][field]
    result = asyncio.run(v.request(args, lambda: cfg)); assert result["receipt_type"] == "invalid_input"


@pytest.mark.parametrize("change", [lambda a: a.update(text=""), lambda a: a.update(voice_config_ref="different"),
    lambda a: a.update(section_id=""), lambda a: a.update(seed=1), lambda a: a.update(binding=None),
    lambda a: a["binding"].update(tool_version="changed"), lambda a: a.update(text="x" * 2001)])
def test_invalid_request_cannot_override_voice_or_call_service(change):
    args, cfg, _ = case(); change(args)
    result = asyncio.run(v.request(args, lambda: cfg)); assert result["receipt_type"] == "invalid_input"


@pytest.mark.parametrize("kind", ["reference_source_changed", "service_source_changed", "runtime_manifest_changed", "model_version_changed", "adapter_not_configured"])
def test_host_loader_failures_are_closed_with_explicit_receipt(kind):
    args, _, _ = case()
    def loader(): raise ValueError(kind)
    result = asyncio.run(v.request(args, loader)); assert result["receipt_type"] == kind


@pytest.mark.parametrize("phase", ["pre", "post"])
def test_host_snapshot_drift_before_or_after_submission(phase):
    args, cfg, reply = case(); calls, n = [], 0
    def loader():
        nonlocal n
        n += 1
        return {**cfg, "snapshot_sha256": "changed" if n >= (2 if phase == "pre" else 3) else cfg["snapshot_sha256"]}
    result = asyncio.run(v.request(args, loader, lambda c: Fake(c, reply, calls=calls)))
    assert result["receipt_type"] == "runtime_binding_changed"
    assert calls.count("generate") == (phase == "post")


@pytest.mark.parametrize("change", [lambda r: r.update(content=b""), lambda r: r.update(content=b"not wav"),
    lambda r: r.update(content=r["content"][:-1]), lambda r: r["headers"].pop("x-audio-id"),
    lambda r: r["headers"].update({"x-seed": "1"}), lambda r: r["headers"].update({"x-audio-duration": "nan"}),
    lambda r: r["headers"].update({"x-audio-duration": "100"}),
    lambda r: r["headers"].update({"x-omnivoice-dropped-chunks": "1"})])
def test_bad_or_partial_success_never_becomes_a_verified_candidate(change):
    result, calls, _ = run(change_reply=change); assert_scope(result)
    assert result["status"] == "degraded" and len(result["attempts"]) == 1 and calls.count("generate") == 1


def host_config(tmp_path, monkeypatch):
    raw = b"synthetic reference"; gen, mark = b"synthetic generation source", b"synthetic status source"
    monkeypatch.setattr(v, "REFERENCE_SHA", v.digest(raw)); monkeypatch.setattr(v, "GENERATION_SHA", v.digest(gen)); monkeypatch.setattr(v, "WATERMARK_SHA", v.digest(mark))
    paths = {}
    for key, content in [("reference_path", raw), ("generation_source_path", gen), ("watermark_source_path", mark)]:
        p = tmp_path / key; p.write_bytes(content); paths[key] = str(p)
    runtime = {"tool_version": v.TOOL_VERSION, "engine_id": "omnivoice", "model_sha256": "1" * 64}
    path = tmp_path / "runtime.json"; path.write_text(v.canonical(runtime), encoding="utf-8")
    cfg = {**paths, "voice_config_ref": v.VOICE_REF, "generate_url": "http://127.0.0.1:1/mounted/generate",
           "watermark_status_url": "http://127.0.0.1:1/mounted/watermark/status", "reference_text": fixture()["text"],
           "runtime_manifest_path": str(path), "runtime_manifest_sha256": v.digest(path.read_bytes()),
           "max_attempts": 3, "timeout_seconds": 10, "backoff_seconds": .1}
    # Derived temporary reference metadata and test-only pin, never an approval.
    locked = locked_fixture(); locked["reference"]["sha256"] = v.REFERENCE_SHA
    lp = tmp_path / "locked.json"; lp.write_text(v.canonical(locked), encoding="utf-8")
    cfg["locked_voice_config_path"] = str(lp)
    monkeypatch.setattr(v, "LOCKED_CONFIG_SHA", v.digest(lp.read_bytes()))
    p = tmp_path / "adapter.json"; p.write_text(v.canonical(cfg), encoding="utf-8")
    return p, cfg


def test_real_loader_reads_only_pinned_host_files(tmp_path, monkeypatch):
    path, cfg = host_config(tmp_path, monkeypatch)
    before = {p: p.read_bytes() for p in tmp_path.iterdir()}
    loaded = v.load_config(path)
    assert loaded["runtime"]["engine_id"] == "omnivoice" and loaded["reference_bytes"] == b"synthetic reference"
    assert before == {p: p.read_bytes() for p in tmp_path.iterdir()}


@pytest.mark.parametrize("field,value", [("generate_url", "https://example.org/generate"), ("generate_url", "http://127.0.0.1:1/generate?x=1"),
    ("watermark_status_url", "http://127.0.0.1:2/watermark/status"), ("max_attempts", True), ("max_attempts", 0),
    ("max_attempts", 6), ("timeout_seconds", 0), ("timeout_seconds", 301), ("backoff_seconds", -1),
    ("voice_config_ref", "other")])
def test_config_denies_remote_or_unbounded_requests(tmp_path, monkeypatch, field, value):
    path, cfg = host_config(tmp_path, monkeypatch); cfg[field] = value; path.write_text(v.canonical(cfg), encoding="utf-8")
    with pytest.raises(ValueError): v.load_config(path)


@pytest.mark.parametrize("field,code", [("reference_path", "reference_source_changed"),
    ("generation_source_path", "service_source_changed"), ("watermark_source_path", "service_source_changed"),
    ("runtime_manifest_path", "runtime_manifest_changed")])
def test_real_file_drift_caught_by_loader(tmp_path, monkeypatch, field, code):
    path, cfg = host_config(tmp_path, monkeypatch); Path(cfg[field]).write_bytes(b"changed")
    with pytest.raises(ValueError, match=code): v.load_config(path)


def test_real_httpx_contract_has_only_status_and_generate_and_no_settings():
    args, cfg, reply = case(); calls = []
    def handler(req):
        calls.append((req.method, req.url.path))
        if req.method == "GET": return httpx.Response(200, json={"invisible_enabled": True, "audioseal_available": True})
        body = req.read()
        for part in [b'name="num_step"\r\n\r\n64', b'name="seed"\r\n\r\n20261003', b'name="effect_preset"\r\n\r\nraw', b'name="ref_audio"',
                     b'name="denoise"\r\n\r\nfalse', b'name="postprocess_output"\r\n\r\nfalse',
                     b'name="language"\r\n\r\nChinese', b'name="max_chunk_chars"\r\n\r\n0']:
            assert part in body
        for forbidden in [b'name="mode"', b'name="profile_id"', b'name="duration"', b'name="watermark"']:
            assert forbidden not in body
        return httpx.Response(200, content=reply["content"], headers=reply["headers"])
    def factory(c):
        obj = v.HttpTransport.__new__(v.HttpTransport); obj.cfg = c
        obj.client = httpx.AsyncClient(transport=httpx.MockTransport(handler), trust_env=False, follow_redirects=False)
        return obj
    result = asyncio.run(v.request(args, lambda: cfg, factory))
    assert result["status"] == "generated" and calls == [("GET", "/watermark/status"), ("POST", "/generate"), ("GET", "/watermark/status")]
    assert result["param_application"] == "unknown" and result["form_verification_scope"] == "prepared_multipart_bytes"


def test_native_director_dispatch_does_not_touch_workbench_or_db(tmp_path):
    args, cfg, reply = case(); cap = object.__new__(DirectorCapabilities)
    cap.home = tmp_path; cap.voice_studio_config_loader = lambda: cfg
    cap.voice_studio_transport_factory = lambda c: Fake(c, reply)
    director = object.__new__(AutonomousDirector); director.capabilities = cap
    director.model_lock = asyncio.Lock()
    async def busy(): return False
    async def release(): assert director.model_lock.locked()
    director.busy = busy; director.service = SimpleNamespace(_release_model_for_render=release)
    director.store = SimpleNamespace(get=lambda _: {"session_id": "fixture-session"})
    director.workbench = SimpleNamespace(call=lambda *_: pytest.fail("workbench touched"))
    call = {"function": {"name": "request_voiceover", "arguments": json.dumps(args)}}
    validate(args, BY_NAME["request_voiceover"]["function"]["parameters"])
    result = asyncio.run(director._invoke("fixture-root", call, {}))
    assert result["status"] == "generated" and "content_base64" not in result["audio"]
    path = Path(result["audio"]["candidate_path"]); assert path.read_bytes() == wav_bytes()
    before = path.stat().st_mtime_ns
    v.persist_candidate(tmp_path, run()[0]); assert path.stat().st_mtime_ns == before
    assert cap.call("fixture-session", "request_voiceover", args)["receipt_type"] == "async_adapter_required"


@pytest.mark.parametrize("mode,code", [("busy", "gpu_handoff_timeout"), ("locked", "gpu_handoff_timeout"),
    ("error", "gpu_handoff_error"), ("release_timeout", "gpu_handoff_timeout")])
def test_director_gpu_handoff_is_bounded_and_never_submits_on_failure(tmp_path, mode, code):
    args, cfg, reply = case(); calls = []
    async def run_case():
        lock = asyncio.Lock()
        if mode == "locked": await lock.acquire()
        async def busy(): return mode == "busy"
        async def release():
            if mode == "release_timeout": await asyncio.sleep(1)
            if mode == "error": raise RuntimeError("fixture release failed")
        cap = SimpleNamespace(home=tmp_path, voice_studio_config_loader=lambda: cfg,
            voice_studio_transport_factory=lambda c: Fake(c, reply, calls=calls))
        d = SimpleNamespace(capabilities=cap, model_lock=lock, busy=busy,
            service=SimpleNamespace(_release_model_for_render=release))
        result = await v.request_director(d, args)
        assert lock.locked() == (mode == "locked")
        return result
    result = asyncio.run(run_case()); assert result["receipt_type"] == code and not calls


def test_storage_conflict_never_overwrites_candidate(tmp_path):
    result = run()[0]; directory = tmp_path / "voiceover-candidates"; directory.mkdir()
    path = directory / (result["binding"]["source_sha"] + ".wav"); path.write_bytes(b"existing conflict")
    with pytest.raises(ValueError, match="candidate_conflict"): v.persist_candidate(tmp_path, result)
    assert path.read_bytes() == b"existing conflict"


@pytest.mark.parametrize("failure", ["exception", "timeout"])
def test_cleanup_failure_is_bounded_explicit_and_keeps_only_candidate(failure):
    args, cfg, reply = case()
    class BrokenClose(Fake):
        async def close(self):
            if failure == "timeout": await asyncio.sleep(1)
            else: raise RuntimeError("synthetic cleanup failure")
    result = asyncio.run(v.request(args, lambda: cfg, lambda c: BrokenClose(c, reply)))
    assert result["status"] == "degraded" and result["receipt_type"] == "transport_cleanup_error"
    assert result["attempts"][0]["close_error"] and result["audio"]["source_sha"] == v.digest(wav_bytes())


def test_retry_delay_failure_returns_complete_section_receipt():
    args, cfg, reply = case()
    async def broken_sleep(_): raise RuntimeError("synthetic backoff failure")
    result = asyncio.run(v.request(args, lambda: cfg, lambda c: Fake(c, reply, "connect"), broken_sleep))
    assert result["receipt_type"] == "retry_backoff_error" and result["complete"]


def test_native_storage_error_degrades_without_regenerating(tmp_path):
    args, cfg, reply = case(); calls = []
    (tmp_path / "voiceover-candidates").write_bytes(b"conflicting regular file")
    cap = SimpleNamespace(home=tmp_path, voice_studio_config_loader=lambda: cfg,
                          voice_studio_transport_factory=lambda c: Fake(c, reply, calls=calls))
    result = asyncio.run(v.request_native(cap, args))
    assert result["receipt_type"] == "candidate_storage_error" and calls.count("generate") == 1
    assert "content_base64" not in result["audio"]


def test_synthetic_locked_json_snapshot_is_self_consistent():
    raw = base64.b64decode(LOCKED_SOURCE_B64)
    assert json.loads(raw) == locked_fixture()
    assert b'C:\\\\Users' not in raw and b'codex' not in raw.lower()
    assert v.validate_generation(locked_fixture()["generation"]) == locked_fixture()["generation"]
    assert locked_fixture()["generation"]["denoise"] is False
    assert locked_fixture()["generation"]["postprocess_output"] is False


@pytest.mark.parametrize("field", sorted(v.GENERATION_FIELDS))
def test_missing_locked_field_is_explicit_and_creates_no_transport(field):
    args, cfg, _ = case(); del cfg["locked_generation"][field]
    def forbidden(_): pytest.fail("transport created for missing lock field")
    result = asyncio.run(v.request(args, lambda: cfg, forbidden))
    assert result["receipt_type"] == "locked_generation_missing_or_invalid"
    assert result["status"] == "degraded" and result["complete"] and not result["attempts"]


@pytest.mark.parametrize("field", ["denoise", "postprocess_output"])
@pytest.mark.parametrize("invalid", [None, 0, 1, "false", "true", [], {}])
def test_processing_flags_must_be_locked_booleans_not_defaults(field, invalid):
    args, cfg, _ = case(); cfg["locked_generation"][field] = invalid
    def forbidden(_): pytest.fail("transport created for illegal lock flag")
    result = asyncio.run(v.request(args, lambda: cfg, forbidden))
    assert result["receipt_type"] == "locked_generation_missing_or_invalid" and result["audio"] is None


@pytest.mark.parametrize("denoise,postprocess", [(False, False), (True, False), (False, True), (True, True)])
def test_form_follows_locked_values_instead_of_boolean_literals(denoise, postprocess):
    args, cfg, reply = case(); cfg["locked_generation"].update(denoise=denoise, postprocess_output=postprocess)
    expected = v.generation_form(cfg, args["text"]); posts = []
    def handler(req):
        if req.method == "GET": return httpx.Response(200, json={"invisible_enabled": True, "audioseal_available": True})
        posts.append(req)
        raw = req.read()
        for key, value in expected.items():
            assert ('name="'+key+'"\r\n\r\n'+value+'\r\n').encode('utf-8') in raw
        return httpx.Response(200, headers=reply["headers"], content=reply["content"])
    def factory(c):
        obj = v.HttpTransport.__new__(v.HttpTransport); obj.cfg = c
        obj.client = httpx.AsyncClient(transport=httpx.MockTransport(handler), trust_env=False)
        return obj
    result = asyncio.run(v.request(args, lambda: cfg, factory))
    assert len(posts) == 1 and result["status"] == "generated"
    assert result["sent_form_parameters"]["denoise"] == str(denoise).lower()
    assert result["sent_form_parameters"]["postprocess_output"] == str(postprocess).lower()
    assert result["param_application"] == "unknown"


@pytest.mark.parametrize("field", ["denoise", "postprocess_output"])
@pytest.mark.parametrize("fault", ["drop", "wrong_value", "inplace_drop"])
def test_divergent_server_default_and_undeliverable_field_fail_before_post(field, fault):
    args, cfg, reply = case(); posts = []
    def handler(req):
        if req.method == "GET": return httpx.Response(200, json={"invisible_enabled": True, "audioseal_available": True})
        posts.append(req)
        # If called, service could silently use true. The test requires POST=0.
        return httpx.Response(200, headers=reply["headers"], content=reply["content"])
    def factory(c):
        obj = v.HttpTransport.__new__(v.HttpTransport); obj.cfg = c
        obj.client = httpx.AsyncClient(transport=httpx.MockTransport(handler), trust_env=False)
        build = obj.client.build_request
        def broken_build(*args, **kwargs):
            data = kwargs["data"] if fault == "inplace_drop" else dict(kwargs["data"])
            if fault == "wrong_value": data[field] = "true"
            else: del data[field]
            return build(*args, **{**kwargs, "data": data})
        obj.client.build_request = broken_build
        return obj
    result = asyncio.run(v.request(args, lambda: cfg, factory))
    assert not posts and result["status"] == "degraded" and result["receipt_type"] == "locked_form_not_deliverable"
    assert len(result["attempts"]) == 1 and not result["human_intervention_required"]


def test_no_complete_parameter_echo_means_unknown_not_lock_application_claim():
    result, _, _ = run()
    assert result["status"] == "generated" and result["param_application"] == "unknown"
    assert result["applied_parameter_echo"] == {"seed": 20261003}
    assert {"denoise", "postprocess_output"} <= set(result["parameters_without_echo"])
    assert result["quality"] == "unknown" and not result["model_loaded_verified"]


def test_host_normalized_complete_service_echo_matches_only_declared_application():
    result, _, _ = run(change_reply=lambda r: r.update(applied_parameters=locked_fixture()["generation"]))
    assert result["param_application"] == "verified" and result["status"] == "generated"
    assert result["parameters_verified_scope"] == "service_echo_only_not_signal_verification"
    assert_scope(result)


def test_partial_echo_is_compared_but_does_not_certify_missing_fields():
    result, _, _ = run(change_reply=lambda r: r.update(applied_parameters={"denoise": False, "postprocess_output": False}))
    assert result["param_application"] == "unknown" and result["status"] == "generated"


@pytest.mark.parametrize("field,value", [("engine", "other"), ("language", "English"), ("num_step", 65),
    ("seed", 7), ("speed", .9), ("guidance_scale", 3), ("effect_preset", "broadcast"), ("denoise", True),
    ("postprocess_output", True), ("duration", 2), ("instruct", "changed"), ("max_chunk_chars", 800), ("stream", True)])
def test_each_echoed_mismatch_degrades_once_without_resubmission(field, value):
    def change(reply):
        applied = copy.deepcopy(locked_fixture()["generation"]); applied[field] = value
        reply["applied_parameters"] = applied
        if field == "seed": reply["headers"]["x-seed"] = str(value)
    result, calls, delays = run(change_reply=change)
    assert result["status"] == "degraded" and result["receipt_type"] == "locked_parameter_mismatch"
    assert result["param_application"] == "mismatch" and result["parameter_mismatches"] == [field]
    assert calls.count("generate") == 1 and not delays


@pytest.mark.parametrize("echo", [None, [], {"unknown_parameter": False}, {"denoise": "false"}, {"postprocess_output": 0}])
def test_malformed_echo_never_becomes_verified(echo):
    result, calls, delays = run(change_reply=lambda r: r.update(applied_parameters=echo))
    assert result["status"] == "degraded" and result["param_application"] != "verified"
    assert calls.count("generate") == 1 and not delays


def test_real_loader_does_not_accept_changed_lock_without_new_trusted_pin(tmp_path, monkeypatch):
    path, cfg = host_config(tmp_path, monkeypatch); lp = Path(cfg["locked_voice_config_path"])
    data = json.loads(lp.read_text(encoding='utf-8')); data["generation"]["denoise"] = True
    lp.write_text(v.canonical(data), encoding='utf-8')
    with pytest.raises(ValueError, match="locked_config_sha_mismatch"): v.load_config(path)
    # Explicit test-only host pin for a simulated later approval, never issued
    # as a production approval. Adapter values follow generation without edits.
    updated = v.load_config(path, approved_lock_sha256=v.digest(lp.read_bytes()))
    assert v.generation_form(updated, fixture()["text"])["denoise"] == "true"


@pytest.mark.parametrize("field,value", [("denoise", None), ("postprocess_output", "false")])
def test_loader_rejects_illegal_generation_even_with_test_pin(tmp_path, monkeypatch, field, value):
    path, cfg = host_config(tmp_path, monkeypatch); lp = Path(cfg["locked_voice_config_path"])
    data = json.loads(lp.read_text(encoding='utf-8')); data["generation"][field] = value
    lp.write_text(v.canonical(data), encoding='utf-8')
    with pytest.raises(ValueError, match="locked_generation_missing_or_invalid"):
        v.load_config(path, approved_lock_sha256=v.digest(lp.read_bytes()))


def test_loader_preserves_matching_reference_text(tmp_path, monkeypatch):
    path, cfg = host_config(tmp_path, monkeypatch); cfg["reference_text"] = "unrelated reference transcript"
    path.write_text(v.canonical(cfg), encoding="utf-8")
    with pytest.raises(ValueError, match="locked_reference_text_mismatch"): v.load_config(path)


def test_mutated_prepared_request_is_rejected_immediately_before_send():
    args, cfg, _ = case(); posts = []
    async def run_case():
        obj = v.HttpTransport.__new__(v.HttpTransport); obj.cfg = cfg
        obj.client = httpx.AsyncClient(transport=httpx.MockTransport(lambda req: posts.append(req)), trust_env=False)
        obj.prepare(args["text"])
        data = v.generation_form(cfg, args["text"]); del data["denoise"]
        obj.prepared = obj.client.build_request("POST", cfg["generate_url"], data=data,
            files={"ref_audio": ("locked-reference.wav", cfg["reference_bytes"], "audio/wav")})
        try:
            with pytest.raises(ValueError, match="locked_form_not_deliverable"): await obj.generate(args["text"])
        finally: await obj.close()
    asyncio.run(run_case()); assert not posts
