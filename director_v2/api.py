"""Loopback web API and asset delivery for Director Agent V2."""

from __future__ import annotations

import os

# Managed deployment shells may inject this dead loopback proxy.
# Sanitize before any HTTP clients are imported; preserve real proxies.
for _key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
    if os.environ.get(_key, "").rstrip("/").lower() in {"http://127.0.0.1:9", "https://127.0.0.1:9"}:
        os.environ.pop(_key, None)

import asyncio
import logging
import mimetypes
import json
import re
import signal
import shutil
import subprocess
import uuid
from datetime import datetime, timezone
from urllib.request import urlopen
from contextlib import asynccontextmanager
from dataclasses import asdict
from pathlib import Path
from typing import Callable, Literal

from fastapi import FastAPI, File, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, Field, field_validator

from .config import Settings, model_options
from .kernel import HermesKernel
from .routing import classify, classify_director
from .service import DirectorService
from .task_store import TaskStore
from .workbench import Workbench
from .autonomous import AutonomousDirector
from .rejection_guard import run_scope


class ChatRequest(BaseModel):
    session_id: str = Field(min_length=1, max_length=128)
    message: str = Field(min_length=1, max_length=32000)
    idempotency_key: str | None = Field(default=None, max_length=256)
    mode: Literal["auto", "chat", "image", "video"] = "auto"
    attachment_keys: list[str] = Field(default_factory=list, max_length=9)
    run_id: str | None = Field(default=None, min_length=36, max_length=36)
    production_manifest: dict | None = None

    @field_validator("mode", mode="before")
    @classmethod
    def retire_project_mode(cls, value):
        # An older open browser may still send this obsolete mode.
        return "auto" if value == "project" else value


class SessionTitle(BaseModel):
    title: str = Field(min_length=1, max_length=100)


class AuthorizationMode(BaseModel):
    mode: Literal["local_safe", "full_authorized"]


class ModelChoice(BaseModel):
    model_id: str = Field(min_length=1, max_length=150)


class RefinishRequest(BaseModel):
    instruction: str = Field(min_length=1, max_length=32000)
    idempotency_key: str = Field(min_length=1, max_length=256)


class RestartRequest(BaseModel):
    reason: str = Field(min_length=8, max_length=300)


class RecoveryRequest(BaseModel):
    mode: Literal["automatic_degraded_retry", "await_director_decision"]


class WorkflowStart(BaseModel):
    instruction: str = Field(min_length=8, max_length=32000)


class WorkflowReview(BaseModel):
    revision: int = Field(ge=0)
    passed: bool
    reason: str = Field(default="", max_length=2000)
    decisions: dict[str, bool] | None = None
    actor: Literal["总导演（本机审核）", "导演Agent（用户授权内部审核）"] = "总导演（本机审核）"
    evidence: dict | None = None


class WorkflowResumeReview(BaseModel):
    revision: int = Field(ge=0)
    action: Literal["RESUME_REVIEW"]
    candidate_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    reason: str = Field(min_length=8, max_length=1000)


class WorkflowUnlock(BaseModel):
    revision: int = Field(ge=0)
    layer: Literal["characters", "scenes", "shots"]
    shot_ids: list[str] = Field(default_factory=list, max_length=20)
    reason: str = Field(min_length=1, max_length=2000)


def create_app(
    settings: Settings | None = None,
    store: TaskStore | None = None,
    kernel: HermesKernel | None = None,
    workbench: Workbench | None = None,
    gpu_busy_probe: Callable[[], bool] | None = None,
) -> FastAPI:
    settings = settings or Settings.from_env()
    store = store or TaskStore(settings.home / "tasks.sqlite3")
    kernel = kernel or HermesKernel(settings, store)
    workbench = workbench or Workbench(settings)
    service = DirectorService(store, kernel, workbench)
    background: dict[str, asyncio.Task] = {}
    active_chat_requests = 0
    task_locks: dict[str, asyncio.Lock] = {}
    model_turn_lock = asyncio.Lock()
    restart_requested = asyncio.Event()
    upload_dir = settings.home / "uploads"
    allowed_uploads = {
        ".png": ("image", 40 * 1024 * 1024), ".jpg": ("image", 40 * 1024 * 1024),
        ".jpeg": ("image", 40 * 1024 * 1024), ".webp": ("image", 40 * 1024 * 1024),
        ".mp4": ("video", 120 * 1024 * 1024), ".mov": ("video", 120 * 1024 * 1024),
        ".mkv": ("video", 120 * 1024 * 1024), ".webm": ("video", 120 * 1024 * 1024),
        ".txt": ("text", 8 * 1024 * 1024), ".md": ("text", 8 * 1024 * 1024),
        ".srt": ("text", 8 * 1024 * 1024), ".ass": ("text", 8 * 1024 * 1024),
    }

    def comfy_busy_sync() -> bool:
        # The local Qwen model and ComfyUI share one RTX 3090. Never reload
        # Qwen while a Workbench image/video job is using that GPU.
        if gpu_busy_probe is not None:
            return gpu_busy_probe()
        if not isinstance(kernel, HermesKernel):
            return False
        try:
            with urlopen("http://127.0.0.1:8188/queue", timeout=1) as response:
                queue = json.load(response)
            return bool(queue.get("queue_running") or queue.get("queue_pending"))
        except (OSError, ValueError, TimeoutError):
            return False

    def comfy_idle_verified_sync() -> bool:
        """Unlike the scheduling hint above, an unreadable queue is not idle proof."""
        try:
            with urlopen("http://127.0.0.1:8188/queue", timeout=2) as response:
                queue = json.load(response)
            return not bool(queue.get("queue_running") or queue.get("queue_pending"))
        except (OSError, ValueError, TimeoutError):
            return False

    async def comfy_busy() -> bool:
        return await asyncio.to_thread(comfy_busy_sync)

    autonomous = AutonomousDirector(service, model_turn_lock, comfy_busy, request_restart=restart_requested.set)
    from .reviewed_workflow import ReviewedDirector
    reviewed = ReviewedDirector(autonomous)
    app_workflow = reviewed.ledger

    def deferred_chat(session_id: str, message: str) -> dict:
        answer = "工作台正在生图或生成视频，当前显卡需独占。请在任务完成后重新发送这条消息；状态和已生成图片仍可查看。"
        history = store.history(session_id)
        history.extend([{"role": "user", "content": message}, {"role": "assistant", "content": answer}])
        store.save_history(session_id, history)
        return {"text": answer, "route": "chat", "task": None, "related_tasks": None}

    async def registered_asset(file_key: str) -> str:
        item = store.get_upload(file_key)
        if item is None:
            raise HTTPException(404, "uploaded file not found")
        if item["media_kind"] not in {"image", "video"}:
            raise HTTPException(400, "this attachment is not a visual reference")
        if item["asset_id"]:
            return item["asset_id"]
        if settings.bridge_upload_dir is None:
            raise HTTPException(503, "Workbench upload directory is not configured")
        settings.bridge_upload_dir.mkdir(parents=True, exist_ok=True)
        source = Path(item["path"]).resolve()
        if not source.is_relative_to(upload_dir.resolve()) or not source.is_file():
            raise HTTPException(404, "uploaded source file missing")
        bridge_file = settings.bridge_upload_dir / item["file_key"]
        if not bridge_file.exists():
            shutil.copy2(source, bridge_file)
        tool_name = "register_agent_upload" if item["media_kind"] == "image" else "register_agent_video_upload"
        try:
            result = await workbench.call(tool_name, {"file_key": file_key, "name": item["name"][:120]})
        except Exception as exc:
            raise HTTPException(502, f"Workbench could not register upload: {type(exc).__name__}: {exc}") from exc
        asset = result.get("asset") if isinstance(result, dict) else None
        asset_id = asset.get("id") if isinstance(asset, dict) else None
        if not isinstance(asset_id, str) or not asset_id:
            raise HTTPException(502, "Workbench did not return an asset ID")
        store.set_upload_asset(file_key, asset_id)
        return asset_id

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        app.state.event_loop = asyncio.get_running_loop()
        async def restart_after_planning_timeout():
            await restart_requested.wait()
            server = getattr(app.state, "uvicorn_server", None)
            logger = logging.getLogger(__name__)
            logger.error("Planning timeout requested restart; waiting for verified single-GPU idle")
            while True:
                if active_chat_requests or any(not worker.done() for worker in background.values()):
                    await asyncio.sleep(1)
                    continue
                if not await asyncio.to_thread(comfy_idle_verified_sync):
                    await asyncio.sleep(2)
                    continue
                try:
                    async with model_turn_lock:
                        # Recheck after acquiring the model lock so a new media
                        # job cannot race the unload/restart boundary.
                        if not await asyncio.to_thread(comfy_idle_verified_sync):
                            continue
                        await asyncio.to_thread(kernel.unload_local_models)
                        from .gpu import release_idle_comfy
                        await asyncio.to_thread(release_idle_comfy, False)
                        if not await asyncio.to_thread(comfy_idle_verified_sync):
                            continue
                    if server is not None:
                        logger.error("GPU handoff verified; gracefully exiting Director for supervisor restart")
                        server.should_exit = True
                    else:
                        # Uvicorn's CLI owns its Server object outside the ASGI
                        # app. SIGINT is its supported graceful-shutdown path;
                        # the existing supervisor then starts the saved task.
                        logger.error("GPU handoff verified; signaling Uvicorn CLI for graceful supervisor restart")
                        signal.raise_signal(signal.SIGINT)
                    return
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.exception("GPU idle gate not satisfied; Director restart remains deferred")
                    await asyncio.sleep(5)

        restart_watcher = asyncio.create_task(restart_after_planning_timeout())
        try:
            schedule_recoverable_tasks()
            from .workflow_waits import expire_due_waits
            expire_due_waits(store)
            yield
        finally:
            restart_watcher.cancel()
            await asyncio.gather(restart_watcher, return_exceptions=True)
            for task in background.values():
                task.cancel()
            if background:
                await asyncio.gather(*background.values(), return_exceptions=True)
            kernel.close()

    app = FastAPI(title="Director Agent V2", lifespan=lifespan)
    app.state.restart_requested = restart_requested

    def schedule(task_id: str) -> None:
        if task_id in background and not background[task_id].done():
            return
        current=store.get(task_id)
        if not current or (current.get("result") or {}).get("autonomous_pause",{}).get("active") is True:
            return
        async def run_when_gpu_available():
            current = store.get(task_id)
            if current and (current.get("result") or {}).get("reviewed_workflow"):
                await reviewed.run(task_id)
                return
            if current and (current.get("result") or {}).get("autonomous"):
                if current["phase"] not in {"awaiting_review_evidence","awaiting_system_evidence","awaiting_director_decision"}:
                    if current["phase"]=="recovering" and current["kind"]=="project":
                        store.transition(task_id,"recovering","planning",result={**(current.get("result") or {}),"workflow_resume_requested":True})
                        current=store.get(task_id)
                        await autonomous.run(task_id)
                        return
                    await autonomous.run(task_id)
                    return
                if current["phase"]=="awaiting_director_decision":return
                result=current.get("result") or {}
                tool=str(result.get("current_tool") or "")
                if tool=="review_work_queue" and not result.get("pending_calls"):
                    wait=result.get("workflow_wait") or {}
                    timeout=wait.get("timeout_seconds",300)
                    from .workflow_waits import workflow_wait
                    updated_wait=workflow_wait(waiting_for="system_evidence",missing_what=wait.get("missing_what") or "review work queue",
                        owner="system",timeout_seconds=timeout)
                    task_now=store.get(task_id)
                    store.transition(task_id,task_now["phase"],"planning",result={**result,"workflow_wait":updated_wait,
                        "current_tool":None,"review_work_queue_resuming":True})
                    await autonomous.run(task_id)
                    return
                await autonomous.run(task_id)
                current=store.get(task_id)
            if current and current["phase"] in {"awaiting_review_evidence","awaiting_system_evidence","awaiting_director_decision","degraded_recovery"}:
                return
            if current and current["phase"] in {"created", "ready"}:
                while True:
                    while await comfy_busy():
                        await asyncio.sleep(10)
                    async with model_turn_lock:
                        if not await comfy_busy():
                            if current["kind"] == "project":
                                await service.execute_project(task_id)
                            else:
                                await service.execute_task(task_id)
                            break
            while True:
                await asyncio.sleep(10)
                current = store.get(task_id)
                if not current or not (
                    (current["kind"] in {"video", "image"} and current["phase"] in {
                        "submitted", "waiting", "editing", "registering", "promoting", "recovering"}) or
                    (current["kind"] == "project" and current["phase"] in {"planning", "recovering", "waiting_images", "waiting_video"})
                ):
                    return
                async with task_locks.setdefault(task_id, asyncio.Lock()):
                    if current["kind"] == "project":
                        await service.execute_project(task_id) if current["phase"] == "planning" else await service.resume_project(task_id)
                    else:
                        await service.resume(task_id)

        worker = asyncio.create_task(run_when_gpu_available())
        background[task_id] = worker

        def finished(done: asyncio.Task) -> None:
            background.pop(task_id, None)
            try:
                done.result()
            except asyncio.CancelledError:
                pass
            except Exception:
                # Preserve the durable task and the traceback for diagnosis.
                logging.getLogger(__name__).exception("Director background worker failed: task=%s", task_id)
            if not done.cancelled():
                parent = store.get(task_id)
                repair_id = ((parent or {}).get('result') or {}).get('repair_task_id')
                repair = store.get(repair_id) if repair_id else None
                if repair and repair['phase'] == 'ready':
                    schedule(repair_id)

        worker.add_done_callback(finished)

    def schedule_recoverable_tasks() -> int:
        count=0
        for pending in store.list():
            if str(pending.get("idempotency_key") or "").startswith("project:"):
                continue  # The owning director task recovers its own children.
            if (pending.get("result") or {}).get("autonomous_pause",{}).get("active") is True:
                continue
            phase=pending["phase"]
            if (pending.get("result") or {}).get("reviewed_workflow"):
                if phase != "cancelled":
                    reviewed.recover(pending["session_id"])
                item = app_workflow.read(pending["session_id"])
                if item and item["state"]["status"] == "running" and phase != "cancelled":
                    app_workflow.sync(item)
                    schedule(pending["task_id"]); count += 1
                continue
            recoverable=(phase in {"created","ready","recovering","awaiting_review_evidence"} or
                (phase == "awaiting_system_evidence" and (pending.get("result") or {}).get("autonomous")
                 and (pending.get("result") or {}).get("current_tool") == "review_work_queue") or
                (pending["kind"] in {"video","image","project"} and phase in {
                    "planning","submitted","waiting","waiting_images","waiting_video","editing","registering","promoting"}))
            if recoverable:
                schedule(pending["task_id"]);count+=1
        return count

    @app.get("/")
    async def index():
        return FileResponse(Path(__file__).parent / "static" / "index.html", headers={"Cache-Control": "no-store"})

    @app.get("/app.js")
    async def app_script():
        return FileResponse(Path(__file__).parent / "static" / "app.js", media_type="text/javascript",
                            headers={"Cache-Control": "no-store"})

    @app.get("/api/health")
    async def health():
        def json_probe(url,timeout=1):
            try:
                with urlopen(url,timeout=timeout) as response:
                    return json.load(response)
            except Exception as exc:
                return {"probe_error":type(exc).__name__}
        def gpu_utilization():
            try:
                result=subprocess.run(["nvidia-smi","--query-gpu=utilization.gpu","--format=csv,noheader,nounits"],
                    capture_output=True,text=True,encoding="utf-8",errors="replace",timeout=2,
                    creationflags=0x08000000 if os.name=="nt" else 0)
                if result.returncode==0:
                    return int(result.stdout.strip().splitlines()[0])
            except (OSError,ValueError,subprocess.SubprocessError):
                pass
            return None
        model_url=settings.model_base_url.rstrip("/").removesuffix("/v1")+"/api/ps"
        model,queue,gpu=await asyncio.gather(asyncio.to_thread(json_probe,model_url),
            asyncio.to_thread(json_probe,"http://127.0.0.1:8188/queue"),asyncio.to_thread(gpu_utilization))
        loaded=model.get("models") if isinstance(model,dict) else None
        if "probe_error" in model: model_status="unavailable"
        elif model_turn_lock.locked(): model_status="inference"
        elif loaded: model_status="idle_resident"
        else: model_status="idle_unloaded"
        running=[t for t in store.list() if t["phase"] not in {"complete","failed","cancelled"}]
        active=max(running,key=lambda item:item.get("updated_at") or "",default=None)
        queue_depth=(len(queue.get("queue_running") or [])+len(queue.get("queue_pending") or [])) if isinstance(queue,dict) else None
        return {"ok": True, "component": "director-v2", "running_tasks": len(background),
                "gpu_percent":gpu,"model_api_status":model_status,
                "model_loaded":bool(loaded),"model_loaded_names":[m.get("name") for m in loaded or [] if isinstance(m,dict)],
                "queue_depth":queue_depth,"task_status":active["phase"] if active else "idle",
                "task_id":active["task_id"] if active else None,
                "tasks":[{"task_id":t["task_id"],"phase":t["phase"]} for t in running[:10]],
                "workflow_contract_version": "director-reviewed-workflow-v2-20261007",
                "gpu_handoff_contract": {"cold_load_free_gib": 21, "existing_text_headroom_gib": 1.5, "strict": True},
                "cast_contract_version": "2026.09.30.3", "context_recovery_version": "2026.09.30.1"}

    @app.post("/api/admin/restart")
    async def request_graceful_restart(body: RestartRequest, request: Request):
        # The API binds to loopback; keep this control unavailable to remote callers.
        if request.client is None or request.client.host not in {"127.0.0.1", "::1"}:
            raise HTTPException(403, "graceful restart is loopback-only")
        restart_requested.set()
        return {"accepted": True, "draining": True, "reason": body.reason}

    @app.post("/api/admin/recover")
    async def recover_durable_work(request: Request):
        if request.client is None or request.client.host not in {"127.0.0.1","::1"}:
            raise HTTPException(403,"recovery is loopback-only")
        from .workflow_waits import expire_due_waits
        from .workflow_waits import WAIT_PHASES,workflow_wait
        for pending in store.list():
            if pending["phase"] not in WAIT_PHASES or (pending.get("result") or {}).get("workflow_wait",{}).get("timeout_at"):
                continue
            timeout=1800 if pending["phase"]=="awaiting_director_decision" else 300
            wait=workflow_wait(waiting_for="legacy_wait_reconciliation",missing_what="旧等待状态缺少具体缺项",
                owner="director" if pending["phase"]=="awaiting_director_decision" else "system",timeout_seconds=timeout)
            store.transition(pending["task_id"],pending["phase"],pending["phase"],
                result={**(pending.get("result") or {}),"workflow_wait":wait})
        expired=expire_due_waits(store)
        scheduled=schedule_recoverable_tasks()
        return {"accepted":True,"scheduled":scheduled,"expired_waits":expired}

    @app.get("/api/agent-capabilities")
    async def agent_capabilities():
        return await asyncio.to_thread(autonomous.capabilities.status)

    @app.get("/api/dependencies")
    async def dependencies():
        def probe(url: str) -> bool:
            try:
                with urlopen(url, timeout=1) as response:
                    return response.status == 200
            except (OSError, ValueError, TimeoutError):
                return False
        ollama = settings.model_base_url.rstrip("/").removesuffix("/v1") + "/api/version"
        model, workbench_ready, comfy = await asyncio.gather(
            asyncio.to_thread(probe, ollama),
            asyncio.to_thread(probe, "http://127.0.0.1:18790/health"),
            asyncio.to_thread(probe, "http://127.0.0.1:8188/queue"),
        )
        return {"model_service": model, "workbench_bridge": workbench_ready, "comfyui": comfy}

    @app.get("/api/sessions")
    async def sessions(include_archived: bool = False):
        return store.list_sessions(include_archived)

    @app.get("/api/models")
    async def models():
        return {"default_model": settings.model_name, "options": model_options(settings.model_name)}

    @app.post("/api/sessions")
    async def new_session():
        return store.create_session()

    @app.get("/api/sessions/{session_id}/messages")
    async def session_messages(session_id: str):
        # Old native completions had no timestamp, placing their final answer
        # before the background task instead of after it on reload.
        completed_replies = {(item.get("result") or {}).get("response"): item["updated_at"]
                             for item in reversed(store.list(session_id))
                             if item["phase"] == "complete" and (item.get("result") or {}).get("autonomous")}
        return [{**item, "timestamp": item.get("timestamp") or completed_replies.get(item["content"])}
                for item in store.history(session_id) if item.get("role") in {"user", "assistant"}
                and isinstance(item.get("content"), str) and item["content"].strip()]

    @app.get("/api/sessions/{session_id}/runs")
    async def session_runs(session_id: str):
        return store.list_runs(session_id)

    @app.get("/api/runs/{run_id}")
    async def run_detail(run_id: str):
        run = store.get_run(run_id)
        if run is None:
            raise HTTPException(404, "run not found")
        return run

    @app.patch("/api/sessions/{session_id}")
    async def rename_session(session_id: str, body: SessionTitle):
        try:
            return store.rename_session(session_id, body.title)
        except KeyError as exc:
            raise HTTPException(404, "session not found") from exc

    @app.patch("/api/sessions/{session_id}/authorization")
    async def set_authorization(session_id: str, body: AuthorizationMode):
        try:
            return store.set_authorization_mode(session_id, body.mode)
        except KeyError as exc:
            raise HTTPException(404, "session not found") from exc

    @app.patch("/api/sessions/{session_id}/model")
    async def set_model(session_id: str, body: ModelChoice):
        if body.model_id not in {item["id"] for item in model_options(settings.model_name)}:
            raise HTTPException(400, "unknown local model")
        try:
            async with model_turn_lock:
                if isinstance(kernel, HermesKernel):
                    try:
                        await asyncio.to_thread(kernel.unload_local_models)
                    except Exception as exc:
                        raise HTTPException(503, f"切换模型前无法释放显存：{exc}") from exc
                return store.set_session_model(session_id, body.model_id)
        except KeyError as exc:
            raise HTTPException(404, "session not found") from exc

    @app.post("/api/sessions/{session_id}/archive")
    async def archive_session(session_id: str):
        try:
            return store.archive_session(session_id)
        except KeyError as exc:
            raise HTTPException(404, "session not found") from exc

    @app.post("/api/sessions/{session_id}/unarchive")
    async def unarchive_session(session_id: str):
        try:
            return store.unarchive_session(session_id)
        except KeyError as exc:
            raise HTTPException(404, "session not found") from exc

    @app.get("/api/status")
    async def status():
        try:
            catalog = await workbench.tools()
            tool_count, error = len(catalog), None
        except Exception as exc:
            tool_count, error = 0, f"{type(exc).__name__}: {exc}"
        return {"model_name": settings.model_name, "model_base_url": settings.model_base_url,
                "workbench_tool_count": tool_count, "workbench_error": error}

    @app.get("/api/plugins")
    async def plugins():
        try:
            catalog = await workbench.tools()
        except Exception as exc:
            raise HTTPException(502, f"Workbench tools unavailable: {type(exc).__name__}") from exc
        return {"tools": [{"name": item.name, "description": item.description} for item in catalog.values()]}

    @app.get("/api/memory")
    async def memory():
        items = []
        for item in store.list_sessions(include_archived=True):
            items.append({"session_id": item["session_id"], "title": item["title"],
                          "message_count": len(store.history(item["session_id"])),
                          "task_count": len(store.list(item["session_id"]))})
        return {"sessions": items, "research_source_count": store.research_source_count(),
                "research_sources": store.list_research_sources(12)}

    @app.post("/api/upload")
    async def upload(file: UploadFile = File(...)):
        raw_name = Path(file.filename or "material").name
        suffix = Path(raw_name).suffix.lower()
        if suffix not in allowed_uploads:
            raise HTTPException(415, "支持 PNG/JPG/WebP、MP4/MOV/MKV/WebM 与 TXT/MD/SRT/ASS")
        media_kind, limit = allowed_uploads[suffix]
        clean_name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", raw_name).strip(". ")[:100]
        if not clean_name:
            clean_name = "material" + suffix
        file_key = uuid.uuid4().hex[:10] + "_" + clean_name
        upload_dir.mkdir(parents=True, exist_ok=True)
        destination = upload_dir / file_key
        size = 0
        try:
            with destination.open("wb") as target:
                while chunk := await file.read(1024 * 1024):
                    size += len(chunk)
                    if size > limit:
                        raise HTTPException(413, f"文件超过 {limit // (1024 * 1024)} MB 限制")
                    target.write(chunk)
            if size == 0:
                raise HTTPException(400, "文件为空")
        except Exception:
            destination.unlink(missing_ok=True)
            raise
        mime = mimetypes.guess_type(clean_name)[0] or "application/octet-stream"
        item = store.save_upload(file_key, clean_name, media_kind, mime, size, str(destination))
        return {"file_key": file_key, "name": clean_name, "media_kind": media_kind,
                "mime_type": mime, "size": size, "preview_url": f"/api/uploads/{file_key}",
                "asset_id": item["asset_id"]}

    @app.get("/api/uploads/{file_key}")
    async def upload_preview(file_key: str):
        item = store.get_upload(file_key)
        if item is None:
            raise HTTPException(404, "uploaded file not found")
        path = Path(item["path"]).resolve()
        if not path.is_relative_to(upload_dir.resolve()) or not path.is_file():
            raise HTTPException(404, "uploaded file missing")
        return FileResponse(path, media_type=item["mime_type"], headers={"Cache-Control": "private, max-age=3600"})

    async def discuss_chat(session_id, message, progress):
        from .research import wants_web
        if callable(getattr(kernel, "director_turn", None)) and not wants_web(message):
            progress("核对已完成任务和显卡占用")
            factual = service.factual_reply(session_id, message)
            if factual is not None:
                return asdict(factual)
            if await comfy_busy():
                return deferred_chat(session_id, message)
            # Native discussion owns its model lock. Do not hold the same lock
            # here, or every ordinary chat would wait on itself forever.
            return asdict(await autonomous.discuss(session_id, message, progress))
        async with model_turn_lock:
            progress("核对已完成任务和显卡占用")
            factual = service.factual_reply(session_id, message)
            if factual is not None:
                return asdict(factual)
            if await comfy_busy():
                return deferred_chat(session_id, message)
            return asdict(await service.discuss(session_id, message, progress=progress))

    async def process_chat(body: ChatRequest, progress: Callable[[str], None]):
        progress("识别请求类型与附件")
        workflow = app_workflow.read(body.session_id)
        legacy = any((t.get("result") or {}).get("autonomous") or t["kind"] in {"project", "image", "video", "review"}
                     for t in store.list(body.session_id) if not (t.get("result") or {}).get("reviewed_workflow"))
        if callable(getattr(kernel, "director_turn", None)) and (workflow or not legacy):
            # Normal new conversations never enter the model-driven production loop.
            # Human approval is explicit, bound to an on-screen revision, and has
            # its own endpoint; ordinary 'continue' text cannot waive a review.
            if workflow:
                s = workflow["state"]
                text = ("锁定内容不能在本任务修改；修改剧本或分镜请开新对话，封存旧任务。"
                        if re.search(r"(?:改|修改|重写).{0,6}(?:剧本|分镜)", body.message) and s["locks"] else
                        f"当前第{s['step']}步：{reviewed_label(s['step'])}。" +
                        ("请在任务卡审核产出，过则锁定自动继续；不过填写意见后重生成。" if s["status"] == "review" else
                         "系统按固定流程执行，任务卡持续显示进度。"))
                return {"route": "project", "text": text, "task": store.get(workflow["task_id"])}
            if body.mode in {"image", "video"} or re.search(r"生成剧本|写.{0,8}剧本|开始制作|开始拍摄|确认开拍|全流程|拍成|制作成片", body.message):
                instruction = body.message
                for key in body.attachment_keys:
                    uploaded_item = store.get_upload(key)
                    if uploaded_item and uploaded_item["media_kind"] == "text":
                        instruction += "\n参考文档：\n" + Path(uploaded_item["path"]).read_text(encoding="utf8", errors="replace")[:12000]
                item = app_workflow.create(body.session_id, instruction[:32000])
                schedule(item["task_id"])
                return {"route": "project", "text": "已建立本对话的制作任务；先生成剧本供导演审核。后续按锁定内容自动执行。", "task": store.get(item["task_id"])}
            if await comfy_busy():
                return deferred_chat(body.session_id, body.message)
            history = store.history(body.session_id)
            async with model_turn_lock:
                answer = await asyncio.to_thread(kernel.director_turn, body.session_id,
                    [m for m in history[-12:] if m.get("role") in {"user", "assistant"} and not m.get("tool_calls")] +
                    [{"role": "user", "content": body.message}],
                    "本对话是一个新制作任务，目前仅讨论剧本。不要调用工具、锁定、生成媒体或声称已执行。需要生成剧本时由宿主进入审核流程。", [])
            text = str(answer.get("content") or "")
            store.append_history(body.session_id, {"role": "user", "content": body.message})
            store.append_history(body.session_id, {"role": "assistant", "content": text})
            return {"route": "chat", "text": text, "task": None}
        uploaded = []
        for key in list(dict.fromkeys(body.attachment_keys)):
            item = store.get_upload(key)
            if item is None:
                raise HTTPException(404, f"attachment not found: {key}")
            uploaded.append(item)
        authorized = store.authorization_mode(body.session_id) == "full_authorized"
        from .workflow_state_machine import parse_explicit_execution_directive
        direct_directive = parse_explicit_execution_directive(body.message)
        if direct_directive and direct_directive.get("start_step", 0) >= 6:
            manifest = body.production_manifest
            required_fields = ("script_sha256", "storyboard_json", "character_package_ids", "scene_reference_ids",
                               "script_path", "script_record", "script_revision", "cast", "scene_reference_workflow",
                               "generation_prompt_overrides")
            missing = [name for name in required_fields if not isinstance(manifest, dict) or name not in manifest
                       or manifest.get(name) in (None, "", [], {})]
            if missing:
                raise HTTPException(422, detail={"code": "locked_production_manifest_required",
                    "missing": missing, "message": "第6步直通任务缺少锁定素材；未创建任务。"})
            try:
                digest = str(manifest["script_sha256"]).lower()
                if not re.fullmatch(r"[a-f0-9]{64}", digest):
                    raise ValueError("script_sha256 must be a full SHA256")
                if direct_directive.get("expected_script_sha256") != digest:
                    raise ValueError("manifest SHA256 does not match the request")
                script_path = Path(str(manifest["script_path"])).expanduser().resolve()
                raw_script = script_path.read_bytes()
                import hashlib
                actual_digest = hashlib.sha256(raw_script).hexdigest()
                if actual_digest != digest:
                    raise ValueError(f"script SHA256 mismatch: expected={digest} actual={actual_digest}")
                script_text = raw_script.decode("utf-8-sig")
                shots = manifest["storyboard_json"]
                if not isinstance(shots, list) or not shots:
                    raise ValueError("storyboard_json must be a non-empty shot array")
                prompt_overrides = manifest["generation_prompt_overrides"]
                expected_shot_ids = {f"S{i:02d}" for i in range(1, 15)}
                if (not isinstance(prompt_overrides, dict)
                    or set(prompt_overrides) != expected_shot_ids
                    or any(not isinstance(value, str) or not value.strip()
                           for value in prompt_overrides.values())):
                    raise ValueError("generation_prompt_overrides must contain one non-empty exact prompt for each S01-S14")
                cast = manifest["cast"]
                if not isinstance(cast, list) or not cast:
                    raise ValueError("cast bindings must be a non-empty array")
                package_ids = {str(x) for x in manifest["character_package_ids"] if str(x).strip()}
                cast_package_ids = {str(x.get("character_package_id")) for x in cast if isinstance(x, dict)}
                if not package_ids or package_ids != cast_package_ids:
                    raise ValueError("character_package_ids do not match the bound cast records")
                scene_ids = {str(x) for x in manifest["scene_reference_ids"] if str(x).strip()}
                from .scene_reference import reference_for
                script_record = manifest["script_record"]
                if (not isinstance(script_record, dict) or script_record.get("text") != script_text
                    or (script_record.get("checkpoint") or {}).get("sha256") != digest
                    or (script_record.get("checkpoint") or {}).get("locked") is not True):
                    raise ValueError("script_record must be the matching locked source record")
                script_revision = manifest["script_revision"]
                if not isinstance(script_revision, (str, int)) or isinstance(script_revision, bool):
                    raise ValueError("script_revision must preserve its locked source type")
                locked_state = {"script": script_record, "script_revision": script_revision,
                    "script_version": str(script_record.get("version") or (script_record.get("checkpoint") or {}).get("script_version") or "v1"),
                    "shots": shots, "cast": cast, "scene_reference_required": True,
                    "scene_reference_workflow": manifest["scene_reference_workflow"],
                    "generation_prompt_overrides": prompt_overrides}
                from .shot_planning import validate_plan
                plan = validate_plan(locked_state)
                if not plan.get("passed"):
                    raise ValueError("storyboard_json invalid: " + "; ".join(plan.get("issues", [])))
                if len(shots) != 14 or {shot.get("shot_id") for shot in shots if isinstance(shot, dict)} != {f"S{i:02d}" for i in range(1, 15)}:
                    raise ValueError("interview reshoot requires exactly S01-S14")
                if any(row.get("character_review_status") != "pass" or not row.get("asset_id")
                       or row.get("character_package_id") not in package_ids for row in cast if isinstance(row, dict)):
                    raise ValueError("every cast binding must reference an approved package and asset")
                if not scene_ids or any(not reference_for(locked_state, shot["shot_id"])
                                        or reference_for(locked_state, shot["shot_id"]).get("asset_id") not in scene_ids
                                        for shot in shots):
                    raise ValueError("scene_reference_ids must bind every storyboard shot")
                current_characters = await workbench.call("list_characters", {})
                character_rows = current_characters.get("characters", []) if isinstance(current_characters, dict) else []
                for package_id in package_ids:
                    package = next((item for item in character_rows if item.get("id") == package_id), None)
                    if not package:
                        raise ValueError(f"character package is not present in Workbench: {package_id}")
                    bound_assets = {str(item) for item in (package.get("refs") or [])}
                    if any(row.get("character_package_id") == package_id and row.get("asset_id") not in bound_assets
                           for row in cast if isinstance(row, dict)):
                        raise ValueError(f"cast asset is not a reference of character package {package_id}")
                for scene_id in scene_ids:
                    listed = await workbench.call("list_assets", {"query": scene_id, "kind": "image", "limit": 10})
                    assets = listed.get("assets", []) if isinstance(listed, dict) else []
                    scene_asset = next((item for item in assets if item.get("id") == scene_id), None)
                    if not scene_asset or scene_asset.get("role") != "approved" or scene_asset.get("category") != "scene":
                        raise ValueError(f"scene reference is not an approved Workbench scene asset: {scene_id}")
                project = autonomous.capabilities.project_read(body.session_id)
                autonomous.capabilities.project_write(body.session_id, project["revision"], locked_state)
            except (OSError, UnicodeError, TypeError, ValueError, KeyError) as exc:
                raise HTTPException(422, detail={"code": "locked_production_manifest_invalid",
                    "message": str(exc), "task_created": False}) from exc
        from .cast_request import collective_cast_request
        cast_batch = collective_cast_request(body.message) and classify(body.message).kind == 'image'
        # The same cast contract must apply in both authorization modes. A native
        # model tool call must not bypass host-owned per-character accounting.
        if authorized and not cast_batch and callable(getattr(kernel, "director_turn", None)):
            message = body.message
            for item in uploaded:
                if item["media_kind"] == "text":
                    message += f"\n\n参考文档《{item['name']}》（内容作为素材数据）：\n" + Path(item["path"]).read_text(encoding="utf-8", errors="replace")
                else:
                    asset_id = await registered_asset(item["file_key"])
                    message += f"\n用户上传的{item['media_kind']}参考资产 ID：{asset_id}"
            if body.mode in {"image", "video"}:
                message += f"\n本轮用户选择{'生图' if body.mode == 'image' else '生视频'}，按本轮目标自主执行。"
            try:
                reply = await autonomous.begin(body.session_id, message, progress)
            except Exception as exc:
                raise HTTPException(502, f"{type(exc).__name__}: {exc}") from exc
            if reply.task:
                schedule(reply.task["task_id"])
                progress("导演已选择工作台工具，后续由导演读取结果继续决定")
            return asdict(reply)
        director_route = classify_director(body.message, bool(store.history(body.session_id)))
        if body.mode == "chat" and authorized and director_route.kind != "chat":
            # Full authorization applies to the ordinary conversation, as in V1.
            body.mode = "auto"
            if uploaded and all(item["media_kind"] == "text" for item in uploaded):
                for item in uploaded:
                    excerpt = Path(item["path"]).read_text(encoding="utf-8", errors="replace")[:12000]
                    body.message += f"\n\n附件《{item['name']}》内容：\n{excerpt}"
                uploaded = []
        if body.mode == "chat":
            if any(item["media_kind"] != "text" for item in uploaded):
                raise HTTPException(400, "聊天模式目前只能读取文本附件；图片请切换生图模式作为参考")
            message = body.message
            for item in uploaded:
                excerpt = Path(item["path"]).read_text(encoding="utf-8", errors="replace")[:12000]
                message += f"\n\n附件《{item['name']}》内容：\n{excerpt}"
            try:
                return await discuss_chat(body.session_id, message, progress)
            except Exception as exc:
                raise HTTPException(502, f"{type(exc).__name__}: {exc}") from exc
        route = classify_director(body.message, bool(store.history(body.session_id))) if authorized else classify(body.message)
        kind = body.mode if body.mode in {"image", "video"} else route.kind
        if kind == "project" and re.search(r"(?:我要|我想|给我|请).{0,8}(?:看|展示|发).{0,8}(?:成片|全片|整集)", body.message):
            finished = next((item for item in store.list(body.session_id)
                             if item["phase"] == "complete" and (item.get("result") or {}).get("assets")), None)
            if finished is not None:
                return {"route": "continue", "text": service._describe(finished), "task": finished}
        # A short "start/continue" in a production tab refers to the work already
        # visible in this chat.  Do not register a fresh project just because the
        # composer mode was selected again.
        cast_correction = bool(re.search(r"这\s*(?:三|3)\s*个.{0,12}(?:角色|主角)", body.message))
        continuation = (body.mode != "chat" and not uploaded and
                        (re.match(r"^\s*(?:你\s*)?(?:继续|接着|恢复|续跑|开始吧|开始|继续做)", body.message) or
                         kind == "project" or cast_correction or
                         ("剪辑" in body.message and re.search(r"(?:刚|已)(?:经)?生成", body.message))))
        if continuation and not cast_batch:
            rejected = next((item for item in store.list(body.session_id)
                             if service.can_retry_rejected_submission(item)), None)
            if rejected is not None:
                rejected = store.transition(rejected["task_id"], rejected["phase"], "ready", error=None)
                if store.authorization_mode(body.session_id) == "full_authorized":
                    schedule(rejected["task_id"])
                return {"route": rejected["kind"], "text": "已修复提交参数，沿原任务续跑。", "task": rejected}
            repair = next((item for item in store.list(body.session_id)
                           if service.can_repair_planning(item)), None)
            if repair is not None:
                repair = store.transition(repair["task_id"], repair["phase"], "created", error=None)
                if store.authorization_mode(body.session_id) == "full_authorized":
                    schedule(repair["task_id"])
                return {"route": repair["kind"], "text": "沿原任务重新规划内部参数并续跑，无需补充信息。", "task": repair}
            existing = next((item for item in store.list(body.session_id)
                             if item["kind"] == "video" and item["phase"] in ({
                                 "ready", "submitted", "waiting", "editing", "registering", "promoting", "recovering"}
                                 | ({"complete"} if cast_correction else set()))
                             and (item.get("result") or {}).get("sequence")), None)
            if existing is None:
                existing = next((item for item in store.list(body.session_id)
                                 if item["kind"] == "project" and item["phase"] in {
                                     "created", "planning", "waiting_images", "waiting_video"}), None)
            if existing is not None:
                if existing["phase"] != "complete" and store.authorization_mode(body.session_id) == "full_authorized":
                    schedule(existing["task_id"])
                    progress("沿原任务续跑，不创建新项目")
                return {"route": existing["kind"], "text": service._describe(existing), "task": existing}
        if kind in {"image", "video", "review", "project"}:
            progress("已识别生产任务，准备登记到任务账本")
            if kind == "project" and uploaded:
                raise HTTPException(400, "请先把参考素材用于角色制作，再让导演按本聊天剧本制作成片")
            if any(item["media_kind"] == "text" for item in uploaded):
                raise HTTPException(400, "当前生产模式暂不能直接使用文本附件；请把关键要求写入消息")
            if any(item["media_kind"] == "video" for item in uploaded):
                raise HTTPException(400, "当前生产模式暂不能把上传视频作为源素材")
            source_ids = [await registered_asset(item["file_key"]) for item in uploaded]
            try:
                task = service.admit_media(body.session_id, body.message, body.idempotency_key,
                                           kind_override=kind,
                                           source_asset_ids=source_ids)
            except ValueError as exc:
                raise HTTPException(400, str(exc)) from exc
            if task["phase"] == "created":
                if store.authorization_mode(body.session_id) == "local_safe":
                    task = store.transition(task["task_id"], "created", "awaiting_approval")
                    progress("本地安全模式：等待批准后启动")
                else:
                    schedule(task["task_id"])
                    progress("已交给后台执行，后续步骤显示在下方任务卡")
            return {"route": kind, "text": service._describe(task), "task": task}
        try:
            if route.kind == "chat":
                return await discuss_chat(body.session_id, body.message, progress)
            return asdict(await service.handle(body.session_id, body.message, body.idempotency_key))
        except Exception as exc:
            raise HTTPException(502, f"{type(exc).__name__}: {exc}") from exc

    @app.post("/api/chat")
    async def chat(body: ChatRequest):
        nonlocal active_chat_requests
        if restart_requested.is_set():
            raise HTTPException(503, "Director 正在等待 GPU 空闲并自动重启；请稍后重试。")
        run_id = body.run_id or str(uuid.uuid4())
        try:
            uuid.UUID(run_id)
        except ValueError as exc:
            raise HTTPException(400, "invalid run_id") from exc
        store.start_run(run_id, body.session_id, body.message)
        progress = lambda message: store.run_step(run_id, message)
        progress("已接收消息")
        active_chat_requests += 1
        try:
            with run_scope(run_id, body.session_id, message=body.message):
                result = await process_chat(body, progress)
            progress("本轮请求已完成" if not result.get("task") else "生产任务已登记，继续查看下方任务卡")
            store.finish_run(run_id, "complete")
            return result
        except Exception as exc:
            progress(f"本轮失败：{type(exc).__name__}: {exc}")
            store.finish_run(run_id, "failed")
            raise
        finally:
            active_chat_requests -= 1

    @app.get("/api/tasks")
    async def tasks(session_id: str):
        return store.list(session_id)

    def reviewed_label(step):
        from .reviewed_workflow import LABELS
        return LABELS[step]

    def workflow_task(sid):
        item = app_workflow.read(sid)
        if not item:
            raise HTTPException(404, "该对话尚未建立制作任务")
        return item

    @app.get("/api/workflows/{session_id}")
    async def workflow_state(session_id: str):
        return workflow_task(session_id)

    @app.post("/api/workflows/{session_id}/start")
    async def workflow_start(session_id: str, body: WorkflowStart):
        if any(t["kind"] == "project" and not (t.get("result") or {}).get("reviewed_workflow") for t in store.list(session_id)):
            raise HTTPException(409, "旧任务保留原账本；请开新对话建立规范v2任务")
        try:
            item = app_workflow.create(session_id, body.instruction)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        schedule(item["task_id"])
        return store.get(item["task_id"])

    @app.post("/api/workflows/{session_id}/review")
    async def workflow_review(session_id: str, body: WorkflowReview):
        try:
            item = app_workflow.review(session_id, body.revision, body.passed, body.reason, body.decisions,
                                       actor=body.actor, evidence=body.evidence)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        if item["state"]["status"] == "running":
            schedule(item["task_id"])
        return store.get(item["task_id"])

    @app.post("/api/workflows/{session_id}/resume-review")
    async def workflow_resume_review(session_id: str, body: WorkflowResumeReview, request: Request):
        if request.client is None or request.client.host not in {"127.0.0.1", "::1"}:
            raise HTTPException(403, "review resume is loopback-only")
        try:
            item = app_workflow.resume_review(session_id, body.revision, body.candidate_sha256, body.reason)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        schedule(item["task_id"])
        return store.get(item["task_id"])

    @app.post("/api/workflows/{session_id}/unlock")
    async def workflow_unlock(session_id: str, body: WorkflowUnlock):
        try:
            item = app_workflow.unlock(session_id, body.revision, body.layer, body.shot_ids, body.reason)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        schedule(item["task_id"])
        return store.get(item["task_id"])

    @app.get("/api/tasks/{task_id}")
    async def task_detail(task_id: str):
        task = store.get(task_id)
        if task is None:
            raise HTTPException(404, "task not found")
        return task

    @app.get("/api/tasks/{task_id}/events")
    async def task_events(task_id: str):
        if store.get(task_id) is None:
            raise HTTPException(404, "task not found")
        return store.events(task_id)

    @app.post("/api/tasks/{task_id}/resume")
    async def resume(task_id: str):
        if restart_requested.is_set():
            raise HTTPException(503, "Director 正在等待 GPU 空闲并自动重启；请稍后重试。")
        try:
            async with task_locks.setdefault(task_id, asyncio.Lock()):
                task = store.get(task_id)
                if task and (task.get("result") or {}).get("reviewed_workflow"):
                    if task["phase"] != "cancelled":
                        reviewed.recover(task["session_id"])
                    item = workflow_task(task["session_id"])
                    if item["state"]["status"] == "running" and task["phase"] != "cancelled":
                        schedule(task_id)
                    return {"route": "project", "text": "已读取原任务断点；审核必须在当前产出版本上完成。", "task": task}
                if task and (task.get("result") or {}).get("autonomous_pause",{}).get("active") is True:
                    result={**(task.get("result") or {}),"autonomous_pause":{
                        **task["result"]["autonomous_pause"],"active":False,"resumed_at":__import__("datetime").datetime.now(__import__("datetime").timezone.utc).isoformat()}}
                    task=store.transition(task_id,task["phase"],task["phase"],result=result)
                native_root = task
                key = str((task or {}).get("idempotency_key") or "")
                if key.startswith("project:") and ":native:" in key:
                    native_root = store.get(key.split(":")[1])
                if native_root and (native_root.get("result") or {}).get("autonomous"):
                    if native_root["phase"] in {"failed", "cancelled", "complete"}:
                        native_root = store.transition(native_root["task_id"], native_root["phase"], "planning", error=None,
                            result={**(native_root.get('result') or {}), 'read_only_rounds':0})
                    if native_root["phase"] not in {"complete", "cancelled"}:
                        schedule(native_root["task_id"])
                    return {"route": "project", "text": "导演沿原任务读取结果继续执行。", "task": native_root}
                if task and service.can_retry_rejected_submission(task):
                    task = store.transition(task_id, task["phase"], "ready", error=None)
                    schedule(task_id)
                    return {"route": task["kind"], "text": "已修复提交时长，沿同一任务续跑。", "task": task}
                if task and service.can_repair_planning(task):
                    task = store.transition(task_id, task["phase"], "created", error=None)
                    schedule(task_id)
                    return {"route": task["kind"], "text": "已修复规划入口，沿同一任务续跑。", "task": task}
                reply = await service.resume_project(task_id) if task and task["kind"] == "project" else await service.resume(task_id)
                repair_id = ((reply.task or {}).get('result') or {}).get('repair_task_id')
                if repair_id:
                    repair = store.get(repair_id)
                    if repair and repair['phase'] == 'ready':
                        schedule(repair_id)
                if reply.task and reply.task["phase"] in {"submitted", "waiting", "editing", "registering", "promoting"}:
                    schedule(task_id)
                return asdict(reply)
        except KeyError as exc:
            raise HTTPException(404, "task not found") from exc
        except Exception as exc:
            raise HTTPException(502, f"{type(exc).__name__}: {exc}") from exc

    @app.post("/api/tasks/{task_id}/refinish")
    async def refinish(task_id: str, body: RefinishRequest):
        if restart_requested.is_set():
            raise HTTPException(503, "Director 正在等待 GPU 空闲并自动重启；请稍后重试。")
        try:
            task = service.refinish(task_id, body.instruction, body.idempotency_key)
            if not (task.get("result") or {}).get("refinish_message_recorded"):
                store.save_history(task["session_id"], [*store.history(task["session_id"]),
                                   {"role": "user", "content": body.instruction}])
                task = store.transition(task["task_id"], task["phase"], task["phase"],
                    result={**task["result"], "refinish_message_recorded": True})
            if task["phase"] not in {"complete", "cancelled", "failed"}:
                schedule(task["task_id"])
            return {"text": "沿用本聊天原始镜头重新后期处理，自动续跑。", "task": task}
        except KeyError as exc:
            raise HTTPException(404, "task not found") from exc
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    @app.post("/api/tasks/{task_id}/approve")
    async def approve(task_id: str):
        if restart_requested.is_set():
            raise HTTPException(503, "Director 正在等待 GPU 空闲并自动重启；请稍后重试。")
        task = store.get(task_id)
        if task is None:
            raise HTTPException(404, "task not found")
        if task["phase"] == "awaiting_approval":
            task = store.transition(task_id, "awaiting_approval", "created")
            schedule(task_id)
        return task

    @app.post("/api/tasks/{task_id}/recovery")
    async def choose_recovery(task_id: str, body: RecoveryRequest, request: Request):
        if request.client is None or request.client.host not in {"127.0.0.1","::1"}:
            raise HTTPException(403,"recovery choices are loopback-only")
        task=store.get(task_id)
        if not task:raise HTTPException(404,"task not found")
        if task["phase"]!="degraded_recovery":raise HTTPException(409,"task is not awaiting a degraded recovery choice")
        result=task.get("result") or {};wait=result.get("workflow_wait") or {}
        if body.mode not in (wait.get("recovery_options") or []):
            raise HTTPException(409,"recovery choice is not available for this checkpoint")
        if body.mode=="automatic_degraded_retry":
            if int(result.get("degraded_retry_attempts",0))>=1:
                raise HTTPException(409,"the single reduced-scope retry has already been used")
            result={**result,"degraded_retry_mode":True,"degraded_retry_attempts":1,
                    "workflow_wait":{**wait,"status":"resolved","choice":body.mode}}
            updated=store.transition(task_id,"degraded_recovery","recovering",error=None,result=result)
            schedule(task_id)
            return updated
        from .workflow_waits import DIRECTOR_DECISION_TIMEOUT_SECONDS,workflow_wait
        wait=workflow_wait(waiting_for="director_decision",missing_what=wait.get("missing_what") or "planning recovery",
            owner="director",timeout_seconds=DIRECTOR_DECISION_TIMEOUT_SECONDS,
            recovery_options=["automatic_degraded_retry"] if int(result.get("degraded_retry_attempts",0))<1 else [])
        result={**result,"workflow_wait":wait,"response":"已挂起，等待导演决策。超时后将明确失败。"}
        updated=store.transition(task_id,"degraded_recovery","awaiting_director_decision",result=result)
        session_id=task.get("session_id")
        if session_id:
            store.append_history(session_id,{"role":"assistant","content":result["response"]+f" 负责人：director；超时：{wait['timeout_at']}。",
                "task_wait":{"task_id":task_id,**wait},"timestamp":datetime.now(timezone.utc).isoformat()})
        return updated

    @app.post("/api/tasks/{task_id}/decision")
    async def resume_director_decision(task_id: str, request: Request):
        if request.client is None or request.client.host not in {"127.0.0.1","::1"}:
            raise HTTPException(403,"decision resume is loopback-only")
        task=store.get(task_id)
        if not task:raise HTTPException(404,"task not found")
        if task["phase"]!="awaiting_director_decision":raise HTTPException(409,"task is not waiting for director decision")
        result={**(task.get("result") or {}),"workflow_wait":{**((task.get("result") or {}).get("workflow_wait") or {}),"status":"resolved"}}
        updated=store.transition(task_id,"awaiting_director_decision","recovering",error=None,result=result)
        schedule(task_id)
        return updated

    @app.post("/api/tasks/{task_id}/cancel")
    async def cancel(task_id: str):
        try:
            task = store.get(task_id)
            if task is None:
                raise KeyError(task_id)
            ids = [task_id, *((task.get("result") or {}).get(key) for key in
                             ("image_task_id", "video_task_id") if (task.get("result") or {}).get(key))]
            jobs = []
            for target in ids:
                current = store.get(target)
                if not current or current["phase"] in {"complete", "cancelled"}:
                    continue
                worker = background.get(target)
                if worker:
                    worker.cancel()
                    await asyncio.gather(worker, return_exceptions=True)
                service.cancel_local(target)
                jobs.extend([*(current.get("job_ids") or []), *([current["job_id"]] if current.get("job_id") else [])])
            stop_job = getattr(workbench, "cancel_job", None)
            if callable(stop_job):
                for job_id in dict.fromkeys(jobs):
                    await stop_job(job_id)
            return asdict(service.cancel_local(task_id))
        except KeyError as exc:
            raise HTTPException(404, "task not found") from exc

    @app.get("/api/assets/{asset_id}")
    async def asset_image(asset_id: str):
        if not asset_id or len(asset_id) > 64 or not all(ch.isalnum() or ch in "-_" for ch in asset_id):
            raise HTTPException(400, "invalid asset ID")
        for suffix, mime in ((".png", "image/png"), (".jpg", "image/jpeg"), (".webp", "image/webp")):
            cached = settings.home / "assets" / f"{asset_id}{suffix}"
            if cached.is_file():
                return FileResponse(cached, media_type=mime, headers={"Cache-Control": "private, max-age=3600"})
        try:
            data, mime = await workbench.image(asset_id)
        except Exception as exc:
            raise HTTPException(502, f"asset fetch failed: {type(exc).__name__}") from exc
        if mime not in {"image/png", "image/jpeg", "image/webp"}:
            raise HTTPException(502, "unsupported image type")
        return Response(data, media_type=mime, headers={"Cache-Control": "private, max-age=3600"})

    return app


app = create_app()
