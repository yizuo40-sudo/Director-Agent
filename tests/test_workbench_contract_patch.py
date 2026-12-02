import hashlib
import os
import pytest
import importlib.util
import json
from pathlib import Path
import sys
import uuid


WORKBENCH_ROOT = Path(os.environ["DIRECTOR_WORKBENCH_ROOT"]).expanduser().resolve() if os.environ.get("DIRECTOR_WORKBENCH_ROOT") else None
if WORKBENCH_ROOT is None or not WORKBENCH_ROOT.is_dir():
    pytest.skip("set DIRECTOR_WORKBENCH_ROOT to run Workbench integration tests", allow_module_level=True)
WORKBENCH = WORKBENCH_ROOT


def load_workbench_server():
    path = WORKBENCH / "server.py"
    sys.path.insert(0, str(WORKBENCH))
    spec = importlib.util.spec_from_file_location("director_workbench_server_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_scene_workflow_has_distinct_identity_and_active_scene_prompt_path():
    catalog = json.loads((WORKBENCH / "templates/library/catalog.json").read_text(encoding="utf-8"))
    scene_entry = next(row for row in catalog if row["file"] == "01-qwen-image-2.1-scene-bible.json")
    scene_path = WORKBENCH / "templates/library" / scene_entry["file"]
    scene_bytes = scene_path.read_bytes()
    assert hashlib.sha256(scene_bytes).hexdigest().upper() == scene_entry["sha256"]
    assert scene_entry["verified"] is True
    assert "独立 SCENE 路由" in scene_entry["use"]

    character = json.loads((WORKBENCH / "templates/library/01-qwen-image-2.1-character-bible.json").read_text(encoding="utf-8"))
    scene = json.loads(scene_bytes)
    character_nodes = {str(node["id"]): node for node in character["nodes"]}
    scene_nodes = {str(node["id"]): node for node in scene["nodes"]}
    assert scene["id"] != character["id"]
    assert scene["director_route"] == {
        "asset_type": "SCENE",
        "version": "scene-route-v1",
        "prompt_input_node": "515",
        "text_output_node": "483",
        "reference_policy": "none",
        "supported_layout_modes": ["reference_sheet", "single_frame"],
    }
    scene_encoder = next(node for node in scene_nodes.values() if node["type"] == "TextEncodeQwenImage21" and node["id"] == 517)
    scene_input = next(node for node in scene_nodes.values() if node["id"] == 515)
    assert scene_encoder["inputs"][3]["name"] == "prompt"
    assert scene_encoder["inputs"][3]["link"] == 1502
    assert any(link[0] == 1502 and link[1] == 515 and link[3] == 517 for link in scene["links"])
    assert any(link[0] == 1168 and link[1] == 574 for link in character["links"])
    char_texts = [v for node in character_nodes.values() if node["type"] == "TextInput_" for v in node.get("widgets_values", []) if isinstance(v, str)]
    scene_texts = [v for node in scene_nodes.values() if node["type"] == "TextInput_" for v in node.get("widgets_values", []) if isinstance(v, str)]
    assert any("角色设定板" in value for value in char_texts)
    assert any("SCENE" in value and "不得出现人物" in value for value in scene_texts)
    assert scene_input["type"] == "TextInput_"


def test_workbench_job_manifest_exposes_exact_client_operation_id(tmp_path, monkeypatch):
    server = load_workbench_server()
    monkeypatch.setattr(server, "JOBS", tmp_path)
    prompt_id = str(uuid.uuid4())
    operation_id = str(uuid.uuid4())
    server.save_job_manifest(prompt_id, {"prompt_id": prompt_id, "client_operation_id": operation_id,
                                        "state": "submission_unknown", "mode": "video"})
    listed = server.list_job_manifests(10)
    row = next(job for job in listed["jobs"] if job["prompt_id"] == prompt_id)
    assert row["client_operation_id"] == operation_id
    assert row["state"] == "submission_unknown"


def test_h3_submit_contract_precommits_stable_prompt_and_correlation_ids():
    from h3_submission_contract import submit_video_once

    prompt_id = str(uuid.uuid4())
    operation_id = prompt_id
    manifests = {}
    posted = []

    def save(prompt, manifest):
        manifests[prompt] = manifest

    def reserve(prompt, manifest):
        if prompt in manifests:
            return False, manifests[prompt]
        manifests[prompt] = manifest
        return True, None

    def request(*args):
        if len(args) > 1 and args[1] == "POST":
            posted.append(args)
        raise ConnectionError("injected disconnect after precommit")

    result = submit_video_once("http://comfy", {"node": {"class_type": "test"}},
        {"global": {"prompt": "test"}, "segments": [{"id": "S01", "prompt": "test"}]},
        request, save, reserve_manifest=reserve, prompt_id=prompt_id, client_operation_id=operation_id)
    assert result["prompt_id"] == prompt_id
    assert result["submission_state"] == "submission_unknown"
    assert manifests[prompt_id]["client_operation_id"] == operation_id
    assert manifests[prompt_id]["state"] == "submission_unknown"
    duplicate = submit_video_once("http://comfy", {"node": {"class_type": "test"}},
        {"global": {"prompt": "test"}, "segments": [{"id": "S01", "prompt": "test"}]},
        request, save, reserve_manifest=reserve, prompt_id=prompt_id, client_operation_id=operation_id)
    assert duplicate["duplicate_operation"] and duplicate["retry_submitted"] is False
    assert len(posted) == 1
