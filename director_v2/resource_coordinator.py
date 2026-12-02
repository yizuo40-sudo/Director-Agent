"""Shared fail-closed single-GPU lease used by Director Agent and Workbench."""
from __future__ import annotations

import contextlib
import ctypes
import datetime as dt
import json
import os
from pathlib import Path
import socket
import subprocess
import time
from urllib.request import Request, build_opener, ProxyHandler

PROTOCOL = "director-gpu-lease-v1"
LOCK_NAME = "Local\\DirectorProductionGPU-v1"
FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0)
OPENER = build_opener(ProxyHandler({}))


class ResourceBusy(RuntimeError):
    pass


def resource_root() -> Path:
    configured = os.environ.get("DIRECTOR_RESOURCE_HOME", "").strip()
    if configured:
        return Path(configured).expanduser().resolve()
    local = os.environ.get("LOCALAPPDATA")
    if local:
        return (Path(local) / "DirectorProduction" / "ResourceCoordinator").resolve()
    return (Path.home() / ".director-production" / "resource-coordinator").resolve()


def state_path() -> Path:
    return resource_root() / "gpu-lease.json"


@contextlib.contextmanager
def gpu_lock(timeout: float = 1.0):
    """OS mutex shared across both apps; process exit releases ownership."""
    if os.name != "nt":
        raise ResourceBusy("GPU coordinator requires the Windows named mutex")
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p]
    kernel.CreateMutexW.restype = ctypes.c_void_p
    kernel.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    kernel.WaitForSingleObject.restype = ctypes.c_uint32
    kernel.ReleaseMutex.argtypes = kernel.CloseHandle.argtypes = [ctypes.c_void_p]
    handle = kernel.CreateMutexW(None, False, LOCK_NAME)
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    owned = False
    try:
        result = kernel.WaitForSingleObject(handle, max(0, int(timeout * 1000)))
        if result not in (0, 0x80):
            raise ResourceBusy("Another Director service is changing GPU ownership")
        owned = True
        yield
    finally:
        if owned:
            kernel.ReleaseMutex(handle)
        kernel.CloseHandle(handle)


def _http_json(url: str, body: dict | None = None, timeout: float = 3) -> dict:
    data = None if body is None else json.dumps(body).encode("utf-8")
    request = Request(url, data=data,
                      headers={"Content-Type": "application/json"} if data else {},
                      method="POST" if data else "GET")
    with OPENER.open(request, timeout=timeout) as response:
        raw = response.read(2_000_000)
        return json.loads(raw) if raw else {}


def ensure_comfy_idle() -> None:
    base = os.environ.get("DIRECTOR_COMFY_URL", "http://127.0.0.1:8188").rstrip("/")
    try:
        state = _http_json(base + "/queue")
    except Exception as exc:
        raise ResourceBusy("Cannot verify ComfyUI queue; GPU admission denied") from exc
    if state.get("queue_running") or state.get("queue_pending"):
        raise ResourceBusy("ComfyUI has queued or running work; GPU admission denied")


def _gpu_snapshot() -> dict:
    try:
        output = subprocess.check_output(
            ["nvidia-smi", "--query-gpu=memory.total,memory.used,memory.free", "--format=csv,noheader,nounits"],
            text=True, encoding="utf-8", timeout=10, creationflags=FLAGS,
        ).strip().splitlines()
        if len(output) != 1:
            raise ValueError("Expected exactly one NVIDIA GPU")
        total, used, free = (int(value.strip()) for value in output[0].split(","))
        return {"total_mib": total, "used_mib": used, "free_mib": free}
    except Exception as exc:
        raise ResourceBusy("NVIDIA GPU state could not be verified") from exc


def _listener_process(port: int) -> dict:
    try:
        import psutil
        listeners = [item for item in psutil.net_connections(kind="tcp")
                     if item.status == psutil.CONN_LISTEN and item.laddr.port == int(port)]
        pids = {item.pid for item in listeners if item.pid}
        if len(pids) != 1:
            raise ValueError("listener PID is missing or ambiguous")
        process = psutil.Process(next(iter(pids)))
        return {"pid": process.pid, "exe": str(Path(process.exe()).resolve()), "cmdline": process.cmdline()}
    except Exception:
        if os.name != "nt":
            raise ResourceBusy(f"Listener {port} identity is unavailable")
        script = ("$pids=@(Get-NetTCPConnection -State Listen -LocalPort " + str(int(port)) +
                  " -ErrorAction Stop | Select-Object -ExpandProperty OwningProcess -Unique); "
                  "if($pids.Count -ne 1){exit 21}; "
                  "$p=Get-CimInstance Win32_Process -Filter ('ProcessId = ' + [string]$pids[0]); "
                  "if(-not $p -or -not $p.ExecutablePath){exit 22}; "
                  "[ordered]@{pid=[int]$p.ProcessId;exe=[string]$p.ExecutablePath;cmdline=[string]$p.CommandLine}|ConvertTo-Json -Compress")
        try:
            raw = subprocess.check_output(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
                                          text=True, encoding="utf-8", timeout=12, creationflags=FLAGS,
                                          stderr=subprocess.STDOUT)
            item = json.loads(raw)
            return {"pid": int(item["pid"]), "exe": str(Path(item["exe"]).resolve()),
                    "cmdline": [str(item["cmdline"])]}
        except Exception as exc:
            raise ResourceBusy(f"Listener {port} process identity is unavailable") from exc


def _capture_listener_pids() -> dict[str, int]:
    result = {}
    for port in (8188, 8766, 8790, 11435, 18790):
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                listening = True
        except OSError:
            listening = False
        if listening:
            # A reachable service with unknown process ownership is a hard failure.
            result[str(port)] = int(_listener_process(port)["pid"])
    return result


def _read_state() -> dict:
    path = state_path()
    if not path.is_file():
        raise ResourceBusy("GPU lease is missing; ownership is unknown")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise ResourceBusy("GPU lease is unreadable; ownership is unknown") from exc
    if data.get("protocol") != PROTOCOL:
        raise ResourceBusy("GPU lease protocol is missing or unsupported")
    return data


def record_ready(owner: str) -> dict:
    """Record a freshly observed owner. Caller must hold gpu_lock()."""
    if owner not in {"director", "media"}:
        raise ValueError("owner must be director or media")
    ensure_comfy_idle()
    if owner == "media":
        model_url = os.environ.get("DIRECTOR_OLLAMA_URL", "http://127.0.0.1:11435").rstrip("/")
        try:
            models = _http_json(model_url + "/api/ps").get("models") or []
        except Exception as exc:
            if not os.environ.get("DIRECTOR_ALLOW_STANDALONE_MEDIA_CLAIM"):
                raise ResourceBusy("Ollama residency could not be checked; media lease denied") from exc
            models = []
        if models:
            raise ResourceBusy("Director model is still resident; media lease denied")
    listeners = _capture_listener_pids()
    if "8188" not in listeners:
        raise ResourceBusy("ComfyUI listener identity is missing")
    comfy = _listener_process(8188)
    command_line = " ".join(comfy["cmdline"]).casefold()
    configured_python = os.environ.get("DIRECTOR_COMFY_PYTHON", "").strip()
    if "main.py" not in command_line or "8188" not in command_line:
        raise ResourceBusy("ComfyUI process identity does not match the expected server")
    if configured_python and Path(comfy["exe"]).resolve() != Path(configured_python).expanduser().resolve():
        raise ResourceBusy("ComfyUI executable differs from DIRECTOR_COMFY_PYTHON")
    gpu = _gpu_snapshot()
    minimum_free = float(os.environ.get("DIRECTOR_STANDALONE_MEDIA_MIN_FREE_GIB", "21"))
    if owner == "media" and os.environ.get("DIRECTOR_ALLOW_STANDALONE_MEDIA_CLAIM") and gpu["free_mib"] < minimum_free * 1024:
        raise ResourceBusy(f"Only {gpu['free_mib'] / 1024:.1f} GiB VRAM is free; standalone media admission requires {minimum_free:.1f} GiB")
    if owner == "media" and gpu["total_mib"] < 20000:
        raise ResourceBusy("This GPU model has no validated Director-Workbench standalone profile")
    data = {
        "protocol": PROTOCOL,
        "updated_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "phase": "ready",
        "mode": owner,
        "gpu_owner": owner,
        "claim_mode": "standalone_observed" if os.environ.get("DIRECTOR_ALLOW_STANDALONE_MEDIA_CLAIM") else "agent_handoff",
        "listener_pids": listeners,
        "comfy_python": comfy["exe"],
        "gpu": gpu,
    }
    path = state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + f".{os.getpid()}.tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(temporary, path)
    events = path.with_name("gpu-events.jsonl")
    with events.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps({"at": data["updated_at"], "event": "owner_ready", "owner": owner,
                                 "pid": os.getpid()}, ensure_ascii=False) + "\n")
    return data


def validate_live_resource_state(expected_owner: str = "media", max_age_seconds: int = 120) -> dict:
    state = _read_state()
    try:
        updated = dt.datetime.fromisoformat(str(state["updated_at"]))
        if updated.tzinfo is None:
            raise ValueError("timestamp must include timezone")
        age = (dt.datetime.now(updated.tzinfo) - updated).total_seconds()
    except Exception as exc:
        raise ResourceBusy("GPU lease timestamp is invalid") from exc
    if age < -5 or age > max_age_seconds:
        raise ResourceBusy(f"GPU lease expired ({age:.0f}s); ownership must be re-attested")
    if (state.get("phase"), state.get("mode"), state.get("gpu_owner")) != ("ready", expected_owner, expected_owner):
        raise ResourceBusy(f"GPU lease does not authorize {expected_owner}")
    recorded = state.get("listener_pids") or {}
    if "8188" not in recorded:
        raise ResourceBusy("GPU lease has no ComfyUI listener PID")
    for port, expected_pid in recorded.items():
        actual = _listener_process(int(port))
        if int(actual["pid"]) != int(expected_pid):
            raise ResourceBusy(f"Listener {port} PID changed; admission denied")
    comfy = _listener_process(8188)
    args = " ".join(comfy["cmdline"]).casefold()
    if (Path(comfy["exe"]).resolve() != Path(state.get("comfy_python", "")).resolve()
            or "main.py" not in args or "8188" not in args):
        raise ResourceBusy("ComfyUI executable or command line changed")
    baseline = state.get("gpu") or {}
    current_gpu = _gpu_snapshot()
    if baseline.get("total_mib") and abs(int(baseline["total_mib"]) - int(current_gpu["total_mib"])) > 512:
        raise ResourceBusy("NVIDIA GPU differs from the lease device")
    if expected_owner == "media":
        model_url = os.environ.get("DIRECTOR_OLLAMA_URL", "http://127.0.0.1:11435").rstrip("/")
        try:
            models = _http_json(model_url + "/api/ps").get("models") or []
        except Exception as exc:
            if state.get("claim_mode") != "standalone_observed":
                raise ResourceBusy("Ollama residency could not be checked; media admission denied") from exc
            models = []
        if models:
            raise ResourceBusy("Director model is still resident; media admission denied")
    return {"state": state, "age_seconds": age, "gpu": current_gpu}


def validate_or_claim_standalone_media() -> dict:
    """Allow direct Workbench use only after a conservative, read-only cold claim."""
    try:
        return validate_live_resource_state("media")
    except ResourceBusy as exc:
        message = str(exc)
        reclaimable = ("GPU lease is missing;" in message
                       or "does not authorize media" in message
                       or "GPU lease expired" in message)
        if not reclaimable:
            raise
    # Do not unload Ollama or ComfyUI here. A claim succeeds only when the queue
    # is idle, the text model is absent (or no Ollama service exists), and the
    # NVIDIA driver reports the full 3090-class admission reserve as free.
    os.environ["DIRECTOR_ALLOW_STANDALONE_MEDIA_CLAIM"] = "1"
    try:
        return record_ready("media")
    finally:
        os.environ.pop("DIRECTOR_ALLOW_STANDALONE_MEDIA_CLAIM", None)
