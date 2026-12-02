import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from director_v2.service import DirectorService
from director_v2.task_store import TaskStore, TransitionError
from director_v2.workbench import ToolSpec


class FakeKernel:
    def __init__(self, args=None):
        self.args = args or {"prompt": "a cinematic portrait"}
        self.chat_calls = 0
        self.plan_calls = 0

    def complete(self, session_id, message, system=""):
        self.chat_calls += 1
        return "We can discuss the shot."

    def plan(self, session_id, instruction, tool, task_id=None, expected_count=1):
        self.plan_calls += 1
        return self.args


class FakeWorkbench:
    def __init__(self, result=None, error=None):
        self.result = result or {"job_id": "job-1", "status": "queued"}
        self.error = error
        self.job_results = {}
        self.calls = []
        self.catalog_reads = 0

    async def tools(self):
        self.catalog_reads += 1
        return {
            "generate_image_batch": ToolSpec("generate_image_batch", "Make image", {
                "type": "object", "properties": {
                    "prompt": {"type": "string"},
                    "asset_type": {"type": "string", "enum": ["CHARACTER", "SCENE"]},
                    "scene_layout_mode": {"type": "string", "enum": ["reference_sheet", "single_frame"]},
                },
                "required": ["prompt"], "additionalProperties": False,
            }),
            "generate_character_sheet": ToolSpec("generate_character_sheet", "Make character card", {
                "type": "object", "properties": {
                    "prompt": {"type": "string"},
                    "client_operation_id": {"type": "string"},
                    "reference_asset_ids": {"type": "array", "items": {"type": "string"}},
                    "resolution": {"type": "string", "enum": ["720p", "1080p"]},
                    "wait_minutes": {"type": "integer"},
                },
                "required": ["prompt"], "additionalProperties": False,
            }),
            "get_job": ToolSpec("get_job", "Read job", {
                "type": "object", "properties": {"prompt_id": {"type": "string"}},
                "required": ["prompt_id"],
            }),
        }

    async def call(self, name, args):
        self.calls.append((name, args))
        if self.error:
            raise self.error
        if name == "get_job" and args.get("prompt_id") in self.job_results:
            return self.job_results[args["prompt_id"]]
        return self.result


@pytest.fixture
def setup(tmp_path):
    store = TaskStore(tmp_path / "tasks.db")
    kernel = FakeKernel()
    workbench = FakeWorkbench()
    return store, kernel, workbench, DirectorService(store, kernel, workbench)


def test_nonproduction_does_not_open_workbench(setup):
    _, kernel, wb, service = setup
    for text in ("不要生成图片", "如何生成图片？", "我想做一部短片"):
        reply = asyncio.run(service.handle("s", text))
        assert reply.route == "chat"
    assert kernel.chat_calls == 3
    assert kernel.plan_calls == 0
    assert wb.catalog_reads == 0
    assert wb.calls == []


def test_submit_once_with_same_idempotency_key(setup):
    store, kernel, wb, service = setup
    first = asyncio.run(service.handle("s", "请生成一张图片", "request-1"))
    second = asyncio.run(service.handle("s", "请生成一张图片", "request-1"))
    assert first.task["task_id"] == second.task["task_id"]
    assert first.task["phase"] == "submitted"
    submitted = [call for call in wb.calls if call[0] == "generate_image_batch"]
    assert len(submitted) == 1
    assert "a cinematic portrait" in submitted[0][1]['prompt']
    assert len(store.events(first.task["task_id"])) >= 4


def test_same_instruction_can_run_again_after_dedup_window(setup):
    store, _, wb, service = setup
    first = service.admit_media("s", "请生成一张图片")
    stale = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
    with store._db() as db:
        db.execute("UPDATE tasks SET created_at=? WHERE task_id=?", (stale, first["task_id"]))
    second = service.admit_media("s", "请生成一张图片")
    assert second["task_id"] != first["task_id"]
    assert service.admit_media("s", "请生成一张图片")["task_id"] == second["task_id"]
    assert wb.calls == []


def test_uncertain_submit_never_retries(setup):
    store, _, wb, service = setup
    wb.error = TimeoutError("response lost")
    first = asyncio.run(service.handle("s", "请生成一张图片", "request-2"))
    assert first.task["phase"] == "recovering"
    second = asyncio.run(service.handle("s", "请生成一张图片", "request-2"))
    assert second.task["phase"] == "recovering"
    assert len(wb.calls) == 1
    assert TaskStore(store.path).get(first.task["task_id"])["phase"] == "recovering"


def test_live_submit_is_preserved_and_dead_owner_is_reconciled(tmp_path, monkeypatch):
    store = TaskStore(tmp_path / "tasks.db")
    task = store.create("s", "image", "请生成一张图片")
    store.transition(task["task_id"], "created", "submitting")
    reopened = TaskStore(store.path)
    assert reopened.get(task["task_id"])["phase"] == "submitting"
    monkeypatch.setattr("director_v2.task_store._owner_alive", lambda *_: False)
    reopened = TaskStore(store.path)
    assert reopened.get(task["task_id"])["phase"] == "recovering"


def test_cancel_only_requested_pre_submit_task(setup):
    store, _, _, service = setup
    first = store.create("s", "image", "请生成一张图片")
    second = store.create("s", "image", "请生成另一张图片")
    reply = service.cancel_local(first["task_id"])
    assert reply.task["phase"] == "cancelled"
    assert store.get(second["task_id"])["phase"] == "created"


def test_reject_invalid_model_args(setup):
    _, kernel, wb, service = setup
    kernel.args = {"prompt": 123}
    reply = asyncio.run(service.handle("s", "请生成一张图片"))
    assert reply.task["phase"] == "failed"
    assert wb.calls == []


def test_resume_queries_recorded_job_id(setup):
    _, _, wb, service = setup
    first = asyncio.run(service.handle("s", "请生成一张图片"))
    wb.result = {"status": "completed", "assets": [{"id": "asset-7"}]}
    resumed = asyncio.run(service.resume(first.task["task_id"]))
    assert resumed.task["phase"] == "complete"
    assert wb.calls[-1] == ("get_job", {"prompt_id": "job-1"})


def test_done_without_image_asset_is_failure(setup):
    _, _, wb, service = setup
    wb.result = {"submitted": {"ok": True, "prompt_id": "prompt-no-image"},
                 "result": {"status": "done", "assets": []}}
    reply = asyncio.run(service.handle("s", "请生成一张图片"))
    assert reply.task["phase"] == "failed"
    assert "without an image asset" in reply.task["error"]


def test_three_character_batch_tracks_every_prompt_id(tmp_path):
    class BatchWorkbench(FakeWorkbench):
        async def tools(self):
            catalog = await super().tools()
            catalog["generate_image_batch"] = ToolSpec("generate_image_batch", "batch cards", {
                "type": "object", "properties": {"prompts": {"type": "array", "minItems": 3,
                "maxItems": 3, "items": {"type": "string"}}}, "required": ["prompts"],
            })
            return catalog

    store = TaskStore(tmp_path / "tasks.db")
    store.save_history("s", [{"role": "assistant", "content": "三位核心角色：陈默、小满、无面者。"}])
    from director_v2.cast_request import role_record
    prompts = [role_record(n, '')['alias'] + ' ' + label for n, label in zip(
        ['陈默','小满','无面者'], ['Chen Mo', 'Xiao Man', 'The Faceless'])]
    kernel = FakeKernel({"prompts": prompts})
    wb = BatchWorkbench({"status": "queued", "queued": [
        {"prompt_id": "a"}, {"prompt_id": "b"}, {"prompt_id": "c"},
    ]})
    service = DirectorService(store, kernel, wb)
    first = asyncio.run(service.handle("s", "请生成这一套角色照片卡"))
    assert first.task["phase"] == "submitted"
    assert first.task["job_ids"] == ["a", "b", "c"]
    assert len(wb.calls) == 1 and wb.calls[0][0] == 'generate_image_batch'
    assert all(p in actual for p,actual in zip(prompts,wb.calls[0][1]['prompts']))
    wb.job_results = {job: {"status": "done", "assets": [{"id": "asset-" + job}]}
                      for job in ("a", "b", "c")}
    resumed = asyncio.run(service.resume(first.task["task_id"]))
    assert resumed.task["phase"] == "complete"
    assert [item["id"] for item in resumed.task["result"]["assets"]] == ["asset-a", "asset-b", "asset-c"]


def test_more_images_submits_new_batch_with_recorded_references(tmp_path):
    class BatchWorkbench(FakeWorkbench):
        async def tools(self):
            catalog = await super().tools()
            catalog["generate_image_batch"] = ToolSpec("generate_image_batch", "new alternatives", {
                "type": "object", "properties": {
                    "prompts": {"type": "array", "items": {"type": "string"}, "minItems": 1},
                    "reference_asset_ids": {"type": "array", "items": {"type": "string"}},
                "asset_type": {"type": "string", "enum": ["CHARACTER", "SCENE"]},
                "scene_layout_mode": {"type": "string", "enum": ["reference_sheet", "single_frame"]},
                }, "required": ["prompts"], "additionalProperties": False,
            })
            return catalog

    store = TaskStore(tmp_path / "tasks.db")
    old = store.create("s", "image", "请生成这一套角色照片卡")
    store.transition(old["task_id"], "created", "complete",
                     result={"result": {"status": "done", "assets": [{"id": "old-asset"}]}})
    kernel = FakeKernel({"prompts": ["variant one", "variant two", "variant three"],
                         "reference_asset_ids": ["made-up-id"]})
    wb = BatchWorkbench({"status": "queued", "queued": [
        {"prompt_id": "a"}, {"prompt_id": "b"}, {"prompt_id": "c"},
    ]})
    service = DirectorService(store, kernel, wb)
    message = "这几张我都觉得一般，多给我看几张"
    first = asyncio.run(service.handle("s", message))
    assert first.task["phase"] == "submitted"
    assert first.task["job_ids"] == ["a", "b", "c"]
    assert len(wb.calls) == 1 and wb.calls[0][0] == 'generate_image_batch'
    assert wb.calls[0][1]['reference_asset_ids'] == ['old-asset']
    assert all(p in actual for p,actual in zip(['variant one','variant two','variant three'],wb.calls[0][1]['prompts']))
    again = asyncio.run(service.handle("s", message))
    assert again.task["task_id"] == first.task["task_id"]
    assert len(wb.calls) == 4  # three status reads, no second submission


def test_real_workbench_shape_delivers_assets_without_extra_submission(setup):
    _, _, wb, service = setup
    wb.result = {"submitted": {"ok": True, "prompt_id": "9b342b57-a6d3-451f-99c9-dc21957bc1df"},
                 "result": {"prompt_id": "9b342b57-a6d3-451f-99c9-dc21957bc1df", "status": "done",
                            "assets": [{"id": "c70c5657ff62", "url": "/assets/c70c5657ff62.png"}]}}
    first = asyncio.run(service.handle("s", "请生成一张图片"))
    assert first.task["phase"] == "complete"
    assert first.task["job_id"] == "9b342b57-a6d3-451f-99c9-dc21957bc1df"
    assert "c70c5657ff62" in first.text
    again = asyncio.run(service.handle("s", "请生成一张图片"))
    assert again.task["task_id"] == first.task["task_id"]
    assert len(wb.calls) == 1
    viewed = asyncio.run(service.handle("s", "你生成的图片为何不给我看呢"))
    assert "c70c5657ff62" in viewed.text
