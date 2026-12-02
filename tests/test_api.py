import time

from fastapi.testclient import TestClient

from director_v2.api import create_app
from director_v2.config import Settings
from director_v2.task_store import TaskStore
from director_v2.workbench import ToolSpec


class Model:
    def __init__(self):
        self.unload_calls = 0

    def complete(self, *_args, **_kwargs):
        return "Let's discuss."

    def plan(self, *_args, **_kwargs):
        return {"prompt": "three consistent characters"}

    def close(self):
        pass

    def unload_local_models(self):
        self.unload_calls += 1


class Workbench:
    def __init__(self):
        self.submissions = 0
        self.image_reads = 0

    async def tools(self):
        return {"generate_character_sheet": ToolSpec("generate_character_sheet", "character card", {
            "type": "object", "properties": {
                "prompt": {"type": "string"},
                "client_operation_id": {"type": "string"},
                "reference_asset_ids": {"type": "array", "items": {"type": "string"}},
                "resolution": {"type": "string", "enum": ["720p", "1080p"]},
                "wait_minutes": {"type": "integer"},
            },
            "required": ["prompt"], "additionalProperties": False,
        }), "submit_video": ToolSpec("submit_video", "video", {
            "type": "object", "properties": {"prompt": {"type": "string"}},
            "required": ["prompt"], "additionalProperties": False,
        })}

    async def call(self, name, arguments):
        self.submissions += 1
        return {"submitted": {"ok": True, "prompt_id": "prompt-1"},
                "result": {"status": "done", "assets": [{"id": "asset-1", "url": "/assets/asset-1.png"}]}}

    async def image(self, asset_id):
        self.image_reads += 1
        assert asset_id == "asset-1"
        return b"\x89PNG\r\n\x1a\nmock", "image/png"


def test_web_task_reports_real_asset_and_serves_preview(tmp_path):
    settings = Settings(tmp_path, "http://127.0.0.1:1/v1", "fake", "x", "http://127.0.0.1:1/mcp", None)
    store = TaskStore(tmp_path / "tasks.db")
    wb = Workbench()
    app = create_app(settings, store, Model(), wb)
    with TestClient(app,client=("127.0.0.1",12345)) as client:
        page = client.get("/")
        assert page.status_code == 200
        assert all(f'data-mode="{mode}"' in page.text for mode in ("chat", "image", "video"))
        created_session = client.post("/api/sessions").json()
        assert created_session["title"] == "新任务"
        renamed = client.patch(f"/api/sessions/{created_session['session_id']}", json={"title": "镜头讨论"}).json()
        assert renamed["title"] == "镜头讨论"
        assert any(item["session_id"] == created_session["session_id"] for item in client.get("/api/sessions").json())
        first = client.post("/api/chat", json={"session_id": "s", "message": "请生成一张角色卡"}).json()
        task_id = first["task"]["task_id"]
        assert first['task']['phase']=='awaiting_approval'
        client.post(f'/api/tasks/{task_id}/approve')
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            task = client.get(f"/api/tasks/{task_id}").json()
            if task["phase"] == "complete":
                break
            time.sleep(.05)
        assert task["phase"] == "complete"
        assert task["job_id"] == "prompt-1"
        assert task["result"]["result"]["assets"][0]["id"] == "asset-1"
        second = client.post("/api/chat", json={"session_id": "s", "message": "请生成一张角色卡"}).json()
        assert second["task"]["task_id"] == task_id
        assert wb.submissions == 1
        image = client.get("/api/assets/asset-1")
        assert image.status_code == 200
        assert image.headers["content-type"] == "image/png"
        assert wb.image_reads == 1


def test_graceful_restart_control_is_local_and_uses_existing_drain_watcher(tmp_path):
    settings = Settings(tmp_path, "http://127.0.0.1:1/v1", "fake", "x", "http://127.0.0.1:1/mcp", None)
    app = create_app(settings, TaskStore(tmp_path / "tasks.db"), Model(), Workbench())
    client = TestClient(app, client=("127.0.0.1", 12345))
    response = client.post("/api/admin/restart", json={"reason": "reload workflow repair"})
    assert response.status_code == 200
    assert response.json()["accepted"] is True
    assert response.json()["draining"] is True
    assert app.state.restart_requested.is_set()


def test_graceful_restart_control_rejects_non_loopback(tmp_path):
    settings = Settings(tmp_path, "http://127.0.0.1:1/v1", "fake", "x", "http://127.0.0.1:1/mcp", None)
    app = create_app(settings, TaskStore(tmp_path / "tasks.db"), Model(), Workbench())
    client = TestClient(app, client=("192.0.2.10", 12345))
    response = client.post("/api/admin/restart", json={"reason": "reload workflow repair"})
    assert response.status_code == 403


def test_recovery_endpoint_is_loopback_and_health_has_three_way_status(tmp_path,monkeypatch):
    from datetime import datetime, timedelta, timezone
    settings=Settings(tmp_path,"http://127.0.0.1:1/v1","fake","x","http://127.0.0.1:1/mcp",None)
    store=TaskStore(tmp_path/"tasks.db")
    task=store.create("paused-session","project","paused project")
    store.transition(task["task_id"],"created","recovering",result={"autonomous":True})
    app=create_app(settings,store,Model(),Workbench())
    with TestClient(app,client=("127.0.0.1",12345)) as client:
        health=client.get("/api/health").json()
        assert {"gpu_percent","model_api_status","queue_depth","task_status"}<=set(health)
        recovery=client.post("/api/admin/recover",json={})
        assert recovery.status_code==200
        remote=TestClient(app,client=("192.0.2.4",1234)).post("/api/admin/recover",json={})
        assert remote.status_code==403


def test_explicit_resume_review_requires_exact_candidate_and_schedules_review_only(tmp_path, monkeypatch):
    import json
    from copy import deepcopy
    from director_v2.reviewed_workflow import ReviewedDirector, WorkflowLedger, lock, review_candidate, sha

    settings = Settings(tmp_path, "http://127.0.0.1:1/v1", "fake", "x", "http://127.0.0.1:1/mcp", None)
    store = TaskStore(tmp_path / "tasks.db")
    app = create_app(settings, store, Model(), Workbench())
    scheduled = []

    async def capture_run(_self, task_id):
        scheduled.append(task_id)

    monkeypatch.setattr(ReviewedDirector, "run", capture_run)
    with TestClient(app, client=("127.0.0.1", 12345)) as client:
        session = client.post("/api/sessions", json={}).json()
        sid = session["session_id"]
        assert client.patch(f"/api/sessions/{sid}/authorization", json={"mode": "full_authorized"}).status_code == 200
        ledger = WorkflowLedger(store)
        item = ledger.create(sid, "authorized mini")
        state = deepcopy(item["state"])
        state.update(step=4, status="needs_director_attention", error="AUTO_RETRY_EXHAUSTED: 导演审核服务连续三次未能返回有效结论",
                     script="locked script", board={"characters": [{"name": "A", "description": "character description long enough"}],
                         "scenes": [{"name": "room", "description": "a small room with a window"}], "shots": []},
                     characters={"A": {"id": "asset001", "kind": "image"}})
        state["locks"] = {"script": lock(state["script"]), "board": lock(state["board"])}
        item = ledger.write(item, state, "simulate_review_exhaustion")
        candidate_sha = sha(review_candidate(item["state"]))
        body = {"revision": item["revision"], "action": "RESUME_REVIEW", "candidate_sha256": candidate_sha,
                "reason": "director explicitly authorized review resume"}
        wrong = {**body, "candidate_sha256": "0" * 64}
        assert client.post(f"/api/workflows/{sid}/resume-review", json=wrong).status_code == 409
        remote = TestClient(app, client=("192.0.2.4", 1234)).post(f"/api/workflows/{sid}/resume-review", json=body)
        assert remote.status_code == 403
        accepted = client.post(f"/api/workflows/{sid}/resume-review", json=body)
        assert accepted.status_code == 200, accepted.text
        assert accepted.json()["phase"] == "planning"
        deadline = time.monotonic() + 2
        while not scheduled and time.monotonic() < deadline:
            time.sleep(.01)
        assert scheduled == [item["task_id"]]
        saved = ledger.read(sid)["state"]
        assert saved["status"] == "running"
        assert saved["characters"]["A"]["id"] == "asset001"
        assert saved["locks"]["script"]["sha256"] == sha("locked script")
        assert saved["audit"][-2]["action"] == "RESUME_REVIEW"


def test_explicit_composer_mode_overrides_language_guess(tmp_path):
    settings = Settings(tmp_path, "http://127.0.0.1:1/v1", "fake", "x", "http://127.0.0.1:1/mcp", None)
    store = TaskStore(tmp_path / "tasks.db")
    wb = Workbench()
    app = create_app(settings, store, Model(), wb)
    with TestClient(app) as client:
        discussion = client.post("/api/chat", json={"session_id": "s", "message": "请生成一张角色卡",
                                                      "mode": "chat"}).json()
        assert discussion["route"] == "chat"
        assert wb.submissions == 0
        production = client.post("/api/chat", json={"session_id": "s", "message": "来一张角色卡",
                                                      "mode": "image"}).json()
        assert production["route"] == "image"
        task_id = production["task"]["task_id"]
        assert production['task']['phase']=='awaiting_approval'
        client.post(f'/api/tasks/{task_id}/approve')
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            task = client.get(f"/api/tasks/{task_id}").json()
            if task["phase"] == "complete":
                break
            time.sleep(.05)
        assert task["phase"] == "complete"
        assert wb.submissions == 1
        video = client.post("/api/chat", json={"session_id": "s", "message": "便利店夜景预告",
                                                 "mode": "video"}).json()
        assert video["route"] == "video"
        assert video["task"]["kind"] == "video"


def test_restart_recovers_only_nonterminal_autonomous_project(tmp_path, monkeypatch):
    from director_v2.autonomous import AutonomousDirector

    settings = Settings(tmp_path, "http://127.0.0.1:1/v1", "fake", "x", "http://127.0.0.1:1/mcp", None)
    store = TaskStore(tmp_path / "tasks.db")
    active = store.create("s-active", "project", "自动恢复任务")
    store.transition(active["task_id"], "created", "recovering", result={"autonomous": True})
    failed = store.create("s-failed", "project", "终态失败")
    store.transition(failed["task_id"], "created", "failed", error="保存的失败")
    cancelled = store.create("s-cancelled", "project", "终态取消")
    store.transition(cancelled["task_id"], "created", "cancelled", error="用户取消")
    calls = []

    async def resume(_self, task_id):
        calls.append(task_id)

    monkeypatch.setattr(AutonomousDirector, "run", resume)
    app = create_app(settings, store, Model(), Workbench())
    with TestClient(app):
        deadline = time.monotonic() + 5
        while not calls and time.monotonic() < deadline:
            time.sleep(.01)
    assert calls == [active["task_id"]]


def test_planning_timeout_restart_waits_for_verified_gpu_idle(tmp_path, monkeypatch):
    import json
    import director_v2.api as api_module
    import director_v2.gpu as gpu_module
    from types import SimpleNamespace

    settings = Settings(tmp_path, "http://127.0.0.1:1/v1", "fake", "x", "http://127.0.0.1:1/mcp", None)
    model = Model()
    app = create_app(settings, TaskStore(tmp_path / "tasks.db"), model, Workbench())
    server = SimpleNamespace(should_exit=False)
    app.state.uvicorn_server = server
    queue = {"busy": True}

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def read(self):
            return json.dumps({"queue_running": ["active"] if queue["busy"] else [],
                               "queue_pending": []}).encode()

    queue_checks = []
    def fake_urlopen(*_args, **_kwargs):
        queue_checks.append(queue["busy"])
        return Response()
    monkeypatch.setattr(api_module, "urlopen", fake_urlopen)
    released = []
    monkeypatch.setattr(gpu_module, "release_idle_comfy", lambda active_text=False: released.append(active_text))
    with TestClient(app) as client:
        app.state.event_loop.call_soon_threadsafe(app.state.restart_requested.set)
        deadline = time.monotonic() + 2
        while not app.state.restart_requested.is_set() and time.monotonic() < deadline:
            time.sleep(.01)
        response = client.post("/api/chat", json={"session_id": "s", "message": "new task"})
        assert response.status_code == 503
        time.sleep(.08)
        assert not server.should_exit
        assert model.unload_calls == 0
        queue["busy"] = False
        deadline = time.monotonic() + 6
        while not server.should_exit and time.monotonic() < deadline:
            time.sleep(.01)
        assert server.should_exit, (queue_checks, model.unload_calls, released)
        assert model.unload_calls == 1
        assert released == [False]


def test_planning_timeout_restart_supports_uvicorn_cli(tmp_path, monkeypatch):
    import json
    import signal
    import director_v2.api as api_module
    import director_v2.gpu as gpu_module

    settings = Settings(tmp_path, "http://127.0.0.1:1/v1", "fake", "x", "http://127.0.0.1:1/mcp", None)
    model = Model()
    app = create_app(settings, TaskStore(tmp_path / "tasks.db"), model, Workbench())
    queue_checks = []

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def read(self):
            queue_checks.append(True)
            return json.dumps({"queue_running": [], "queue_pending": []}).encode()

    monkeypatch.setattr(api_module, "urlopen", lambda *_args, **_kwargs: Response())
    released = []
    monkeypatch.setattr(gpu_module, "release_idle_comfy", lambda active_text=False: released.append(active_text))
    signals = []
    monkeypatch.setattr(api_module.signal, "raise_signal", signals.append)
    with TestClient(app):
        app.state.event_loop.call_soon_threadsafe(app.state.restart_requested.set)
        deadline = time.monotonic() + 3
        while not signals and time.monotonic() < deadline:
            time.sleep(.01)
        assert signals == [signal.SIGINT]
        assert queue_checks
        assert model.unload_calls == 1
        assert released == [False]
