"""Narrow MCP client for the existing Director Workbench."""

from __future__ import annotations

import json
import base64
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from typing import Any, AsyncIterator

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from .config import Settings


class WorkbenchError(RuntimeError):
    pass


def _transport_error(exc: ExceptionGroup) -> str:
    """Show the actionable MCP cause instead of only TaskGroup's wrapper."""
    leaf: Exception = exc
    while isinstance(leaf, ExceptionGroup) and leaf.exceptions:
        leaf = leaf.exceptions[0]
    return f"{type(leaf).__name__}: {str(leaf)[:500]}"


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    input_schema: dict[str, Any]


class Workbench:
    def __init__(self, settings: Settings):
        self.settings = settings

    @asynccontextmanager
    async def _session(self) -> AsyncIterator[ClientSession]:
        token_file = self.settings.workbench_token_file
        if token_file:
            token = token_file.read_text(encoding="utf-8").strip()
            if not token:
                raise WorkbenchError("Workbench token file is empty")
            headers = {"Authorization": f"Bearer {token}"}
        else:
            headers = {}
        async with AsyncExitStack() as stack:
            client = await stack.enter_async_context(
                httpx.AsyncClient(headers=headers, timeout=httpx.Timeout(1800.0))
            )
            streams = await stack.enter_async_context(
                streamable_http_client(self.settings.workbench_url, http_client=client)
            )
            session = await stack.enter_async_context(ClientSession(streams[0], streams[1]))
            await session.initialize()
            yield session

    async def tools(self) -> dict[str, ToolSpec]:
        async with self._session() as session:
            listed = await session.list_tools()
            return {
                tool.name: ToolSpec(
                    name=tool.name,
                    description=tool.description or "",
                    input_schema=tool.inputSchema,
                )
                for tool in listed.tools
            }

    async def call(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        try:
            async with self._session() as session:
                result = await session.call_tool(name, arguments=arguments)
                structured = getattr(result, "structuredContent", None)
                if isinstance(structured, dict):
                    payload = structured
                else:
                    parts = [getattr(part, "text", "") for part in result.content]
                    joined = "\n".join(filter(None, parts)).strip()
                    try:
                        payload = json.loads(joined) if joined else {}
                    except json.JSONDecodeError:
                        payload = {"text": joined}
                if not isinstance(payload, dict):
                    payload = {"value": payload}
                pictures = [{"data": part.data, "mime_type": part.mimeType}
                            for part in result.content if getattr(part, "type", None) == "image"]
                if pictures:
                    payload["_images"] = pictures
                if result.isError:
                    raise WorkbenchError(json.dumps(payload, ensure_ascii=False))
                return payload
        except ExceptionGroup as exc:
            raise WorkbenchError(_transport_error(exc)) from exc

    async def image(self, asset_id: str) -> tuple[bytes, str]:
        if not asset_id or not all(ch.isalnum() or ch in "-_" for ch in asset_id):
            raise ValueError("invalid asset ID")
        async with self._session() as session:
            result = await session.call_tool("get_asset_image", arguments={"id": asset_id})
            if result.isError:
                raise WorkbenchError(f"Workbench could not read asset {asset_id}")
            for item in result.content:
                if getattr(item, "type", None) == "image":
                    return base64.b64decode(item.data, validate=True), item.mimeType or "image/png"
            raise WorkbenchError(f"Workbench returned no image for asset {asset_id}")

    async def cancel_job(self, prompt_id: str) -> None:
        """User-requested cancellation of a recorded job, never a generation route."""
        async with httpx.AsyncClient(timeout=15) as client:
            base = "http://127.0.0.1:8188"
            response = await client.get(base + "/queue")
            response.raise_for_status()
            queue = response.json()
            pending = [row[1] for row in queue.get("queue_pending") or []]
            if prompt_id in pending:
                response = await client.post(base + "/queue", json={"delete": [prompt_id]})
                response.raise_for_status()
            running = [row[1] for row in queue.get("queue_running") or []]
            if prompt_id in running:
                response = await client.post(base + "/interrupt", json={"prompt_id": prompt_id})
                response.raise_for_status()

    async def video_frames(self, asset_id: str, seconds: list[float]) -> tuple[list[bytes], float]:
        """Read sampled frames through the approved Workbench preview tool."""
        if not asset_id or not all(ch.isalnum() or ch in "-_" for ch in asset_id):
            raise ValueError("invalid asset ID")
        frames: list[bytes] = []
        duration: float | None = None
        async with self._session() as session:
            for at_seconds in seconds:
                if duration is not None:
                    at_seconds = min(at_seconds, max(0.0, duration - 0.2))
                result = await session.call_tool("preview_asset_video", arguments={
                    "id": asset_id, "at_seconds": float(at_seconds)})
                if result.isError:
                    detail = " ".join(getattr(item, "text", "") for item in result.content)
                    raise WorkbenchError(f"Video preview failed for {asset_id}: {detail[:500]}")
                frame = next((item for item in result.content if getattr(item, "type", None) == "image"), None)
                if frame is None:
                    raise WorkbenchError(f"Workbench returned no preview frame for {asset_id}")
                if duration is None:
                    for item in result.content:
                        if getattr(item, "type", None) != "text":
                            continue
                        try:
                            info = json.loads(item.text)
                            duration = float(info["duration_seconds"])
                        except (ValueError, TypeError, KeyError, json.JSONDecodeError):
                            continue
                    if duration is None or duration <= 0:
                        raise WorkbenchError(f"Workbench returned no video duration for {asset_id}")
                frames.append(base64.b64decode(frame.data, validate=True))
        return frames, duration

    async def video_duration(self, asset_id: str) -> float:
        """Use the same read-only Workbench probe as the editor for exact duration."""
        _, duration = await self.video_frames(asset_id, [0.0])
        return duration

    async def inspect_evidence(self, kind: str, asset_id: str, evidence: dict, expected: dict,
                               *, timeout_seconds: float = 30) -> dict:
        """Existing inspect_asset_video MCP -> pure native receipt join.

        Metadata success does not authenticate source SHA or quality; returns
        explicit timeout/error/invalidation receipts without retry or fallback.
        """
        from .inspection_adapter import inspect
        return await inspect(self, kind, asset_id, evidence, expected, timeout_seconds=timeout_seconds)
