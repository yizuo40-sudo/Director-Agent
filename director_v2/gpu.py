"""Verified handoff between the local text model and ComfyUI on one GPU."""

from __future__ import annotations

import json
import time
import uuid
from pathlib import Path
from urllib.error import URLError
from urllib.request import Request, urlopen

COMFY = "http://127.0.0.1:8188"


def _json(path: str, body: dict | None = None, timeout: int = 10) -> dict:
    data = None if body is None else json.dumps(body).encode("utf-8")
    request = Request(COMFY + path, data=data,
                      headers={"Content-Type": "application/json"} if data else {},
                      method="POST" if data else "GET")
    with urlopen(request, timeout=timeout) as response:
        raw = response.read()
        return json.loads(raw) if raw else {}


def _queue_empty() -> bool:
    state = _json("/queue")
    return not (state.get("queue_running") or state.get("queue_pending"))


def _free_gib() -> float:
    stats = _json("/system_stats")
    device = next((item for item in stats.get("devices", []) if item.get("type") == "cuda"), None)
    if not device:
        raise RuntimeError("ComfyUI 未报告 CUDA 显卡")
    return float(device.get("vram_free", 0)) / (1024 ** 3)


def release_idle_comfy(active_text: bool = False, *, minimum_free_gib: float = 18, strict: bool = False) -> None:
    """Release idle media weights; never touch a running or queued job."""
    try:
        idle = _queue_empty()
    except (OSError, URLError, TimeoutError):
        if strict:
            raise RuntimeError("无法确认ComfyUI队列空闲，未进行GPU切换")
        # Chat may work while the optional media backend is offline.
        return
    if not idle:
        raise RuntimeError("ComfyUI 正在渲染；等待媒体任务完成后再加载 Qwen")
    if active_text:
        return
    _json("/free", {"unload_models": True, "free_memory": True}, timeout=30)
    # ComfyUI processes /free on its next prompt. This tiny, temporary probe
    # supplies that prompt without loading a generation model.
    marker = "_DirectorAgentV2_free_" + uuid.uuid4().hex[:10]
    graph = {
        "1": {"class_type": "EmptyImage", "inputs": {"width": 16, "height": 16, "batch_size": 1, "color": 0}},
        "2": {"class_type": "SaveImage", "inputs": {"images": ["1", 0], "filename_prefix": marker}},
    }
    submitted = _json("/prompt", {"prompt": graph}, timeout=30)
    prompt_id = submitted.get("prompt_id")
    if not prompt_id:
        raise RuntimeError("ComfyUI 未确认显存释放探针")
    deadline = time.monotonic() + 60
    images = []
    while time.monotonic() < deadline:
        history = _json("/history/" + str(prompt_id), timeout=10).get(prompt_id, {})
        status = history.get("status") or {}
        if status.get("status_str") == "error":
            raise RuntimeError("ComfyUI 显存释放探针失败")
        images = [image for node in history.get("outputs", {}).values()
                  for image in node.get("images", [])]
        if status.get("completed") or (images and status.get("status_str") == "success"):
            break
        time.sleep(1)
    else:
        raise TimeoutError("ComfyUI 显存释放探针超时")
    try:
        argv = _json("/system_stats").get("system", {}).get("argv", [])
        if "--output-directory" in argv:
            output_dir = Path(argv[argv.index("--output-directory") + 1]).resolve()
            for image in images:
                name = str(image.get("filename") or "")
                if name.startswith(marker):
                    candidate = (output_dir / str(image.get("subfolder") or "") / name).resolve()
                    if candidate.is_relative_to(output_dir):
                        candidate.unlink(missing_ok=True)
    except (OSError, ValueError, TypeError):
        pass
    if not _queue_empty():
        raise RuntimeError("ComfyUI 在显存交接期间接到新任务")
    # Driver and CUDA allocator accounting can lag behind /free and the
    # preceding Ollama unload. Wait for actual free VRAM before handoff.
    for _ in range(20):
        free = _free_gib()
        if free >= minimum_free_gib:
            return
        time.sleep(1)
    raise RuntimeError(f"ComfyUI 清理后仅剩 {free:.1f} GiB 显存，未加载 Qwen")


def check_render_vram(*, minimum_free_gib: float = 12, strict: bool = False) -> None:
    """Confirm enough free VRAM after Ollama /api/ps becomes empty."""
    try:
        free = _free_gib()
    except (OSError, URLError, TimeoutError):
        if strict:
            raise RuntimeError("无法读取真实显存，未启动生成")
        # The Workbench submission will report the missing media backend.
        return
    if free < minimum_free_gib:
        raise RuntimeError(f"Qwen 卸载后仅剩 {free:.1f} GiB 显存，未启动生成")


def handoff_receipt(home, target, status, error=None):
    """Observed VRAM/queue receipt, never an inferred model-unload success."""
    from datetime import datetime, timezone
    entry = {"at": datetime.now(timezone.utc).isoformat(), "target": target, "status": status, "error": error}
    try:
        entry.update(free_gib=round(_free_gib(), 3), queue_empty=_queue_empty())
    except Exception as exc:
        entry["measurement_error"] = type(exc).__name__
    path = Path(home) / "gpu-handoffs.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf8") as output:
        output.write(json.dumps(entry, ensure_ascii=False) + "\n")
