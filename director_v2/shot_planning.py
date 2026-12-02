"""Separate story scenes, generated takes and final edit duration."""
import math
import re

POLICY = '''导演分镜推理规则：场景/剧情段落不等于生成镜头。先读取整集目标时长、场景顺序、对白和动作；按自然说话、反应、停顿与转场估时，再拆连续镜头。不要从模型单次时长上限倒推剧情长度。
一个生成镜头只负责同一时空的一段连续动作/表演；不同地点、前后时间、快切蒙太奇或多次切镜必须拆开，留到剪辑连接。长对白按语义和反应镜头拆，不能在8秒里塞完30秒戏。
shots每项保存shot_id、scene_id、duration_s（生成秒数）、edit_duration_s（预计采用秒数）、action、camera、dialogue、characters及acceptance。continuous_action必须为true，表示已核对其为单个连续镜头。快切/蒙太奇写入edit_notes，不能作为单条生成动作。
优先生成3–8秒的短镜头；确需持续表演的9–15秒单镜头可单独生成，多镜头批次每段仍为3–8秒。原作2秒闪回可以生成3秒后正常裁取2秒。
整集按edit_duration_s合计核对原剧本的目标时长和剧情覆盖；生成秒数不能冒充成片秒数。明显缩短或漏戏必须补足分镜；禁止循环、重复对白、慢放或空镜凑时长。目标为约数，可随自然节奏小幅变化，不能把150秒整集压成85秒而不说明。
手持手机等手-道具交互必须先描述起始握持（哪只手、朝向、与身体的空间关系），再写一个主动作的起点、路径、接触和受支撑的结束状态。轨迹须符合重力和实际施力：不能把自由下落写成无外力横向飞行，也不能让松手后的手机无人支撑地悬停贴脸。手机文字若已获用户批准转后期聊天气泡，只生成看手机/打字的画面动作，不能为了汉字反复补拍。静止或低幅度机位优先用于排查复杂交互，不同时堆叠多个反应、轨迹和运镜；不得删除原剧情必需动作。困难动作考虑实际工具支持的首帧或动作参考，先查真实schema；人物/场景参考不等于动作参考，未接入不得虚构调用。
保存分镜后先核对planning_validation。未通过就修正计划；通过仅表示结构和时长预算可执行，不证明剧情、画面、声音已经验收。首轮拍摄、审片、修复、剪辑、全片审核和字幕依次推进。'''

def target_seconds(state):
    script=state.get('script') or {}
    text=script.get('text','') if isinstance(script,dict) else ''
    line=next((line for line in text[:1200].splitlines() if '时长' in line),'')
    seconds=re.search(r'[（(]\s*(\d+(?:\.\d+)?)\s*秒',line)
    if seconds:return float(seconds[1])
    minutes=re.search(r'(\d+(?:\.\d+)?)\s*分(?:钟)?\s*(?:(\d+)\s*秒)?',line)
    if minutes:return float(minutes[1])*60+float(minutes[2] or 0)
    seconds=re.search(r'(\d+(?:\.\d+)?)\s*秒',line)
    return float(seconds[1]) if seconds else None

def validate_plan(state):
    shots=state.get('shots')
    issues=[]; total=0; seen=set()
    if not isinstance(shots,list) or not shots:
        return {'passed':False,'issues':['尚无逐镜分镜shots；先按原剧本拆分连续镜头。'],'target_seconds':target_seconds(state)}
    for i,s in enumerate(shots):
        if not isinstance(s,dict):issues.append(f'镜头{i+1}必须是对象');continue
        name=s.get('shot_id') or f'镜头{i+1}'
        if 'subject_focus' in s:
            from .subject_focus import validate_focus
            try:validate_focus(s['subject_focus'])
            except ValueError as exc:issues.append(f'{name}: {exc}')
        if not s.get('shot_id') or name in seen:issues.append(f'{name}缺少唯一shot_id')
        seen.add(name)
        if not s.get('scene_id'):issues.append(f'{name}缺少所属scene_id，不能把场景大段直接当镜头')
        duration=s.get('duration_s');edit=s.get('edit_duration_s',duration)
        def number(v):return isinstance(v,(int,float)) and not isinstance(v,bool) and math.isfinite(v)
        if not number(duration) or not 3<=duration<=15:issues.append(f'{name}生成时长须为3–15秒')
        if not number(edit) or edit<=0 or (number(duration) and edit>duration):issues.append(f'{name}采用时长须为正数且不超过生成时长')
        else:total+=edit
        for transition in s.get('edit_after',[]):
            if not isinstance(transition,dict) or transition.get('black') is not True or not number(transition.get('duration')) or not 0<transition['duration']<=3:
                issues.append(f'{name}黑屏剪辑转场格式或时长无效')
            else:total+=transition['duration']
        if s.get('continuous_action') is not True:issues.append(f'{name}尚未确认是一个连续动作镜头')
        action=str(s.get('action') or '')
        if not action.strip():issues.append(f'{name}缺少具体动作')
        if re.search(r'快切|蒙太奇|→|montage|\bcut to\b|\bjump cut\b',action,re.I):
            issues.append(f'{name}含多个切镜/蒙太奇，须拆成独立生成镜头，在剪辑连接')
    target=target_seconds(state)
    if target and abs(total-target)>max(5,target*.1):
        issues.append(f'原剧本约{target:g}秒，当前采用时长合计{total:g}秒；先按剧情/对白/表演拆镜并核对覆盖，不允许填充凑时长')
    return {'passed':not issues,'issues':issues,'shot_count':len(shots),'edit_seconds':total,'target_seconds':target,
            'scope':'结构与时长预算校验；不代替剧情覆盖、画面和声音审查'}
