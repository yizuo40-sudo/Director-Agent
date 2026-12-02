import json
import asyncio
from types import SimpleNamespace

from director_v2.autonomous import (AutonomousDirector, record_character_candidate,
                                    successful_character_finalize, mark_failed_character_source)


class FakeStore:
    def __init__(self, result, history=None):
        self.result = result
        self.messages = list(history or [])

    def get(self, _task_id):
        return {"session_id": "sid", "instruction": "make the film", "result": self.result}

    def history(self, _sid):
        return list(self.messages)


class FakeCapabilities:
    def __init__(self, state):
        self.state = state

    def project_read(self, _sid):
        return {"revision": 5, "state": self.state}


def pair(action, args, result, call_id="c1", host_metadata=None):
    call = {"id": call_id, "type": "function", "function": {
        "name": "handoff_character_grid", "arguments": json.dumps({"action": action, **args})}}
    if host_metadata:
        call["host_metadata"] = host_metadata
    return [
        {"role": "assistant", "content": "", "tool_calls": [call]},
        {"role": "tool", "name": "handoff_character_grid", "tool_call_id": call_id,
         "content": json.dumps(result)},
    ]


def director(state, result, history=None):
    obj = object.__new__(AutonomousDirector)
    obj.store = FakeStore(result, history)
    obj.capabilities = FakeCapabilities(state)
    obj.kernel = SimpleNamespace(plan=lambda *a, **k: (_ for _ in ()).throw(AssertionError("planner must not run")))
    obj.workbench = SimpleNamespace(image=lambda *_: None)
    obj.update = lambda *_a, **_k: None
    return obj


def inputs():
    state = {
        "stage": "characters", "revision": 5,
        "script": {"checkpoint": {"sha256": "a" * 64}, "text": "locked script"},
        "cast": [{"name": "Chen Mo", "display_name": "陈默", "profile": "35岁男性"}],
        "npc_cast": [], "shots": [{"characters": ["Chen Mo"]}],
    }
    result = {"character_sheet_progress": [{"role_name": "Chen Mo", "asset_ids": ["source123"], "tool_call_id": "gen1"}]}
    return state, result


def test_handoff_inspect_is_host_selected_without_planner():
    state, result = inputs()
    obj = director(state, result)
    answer = asyncio.run(obj.character_stage_call("task", {"handoff_character_grid": object()}))
    call = answer["tool_calls"][0]
    args = json.loads(call["function"]["arguments"])
    assert call["function"]["name"] == "handoff_character_grid"
    assert args["action"] == "inspect"
    assert args["asset_id"] == "source123"
    assert args["context"]["predicate_id"] == "unknown"


def test_handoff_split_reuses_inspect_sha_and_fixed_slots():
    state, result = inputs()
    inspect = {"asset_id": "source123", "expected_source_sha": "b" * 64,
               "binding": {"source_sha": "b" * 64, "shot_id": "W01", "script_version": "v1_" + "a" * 64,
                           "board_version": "W01", "predicate_id": "p1", "tool_version": "tool@1"}}
    history = pair("inspect", {"asset_id": "source123"}, inspect)
    obj = director(state, result, history)
    answer = asyncio.run(obj.character_stage_call("task", {"handoff_character_grid": object()}))
    args = json.loads(answer["tool_calls"][0]["function"]["arguments"])
    assert args["action"] == "split"
    assert args["expected_source_sha"] == "b" * 64
    assert args["context"] == {"shot_id": "W01", "script_version": "v1_" + "a" * 64,
                               "board_version": "W01", "predicate_id": "p1"}
    assert len(args["slots"]) == 9


def split_result():
    context = {"shot_id": "W01", "script_version": "v1_" + "a" * 64,
               "board_version": "W01", "predicate_id": "p1"}
    slots = [{"slot": f"s{i}", "category": "face", "asset_id": f"crop{i}",
              "binding": {"source_sha": f"{i:064x}", **context, "tool_version": "tool@1"}}
             for i in range(1, 10)]
    return {"handoff_id": "c" * 64, "intent": {"context": context}, "slots": slots}


def test_handoff_visual_review_builds_bound_finalize_call():
    state, result = inputs()
    split = split_result()
    history = pair("split", {"asset_id": "source123"}, split,
                   host_metadata={"handoff_manifest_refreshed": True})
    obj = director(state, result, history)
    async def image(asset_id):
        return (asset_id.encode(), "image/png")
    obj.workbench.image = image
    obj.kernel.director_turn = lambda *_a, **_k: {"content": json.dumps({"identity_mark_status": "pass",
        "identity_mark_summary": "左手腕月牙胎记可见且与锁定描述一致。", "reviews": [
        {"slot": f"s{i}", "status": "pass", "summary": f"同一角色的第{i}格身份与参考图相符。"}
        for i in range(1, 10)]})}
    answer = asyncio.run(obj.character_stage_call("task", {"handoff_character_grid": object()}))
    call = answer["tool_calls"][0]
    args = json.loads(call["function"]["arguments"])
    assert args["action"] == "finalize"
    assert args["handoff_id"] == "c" * 64
    assert args["reviews"][0]["binding"] == split["slots"][0]["binding"]
    assert all(review["status"] == "pass" for review in args["reviews"])
    assert call["host_metadata"]["role_name"] == "Chen Mo"


def test_handoff_invalid_vision_output_fails_closed_as_unknown():
    state, result = inputs()
    split = split_result()
    history = pair("split", {"asset_id": "source123"}, split,
                   host_metadata={"handoff_manifest_refreshed": True})
    obj = director(state, result, history)
    async def image(asset_id):
        return (asset_id.encode(), "image/png")
    obj.workbench.image = image
    obj.kernel.director_turn = lambda *_a, **_k: {"content": "not json"}
    answer = asyncio.run(obj.character_stage_call("task", {"handoff_character_grid": object()}))
    args = json.loads(answer["tool_calls"][0]["function"]["arguments"])
    assert args["action"] == "finalize"
    assert all(review["status"] == "unknown" for review in args["reviews"])
    assert all(len(review["summary"]) >= 12 for review in args["reviews"])


def test_future_role_requires_mark_and_counterpart_evidence():
    state, result = inputs()
    state["cast"][0]["asset_id"] = "chen-approved"
    state["cast"].append({"name": "Lao Chen", "display_name": "老陈", "profile": "65岁未来版本"})
    result["character_sheet_progress"].append({"role_name": "Lao Chen", "asset_ids": ["source-lao"], "tool_call_id": "gen2"})
    split = split_result()
    history = pair("split", {"asset_id": "source-lao"}, split,
                   host_metadata={"handoff_manifest_refreshed": True})
    obj = director(state, result, history)
    image_ids = []
    async def image(asset_id):
        image_ids.append(asset_id)
        return (asset_id.encode(), "image/png")
    obj.workbench.image = image
    obj.kernel.director_turn = lambda *_a, **_k: {"content": json.dumps({
        "identity_mark_status": "pass", "identity_mark_summary": "左手腕月牙胎记清楚可见且与要求相符。",
        "counterpart_status": "unknown", "counterpart_summary": "与陈默是否为同一人无法可靠确认。",
        "reviews": [{"slot": f"s{i}", "status": "pass", "summary": f"第{i}格与老陈参考图身份相符。"} for i in range(1, 10)]})}
    answer = asyncio.run(obj.character_stage_call("task", {"handoff_character_grid": object()}))
    args = json.loads(answer["tool_calls"][0]["function"]["arguments"])
    assert "chen-approved" in image_ids
    assert args["reviews"][0]["status"] == "unknown"
    assert "年龄版本身份关系" in args["reviews"][0]["summary"]


def test_character_finalize_receipt_without_accepted_true_is_success():
    args = {"action": "finalize", "handoff_id": "c" * 64,
            "reviews": [{"slot": f"s{i}", "status": "pass", "summary": "该格人物身份特征与项目参考一致。"}
                        for i in range(1, 10)]}
    receipt = {"handoff_id": "c" * 64, "package_id": "package-123",
               "checks": {"structure": "pass", "identity": "pass"}}
    assert successful_character_finalize(args, receipt)
    assert not successful_character_finalize(args, {**receipt, "package_id": None})
    assert not successful_character_finalize(args, {**receipt, "checks": {"structure": "pass", "identity": "unknown"}})
    assert not successful_character_finalize(args, {**receipt, "accepted": False})


def test_character_handoff_reuses_durable_successful_finalize_without_revision():
    state, result = inputs()
    split = split_result()
    history = pair("split", {"asset_id": "source123"}, split, "split-call")
    reviews = [{"slot": slot["slot"], "status": "pass", "summary": "该格人物身份特征与项目参考一致。",
                "binding": slot["binding"]} for slot in split["slots"]]
    finalize_args = {"action": "finalize", "handoff_id": split["handoff_id"],
                     "context": split["intent"]["context"], "name": "陈默", "reviews": reviews}
    receipt = {"handoff_id": split["handoff_id"], "package_id": "package-123",
               "checks": {"structure": "pass", "identity": "pass"}}
    history += pair("finalize", {k: v for k, v in finalize_args.items() if k != "action"},
                    receipt, "finalize-call", {"role_name": "Chen Mo", "reference_asset_id": "crop1",
                                                "review_statuses": {f"s{i}": "pass" for i in range(1, 10)}})
    obj = director(state, result, history)
    answer = asyncio.run(obj.character_stage_call("task", {"handoff_character_grid": object()}))
    call = answer["tool_calls"][0]
    assert json.loads(call["function"]["arguments"]) == finalize_args
    assert call["host_metadata"]["role_name"] == "Chen Mo"
    assert call["host_metadata"]["reference_asset_id"] == "crop1"


def test_stale_split_receipt_is_refreshed_before_visual_review():
    state, result = inputs()
    split = split_result()
    split["slots"][3]["asset_id"] = "stale-crop-id"
    history = pair("split", {"asset_id": "source123"}, split, "old-split")
    obj = director(state, result, history)
    answer = asyncio.run(obj.character_stage_call("task", {"handoff_character_grid": object()}))
    call = answer["tool_calls"][0]
    assert json.loads(call["function"]["arguments"])["action"] == "split"
    assert call["host_metadata"]["handoff_manifest_refreshed"] is True
    assert call["host_metadata"]["role_name"] == "Chen Mo"


def test_character_with_unavailable_grid_can_be_regenerated():
    state, result = inputs()
    result["character_sheet_progress"][0]["status"] = "needs_regeneration"
    obj = director(state, result)
    planned = {}
    def plan(_sid, instruction, _tool, *_args, **_kwargs):
        planned["instruction"] = instruction
        return {"name": "陈默", "prompt": "complete nine-cell character sheet"}
    obj.kernel.plan = plan
    answer = asyncio.run(obj.character_stage_call("task", {"generate_character_sheet": object()}))
    call = answer["tool_calls"][0]
    assert call["function"]["name"] == "generate_character_sheet"
    assert "不得留空白格、纯色格或裁切失败格" in planned["instruction"]


def test_regeneration_supersedes_old_candidate_without_erasing_history():
    old = {"role_name": "Lao Chen", "asset_ids": ["old-grid"],
           "status": "needs_regeneration", "regeneration_reason": "blank s9"}
    rows = record_character_candidate([old], "Lao Chen", ["new-grid"], "new-call")
    assert rows[0]["status"] == "superseded"
    assert rows[0]["regeneration_reason"] == "blank s9"
    assert rows[1] == {"role_name": "Lao Chen", "asset_ids": ["new-grid"],
                       "status": "candidate", "tool_call_id": "new-call"}


def test_handoff_selects_latest_candidate_instead_of_old_failed_board():
    state, result = inputs()
    state["cast"][0]["asset_id"] = "chen-approved"
    state["cast"].append({"name": "Lao Chen", "display_name": "老陈", "profile": "65岁未来版本"})
    result["character_sheet_progress"] = [
        {"role_name": "Lao Chen", "asset_ids": ["old-grid"], "tool_call_id": "old-call",
         "status": "needs_regeneration"},
        {"role_name": "Lao Chen", "asset_ids": ["new-grid"], "tool_call_id": "new-call",
         "status": "candidate"},
    ]
    obj = director(state, result)
    answer = asyncio.run(obj.character_stage_call("task", {"handoff_character_grid": object()}))
    args = json.loads(answer["tool_calls"][0]["function"]["arguments"])
    assert args["action"] == "inspect"
    assert args["asset_id"] == "new-grid"


def test_missing_crop_marks_only_its_source_attempt_not_newer_candidate():
    progress = [
        {"role_name": "Lao Chen", "asset_ids": ["old-grid"], "status": "needs_regeneration"},
        {"role_name": "Lao Chen", "asset_ids": ["new-grid"], "status": "candidate"},
    ]
    rows, changed = mark_failed_character_source(progress, "Lao Chen", "old-grid", "Asset not found: crop-9")
    assert changed
    assert rows[0]["status"] == "needs_regeneration"
    assert rows[1]["status"] == "candidate"
