"""Existing read-only HTTP MCP metadata -> native pure receipt joins.

The Bridge exposes metadata, not a source SHA. Never infer SHA authentication
from matching asset IDs/duration. Caller-provided evidence remains diagnostic.
"""
from __future__ import annotations
import asyncio
import math
import re

from .inspection_receipts import assess, receipt


async def inspect(workbench, kind, asset_id, evidence, expected, *, timeout_seconds=30):
    if (kind not in {"person_window", "audio_track"} or not isinstance(asset_id, str)
            or re.fullmatch(r"[a-fA-F0-9]{8,32}", asset_id) is None
            or type(timeout_seconds) not in (int, float) or not math.isfinite(timeout_seconds)
            or not 0 < timeout_seconds <= 120):
        return receipt("error", "invalid_input")
    # Fail locally before contacting a tool for an invalid receipt.
    local = assess(kind, evidence, expected)
    if local["status"] != "ready":
        return local
    if evidence.get("current_asset_id") != asset_id or expected.get("asset_id") != asset_id:
        return receipt("invalidated", "asset_changed")
    try:
        metadata = await asyncio.wait_for(workbench.call("inspect_asset_video", {"id": asset_id}), timeout_seconds)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        import httpx
        leaves = []
        visited = set()
        def flatten(error):
            if id(error) in visited:
                return
            visited.add(id(error))
            if isinstance(error, BaseExceptionGroup):
                for child in error.exceptions:
                    flatten(child)
            else:
                leaves.append(error)
                if error.__cause__ is not None:
                    flatten(error.__cause__)
        flatten(exc)
        timed_out = any(isinstance(error, (TimeoutError, httpx.TimeoutException)) for error in leaves)
        return receipt("timeout" if timed_out else "error", "mcp_timeout" if timed_out else "mcp_error",
                       exception_type=type(exc).__name__, tool="inspect_asset_video", asset_id=asset_id)
    if (not isinstance(metadata, dict) or metadata.get("id") != asset_id
            or type(metadata.get("duration_seconds")) not in (int, float)
            or not math.isfinite(metadata["duration_seconds"]) or metadata["duration_seconds"] <= 0):
        return receipt("error", "invalid_mcp_receipt", tool="inspect_asset_video")
    if "source_sha256" in metadata and metadata["source_sha256"] != expected["binding"]["source_sha"]:
        return receipt("invalidated", "source_changed", tool="inspect_asset_video")
    if kind == "person_window":
        width, height = local["resolution"]
        if metadata.get("resolution") not in (None, "unknown", f"{width}x{height}"):
            return receipt("invalidated", "geometry_changed", tool="inspect_asset_video")
        if metadata["duration_seconds"] + 0.02 < evidence["window_s"][1]:
            return receipt("invalidated", "duration_changed", tool="inspect_asset_video")
    elif metadata.get("has_audio") is False:
        return receipt("unknown", "audio_stream_missing", tool="inspect_asset_video")
    return {**local, "asset_id": asset_id, "metadata": metadata,
            "mcp_tool": "inspect_asset_video", "mcp_binding_scope": "id_and_metadata_only",
            "source_sha_verified_by_mcp": False, "live_tools_list_verified": False}
