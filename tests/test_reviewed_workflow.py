import asyncio
from copy import deepcopy
import json
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from director_v2.reviewed_workflow import ReviewedDirector, WorkflowLedger, lock, validate_board
from director_v2.task_store import TaskStore


def board(count=14, dialogue=False):
    return {"characters": [{"name": "苏棠", "description": "young woman in black dress"}],
            "scenes": [{"name": "房间", "description": "a windowless room with a north door"}],
            "shots": [{"shot_id": f"S{i:02d}", "duration": 5, "characters": ["苏棠"], "scene": "房间",
                       "camera": "fixed medium shot", "start_state": "she stands by the door",
                       "action": f"she opens the door and enters the room, take {i}", "completion_evidence": "door is open",
                       "end_state": "she is inside the room", "dialogue": [{"speaker": "苏棠", "text": "你好"}] if dialogue else []}
                      for i in range(1, count + 1)]}


class FakeModel:
    def __init__(self):
        self.calls = []
        self.review_result = "PASS"
        self.review_sequence = []
        self.review_raw_sequence = []
        self.review_error_count = 0
        self.board_count = 14

    def director_turn(self, sid, messages, system, tools, **kwargs):
        self.calls.append((messages, tools))
        assert tools == []
        if "导演审核员" in system:
            if self.review_raw_sequence:
                return {"content": self.review_raw_sequence.pop(0)}
            if self.review_error_count:
                self.review_error_count -= 1
                raise RuntimeError("injected director review failure")
            content = messages[0]["content"]
            text = content if isinstance(content, str) else " ".join(p.get("text", "") for p in content if isinstance(p, dict))
            decisions = {}
            if "步骤6/7" in text:
                decisions = {f"S{i:02d}": True for i in range(1, 15)}
            result = self.review_sequence.pop(0) if self.review_sequence else self.review_result
            passed = result == "PASS"
            return {"content": json.dumps({"verdict": result, "score": 95,
                "issues": [] if passed else ["injected review failure"],
                "reason": "符合要求" if passed else "injected review failure",
                "retry_scope": [] if passed else ["CURRENT_ARTIFACT"]})}
        return {"content": json.dumps(board(self.board_count), ensure_ascii=False) if kwargs.get("json_mode") else "完整剧本：" + "苏棠打开房门走入房间。" * 14}


class FakeWorkbench:
    def __init__(self):
        self.calls = []; self.jobs = {}; self.counter = 0
        self.fail_poll_once = None

    async def call(self, tool, args):
        self.calls.append((tool, deepcopy(args)))
        if tool in {"generate_image_batch", "submit_video"}:
            self.counter += 1
            if tool == "submit_video" and "take 3" in args.get("prompt", "") and getattr(self, "fail_shot_3", False):
                self.fail_shot_3 = False
                return {"status": "failed", "error": "injected shot failure"}
            asset = {"id": f"{self.counter:012x}", "kind": "video" if tool == "submit_video" else "image", "name": "candidate"}
            job_id = f"job-{self.counter}"
            self.jobs[job_id] = asset
            if tool == "generate_image_batch":
                return {"queued": [{"prompt_id": job_id}]}
            return {"prompt_id": job_id, "status": "submitted"}
        if tool == "get_job":
            if self.fail_poll_once == args["prompt_id"]:
                self.fail_poll_once = None
                raise RuntimeError("injected poll disconnect")
            return {"status": "success", "assets": [self.jobs[args["prompt_id"]]]}
        if tool == "register_edit_video":
            self.counter += 1
            return {"asset": {"id": f"{self.counter:012x}", "kind": "video"}}
        if tool == "create_edit_timeline":
            return {"filename": args["output_filename"]}
        return {"ok": True}

    async def tools(self):
        from types import SimpleNamespace
        return {name: SimpleNamespace(input_schema={"properties": {"client_operation_id": {}}})
                for name in ("generate_image_batch", "submit_video")}

    async def image(self, asset_id):
        from PIL import Image
        from io import BytesIO
        import io
        buffer = BytesIO(); Image.new("RGB", (16, 16), "white").save(buffer, format="PNG")
        return buffer.getvalue(), "image/png"

    async def video_frames(self, asset_id, seconds):
        from PIL import Image
        from io import BytesIO
        frames = []
        for _ in seconds:
            buffer = BytesIO(); Image.new("RGB", (16, 16), "white").save(buffer, format="PNG")
            frames.append(buffer.getvalue())
        return frames, 5.0


@pytest.fixture
def rig(tmp_path):
    store = TaskStore(tmp_path / "tasks.sqlite3")
    sid = store.create_session()["session_id"]
    model = FakeModel(); workbench = FakeWorkbench()
    async def busy(): return False
    handoffs = []
    async def release(): handoffs.append("qwen-to-workbench")
    director = SimpleNamespace(store=store, kernel=model, workbench=workbench, model_lock=asyncio.Lock(), busy=busy,
                               handoffs=handoffs, service=SimpleNamespace(_release_model_for_render=release))
    engine = ReviewedDirector(director)
    engine.ledger.create(sid, "生成一部14镜短剧的剧本")
    return engine, sid, store, model, workbench


def run(engine, sid):
    asyncio.run(engine.run(engine.ledger.read(sid)["task_id"]))
    return engine.ledger.read(sid)


def approve(engine, sid, **kwargs):
    item = engine.ledger.read(sid)
    engine.ledger.review(sid, item["revision"], True, **kwargs)
    return run(engine, sid)


def to_shot_review(engine, sid):
    run(engine, sid)
    while engine.ledger.read(sid)["state"]["step"] < 6:
        approve(engine, sid)
    item = engine.ledger.read(sid)
    assert item["state"]["step"] == 6 and item["state"]["status"] == "review"
    return item


def test_all_14_before_review_no_model_tool_selection_and_no_grid_cut(rig):
    engine, sid, store, model, workbench = rig
    first = run(engine, sid)
    assert first["state"]["step"] == 2
    assert not workbench.calls
    to_shot_review(engine, sid)
    shots = [a for n, a in workbench.calls if n == "submit_video"]
    assert len(shots) == 14
    assert len(model.calls) == 2
    assert not any("handoff" in n or "split" in n for n, _ in workbench.calls)
    assert all(a["character_asset_ids"] == ["000000000001"] for a in shots)
    assert all(a["prompt_mode"] == "literal" for n, a in workbench.calls if n == "generate_image_batch")
    assert all(a["asset_type"] == "CHARACTER" for n, a in workbench.calls if n == "generate_image_batch" and "角色" in a["prompts"][0])
    assert all(a["asset_type"] == "SCENE" for n, a in workbench.calls if n == "generate_image_batch" and "场景" in a["prompts"][0])
    assert store.get(first["task_id"])["phase"] == "awaiting_director_review"


def test_retake_only_failed_shots_then_mechanical_delivery(rig):
    engine, sid, store, model, workbench = rig
    item = to_shot_review(engine, sid)
    old = deepcopy(item["state"]["takes"])
    decisions = {f"S{i:02d}": i not in {3, 8} for i in range(1, 15)}
    item = approve(engine, sid, reason="S03、S08动作不对", decisions=decisions)
    assert item["state"]["step"] == 7
    changed = [i for i, take in item["state"]["takes"].items() if take != old[i]]
    assert changed == ["S03", "S08"]
    item = approve(engine, sid)
    assert item["state"]["step"] == 12 and item["state"]["status"] == "review", item["state"].get("error")
    assert len([1 for n, _ in workbench.calls if n == "submit_video"]) == 16
    assert len(model.calls) == 2
    assert [n for n, _ in workbench.calls if n in {"create_edit_timeline", "register_edit_video", "export_approved_video"}] == ["create_edit_timeline", "register_edit_video", "export_approved_video"]
    accepted = engine.ledger.review(sid, item["revision"], True)
    assert accepted["state"]["status"] == "accepted"


@pytest.mark.parametrize("layer,step", [("characters", 4), ("scenes", 5), ("shots", 7)])
def test_acceptance_unlock_dependency_and_preserve_locks(rig, layer, step):
    engine, sid, _, model, workbench = rig
    to_shot_review(engine, sid); item = approve(engine, sid)
    locks = deepcopy(item["state"]["locks"]); old_takes = deepcopy(item["state"]["takes"])
    item = engine.ledger.unlock(sid, item["revision"], layer, ["S03"], "验收发现问题")
    assert item["state"]["step"] == step
    assert item["state"]["locks"]["script"] == locks["script"]
    assert item["state"]["locks"]["board"] == locks["board"]
    if layer == "characters": assert item["state"]["locks"]["scenes"] == locks["scenes"]
    if layer == "scenes": assert item["state"]["locks"]["characters"] == locks["characters"]
    if layer == "shots": assert item["state"]["locks"]["shot:S04"] == locks["shot:S04"]
    before = len(workbench.calls)
    item = run(engine, sid)
    if layer != "shots":
        # Regenerate layer, REVIEW it, then retake dependencies automatically.
        assert item["state"]["status"] == "review" and item["state"]["step"] == step
        assert not any(n == "submit_video" for n, _ in workbench.calls[before:])
        item = approve(engine, sid)
    assert item["state"]["step"] == 7
    changed = {i for i, t in item["state"]["takes"].items() if t != old_takes[i]}
    assert changed == ({"S03"} if layer == "shots" else set(old_takes))
    approve(engine, sid)
    assert len(model.calls) == 2
    logs = engine.ledger.read(sid)["state"]["audit"]
    unlock_event = next(x for x in logs if x["event"] == "unlock")
    assert unlock_event["who"] and unlock_event["when"] and unlock_event["why"] and unlock_event["rerun_steps"]
    assert unlock_event["rerun_steps"] == ([step] if layer != "shots" else []) + list(range(7, 13))


def test_stale_review_lock_tampering_illegal_unlock_and_permanent_acceptance(rig):
    engine, sid, _, _, _ = rig
    item = run(engine, sid); revision = item["revision"]
    item = approve(engine, sid)
    with pytest.raises(ValueError, match="版本"):
        engine.ledger.review(sid, revision, True)
    s = deepcopy(item["state"]); s["script"] = "恶意改写"
    with pytest.raises(ValueError, match="锁定"):
        engine.ledger.write(item, s, "tamper")
    with pytest.raises(ValueError, match="验收"):
        engine.ledger.unlock(sid, item["revision"], "characters", [], "提前解锁")
    to_shot_review(engine, sid); item = approve(engine, sid)
    with pytest.raises(ValueError): engine.ledger.unlock(sid, item["revision"], "script", [], "改剧本")
    item = engine.ledger.review(sid, item["revision"], True)
    with pytest.raises(ValueError): engine.ledger.unlock(sid, item["revision"], "shots", ["S03"], "已封存")


def test_recovery_polls_recorded_job_and_never_resubmits(rig):
    engine, sid, _, _, workbench = rig
    item = engine.ledger.read(sid)
    args = {"prompts": ["a single uncut 3x3 grid"]}
    key = "restart-test"
    workbench.jobs["saved-job"] = {"id": "123456789abc", "kind": "image"}
    from director_v2.reviewed_workflow import sha
    s = deepcopy(item["state"])
    s["operations"][key] = {"tool": "generate_image_batch", "args_sha256": sha(args), "status": "waiting", "job_ids": ["saved-job"]}
    engine.ledger.write(item, s, "saved")
    payload = asyncio.run(engine.operation(sid, key, "generate_image_batch", args, generation=True))
    assert payload["assets"][0]["id"] == "123456789abc"
    assert workbench.calls == [("get_job", {"prompt_id": "saved-job"})]
    assert engine.ledger.read(sid)["state"]["operations"][key]["job_ids"] == ["saved-job"]
    asyncio.run(engine.operation(sid, key, "generate_image_batch", args, generation=True))
    assert len(workbench.calls) == 1


def test_running_unknown_recovery_repolls_same_id_after_engine_restart(rig):
    engine, sid, _, _, workbench = rig
    item = engine.ledger.read(sid)
    from director_v2.reviewed_workflow import sha
    args = {"prompt": "same already-submitted shot"}
    key = "running-unknown-restart"
    workbench.jobs["known-job"] = {"id": "abcdef123456", "kind": "video"}
    s = deepcopy(item["state"])
    s["operations"][key] = {"tool": "submit_video", "args_sha256": sha(args), "arguments": args,
        "status": "waiting", "outcome_class": "RUNNING_UNKNOWN", "job_ids": ["known-job"]}
    s.update(status="blocked", error="poll connection dropped")
    engine.ledger.write(item, s, "simulated_restart")
    restarted = ReviewedDirector(engine.director)
    assert restarted.recover(sid) is True
    payload = asyncio.run(restarted.operation(sid, key, "submit_video", args, generation=True))
    assert payload["assets"][0]["id"] == "abcdef123456"
    assert [name for name, _ in workbench.calls] == ["get_job"]


def test_mini_golden_resumes_known_job_and_continues_pending_shot_after_restart(rig):
    engine, sid, _, _, workbench = rig
    item = engine.ledger.read(sid)
    short_board = board(3)
    character = {"id": "face00000001", "kind": "image", "name": "苏棠"}
    scene = {"id": "scene000001", "kind": "image", "name": "房间"}
    s = deepcopy(item["state"])
    s.update(step=6, status="running", script="完整锁定剧本" * 20, board=short_board,
        characters={"苏棠": character}, scenes={"房间": scene},
        locks={"script": lock("完整锁定剧本" * 20), "board": lock(short_board),
               "characters": lock({"苏棠": character}), "scenes": lock({"房间": scene})})
    engine.ledger.write(item, s, "mini_golden_setup")
    workbench.fail_poll_once = "job-2"
    run(engine, sid)
    blocked = engine.ledger.read(sid)
    assert blocked["state"]["status"] == "blocked"
    assert blocked["state"]["takes"].keys() >= {"S01"}
    assert "S03" not in blocked["state"]["takes"]
    op = next(op for key, op in blocked["state"]["operations"].items() if key.startswith("shot:S02:"))
    assert op["outcome_class"] == "RUNNING_UNKNOWN" and op["job_ids"] == ["job-2"]

    restarted = ReviewedDirector(engine.director)
    assert restarted.recover(sid)
    finished = run(restarted, sid)
    assert finished["state"]["status"] == "review" and finished["state"]["step"] == 6
    assert set(finished["state"]["takes"]) == {"S01", "S02", "S03"}
    submits = [args for name, args in workbench.calls if name == "submit_video"]
    assert len(submits) == 3
    assert [args["prompt"] for args in submits].count(submits[1]["prompt"]) == 1
    assert [args["prompt"] for args in submits].count(submits[2]["prompt"]) == 1


def test_unknown_submission_never_retried_and_human_review_has_no_timeout(rig):
    engine, sid, store, _, workbench = rig
    item = engine.ledger.read(sid)
    from director_v2.reviewed_workflow import sha
    s = deepcopy(item["state"])
    s["operations"]["ambiguous"] = {"tool": "submit_video", "args_sha256": sha({}), "status": "submitting"}
    engine.ledger.write(item, s, "saved")
    with pytest.raises(RuntimeError, match="禁止重复"):
        asyncio.run(engine.operation(sid, "ambiguous", "submit_video", {}, generation=True))
    assert workbench.calls == []
    assert engine.ledger.read(sid)["state"]["operations"]["ambiguous"]["outcome_class"] == "SUBMISSION_UNKNOWN"
    assert any(e["event"] == "submission_unknown:ambiguous" for e in engine.ledger.read(sid)["state"]["audit"])
    run(engine, sid)
    from director_v2.workflow_waits import expire_due_waits
    from datetime import datetime, timezone
    assert expire_due_waits(store, now=datetime(2099, 1, 1, tzinfo=timezone.utc)) == []


def test_workflow_api_human_review_rejects_stale_revision(tmp_path):
    from director_v2.api import create_app
    from director_v2.config import Settings
    store = TaskStore(tmp_path / "tasks.db"); sid = store.create_session()["session_id"]
    model = FakeModel(); model.close = lambda: None
    workbench = FakeWorkbench()
    settings = Settings(tmp_path, "http://127.0.0.1:1", "fake", "local", "http://127.0.0.1:1", None)
    with TestClient(create_app(settings, store, model, workbench, gpu_busy_probe=lambda: False)) as client:
        response = client.post(f"/api/workflows/{sid}/start", json={"instruction": "生成一部14镜短剧的剧本"})
        assert response.status_code == 200
        import time
        for _ in range(40):
            item = client.get(f"/api/workflows/{sid}").json()
            if item["state"]["status"] == "review": break
            time.sleep(.01)
        assert item["state"]["status"] == "review"
        response = client.post(f"/api/workflows/{sid}/review", json={"revision": item["revision"] - 1, "passed": True})
        assert response.status_code == 409
        assert client.post(f"/api/workflows/{sid}/unlock", json={"revision": item["revision"], "layer": "characters", "reason": "提前解锁"}).status_code == 409


def test_system_retry_is_bounded_and_never_replays_ambiguous_video(rig):
    engine, sid, _, _, _ = rig
    item = engine.ledger.read(sid)
    for attempt in range(3):
        s = deepcopy(item["state"]); s["status"] = "blocked"
        s["operations"]["author"] = {"tool": "__author", "status": "unknown"}
        item = engine.ledger.write(item, s, "failed")
        assert engine.recover(sid) is (attempt < 2)
        item = engine.ledger.read(sid)
    s = deepcopy(item["state"])
    s["operations"]["video"] = {"tool": "submit_video", "status": "unknown"}
    engine.ledger.write(item, s, "ambiguous")
    assert engine.recover(sid) is False


def test_gpu_handoff_failure_cannot_submit_media(rig):
    engine, sid, _, _, workbench = rig
    async def reject(): raise RuntimeError("显存不足，未启动生成")
    engine.director.service._release_model_for_render = reject
    with pytest.raises(RuntimeError, match="显存不足"):
        asyncio.run(engine.operation(sid, "gpu-refusal", "generate_image_batch", {"prompts": ["uncut nine panel grid"]}, generation=True))
    item = engine.ledger.read(sid)
    assert item["state"]["operations"]["gpu-refusal"]["status"] == "pre_submit_failed"
    assert workbench.calls == []


def test_waiting_gpu_phase_survives_restart_without_dispatch(rig):
    engine, sid, _, _, workbench = rig
    item = engine.ledger.read(sid)
    from director_v2.reviewed_workflow import sha
    args = {"prompts": ["uncut nine panel scene sheet"], "asset_type": "SCENE"}
    correlation = "waiting-gpu-correlation"
    s = deepcopy(item["state"])
    s["operations"]["waiting-gpu"] = {"tool": "generate_image_batch", "args_sha256": sha(args),
        "arguments": args, "status": "submitting", "phase": "WAITING_GPU", "outcome_class": "SUBMITTING",
        "correlation_id": correlation, "created_at": "2026-10-08T00:00:00+00:00"}
    s["status"] = "blocked"
    engine.ledger.write(item, s, "crash_waiting_gpu")
    restarted = ReviewedDirector(engine.director)
    assert restarted.recover(sid) is True
    payload = asyncio.run(restarted.operation(sid, "waiting-gpu", "generate_image_batch", args, generation=True))
    assert payload["assets"]
    assert [name for name, _ in workbench.calls].count("generate_image_batch") == 1


def test_submission_unknown_reconciles_exact_workbench_correlation_only(rig):
    engine, sid, _, _, workbench = rig
    item = engine.ledger.read(sid)
    from director_v2.reviewed_workflow import sha
    args = {"prompt": "same already submitted shot"}
    correlation = "sha256-correlation"
    s = deepcopy(item["state"])
    s["operations"]["unknown-submit"] = {"tool": "submit_video", "args_sha256": sha(args), "arguments": args,
        "status": "unknown", "phase": "SUBMITTING", "outcome_class": "SUBMISSION_UNKNOWN",
        "correlation_id": correlation, "created_at": "2026-10-08T00:00:00+00:00"}
    s["status"] = "blocked"
    engine.ledger.write(item, s, "crash_after_remote_accept")
    workbench.jobs["original-job"] = {"id": "abcdef123456", "kind": "video"}
    async def list_jobs_with_exact_match(tool, payload):
        workbench.calls.append((tool, deepcopy(payload)))
        if tool == "list_jobs":
            return {"jobs": [{"prompt_id": "original-job", "client_operation_id": correlation, "state": "running"}]}
        if tool == "get_job":
            return {"status": "success", "assets": [workbench.jobs[payload["prompt_id"]]]}
        raise AssertionError(tool)
    workbench.call = list_jobs_with_exact_match
    restarted = ReviewedDirector(engine.director)
    assert restarted.recover(sid)
    payload = asyncio.run(restarted.operation(sid, "unknown-submit", "submit_video", args, generation=True))
    assert payload["assets"][0]["id"] == "abcdef123456"
    assert [n for n, _ in workbench.calls] == ["list_jobs", "get_job"]
    saved = restarted.ledger.read(sid)["state"]["operations"]["unknown-submit"]
    assert saved["job_ids"] == ["original-job"]
    assert saved["reconciliation_source"] == "exact_client_operation_id"


def test_submission_unknown_video_reconciles_precommitted_prompt_id(rig):
    engine, sid, _, _, workbench = rig
    item = engine.ledger.read(sid)
    from director_v2.reviewed_workflow import sha
    args = {"prompt": "h3 video"}
    s = deepcopy(item["state"])
    s["operations"]["h3-unknown"] = {"tool": "submit_video", "args_sha256": sha(args), "arguments": args,
        "status": "unknown", "outcome_class": "SUBMISSION_UNKNOWN", "correlation_id": "correlation",
        "workbench_prompt_id": "precommitted-h3-id", "created_at": "2026-10-08T00:00:00+00:00"}
    s["status"] = "blocked"
    engine.ledger.write(item, s, "crash_after_submit_before_bind")
    workbench.jobs["precommitted-h3-id"] = {"id": "h3asset000001", "kind": "video"}
    async def exact_id_history(tool, payload):
        workbench.calls.append((tool, deepcopy(payload)))
        if tool == "list_jobs":
            return {"jobs": [{"prompt_id": "precommitted-h3-id", "state": "running"}]}
        if tool == "get_job":
            return {"status": "success", "assets": [workbench.jobs[payload["prompt_id"]]]}
        raise AssertionError(tool)
    workbench.call = exact_id_history
    restarted = ReviewedDirector(engine.director)
    assert restarted.recover(sid)
    payload = asyncio.run(restarted.operation(sid, "h3-unknown", "submit_video", args, generation=True))
    assert payload["assets"][0]["id"] == "h3asset000001"
    assert [name for name, _ in workbench.calls] == ["list_jobs", "get_job"]


def test_submission_unknown_without_exact_match_is_attention_not_retry(rig):
    engine, sid, _, _, workbench = rig
    item = engine.ledger.read(sid)
    from director_v2.reviewed_workflow import sha
    args = {"prompt": "similar prompt but not proof"}
    s = deepcopy(item["state"])
    s["operations"]["unknown-submit"] = {"tool": "submit_video", "args_sha256": sha(args), "arguments": args,
        "status": "unknown", "outcome_class": "SUBMISSION_UNKNOWN", "correlation_id": "wanted"}
    engine.ledger.write(item, s, "unknown")
    async def unrelated(tool, payload):
        workbench.calls.append((tool, deepcopy(payload)))
        return {"jobs": [{"prompt_id": "other-job", "client_operation_id": "not-wanted", "state": "running"}]}
    workbench.call = unrelated
    with pytest.raises(RuntimeError, match="禁止重提"):
        asyncio.run(engine.operation(sid, "unknown-submit", "submit_video", args, generation=True))
    saved = engine.ledger.read(sid)["state"]
    assert saved["status"] == "needs_director_attention"
    assert [n for n, _ in workbench.calls] == ["list_jobs"]


def test_persisted_submitting_phase_is_not_replayed_after_restart(rig):
    engine, sid, _, _, workbench = rig
    item = engine.ledger.read(sid)
    from director_v2.reviewed_workflow import sha
    args = {"prompt": "already dispatched"}
    s = deepcopy(item["state"])
    s["operations"]["submitting"] = {"tool": "submit_video", "args_sha256": sha(args), "arguments": args,
        "status": "unknown", "phase": "SUBMITTING", "outcome_class": "SUBMISSION_UNKNOWN",
        "correlation_id": "exact-id", "created_at": "2026-10-08T00:00:00+00:00"}
    engine.ledger.write(item, s, "crash_submitting")
    async def empty_jobs(tool, payload):
        workbench.calls.append((tool, deepcopy(payload)))
        return {"jobs": []}
    workbench.call = empty_jobs
    with pytest.raises(RuntimeError, match="禁止重提"):
        asyncio.run(ReviewedDirector(engine.director).operation(sid, "submitting", "submit_video", args, generation=True))
    assert [n for n, _ in workbench.calls] == ["list_jobs"]


def test_polling_hard_timeout_keeps_original_job_id_and_worker_releases(rig, monkeypatch):
    import director_v2.reviewed_workflow as module
    engine, sid, _, _, workbench = rig
    item = engine.ledger.read(sid)
    from director_v2.reviewed_workflow import sha
    args = {"prompt": "long running shot"}
    workbench.jobs["long-job"] = {"id": "longasset0001", "kind": "video"}
    s = deepcopy(item["state"])
    s["operations"]["long"] = {"tool": "submit_video", "args_sha256": sha(args), "arguments": args,
        "status": "waiting", "phase": "POLLING", "outcome_class": "RUNNING", "job_ids": ["long-job"],
        "created_at": "2000-01-01T00:00:00+00:00"}
    engine.ledger.write(item, s, "long_running_setup")
    async def running(tool, payload):
        return {"status": "running"}
    workbench.call = running
    monkeypatch.setattr(module, "HARD_TIMEOUT_SECONDS", 1)
    monkeypatch.setattr(module.asyncio, "sleep", lambda _: asyncio.sleep(0))
    with pytest.raises(RuntimeError, match="禁止重提"):
        asyncio.run(engine.operation(sid, "long", "submit_video", args, generation=True))
    saved = engine.ledger.read(sid)["state"]["operations"]["long"]
    assert saved["outcome_class"] == "HARD_TIMEOUT_UNKNOWN"
    assert saved["job_ids"] == ["long-job"]
    assert engine.director.model_lock.locked() is False


def test_workbench_schema_without_correlation_field_stops_before_gpu(rig):
    engine, sid, _, _, workbench = rig
    async def no_correlation_tools():
        from types import SimpleNamespace
        return {"submit_video": SimpleNamespace(input_schema={"properties": {"prompt": {}}})}
    engine.director.workbench.tools = no_correlation_tools
    with pytest.raises(RuntimeError, match="client_operation_id"):
        asyncio.run(engine.operation(sid, "no-correlation", "submit_video", {"prompt": "shot"}, generation=True))
    assert workbench.calls == []
    assert engine.ledger.read(sid)["state"]["status"] == "needs_director_attention"


def test_image_standard_requires_explicit_asset_type_and_separates_layouts():
    from director_v2.image_standard import apply_standard, CHARACTER_GRID, GRID
    with pytest.raises(ValueError, match="显式指定"):
        apply_standard("generate_image_batch", {"prompts": ["a scene"]})
    character = apply_standard("generate_image_batch", {"prompts": ["a person"]}, asset_type="CHARACTER")
    scene = apply_standard("generate_image_batch", {"prompts": ["a room; no people"]}, asset_type="SCENE")
    assert character["asset_type"] == "CHARACTER" and CHARACTER_GRID in character["prompts"][0]
    assert scene["asset_type"] == "SCENE" and GRID in scene["prompts"][0]
    assert CHARACTER_GRID not in scene["prompts"][0]


def test_30_second_14_shot_edit_keeps_generation_contract(rig):
    engine, sid, _, model, workbench = rig
    short_board = board()
    for i, shot in enumerate(short_board["shots"]):
        shot["duration"] = 3 if i in {0, 13} else 2
    validate_board(short_board)
    assert sum(s["duration"] for s in short_board["shots"]) == 30
    original = model.director_turn
    model.director_turn = lambda *a, **kw: ({"content": json.dumps(short_board, ensure_ascii=False)}
        if kw.get("json_mode") else original(*a, **kw))
    item = to_shot_review(engine, sid)
    assert item["state"]["board"] == short_board
    generated = [args for name, args in workbench.calls if name == "submit_video"]
    assert len(generated) == 14
    assert all(args["duration"] == 5 and args["shots"][0]["duration"] == 5 for args in generated)
    approve(engine, sid)
    edit = next(args for name, args in workbench.calls if name == "create_edit_timeline")
    assert sum(c["duration_seconds"] for c in edit["clips"]) == 30


def test_author_rejects_wrong_requested_total_duration(rig):
    engine, sid, _, _, _ = rig
    item = engine.ledger.read(sid)
    s = deepcopy(item["state"])
    s["instruction"] = "生成14镜成片30秒"
    s["script"] = "完整的原始剧本"
    with pytest.raises(ValueError, match="总时长"):
        asyncio.run(engine.author(sid, 3, s))


def test_agent_review_requires_authorization_and_bound_evidence(rig):
    from director_v2.reviewed_workflow import AGENT_REVIEWER, review_candidate, sha
    engine, sid, store, _, _ = rig
    item = run(engine, sid)
    evidence = {"candidate_sha256": sha(review_candidate(item["state"])), "method": "text_review", "summary": "逐段审读了剧本"}
    with pytest.raises(ValueError, match="授权"):
        engine.ledger.review(sid, item["revision"], True, actor=AGENT_REVIEWER, evidence=evidence)
    store.set_authorization_mode(sid, "full_authorized")
    with pytest.raises(ValueError, match="绑定"):
        engine.ledger.review(sid, item["revision"], True, actor=AGENT_REVIEWER, evidence={**evidence, "candidate_sha256": "stale"})
    approved = engine.ledger.review(sid, item["revision"], True, actor=AGENT_REVIEWER, evidence=evidence)
    assert approved["state"]["locks"]["script"]["actor"] == AGENT_REVIEWER
    event = next(e for e in approved["state"]["audit"] if e["event"] == "director_review")
    assert event["who"] == AGENT_REVIEWER and event["evidence"] == evidence


def test_authorized_workflow_auto_reviews_and_stops_only_for_final_acceptance(rig):
    engine, sid, store, model, workbench = rig
    store.set_authorization_mode(sid, "full_authorized")
    item = run(engine, sid)
    assert item["state"]["step"] == 12 and item["state"]["status"] == "review", item["state"].get("error")
    assert len([call for call in workbench.calls if call[0] == "submit_video"]) == 14
    assert item["state"]["locks"]["script"]["actor"].startswith("导演Agent")
    events = [e for e in item["state"]["audit"] if e.get("event") == "director_review"]
    assert [e["step"] for e in events] == [2, 3, 4, 5, 6]
    assert all(e["evidence"]["candidate_sha256"] for e in events)
    assert any("review_video_frames" in str(message) or "实际视频抽帧" in str(message)
               for message, _ in model.calls)
    with pytest.raises(ValueError, match="代签"):
        item = engine.ledger.read(sid)
        from director_v2.reviewed_workflow import AGENT_REVIEWER, review_candidate, sha
        engine.ledger.review(sid, item["revision"], True, actor=AGENT_REVIEWER,
            evidence={"candidate_sha256": sha(review_candidate(item["state"])), "method": "test", "summary": "test"})


def test_one_explicit_shot_failure_is_terminal_and_does_not_stop_first_pass(rig):
    engine, sid, store, model, workbench = rig
    model.board_count = 3
    workbench.fail_shot_3 = True
    store.set_authorization_mode(sid, "full_authorized")
    item = engine.ledger.read(sid); state = deepcopy(item["state"])
    state["instruction"] = "生成一部3镜短剧的剧本"
    engine.ledger.write(item, state, "mini_golden_instruction")
    item = run(engine, sid)
    submitted = [args for name, args in workbench.calls if name == "submit_video"]
    assert len(submitted) == 4
    assert item["state"]["step"] == 12 and item["state"]["status"] == "review", item["state"].get("error")
    assert len(item["state"]["takes"]) == 3
    assert "S01" in item["state"]["takes"] and "S03" in item["state"]["takes"]
    assert "shot_generation_failed:S03" in [e.get("event") for e in item["state"]["audit"]]
    assert item["state"]["first_pass_status"] == {"S01": "DONE", "S02": "DONE", "S03": "FAILED_CONFIRMED"}
    assert item["state"]["first_pass_completed_at"]
    first_review = next(e for e in item["state"]["audit"] if e.get("event") == "director_review" and e.get("step") == 6)
    assert [shot for shot, passed in first_review["decisions"].items() if not passed] == ["S03"]
    assert first_review["evidence"]["candidate_sha256"]
    audit_events = [e.get("event") for e in item["state"]["audit"]]
    first_pass_index = audit_events.index("first_pass_complete")
    shot_review_start_index = next(i for i, event in enumerate(item["state"]["audit"])
        if event.get("event") == "auto_director_review_started" and event.get("step") == 6)
    assert first_pass_index < shot_review_start_index
    assert all(f"shot:{shot}" in item["state"]["locks"] for shot in ("S01", "S02", "S03"))
    assert sum("take 1" in args["prompt"] for args in submitted) == 1
    assert sum("take 2" in args["prompt"] for args in submitted) == 1
    assert sum("take 3" in args["prompt"] for args in submitted) == 2
    failed_ops = [op for key, op in item["state"]["operations"].items() if key.startswith("shot:S03:") and op.get("outcome_class") == "FAILED_CONFIRMED"]
    assert len(failed_ops) == 1
    assert len([a for a in submitted if "take 3" in a["prompt"]]) == 2
    assert engine.director.handoffs


def test_director_review_retry_limit_escalates_and_human_can_resume(rig):
    engine, sid, store, model, _ = rig
    store.set_authorization_mode(sid, "full_authorized")
    model.review_result = "FAIL"
    item = run(engine, sid)
    assert item["state"]["status"] == "needs_director_attention"
    resumed = engine.ledger.review(sid, item["revision"], True, actor="总导演（本机审核）")
    assert resumed["state"]["status"] == "running"


@pytest.mark.parametrize("value,expected", [(87, 87), (87.0, 87), ("87", 87), (" 87 ", 87), (0, 0), (100, 100)])
def test_review_score_normalizer_accepts_only_unambiguous_integer_scale(value, expected):
    from director_v2.reviewed_workflow import normalize_review_score
    assert normalize_review_score(value) == expected


@pytest.mark.parametrize("value", [0.87, 8.7, "8.7/10", "87%", "优秀", {"visual_quality": 87}, True, -1, 101])
def test_review_score_normalizer_rejects_ambiguous_or_out_of_range_values(value):
    from director_v2.reviewed_workflow import normalize_review_score
    with pytest.raises(ValueError):
        normalize_review_score(value)


def test_invalid_review_contract_persists_raw_and_never_regenerates_candidate(rig):
    engine, sid, store, model, workbench = rig
    store.set_authorization_mode(sid, "full_authorized")
    model.review_raw_sequence = [
        '{"verdict":"PASS","score":0.87,"issues":[],"reason":"ok","retry_scope":[]}',
        '{"verdict":"PASS","score":0.87,"issues":[],"reason":"ok","retry_scope":[]}',
        '{"verdict":"PASS","score":0.87,"issues":[],"reason":"ok","retry_scope":[]}',
    ]
    item = run(engine, sid)
    assert item["state"]["status"] == "needs_director_attention"
    assert item["state"]["step"] == 2
    raw_events = [e for e in item["state"]["audit"] if e.get("event") == "review_response_raw"]
    assert len(raw_events) == 3
    assert all(e["response"].startswith('{"verdict":"PASS","score":0.87') for e in raw_events)
    assert all(e["candidate_sha256"] == raw_events[0]["candidate_sha256"] for e in raw_events)
    assert all(e["response_sha256"] and not e["response_truncated"] for e in raw_events)
    assert not workbench.calls
    assert item["state"]["review_errors"][f"2:{raw_events[0]['candidate_sha256']}"] == 3


def test_explicit_resume_review_reuses_same_candidate_and_preserves_error_history(rig):
    from director_v2.reviewed_workflow import review_candidate, sha
    engine, sid, store, model, workbench = rig
    store.set_authorization_mode(sid, "full_authorized")
    item = engine.ledger.read(sid)
    state = deepcopy(item["state"])
    state["instruction"] = "生成一部3镜15秒短片"
    engine.ledger.write(item, state, "test_mini_instruction")
    model.review_raw_sequence = [
        '{"verdict":"PASS","score":0.87,"issues":[],"reason":"ok","retry_scope":[]}',
        '{"verdict":"PASS","score":0.87,"issues":[],"reason":"ok","retry_scope":[]}',
        '{"verdict":"PASS","score":0.87,"issues":[],"reason":"ok","retry_scope":[]}',
    ]
    item = run(engine, sid)
    state = deepcopy(item["state"])
    state["script"] = "完整剧本内容"
    state["board"] = board(3)
    state["locks"]["script"] = {"sha256": sha(state["script"]), "at": "test", "actor": "director"}
    state["locks"]["board"] = {"sha256": sha(state["board"]), "at": "test", "actor": "director"}
    state["characters"] = {"苏棠": {"id": "existing-character", "kind": "image"}}
    state["step"] = 4
    state["error"] = "AUTO_RETRY_EXHAUSTED: 导演审核服务连续三次未能返回有效结论"
    state["status"] = "needs_director_attention"
    item = engine.ledger.write(item, state, "test_review_exhausted")
    # Make the persisted count represent the three prior attempts on this exact artifact.
    state = deepcopy(item["state"])
    candidate_sha = sha(review_candidate(state))
    key = f"4:{candidate_sha}"
    state["review_errors"][key] = 3
    state.setdefault("review_error_windows", {})[key] = 3
    item = engine.ledger.write(item, state, "test_review_counts")
    assert engine.recover(sid) is False
    assert engine.ledger.read(sid)["state"]["status"] == "needs_director_attention"
    prior_character_calls = len([c for c in workbench.calls if c[0] == "generate_image_batch" and c[1].get("asset_type") == "CHARACTER"])
    resumed = engine.ledger.resume_review(sid, item["revision"], candidate_sha, "授权恢复同一候选的自动审核")
    assert resumed["state"]["status"] == "running"
    assert resumed["state"]["review_errors"][key] == 3
    assert resumed["state"]["characters"]["苏棠"]["id"] == "existing-character"
    assert resumed["state"]["audit"][-2]["event"] == "human_resume_review"
    result = run(engine, sid)
    assert result["state"]["status"] == "review"
    assert result["state"]["locks"]["characters"]["sha256"] == sha(result["state"]["characters"])
    assert len([c for c in workbench.calls if c[0] == "generate_image_batch" and c[1].get("asset_type") == "CHARACTER"]) == prior_character_calls
    person_reviews = [e for e in result["state"]["audit"] if e.get("event") == "review_response_raw"
                      and e.get("step") == 4 and e.get("candidate_sha256") == candidate_sha]
    assert len(person_reviews) == 1


def test_director_qc_fail_regenerates_scope_then_passes_and_locks(rig):
    engine, sid, store, model, workbench = rig
    store.set_authorization_mode(sid, "full_authorized")
    model.review_sequence = ["FAIL", "PASS", "PASS", "PASS", "PASS"]
    item = run(engine, sid)
    script_reviews = [e for e in item["state"]["audit"] if e.get("event") == "director_review" and e.get("step") == 2]
    assert [event["passed"] for event in script_reviews] == [False, True]
    assert item["state"]["locks"]["script"]["actor"].startswith("导演Agent")
    assert item["state"]["review_retries"]["2"] == 1
    assert len([key for key in item["state"]["operations"] if key.startswith("author:2:")]) == 2


def test_review_service_retries_same_candidate_and_never_regenerates_on_review_error(rig):
    engine, sid, store, model, workbench = rig
    store.set_authorization_mode(sid, "full_authorized")
    model.review_error_count = 3
    item = run(engine, sid)
    assert item["state"]["status"] == "needs_director_attention"
    review_errors = [e for e in item["state"]["audit"] if e.get("event") == "auto_review_error"]
    assert len(review_errors) == 3
    assert len({e["candidate_sha256"] for e in review_errors}) == 1
    assert not [call for call in workbench.calls if call[0] == "submit_video"]
    assert item["state"]["review_retries"].get("2", 0) == 0


def test_agent_cannot_sign_chief_director_acceptance(rig):
    from director_v2.reviewed_workflow import AGENT_REVIEWER, review_candidate, sha
    engine, sid, store, _, _ = rig
    to_shot_review(engine, sid)
    item = approve(engine, sid)
    store.set_authorization_mode(sid, "full_authorized")
    evidence = {"candidate_sha256": sha(review_candidate(item["state"])), "method": "review", "summary": "内部复核"}
    with pytest.raises(ValueError, match="代签"):
        engine.ledger.review(sid, item["revision"], True, actor=AGENT_REVIEWER, evidence=evidence)
