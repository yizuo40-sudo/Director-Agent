"""Evidence-bound review adapter; sampled images never prove unheard sound."""
from __future__ import annotations
import asyncio
import base64
import hashlib
import json
import math
import re
from .capabilities import tool
from jsonschema import validate

_H3_NEGATIVE_PROMPT = re.compile(
    r'\b(?:no\s+\w|(?:do|must|should|shall)\s+not\s+|don.t\s+|without\s+(?:subtitles?|watermarks?|logos?))',
    re.I,
)


def h3_prompt_issues(args):
    """Mirror the local H3 compiler's negative-language gate before submission.

    Dialogue and forbidden-shortcut metadata are intentionally excluded: dialogue
    is rendered in a masked dialogue block and shortcut rules belong in metadata.
    """
    if not isinstance(args, dict):
        return ['submit_video arguments must be an object']
    issues = []
    for key in ('prompt', 'scene', 'style', 'camera', 'soundscape', 'music'):
        value = args.get(key)
        if isinstance(value, str) and _H3_NEGATIVE_PROMPT.search(value):
            issues.append(f'{key}: H3 requires concrete affirmative observable wording')
    for index, shot in enumerate(args.get('shots') or []):
        if not isinstance(shot, dict):
            continue
        for key in ('start_state', 'action', 'completion_evidence', 'end_state'):
            value = shot.get(key)
            if isinstance(value, str) and _H3_NEGATIVE_PROMPT.search(value):
                issues.append(f'shots[{index}].{key}: H3 requires concrete affirmative observable wording')
    return issues

REVIEW = tool("review_media_evidence", "Inspect chronological Workbench frames against actual character references and current shot contract. Reports missing audio/continuous-action evidence as unknown. Does not promote assets or submit generation.", {
    "asset_id": {"type": "string"}, "filename": {"type": "string"},
    "times": {"type": "array", "minItems": 1, "maxItems": 4, "items": {"type": "number", "minimum": 0, "maximum": 600}},
    "reference_ids": {"type": "array", "maxItems": 9, "items": {"type": "string"}},
    "scene_reference_id": {"type": "string"},
    "include_audio": {"type": "boolean", "default": True},
    "contract": {"type": "object"}}, ["times", "reference_ids", "contract"])


async def sampled_previews(workbench, args):
    """Probe actual media before seeking; record requested and actual times."""
    name = "preview_asset_video" if args.get("asset_id") else "preview_edit_file"
    params = {"id": args["asset_id"]} if args.get("asset_id") else {"filename": args["filename"]}
    probe = await workbench.call(name, {**params, "at_seconds": 0.0})
    duration = float(probe["duration_seconds"])
    if not math.isfinite(duration) or duration <= 0:
        raise ValueError("Workbench returned no valid actual media duration")
    end = max(0.0, duration - min(0.15, duration / 4))
    times = sorted(set(min(float(t), end) for t in args["times"]))
    source_tail_added=False
    contract=args.get('contract') or {}
    if contract.get('continuous_action') is True and len(times)<4 and times and end-times[-1]>.3:
        times=sorted(set([*times,end]));source_tail_added=True
    previews = []
    for timestamp in times:
        result = probe if timestamp == 0 else await workbench.call(name, {**params, "at_seconds": timestamp})
        previews.append((timestamp, result))
    return previews, {"requested_times": args["times"], "actual_times": times,
                      "actual_duration_seconds": duration, "source_tail_added":source_tail_added,
                      "provisional_edit_duration_seconds":contract.get("edit_duration_s"),
                      "note": "Sampling bounds follow actual media; shot contract is unchanged. Any added tail is source context, not approval of a provisional edited range."}


class ReviewProtocolError(ValueError):
    """Actual model response remained structurally invalid after bounded correction."""


def validate_review_result(result):
    checks=result.get("checks")
    if not isinstance(checks,dict) or not checks:
        raise ValueError("Review checks must be a nonempty object of scalar status strings")
    allowed={"pass","fail","unknown","not_applicable"}
    for key,value in checks.items():
        if not isinstance(value,str) or value not in allowed:
            raise ValueError("Review checks."+key+" must be one scalar status string, not an array/object/boolean; unsupported or missing evidence remains unknown")
    findings=result.get("findings",[])
    if not isinstance(findings,list) or any(not isinstance(f,dict) for f in findings):
        raise ValueError("Review findings must be an array of objects")
    for finding in findings:
        if "status" in finding and (not isinstance(finding["status"],str) or finding["status"] not in allowed):
            raise ValueError("Finding status must be a scalar evidence status; uncertainty remains unknown")

async def evidence_json_turn(director, sid, messages, context, *, thinking=False, attempts=3, result_validator=None,
                             output_tokens=None):
    """Retry malformed model JSON without executing or guessing its content."""
    conversation = list(messages)
    last_error = None
    active_thinking=thinking
    repeat_fallback_used=False
    for attempt in range(attempts):
        while True:
            while await director.busy():
                await asyncio.sleep(5)
            async with director.model_lock:
                if await director.busy():
                    continue
                try:
                    answer = await asyncio.to_thread(director.kernel.director_turn, sid,
                        conversation, context, [], thinking=active_thinking, json_mode=True,
                        output_tokens=output_tokens)
                except RuntimeError as exc:
                    if (not active_thinking or repeat_fallback_used or
                        'prediction aborted, token repeat limit reached' not in str(exc)):
                        raise
                    # One distinct decoding strategy, same authoritative evidence and JSON rules.
                    director.capabilities.archive_result(sid,'review-thinking-fallback',json.dumps({
                        'error':str(exc),'original_thinking':True,'fallback_thinking':False,
                        'attempt':attempt+1,'scope':'request recovery only; no media verdict or tool execution'},ensure_ascii=False))
                    active_thinking=False
                    repeat_fallback_used=True
                    continue
                break
        raw = str(answer.get("content") or "").strip()
        if raw.startswith("```"):
            raw = raw[raw.find("\n") + 1:raw.rfind("```")].strip()
        try:
            result = json.loads(raw)
            if not isinstance(result, dict):
                raise ValueError("Expected a JSON object")
            if result_validator:result_validator(result)
            return result
        except (json.JSONDecodeError, ValueError) as exc:
            last_error = str(exc)
            director.capabilities.archive_result(sid, "invalid-review-json",
                json.dumps({"attempt": attempt + 1, "raw": raw, "error": last_error}, ensure_ascii=False))
            # A correction user turn used to become the latest user request.
            # Kernel history compaction then removed the earlier contract/images,
            # while this tool-less call could not read the archived source back.
            # Start from the same authoritative inputs, retain all images, and
            # avoid accumulating long/truncated outputs. Full raw outputs are
            # already archived above, never used as approval evidence.
            correction={"role":"system","content":
                "The prior response was invalid: "+last_error+
                ". Produce one complete JSON object using the unchanged authoritative request and evidence still inline below. "
                "Follow its requested output schema only. Do not echo input contracts, tool schemas, archived history, or invalid output. "
                "Re-evaluate only from the same evidence; unsupported or ambiguous judgments remain unknown. "
                "Do not convert arrays into pass, execute tools, or invent missing facts. Use double quotes and escape inner quotes."}
            conversation=[*messages,correction]
    error_type=ReviewProtocolError if result_validator else ValueError
    raise error_type(f"Review/repair JSON invalid after {attempts} bounded attempts: {last_error}")


async def review(director, sid, args, *, plan_on_failure=True):
    if bool(args.get("asset_id")) == bool(args.get("filename")):
        raise ValueError("Exactly one asset_id or filename is required")
    if args["times"] != sorted(set(args["times"])):
        raise ValueError("Use distinct chronological timestamps")
    state = director.capabilities.project_read(sid)
    from .phone_chat import review_contract
    args={**args,"contract":review_contract(state["state"],args["contract"])}
    census_required=bool(args['contract'].get('shot_id') and args.get('reference_ids'))
    if census_required:
        args['contract']={**args['contract'],'identity_census_required':True}
        requested=(state['state'].get('identity_review_requests') or {}).get(args['contract']['shot_id']) or {}
        if requested.get('asset_id')==args.get('asset_id') and requested.get('script_revision')==state['state'].get('script_revision'):
            args['contract']['identity_recheck_requirements']=requested.get('requirements',[])
            args['contract']['identity_minimum_visible_people']=requested.get('minimum_visible_people',[])
    context = director.reliability.recall(sid, review=True)
    context_ref=director.capabilities.archive_result(sid,'full-review-rules',json.dumps({'text':context},ensure_ascii=False))
    context='你是依据真实画面和本镜合同进行验收的导演。只评价实际可见事实，不将提示词当证据；不确定保持unknown。区分生成片段与后期成片，原片不得有字幕。完整审片规则已保存：'+json.dumps(context_ref,ensure_ascii=False)
    frames, inputs = [], []
    previews, sampling = await sampled_previews(director.workbench, args)
    for timestamp, result in previews:
        pictures = result.pop("_images", [])
        if not pictures:
            raise ValueError("Workbench returned no actual frame")
        for picture in pictures:
            frames.append({"type": "text", "text": f"Target frame at {timestamp}s"})
            frames.append({"type": "image_url", "image_url": {"url": f"data:{picture['mime_type']};base64,{picture['data']}"}})
            inputs.append({"timestamp": timestamp, "sha256": hashlib.sha256(base64.b64decode(picture["data"])).hexdigest(), "metadata": result})
    for asset_id in args["reference_ids"]:
        data, mime = await director.workbench.image(asset_id)
        frames.extend([{"type": "text", "text": f"Actual approved reference {asset_id}"},
                       {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{base64.b64encode(data).decode()}"}}])
        inputs.append({"reference_id": asset_id, "sha256": hashlib.sha256(data).hexdigest()})
    scene_ref=None
    if args.get('scene_reference_id'):
        from .scene_reference import reference_for
        scene_ref=reference_for(state['state'],args['contract'].get('shot_id'))
        if not scene_ref or scene_ref['asset_id']!=args['scene_reference_id']:
            raise ValueError('Scene reference is not reviewed/bound to the current shot contract')
        data,mime=await director.workbench.image(scene_ref['asset_id'])
        if hashlib.sha256(data).hexdigest()!=scene_ref['image_sha256']:
            raise ValueError('Scene reference image changed; old evidence is invalid')
        frames.extend([{'type':'text','text':'SCENE REFERENCE ONLY: one actual empty location in nine views, not nine characters. Compare only spatial anchors visible in target framing and the bound lighting. '+json.dumps(scene_ref['contract'],ensure_ascii=False)},
            {'type':'image_url','image_url':{'url':f"data:{mime};base64,{base64.b64encode(data).decode()}"}}])
        inputs.append({'scene_reference_id':scene_ref['asset_id'],'sha256':scene_ref['image_sha256'],'review_evidence_sha256':scene_ref['evidence_sha256']})
    instruction = ("You are the director assessing whether this take realizes the scene, not a generic image captioner. "
        "First observe target frames independently, then compare against the contract. Preserve every required detail, including exact diegetic text and version numbers; an Excel-like grid alone cannot prove a required version label. Do not infer blinking from a few images without directly observed states. Reference sheets can show several "
        "angles of ONE character; do not mistake those panels for additional permitted actors. Explicitly count foreground "
        "people in each target frame and map each to a role. A duplicate of a named character is a hard failure. "
        "The full screenplay is context, not a checklist for every take. Judge only the current shot's scoped required_events; "
        "events and dialogue assigned to later shots must stay in the project plan and are not missing from this shot. "
        "A main cast count does not prohibit a supporting role explicitly required by the screenplay. "
        "Separate hard story/identity/action requirements from optional aesthetic preferences. A beautiful image cannot offset "
        "a missing event or wrong cast. Do not infer quality from a prompt or from generation success. Return JSON only: "
        '{"checks":{"picture":"pass|fail|unknown","identity":"pass|fail|unknown|not_applicable","coverage":"pass|fail|unknown","subtitles":"pass|fail|unknown","scene_consistency":"pass|fail|unknown"},'
        '"observations":[{"at_seconds":0,"foreground_people":0,"roles":[],"fact":"..."}],'
        '"findings":[{"requirement":"...","priority":"hard|aesthetic","status":"pass|fail|unknown|not_applicable",'
        '"times":[],"observed":"...","expected":"...","cause_hypothesis":"...","confidence":"low|medium|high"}],'
        '"defects":[],"decision":"keep|select_range|need_evidence|retake|reedit|repair_audio",'
        '"repair":{"preserve":[],"change":[],"verification":[],"affected_range":[]},"next_action":"..."}. '
        "Sparse frames cannot establish complete action or timing; absence between frames is UNKNOWN, never a hard failure. A final phone-against-face pose cannot prove that no slip or impact occurred earlier. Missing temporal phases require actual continuous video evidence, not a retake. Visible wrong text, wrong target, wrong cast or day/night remain content failures. Coverage must remain unknown if events are not directly observed. "
        "Identity may be not_applicable ONLY when the contract intentionally requires an object/empty insert without an identifiable person and observations actually show none. Explain this in findings; do not use it when a required actor is missing. "
        "For source footage with subtitles_expected=false, visible subtitles/captions or instruction text are a failure; pass only if all supplied frames show no such overlays. For final subtitled edits, compare visible subtitles to the supplied contract. "
        "For scene_consistency, compare visible architecture, furniture, spatial arrangement and day/night against the supplied actual SCENE REFERENCE. Cropped/out-of-frame anchors are not failures; insufficient visible evidence is unknown. A different office layout or lighting is a hard failure. If no scene reference was supplied, scene_consistency must be unknown. "
        "If a supplied frame is later than contract.edit_duration_s, it is source context for a possible verified range selection, not proof that the provisional edit range covers the required event. Keep the original duration and unknown full-motion gate. No audio was supplied. Do not invent dialogue or certify sounds. Contract: " + json.dumps(args["contract"], ensure_ascii=False))
    if census_required:
        instruction += ' IDENTITY CENSUS REQUIRED: In EACH target frame enumerate ALL visible people, including seated near-camera colleagues and background faces, not only the moving lead. Extend each observation with visible_people:integer and people:[{region:"where this person is",role:"named character|distinct colleague|unknown",reference_id:"actual supplied ID or null",relation:"matches|distinct|unknown",face_visible:boolean}]. A role label or same clothes is not identity evidence. Compare every sufficiently visible face to supplied actual references. Seated left/right people resembling the lead must not be omitted; small/occluded/ambiguous faces remain unknown, not automatically distinct or cloned. Distinct screenplay-authorized colleagues are permitted. Report matches only when face identity is directly clear; two distinct regions clearly matching the same named reference are a hard duplicate defect. Without complete per-frame census do not certify identity pass. No motion inference from this census.'
    if args["contract"].get("phone_story_text_presentation"):
        instruction += " USER-APPROVED PRESENTATION OVERRIDE: The original phone message wording and sender are preserved in contract.phone_story_text_presentation for FINAL postproduction floating bubbles. Exact diegetic phone message glyphs are NOT a source-footage requirement. Missing/garbled native phone glyphs alone are not a source defect or retake reason; do not invent a pass for final messages. Review all phone viewing/typing actions, identity, scene, composition and audio normally; no chat bubbles or subtitles should be baked in source. Original required events remain except the explicitly moved message lettering. Record postproduction_pending for final lettering; other on-screen non-phone story text remains required."
    try:
        result = await evidence_json_turn(director, sid,
            [{"role": "user", "content": [{"type": "text", "text": instruction}, *frames]}], context,
            result_validator=validate_review_result)
        validate_review_result(result)
    except ReviewProtocolError as exc:
        # This is a protocol hold, never a media pass or a reason to retake.
        record={"kind":"host_media_review_protocol_hold","scope":"sampled_frames_protocol_failure",
            "asset_id":args.get("asset_id"),"filename":args.get("filename"),
            "scene_asset_id":scene_ref["asset_id"] if scene_ref else None,
            "scene_reference_sha256":scene_ref["evidence_sha256"] if scene_ref else None,
            "script_revision":state["state"].get("script_revision"),"project_revision":state["revision"],
            "inputs":inputs,"sampling":sampling,"contract":args["contract"],"protocol_error":str(exc),
            "checks":{k:"unknown" for k in ("picture","identity","coverage","subtitles","scene_consistency","audio","continuous_action")},
            "decision":"need_evidence","findings":[],"no_media_approval":True,
            "limitations":"Model protocol failed after three bounded corrections. Preserve prior actual review; continue other shots, no blind retake."}
        a=director.capabilities.archive_result(sid,"media-review-protocol-hold",json.dumps(record,ensure_ascii=False))
        return {**record,"evidence_file":a["path"],"sha256":a["sha256"]}
    from .sampling_scope import enforce
    raw_result = result
    if census_required:
        from .identity_census import enforce as enforce_census
        result=enforce_census(result,sampling['actual_times'],args['reference_ids'],args['contract'].get('identity_minimum_visible_people'))
    normalized, scope_changed = enforce({**result, 'scope':'sampled_frames'})
    if scope_changed:result = normalized
    from .phone_review_policy import enforce as enforce_phone_policy
    result, phone_policy_changed = enforce_phone_policy({**result, 'scope':'sampled_frames'}, args['contract'])
    checks = result.get("checks") or {}
    checks.update(audio="unknown", continuous_action="unknown")
    if not scene_ref:checks['scene_consistency']='unknown'
    else:checks.setdefault('scene_consistency','unknown')
    if checks['scene_consistency']=='fail':checks['picture']='fail'
    checks.setdefault('subtitles','unknown')
    findings = result.get("findings") or []
    if not isinstance(findings, list):
        raise ValueError("Review findings must be a list")
    if not findings:
        checks["coverage"] = "unknown"
    if any(f.get("priority") == "hard" and f.get("status") == "fail" for f in findings if isinstance(f, dict)):
        checks["picture"] = "fail"
    if not args["reference_ids"]:
        checks["identity"] = "unknown"
    record = {"kind": "host_media_review", "scope": "sampled_frames", "filename": args.get("filename"),
              "asset_id": args.get("asset_id"), "scene_asset_id":scene_ref["asset_id"] if scene_ref else None, "scene_reference_sha256":scene_ref["evidence_sha256"] if scene_ref else None, "script_revision": state["state"].get("script_revision"),
              "project_revision": state["revision"], "inputs": inputs, "sampling": sampling, "contract": args["contract"],
              "checks": checks, "observations": result.get("observations", []), "defects": result.get("defects", []),
              "findings": findings, "decision": result.get("decision", "need_evidence"), "repair": result.get("repair", {}),
              "next_action": result.get("next_action"), "limitations": "No audio, no full continuous video. Not a full-film approval."}
    if census_required:
        record['identity_census']=result['identity_census']
        if result.get('checks',{}).get('identity')!=raw_result.get('checks',{}).get('identity'):record['raw_identity_model_result']=raw_result
    if scope_changed:
        record['sampling_scope_corrections']=result['sampling_scope_corrections']
        record['unverified_defect_claims']=result.get('unverified_defect_claims',[])
        record['raw_sampled_model_result']=raw_result
    from .sampling_scope import VERSION
    record['sampling_scope_version']=VERSION
    if phone_policy_changed:
        for key in ('phone_review_policy_version','phone_review_policy_corrections','policy_conflicting_defect_claims','superseded_lettering_repair'):
            record[key]=result.get(key)
        record['raw_phone_policy_model_result']=raw_result
    if args.get('include_audio',True):
        from .audio_review import transcribe, dialogue_findings, audio_contract_check, AUDIO_CONTRACT_VERSION
        try:
            media={'asset_id':args['asset_id']} if args.get('asset_id') else {'filename':args['filename']}
            audio=await transcribe(director,sid,media)
            record['audio_evidence']=audio
            record['checks']['audio']=audio_contract_check(audio,args['contract'])
            record['audio_contract_version']=AUDIO_CONTRACT_VERSION
            record['audio_check_scope']='Decoded signal and required ASR dialogue only; foley, ambience, silence quality, voice identity, emotion and lip sync are not certified. An empty transcript is not audio approval.'
            if audio.get('status') in {'transcribed','uncertain'}:
                record['limitations']='Sampled visual frames and machine audio transcription; speaker identity, emotion and lip sync remain unverified.'
            extra=dialogue_findings(audio,args['contract'])
            record['findings'].extend(extra)
            if extra:
                record['checks']['audio']='fail'
                record['decision']='select_range_or_repair_audio'
        except Exception as exc:
            record['audio_evidence']={'status':'unavailable','error':str(exc),'audio_quality':'unknown'}
    binding=args["contract"].get("phone_story_text_presentation")
    if binding:record.update(phone_story_text_policy_sha256=binding["policy_sha256"],phone_story_text_status="postproduction_pending")
    reference = director.capabilities.archive_result(sid, "media-review", json.dumps(record, ensure_ascii=False))
    output = {**record, "evidence_file": reference["path"], "sha256": reference["sha256"]}
    if plan_on_failure and any(f.get("priority") == "hard" and f.get("status") == "fail" for f in findings if isinstance(f, dict)):
        # Diagnosis follows observation. Original generation instructions are only
        # introduced now, so they cannot bias the initial visual observation.
        try:
            output["repair_plan"] = await plan_repair(director, sid, output)
        except Exception as exc:
            output["repair_plan_error"] = f"审片证据已保存，修改方案需重新规划：{type(exc).__name__}: {exc}"
    return output


def proposal_context(proposal):
    """Carry actual proposed changes once; host evidence is supplied separately.

    Raw and checked responses stay in immutable archives. Do not echo nested
    authoritative contexts or prior critics inside the next model request.
    """
    fields=('problem_assessment','diagnosis','preserve','decision','changes','verification','next_call','scope',
        'schema_valid','execution_error','dialogue_source_binding')
    return {key:proposal[key] for key in fields if key in proposal}


def _dialogue_signature(args):
    """Return ordered speaker/text pairs from actual H3 dialogue_lines."""
    result=[]
    if not isinstance(args,dict):return result
    for shot in args.get('shots') or []:
        if not isinstance(shot,dict):continue
        for line in shot.get('dialogue_lines') or []:
            if not isinstance(line,dict):continue
            speaker=line.get('speaker_id')
            text=line.get('text')
            if isinstance(speaker,str) and speaker.strip() and isinstance(text,str) and text.strip():
                result.append((speaker.strip(),text))
    return result


def _dialogue_integrity_error(required, source_args, candidate_args):
    """Check retake dialogue against locked source text, not a translated review paraphrase."""
    required=[line for line in (required or []) if isinstance(line,str) and line.strip()]
    if not required:return None
    source=_dialogue_signature(source_args)
    if source:
        return None if _dialogue_signature(candidate_args)==source else "锁定来源的有序 speaker_id/text 未逐字保留在 dialogue_lines"
    serialized=json.dumps(candidate_args,ensure_ascii=False)
    missing=[line for line in required if line not in serialized]
    return ("无原生对白来源可核；合同对白未保留在生成参数: "+json.dumps(missing,ensure_ascii=False)) if missing else None


def _pin_source_dialogue(source_args, candidate_args):
    """Copy exact locked-source dialogue into a single-shot retake; refuse ambiguous restructuring."""
    import copy
    source_shots=(source_args or {}).get('shots') or []
    candidate_shots=(candidate_args or {}).get('shots') or []
    if len(source_shots)!=1 or len(candidate_shots)!=1:return None
    lines=source_shots[0].get('dialogue_lines') if isinstance(source_shots[0],dict) else None
    if not isinstance(lines,list) or not lines:return None
    candidate_shots[0]['dialogue_lines']=copy.deepcopy(lines)
    return len(lines)


async def plan_repair(director, sid, reviewed, user_repair_instruction=None):
    source = next((task for task in director.store.list(sid)
        if any(asset.get("id") == reviewed.get("asset_id") for asset in (task.get("result") or {}).get("assets", []))), None)
    catalog = await director.workbench.tools()
    names = ("generate_image_batch", "submit_video", "create_edit_timeline")
    allowed = {name: {"description": catalog[name].description, "schema": catalog[name].input_schema} for name in names if name in catalog}
    evidence = {key: reviewed[key] for key in ("asset_id", "contract", "observations", "findings", "checks")}
    evidence.update({key:reviewed[key] for key in ('shot_id','plan_id','script_revision','evidence_file','evidence_sha256') if key in reviewed})
    request = {"review": evidence, "original_generation": source.get("tool_args") if source else None, "available_tools": allowed}
    if isinstance(user_repair_instruction,str) and user_repair_instruction.strip():
        request['user_repair_instruction']=user_repair_instruction.strip()[:3000]
    from .repair_context import build as repair_context
    request['repair_context']=repair_context(director,sid,reviewed,source)
    from .failure_diagnosis import snapshot as capability_snapshot,issues as diagnosis_issues,targeted_repair_basis
    request['capability_snapshot']=capability_snapshot(reviewed,allowed,source,request['repair_context'])
    request['targeted_repair_basis']=targeted_repair_basis(reviewed,request['capability_snapshot'],user_repair_instruction)
    from .cinematic_preferences import read as read_preferences,visual_issues
    preferences=read_preferences(director)
    from .source_memory import SourceMemory
    memory_home=getattr(director.capabilities,'home',None)
    source_memory=SourceMemory(memory_home) if memory_home else None
    memory_ready=bool(source_memory and source_memory.status()['status']=='ready')
    request['historical_workflow_lessons']=source_memory.planning_context() if memory_ready else {'lessons':[]}
    audio=reviewed.get('audio_evidence') or {}
    if audio:
        request['audio_evidence']={'status':audio.get('status'),'transcript':audio.get('transcript'),
            'segments':[{k:s[k] for k in ('start','end','text') if k in s} for s in audio.get('segments',[])],
            'source_offset_seconds':audio.get('source_offset_seconds',0),'limitations':audio.get('limitations'),
            'signal':audio.get('signal'),'audio_quality':audio.get('audio_quality'),
            'speaker_identity':audio.get('speaker_identity'),'lip_sync':audio.get('lip_sync'),
            'verified_scope':audio.get('verified_scope'),'evidence_file':audio.get('evidence_file')}
    instruction = (
        "你是负责修改影片的导演。依据真实审片发现制定最小定向修复，不负责重复宣布合格。"
        "historical_workflow_lessons是宿主核实过的工作流边界，仅在版本和问题适用时参考；它不是当前素材通过的证据，也不改变剧本。计划失败后记录为待验证经验，不凭模型声明学习成功。"
        "repair_context.production_preferences包含最新用户授权；仅明确授权的镜头呈现方式可改为静态插入/反应特写，保留原故事因果、角色、对白、时间与地点。变化需列原事件及实际呈现、后期音效和验收映射；不能据此直接改为pass。复杂手机运动禁止继续盲拍。"
        "先判断能力是否匹配，再查实际执行，再查方案逻辑。problem_assessment.category只能是capability_gap（工具/模型/控制或验证能力不足）、execution_fault（已具备能力但回执/调度/执行失败）、logic_fault（任务分解或输入矛盾）、evidence_gap（尚未看清/听清）、uncertain（原因未定）。安装、schema存在及模型承诺不证明实操能力。所谓态度问题必须落到漏调用、忽略报错/回执等日志事实，不拟人归因。"
        "每次列facts和strategy；能力缺口先接工具/调整可执行镜头方法并做样例验证，证据不足先取证，两者不得直接提交补拍或剪辑。工具实际验证或方案样例验证成功后，再按新证据重新制定局部修复；不得把升级计划当作已经具备能力。失败反复发生时重新诊断，不重复同一策略。若request.user_repair_instruction存在，它是用户针对本镜的最新明确呈现修复方向：必须纳入候选计划；与锁定剧本、工具schema或安全约束冲突时说明冲突，不得静默忽略。指令本身不构成质量通过证据，也不得覆盖独立critic。"
        "分开写可观察事实与原因假设。先判断能否从原片选区间或重剪；只有已证实硬缺陷需要补拍，unknown先补证据。"
        "不能只写'确保人物正确'/'更有电影感'后重发原提示，必须说明实际改变的输入、人物调度、动作复杂度或镜头组织，以及为什么能针对缺陷。"
        "角色卡多视角是同一人，若怀疑参考造成重复人物，明确这是待验证假设。保持原角色身份，不重新设计人物。"
        "完整剧本是上下文，不是要求当前一镜拍完整集。当前contract.required_events决定本镜范围，后续事件和对白留在后续镜头，不能塞入同一个5秒片段。"
        "对白源有语言差异时，锁定剧本及 original_generation.shots[].dialogue_lines 是逐字内容依据；contract.dialogue/required_dialogue 可能是翻译转述，不能要求译文逐字出现在原语言参数里。修复必须保留 original_generation 中有序的 speaker_id + text，不得删改或翻译。"
        "原生成参数也可能有错：prompt、shots与camera相互矛盾时，以原剧本及当前镜头范围为准，统一所有字段。"
        "从当前镜头合同重新编译参数，不逐句复制失败prompt。单个短镜头只承载一个主动作；避免在5秒内同时要求建立场景、多人动作、反应和拾取等多次切换。"
        "多人复制的可选电影方法包括缩小同框人数、单人动作镜头与反应镜头分开、合适的主观机位；仅在保持原事件和空间关系时采用，不机械要求所有主角每镜出现。"
        "手-手机交互先核对握持手、手机朝向、身体姿态、运动起止和接触支撑。仅松手自由下落必须有重力方向上的空间，不能无外力横飞侧脸；手机离手后不能无人支撑悬停。结束帧参考不能只规定贴脸结果而省略可行路径。优先一个主动作与固定或低幅度机位，减少同时转手机、敲字、转头和复杂运镜。确需动作参考先核实实际schema，不虚构未接入的参考视频或首尾帧能力。"
        "已批准phone_story_text_presentation表示消息文字移至后期气泡，并非删除原消息剧情。不能仅为缺少或错乱的手机汉字补拍；手机动作、人物、场景真实缺陷仍按证据处理。"
        "原文指定手机落脸等关键事件时，用户现已授权改用静态与反应镜头，但必须保留原因、反应和结果的明确剪辑映射；未授权时不能改为摔桌上或递文件；required_dialogue原样保留，禁止连正确对白也删除。"
        "不新增用户没要求的对白或剧情；保留无关合格素材；首轮仍未完成时记录待修复计划，不能抢先无限精修。"
        "每次只提一个待验证候选。不能通过删掉用户必需事件让坏片合格。"
        "输出JSON：{problem_assessment:{category,facts:[],strategy},diagnosis:[{fact,cause_hypothesis,confidence}],preserve:[],decision:'select_range|reedit|retake|need_evidence',"
        "changes:[{parameter,before,after,reason}],verification:[{requirement,observable_test}],"
        "next_call:{name,arguments},scope:'...'}。只返回这些决策字段，不复述合同、工具schema、repair_context、旧plan_check或整段输入。next_call必须符合实际schema；仅取证时可null。"
        "严格精简：facts最多2条、diagnosis最多2条、preserve最多2条、changes最多2条、verification最多2条；每条不超过60字。"
        "next_call.arguments只给实际工具必需字段；不要复制整份原合同、脚本、工具schema或原提示。若需要新prompt，最多350字，只写一个可执行动作和场景约束；准确对白字段由宿主从原生锁定来源逐字绑定。"
        "所有将进入画面或声音描述的字段必须使用可见/可听的正向陈述；例如用'continuous opaque wall panels around the room'描述无窗房间。禁止在prompt、scene、style、camera、soundscape及shots的状态/动作/验收字段写no、without、do not等否定禁令；审片限制只写forbidden_shortcuts元数据。宿主会按本机H3编译器规则预检，不合格的候选不得提交。"
        "submit_video多段每段最多8秒，9–15秒须单段。证据中没有原生成参数时不得假装已知原因，可先获取原job。"
        "若有实际ASR证据，可按时间区间核对重复/错对白，但转写不证明音色、情绪或口型；无音频证据时禁止判断对白正确。\n" + json.dumps(request, ensure_ascii=False))
    if request['targeted_repair_basis']:
        instruction += ("\n目标镜头已有哈希绑定的明确硬失败证据，且用户已批准仅修该镜；这足以支持提出一个最小局部返修方案，无需额外证明模型普遍无能力。"
            "不得放宽合同、改对白或跳过独立critic/schema/QC；证据仅授权修正该具体失败。")
    result = await evidence_json_turn(director, sid,
        [{"role": "user", "content": instruction}],
        "你是导演，做可验证的局部修改决策，当前用户剧本优先。",
        thinking=False, output_tokens=2400)
    critique_prompt = (
        "独立核对以下导演修改计划是否可执行，不能因为措辞专业就认可。repair_context.production_preferences是最新用户授权的呈现方法，优先于旧镜头拍法，但必须保留原剧情信息并列明确映射和复审，不是验收豁免。检查："
        "0.先核对problem_assessment与capability_snapshot：能力缺口或未决证据不得直接执行；执行故障要有实际失败回执，逻辑问题要有输入/分解矛盾；不能只催模型努力或声明升级已完成。"
        "1.与repair_context.original_scene原剧本及真实scene_reference的地点时间光线一致，不能用required_events未重写光线为由删掉场景要求。original_generation提供可核验旧参数，不是改验收的依据；必需事件及准确对白不继承旧提示擅改；"
        "若 contract.required_dialogue 与 original_generation.shots[].dialogue_lines 因翻译而不逐字相同，以锁定剧本和原生逐字对白行作为源文本；候选必须按顺序保留原 speaker_id 与 text，不得删改或翻译。"
        "2.changes声称拆镜/改单人调度时，next_call.arguments中的prompt、shots、camera是否真正一致落实，还是只加了否定词；"
        "3.不能把unknown缺证据说成已证实缺失，不能把原因假设说成确定原因或保证消除错误；"
        "4.保持角色和场景版本，范围最小，单次一版，明确如何验证原缺陷已修好；"
        "5.不能用改验收条件掩盖失败；当前镜头只需覆盖contract.required_events，后续镜头的动作和对白不能硬塞进本镜。"
        "6.握持、重力、运动路径、接触和结束支撑是否物理一致；自由下落无外力横飞、离手后悬停贴脸、镜头机位不显示必需路径时拒绝计划。获用户授权转后期的phone_story_text_presentation消息，不得以汉字缺失触发H3补拍；不等于放宽其他剧情、人物、声音门禁。"
        "工具字段必须依实际schema检查；submit_video顶层duration的最小值和单镜shots.duration不是同一字段。不能要求违反schema的数值，也不能凭字段差值推断额外黑场/静帧；实际时长应由素材探测复验。"
        "主角人数不等于全片只准这些人，剧本明确规定的保姆等配角不得擅删。输出JSON {accepted:boolean,violations:[{issue,evidence,required_change}],"
        "next_step:string}。不执行工具。严格精简输出：violations最多3项，每项字段不超过100字，next_step不超过120字；不得复述合同、原提示或整个schema；无阻断时accepted=true且violations=[]。"
        "若提案附带schema_valid=false或execution_error，必须accepted=false，并指出该确切校验错误。\n" + json.dumps({"authoritative_contract": reviewed["contract"],
            "observed_findings": reviewed["findings"], "available_tools":allowed, "proposal": result}, ensure_ascii=False))
    # One bounded revision of a rejected proposal; never execute either proposal here.
    revisions=[]
    for revision in range(2):
        call=result.get("next_call")
        result.pop("schema_valid",None);result.pop("execution_error",None)
        if call:
            if call.get("name") not in allowed:
                result["execution_error"]="建议调用不在实际修复工具目录内，须修正，不执行"
            else:
                try:
                    if call.get('name')=='submit_video':
                        pinned=_pin_source_dialogue(request.get('original_generation') or {},call.get('arguments') or {})
                        if pinned is not None:
                            result['dialogue_source_binding']={'protocol':'locked-source-dialogue-v1',
                                'source_task_id':source.get('task_id') if source else None,'line_count':pinned,
                                'meaning':'Exact speaker_id/text copied from original native generation receipt; no translation or approval implied.'}
                    validate(call.get("arguments"),catalog[call["name"]].input_schema)
                    if call["name"]=="submit_video":
                        prompt_issues=h3_prompt_issues(call.get("arguments") or {})
                        if prompt_issues:raise ValueError("; ".join(prompt_issues))
                        policy_issues=visual_issues(call["arguments"],preferences)
                        if policy_issues:raise ValueError("; ".join(policy_issues))
                        required=reviewed["contract"].get("required_dialogue",[])
                        source_args=(request.get('original_generation') or {})
                        dialogue_error=_dialogue_integrity_error(required,source_args,call["arguments"])
                        if dialogue_error:raise ValueError(dialogue_error)
                    result["schema_valid"]=True
                except Exception as exc:
                    result["schema_valid"] = False
                    result["execution_error"]=str(exc)[:500]
        result["repair_context"]=request["repair_context"]
        receipt=director.capabilities.archive_result(sid,"repair-plan",json.dumps(result,ensure_ascii=False))
        # Rebuild this independent check around the actual current proposal.
        critique_header=critique_prompt[:critique_prompt.index("\n")]
        if request['targeted_repair_basis']:
            critique_header += (" 若targeted_repair_basis.status=verified_targeted_repair且绑定字段与capability_snapshot一致，"
                "具体硬失败已由当前样片证实；无需要求证明模型普遍无能力。仅审查这个用户批准的单镜最小修复是否符合原合同，"
                "并仍须通过schema、独立一致性审查及新片复核。")
        current_critique=critique_header+"\n"+json.dumps({
            "authoritative_contract":reviewed["contract"],"observed_findings":reviewed["findings"],
            "original_generation":request["original_generation"],"repair_context":request["repair_context"],
            "audio_evidence":request.get("audio_evidence"),"historical_workflow_lessons":request["historical_workflow_lessons"],"capability_snapshot":request["capability_snapshot"],"targeted_repair_basis":request['targeted_repair_basis'],"available_tools":allowed,"proposal":proposal_context(result)},ensure_ascii=False)
        critique=await evidence_json_turn(director,sid,[{"role":"user","content":current_critique}],
            "你是执行前一致性检查，依据实际证据严格核对修改计划。",
            thinking=False, output_tokens=1000)
        if call and call.get("name")=="submit_video":
            from .interaction_admission import issues as interaction_issues
            host_issues=interaction_issues(call.get("arguments") or {},critique)
            if host_issues:
                critique={**critique,"accepted":False,"violations":[*(critique.get("violations") or []),*host_issues],"host_interaction_preflight":"explicit-contradiction-v1"}
        result['targeted_repair_basis']=request['targeted_repair_basis']
        host_diagnosis_issues=diagnosis_issues(result,request['capability_snapshot'],request['targeted_repair_basis'])
        if host_diagnosis_issues:
            critique={**critique,'accepted':False,'violations':[*list(critique.get('violations') or []),*host_diagnosis_issues]}
        result['capability_snapshot']=request['capability_snapshot']
        result['diagnosis_protocol']=request['capability_snapshot']['protocol']
        result["plan_check"]=critique
        result["ready_for_execution"]=bool(result.get("schema_valid") and critique.get("accepted") is True and not critique.get("violations"))
        result["evidence_file"]=receipt["path"];result["executed"]=False
        checked=director.capabilities.archive_result(sid,"checked-repair-plan",json.dumps(result,ensure_ascii=False))
        result["checked_evidence_file"]=checked["path"]
        if memory_ready and not result['ready_for_execution'] and critique.get('accepted') is False:
            source_memory.feedback(sid,[],json.dumps(critique.get('violations',[]),ensure_ascii=False)[:2000],
                str(critique.get('next_step') or '修订或补能力并实际验证，不重复原失败参数')[:2000],
                json.dumps({'checked_plan_file':checked['path'],'checked_plan_sha256':checked['sha256'],'protocol':result.get('diagnosis_protocol')},ensure_ascii=False))
        if result["ready_for_execution"] or (not call and critique.get("accepted") is True and not critique.get("violations")):return result
        director.reliability.audit(sid,{"rejected_mutation":call,"violations":critique.get("violations",[]),"schema_error":result.get("execution_error")})
        revisions.append({"proposal_evidence":checked["path"],"violations":critique.get("violations",[]),"schema_error":result.get("execution_error")})
        if revision==1:return result
        revision_request=("依据原合同和刚完成的独立复核，修订这一个局部修复候选，输出原计划JSON格式。"
            "这次仅允许一次修订，不能改变验收条件或把unknown变为通过。逐条落实rejection.violations中的每个required_change，并落实rejection.next_step；"
            "在changes.reason或实际工具arguments中的edit_notes/source_beats/prompt等有效字段，逐项写清对应证据和修改。不能只在口头reason里声称满足；"
            "若某项缺少证据、没有schema支持的落点或与锁定剧本冲突，必须改为need_evidence并令next_call=null，不得猜测或跳过。可用最多3条changes承接独立要求。"
            "所有将进入H3详细画面/声音描述的字段须为可见/可听正向陈述，明确改写任何no/without/do not否定句；审核限制仅放forbidden_shortcuts元数据。提交前宿主将执行与本机H3编译器一致的否定语句预检。"
            "保持必需动作、角色和准确对白；"
            "对白放在soundscape的spoken-only字段含义中，禁止屏幕字幕。原因仅是假设时用low/medium。"
            "API顶层duration与shots.duration按实际schema填写，不推断差值为黑场。生成后探测真实时长，"
            "按原edit_duration选择完整动作/对白区间；不能盲截丢失必需事件。不执行工具。"
            "仅输出JSON {problem_assessment:{category,facts:[],strategy},diagnosis:[{fact,cause_hypothesis,confidence}],preserve:[],"
            "decision:'select_range|reedit|retake|need_evidence',changes:[{parameter,before,after,reason}],"
            "verification:[{requirement,observable_test}],next_call:{name,arguments},scope:'...'}。"
            "next_call仅取证可null；不复述输入合同、工具schema、旧提案、plan_check或归档正文。\n"+
            json.dumps({"authoritative_request":request,"rejected_proposal":proposal_context(result),"rejection":critique,
                "schema_error":result.get("execution_error"),"revision_limit":1},ensure_ascii=False))
        result=await evidence_json_turn(director,sid,[{"role":"user","content":revision_request}],
            "修订可验证局部修复方案，原合同优先且不能降低门禁。",
            thinking=False, output_tokens=1400)
        result["revision_history"]=revisions
    return result
