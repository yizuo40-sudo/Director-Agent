"""Keep the local director API available without interrupting GPU jobs.

The API restores its durable task ledger on startup. This supervisor only
restarts a missing API; an occupied port or slow API is never killed.
"""
from __future__ import annotations

import argparse
import ctypes
from datetime import datetime
import json
import logging
from pathlib import Path
import socket
import subprocess
import sys
import os
import time
import urllib.request


def healthy(port: int) -> bool:
    try:
        # Local health checks must not inherit an external/system HTTP proxy.
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(f"http://127.0.0.1:{port}/api/health", timeout=2) as response:
            data = json.load(response)
        return data.get("ok") is True and data.get("component") == "director-v2"
    except Exception:
        return False


def recover(port: int) -> dict:
    """Ask a healthy V2 process to sweep deadlines and resume checkpoints."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    request = urllib.request.Request(f"http://127.0.0.1:{port}/api/admin/recover",
        data=b"{}", headers={"Content-Type": "application/json"}, method="POST")
    with opener.open(request, timeout=4) as response:
        return json.load(response)


def port_open(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1):
            return True
    except OSError:
        return False


def director_command(port: int) -> list[str]:
    """Start with durable recovery and the GPU-idle restart watcher enabled."""
    return [sys.executable, "-X", "faulthandler", "-m", "uvicorn", "director_v2.api:app",
            "--host", "127.0.0.1", "--port", str(port), "--lifespan", "on"]


def acquire_mutex(port: int):
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p]
    kernel.CreateMutexW.restype = ctypes.c_void_p
    kernel.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel.ReleaseMutex.argtypes = [ctypes.c_void_p]
    handle = kernel.CreateMutexW(None, True, f"Local\\DirectorAgentV2Supervisor-{port}")
    error = ctypes.get_last_error()
    if not handle:
        raise ctypes.WinError(error)
    if error == 183:  # ERROR_ALREADY_EXISTS: another supervisor owns this port.
        kernel.CloseHandle(handle)
        return None, kernel
    return handle, kernel


def run(root: Path, port: int, interval: float, home: Path | None = None) -> None:
    data_home = (home or root / "data").resolve()
    log_dir = data_home / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(filename=log_dir / "supervisor.log", encoding="utf-8",
                        level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    logging.info("Supervisor started pid=%s port=%s", os.getpid(), port)
    child = None
    handles = []
    failures = 0
    missing = 0
    next_start = 0.0
    started = 0.0
    blocked_logged = False
    while True:
        try:
            now = time.monotonic()
            if child is not None and child.poll() is not None:
                code = child.returncode
                logging.error("Director exited pid=%s code=%s (0x%08X); durable tasks will resume",
                              child.pid, code, code & 0xFFFFFFFF)
                child = None
                for handle in handles:
                    handle.close()
                handles = []
                failures += 1
                next_start = now + min(60, 2 ** min(failures, 6))
            if healthy(port):
                missing = 0
                blocked_logged = False
                try:
                    recovery = recover(port)
                    if recovery.get("scheduled") or recovery.get("expired_waits"):
                        logging.info("Checkpoint recovery scheduled=%s expired_waits=%s",
                                     recovery.get("scheduled"), recovery.get("expired_waits"))
                except Exception:
                    logging.exception("Director checkpoint sweep failed; will retry")
                if child is None or now - started >= 120:
                    failures = 0
            else:
                missing += 1
                # An API which still owns its socket may be starting or busy.
                # Never spawn a duplicate or terminate an in-flight renderer.
                occupied = port_open(port)
                if occupied:
                    if missing >= 3 and not blocked_logged:
                        logging.warning("Port %s occupied but health unavailable; preserving process", port)
                        blocked_logged = True
                elif child is None and missing >= 3 and now >= next_start:
                    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
                    out = open(log_dir / f"server-supervised-{stamp}.out.log", "ab", buffering=0)
                    err = open(log_dir / f"server-supervised-{stamp}.err.log", "ab", buffering=0)
                    handles = [out, err]
                    env = os.environ.copy()
                    env.update(DIRECTOR_V2_HOME=str(data_home), PYTHONUTF8="1",
                               PYTHONIOENCODING="utf-8", PYTHONFAULTHANDLER="1")
                    try:
                        child = subprocess.Popen(
                            director_command(port),
                            cwd=root, env=env, stdin=subprocess.DEVNULL,
                            stdout=out, stderr=err, creationflags=subprocess.CREATE_NO_WINDOW)
                    except Exception:
                        for handle in handles:
                            handle.close()
                        handles = []
                        failures += 1
                        next_start = now + min(60, 2 ** min(failures, 6))
                        raise
                    started = now
                    missing = 0
                    logging.info("Director started pid=%s stdout=%s stderr=%s", child.pid, out.name, err.name)
        except Exception:
            logging.exception("Supervisor check failed; will retry without stopping existing jobs")
        time.sleep(interval)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parent)
    parser.add_argument("--port", type=int, default=8790)
    parser.add_argument("--interval", type=float, default=5)
    parser.add_argument("--home", type=Path, help="Separate durable ledger for an isolated production task")
    args = parser.parse_args()
    if not 1 <= args.port <= 65535 or args.interval < 0.1:
        parser.error("invalid port or interval")
    handle, kernel = acquire_mutex(args.port)
    if handle is None:
        return
    try:
        run(args.root.resolve(), args.port, args.interval, args.home)
    finally:
        kernel.ReleaseMutex(handle)
        kernel.CloseHandle(handle)


if __name__ == "__main__":
    main()
