"""Deterministic routing for the twelve-step Director production workflow.

The state machine owns *which step is next*. The model may author screenplay or
storyboard content, select among tools explicitly allowed for the current step,
and review evidence; it cannot jump the workflow to an unrelated operation.
"""
from __future__ import annotations

from dataclasses import dataclass
import re


@dataclass(frozen=True)
class WorkflowStep:
    number: int
    key: str
    label: str
    allowed_tools: frozenset[str]
    wait_for_user: bool = False


SCRIPT_TOOLS = frozenset({
    "project_state_read", "project_state_write", "read_file", "skills_list", "skills_read",
})
CHARACTER_TOOLS = frozenset({
    "generate_character_sheet", "handoff_character_grid", "get_asset_image",
    "create_character_package", "project_state_read", "project_state_write",
})
SCENE_TOOLS = frozenset({
    "generate_image_batch", "list_assets", "get_asset_image", "preview_asset_image",
    "review_media_evidence", "project_state_read", "project_state_write",
})
VIDEO_TOOLS = frozenset({
    "submit_video", "get_job", "preview_asset_video", "review_media_evidence",
    "transcribe_media_audio", "project_state_read", "project_state_write",
})
QC_TOOLS = frozenset({
    "review_media_evidence", "transcribe_media_audio", "preview_asset_video",
    "preview_edit_file", "project_state_read", "project_state_write",
})
EDIT_TOOLS = frozenset({
    "create_edit_timeline", "preview_edit_file", "review_media_evidence",
    "transcribe_media_audio", "project_state_read", "project_state_write",
})
SOUND_TOOLS = frozenset({
    "prepare_postproduction_audio", "replace_video_audio", "review_media_evidence",
    "transcribe_media_audio", "finish_reviewed_subtitles", "project_state_read",
    "project_state_write",
})
DELIVERY_TOOLS = frozenset({
    "register_edit_video", "promote_asset", "promote_assets_batch", "export_approved_video",
    "project_state_read", "project_state_write",
})

_CN_STEP = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6,
            "七": 7, "八": 8, "九": 9, "十": 10, "十一": 11, "十二": 12}
_DIRECT_ACTION = re.compile(r"生成|重拍|补拍|制作|剪辑|审核|检查|导出|交付|注册|提交|做")
_DIRECT_SCOPE = re.compile(r"S\d+|(?:\d+|[一二三四五六七八九十]+)\s*(?:镜|条|件|个|张|段|秒|集)|全量|全部|所有|整片|整集|指定", re.I)
_AMBIGUOUS_TASK = re.compile(r"是否|能否|可否|怎么|如何|讨论|建议|规划方案|先规划|仅规划|只规划")
SCENE_ROUTE_KEYWORDS = ("场景", "9宫格", "9宫", "九宫格", "机位", "房间布局")
SCENE_ROUTE_ACTIONS = re.compile(r"生成|重拍|重做|制作|执行|开始|出图")


def parse_scene_generation_directive(instruction: str) -> dict | None:
    """Deterministically route explicit scene-generation commands to step 5."""
    text = str(instruction or "")
    if not any(keyword in text for keyword in SCENE_ROUTE_KEYWORDS):
        return None
    if not SCENE_ROUTE_ACTIONS.search(text):
        return None
    return {"start_step": 5, "objective": text.strip()[:300],
            "source": "explicit_scene_keyword"}


def parse_explicit_execution_directive(instruction: str) -> dict | None:
    """Recognize a concrete, scoped step command without asking the model to plan it."""
    text = str(instruction or "")
    matches = list(re.finditer(
        r"从第\s*(\d{1,2}|十二|十一|十|[一二三四五六七八九])\s*步[^\r\n。！？!?.]{0,24}?(?:开始|起步)",
        text,
    ))
    if not matches:
        return None
    match = matches[-1]
    raw_step = match.group(1)
    step_number = int(raw_step) if raw_step.isdigit() else _CN_STEP.get(raw_step)
    if step_number not in range(1, 13):
        return None
    objective = text[match.end():]
    objective = re.split(r"[\r\n。！？!?]", objective, maxsplit=1)[0].strip(" ：:，,")
    prefix = text[max(0, match.start() - 16):match.start()]
    if not objective or _AMBIGUOUS_TASK.search(prefix) or _AMBIGUOUS_TASK.search(objective):
        return None
    if not _DIRECT_ACTION.search(objective) or not _DIRECT_SCOPE.search(objective):
        return None
    digest_match = re.search(r"(?:剧本[^\r\n]{0,32}?)?SHA(?:-?256)?\s*[=：:]\s*([a-f0-9]{64})", text, re.I)
    path_match = re.search(
        r"(?:剧本|脚本)(?:文件)?(?:路径|来源)?\s*[：:=]?\s*(['\"]?)(~[/\\][^\r\n\"'<>|]*?\.md|[A-Za-z]:\\[^\r\n\"'<>|]*?\.md)\1",
        text, re.I,
    )
    return {"start_step": step_number, "objective": objective[:300], "source": "explicit_user_instruction",
            "expected_script_sha256": digest_match.group(1).lower() if digest_match else None,
            "script_path": path_match.group(2).strip() if path_match else None}


def explicit_step(number: int) -> WorkflowStep | None:
    """Return the fixed, least-privilege tool set for an explicit numbered step."""
    steps = {
        1: WorkflowStep(1, "script", "剧本锁定", SCRIPT_TOOLS),
        2: WorkflowStep(2, "storyboard", "分镜", SCRIPT_TOOLS),
        3: WorkflowStep(3, "character_design", "角色定位", frozenset({"project_state_read", "project_state_write", "skills_list", "skills_read"})),
        4: WorkflowStep(4, "character_assets", "角色生成与交接", CHARACTER_TOOLS),
        5: WorkflowStep(5, "scene_assets", "场景图", SCENE_TOOLS),
        6: WorkflowStep(6, "video", "视频生成", VIDEO_TOOLS),
        7: WorkflowStep(7, "qc", "QC", QC_TOOLS),
        8: WorkflowStep(8, "retakes", "定向补拍", VIDEO_TOOLS),
        9: WorkflowStep(9, "edit", "剪辑", EDIT_TOOLS),
        10: WorkflowStep(10, "sound_subtitles", "声音与字幕", SOUND_TOOLS),
        11: WorkflowStep(11, "delivery", "交稿", DELIVERY_TOOLS),
        12: WorkflowStep(12, "director_review", "总导演审核", frozenset(), wait_for_user=True),
    }
    return steps.get(number)


def determine_step(state: dict, root_result: dict | None = None, goal_kind: str = "project",
                   instruction: str = "") -> WorkflowStep:
    """Resolve the next step only from durable state and actual receipts."""
    result = root_result or {}
    if parse_scene_generation_directive(instruction):
        return explicit_step(5)
    if goal_kind == "image":
        return WorkflowStep(4, "character_assets", "图片生成", CHARACTER_TOOLS | SCENE_TOOLS)
    if goal_kind == "video":
        return WorkflowStep(6, "video", "视频生成", VIDEO_TOOLS)
    script = state.get("script") if isinstance(state, dict) else None
    if not isinstance(script, dict) or not str(script.get("text") or "").strip():
        return WorkflowStep(1, "script", "剧本锁定", SCRIPT_TOOLS)

    from .shot_planning import validate_plan
    if not validate_plan(state).get("passed"):
        return WorkflowStep(2, "storyboard", "分镜", SCRIPT_TOOLS)

    shots = state.get("shots") or []
    required = {
        (item if isinstance(item, str) else item.get("name") if isinstance(item, dict) else None)
        for shot in shots for item in (shot.get("characters") or [])
    }
    required = {name.strip() for name in required if isinstance(name, str) and name.strip()}
    cast = [*(state.get("cast") or []), *(state.get("npc_cast") or [])]
    bound = {item.get("name") for item in cast if isinstance(item, dict) and item.get("asset_id")}
    if required - bound:
        return WorkflowStep(4, "character_assets", "角色生成与交接", CHARACTER_TOOLS)

    stage = str(state.get("stage") or "")
    current_tool = str(result.get("current_tool") or "")
    if stage in {"scene_reference", "scenes"} or current_tool.startswith("scene_reference:"):
        return WorkflowStep(5, "scene_assets", "场景图", SCENE_TOOLS)
    if stage in {"first_pass", "video"} or current_tool.startswith("first_pass:"):
        return WorkflowStep(6, "video", "视频生成", VIDEO_TOOLS)
    if stage in {"review", "retakes"} or current_tool.startswith(("review:", "retake:", "repair_plan:")):
        return WorkflowStep(7 if stage == "review" else 8, "qc" if stage == "review" else "retakes",
                            "QC" if stage == "review" else "定向补拍", QC_TOOLS if stage == "review" else VIDEO_TOOLS)
    if stage in {"assembly", "editing"} or current_tool.startswith("assemble:"):
        return WorkflowStep(9, "edit", "剪辑", EDIT_TOOLS)

    if state.get("delivery") or result.get("delivery_validation", {}).get("passed"):
        return WorkflowStep(12, "director_review", "总导演审核", frozenset(), wait_for_user=True)

    if result.get("picture_and_sound_locked"):
        subtitles = state.get("subtitles") or {}
        if subtitles.get("status") in {"rendered_pending_final_review", "reviewed"}:
            return WorkflowStep(11, "delivery", "交稿", DELIVERY_TOOLS)
        return WorkflowStep(10, "sound_subtitles", "声音与字幕", SOUND_TOOLS)
    if state.get("rough_cut") or result.get("assembly"):
        return WorkflowStep(7, "assembly_qc", "整片 QC", QC_TOOLS)

    # An unrecognized state is a code/state reconciliation problem. Do not hand
    # the whole tool catalogue to a model and let it guess a transition.
    return WorkflowStep(12, "decision_required", "需要总导演决策", frozenset(), wait_for_user=True)
