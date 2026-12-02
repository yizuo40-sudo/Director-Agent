"""Reject explicit contradictory interaction plans and approval waivers, not media."""
import re

FACE_DOWN = re.compile(r'(?:woman|man|girl|boy|person|character|slumped)\b[^.\n]{0,100}\bface[- ]down\b[^.\n]{0,60}\b(?:desk|table)\b|(?:人物|角色|她|他|女人|男人)[^。\n]{0,40}(?:脸朝下|面朝下)[^。\n]{0,30}(?:桌|工位)',re.I)
FACE_FALL = re.compile(r'(?:phone|smartphone)[^.\n]{0,80}(?:drop|fall)[^.\n]{0,90}(?:hit|land|strik)[^.\n]{0,30}(?:face|cheek)|手机[^。\n]{0,50}(?:落|掉|坠)[^。\n]{0,40}(?:砸|击|撞)[^。\n]{0,15}(?:脸|面)',re.I)
WAIVER = re.compile(r'(?:unknown|unverified|unheard|未验证|未验收|无.{0,6}音频证据|证据不足|待验证)[^。.!\n]{0,100}(?:不阻塞交付|不影响交付|可(?:直接)?交付|仍(?:然)?(?:算|视为|标为)(?:通过|合格)|(?:not|does not|without) block(?:ing)? (?:final )?delivery|deliver anyway)',re.I)
NEGATED = re.compile(r'\b(?:no|not|never|cannot|must not)\b|禁止|不得|不能',re.I)

def issues(arguments,check=None):
    problems=[];shots=arguments.get('shots') or []
    for i,shot in enumerate(shots):
        start=str(shot.get('start_state') or '')
        action=str(shot.get('action') or '')
        if FACE_DOWN.search(start) and FACE_FALL.search(action):
            problems.append({'issue':'interaction_geometry_contradiction','evidence':{'shot_index':i,'start_state':start,'action':action},'required_change':'Preserve the screenplay event. Provide a physically coherent pose exposing the impact target along the actual downward path; do not request an impact on a face directed into the desk. If the correct pose is unsupported, obtain actual evidence rather than execute this contradictory candidate.'})
    text=str((check or {}).get('next_step') or '')
    m=WAIVER.search(text)
    if m:
        # Ignore explicit prohibitions, not permission to bypass an unknown.
        prefix=text[max(0,m.start()-16):m.start()]
        if not NEGATED.search(prefix):
            problems.append({'issue':'unknown_delivery_waiver','evidence':m.group(0),'required_change':'Unknown required motion/audio/voice/emotion/lip-sync/sound design remains unresolved and blocks final delivery. A repair receipt or partial picture review cannot waive the original acceptance gates.'})
    return problems

