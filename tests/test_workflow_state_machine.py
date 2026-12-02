from director_v2.workflow_state_machine import (
    determine_step, explicit_step, parse_explicit_execution_directive,
    parse_scene_generation_directive,
)


def valid_state(stage="characters"):
    return {
        "script": {"text": "时长（5秒）短剧"},
        "script_revision": 1,
        "stage": stage,
        "shots": [{
            "shot_id": "S01", "scene_id": "SC01", "duration_s": 5,
            "edit_duration_s": 5, "continuous_action": True,
            "action": "人物打开木盒并取出怀表", "prompt_en": "A person opens a wooden box and takes a watch.",
            "source_beats": ["B1"], "characters": [{"name": "林然", "asset_id": "char-1"}],
        }],
        "cast": [{"name": "林然", "asset_id": "char-1"}],
    }


def test_twelve_step_router_uses_saved_script_and_storyboard():
    state = {"script": {"text": ""}}
    assert determine_step(state).key == "script"
    state = {**valid_state(), "shots": []}
    assert determine_step(state).key == "storyboard"


def test_twelve_step_router_selects_character_and_review_gates():
    state = valid_state()
    state["shots"][0]["characters"] = [{"name": "老陈"}]
    assert determine_step(state).number == 4
    state = valid_state("assembly_review")
    state["rough_cut"] = {"filename": "rough.mp4"}
    step = determine_step(state)
    assert step.number == 7 and "review_media_evidence" in step.allowed_tools


def test_scene_generation_keywords_override_image_goal_and_route_to_step_five():
    instruction = "直接重拍场景9宫格，机位按要求，门在北墙，桌在中央。"
    directive = parse_scene_generation_directive(instruction)
    assert directive["start_step"] == 5
    assert explicit_step(directive["start_step"]).key == "scene_assets"
    assert determine_step(valid_state("first_pass"), goal_kind="image", instruction=instruction).number == 5
    assert determine_step(valid_state("first_pass"), goal_kind="image").number == 4


def test_scene_route_does_not_fire_for_non_generation_discussion():
    assert parse_scene_generation_directive("讨论一下场景和机位是否合理") is None


def test_twelve_step_router_separates_subtitles_delivery_and_director_signoff():
    state = valid_state("assembly_review")
    state["rough_cut"] = {"filename": "rough.mp4"}
    result = {"picture_and_sound_locked": True}
    step = determine_step(state, result)
    assert step.number == 10 and "finish_reviewed_subtitles" in step.allowed_tools
    state["subtitles"] = {"status": "reviewed"}
    assert determine_step(state, result).number == 11
    state["delivery"] = {"status": "registered"}
    step = determine_step(state, result)
    assert step.number == 12 and step.wait_for_user and not step.allowed_tools


def test_unknown_state_waits_instead_of_exposing_full_tool_catalogue():
    step = determine_step(valid_state("unrecognized"))
    assert step.wait_for_user
    assert not step.allowed_tools


def test_explicit_scoped_step_command_selects_direct_execution():
    instruction = "从第6步视频生成开始，14镜全重新生成 S01-S14。"
    directive = parse_explicit_execution_directive(instruction)
    assert directive["start_step"] == 6
    assert directive["objective"] == "14镜全重新生成 S01-S14"
    assert explicit_step(directive["start_step"]).key == "video"
    assert explicit_step(6).allowed_tools


def test_ambiguous_or_unscoped_commands_stay_in_planning():
    assert parse_explicit_execution_directive("如何从第6步开始重新生成全部视频？") is None
    assert parse_explicit_execution_directive("从第6步开始，继续处理。") is None


def test_last_explicit_step_directive_wins_over_historical_instructions():
    instruction = "按第3到6步制作。之前从第4步开始生成角色设定板。现在从第6步视频生成开始，14镜全重拍。"
    directive = parse_explicit_execution_directive(instruction)
    assert directive["start_step"] == 6
    assert "14镜全重拍" in directive["objective"]


def test_directive_carries_script_hash_and_path_for_host_verification():
    digest = "a" * 64
    instruction = f"剧本 SHA256={digest}；剧本文件路径：C:\\work\\script.md。 从第6步开始，生成 S01-S14 14镜。"
    directive = parse_explicit_execution_directive(instruction)
    assert directive["expected_script_sha256"] == digest
    assert directive["script_path"] == "C:\\work\\script.md"

