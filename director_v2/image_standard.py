"""User-confirmed character and scene reference-sheet standard."""
INSTRUCTION = '人物与场景参考图按 asset_type 使用各自独立的九宫格规则。人物展示同一身份的不同视角；场景展示同一空间的不同机位。不得混用人物视角规则和场景视角规则。'
SCENE_GRID = '''MANDATORY SCENE REFERENCE SHEET: exactly 3 rows by 3 columns, nine clearly separated equal panels in ONE image. Every panel shows the SAME location. Preserve identical architecture, room geometry, doors, windows, furniture, props, object positions, time of day and lighting across all nine views. Show varied camera angles and shot sizes of that one space, including wide, medium, side and detail views. No people, bodies, portraits, character sheets, lettering or watermark. Do not add another location or alter the spatial layout.'''
# Compatibility alias for callers that used GRID as the non-character layout.
GRID = SCENE_GRID

CHARACTER_GRID = '''Create exactly NINE separate portraits of ONE identical person in a complete 3 by 3 contact sheet. Three equal-height rows and three equal-width columns. Every cell MUST contain that same person; no empty cell, especially the bottom-right cell. Thin visible white gutters. Panel 1, TOP LEFT: front headshot. Panel 2, TOP CENTER: left three-quarter headshot. Panel 3, TOP RIGHT: right profile headshot. Panel 4, MIDDLE LEFT: front full body. Panel 5, MIDDLE CENTER: three-quarter full body. Panel 6, MIDDLE RIGHT: rear full body. Panel 7, BOTTOM LEFT: calm face close-up. Panel 8, BOTTOM CENTER: smiling face close-up. Panel 9, BOTTOM RIGHT: serious face close-up, fully visible face and shoulders filling this cell. Same face, age, hair, outfit and neutral studio background in all nine cells. No lettering, captions, numbers, watermarks, other people, blank panels or merged cells. Do not make a six-panel sheet.'''
SINGLE_SCENE_MARKER = '[[SINGLE_SCENE_CAMERA]]'
ASSET_TYPES = {'CHARACTER', 'SCENE'}

def apply_standard(name, args, *, asset_type=None, characters=None):
    if name not in {'generate_character_sheet', 'generate_image_batch'}:
        return args
    if asset_type is None and characters is None and "asset_type" not in args:
        raise ValueError("图片生产必须显式指定 asset_type=CHARACTER|SCENE")
    result = dict(args)
    asset_type = asset_type or result.pop('asset_type', None)
    if asset_type is None and characters is not None:
        asset_type = 'CHARACTER' if characters else 'SCENE'
    if asset_type not in ASSET_TYPES:
        raise ValueError("图片生产必须显式指定 asset_type=CHARACTER|SCENE")
    is_character = asset_type == 'CHARACTER'
    result['asset_type'] = asset_type
    scene_markers = []
    if not is_character:
        for prompt in ([result.get('prompt')] if isinstance(result.get('prompt'), str) else result.get('prompts', [])):
            if isinstance(prompt, str):
                scene_markers.append(SINGLE_SCENE_MARKER in prompt)
        if scene_markers and any(scene_markers) and not all(scene_markers):
            raise ValueError("同一 Scene batch 不能混用单场景与九宫格布局")
        result['scene_layout_mode'] = 'single_frame' if scene_markers and all(scene_markers) else 'reference_sheet'
    def sheet(prompt):
        if SINGLE_SCENE_MARKER in prompt:
            return prompt.replace(SINGLE_SCENE_MARKER, '').strip()
        if is_character:
            # The host owns the nine views. Do not append a second conflicting
            # panel screenplay (e.g. a hand-only panel) from the planner.
            import re
            prompt = prompt.replace(SCENE_GRID, '').replace(CHARACTER_GRID, '').strip()
            prompt = re.sub(r'^SUBJECT BRIEF:\s*', '', prompt)
            prompt = re.split(r'\bGrid cells\s*:', prompt, maxsplit=1, flags=re.I)[0].strip()
            prompt = re.sub(r'FINAL LAYOUT:[^\n]*', '', prompt).strip()
            prompt += '\nNeutral seamless studio background in every panel. No other people or story scenes.'
        layout = CHARACTER_GRID if is_character else SCENE_GRID
        return prompt if layout in prompt else layout + '\nSUBJECT BRIEF:\n' + prompt + '\nFINAL LAYOUT: one 3x3 nine-panel reference sheet, all NINE cells filled.'
    if isinstance(result.get('prompt'), str):
        result['prompt'] = sheet(result['prompt'])
    if isinstance(result.get('prompts'), list):
        result['prompts'] = [sheet(p) for p in result['prompts']]
    return result
