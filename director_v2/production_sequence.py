"""Host-owned first-pass queue and ordering; the model supplies shot decisions."""
import asyncio
import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from .shot_planning import POLICY, validate_plan
from .service import _assets

LEGACY_CLEAN_FOOTAGE = ('Clean source footage with synchronized audible original dialogue and diegetic sound. '
    'NO subtitles, NO captions, NO dialogue text overlay, NO title cards, NO end credits, NO watermark. '
    'Never render instructions as visible words. Spoken dialogue is audio only; captions are added after final editing. '
    'Preserve night/day and the exact lighting in this shot; do not default to daylight. Do not mute the soundtrack. No narrator.')

CLEAN_FOOTAGE = ('Clean source footage. NO subtitles, NO captions, NO dialogue text overlay, '
    'NO title cards, NO end credits, NO watermark. Never render instructions as visible words. '
    'Preserve the specified time of day and lighting. No narrator.')

def prepare_source_video_args(args):
    """One visual constraint block; audio intent belongs in soundscape, never force speech."""
    from copy import deepcopy
    prepared=deepcopy(args)
    def without_policy(value):
        return str(value or '').replace(LEGACY_CLEAN_FOOTAGE,'').replace(CLEAN_FOOTAGE,'').strip()
    for field in ('prompt','style'):
        if field in prepared:prepared[field]=without_policy(prepared[field])
    shots=prepared.get('shots')
    if isinstance(shots,list) and shots:
        for shot in shots:
            if 'action' in shot:shot['action']=without_policy(shot['action'])
            shot['forbidden_shortcuts']=(without_policy(shot.get('forbidden_shortcuts'))+' '+CLEAN_FOOTAGE).strip()
    else:prepared['prompt']=(prepared.get('prompt','')+' '+CLEAN_FOOTAGE).strip()
    return prepared

def digest(value):
    return hashlib.sha256(json.dumps(value,ensure_ascii=False,sort_keys=True).encode()).hexdigest()[:20]

def stale_translated_dialogue_rejection(pending):
    """Retry planning only for the archived English-vs-source dialogue false rejection."""
    from .scene_reference import evidence
    path=(pending or {}).get('plan_evidence_file')
    sha,plan=evidence(path)
    error=str(plan.get('execution_error') or '')
    return bool(sha and plan.get('decision')=='retake' and plan.get('schema_valid') is False
        and '合同对白未保留在生成参数' in error)

def pipeline_state(state):
    p=state.get('production_pipeline') or {}
    shots=state.get('shots') or []
    version=digest({'revision':state.get('script_revision'),'shots':shots})
    if p.get('plan_id')==version:
        return {**p,'takes':{k:v for k,v in p.get('takes',{}).items() if v.get('plan_id')==version}}
    return {'plan_id':version,'stage':'first_pass','takes':{},'reviews':{}}

def remaining(state):
    p=pipeline_state(state)
    return [s for s in state.get('shots',[]) if not (p.get('takes',{}).get(s['shot_id']) or {}).get('asset_id')]

def dialogue_lines_for_shot(shot,state):
    """Extract spoken lines verbatim from the locked script section for a shot."""
    script=(state.get('script') or {}).get('text') or ''
    match=re.fullmatch(r'S(\d+)',str(shot.get('shot_id') or '').upper())
    if not script or not match:return []
    wanted=int(match.group(1))
    headings=list(re.finditer(r'(?m)^\s*\*\*S(\d+)\*\*\s*$',script))
    section=None
    for index,heading in enumerate(headings):
        if int(heading.group(1))==wanted:
            end=headings[index+1].start() if index+1<len(headings) else len(script)
            next_section=re.search(r'(?m)^\s*##\s+',script[heading.end():end])
            if next_section:end=heading.end()+next_section.start()
            section=script[heading.end():end]
            break
    if section is None:return []
    speakers={'陈默':('S1','Chen Mo',False),'老陈':('S2','Lao Chen',False),'女儿':('S3','Daughter',True)}
    output=[];carry=None
    for line in section.splitlines():
        stripped=line.strip()
        if not stripped:
            carry=None
            continue
        if '字幕' in stripped or '黑屏' in stripped:
            carry=None
            continue
        quote=re.search(r'["“](.+?)["”]',stripped)
        prefix=stripped[:quote.start()] if quote else stripped
        named=next((name for name in speakers if name in prefix),None)
        if quote and named:
            speaker=named
            text=quote.group(1).strip()
            carry=speaker
        elif quote and stripped.startswith(('"','“')) and carry:
            speaker=carry
            text=quote.group(1).strip()
        else:
            if stripped.startswith(tuple(speakers)):
                carry=next(name for name in speakers if stripped.startswith(name))
            continue
        if not text:continue
        speaker_id,speaker_en,voiceover=speakers[speaker]
        output.append({'speaker_id':speaker_id,'speaker_en':speaker_en,
                       'delivery_en':'speaks naturally in a restrained conversational delivery',
                       'language':'Chinese','text':text,**({'voiceover':True} if voiceover else {})})
    return output

def raw_video_args(shot,state):
    chars=shot.get('characters') or []
    refs=[c.get('asset_id') for c in chars if isinstance(c,dict) and c.get('asset_id')]
    from .cinematic_preferences import cast_rows
    known={r.get('asset_id') for r in cast_rows(state) if isinstance(r,dict)}
    if not refs or any(r not in known for r in refs):
        raise ValueError('镜头必须绑定当前已验收人物asset_id，不能猜参考图')
    override=(state.get('generation_prompt_overrides') or {}).get(shot.get('shot_id'))
    action=override if isinstance(override,str) and override.strip() else shot.get('prompt_en')
    if not isinstance(action,str) or len(action.strip())<8:
        raise ValueError('分镜缺少英文视觉prompt_en；对白另存dialogue，不能把说明文字画进画面')
    duration=shot['duration_s']
    if int(duration)!=duration:raise ValueError('生成秒数必须是整数，剪辑采用时长可为小数')
    dialogue_lines=dialogue_lines_for_shot(shot,state)
    sound=(shot.get('soundscape_en') or 'Audible natural location ambience and synchronized foley.')
    if not dialogue_lines and shot.get('soundscape_en') and 'No spoken dialogue' not in sound:
        sound=sound.rstrip('. ')+'. No spoken dialogue; preserve the specified quiet ambience.'
    from .scene_reference import reference_for
    scene_ref=reference_for(state,shot['shot_id'])
    return {**({'scene_asset_id':scene_ref['asset_id']} if scene_ref else {}),'prompt':action,'character_asset_ids':list(dict.fromkeys(refs)),
        'shots':[{'duration':int(duration),'start_state':shot.get('start_state_en','Same approved character in the specified setting.'),
                  'action':action,'completion_evidence':shot.get('acceptance_en') or shot.get('acceptance','Visible completion of this single action.'),
                  'end_state':shot.get('end_state_en','The specified action ends naturally.'),'forbidden_shortcuts':CLEAN_FOOTAGE,
                  'dialogue_lines':dialogue_lines}],
        'duration':max(5,int(duration)),'aspect':state.get('aspect','16:9'),'resolution':state.get('resolution','0.6'),
        'scene':shot.get('scene_en') or shot.get('scene',''),'style':'Live-action drama. Match the specified time of day.',
        'camera':shot.get('camera_en') or shot.get('camera',''),'soundscape':sound,'music':'N/A','seed_policy':'randomize'}

def bind_approved_character_assets(state):
    """Resolve storyboard role names to already accepted project cast assets.

    Planning intentionally describes characters by name only. The host binds
    those names to real, reviewed package references immediately before scene
    preparation/filming; it never asks the model to invent asset IDs.
    """
    from .cinematic_preferences import cast_rows
    approved = {}
    known_by_name = {}
    npc_names = {row.get('name') for row in state.get('npc_cast', []) if isinstance(row, dict)}
    npc_binding = state.get('npc_cast_binding') or {}
    for row in cast_rows(state):
        if not isinstance(row, dict) or not isinstance(row.get('name'), str) or not row['name'].strip():
            continue
        asset_id = row.get('asset_id')
        if not isinstance(asset_id, str) or not asset_id:
            continue
        known_by_name.setdefault(row['name'], set()).add(asset_id)
        if row.get('name') in npc_names:
            accepted = bool(row.get('character_package_id') and row.get('image_sha256')
                            and npc_binding.get('evidence_file') and npc_binding.get('evidence_sha256')
                            and npc_binding.get('script_revision') == state.get('script_revision'))
        else:
            accepted = (row.get('character_review_status') == 'pass'
                        and bool(row.get('character_package_id')))
        if not accepted:
            continue
        if row['name'] in approved and approved[row['name']] != asset_id:
            raise ValueError(f"角色 {row['name']} 有多个已验收参考 asset_id，需先消歧")
        approved[row['name']] = asset_id

    bound_shots = []
    for shot in state.get('shots', []):
        updated = dict(shot)
        characters = shot.get('characters') or []
        bound = []
        for character in characters:
            if isinstance(character, str):
                name, details = character.strip(), {}
            elif isinstance(character, dict):
                name, details = str(character.get('name') or '').strip(), dict(character)
            else:
                raise ValueError(f"镜头 {shot.get('shot_id', 'unknown')} 有无效角色项，不能绑定素材")
            asset_id = details.get('asset_id')
            if asset_id:
                if asset_id not in known_by_name.get(name, set()):
                    raise ValueError(f"镜头 {shot.get('shot_id', 'unknown')} 的角色 {name} 引用了未登记或不匹配的 asset_id")
            else:
                asset_id = approved.get(name)
            if not name or not asset_id:
                raise ValueError(f"镜头 {shot.get('shot_id', 'unknown')} 的角色 {name or 'unknown'} 没有已验收角色包")
            bound.append({**details, 'name': name, 'asset_id': asset_id})
        updated['characters'] = bound
        bound_shots.append(updated)
    return bound_shots

def evidence_digest(filename):
    try:return hashlib.sha256(Path(filename).read_bytes()).hexdigest()
    except (OSError,TypeError):return None

def bind_review_evidence(observed,review,shot_id,plan_id,script_revision):
    """Attach the verified state binding to the archived review payload before diagnosis."""
    if not isinstance(observed,dict):
        raise ValueError('Archived review evidence must be an object')
    evidence_file=review.get('evidence_file')
    expected=review.get('evidence_sha256')
    actual=evidence_digest(evidence_file)
    if not evidence_file or not expected or actual!=expected:
        raise ValueError('Archived review evidence hash does not match the selected review record')
    if observed.get('asset_id') not in (None,review.get('asset_id')):
        raise ValueError('Archived review evidence asset does not match the selected take')
    return {**observed,'asset_id':review.get('asset_id'),'evidence_file':evidence_file,
        'evidence_sha256':actual,'shot_id':shot_id,'plan_id':plan_id,
        'script_revision':script_revision}

def review_matches(state,shot_id,review):
    from .identity_census import recheck_required
    if recheck_required(state,shot_id,review):return False
    p=pipeline_state(state)
    take=p.get('takes',{}).get(shot_id) or {}
    from .scene_reference import reference_for
    scene_ref=reference_for(state,shot_id)
    if isinstance(state.get('script'),dict) and state['script'].get('text'):
        if not scene_ref or not review or review.get('scene_asset_id')!=scene_ref['asset_id'] or review.get('scene_reference_sha256')!=scene_ref['evidence_sha256']:
            return False
    from .phone_chat import review_matches as phone_review_matches
    if not phone_review_matches(state,shot_id,review):return False
    return bool(review and take.get('asset_id') and
        review.get('asset_id')==take['asset_id'] and
        review.get('plan_id')==p['plan_id'] and
        review.get('script_revision')==state.get('script_revision') and
        review.get('evidence_sha256') and
        review['evidence_sha256']==evidence_digest(review.get('evidence_file')))

def review_protocol_held(state,shot_id):
    hold=(state.get('media_review_protocol_holds') or {}).get(shot_id) or {}
    take=pipeline_state(state).get('takes',{}).get(shot_id) or {}
    from .scene_reference import reference_for
    ref=reference_for(state,shot_id)
    return bool(hold.get('status')=='needs_protocol_repair' and hold.get('asset_id')==take.get('asset_id') and
        hold.get('plan_id')==pipeline_state(state)['plan_id'] and hold.get('script_revision')==state.get('script_revision') and
        ref and hold.get('scene_asset_id')==ref['asset_id'] and hold.get('scene_reference_sha256')==ref['evidence_sha256'] and
        hold.get('evidence_sha256') and hold['evidence_sha256']==evidence_digest(hold.get('evidence_file')))


def review_approved(state, shot_id, review):
    """Automatic evidence cannot waive a recorded supplemental requirement."""
    if review_protocol_held(state,shot_id):return False
    if not review_matches(state, shot_id, review) or review.get('passed') is not True:
        return False
    if isinstance(state.get('script'),dict) and state['script'].get('text') and review.get('checks',{}).get('scene_consistency')!='pass':
        return False
    shot=next((item for item in state.get('shots',[]) if item.get('shot_id')==shot_id),{})
    # Overall admission is stricter than sampled-frame/signal detector results.
    # A required continuous take cannot enter formal editing while its motion is unknown.
    if shot.get('continuous_action') is True and review.get('checks',{}).get('continuous_action')!='pass':
        return False
    hold = (state.get('review_holds') or {}).get(shot_id)
    if not hold:
        return True
    return bool(hold.get('status') == 'pass' and
        hold.get('asset_id') == review.get('asset_id') and
        hold.get('plan_id') == pipeline_state(state)['plan_id'] and
        hold.get('script_revision') == state.get('script_revision') and
        hold.get('evidence_sha256') and
        hold['evidence_sha256'] == evidence_digest(hold.get('evidence_file')))


def review_passed(checks):
    return all(checks.get(k)=='pass' for k in ('picture','coverage','audio','subtitles')) and checks.get('identity') in {'pass','not_applicable'}

def phase_error(state,name,verified_reviews=None,picture_locked=False,arguments=None):
    if not isinstance(state.get('script'),dict) or not state['script'].get('text'):return None
    if name=='submit_video':
        shot_id=(state.get('execution_attempt') or {}).get('shot_id')
        deferred=(state.get('deferred_repairs') or {}).get(shot_id) or {}
        take=pipeline_state(state).get('takes',{}).get(shot_id) or {}
        if (deferred.get('status') in {'needs_local_repair','needs_evidence','needs_capability','needs_plan_revision'} and deferred.get('asset_id')==take.get('asset_id') and
            deferred.get('plan_id')==pipeline_state(state)['plan_id']):
            from .repair_admission import admitted_plan
            if arguments is None or not admitted_plan(state,shot_id,(verified_reviews or {}).get(shot_id),arguments):
                return '该镜头已登记未决取证/局部修复；保留证据，不能绕过待办继续盲目生成。'
    guarded={'review_media_evidence','transcribe_media_audio','create_edit_timeline','finish_reviewed_subtitles','register_edit_video','promote_asset','promote_assets_batch'}
    if name not in guarded:return None
    p=pipeline_state(state)
    if not validate_plan(state)['passed'] or remaining(state):
        return '先完成全部镜头的首轮无字幕有声素材，再统一内容验收；不能提前审一段、剪辑或加字幕。'
    if name in {'create_edit_timeline','finish_reviewed_subtitles','register_edit_video','promote_asset','promote_assets_batch'}:
        reviews=verified_reviews or {}
        from .candidate_safety import pending_for
        if any(pending_for(state,key) for key in p.get('takes',{})):
            return '新补拍候选尚待审核比较，不能绕过旧素材位置进行正式剪辑或交付。'
        if not all(review_approved(state,s['shot_id'],reviews.get(s['shot_id'])) for s in state['shots']):
            return '片段验收/补拍尚未全部通过，不能开始正式剪辑、加字幕或晋级交付。'
    if name=='finish_reviewed_subtitles' and not picture_locked:
        return '先完成无字幕剪辑和整片画面声音验收，再统一添加字幕。'
    return None

def scene_sections(text):
    headings=list(re.finditer(r'^###\s+【场景[^\n]+',text,re.M))
    scenes=[]
    for i,heading in enumerate(headings):
        times=re.search(r'(\d+):(\d+)\s*[-–—]\s*(\d+):(\d+)',heading.group())
        if not times:return []
        a,b,c,d=map(int,times.groups());budget=c*60+d-a*60-b
        if budget<=0:return []
        body=text[heading.start():headings[i+1].start() if i+1<len(headings) else len(text)]
        visual=body.split('**画面**',1)[-1].split('**声音**',1)[0]
        beats=[line[2:].strip() for line in visual.splitlines() if line.startswith('- ')]
        if not beats:
            beats=[line.strip() for line in visual.splitlines() if re.match(r'\|\s*\d+\s*\|',line)]
        scenes.append({'scene_id':f'SC{i+1}','seconds':budget,'text':body,'beats':{f'B{j+1}':v for j,v in enumerate(beats)}})
    return scenes

def normalize_scene(scene,shots):
    result=[]
    for original in shots:
        s=dict(original)
        beats=s.get('source_beats',[])
        black=bool(beats) and all(str(scene['beats'].get(b,'')).strip('。.!！ ') in {'黑屏','黑场'} for b in beats)
        if black and result and isinstance(s.get('edit_duration_s'),(int,float)) and 0<s['edit_duration_s']<=3:
            previous=result[-1]
            previous['edit_after']=[*previous.get('edit_after',[]),{'black':True,'duration':s['edit_duration_s'],'source_beats':beats,'label':'原剧本黑屏转场'}]
            previous['source_beats']=list(dict.fromkeys([*previous.get('source_beats',[]),*beats]))
            continue
        if isinstance(s.get('duration_s'),(int,float)) and 0<s['duration_s']<3:
            s.setdefault('edit_duration_s',s['duration_s'])
            s['duration_s']=3
        result.append(s)
    return result

def planning_visual_args(shot):
    """Only validate visual requirements here; assets are admitted at filming."""
    action=shot.get('prompt_en')
    if not isinstance(action,str) or len(action.strip())<8:
        raise ValueError('分镜缺少英文视觉prompt_en')
    return {'prompt':action,'camera':shot.get('camera','')}

def scene_issues(scene,shots,state):
    check=validate_plan({**state,'script':{'text':f'时长{scene["seconds"]}秒'},'shots':shots})
    issues=list(check['issues'])
    # Scene ranges guide pacing, while the original whole-episode validator is
    # the authoritative duration gate. Do not force padding of a complete scene.
    if abs(check.get('edit_seconds',0)-scene['seconds'])>max(1,min(5,scene['seconds']*.2)):issues.append(f'本场参考预算{scene["seconds"]}秒，当前{check.get("edit_seconds",0)}秒，偏差过大；按对白与动作修正，禁止重复素材凑时长')
    covered=set()
    for shot in shots:
        try:planning_visual_args(shot)
        except (TypeError,KeyError,ValueError) as exc:issues.append(str(shot.get('shot_id'))+': '+str(exc))
        if shot.get('scene_id')!=scene['scene_id']:issues.append('scene_id必须为'+scene['scene_id'])
        ids=shot.get('source_beats',[])
        if not isinstance(ids,list) or not ids:issues.append('每镜必须有source_beats，对应原剧本画面事件')
        else:covered.update(str(x) for x in ids)
    missing=set(scene['beats'])-covered
    if missing:issues.append('遗漏原剧本画面事件：'+','.join(sorted(missing)))
    if covered-set(scene['beats']):issues.append('source_beats包含不存在的原剧本事件')
    return issues

async def plan_scenes(director,root,state,scenes):
    from .cinematic_preferences import context,cast_rows,visual_issues,read
    preferences=context(director,state)
    sid=root['session_id'];key=digest({'script':state['script'],'revision':state.get('script_revision'),'cast':cast_rows(state),'preferences':preferences})
    checkpoint=(root.get('result') or {}).get('scene_planning',{})
    done=dict(checkpoint.get('scenes',{})) if checkpoint.get('key')==key else {}
    for scene in scenes:
        scene_id=scene['scene_id']
        if scene_id in done and not scene_issues(scene,done[scene_id],state):continue
        saved=(checkpoint.get('candidates') or {}).get(scene_id,{}) if checkpoint.get('key')==key else {}
        candidate=saved.get('candidate');errors=scene_issues(scene,candidate['shots'],state) if candidate else []
        repair_counts={}
        for attempt in range(4):
            instruction=POLICY+('\n'+preferences['rules'] if preferences else '')+'\n只规划当前一场，不调用工具，返回JSON对象{ "shots": [...] }。按原剧本全部画面事件和声音，安排自然节奏。首轮素材无字幕有声；字幕、OS文字、手机精确文字与快切转场记录edit_notes，留待剪辑实现，不烧入原始片段。不同地点/时间必须拆镜。'
            instruction+='\n每镜字段：shot_id（场景ID加序号）、scene_id、duration_s（3到8整数优先）、edit_duration_s、continuous_action:true、action、prompt_en（英文视觉动作，不写对白译文或要画出的文字）、soundscape_en、dialogue（真实口播中文；打字和字幕不是口播）、characters:[{name}]（角色需求，不填asset_id）、acceptance、source_beats:[原剧本事件ID]。道具镜头也绑定所属角色参考，但明确人物不必入画。每镜短小明确，不能用一个长镜头包揽多个切镜。'
            timing_only=bool(candidate and errors and all('时长' in issue for issue in errors))
            binding_only=bool(candidate and any('asset_id' in issue for issue in errors))
            mode='bindings' if binding_only else 'timing' if timing_only else 'draft'
            repair_counts[mode]=repair_counts.get(mode,0)+1
            if repair_counts[mode]>2:break
            request={'production_preferences':preferences,'scene':scene,'cast':cast_rows(state),'previous_candidate':candidate,'corrections':errors,'duration_budget_seconds':scene['seconds']}
            if timing_only:
                instruction='你是剪辑节奏规划师。现有镜头动作、对白、角色不可修改，只修正采用时长。返回JSON {"timing":[{"shot_id":"原ID","edit_duration_s":数字,"reason":"按该镜头动作/对白所需时间说明"}]}。必须覆盖每个镜头一次。所有采用时长加已有edit_after黑屏时长之和必须等于本场预算。特写插入和短反应可以1-2秒，对白必须按真实说话速度保留足够时间；禁止重复、慢放、空镜凑时长。只返回时长表，不重写镜头。'
            if binding_only:
                instruction='只修复角色参考绑定，不改动作、对白、时长。返回JSON {"bindings":[{"shot_id":"原ID","characters":[{"name":"已提供的角色名","asset_id":"真实ID"}]}]}。逐镜使用当前cast已有真实ID；道具镜头绑定其所属人物；办公室同事镜头依原剧本选择已有同事角色，不能猜ID或把不存在的配角伪装成主角。只返回需修改的镜头，至少一条。'
            checkpoint={**checkpoint,'key':key,'scenes':done,'current_scene':scene_id,'attempt':attempt+1,'step':mode}
            director.update(root['task_id'],'planning',current_tool='plan_scene:'+scene_id+':'+mode,scene_planning=checkpoint,read_only_rounds=0)
            while await director.busy():await asyncio.sleep(5)
            async with director.model_lock:
                answer=await asyncio.to_thread(director.kernel.director_turn,sid,[{'role':'user','content':json.dumps(request,ensure_ascii=False)}],instruction,[],json_mode=True,output_tokens=6000)
            raw=str(answer.get('content') or '').strip()
            if raw.startswith('```'):raw=raw[raw.find('\n')+1:raw.rfind('```')].strip()
            director.capabilities.archive_result(sid,'scene-plan-'+scene_id,raw)
            try:
                response=json.loads(raw)
                if binding_only:
                    bindings=response['bindings'];existing={s['shot_id']:s for s in candidate['shots']}
                    if not bindings:raise ValueError('角色绑定修正表为空')
                    for binding in bindings:existing[binding['shot_id']]['characters']=binding['characters']
                elif timing_only:
                    rows=response['timing'];table={r['shot_id']:r for r in rows}
                    if len(rows)!=len(candidate['shots']) or set(table)!={s['shot_id'] for s in candidate['shots']}:raise ValueError('时长修正表须与原镜头一一对应')
                    for s in candidate['shots']:
                        timing=table[s['shot_id']];seconds=timing['edit_duration_s']
                        if not isinstance(seconds,(int,float)) or isinstance(seconds,bool) or not 0<seconds<=15 or not timing.get('reason'):raise ValueError('采用时长须在0至15秒内并说明表演依据')
                        s.update(edit_duration_s=seconds,duration_s=max(3,__import__('math').ceil(seconds)),timing_reason=timing['reason'])
                else:candidate=response
                candidate['shots']=normalize_scene(scene,candidate['shots'])
                errors=scene_issues(scene,candidate['shots'],state)
                if preferences:
                    for shot in candidate['shots']:errors.extend(visual_issues(planning_visual_args(shot),read(director)))
            except (KeyError,TypeError,ValueError) as exc:errors=[str(exc)]
            checkpoint['candidates']={**checkpoint.get('candidates',{}),scene_id:{'candidate':candidate,'issues':errors}}
            director.update(root['task_id'],scene_planning=checkpoint)
            if not errors:
                done[scene_id]=candidate['shots']
                checkpoint={**checkpoint,'scenes':done,'completed':len(done)}
                director.update(root['task_id'],scene_planning=checkpoint)
                break
        if errors:raise RuntimeError('分场规划'+scene_id+'的'+mode+'步骤未通过；已保存候选及断点，下次从本步骤继续：'+'; '.join(errors))
    shots=[shot for scene in scenes for shot in done[scene['scene_id']]]
    check=validate_plan({**state,'shots':shots})
    if not check['passed']:raise RuntimeError('合并分镜校验失败：'+'; '.join(check['issues']))
    current=director.capabilities.project_read(sid)
    if current['state'].get('script_revision')!=state.get('script_revision'):return
    director.capabilities.project_write(sid,current['revision'],{'shots':shots,'stage':'characters','next_action':'先按分镜角色需求调用generate_character_sheet，再inspect/split/逐格审核/finalize角色包，随后场景。'})

async def plan(director,root,state):
    scenes=scene_sections(state['script']['text'])
    if scenes:
        await plan_scenes(director,root,state,scenes)
        return
    from .cinematic_preferences import context,cast_rows,visual_issues,read
    preferences=context(director,state)
    sid=root['session_id']; failures=[]
    for attempt in range(3):
        instruction=POLICY+('\n'+preferences['rules'] if preferences else '')+'\n用户固定流程：全部无字幕有声首轮片段，然后统一验收，补拍不满意片段，全部通过后剪辑，最后字幕与交付。'
        instruction+='\n这是结构化分镜规划，不调用工具、不重复原剧本。只返回JSON对象 {"shots":[...]}。每镜除规范字段外还需prompt_en（英文连续动作、地点、夜昼和机位）,soundscape_en（环境声）；口播对白原文保留在dialogue，打字不是口播，绝不要求生成字幕。角色characters只列name等需求，不填asset_id；场景描述为需求。角色与场景在分镜之后生产，视频生成时才绑定真实资产。字段简洁，不重复大段原文。'
        request={'production_preferences':preferences,'goal':root['instruction'],'script':state['script']['text'],'cast':cast_rows(state),'previous_errors':failures}
        while await director.busy():await asyncio.sleep(5)
        async with director.model_lock:
            answer=await asyncio.to_thread(director.kernel.director_turn,sid,[{'role':'user','content':json.dumps(request,ensure_ascii=False)}],instruction,[],json_mode=True,output_tokens=8192)
        raw=str(answer.get('content') or '').strip()
        if raw.startswith('```'):raw=raw[raw.find('\n')+1:raw.rfind('```')].strip()
        director.capabilities.archive_result(sid,'shot-plan-candidate',raw)
        try:
            proposed=json.loads(raw)
            check=validate_plan({**state,'shots':proposed['shots']})
            if not check['passed']:raise ValueError('; '.join(check['issues']))
            for shot in proposed['shots']:
                args=planning_visual_args(shot)
                issues=visual_issues(args,read(director))
                if issues:raise ValueError('; '.join(issues))
        except (KeyError,TypeError,ValueError) as exc:
            failures=[str(exc)[:2500]]
            continue
        current=director.capabilities.project_read(sid)
        if current['state'].get('script_revision')!=state.get('script_revision'):return
        director.capabilities.project_write(sid,current['revision'],{'shots':proposed['shots'],'stage':'characters','next_action':'先按分镜角色需求调用generate_character_sheet，完成九宫格交接与角色验收，再生成场景；不要提前拍视频。'})
        return
    raise RuntimeError('分镜规划未通过校验，候选与原因已保存：'+'; '.join(failures))

def _targeted_repair_instruction(task, shot_id, project_state=None, review=None, task_events=None):
    """Return a shot-scoped direction from either an explicit decision or a verified materialization."""
    import hashlib, re
    from pathlib import Path
    result=(task or {}).get('result') or {}
    decision=result.get('latest_user_decision') or {}
    decision_id=decision.get('decision_id')
    if decision_id is not None:
        summary=str(decision.get('summary') or '')
        # Chinese text is Unicode-word text, so Python's \b incorrectly misses
        # identifiers written without spaces (for example “针对S13已记录”).
        targets=list(dict.fromkeys(re.findall(r'(?i)(?<![A-Z0-9])S\d{2}(?![A-Z0-9])',summary)))
        explicit=(targets==[shot_id] and re.search(r'返修|补拍|重拍|修复|修正候选|定向候选|retake|repair',summary,re.I))
        if explicit and decision_id not in (result.get('processed_repair_directive_ids') or []):
            return {'decision_id':decision_id,'shot_id':shot_id,'summary':summary}
        if explicit:
            # A prior build could consume an explicit repair direction even though its
            # plan snapshot had lost the external evidence hash. Re-open it once only
            # when the archived plan is still unbound to the exact current queue item.
            previous=result.get('repair_plan') or {};snap=previous.get('capability_snapshot') or {}
            queue=next((item for item in result.get('review_work_queue') or [] if item.get('shot_id')==shot_id),None)
            stale_binding=bool(queue and previous.get('decision')=='need_evidence' and previous.get('next_call') is None
                and snap.get('asset_id')==queue.get('asset_id')
                and (snap.get('review_evidence_sha256')!=queue.get('evidence_sha256')
                     or snap.get('shot_id')!=shot_id or snap.get('plan_id')!=queue.get('plan_id')
                     or snap.get('script_revision')!=queue.get('script_revision')))
            scope_replay=False
            if (queue and decision_id not in (result.get('repair_directive_scope_replay_ids') or [])
                and previous.get('decision')=='need_evidence' and previous.get('next_call') is None):
                violations=(previous.get('plan_check') or {}).get('violations') or []
                if any(item.get('issue')=='定向返修计划绑定不匹配' for item in violations):
                    from .repair_admission import targeted_plan_matches
                    scope_replay=targeted_plan_matches(previous,shot_id,queue.get('plan_id'),queue.get('script_revision'))
            if stale_binding or scope_replay:
                return {'decision_id':decision_id,'shot_id':shot_id,'summary':summary,
                        'scope_compatibility_replay':scope_replay}

    # A broad project authorization is applied one hard-failed shot at a time.
    # It is accepted only from the exact, hash-verified native materialization,
    # against the current take and its current, hash-verified review evidence.
    state=project_state if isinstance(project_state,dict) else {}
    materialized=state.get('user_change_materialization') or {}
    if (materialized.get('protocol')!='user-change-materialization-v1'
        or materialized.get('decision_id')!=44
        or state.get('change_sequence')!='conversation-44'
        or state.get('processed_change_sequence')!='conversation-44'
        or state.get('script_revision')!=materialized.get('script_revision')
        or materialized.get('active_directed_shot')==shot_id):
        return None
    source_sha=str(materialized.get('source_sha256') or '').lower()
    source_file=materialized.get('source_file')
    if (len(source_sha)!=64 or not source_file or
        hashlib.sha256(Path(source_file).read_bytes()).hexdigest()!=source_sha):
        return None
    script=state.get('script') or {}
    if hashlib.sha256(str(script.get('text') or '').encode('utf-8')).hexdigest()!=str(materialized.get('locked_script_sha256') or '').lower():
        return None
    queued=next((item for item in result.get('review_work_queue') or [] if item.get('shot_id')==shot_id),None)
    saved_review=(result.get('shot_reviews') or {}).get(shot_id) or {}
    review=review if isinstance(review,dict) else saved_review
    if not queued or not isinstance(review,dict) or review.get('hard_failure') is not True:
        return None
    pipeline=state.get('production_pipeline') or {}
    take=(pipeline.get('takes') or {}).get(shot_id) or {}
    if (queued.get('asset_id')!=take.get('asset_id') or review.get('asset_id')!=take.get('asset_id')
        or queued.get('plan_id')!=pipeline.get('plan_id')
        or queued.get('script_revision')!=state.get('script_revision')
        or queued.get('evidence_sha256')!=review.get('evidence_sha256')
        or queued.get('evidence_file')!=review.get('evidence_file')):
        return None
    evidence_sha=str(queued.get('evidence_sha256') or '').lower()
    evidence_file=queued.get('evidence_file')
    if len(evidence_sha)!=64 or not evidence_file:
        return None
    evidence_path=Path(evidence_file).resolve()
    if (evidence_path.parent!=Path(source_file).resolve().parent
        or hashlib.sha256(evidence_path.read_bytes()).hexdigest()!=evidence_sha):
        return None
    scope_key=f"materialized-prompt-replay-44-{shot_id}"
    replayed=scope_key in (result.get('repair_directive_scope_replay_ids') or [])
    scopes=result.get('processed_repair_directive_scopes') or []
    marker=next((item for item in scopes if isinstance(item,dict)
                 and item.get('decision_id')==44 and item.get('shot_id')==shot_id),None)
    exact_failed_submission=False
    if marker and not replayed and (result.get('current_tool') or '')==f'retake:{shot_id}':
        root_error=str((task or {}).get('error') or '')
        exact_failed_submission='detailed_description: 请将否定禁令改成具体可见/可听的正向描述' in root_error
        for event in reversed(task_events or []):
            if event.get('event_type')=='failed':
                error=str((event.get('detail') or {}).get('error') or '')
                if 'detailed_description: 请将否定禁令改成具体可见/可听的正向描述' in error:
                    exact_failed_submission=True
                    break
    pending=(state.get('deferred_repairs') or {}).get(shot_id) or {}
    retry_flag=bool(marker and pending.get('h3_prompt_retry_available') is True
        and pending.get('asset_id')==take.get('asset_id') and pending.get('plan_id')==queued.get('plan_id')
        and pending.get('script_revision')==state.get('script_revision')
        and pending.get('evidence_sha256')==evidence_sha)
    # An earlier build marked the one permitted H3 wording retry consumed before
    # it actually called the planner. If the later submit only replayed the old
    # rejected ID (no candidate/job), reopen that exact scope once.
    inert_replay=False
    if marker and replayed and pending.get('h3_prompt_retry_available') is True:
        execution=state.get('execution_attempt') or {}
        candidate_queue=(state.get('candidate_review_queue') or {}).get(shot_id) or {}
        pending_candidate=(pipeline.get('pending_candidates') or {}).get(shot_id)
        history=(state.get('candidate_qc_history') or {}).get(shot_id)
        errors=[]
        for event in task_events or []:
            if event.get('event_type')!='failed':continue
            detail=event.get('detail') or {}
            if isinstance(detail,str):
                try:detail=json.loads(detail)
                except Exception:detail={'error':detail}
            errors.append((int(event.get('seq') or 0),str((detail or {}).get('error') or '')))
        rejection={}
        rejection_path=pending.get('prompt_rejection_evidence')
        rejection_sha=str(pending.get('prompt_rejection_evidence_sha256') or '').lower()
        try:
            raw=Path(rejection_path).read_bytes() if rejection_path else b''
            if len(rejection_sha)==64 and hashlib.sha256(raw).hexdigest()==rejection_sha:
                rejection=json.loads(raw.decode('utf-8'))
        except Exception:
            rejection={}
        rejection_bound=(rejection.get('kind')=='reconciled_definitive_workbench_rejection'
            and rejection.get('side_effect_conclusion')=='rejected_before_generation'
            and 'H3 prompt compiler validation' in str(rejection.get('evidence') or '')
            and rejection.get('shot_id')==shot_id
            and rejection.get('task_id')==(task or {}).get('task_id')
            and rejection.get('session_id')==(task or {}).get('session_id')
            and pending.get('asset_id')==take.get('asset_id')
            and pending.get('plan_id')==pipeline.get('plan_id')
            and pending.get('script_revision')==state.get('script_revision')
            and pending.get('evidence_sha256')==evidence_sha)
        grant={}
        try:
            grant_path=execution.get('repair_admission_file')
            grant_raw=Path(grant_path).read_bytes() if grant_path else b''
            if (grant_raw and hashlib.sha256(grant_raw).hexdigest()==str(execution.get('repair_admission_sha256') or '').lower()):
                grant=json.loads(grant_raw.decode('utf-8'))
        except Exception:
            grant={}
        grant_bound=(grant.get('kind')=='checked_retake_admission'
            and grant.get('asset_id')==take.get('asset_id')
            and grant.get('plan_id')==pipeline.get('plan_id')
            and grant.get('script_revision')==state.get('script_revision')
            and grant.get('review_sha256')==evidence_sha
            and grant.get('attempt_id')==execution.get('id')
            and grant.get('scope_replay_id') is None)
        from .media_review import h3_prompt_issues
        bad_prior_candidate=bool(grant_bound and h3_prompt_issues(grant.get('candidate_arguments') or {}))
        no_asset_after=bool(rejection.get('task_event_seq') and any(
            seq>int(rejection['task_event_seq']) and 'RuntimeError' in error and 'None' in error
            for seq,error in errors))
        inert_replay=bool(no_asset_after and rejection_bound and bad_prior_candidate
            and execution.get('shot_id')==shot_id and execution.get('scope_replay_id') is None
            and take.get('attempt',0) in (None,0) and not pending_candidate
            and int(candidate_queue.get('generation_attempts',0) or 0)==0 and not history)
    scope_replay=bool(marker and ((not replayed and (exact_failed_submission or retry_flag)) or inert_replay))
    if marker and not scope_replay:
        return None
    if (state.get('candidate_qc_history') or {}).get(shot_id):
        return None
    candidate=(state.get('candidate_review_queue') or {}).get(shot_id) or {}
    if candidate.get('generation_attempts',0)>0:
        return None
    directive=(materialized.get('source_message') or '').strip()
    match=re.fullmatch(r'S(\d{2})',str(shot_id))
    if ('hard_failure' not in directive or 'S01-S14' not in directive
        or not match or not 1<=int(match.group(1))<=14):
        return None
    summary=(f"Materialized user decision 44, source SHA256 {source_sha}; apply to {shot_id} only. "
             f"Make a minimal correction for this shot's evidence-bound hard failure; preserve the locked script and all passing original assets. "
             f"The observed failure evidence SHA256 is {evidence_sha}.")
    return {'decision_id':44,'shot_id':shot_id,'summary':summary,'scope_compatibility_replay':scope_replay,
        'scope_compatibility_replay_id':scope_key if scope_replay else None,'authorization_scope':{
        'kind':'materialized_project_hard_failure','source_sha256':source_sha,
        'review_evidence_sha256':evidence_sha,'plan_id':queued.get('plan_id'),
        'script_revision':queued.get('script_revision'),'candidate_limit':1}}


async def advance(director,root_id,catalog):
    """Advance one durable step; return False only after first pass is complete."""
    from .candidate_safety import reconcile_pending_registrations
    if reconcile_pending_registrations(director,director.store.get(root_id)['session_id']):
        director.update(root_id,current_tool='candidate_registration_reconciled',read_only_rounds=0)
        return True
    from .audio_inspection_recovery import advance as recover_audio_inspection
    if await recover_audio_inspection(director,root_id):return True
    from .sampling_scope import normalize_current_reviews
    normalize_current_reviews(director,root_id)
    from .phone_review_policy import normalize_current_reviews as normalize_phone_policy
    normalize_phone_policy(director,root_id)
    from .media_approval import normalize_existing
    normalize_existing(director,root_id)
    root=director.store.get(root_id);sid=root['session_id']
    project=director.capabilities.project_read(sid);state=project['state']
    direct=(root.get('result') or {}).get('direct_execution') or {}
    scene_retake=state.get('scene_retake') or {}
    if int(direct.get('start_step',0))==5 and scene_retake.get('status')=='locked':
        # A resumed scene-only task must stop at its locked checkpoint. It must
        # never fall through to old first-pass takes or submit video.
        director.update(root_id,'complete',current_tool=None,scene_retake_status='locked',
            response='第5步场景九宫格已锁定。保留旧镜和任务素材，等待总导演决定后续镜头处理。')
        return True
    from .cinematic_preferences import ensure_npc
    if root.get('result',{}).get('goal_kind','project')!='project' or not isinstance(state.get('script'),dict) or not state['script'].get('text'):
        return False
    valid=validate_plan(state)['passed']
    if not valid:
        director.update(root_id,'planning',current_tool='plan_shots_json',read_only_rounds=0)
        await plan(director,root,state)
        return True
    # Storyboard is a requirements list. Produce and review characters next.
    from .cinematic_preferences import cast_rows
    required={name.strip() for shot in state['shots'] for c in shot.get('characters',[])
              for name in [c if isinstance(c,str) else c.get('name') if isinstance(c,dict) else None]
              if isinstance(name,str) and name.strip()}
    bound={c.get('name') for c in cast_rows(state) if c.get('asset_id')}
    if required-bound:
        next_action='先依据锁定剧本与分镜写出角色年龄、外形、性格、服装定位描述，作为generate_character_sheet的生成参数；再生成W01设定板，随后inspect/split/逐格审核/finalize角色包。此阶段不查场景，不绑定视频资产。缺少角色：'+','.join(sorted(required-bound))
        if state.get('stage')!='characters' or state.get('next_action')!=next_action:
            director.capabilities.project_write(sid,project['revision'],{'stage':'characters','next_action':next_action})
        # This is a handoff to the native tool loop, not production progress.
        # Preserve the stall counter so repeated planning/read cycles cannot reset it.
        director.update(root_id,current_tool='character_requirements')
        return False  # Hand this actionable stage to the native Agent tool loop.
    # Shot planning stores role names, while the video adapter requires real
    # reviewed references. Resolve the binding deterministically from the
    # project's accepted cast before scene references or any filming call.
    bound_shots=bind_approved_character_assets(state)
    if bound_shots != state.get('shots', []):
        current=director.capabilities.project_read(sid)
        if current['revision'] != project['revision']:
            return True
        director.capabilities.project_write(sid,current['revision'],{
            'shots':bound_shots,'stage':'characters',
            'next_action':'已将分镜角色名绑定到当前已验收角色包；继续准备场景参考并逐镜拍摄。'})
        director.update(root_id,'planning',current_tool='bind_approved_character_assets',read_only_rounds=0)
        return True
    if await ensure_npc(director,root_id,state,catalog):return True
    from .scene_reference import advance as prepare_scenes, reference_for
    scene_step=await prepare_scenes(director,root_id,catalog)
    scene_hold=False
    if scene_step is not None:
        latest=director.store.get(root_id)
        if latest['phase'] in {'awaiting_review_evidence','awaiting_system_evidence'} and latest.get('result',{}).get('current_tool')=='scene_reference:hold':
            fresh=director.capabilities.project_read(sid)['state']
            scene_hold=any(reference_for(fresh,shot['shot_id']) for shot in fresh['shots'])
        if not scene_hold:return scene_step
        # One held scene cannot prevent work on independently reviewed scene bindings.
        # The held scene and the whole-film assembly gate stay closed.
        director.update(root_id,'planning',current_tool='scene_reference:partial_resume',read_only_rounds=0)
    direct=(director.store.get(root_id).get('result') or {}).get('direct_execution') or {}
    scene_retake=state.get('scene_retake') or {}
    if int(direct.get('start_step',0))==5 and scene_retake.get('status')=='requested' and scene_step is None:
        # Step 5 is a scene-only checkpoint. Keep old takes untouched and do not
        # fall through into the first-pass video queue after the new scene locks.
        from .scene_reference import entries, reference_for
        locked=[]
        fresh_project=director.capabilities.project_read(sid);fresh_state=fresh_project['state']
        flow=fresh_state.get('scene_reference_workflow') or {}
        for location,variant,_key in entries(flow.get('plan') or {}):
            ref=reference_for(fresh_state,variant['shot_ids'][0])
            if not ref:raise RuntimeError('第5步场景审核未形成可锁定的九宫格回执；旧镜头队列保持关闭。')
            listed=await director.workbench.call('list_assets',{'query':ref['asset_id'],'kind':'image','limit':10})
            asset=next((row for row in listed.get('assets',[]) if row.get('id')==ref['asset_id']),None)
            if not asset:raise RuntimeError('已审核场景图在工作台不可核验；旧镜头队列保持关闭。')
            if asset.get('role')=='candidate':
                summary=('Director-reviewed actual nine-grid scene reference. Image SHA256 '+ref['image_sha256']+
                    '; review SHA256 '+ref['evidence_sha256']+'. Scene layer only; no video approved.')
                await director.workbench.call('promote_asset',{'id':ref['asset_id'],
                    'name':'Scene reference '+ref['contract_key'],'category':'scene','quality_checks':{},
                    'validation_summary':summary})
                listed=await director.workbench.call('list_assets',{'query':ref['asset_id'],'kind':'image','limit':10})
                asset=next((row for row in listed.get('assets',[]) if row.get('id')==ref['asset_id']),None)
            if not asset or asset.get('role')!='approved' or asset.get('category')!='scene':
                raise RuntimeError('新场景没有取得正式场景资产锁定回执；旧镜头队列保持关闭。')
            locked.append({'asset_id':ref['asset_id'],'contract_key':ref['contract_key'],
                'image_sha256':ref['image_sha256'],'review_sha256':ref['evidence_sha256'],
                'shot_ids':list(variant['shot_ids'])})
        unlocks=list(fresh_state.get('scene_layer_unlocks') or [])
        if unlocks:
            unlocks[-1]={**unlocks[-1],'relocked_at':datetime.now(timezone.utc).isoformat(),
                'relocked_steps':[5],'locked_scene_references':locked}
        director.capabilities.project_write(sid,fresh_project['revision'],{
            'scene_retake':{**scene_retake,'status':'locked','locked_references':locked,
                'locked_at':datetime.now(timezone.utc).isoformat()},
            'scene_layer_unlocks':unlocks,
            'stage':'scene_reference','next_action':'场景九宫格已审核并锁定；等待总导演决定是否重拍保留的旧镜头。'})
        director.update(root_id,'complete',current_tool=None,scene_retake_status='locked',
            response='第5步场景九宫格已通过实际图片审核并锁定。旧镜头素材和状态均保留，未自动重拍。')
        return True
    # Reload after preparation; scene metadata never changes original shot/take IDs.
    project=director.capabilities.project_read(sid);state=project['state']
    pipeline=pipeline_state(state)
    todo=remaining(state)
    if scene_hold and todo:
        todo=[shot for shot in todo if reference_for(state,shot['shot_id'])]
        if not todo:
            from .scene_reference import hold
            return hold(director,root_id,'其余首轮镜头的场景参考仍未决；已继续所有具备真实参考的镜头，保留整集门禁。')
    if not todo:
        from .candidate_safety import pending_for
        if pipeline.get('stage')=='first_pass':
            pipeline={**pipeline,'stage':'review','first_pass_complete':True}
            director.capabilities.project_write(sid,project['revision'],{'production_pipeline':pipeline,'stage':'review','next_action':'全部首轮素材已齐，逐镜验收无字幕、声音、身份、剧情和动作；登记缺陷后定向补拍，全部通过再剪辑。'})
        reviews=(director.store.get(root_id).get('result') or {}).get('shot_reviews',{})
        for shot in state['shots']:
            if scene_hold and not reference_for(state,shot['shot_id']):continue
            if review_protocol_held(state,shot['shot_id']):continue
            pending=pending_for(state,shot['shot_id'])
            take=pending or pipeline['takes'][shot['shot_id']]
            if not pending and review_matches(state,shot['shot_id'],reviews.get(shot['shot_id'])):continue
            pending_review=(state.get('candidate_review_queue') or {}).get(shot['shot_id']) or {}
            review_task_id=pending_review.get('review_task_id') if pending else None
            director.update(root_id,'planning',current_tool=(f'candidate-review:{review_task_id}' if review_task_id else 'review:'+shot['shot_id']),read_only_rounds=0)
            duration=float(shot['edit_duration_s'])
            from .cinematic_preferences import review_references
            refs=review_references(director,sid,state,shot,take)
            dialogue=shot.get('dialogue')
            lines=list(dialogue.values()) if isinstance(dialogue,dict) else ([dialogue] if dialogue and dialogue not in {'无','无对白','none','N/A'} else [])
            contract={**shot,'required_events':[shot['action']],'required_dialogue':lines,'subtitles_expected':False,'audio_required':True}
            args={'asset_id':take['asset_id'],'times':[0.1,round(duration/2,2),round(max(.2,duration-.15),2)],'reference_ids':refs,'contract':contract,'include_audio':True,'scene_reference_id':reference_for(state,shot['shot_id'])['asset_id']}
            review_call_id=('candidate-review-call-'+digest([review_task_id,take['asset_id']]) if review_task_id
                else 'review-'+digest([pipeline['plan_id'],take['asset_id']]))
            result=await director.invoke(root_id,{'id':review_call_id,'function':{'name':'review_media_evidence','arguments':json.dumps(args,ensure_ascii=False)}},catalog)
            if result.get('error'):raise RuntimeError('首轮已齐，审片未完成：'+str(result['error']))
            return True
        # Reconcile the exact last failed retake before planning another one.
        # A rejected scene asset is a pre-submission admission fault, not a clip.
        from .autonomous import reference_submission_rejected
        live_root=director.store.get(root_id)
        child_id=(live_root.get("result") or {}).get("video_task_id")
        child=director.store.get(child_id) if child_id else None
        execution=state.get("execution_attempt") or {}
        shot_id=execution.get("shot_id")
        if reference_submission_rejected(child) and shot_id in pipeline["takes"]:
            take=pipeline["takes"][shot_id];attempt=int(take.get("attempt",0))+1
            replay_scope=execution.get('scope_replay_id')
            attempt_id=('retake-'+digest([pipeline['plan_id'],shot_id,attempt]) if replay_scope is None
                else 'retake-'+digest([pipeline['plan_id'],shot_id,attempt,replay_scope]))
            frozen=child.get("tool_args") or {};ref=reference_for(state,shot_id)
            if execution.get("id")==attempt_id and attempt<=3 and ref and frozen.get("scene_asset_id")==ref["asset_id"]:
                result=await director.invoke(root_id,{"id":attempt_id,"function":{"name":"submit_video","arguments":json.dumps(frozen,ensure_ascii=False)}},catalog)
                assets=_assets(result)
                if result.get("error") or not assets:raise RuntimeError("原补拍明确拒绝后的同拍次接续未取得素材："+str(result.get("error")))
                current=director.capabilities.project_read(sid);fresh_pipe=pipeline_state(current["state"])
                if fresh_pipe["plan_id"]!=pipeline["plan_id"] or fresh_pipe["takes"][shot_id]["asset_id"]!=take["asset_id"]:
                    director.capabilities.archive_result(sid,"unselected-admission-recovery",json.dumps(result,ensure_ascii=False));return True
                from .candidate_safety import stage
                stage(director,sid,current,shot_id,take,assets[0],result,attempt,root_id=root_id)
                director.update(root_id,read_only_rounds=0)
                return True
        # All first takes have now been reviewed. Only evidence-backed hard
        # failures may trigger a retake; unknown is never promoted to pass.
        for shot in state['shots']:
            if scene_hold and not reference_for(state,shot['shot_id']):continue
            if review_protocol_held(state,shot['shot_id']):continue
            review=reviews.get(shot['shot_id']) or {}
            safety_queue=(state.get('candidate_review_queue') or {}).get(shot['shot_id']) or {}
            if safety_queue.get('plan_id')==pipeline['plan_id'] and safety_queue.get('status') in {'needs_evidence','needs_human_review'}:
                continue
            if review.get('passed') or not review.get('hard_failure'):continue
            take=pipeline['takes'][shot['shot_id']]
            from .repair_admission import admitted_plan,save_admission
            admitted=admitted_plan(state,shot['shot_id'],review)
            pending=(state.get('deferred_repairs') or {}).get(shot['shot_id']) or {}
            context_recovery=False
            if (pending.get('status')=='needs_plan_revision' and pending.get('context_recovery_protocol')!='inline-evidence-v2'
                and pending.get('asset_id')==take['asset_id'] and pending.get('plan_id')==pipeline['plan_id']
                and pending.get('script_revision')==state.get('script_revision')
                and pending.get('evidence_sha256')==review.get('evidence_sha256')):
                from .scene_reference import evidence as scene_evidence
                sha,failed_plan=scene_evidence(pending.get('plan_evidence_file'))
                context_recovery=bool(sha and (failed_plan.get('evidence') or {}).get('access_status')=='unavailable_in_current_context')
            from .repair_context import recovery_protocol
            source_scene_recovery=recovery_protocol(state,shot,review,pending)
            translated_dialogue_recovery=stale_translated_dialogue_rejection(pending)
            repair_directive = _targeted_repair_instruction(root, shot['shot_id'], state, review,
                director.store.events(root_id))
            if (not admitted and not context_recovery and not source_scene_recovery and not translated_dialogue_recovery and pending.get('status') in {'needs_evidence','needs_capability','needs_plan_revision'} and
                pending.get('asset_id')==take['asset_id'] and pending.get('plan_id')==pipeline['plan_id'] and
                pending.get('script_revision')==state.get('script_revision') and not repair_directive and
                pending.get('evidence_sha256')==review.get('evidence_sha256')):
                continue
            attempt=int(take.get('attempt',0))+1
            if attempt>3:
                # Stop generating this take, not every other defective shot.
                saved=(state.get('deferred_repairs') or {}).get(shot['shot_id']) or {}
                if (saved.get('asset_id')==take['asset_id'] and saved.get('plan_id')==pipeline['plan_id'] and
                    saved.get('script_revision')==state.get('script_revision') and saved.get('status')=='needs_local_repair'):
                    continue
                current=director.capabilities.project_read(sid)
                binding={'asset_id':take['asset_id'],'plan_id':pipeline['plan_id'],
                    'script_revision':state.get('script_revision'),'evidence_file':review['evidence_file'],
                    'evidence_sha256':review['evidence_sha256']}
                deferred={**binding,'status':'needs_local_repair','generation_attempts':int(take.get('attempt',0)),
                    'previous_assets':take.get('previous_assets',[]),
                    'required_action':shot['action'],'acceptance':shot.get('acceptance'),
                    'reason':'Three retakes did not pass. Preserve all versions; switch strategy to scoped local repair or additional evidence. No fourth blind generation.'}
                director.capabilities.project_write(sid,current['revision'],{
                    'candidate_review_queue':{shot['shot_id']:{**binding,'status':'needs_human_review','generation_attempts':int(take.get('attempt',0))}},
                    'deferred_repairs':{shot['shot_id']:deferred},
                    'review_holds':{shot['shot_id']:{**binding,'status':'unknown','requirements':[shot['action']]}},
                    'next_action':'继续处理其他已有真实硬缺陷的镜头；三次补拍仍失败的镜头保留证据转局部修复，不重复生成、不提前剪辑交付。'})
                director.update(root_id,current_tool='deferred_repair:'+shot['shot_id'],read_only_rounds=0)
                return True
            from pathlib import Path
            from .media_review import plan_repair
            evidence=Path(review['evidence_file']).resolve()
            if director.capabilities.record_root(sid) not in evidence.parents:raise ValueError('审片证据路径不属于当前项目')
            observed=json.loads(evidence.read_text(encoding='utf8'))
            observed=bind_review_evidence(observed,review,shot['shot_id'],
                pipeline['plan_id'],state.get('script_revision'))
            if context_recovery:
                current=director.capabilities.project_read(sid)
                director.capabilities.project_write(sid,current['revision'],{
                    'deferred_repairs':{shot['shot_id']:{'context_recovery_protocol':'inline-evidence-v2',
                        'context_recovery_scope':'Once after host context-compaction fix; existing media holds/budgets stay.'}}})
            if source_scene_recovery:
                current=director.capabilities.project_read(sid)
                director.capabilities.project_write(sid,current['revision'],{'deferred_repairs':{shot['shot_id']:{
                    'source_scene_recovery_protocol':source_scene_recovery,
                    'source_scene_recovery_scope':'Once after supplying original source and approved scene to critic; preserve unknown holds and generation budget.'}}})
            director.update(root_id,'planning',current_tool='repair_plan:'+shot['shot_id'],read_only_rounds=0)
            if repair_directive and repair_directive.get('authorization_scope',{}).get('kind')=='materialized_project_hard_failure':
                # Consume a broad project authorization per exact shot before asking
                # the planner. A timeout/schema failure cannot spin on this shot.
                latest=director.store.get(root_id)
                result=dict(latest.get('result') or {})
                scopes=list(result.get('processed_repair_directive_scopes') or [])
                marker={'decision_id':repair_directive['decision_id'],'shot_id':shot['shot_id'],
                    **repair_directive['authorization_scope']}
                existing=next((i for i,item in enumerate(scopes) if isinstance(item,dict)
                               and item.get('decision_id')==44 and item.get('shot_id')==shot['shot_id']),None)
                if existing is None:
                    scopes.append(marker)
                    director.update(root_id,processed_repair_directive_scopes=scopes)
                elif repair_directive.get('scope_compatibility_replay'):
                    if repair_directive['scope_compatibility_replay_id'] not in (result.get('repair_directive_scope_replay_ids') or []):
                        replayed=list(result.get('repair_directive_scope_replay_ids') or [])
                        replayed.append(repair_directive['scope_compatibility_replay_id'])
                        scopes[existing]={**scopes[existing],'h3_prompt_retry_used':True}
                        director.update(root_id,processed_repair_directive_scopes=scopes,
                            repair_directive_scope_replay_ids=replayed)
            try:
                if admitted:
                    diagnosis=admitted
                elif repair_directive:
                    diagnosis=await plan_repair(director,sid,observed,
                        user_repair_instruction=repair_directive['summary'])
                else:
                    diagnosis=await plan_repair(director,sid,observed)
            except RuntimeError as exc:
                if 'prediction aborted, token repeat limit reached' not in str(exc):
                    raise
                # Service decoding failure is not a media verdict. Preserve the clip and
                # failed review; defer this planner path without retrying blindly or approving.
                failure=director.capabilities.archive_result(sid,'repair-planner-abort',json.dumps({
                    'shot_id':shot['shot_id'],'asset_id':take['asset_id'],'error':str(exc),
                    'review_evidence_file':review.get('evidence_file'),'status':'unknown'},ensure_ascii=False))
                current=director.capabilities.project_read(sid)
                binding={'asset_id':take['asset_id'],'plan_id':pipeline['plan_id'],
                    'script_revision':state.get('script_revision'),'evidence_file':review.get('evidence_file'),
                    'evidence_sha256':review.get('evidence_sha256')}
                director.capabilities.project_write(sid,current['revision'],{
                    'deferred_repairs':{shot['shot_id']:{**binding,'status':'needs_plan_revision',
                        'planner_error':str(exc),'planner_failure_evidence':failure['path'],
                        'required_action':shot['action'],'acceptance':shot.get('acceptance'),
                        'reason':'The local planner aborted at its token repetition guard. Media defect remains uncorrected; preserve evidence and recover planner before executing a repair.'}},
                    'review_holds':{shot['shot_id']:{**binding,'status':'unknown','requirements':[shot['action']]}},
                    'next_action':'该镜头规划服务中止，保留真实缺陷转待恢复，继续其他可处理镜头；不得将中止当通过或继续盲目补拍。'})
                director.update(root_id,current_tool='deferred:'+shot['shot_id'],read_only_rounds=0)
                return True
            call=diagnosis.get('next_call')
            if repair_directive and not admitted and diagnosis.get('ready_for_execution'):
                from .repair_admission import targeted_plan_matches
                if not targeted_plan_matches(diagnosis,shot['shot_id'],pipeline['plan_id'],state.get('script_revision')):
                    diagnosis={**diagnosis,'decision':'need_evidence','next_call':None,'ready_for_execution':False,
                        'plan_check':{'accepted':False,'violations':[{'issue':'定向返修计划绑定不匹配',
                            'evidence':{'shot_id':shot['shot_id'],'plan_id':pipeline['plan_id'],
                                'script_revision':state.get('script_revision')},
                            'required_change':'重新形成仅绑定当前镜头、计划、剧本版本和失败证据的修复计划。'}],
                            'next_step':'不提交生成；保留当前素材和待办。'}}
            if repair_directive and not admitted:
                # A user-directed, shot-scoped repair is consumed once. It only
                # informs the planner; the independent critic, schema checks,
                # candidate staging, and later media review remain mandatory.
                latest=director.store.get(root_id)
                result=dict(latest.get('result') or {})
                if repair_directive.get('authorization_scope',{}).get('kind')!='materialized_project_hard_failure':
                    consumed=list(result.get('processed_repair_directive_ids') or [])
                    if repair_directive['decision_id'] not in consumed:
                        consumed.append(repair_directive['decision_id'])
                        director.update(root_id,processed_repair_directive_ids=consumed)
                if (repair_directive.get('scope_compatibility_replay')
                    and repair_directive.get('authorization_scope',{}).get('kind')!='materialized_project_hard_failure'):
                    replayed=list(result.get('repair_directive_scope_replay_ids') or [])
                    if repair_directive['decision_id'] not in replayed:
                        replayed.append(repair_directive['decision_id'])
                        director.update(root_id,repair_directive_scope_replay_ids=replayed)
            if not call or call.get('name')!='submit_video' or not diagnosis.get('ready_for_execution'):
                director.update(root_id,repair_plan=diagnosis)
                if diagnosis.get('decision')=='need_evidence' or diagnosis.get('plan_check',{}).get('accepted') is False:
                    status='needs_capability' if (diagnosis.get('problem_assessment') or {}).get('category')=='capability_gap' else ('needs_evidence' if diagnosis.get('decision')=='need_evidence' else 'needs_plan_revision')
                    current=director.capabilities.project_read(sid)
                    binding={'asset_id':take['asset_id'],'plan_id':pipeline['plan_id'],
                        'script_revision':state.get('script_revision'),'evidence_file':review['evidence_file'],
                        'evidence_sha256':review['evidence_sha256']}
                    pending={**binding,'status':status,'verification':diagnosis.get('verification',[]),
                        'problem_assessment':diagnosis.get('problem_assessment'),
                        'capability_snapshot':diagnosis.get('capability_snapshot'),
                        'plan_evidence_file':diagnosis.get('checked_evidence_file') or diagnosis.get('evidence_file'),
                        'violations':diagnosis.get('plan_check',{}).get('violations',[]),
                        'required_action':shot['action'],'acceptance':shot.get('acceptance')}
                    director.capabilities.project_write(sid,current['revision'],{
                        'deferred_repairs':{shot['shot_id']:pending},
                        'review_holds':{shot['shot_id']:{**binding,'status':'unknown','requirements':diagnosis.get('verification',[])}},
                        'next_action':'补证/方案未可执行的镜头已登记真实待办，保持未决门禁，继续其他可执行镜头；不得反复读取同一资料或把待办当通过。'})
                    director.update(root_id,current_tool='deferred:'+shot['shot_id'],read_only_rounds=0)
                    return True
                return False
            current=director.capabilities.project_read(sid)
            fresh_pipeline=pipeline_state(current['state'])
            if (fresh_pipeline['plan_id']!=pipeline['plan_id'] or
                fresh_pipeline.get('takes',{}).get(shot['shot_id'],{}).get('asset_id')!=take['asset_id']):
                return True  # Re-review a concurrently selected repair before executing old diagnosis.
            replay_scope=(repair_directive or {}).get('scope_compatibility_replay_id')
            execution=save_admission(director,sid,current['state'],shot['shot_id'],review,diagnosis,
                scope_replay_id=replay_scope)
            attempt_id=execution['id']
            director.capabilities.project_write(sid,current['revision'],{'execution_attempt':execution,'stage':'retakes'})
            director.update(root_id,current_tool='retake:'+shot['shot_id'],read_only_rounds=0)
            try:
                result=await director.invoke(root_id,{'id':attempt_id,'function':{'name':'submit_video','arguments':json.dumps(call['arguments'],ensure_ascii=False)}},catalog)
            except Exception as exc:
                # A compiler rejection is an input-validation failure, not a media verdict.
                # Preserve the original clip and allow at most one evidence-bound plan revision.
                if '请将否定禁令改成具体可见/可听的正向描述' not in str(exc):
                    raise
                canonical=json.dumps(call.get('arguments') or {},ensure_ascii=False,sort_keys=True,separators=(',',':'))
                intent=hashlib.sha256(f"{root_id}:{attempt_id}:submit_video:{canonical}".encode()).hexdigest()
                failure=director.capabilities.archive_result(sid,'h3-prompt-rejection',json.dumps({
                    'shot_id':shot['shot_id'],'asset_id':take['asset_id'],'plan_id':pipeline['plan_id'],
                    'script_revision':state.get('script_revision'),'error':str(exc),
                    'candidate_arguments':call.get('arguments'),'review_evidence_file':review.get('evidence_file'),
                    'review_evidence_sha256':review.get('evidence_sha256'),'intent':intent,
                    'status':'rejected_before_generation'},ensure_ascii=False))
                director.reliability.reject(intent,{'status':'rejected_before_generation',
                    'reason':'Workbench H3 compiler returned definitive HTTP 400 before job submission.',
                    'evidence_file':failure['path'],'evidence_sha256':failure['sha256']})
                current=director.capabilities.project_read(sid)
                binding={'asset_id':take['asset_id'],'plan_id':pipeline['plan_id'],
                    'script_revision':state.get('script_revision'),'evidence_file':review.get('evidence_file'),
                    'evidence_sha256':review.get('evidence_sha256')}
                already_replayed=bool(repair_directive and repair_directive.get('scope_compatibility_replay'))
                director.capabilities.project_write(sid,current['revision'],{
                    'deferred_repairs':{shot['shot_id']:{**binding,'status':'needs_plan_revision',
                        'plan_evidence_file':diagnosis.get('checked_evidence_file') or diagnosis.get('evidence_file'),
                        'prompt_rejection_evidence':failure['path'],'h3_prompt_retry_available':not already_replayed,
                        'required_action':shot.get('action'),'acceptance':shot.get('acceptance'),
                        'reason':'Workbench H3 compiler rejected negative wording before generation; original take remains unchanged.'}},
                    'review_holds':{shot['shot_id']:{**binding,'status':'unknown','requirements':[shot.get('action')] }},
                    'next_action':'H3提示词被工作台预检拒绝，未生成新片；保留原片和失败证据，仅允许一次正向措辞修订并继续其他镜头。'})
                director.update(root_id,current_tool='deferred:'+shot['shot_id'],read_only_rounds=0)
                return True
            assets=_assets(result)
            if result.get('error') or not assets:raise RuntimeError('定向补拍未取得实际素材：'+str(result.get('error')))
            current=director.capabilities.project_read(sid)
            fresh_pipeline=pipeline_state(current['state'])
            if (fresh_pipeline['plan_id']!=pipeline['plan_id'] or
                fresh_pipeline.get('takes',{}).get(shot['shot_id'],{}).get('asset_id')!=take['asset_id']):
                director.capabilities.archive_result(sid,'unselected-concurrent-retake',json.dumps({
                    'shot_id':shot['shot_id'],'actual_result':result,'selected_take':fresh_pipeline.get('takes',{}).get(shot['shot_id']),
                    'reason':'Selection or plan changed while generation ran; preserve receipt without overwriting selected repair.'},ensure_ascii=False))
                return True
            from .candidate_safety import stage
            stage(director,sid,current,shot['shot_id'],take,assets[0],result,attempt,root_id=root_id)
            director.update(root_id,read_only_rounds=0)
            return True
        if any(review_protocol_held(state,shot['shot_id']) for shot in state['shots']):
            director.wait_for(root_id,'awaiting_system_evidence',waiting_for='media_review_protocol',
                missing_what='审片协议失败，缺少可验证的复核证据',owner='system',timeout_seconds=300,
                current_tool='scene_reference:review_protocol_hold',
                response='已继续其他可执行镜头；部分审片模型协议仍未修复，保留旧真实审核和unknown门禁，不剪辑交付。')
            return False
        if scene_hold:
            from .scene_reference import hold
            return hold(director,root_id,'已处理所有具备真实场景参考的可执行镜头；其余场景与缺陷仍未决，禁止正式剪辑字幕或交付。')
        from .assembly_sequence import advance as assemble
        return await assemble(director,root_id,state,catalog)
    shot=todo[0];args=raw_video_args(shot,state)
    call_id='first-pass-'+digest([root_id,pipeline['plan_id'],shot['shot_id']])
    director.capabilities.project_write(sid,project['revision'],{'execution_attempt':{'id':call_id,'shot_id':shot['shot_id'],'reason':'首轮逐镜无字幕有声拍摄，重启复用同一拍次'}})
    call={'id':call_id,'type':'function','function':{'name':'submit_video','arguments':json.dumps(args,ensure_ascii=False)}}
    director.update(root_id,'planning',current_tool='first_pass:'+shot['shot_id'],first_pass_total=len(state['shots']),first_pass_completed=len(pipeline.get('takes',{})),read_only_rounds=0)
    # Call IDs are derived from plan+shot; recovery returns/polls the same child.
    result=await director.invoke(root_id,call,catalog)
    assets=_assets(result)
    if result.get('error') or not assets:raise RuntimeError('首轮镜头未取得实际视频回执：'+str(result.get('error') or shot['shot_id']))
    current=director.capabilities.project_read(sid)
    if pipeline_state(current['state'])['plan_id']!=pipeline['plan_id']:return True
    fresh_pipeline=pipeline_state(current['state'])
    takes={**fresh_pipeline.get('takes',{}),shot['shot_id']:{'plan_id':pipeline['plan_id'],'asset_id':assets[0]['id'],'call_id':call_id,'status':'candidate','review':'pending','source':'host_first_pass'}}
    director.capabilities.project_write(sid,current['revision'],{'production_pipeline':{**fresh_pipeline,'takes':takes},'stage':'first_pass',
        'next_action':f'首轮已有{len(takes)}/{len(state["shots"])}段，继续未生成镜头；暂不剪辑或加字幕。'})
    director.update(root_id,'planning',first_pass_completed=len(takes),first_pass_total=len(state['shots']),read_only_rounds=0)
    return True
