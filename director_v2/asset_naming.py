"""Reference naming uses the production request, never generic grid boilerplate."""
import re


def reference_kind(task, roster):
    instruction = task.get("instruction", "")
    if re.search(r"场景图|场景九宫格|场景参考|生成场景|场景.*出图", instruction):
        return "场景图"
    if roster or task.get("tool_name") == "generate_character_sheet":
        return "角色图"
    if re.search(r"角色|人物|主角", instruction):
        return "角色图"
    return None
