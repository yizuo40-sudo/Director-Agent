import json

from director_v2.migrate_legacy import import_thread
from director_v2.task_store import TaskStore


def test_import_completed_legacy_job_and_asset_is_idempotent(tmp_path):
    thread = tmp_path / "legacy.json"
    thread.write_text(json.dumps({
        "thread_id": "old-session",
        "history": [
            {"role": "user", "content": "请生成角色照片卡"},
            {"role": "assistant", "content": "Running", "tool_calls": [{
                "id": "call-1", "function": {"name": "director_workbench__generate_character_sheet",
                "arguments": '{"prompt":"Chen Mo portrait"}'}}]},
            {"role": "tool", "tool_call_id": "call-1", "content": json.dumps({
                "submitted": {"ok": True, "prompt_id": "prompt-legacy"},
                "result": {"status": "done", "assets": [{"id": "asset123", "file": "asset123.png",
                "url": "/assets/asset123.png"}]}})},
            {"role": "assistant", "content": "The job is submitted."},
        ],
    }), encoding="utf-8")
    source = tmp_path / "source"
    source.mkdir()
    (source / "asset123.png").write_bytes(b"png-bytes")
    store = TaskStore(tmp_path / "tasks.db")
    first = import_thread(thread, store, source, tmp_path / "cache")
    second = import_thread(thread, store, source, tmp_path / "cache")
    assert len(first["imported_task_ids"]) == 1
    assert second["imported_task_ids"] == []
    task = store.list("old-session")[0]
    assert task["phase"] == "complete"
    assert task["job_id"] == "prompt-legacy"
    assert task["result"]["result"]["assets"][0]["id"] == "asset123"
    assert (tmp_path / "cache" / "asset123.png").read_bytes() == b"png-bytes"
    assert store.history("old-session")[-1]["content"] == "The job is submitted."
