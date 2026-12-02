import json
import os
import sys
from pathlib import Path

import pytest


DIRECTOR_ROOT = Path(__file__).resolve().parents[1]
WORKBENCH_ROOT = Path(os.environ["DIRECTOR_WORKBENCH_ROOT"]).expanduser().resolve() if os.environ.get("DIRECTOR_WORKBENCH_ROOT") else None
if WORKBENCH_ROOT is None or not WORKBENCH_ROOT.is_dir():
    pytest.skip("set DIRECTOR_WORKBENCH_ROOT to run Workbench integration tests", allow_module_level=True)
sys.path.insert(0, str(DIRECTOR_ROOT))
sys.path.insert(0, str(WORKBENCH_ROOT))

from director_v2.image_standard import CHARACTER_GRID, SCENE_GRID, SINGLE_SCENE_MARKER, apply_standard
from image_prompt_binding import bind_scene_prompt_path
from image_route import SCENE_WORKFLOW_ID, assert_scene_graph, assert_scene_intent
import server as workbench_server


SCENE_JSON = WORKBENCH_ROOT / "templates" / "library" / "01-qwen-image-2.1-scene-bible.json"
SCENE_INTENT = "深夜无人修表铺，暖色台灯、木柜台、后墙工具架，保持同一空间结构。"


def compiled_scene(layout="reference_sheet"):
    prompt = SCENE_INTENT
    if layout == "single_frame":
        prompt = SINGLE_SCENE_MARKER + " Photorealistic single scene reference image; no collage/grid. " + prompt
    return apply_standard(
        "generate_image_batch",
        {"prompts": [prompt], "prompt_mode": "literal"},
        asset_type="SCENE",
    )


def active_scene_graph(prompt):
    workflow = json.loads(SCENE_JSON.read_text(encoding="utf-8"))
    graph = workbench_server.ui_to_api(workflow, prompt, "515")
    graph = workbench_server.prune_execution_graph(graph, ("483",))
    graph, binding = bind_scene_prompt_path(graph, prompt, "literal", prompt_node_id="515")
    return workflow, graph, binding


def test_scene_compiler_has_only_scene_layout_rules():
    result = compiled_scene()
    prompt = result["prompts"][0]
    assert result["asset_type"] == "SCENE"
    assert result["scene_layout_mode"] == "reference_sheet"
    assert SCENE_GRID in prompt
    assert CHARACTER_GRID not in prompt
    for token in ("For a character", "same individual", "headshot", "full body", "hairstyle", "costume", "expression"):
        assert token.lower() not in prompt.lower()


def test_character_compiler_remains_character_specific():
    result = apply_standard("generate_image_batch", {"prompts": ["one person"]}, asset_type="CHARACTER")
    assert CHARACTER_GRID in result["prompts"][0]
    assert SCENE_GRID not in result["prompts"][0]


def test_literal_scene_binding_preserves_policy_path():
    prompt = compiled_scene()["prompts"][0]
    workflow, graph, binding = active_scene_graph(prompt)
    assert workflow["id"] == SCENE_WORKFLOW_ID
    assert graph["517"]["inputs"]["prompt"] == ["515", 0]
    assert binding["policy_path_preserved"] is True
    assert binding["prompt_sha256"]
    assert_scene_graph(
        workflow=workflow,
        prompt_graph=graph,
        prompt=prompt,
        prompt_node_id="515",
        target_output_node="483",
    )


def test_route_assertion_rejects_character_prompt_and_references():
    prompt = compiled_scene()["prompts"][0]
    workflow, graph, _ = active_scene_graph(prompt)
    with pytest.raises(ValueError, match="ROUTE_ASSERTION_FAILED"):
        assert_scene_intent(
            asset_type="SCENE", workflow=workflow,
            prompt=prompt + " For a character: frontal headshot and full body.",
            reference_asset_ids=[],
        )
    with pytest.raises(ValueError, match="ROUTE_ASSERTION_FAILED"):
        assert_scene_intent(
            asset_type="SCENE", workflow=workflow, prompt=prompt,
            reference_asset_ids=["character-asset"],
        )
    graph["517"]["inputs"]["prompt"] = "unbound literal prompt"
    with pytest.raises(ValueError, match="ROUTE_ASSERTION_FAILED"):
        assert_scene_graph(
            workflow=workflow, prompt_graph=graph, prompt=prompt,
            prompt_node_id="515", target_output_node="483",
        )


def test_single_scene_reference_mode_keeps_scene_type_and_active_route():
    result = compiled_scene("single_frame")
    prompt = result["prompts"][0]
    assert result["scene_layout_mode"] == "single_frame"
    assert "MANDATORY SCENE REFERENCE SHEET" not in prompt
    workflow, graph, _ = active_scene_graph(prompt)
    assert_scene_graph(
        workflow=workflow, prompt_graph=graph, prompt=prompt,
        prompt_node_id="515", target_output_node="483",
        scene_layout_mode="single_frame",
    )
