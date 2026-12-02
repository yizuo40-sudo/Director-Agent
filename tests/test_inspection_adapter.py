import asyncio
import copy
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest
from director_v2.autonomous import AutonomousDirector
from director_v2.capabilities import DirectorCapabilities
from director_v2.inspection_adapter import inspect
from director_v2.workbench import Workbench, WorkbenchError
from test_inspection_receipts import person_case, audio_case, guard_scope, load


class FakeBridge:
    def __init__(self, mode="ok"):
        self.mode, self.calls = mode, []
    async def call(self, name, args):
        self.calls.append((name, args))
        assert name == "inspect_asset_video" and set(args) == {"id"}
        if self.mode == "timeout": raise TimeoutError("fixture timeout")
        if self.mode == "http_timeout": raise httpx.ReadTimeout("fixture timeout")
        if self.mode == "group": raise ExceptionGroup("fixture", [TimeoutError("fixture")])
        if self.mode == "error": raise WorkbenchError("fixture isError")
        if self.mode == "pending": await asyncio.sleep(1)
        metadata = {"id":args["id"], "duration_seconds":3.042, "resolution":"1024x576", "fps":24,"has_audio":True}
        if self.mode == "asset": metadata["id"] = "abcdef12"
        if self.mode == "source": metadata["source_sha256"] = "0" * 64
        if self.mode == "geometry": metadata["resolution"] = "1x1"
        if self.mode == "duration": metadata["duration_seconds"] = 1
        if self.mode == "noaudio": metadata["has_audio"] = False
        return metadata


@pytest.mark.parametrize("kind", ["person_window","audio_track"])
def test_mcp_metadata_then_same_native_join_with_unknown_quality(kind):
    evidence, expected = person_case() if kind == "person_window" else audio_case()
    bridge = FakeBridge()
    result = asyncio.run(inspect(bridge,kind,expected["asset_id"],evidence,expected))
    assert result["status"] == "ready" and bridge.calls == [("inspect_asset_video",{"id":expected["asset_id"]})]
    assert result["mcp_binding_scope"] == "id_and_metadata_only" and result["source_sha_verified_by_mcp"] is False
    guard_scope(result)


@pytest.mark.parametrize("mode,code", [("timeout","mcp_timeout"),("http_timeout","mcp_timeout"),
                                       ("group","mcp_timeout"),("pending","mcp_timeout"),
                                       ("error","mcp_error"),("asset","invalid_mcp_receipt"),
                                       ("source","source_changed"),("geometry","geometry_changed"),
                                       ("duration","duration_changed")])
def test_error_timeout_and_change_do_not_retry_or_succeed(mode, code):
    evidence, expected = person_case(); bridge = FakeBridge(mode)
    result = asyncio.run(inspect(bridge,"person_window",expected["asset_id"],evidence,expected,timeout_seconds=.01))
    assert result["code"] == code and len(bridge.calls) == 1
    guard_scope(result)


def test_no_audio_is_unknown_not_success():
    evidence, expected = audio_case()
    assert asyncio.run(inspect(FakeBridge("noaudio"),"audio_track",expected["asset_id"],evidence,expected))["code"] == "audio_stream_missing"


def test_stale_input_is_rejected_before_any_mcp_call():
    evidence, expected = person_case(); bridge = FakeBridge()
    evidence["binding"]["source_sha"] = "0" * 64
    result = asyncio.run(inspect(bridge,"person_window",expected["asset_id"],evidence,expected))
    assert result["code"] == "source_changed" and bridge.calls == []


@pytest.mark.parametrize("asset,budget", [("../bad",1),("1190481c2177",0),("1190481c2177",float("nan")),("1190481c2177",True)])
def test_adapter_input_validation(asset, budget):
    evidence, expected = person_case(); bridge = FakeBridge()
    assert asyncio.run(inspect(bridge,"person_window",asset,evidence,expected,timeout_seconds=budget))["code"] == "invalid_input"
    assert bridge.calls == []


def test_workbench_existing_text_content_envelope_is_used():
    evidence, expected = person_case()
    workbench = Workbench(SimpleNamespace())
    class Session:
        async def call_tool(self, name, arguments):
            value = {"id":arguments["id"],"duration_seconds":3,"resolution":"1024x576"}
            return SimpleNamespace(structuredContent=None,content=[SimpleNamespace(type="text",text=json.dumps(value))],isError=False)
    @asynccontextmanager
    async def session(): yield Session()
    with patch.object(workbench,"_session",session):
        result = asyncio.run(workbench.inspect_evidence("person_window",expected["asset_id"],evidence,expected))
    assert result["status"] == "ready"


@pytest.mark.parametrize("group", [False,True])
def test_existing_workbench_error_envelope_and_timeout_cause(group):
    evidence, expected = person_case(); workbench = Workbench(SimpleNamespace())
    class Session:
        async def call_tool(self, name, arguments):
            if group: raise ExceptionGroup("fixture",[httpx.ReadTimeout("fixture")])
            return SimpleNamespace(structuredContent=None,content=[SimpleNamespace(type="text",text="missing tool")],isError=True)
    @asynccontextmanager
    async def session(): yield Session()
    with patch.object(workbench,"_session",session):
        result = asyncio.run(workbench.inspect_evidence("person_window",expected["asset_id"],evidence,expected))
    assert result["code"] == ("mcp_timeout" if group else "mcp_error")


def test_actual_native_dispatch_opt_in_routes_only_readonly_mcp(tmp_path):
    evidence, expected = person_case()
    host = SimpleNamespace(capabilities=DirectorCapabilities(tmp_path/"home",[]), workbench=FakeBridge())
    result = asyncio.run(AutonomousDirector._call_capability(host,"fixture-session","aggregate_person_window_evidence",
                         {"evidence":evidence,"expected":expected,"verify_workbench_metadata":True}))
    assert result["status"] == "ready" and len(host.workbench.calls) == 1
    result = asyncio.run(AutonomousDirector._call_capability(host,"fixture-session","aggregate_person_window_evidence",
                         {"evidence":evidence,"expected":expected}))
    assert result["status"] == "ready" and len(host.workbench.calls) == 1


def test_contract_is_a_static_original_tool_not_new_workbench_tool():
    contract = load("http_mcp_contract.json")
    matching = [row for row in contract["tools"] if row["name"] == "inspect_asset_video"]
    assert len(matching) == 1
    assert "idSchema" in str(matching[0])
