"""Local operator interface for Director Agent V2."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from dataclasses import asdict

from .config import Settings
from .kernel import HermesKernel
from .service import DirectorService, Reply
from .task_store import TaskStore
from .workbench import Workbench


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="director-v2", description="Director Agent V2")
    parser.add_argument("--session", default="default", help="Conversation session ID")
    parser.add_argument("--json", action="store_true", help="Print structured JSON")
    sub = parser.add_subparsers(dest="command", required=True)
    chat = sub.add_parser("chat", help="Send a message; omit message for interactive mode")
    chat.add_argument("message", nargs="?")
    chat.add_argument("--idempotency-key")
    status = sub.add_parser("status", help="Show task status")
    status.add_argument("task_id", nargs="?")
    resume = sub.add_parser("resume", help="Refresh one submitted task")
    resume.add_argument("task_id")
    events = sub.add_parser("events", help="Show audit events")
    events.add_argument("task_id")
    cancel = sub.add_parser("cancel", help="Cancel a task before external submission")
    cancel.add_argument("task_id")
    sub.add_parser("doctor", help="Check model and Workbench connections")
    return parser


def _print(value, structured: bool) -> None:
    if structured:
        if isinstance(value, Reply):
            value = asdict(value)
        print(json.dumps(value, ensure_ascii=False, indent=2, default=str))
    elif isinstance(value, Reply):
        print(value.text)
    elif isinstance(value, list):
        for row in value:
            print(json.dumps(row, ensure_ascii=False, default=str))
    elif value is not None:
        print(json.dumps(value, ensure_ascii=False, indent=2, default=str))


async def _doctor(settings: Settings, workbench: Workbench) -> dict:
    import httpx

    results = {"model": "unavailable", "workbench": "unavailable"}
    try:
        endpoint = settings.model_base_url.rstrip("/") + "/models"
        async with httpx.AsyncClient(timeout=5) as client:
            response = await client.get(endpoint)
            response.raise_for_status()
        results["model"] = "reachable"
    except Exception as exc:
        results["model"] = f"unavailable: {type(exc).__name__}"
    try:
        catalog = await workbench.tools()
        results["workbench"] = {"tool_count": len(catalog), "production_tools": sorted(
            name for name in catalog if name in {"generate_image_batch", "generate_character_sheet", "submit_video", "get_job"}
        )}
    except Exception as exc:
        results["workbench"] = f"unavailable: {type(exc).__name__}"
    return results


async def _run(args: argparse.Namespace) -> int:
    settings = Settings.from_env()
    store = TaskStore(settings.home / "tasks.sqlite3")
    workbench = Workbench(settings)
    if args.command == "status":
        _print(store.get(args.task_id) if args.task_id else store.list(args.session), args.json)
        return 0
    if args.command == "events":
        _print(store.events(args.task_id), args.json)
        return 0
    if args.command == "doctor":
        _print(await _doctor(settings, workbench), args.json)
        return 0
    kernel = HermesKernel(settings, store)
    service = DirectorService(store, kernel, workbench)
    try:
        if args.command == "resume":
            _print(await service.resume(args.task_id), args.json)
        elif args.command == "cancel":
            _print(service.cancel_local(args.task_id), args.json)
        elif args.message is not None:
            _print(await service.handle(args.session, args.message, args.idempotency_key), args.json)
        else:
            print(f"Director Agent V2 | 会话 {args.session} | 输入 /exit 退出")
            while True:
                try:
                    message = input("你> ").strip()
                except (EOFError, KeyboardInterrupt):
                    print()
                    break
                if message in {"/exit", "/quit"}:
                    break
                if not message:
                    continue
                try:
                    _print(await service.handle(args.session, message), args.json)
                except Exception as exc:
                    print(f"错误：{type(exc).__name__}: {exc}", file=sys.stderr)
        return 0
    finally:
        kernel.close()


def main() -> None:
    args = _parser().parse_args()
    try:
        raise SystemExit(asyncio.run(_run(args)))
    except (KeyError, ValueError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        raise SystemExit(2) from exc


if __name__ == "__main__":
    main()
