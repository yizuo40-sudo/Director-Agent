"""Lazy loopback host for installed VoiceStudio routers. No startup TTS preload.

The parent validates the pinned adapter/source/reference before launch. Each
dubbing operation shuts down its owned process before releasing the GPU lock.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from urllib.request import Request, build_opener, ProxyHandler
from urllib.parse import urlsplit

COMPONENT = "director-lazy-voice-v1"
INSTALL = Path(os.environ.get("DIRECTOR_VOICE_RUNTIME", str(Path(__file__).resolve().parents[1] / "runtime" / "VoiceStudio"))).expanduser()
MODEL = Path(os.environ.get("DIRECTOR_VOICE_MODEL_DIR", str(Path(__file__).resolve().parents[1] / "models" / "omnivoice"))).expanduser()


def probe(base):
    try:
        with build_opener(ProxyHandler({})).open(base + "/director-health", timeout=1) as response:
            return json.load(response).get("component") == COMPONENT
    except Exception:
        return False


def start(home, config):
    base = config["generate_url"].removesuffix("/generate")
    if probe(base):
        raise RuntimeError("VoiceStudio已被另一配音操作占用；系统稍后自动恢复")
    python = INSTALL / ".venv" / "Scripts" / "python.exe"
    if not python.is_file() or not MODEL.is_dir():
        raise RuntimeError("本机VoiceStudio运行时或锁定模型缺失")
    root = Path(home) / "voice-service"; root.mkdir(exist_ok=True)
    environment = os.environ.copy()
    environment.update(DIRECTOR_LAZY_VOICE_HOME=str(root), PYTHONUTF8="1", PYTHONIOENCODING="utf8")
    log = root / "service.log"
    with log.open("ab") as stream:
        child = subprocess.Popen([str(python), str(Path(__file__).resolve()), "--base", base],
                                 cwd=INSTALL, env=environment, stdin=subprocess.DEVNULL, stdout=stream, stderr=stream,
                                 creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    until = time.monotonic() + 60
    while time.monotonic() < until:
        if probe(base):
            return child, base
        if child.poll() is not None:
            raise RuntimeError("配音服务启动失败，详见voice-service/service.log")
        time.sleep(.25)
    child.terminate(); child.wait(timeout=15)
    raise RuntimeError("配音服务启动超时")


def stop(child, base):
    if child.poll() is not None:
        return
    try:
        request = Request(base + "/director-stop", data=b"{}", method="POST")
        with build_opener(ProxyHandler({})).open(request, timeout=3) as response:
            json.load(response)
        child.wait(timeout=20)
    except Exception:
        # Only this operation's child is retired, never an unrelated service.
        child.terminate(); child.wait(timeout=15)


def main():
    parser = argparse.ArgumentParser(); parser.add_argument("--base", required=True); args = parser.parse_args()
    url = urlsplit(args.base)
    if url.scheme != "http" or url.hostname != "127.0.0.1" or not url.port:
        raise ValueError("Voice service is loopback-only")
    root = Path(os.environ["DIRECTOR_LAZY_VOICE_HOME"]).resolve()
    for directory in (root, root / "data", root / "cache", root / "temp"):
        directory.mkdir(parents=True, exist_ok=True)
    os.environ.update(OMNIVOICE_DATA_DIR=str(root / "data"), OMNIVOICE_MODEL=str(MODEL),
                      OMNIVOICE_CACHE_DIR=str(root / "cache"), HF_HOME=str(root / "cache"),
                      HF_HUB_CACHE=str(root / "cache"), TORCH_HOME=str(root / "cache"),
                      AUDIOSEAL_CACHE_DIR=str(root / "cache"), HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1",
                      TEMP=str(root / "temp"), TMP=str(root / "temp"))
    sys.path[:0] = [str(INSTALL / "backend"), str(INSTALL)]
    from fastapi import FastAPI
    from core.db import init_db
    from api.routers import generation, watermark
    import uvicorn
    init_db()
    app = FastAPI()
    app.include_router(generation.router); app.include_router(watermark.router)
    @app.get("/director-health")
    def health(): return {"ok": True, "component": COMPONENT, "model_preload": False}
    @app.post("/director-stop")
    def shutdown():
        server.should_exit = True
        return {"ok": True}
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=url.port, log_level="warning"))
    server.run()


if __name__ == "__main__":
    main()
