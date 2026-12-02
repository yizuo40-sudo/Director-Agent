import pytest
from contextlib import nullcontext

from director_v2 import gpu
from director_v2.kernel import HermesKernel
from director_v2.config import Settings


def test_busy_media_queue_never_freed(monkeypatch):
    calls = []
    monkeypatch.setattr(gpu, "_queue_empty", lambda: False)
    monkeypatch.setattr(gpu, "_json", lambda *args, **kwargs: calls.append(args))
    with pytest.raises(RuntimeError, match="渲染"):
        gpu.release_idle_comfy(minimum_free_gib=21, strict=True)
    assert calls == []


def test_media_backend_unavailable_is_not_an_unload_receipt(monkeypatch):
    def offline(): raise OSError("offline")
    monkeypatch.setattr(gpu, "_queue_empty", offline)
    with pytest.raises(RuntimeError, match="无法确认"):
        gpu.release_idle_comfy(minimum_free_gib=21, strict=True)
    monkeypatch.setattr(gpu, "_free_gib", offline)
    with pytest.raises(RuntimeError, match="真实显存"):
        gpu.check_render_vram(minimum_free_gib=21, strict=True)


def test_free_request_success_does_not_waive_24gb_headroom(monkeypatch):
    calls = []
    monkeypatch.setattr(gpu, "_queue_empty", lambda: True)
    monkeypatch.setattr(gpu, "_free_gib", lambda: 20.5)
    monkeypatch.setattr(gpu.time, "sleep", lambda _: None)
    def fake_json(path, body=None, **kwargs):
        calls.append((path, body))
        if path == "/prompt": return {"prompt_id": "release-probe"}
        if path.startswith("/history/"): return {"release-probe": {"status": {"completed": True}}}
        return {}
    monkeypatch.setattr(gpu, "_json", fake_json)
    with pytest.raises(RuntimeError, match="仅剩"):
        gpu.release_idle_comfy(minimum_free_gib=21, strict=True)
    assert ("/free", {"unload_models": True, "free_memory": True}) in calls
    with pytest.raises(RuntimeError): gpu.check_render_vram(minimum_free_gib=21, strict=True)


def test_render_handoff_clears_text_and_media_before_admission(tmp_path, monkeypatch):
    kernel = HermesKernel(Settings(tmp_path, "http://127.0.0.1:1", "fake", "local", "http://127.0.0.1:1", None))
    calls = []
    monkeypatch.setattr(kernel, "unload_local_models", lambda: calls.append("unload_text"))
    monkeypatch.setattr(gpu, "release_idle_comfy", lambda **kwargs: calls.append(("unload_media", kwargs)))
    monkeypatch.setattr(gpu, "check_render_vram", lambda **kwargs: calls.append(("verify_vram", kwargs)))
    monkeypatch.setattr(gpu, "handoff_receipt", lambda *args, **kwargs: calls.append("record"))
    from director_v2 import resource_coordinator
    monkeypatch.setattr(resource_coordinator, "gpu_lock", lambda **kwargs: nullcontext())
    monkeypatch.setattr(resource_coordinator, "record_ready", lambda owner: calls.append(("lease", owner)))
    kernel.release_for_render()
    assert calls == ["unload_text", ("unload_media", {"minimum_free_gib": 21, "strict": True}),
                     ("verify_vram", {"minimum_free_gib": 21, "strict": True}), ("lease", "media"), "record"]


def test_text_handoff_writes_director_lease_while_holding_shared_mutex(tmp_path, monkeypatch):
    from contextlib import nullcontext
    from director_v2 import kernel as kernel_module, resource_coordinator
    kernel = HermesKernel(Settings(tmp_path, "http://127.0.0.1:1", "fake", "local", "http://127.0.0.1:1", None))
    calls = []
    class Response:
        def __enter__(self): return self
        def __exit__(self, *args): return False
        def read(self): return b'{"models": []}'
    monkeypatch.setattr(kernel_module, "urlopen", lambda *args, **kwargs: Response())
    class Lock:
        def __enter__(self): calls.append("lock-enter")
        def __exit__(self, *args): calls.append("lock-exit")
    monkeypatch.setattr(resource_coordinator, "gpu_lock", lambda **kwargs: Lock())
    monkeypatch.setattr(resource_coordinator, "record_ready", lambda owner: calls.append(("lease", owner)))
    monkeypatch.setattr(gpu, "release_idle_comfy", lambda **kwargs: calls.append(("free-comfy", kwargs)))
    monkeypatch.setattr(gpu, "handoff_receipt", lambda *args, **kwargs: calls.append("receipt"))
    kernel.prepare_text_gpu()
    assert calls[0] == "lock-enter" and "lock-exit" in calls
    assert ("lease", "director") in calls
    assert calls.index(("lease", "director")) < calls.index("lock-exit") < calls.index("receipt")
