"""Read-only import of completed legacy Workbench tasks into the V2 ledger."""

from __future__ import annotations

import argparse
import json
import shutil
from pathlib import Path
from typing import Any

from .config import Settings
from .task_store import TaskStore


def import_thread(
    thread_file: Path, store: TaskStore, asset_dir: Path | None = None,
    cache_dir: Path | None = None,
) -> dict[str, Any]:
    document = json.loads(Path(thread_file).read_text(encoding="utf-8"))
    session_id = str(document.get("thread_id") or Path(thread_file).stem)
    current_user = ""
    calls: dict[str, dict[str, Any]] = {}
    imported = []
    copied = []
    conversation = []
    for message in document.get("history", []):
        role = message.get("role")
        if role == "user":
            current_user = str(message.get("content") or "")
            if current_user.strip():
                conversation.append({"role": "user", "content": current_user})
        elif role == "assistant":
            if not message.get("tool_calls") and isinstance(message.get("content"), str) and message["content"].strip():
                conversation.append({"role": "assistant", "content": message["content"]})
            for call in message.get("tool_calls") or []:
                if isinstance(call, dict) and call.get("id"):
                    calls[call["id"]] = call.get("function") or {}
        elif role == "tool":
            try:
                payload = json.loads(message.get("content") or "")
            except (json.JSONDecodeError, TypeError):
                continue
            if not isinstance(payload, dict):
                continue
            submitted = payload.get("submitted")
            result = payload.get("result")
            if not isinstance(submitted, dict) or not isinstance(result, dict):
                continue
            prompt_id = submitted.get("prompt_id")
            assets = result.get("assets")
            if not isinstance(prompt_id, str) or result.get("status") != "done" or not isinstance(assets, list) or not assets:
                continue
            call = calls.get(message.get("tool_call_id"), {})
            tool_name = str(call.get("name") or "legacy_workbench")
            try:
                arguments = json.loads(call.get("arguments") or "{}")
            except (json.JSONDecodeError, TypeError):
                arguments = {}
            kind = "video" if any(item.get("kind") == "video" for item in assets if isinstance(item, dict)) else "image"
            task = store.create(session_id, kind, current_user or f"Legacy Workbench job {prompt_id}",
                                f"legacy:{session_id}:{prompt_id}")
            if task["phase"] == "created":
                task = store.transition(task["task_id"], "created", "complete",
                                        tool_name=tool_name, tool_args=arguments,
                                        job_id=prompt_id, result=payload)
                imported.append(task["task_id"])
            if asset_dir and cache_dir:
                cache_dir.mkdir(parents=True, exist_ok=True)
                for asset in assets:
                    if not isinstance(asset, dict):
                        continue
                    name = asset.get("file")
                    asset_id = asset.get("id")
                    if not isinstance(name, str) or not isinstance(asset_id, str):
                        continue
                    if Path(name).name != name or not name.startswith(asset_id + "."):
                        continue
                    source = asset_dir / name
                    destination = cache_dir / name
                    if source.is_file() and not destination.exists():
                        shutil.copy2(source, destination)
                        copied.append(str(destination))
    while conversation and conversation[-1]["role"] == "user":
        conversation.pop()
    if conversation and not store.history(session_id):
        store.save_history(session_id, conversation[-24:])
    return {"session_id": session_id, "imported_task_ids": imported, "copied_assets": copied,
            "imported_message_count": min(len(conversation), 24)}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("thread_file", type=Path)
    parser.add_argument("--asset-dir", type=Path)
    args = parser.parse_args()
    settings = Settings.from_env()
    store = TaskStore(settings.home / "tasks.sqlite3")
    summary = import_thread(args.thread_file, store, args.asset_dir,
                            settings.home / "assets" if args.asset_dir else None)
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
