"""Synthetic consecutive refusal regression; no production data or media calls."""
import asyncio
from copy import deepcopy
import json
from pathlib import Path
import threading
from types import SimpleNamespace

import pytest
from jsonschema import ValidationError
from director_v2.autonomous import AutonomousDirector
from director_v2.capabilities import DirectorCapabilities
from director_v2.evidence_contract import BINDING_FIELDS
from director_v2.rejection_guard import (
    CURRENT_RUN, RejectionGuard, RunScope, call_key, definitive_rejection,
    digest, encoded, guarded_call, run_scope,
)
from director_v2.skill_governance import ApprovalError, SkillStore
from director_v2.workbench import WorkbenchError

R12 = json.loads((Path(__file__).parent / "fixtures/rejection_guard/synthetic_refusals.json").read_text(encoding="utf-8-sig"))


def call(i=0, args=None, name="skills_read"):
    return {"id": f"call-{i}", "function": {"name": name,
             "arguments": json.dumps(args if args is not None else {"id": "managed:example-handbook"})}}


def archive_cap(tmp_path):
    # Reuse real file archiving without constructing any SQLite DB for pure tests.
    cap = object.__new__(DirectorCapabilities)
    cap.home, cap.lock = tmp_path, threading.RLock()
    return cap


def scope(run="run-one", sid="session", binding=None):
    return RunScope(run, sid, binding or deepcopy(R12["run_six_field_context"]), deepcopy(R12["six_field_sources"]))


class Dispatch:
    def __init__(self, outcome=None):
        self.calls = 0
        self.outcome = outcome or ApprovalError("managed_skill_disabled_or_unapproved:approval_missing")
    async def __call__(self):
        self.calls += 1
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        return deepcopy(self.outcome)


async def outcome(guard, invocation, dispatch):
    try:
        return await guard.execute(invocation, dispatch)
    except Exception as exc:
        return {"error": f"{type(exc).__name__}: {exc}"}


def test_synthetic_five_refusal_calls_dispatch_only_three(tmp_path):
    cap = archive_cap(tmp_path)
    guard = RejectionGuard(cap, scope(R12["run_id"], R12["session_id"]))
    dispatch = Dispatch()
    async def exercise():
        results = []
        for sample in R12["consecutive_rejected_calls"]:
            invocation = {"id": sample["tool_call_id"], "function": {
                "name": sample["tool"], "arguments": sample["arguments"]}}
            results.append(await outcome(guard, invocation, dispatch))
        return results
    results = asyncio.run(exercise())
    assert dispatch.calls == 3
    assert [r["error"] for r in results[:3]] == [s["error"] for s in R12["consecutive_rejected_calls"][:3]]
    assert results[2]["frozen"] and results[3]["executed"] is False and results[4]["executed"] is False
    report = results[2]["gap_report"]
    assert set(report["record"]["binding"]) == set(BINDING_FIELDS)
    assert report["record"]["binding"]["source_sha"] == R12["run_six_field_context"]["source_sha"]
    for field in ("shot_id", "script_version", "board_version", "predicate_id"):
        assert report["record"]["binding"][field] == "unknown"
    assert json.loads(report["record"]["binding"]["tool_version"]) == R12["run_six_field_context"]["tool_version"]
    assert report["quality"] == "unknown" and not report["contract_check"]["valid"]
    assert not report["contract_check"]["reusable"] and report["contract_check"]["receipt_matches"]
    assert report["binding_sources"]["source_sha"] == "synthetic fixture digest; not a production source or media hash"
    assert [a["receipt_sha256"] for a in report["record"]["values"]["attempts"]] == [
        s["receipt_content_sha256"] for s in R12["consecutive_rejected_calls"][:3]]
    evidence = results[2]["run_evidence"]
    assert digest(Path(evidence["path"]).read_text(encoding="utf-8")) == evidence["sha256"]
    assert json.loads(Path(evidence["path"]).read_text(encoding="utf-8")) == report


@pytest.mark.parametrize("changed", [
    {"id": "shared:legal-reference"}, {"id": "managed:example-handbook", "offset": 1},
    {"id": "managed:example-handbook", "file": "references/other.md"},
])
def test_parameter_change_resets_streak_before_freeze(tmp_path, changed):
    guard = RejectionGuard(archive_cap(tmp_path), scope()); dispatch = Dispatch()
    async def exercise():
        for args in (None, None, changed, None, None):
            result = await outcome(guard, call(dispatch.calls, args), dispatch)
            assert "gap_report" not in result
        return await outcome(guard, call(99), dispatch)
    result = asyncio.run(exercise())
    assert dispatch.calls == 6 and result["frozen"]


@pytest.mark.parametrize("other_outcome", [{"ok": True}, {"accepted": True}, {"unchanged": True},
                                         {"error": "TimeoutError: timed out", "accepted": False}])
def test_same_tool_success_or_ambiguous_outcome_breaks_streak(tmp_path, other_outcome):
    guard = RejectionGuard(archive_cap(tmp_path), scope()); refused = Dispatch(); other = Dispatch(other_outcome)
    async def exercise():
        for i in range(2): await outcome(guard, call(i), refused)
        await outcome(guard, call(2), other)
        for i in range(2):
            assert "gap_report" not in await outcome(guard, call(i+3), refused)
        return await outcome(guard, call(5), refused)
    assert asyncio.run(exercise())["frozen"]
    assert refused.calls == 5


@pytest.mark.parametrize("changed_outcome", [{"ok": True}, {"accepted": False, "error": "still refused"}])
def test_frozen_key_survives_changed_args_other_success_and_changed_call_ids(tmp_path, changed_outcome):
    guard = RejectionGuard(archive_cap(tmp_path), scope()); refused = Dispatch(); other = Dispatch(changed_outcome)
    async def exercise():
        for i in range(3): await outcome(guard, call(i), refused)
        await outcome(guard, call(3, {"id": "different"}), other)
        await outcome(guard, call(4, {}, name="project_state_read"), Dispatch({"ok": True}))
        return await outcome(guard, call("new-id"), refused)
    result = asyncio.run(exercise())
    assert refused.calls == 3 and result["executed"] is False and result["gap_report"]["attempts"] == 3


def test_other_tools_do_not_erase_repeat_refusal_streak(tmp_path):
    guard = RejectionGuard(archive_cap(tmp_path), scope()); refused = Dispatch()
    async def exercise():
        for i in range(3):
            result = await outcome(guard, call(i), refused)
            await outcome(guard, call(i+10, {}, "project_state_read"), Dispatch({"ok": True}))
        return result
    assert asyncio.run(exercise())["frozen"]


@pytest.mark.parametrize("a,b", [
    ('{"b":2,"a":1}', ' { "a" : 1, "b": 2 } '),
    ('{"id":"角色甲"}', '{"id":"\\u89d2\\u8272\\u7532"}'),
    ('{"nested":{"b":1,"a":[1,2]}}', '{"nested":{"a":[1,2],"b":1}}'),
])
def test_equivalent_json_normalizes_to_same_key(a, b):
    left, right = call(), call(99)
    left["function"]["arguments"], right["function"]["arguments"] = a, b
    assert call_key(left)[:2] == call_key(right)[:2]


@pytest.mark.parametrize("a,b", [({"a": True}, {"a": 1}), ({"a": 1}, {"a": 1.0}),
                                 ({"a": [1,2]}, {"a": [2,1]}), ({"a": "x"}, {"a": " x"}),
                                 ({"a": "é"}, {"a": "e\u0301"})])
def test_semantically_unproven_equivalence_is_not_guessed(a, b):
    assert call_key(call(args=a))[1] != call_key(call(args=b))[1]


@pytest.mark.parametrize("ambiguous", [
    {"error": "unknown"}, {"accepted": False, "error": "timeout"},
    {"accepted": False, "error": "x", "status": "unknown"},
    {"accepted": False, "error": "x", "receipt_type": "timed_out"},
    {"accepted": False, "error": "x", "submission_status": "pending"},
    {"accepted": False, "error": "x", "deferred": True},
    {"accepted": False, "error": "x", "unknown": True},
    {"accepted": False, "error": "原制作意图回执未知，须先对账"},
    {"accepted": False, "error": "UNCERTAIN: result"},
    {"status": "error"}, {"ok": False}, {"accepted": False},
])
def test_timeout_unknown_and_unspecified_errors_never_count(tmp_path, ambiguous):
    guard = RejectionGuard(archive_cap(tmp_path), scope()); dispatch = Dispatch(ambiguous)
    async def exercise():
        results = [await outcome(guard, call(i), dispatch) for i in range(5)]
        assert all("gap_report" not in result for result in results)
    asyncio.run(exercise())
    assert dispatch.calls == 5 and guard.state["streaks"] == {} and guard.state["frozen"] == {}


@pytest.mark.parametrize("error", [TimeoutError("late"), ConnectionError("disconnected"),
                                 OSError("transport receipt uncertain"), RuntimeError("unknown"), ValueError("unknown receipt")])
def test_ambiguous_exceptions_preserve_original_and_no_streak(tmp_path, error):
    guard = RejectionGuard(archive_cap(tmp_path), scope()); dispatch = Dispatch(error)
    async def exercise():
        for i in range(4):
            with pytest.raises(type(error), match=str(error)):
                await guard.execute(call(i), dispatch)
    asyncio.run(exercise())
    assert dispatch.calls == 4 and not guard.unavailable and not guard.state["frozen"]


@pytest.mark.parametrize("refusal", [ApprovalError("approval missing"), ValidationError("schema mismatch"),
                                     {"accepted": False, "error": "phase gate rejected"}])
def test_definitive_refusal_shapes_are_counted(tmp_path, refusal):
    guard = RejectionGuard(archive_cap(tmp_path), scope()); dispatch = Dispatch(refusal)
    async def exercise():
        return [await outcome(guard, call(i), dispatch) for i in range(4)]
    results = asyncio.run(exercise())
    assert dispatch.calls == 3 and results[2]["frozen"] and results[3]["executed"] is False


def test_zero_refusals_leave_no_freeze(tmp_path):
    guard = RejectionGuard(archive_cap(tmp_path), scope()); dispatch = Dispatch({"ok": True})
    async def exercise():
        for i in range(4): assert (await guard.execute(call(i), dispatch))["ok"]
    asyncio.run(exercise())
    assert dispatch.calls == 4 and guard.state["frozen"] == {}


def test_valid_synthetic_binding_has_unknown_quality_even_if_reusable(tmp_path):
    binding = dict(zip(BINDING_FIELDS, ["a"*64, "synthetic-shot", "synthetic-script", "synthetic-board", "synthetic-refusal", "synthetic-tool-v1"]))
    guard = RejectionGuard(archive_cap(tmp_path), scope(binding=binding)); dispatch = Dispatch()
    async def exercise():
        for i in range(3): result = await outcome(guard, call(i), dispatch)
        return result
    report = asyncio.run(exercise())["gap_report"]
    assert report["contract_check"]["valid"] and report["contract_check"]["reusable"]
    assert report["quality"] == "unknown" and not report["contract_check"]["overall_passed"]
    assert not report["contract_check"]["execution_verified"] and not report["contract_check"]["production_gate_enabled"]


def test_freeze_survives_new_guard_instance_and_same_run_restart(tmp_path):
    cap = archive_cap(tmp_path); dispatch = Dispatch()
    async def exercise():
        for i in range(5):
            guard = RejectionGuard(cap, scope())
            result = await outcome(guard, call(i), dispatch)
        return result
    assert asyncio.run(exercise())["executed"] is False and dispatch.calls == 3


@pytest.mark.parametrize("next_scope", [scope("different-run"), scope(sid="different-session")])
def test_freeze_does_not_leak_to_new_runs_or_sessions(tmp_path, next_scope):
    cap = archive_cap(tmp_path); dispatch = Dispatch()
    async def exercise():
        guard = RejectionGuard(cap, scope())
        for i in range(3): await outcome(guard, call(i), dispatch)
        other = RejectionGuard(cap, next_scope)
        return await outcome(other, call(4), dispatch)
    assert "gap_report" not in asyncio.run(exercise()) and dispatch.calls == 4


def test_concurrent_identical_calls_only_three_are_dispatched(tmp_path):
    guard = RejectionGuard(archive_cap(tmp_path), scope()); dispatch = Dispatch()
    async def exercise():
        return await asyncio.gather(*(outcome(guard, call(i), dispatch) for i in range(12)))
    results = asyncio.run(exercise())
    assert dispatch.calls == 3 and sum(r.get("executed") is False for r in results) == 9


def test_two_guard_instances_os_lock_contends_without_dispatch_or_rejection(tmp_path):
    cap = archive_cap(tmp_path); one, two = RejectionGuard(cap, scope()), RejectionGuard(cap, scope())
    dispatch = Dispatch()
    async def exercise():
        with one._process_lock() as acquired:
            assert acquired
            busy = await two.execute(call(0), dispatch)
            assert busy["deferred"] and busy["executed"] is False
            assert not definitive_rejection(busy) and not two.state["streaks"]
        return await outcome(two, call(1), dispatch)
    result = asyncio.run(exercise())
    assert dispatch.calls == 1 and result["error"].startswith("ApprovalError:")


def test_interrupted_dispatch_is_unknown_on_restart_not_reissued(tmp_path):
    cap = archive_cap(tmp_path); dispatch = Dispatch(asyncio.CancelledError())
    async def exercise():
        guard = RejectionGuard(cap, scope())
        with pytest.raises(asyncio.CancelledError): await guard.execute(call(0), dispatch)
        restarted = RejectionGuard(cap, scope())
        result = await restarted.execute(call(1), dispatch)
        assert result["unknown"] and result["executed"] is False and not definitive_rejection(result)
        assert not restarted.state["streaks"] and not restarted.state["frozen"]
        legal_other = Dispatch({"ok": True})
        assert (await restarted.execute(call(2, {}, "project_state_read"), legal_other))["ok"]
    asyncio.run(exercise())
    assert dispatch.calls == 1


def test_corrupt_state_fails_closed_before_dispatch(tmp_path):
    cap = archive_cap(tmp_path); guard = RejectionGuard(cap, scope()); dispatch = Dispatch()
    async def exercise():
        await outcome(guard, call(0), dispatch)
        label = digest(guard.archive_key)[:8]
        p = next(cap.record_root("session").glob(label+"-*.json"))
        p.write_text("corrupted", encoding="utf-8")
        return await RejectionGuard(cap, scope()).execute(call(1), dispatch)
    result = asyncio.run(exercise())
    assert dispatch.calls == 1 and result["error"] == "rejection_guard_state_unavailable"


def test_archive_failure_before_dispatch_is_explicit_and_no_call(tmp_path, monkeypatch):
    cap = archive_cap(tmp_path); guard = RejectionGuard(cap, scope()); dispatch = Dispatch()
    def denied(*args): raise PermissionError("offline injected archive denial")
    monkeypatch.setattr(cap, "archive_result", denied)
    result = asyncio.run(guard.execute(call(), dispatch))
    assert dispatch.calls == 0 and result["executed"] is False and result["error"] == "rejection_guard_state_unavailable"


def test_actual_skill_gate_still_refuses_without_approval_and_no_fourth_read(tmp_path, monkeypatch):
    cap = DirectorCapabilities(tmp_path, shared_roots=[])
    cap.manage("write", "example-handbook", content="---\nname: example-handbook\ndescription: synthetic disabled fixture\nversion: 1\n---\nNot an approved Skill.\n")
    original = SkillStore._read; reads = []
    def traced(self, *args):
        reads.append(args)
        return original(self, *args)
    monkeypatch.setattr(SkillStore, "_read", traced)
    host = object.__new__(AutonomousDirector); host.capabilities = cap
    async def exercise():
        with run_scope("gate-run", "session"):
            results = []
            for i in range(5):
                try: result = await host._invoke_chat("session", call(i), {}, capability_chat=True)
                except ApprovalError as exc: result = {"error": "ApprovalError: " + str(exc)}
                results.append(result)
        return results
    results = asyncio.run(exercise())
    assert len(reads) == 3 and results[2]["frozen"] and results[3]["executed"] is False
    assert all(r["error"].startswith("ApprovalError:") for r in results[:3])
    with cap.db() as db:
        assert db.execute("SELECT COUNT(*) FROM skill_activations").fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM skill_reads").fetchone()[0] == 0
        assert db.execute("SELECT enabled FROM skill_flags").fetchone()[0] == 0
    assert not (tmp_path/"director-skill-approvals").exists()


def test_production_invoke_uses_guard_before_existing_admission(tmp_path):
    cap = archive_cap(tmp_path); host = object.__new__(AutonomousDirector); host.capabilities = cap
    host.store = SimpleNamespace(get=lambda root: {"session_id": "session", "phase": "planning"})
    dispatch = Dispatch()
    host._invoke_admitted = lambda *args: dispatch()
    async def exercise():
        results = []
        for i in range(5):
            try: r = await host.invoke("project-run", call(i), {})
            except ApprovalError as exc: r = {"error": str(exc)}
            results.append(r)
        return results
    results = asyncio.run(exercise())
    assert dispatch.calls == 3 and results[-1]["executed"] is False
    assert results[-1]["gap_report"]["run_id"] == "project-run"


def test_production_does_not_inherit_api_chat_freeze(tmp_path):
    host = object.__new__(AutonomousDirector); host.capabilities = archive_cap(tmp_path)
    dispatch = Dispatch()
    async def exercise():
        with run_scope("api-run", "session"):
            for i in range(3):
                try: await guarded_call(host, "session", call(i), dispatch)
                except ApprovalError: pass
            with pytest.raises(ApprovalError):
                await guarded_call(host, "session", call(4), dispatch, root_id="production-root")
    asyncio.run(exercise())
    assert dispatch.calls == 4


def test_scope_cleanup_and_host_message_hash_distinguish_original_file():
    assert CURRENT_RUN.get() is None
    with run_scope("api-run", "session", message="host request") as active:
        assert active.binding["source_sha"] == digest("host request")
        assert active.binding["source_sha"] != R12["run_six_field_context"]["source_sha"]
        assert active.binding["tool_version"] == "unknown"
        assert "not original file or media SHA" in active.sources["source_sha"]
    assert CURRENT_RUN.get() is None


def test_api_chat_function_passes_actual_run_id_and_dialogue_gets_gap_report(tmp_path, monkeypatch):
    # Execute the actual nested route function, without a web app/server or a
    # substitute FastAPI. HTTP validation/serialization remains an A boundary.
    import ast
    import uuid
    from director_v2.service import DirectorService
    from director_v2.task_store import TaskStore
    invocation_count = []; seen_reports = []
    async def understand(*args): return {"execute": False}
    async def choose(self, sid, catalog, capability_chat=False):
        hist = self.store.history(sid)
        results = [json.loads(m["content"]) for m in hist if m.get("role") == "tool"]
        seen_reports.extend(r["gap_report"] for r in results if "gap_report" in r)
        if len(results) >= 5: return {"role": "assistant", "content": "Use another lawful path."}
        return {"role": "assistant", "content": "", "tool_calls": [call(len(results))]}
    async def refuse(self, sid, name, args):
        invocation_count.append((sid, name, args))
        raise ApprovalError("managed_skill_disabled_or_unapproved:approval_missing")
    monkeypatch.setattr(AutonomousDirector, "understand", understand)
    monkeypatch.setattr(AutonomousDirector, "choice", choose)
    monkeypatch.setattr(AutonomousDirector, "_call_capability", refuse)
    kernel = SimpleNamespace(director_turn=lambda *args: None, close=lambda: None)
    store = TaskStore(tmp_path/"isolated-tasks.db")
    async def busy(): return False
    host = AutonomousDirector(DirectorService(store, kernel, SimpleNamespace()), asyncio.Lock(), busy)
    async def process_chat(body, progress):
        reply = await host.discuss(body.session_id, body.message, progress)
        return {"text": reply.text}
    api_source = Path(__file__).parents[1]/"director_v2/api.py"
    tree = ast.parse(api_source.read_text(encoding="utf-8"))
    create = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "create_app")
    chat = deepcopy(next(n for n in create.body if isinstance(n, ast.AsyncFunctionDef) and n.name == "chat"))
    call_stmt=next(node for node in ast.walk(chat) if isinstance(node,ast.Assign) and any(
        isinstance(target,ast.Name) and target.id=="result" for target in node.targets) and isinstance(node.value,ast.Await)
        and isinstance(node.value.value,ast.Call) and isinstance(node.value.value.func,ast.Name)
        and node.value.value.func.id=="process_chat")
    call_stmt.value.value.args=[ast.Name(id="body",ctx=ast.Load()),ast.Name(id="progress",ctx=ast.Load())]
    chat.decorator_list = []
    chat.body = [node for node in chat.body if not (isinstance(node,ast.Nonlocal) and "active_chat_requests" in node.names)]
    chat.body = [node for node in chat.body if not (isinstance(node,ast.AugAssign) and isinstance(node.target,ast.Name) and node.target.id=="active_chat_requests")]
    # Remove only the request counter. Dropping its enclosing try/finally also
    # dropped process_chat itself, so the old test never exercised the route.
    class RemoveCounter(ast.NodeTransformer):
        def visit_AugAssign(self, node):
            if isinstance(node.target, ast.Name) and node.target.id == "active_chat_requests":
                return ast.copy_location(ast.Pass(), node)
            return node
    chat = RemoveCounter().visit(chat)
    chat.body = [node for node in chat.body if not (isinstance(node,ast.Expr) and isinstance(node.value,ast.Call)
        and isinstance(node.value.func,ast.Attribute) and node.value.func.attr in {"start_run","finish_run"})]
    chat.body = [node for node in chat.body if not (isinstance(node,ast.If) and isinstance(node.test,ast.Call)
        and isinstance(node.test.func,ast.Attribute) and node.test.func.attr=="is_set")]
    chat.body = [node for node in chat.body if not (isinstance(node,ast.Expr) and isinstance(node.value,ast.Call)
        and isinstance(node.value.func,ast.Name) and node.value.func.id=="progress")]
    chat.args.args[0].annotation = None
    module = ast.fix_missing_locations(ast.Module(body=[chat], type_ignores=[]))
    namespace = {"store": store, "uuid": uuid, "process_chat": process_chat, "run_scope": run_scope,"asdict":lambda value:value,
                 "active_chat_requests":0,"restart_requested":SimpleNamespace(is_set=lambda:False),
                 "HTTPException":RuntimeError,"progress":lambda *args:None}
    async def begin_run(*args):pass
    store.start_run=lambda *args:None
    store.run_step=lambda *args:None
    exec(compile(module, str(api_source), "exec"), namespace)
    body = SimpleNamespace(session_id="session", message="讨论技能缺口", run_id="12345678-1234-5678-1234-567812345678")
    result = asyncio.run(namespace["chat"](body))
    assert isinstance(result, dict) and result.get("text")
    assert len(invocation_count) == 3 and seen_reports
    assert all(r["run_id"] == "12345678-1234-5678-1234-567812345678" for r in seen_reports)
    assert seen_reports[0]["record"]["binding"]["source_sha"] == digest("讨论技能缺口")


def test_dialogue_finish_retains_gap_facts_without_enabling_tools(tmp_path):
    cap = archive_cap(tmp_path); host = object.__new__(AutonomousDirector); host.capabilities = cap
    hist = [{"role": "user", "content": "discuss"}]; seen = []
    host.store = SimpleNamespace(history=lambda sid: hist)
    host.model_lock = asyncio.Lock()
    async def busy(): return False
    host.busy = busy; host.memory = SimpleNamespace(context=lambda *args, **kwargs: "")
    def turn(sid, messages, context, tools, **kwargs):
        seen.append((context, tools));return {"role": "assistant", "content": "Missing approval; choose a lawful alternative."}
    host.kernel = SimpleNamespace(director_turn=turn, _last_finish_reason=None)
    host.append = lambda sid, message: hist.append(message)
    dispatch = Dispatch()
    async def exercise():
        with run_scope("finish-run", "session"):
            for i in range(3):
                try: payload = await guarded_call(host, "session", call(i), dispatch)
                except ApprovalError as exc: payload = {"error": str(exc)}
                hist.append({"role": "tool", "content": json.dumps(payload)})
            await host.finish_dialogue("session")
    asyncio.run(exercise())
    assert "finish-run" in seen[0][0] and "approval_missing" in seen[0][0]
    assert seen[0][1] == []


@pytest.mark.parametrize("detail,counted", [
    ('{"accepted":false,"error":"admission denied"}', True),
    ('{"accepted":false,"error":"timeout"}', False),
    ('{"accepted":false,"error":"x","status":"unknown"}', False),
    ('{"error":"tool failed after execution"}', False),
    ('ReadTimeout: timed out', False),
    ('Director Workbench returned HTTP 400: ambiguous text', False),
])
def test_mcp_errors_require_explicit_definitive_denial(detail, counted):
    error = WorkbenchError(detail)
    assert definitive_rejection({"error": str(error)}, error) is counted
    error.__cause__ = RuntimeError("transport ExceptionGroup")
    assert not definitive_rejection({"error": str(error)}, error)


def test_skill_cas_conflict_is_definitive_but_plain_value_error_is_not():
    error = ValueError("Skill revision conflict; read its current hash and merge before updating")
    assert definitive_rejection({"error": str(error)}, error)
    assert not definitive_rejection({"error": "failed"}, ValueError("receipt parse failed"))


def test_invalid_parameter_json_refused_but_valid_input_remote_parse_unknown(tmp_path):
    cap = archive_cap(tmp_path); guard = RejectionGuard(cap, scope()); dispatch = Dispatch(json.JSONDecodeError("bad", "{", 1))
    invocation = call(); invocation["function"]["arguments"] = "{"
    async def exercise():
        for i in range(3):
            invocation["id"] = f"bad-{i}"
            result = await outcome(guard, invocation, dispatch)
        assert result["frozen"]
        valid_guard = RejectionGuard(cap, scope("different-run"))
        for i in range(4): await outcome(valid_guard, call(i), dispatch)
        assert not valid_guard.state["streaks"] and not valid_guard.state["frozen"]
    asyncio.run(exercise())
    assert dispatch.calls == 7


def test_two_independent_guards_share_journal_and_do_not_emit_fourth(tmp_path):
    cap = archive_cap(tmp_path); guards = [RejectionGuard(cap, scope()), RejectionGuard(cap, scope())]; dispatch = Dispatch()
    async def exercise():
        for i in range(6):
            result = await outcome(guards[i%2], call(i), dispatch)
        return result
    assert asyncio.run(exercise())["executed"] is False and dispatch.calls == 3


def test_production_run_returns_report_to_agent_without_false_delivery(tmp_path, monkeypatch):
    cap = archive_cap(tmp_path); cap.project_read = lambda sid: {"state": {}, "revision": 0}
    host = object.__new__(AutonomousDirector); host.capabilities = cap
    history = []; root = {"session_id": "session", "task_id": "project-root", "phase": "planning", "result": {"goal_kind": "project"}}
    host.store = SimpleNamespace(get=lambda task: root, history=lambda sid: history, list=lambda sid: [])
    host.append = lambda sid, message: history.append(message)
    def update(task, phase=None, **fields):
        root["phase"] = phase or root["phase"]; root["result"].update(fields); return root
    host.update = update
    async def tools(): return {}
    host.workbench = SimpleNamespace(tools=tools)
    host.reliability = SimpleNamespace(check_delivery=lambda *args: {"passed": False, "gaps": ["No actual production delivery"]})
    async def no_advance(*args): return False
    monkeypatch.setattr("director_v2.autonomous.advance_production", no_advance)
    monkeypatch.setattr("director_v2.workflow_evidence.review_work_queue", lambda *args: [])
    dispatch = Dispatch(); host._invoke_admitted = lambda *args: dispatch()
    choices = []
    async def choose(*args):
        choices.append([json.loads(m["content"]) for m in history if m.get("role") == "tool"])
        if len(choices) == 1: return {"role": "assistant", "tool_calls": [call(i) for i in range(5)]}
        return {"role": "assistant", "content": "Incomplete; plan another lawful path."}
    host.choice = choose
    asyncio.run(host.run("project-root"))
    assert dispatch.calls == 3 and choices[1][2]["gap_report"]["run_id"] == "project-root"
    assert choices[1][3]["executed"] is False and choices[1][4]["executed"] is False
    assert root["phase"] in {"awaiting_system_evidence","failed"}
    assert not root["result"].get("delivery_validation",{}).get("passed")


def test_legacy_begin_query_loop_also_freezes(tmp_path):
    cap = archive_cap(tmp_path); host = object.__new__(AutonomousDirector); host.capabilities = cap
    history = []; host.store = SimpleNamespace(list=lambda sid: [], history=lambda sid: history)
    host.session_locks = {}; host.kernel = SimpleNamespace()
    host.service = SimpleNamespace(_episode_anchor=lambda sid: None)
    host.append = lambda sid, message: history.append(message)
    async def tools(): return {}
    host.workbench = SimpleNamespace(tools=tools)
    dispatch = Dispatch()
    host._call_capability = lambda *args: dispatch()
    choices = []
    async def choose(*args):
        choices.append(True)
        if len(choices) <= 5: return {"role": "assistant", "tool_calls": [call(len(choices))]}
        return {"role": "assistant", "content": "Use another legal path"}
    host.choice = choose
    result = asyncio.run(host.begin("session", "讨论影片节奏", lambda text: None))
    assert result.route == "chat" and dispatch.calls == 3
    tool_results = [json.loads(m["content"]) for m in history if m.get("role") == "tool"]
    assert tool_results[2]["frozen"] and tool_results[3]["executed"] is False
