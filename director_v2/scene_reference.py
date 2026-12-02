"""Durable scene preproduction, scoped to real locations and lighting variants."""
from __future__ import annotations
import base64
import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from .service import _assets
from .media_review import evidence_json_turn

CHECKS = ("nine_panel_layout", "same_location", "spatial_consistency", "lighting", "required_props", "no_people_or_overlays", "visual_style_consistency")

def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()

def context_key(state):
    return digest({"script_revision": state.get("script_revision"), "script": state.get("script"),
        "shots": [{k: s.get(k) for k in ("shot_id", "scene_id", "scene", "scene_en", "prompt_en", "action")} for s in state.get("shots", [])]})

def contract(location, variant):
    return {k: location[k] for k in ("location_key", "name", "geometry_en")} | {
        k: variant[k] for k in ("variant_key", "lighting_en")}

def entries(plan):
    return [(location, variant, digest(contract(location, variant))[:20])
        for location in plan.get("locations", []) for variant in location["lighting_variants"]]

def validate_plan(plan, state):
    locations = plan.get("locations") if isinstance(plan, dict) else None
    if not isinstance(locations, list) or not locations or len(locations)>24:
        raise ValueError("Scene plan needs 1-24 actual locations")
    seen_locations, bound = set(), []
    for location in locations:
        for k in ("location_key", "name", "geometry_en"):
            if not isinstance(location.get(k), str) or not location[k].strip():
                raise ValueError("Missing location " + k)
        if len(location["geometry_en"]) < 20 or not re.fullmatch(r"[a-z0-9_-]{1,64}", location["location_key"]):
            raise ValueError("Invalid geometry or location key")
        if location["location_key"] in seen_locations:
            raise ValueError("Duplicate location key")
        seen_locations.add(location["location_key"])
        variants=location.get("lighting_variants")
        if not isinstance(variants,list) or not variants or len(variants)>8:
            raise ValueError("Each location needs real lighting variants")
        seen_variants=set()
        for variant in variants:
            key=variant.get("variant_key")
            if not isinstance(key,str) or not re.fullmatch(r"[a-z0-9_-]{1,64}",key) or key in seen_variants:
                raise ValueError("Duplicate/invalid lighting variant")
            seen_variants.add(key)
            if not isinstance(variant.get("lighting_en"),str) or len(variant["lighting_en"].strip())<8:
                raise ValueError("Missing specific time of day / lighting")
            ids=variant.get("shot_ids")
            if not isinstance(ids,list) or not ids or any(not isinstance(i,str) for i in ids):
                raise ValueError("Each variant must bind actual shots")
            bound.extend(ids)
    expected=[s["shot_id"] for s in state.get("shots",[])]
    if len(bound)!=len(set(bound)) or set(bound)!=set(expected):
        raise ValueError("Every real shot must bind exactly once; no invented, omitted or duplicate shot IDs")

def evidence(path):
    try:
        data=Path(path).read_bytes()
        return hashlib.sha256(data).hexdigest(), json.loads(data)
    except (OSError,ValueError,TypeError):
        return None, {}

def plan_binding_reviewed(flow, location, variant):
    sha,proof=evidence(flow.get("plan_evidence_file"))
    if (not sha or sha!=flow.get("plan_evidence_sha256") or proof.get("kind")!="scene_plan_review"
        or proof.get("source_key")!=flow.get("source_key") or proof.get("candidate")!=flow.get("plan")):
        return False
    review=proof.get("review") or {}
    if proof.get("scope")!="per_location_variant":
        return bool(review.get("accepted") is True and review.get("observations") and
            all(review.get("checks",{}).get(k)=="pass" for k in ("location_binding","day_night","layout","story_props")))
    for item in review.get("group_evidence",[]):
        group_sha,group=evidence(item.get("evidence_file"))
        if not group_sha or group_sha!=item.get("sha256"):
            continue
        if (group.get("kind")!="scene_location_plan_review" or group.get("source_key")!=flow.get("source_key")
            or group.get("request",{}).get("location_plan")!=location):
            continue
        rows=[r for r in group.get("review",{}).get("variants",[]) if r.get("variant_key")==variant["variant_key"]]
        return bool(len(rows)==1 and rows[0].get("observed") and
            all(rows[0].get("checks",{}).get(k)=="pass" for k in ("location_binding","day_night","layout","story_props")))
    return False



def objection_blocks(state, key, record):
    """A recorded actual-image contradiction cannot be erased by a model pass.

    Keep current-asset objections closed even if their archive was lost/tampered.
    A distinct repair candidate has a new asset ID and must earn its own review.
    """
    objection=record.get("review_objection")
    if not objection or not isinstance(objection,dict):
        return bool(objection)
    return (objection.get("asset_id")==record.get("asset_id") or
        bool(objection.get("image_sha256") and objection["image_sha256"]==record.get("image_sha256")))

def reference_for(state, shot_id):
    camera_lock=state.get("four_angle_camera_lock") or {}
    if camera_lock.get("locked") is True and camera_lock.get("script_revision")==state.get("script_revision"):
        binding=(camera_lock.get("bindings") or {}).get(shot_id) or {}
        camera=(camera_lock.get("cameras") or {}).get(str(binding.get("camera_no"))) or {}
        record=camera.get("record") or {}
        sha,proof=evidence(record.get("evidence_file"))
        checks=proof.get("checks") or {}
        if (binding.get("asset_id")==record.get("asset_id") and record.get("status")=="reviewed"
            and sha and sha==record.get("evidence_sha256") and proof.get("kind")=="scene_camera_review"
            and proof.get("scope")=="actual_single_scene_camera" and proof.get("asset_id")==record.get("asset_id")
            and proof.get("image_sha256")==record.get("image_sha256")
            and proof.get("camera_no")==binding.get("camera_no")
            and proof.get("script_revision")==state.get("script_revision")
            and all(checks.get(k)=="pass" for k in ("single_view","fixed_room_layout","north_south_seating","camera_match","no_people_or_overlays"))):
            return {**record,"camera_no":binding.get("camera_no"),"contract_key":f"camera-{binding.get('camera_no')}"}
    flow=state.get("scene_reference_workflow") or {}
    if flow.get("source_key")!=context_key(state):
        return None
    plan=flow.get("plan") or {}
    try:
        validate_plan(plan,state)
    except (KeyError,TypeError,ValueError):
        return None
    for location,variant,key in entries(plan):
        if shot_id not in variant["shot_ids"]:
            continue
        if not plan_binding_reviewed(flow,location,variant):
            return None
        record=(flow.get("records") or {}).get(key) or {}
        if objection_blocks(state,key,record):
            return None
        if record.get("status")!="reviewed" or record.get("script_revision")!=state.get("script_revision"):
            return None
        sha, proof=evidence(record.get("evidence_file"))
        if (not sha or sha!=record.get("evidence_sha256") or proof.get("kind")!="scene_reference_review"
            or proof.get("scope")!="actual_nine_grid_image" or proof.get("asset_id")!=record.get("asset_id")
            or proof.get("script_revision")!=state.get("script_revision") or proof.get("contract_key")!=key
            or proof.get("image_sha256")!=record.get("image_sha256")
            or proof.get("contract")!=contract(location,variant)
            or not record.get("image_sha256") or
            any(proof.get("checks",{}).get(c)!="pass" for c in CHECKS)):
            return None
        observed=proof.get("panels")
        if not isinstance(observed,list) or len(observed)!=9 or {p.get("panel") for p in observed if isinstance(p,dict)}!=set(range(1,10)):
            return None
        return {**record,"contract_key":key,"contract":contract(location,variant)}
    return None

def all_ready(state):
    return bool(state.get("shots")) and all(reference_for(state,s["shot_id"]) for s in state["shots"])

async def video_arguments(director, state, args, *, sid=None):
    shot_id=(state.get("execution_attempt") or {}).get("shot_id")
    ref=reference_for(state,shot_id)
    if not ref:
        raise ValueError("场景九宫格未生成、未实际审核或版本不匹配；先完成场景前置，不提交新视频。")
    if args.get("scene_asset_id") and args["scene_asset_id"]!=ref["asset_id"]:
        raise ValueError("视频指定场景参考与本镜已审核的地点/日夜版本不一致。")
    data,_=await director.workbench.image(ref["asset_id"])
    if hashlib.sha256(data).hexdigest()!=ref["image_sha256"]:
        raise ValueError("场景参考内容已改变，旧审核失效，须复审后再拍视频。")
    # The Workbench H3 API admits only approved reference images. A reviewed
    # project record alone never changes its asset-library role.
    if not sid:raise ValueError("场景定稿缺少原任务会话，未提交视频。")
    current=director.capabilities.project_read(sid)["state"]
    fresh=reference_for(current,shot_id)
    if not fresh or fresh["asset_id"]!=ref["asset_id"] or fresh["evidence_sha256"]!=ref["evidence_sha256"]:
        raise ValueError("场景审核/选片版本在定稿前改变，未提交视频。")
    listed=await director.workbench.call("list_assets",{"query":ref["asset_id"],"kind":"image","limit":10})
    asset=next((x for x in listed.get("assets",[]) if x.get("id")==ref["asset_id"]),None)
    if not asset or asset.get("kind")!="image" or asset.get("role") not in {"candidate","approved"}:
        raise ValueError("已审核场景图片在工作台不存在或角色状态无效，未提交视频。")
    if asset["role"]=="candidate":
        summary=("Actual nine-grid scene image only; all seven scene checks pass. "
            "Source image SHA256 "+ref["image_sha256"]+"; review SHA256 "+ref["evidence_sha256"]+
            ". This approves a filming reference, never a video, motion/audio or episode.")
        promoted=await director.workbench.call("promote_asset",{"id":ref["asset_id"],
            "name":"Scene reference "+ref["contract_key"],"category":"scene","quality_checks":{},
            "validation_summary":summary})
        director.capabilities.archive_result(sid,"scene-reference-promotion",json.dumps({
            "asset_id":ref["asset_id"],"script_revision":current.get("script_revision"),
            "contract_key":ref["contract_key"],"image_sha256":ref["image_sha256"],
            "review_file":ref["evidence_file"],"review_sha256":ref["evidence_sha256"],
            "scope":"actual_scene_reference_image_only","result":promoted},ensure_ascii=False))
        listed=await director.workbench.call("list_assets",{"query":ref["asset_id"],"kind":"image","limit":10})
        asset=next((x for x in listed.get("assets",[]) if x.get("id")==ref["asset_id"]),None)
        if not asset or asset.get("role")!="approved" or asset.get("category")!="scene":
            raise ValueError("场景图片定稿未取得可核验回执，未提交视频；先对账，不重复提升。")
    latest=director.capabilities.project_read(sid)["state"]
    fresh=reference_for(latest,shot_id)
    data,_=await director.workbench.image(ref["asset_id"])
    if (not fresh or fresh["asset_id"]!=ref["asset_id"] or fresh["evidence_sha256"]!=ref["evidence_sha256"]
        or hashlib.sha256(data).hexdigest()!=ref["image_sha256"]):
        raise ValueError("场景图片内容/审核版本在定稿期间改变，未提交视频。")
    return {**args,"scene_asset_id":ref["asset_id"]}

def write(director,sid,expected,patch):
    current=director.capabilities.project_read(sid)
    if context_key(current["state"])!=expected:
        return False
    director.capabilities.project_write(sid,current["revision"],patch)
    return True

def hold(director,root_id,reason):
    director.wait_for(root_id,"awaiting_system_evidence",waiting_for="scene_reference_evidence",
        missing_what=reason,owner="system",timeout_seconds=300,response=reason+" 原素材和场景回执已保存，未清除审核门禁。",
        current_tool="scene_reference:hold")
    return False

FOUR_CAMERAS={
  1:"FRONT VIEW from the south looking north; north-wall door in back, centered desk, Chen Mo's chair south and Lao Chen's chair north, facing across the desk.",
  2:"CENTRAL DIALOGUE VIEW, fixed oblique camera; same north-wall door and centered desk; Chen Mo remains in the south chair and Lao Chen in the north chair, facing across the desk. Compose Chen Mo frame-left and Lao Chen frame-right without changing their room positions.",
  3:"REAR VIEW from the north looking south; same centered desk and north-wall door; Chen Mo remains south and Lao Chen north, facing across the desk.",
  4:"OVERHEAD TOP-DOWN VIEW clearly showing the north-wall door, centered desk, Chen Mo's chair at the south end and Lao Chen's chair at the north end, facing across the desk."
}
FOUR_CAMERA_SHOTS={"1":["S01","S13"],"2":[f"S{i:02d}" for i in range(2,13)],"3":[],"4":["S14"]}
FOUR_CAMERA_CHECKS=("single_view","fixed_room_layout","north_south_seating","camera_match","no_people_or_overlays")

async def advance_four_angles(director,root_id,catalog,state):
    sid=director.store.get(root_id)["session_id"]
    retake=state.get("scene_retake") or {}
    flow=state.get("four_angle_scene_workflow") or {}
    cameras=flow.get("cameras") or {}
    if flow.get("status") in {"needs_evidence","locked"}:
        return False
    if not cameras:
        prompts=[("[[SINGLE_SCENE_CAMERA]] Photorealistic single scene reference image; no collage/grid. Small windowless interview room, plain walls. "
          "Hard layout: the only door is on the NORTH wall; desk exactly centered; exactly two chairs face across it on the NORTH-SOUTH axis; "
          "Chen Mo's chair is SOUTH, Lao Chen's is NORTH; never put chairs east/west. "+FOUR_CAMERAS[i]+
          " Empty room, no people, text, sign, watermark or extra chairs.") for i in range(1,5)]
        call_id="scene-four-"+digest([root_id,state.get("script_revision"),prompts])[:24]
        args={"prompts":prompts,"asset_type":"SCENE","scene_layout_mode":"single_frame",
              "reference_asset_ids":[],"resolution":"720p"}
        current=director.capabilities.project_read(sid)
        director.capabilities.project_write(sid,current["revision"],{"four_angle_scene_workflow":{
            "status":"submitting","call_id":call_id,"generation_args":args,"prompts":prompts,
            "script_revision":state.get("script_revision")},
            "execution_attempt":{"id":call_id,"shot_id":None,"reason":"生成四张独立机位场景参考"}})
        director.update(root_id,"planning",current_tool="scene_four_angles:generate",read_only_rounds=0)
        result=await director.invoke(root_id,{"id":call_id,"function":{"name":"generate_image_batch",
            "arguments":json.dumps(args,ensure_ascii=False)}},catalog)
        assets=_assets(result)
        if result.get("error") or result.get("accepted") is False or len(assets)!=4:
            current=director.capabilities.project_read(sid)
            director.capabilities.project_write(sid,current["revision"],{"four_angle_scene_workflow":{
                "status":"needs_evidence","error":str(result.get("error") or f"expected 4 assets; received {len(assets)}"),
                "generation_args":args,"script_revision":state.get("script_revision")}})
            director.wait_for(root_id,"awaiting_system_evidence",waiting_for="four_scene_camera_assets",
                missing_what=f"需要4张独立场景图，实际回执{len(assets)}张。未绑定镜头。",owner="system",timeout_seconds=300,
                response="四机位图像回执数量异常，任务暂停，不会提交14镜视频。",recovery_options=["reconcile_generation_receipt","fail_task"],current_tool="scene_four_angles:hold")
            return False
        rows={str(i):{"camera_no":i,"asset_id":assets[i-1]["id"],"status":"pending_review",
              "script_revision":state.get("script_revision"),"prompt":prompts[i-1]} for i in range(1,5)}
        current=director.capabilities.project_read(sid)
        director.capabilities.project_write(sid,current["revision"],{"four_angle_scene_workflow":{
            "status":"reviewing","cameras":rows,"script_revision":state.get("script_revision"),
            "generated_at":datetime.now(timezone.utc).isoformat()}})
        return True
    for key in ("1","2","3","4"):
        row=cameras.get(key) or {}
        if row.get("status")=="pending_review":
            data,mime=await director.workbench.image(row["asset_id"])
            actual=hashlib.sha256(data).hexdigest()
            content=[{"type":"text","text":"审核实际图片 camera "+key+"。固定要求："+FOUR_CAMERAS[int(key)]+"\n仅按图像像素判定；看不清为unknown，不能按提示词推定。"},
              {"type":"image_url","image_url":{"url":f"data:{mime};base64,{base64.b64encode(data).decode()}"}}]
            try:
                review=await evidence_json_turn(director,sid,[{"role":"user","content":content}],
                  '你是场景图审核员。只返回JSON：{"checks":{"single_view":"pass|fail|unknown","fixed_room_layout":"pass|fail|unknown","north_south_seating":"pass|fail|unknown","camera_match":"pass|fail|unknown","no_people_or_overlays":"pass|fail|unknown"},"observed":"可见证据","defects":["问题"]}。逐项看实际图片。门须在北墙，桌居中，两椅在南北两端相对；视角符合要求；无人物文字水印。关键位置看不清必须unknown。')
                checks=review.get("checks") or {}
                passed=all(checks.get(k)=="pass" for k in FOUR_CAMERA_CHECKS)
            except (ValueError,RuntimeError) as exc:
                review={"checks":{},"defects":[str(exc)]};checks={};passed=False
            proof={**review,"checks":checks,"kind":"scene_camera_review","scope":"actual_single_scene_camera",
                "asset_id":row["asset_id"],"image_sha256":actual,"camera_no":int(key),
                "script_revision":state.get("script_revision"),"geometry_contract":FOUR_CAMERAS[int(key)]}
            archive=director.capabilities.archive_result(sid,"scene-camera-review",json.dumps(proof,ensure_ascii=False))
            result={**row,"status":"reviewed" if passed else "needs_evidence","checks":checks,
                "image_sha256":actual,"evidence_file":archive["path"],"evidence_sha256":archive["sha256"],
                "defects":review.get("defects",[]),"observed":review.get("observed","")}
            latest=director.capabilities.project_read(sid);newflow=dict(latest["state"].get("four_angle_scene_workflow") or {})
            newflow["cameras"]={**(newflow.get("cameras") or {}),key:result}
            director.capabilities.project_write(sid,latest["revision"],{"four_angle_scene_workflow":newflow})
            if not passed:
                director.wait_for(root_id,"awaiting_system_evidence",waiting_for="camera_"+key+"_review",
                  missing_what="机位"+key+"图片未通过硬审核："+str(result.get("defects") or checks),owner="system",
                  timeout_seconds=300,response="该机位实际图片未通过审核；仅重生成失败机位，不提交镜头视频。",
                  recovery_options=["regenerate_failed_camera","fail_task"],current_tool="scene_four_angles:hold")
                return False
            return True
        if row.get("status")=="needs_evidence":
            director.wait_for(root_id,"awaiting_system_evidence",waiting_for="camera_"+key+"_review",
              missing_what="机位"+key+"图片审核未通过，镜头绑定关闭。",owner="system",timeout_seconds=300,
              response="该机位场景图尚未通过审核；不会提交镜头视频。",
              recovery_options=["regenerate_failed_camera","fail_task"],current_tool="scene_four_angles:hold")
            return False
    if not all((cameras.get(str(i)) or {}).get("status")=="reviewed" for i in range(1,5)):
        return False
    approved={}
    for i in range(1,5):
        key=str(i);row=cameras[key]
        listed=await director.workbench.call("list_assets",{"query":row["asset_id"],"kind":"image","limit":10})
        asset=next((x for x in listed.get("assets",[]) if x.get("id")==row["asset_id"]),None)
        if not asset:raise RuntimeError("四机位场景图在工作台不可核验，未开拍。")
        if asset.get("role")=="candidate":
            await director.workbench.call("promote_asset",{"id":row["asset_id"],"name":f"Interview scene camera {i}",
              "category":"scene","quality_checks":{},"validation_summary":
              f"Actual single scene-camera image; five checks pass. image SHA256 {row['image_sha256']}; review SHA256 {row['evidence_sha256']}"})
            listed=await director.workbench.call("list_assets",{"query":row["asset_id"],"kind":"image","limit":10})
            asset=next((x for x in listed.get("assets",[]) if x.get("id")==row["asset_id"]),None)
        if not asset or asset.get("role")!="approved" or asset.get("category")!="scene":
            raise RuntimeError("四机位场景图未取得正式登记回执，未开拍。")
        approved[key]={"camera_no":i,"asset_id":row["asset_id"],"image_sha256":row["image_sha256"],
          "evidence_sha256":row["evidence_sha256"],"evidence_file":row["evidence_file"],"checks":row["checks"],
          "status":"reviewed","script_revision":row["script_revision"]}
    bindings={}
    for camera,shots in FOUR_CAMERA_SHOTS.items():
        for shot_id in shots:bindings[shot_id]={"camera_no":int(camera),"asset_id":approved[camera]["asset_id"]}
    lock={"locked":True,"locked_at":datetime.now(timezone.utc).isoformat(),"script_revision":state.get("script_revision"),
      "cameras":{k:{"record":v} for k,v in approved.items()},"bindings":bindings,
      "camera_table":{"S01":1,"S02-S12":2,"S13":1,"S14":4},"unassigned_camera_3":approved["3"]}
    overrides=dict(state.get("generation_prompt_overrides") or {})
    for shot_id,binding in bindings.items():
        n=binding["camera_no"]
        overrides[shot_id]=(str(overrides.get(shot_id) or "").rstrip()+" Locked scene camera angle "+str(n)+": "+FOUR_CAMERAS[n]).strip()
    old_pipeline=state.get("production_pipeline") or {}
    history=list(state.get("production_pipeline_history") or [])
    if old_pipeline.get("takes"):
        history.append({**old_pipeline,"status":"superseded_by_four_angle_full_reshoot","superseded_at":datetime.now(timezone.utc).isoformat()})
    current=director.capabilities.project_read(sid)
    director.capabilities.project_write(sid,current["revision"],{
      "four_angle_camera_lock":lock,"generation_prompt_overrides":overrides,"production_pipeline_history":history,
      "production_pipeline":{"plan_id":"four-angle-reset-"+digest([root_id,state.get("script_revision")]),"stage":"first_pass","takes":{},"reviews":{}},
      "scene_retake":{**retake,"status":"locked","locked_camera_assets":approved,"locked_at":lock["locked_at"]},
      "four_angle_scene_workflow":{**flow,"status":"locked","cameras":cameras},"stage":"first_pass",
      "next_action":"四张场景机位逐图审核并登记完成；按机位锁定表全量重拍14镜，完成后进入QC。"})
    root=director.store.get(root_id);task_result=dict(root.get("result") or {});direct=dict(task_result.get("direct_execution") or {})
    task_result["direct_execution"]={**direct,"start_step":6,"objective":"用四张已审核场景机位按锁定表全量生成14镜并进入QC。",
      "status":"preflight","applied":False,"source":"four_angle_scene_checkpoint"}
    task_result["camera_table_lock"]={"S01":1,"S02-S12":2,"S13":1,"S14":4,"asset_ids":{k:v["asset_id"] for k,v in approved.items()}}
    director.store.transition(root_id,root["phase"],root["phase"],result=task_result)
    director.update(root_id,"planning",current_tool="direct_execution_preflight",read_only_rounds=0,
      scene_camera_assets={k:v["asset_id"] for k,v in approved.items()})
    return True

PLAN_PROTOCOL = "location-critic-v2"

async def critique_plan(director,root,state,candidate):
    from .production_sequence import scene_sections
    sid=root["session_id"]
    text=state["script"]["text"]
    sections={part["scene_id"]:part["text"] for part in scene_sections(text)}
    checkpoint=(director.store.get(root["task_id"]).get("result") or {}).get("scene_plan_critique") or {}
    key=digest([context_key(state),candidate,PLAN_PROTOCOL])
    groups=checkpoint.get("groups",{}) if checkpoint.get("key")==key else {}
    groups=dict(groups)
    for location in candidate["locations"]:
        name=location["location_key"]
        if name in groups:continue
        shot_ids={s for v in location["lighting_variants"] for s in v["shot_ids"]}
        shots=[{k:v for k,v in s.items() if k in ("shot_id","scene_id","scene","scene_en","prompt_en","action")}
            for s in state["shots"] if s["shot_id"] in shot_ids]
        scoped="\n\n".join(sections[i] for i in dict.fromkeys(s.get("scene_id") for s in shots) if i in sections) or text
        request={"original_script_sections":scoped,"location_plan":location,"actual_bound_shots":shots,
            "host_validation":"All episode shot IDs are unique, present exactly once and real. Other locations omitted deliberately."}
        director.update(root["task_id"],"planning",current_tool="scene_reference:critique:"+name,read_only_rounds=0)
        result=None
        for retry in range(2):
            result=await evidence_json_turn(director,sid,[{"role":"user","content":json.dumps(request,ensure_ascii=False)}],
                '独立核对当前一个地点的场景方案，仅评价所给实际镜头，不推断未列出的其他地点。'
                '核对真实地点归属、明确指定的日夜、同地点固定布局与关键叙事物件。'
                '剧本/分镜未规定的次要布局与日夜允许导演合理美术选择，不得凭偏好判硬失败；明确指定的时间和物件不能更改。'
                '不要输出思考过程、自问自答或假设冲突。每条observed不超过160字；最多3条失败理由，必须引用原文的真实矛盾依据。'
                '逐光照变体返回JSON：{"variants":[{"variant_key":"原key","checks":{"location_binding":"pass|fail|unknown",'
                '"day_night":"pass|fail|unknown","layout":"pass|fail|unknown","story_props":"pass|fail|unknown"},'
                '"observed":"对实际镜头和原文的简短核对"}],"violations":[{"variant_key":"原key","source_quote":"原剧本原句",'
                '"proposed":"候选中冲突设置","reason":"简短说明"}]}。无真实矛盾则violations为空，未知仍unknown。')
            try:
                rows=result.get("variants")
                expected={v["variant_key"] for v in location["lighting_variants"]}
                if (not isinstance(rows,list) or len(rows)!=len(expected) or
                    {row.get("variant_key") for row in rows if isinstance(row,dict)}!=expected):
                    raise ValueError("Variant review must cover each actual variant exactly once")
                for row in rows:
                    if not isinstance(row.get("observed"),str) or not 0<len(row["observed"])<=220:
                        raise ValueError("Return concise observed evidence, not speculative reasoning")
                    if any(row.get("checks",{}).get(k) not in {"pass","fail","unknown"}
                        for k in ("location_binding","day_night","layout","story_props")):
                        raise ValueError("Invalid per-variant checks")
                violations=result.get("violations") or []
                if not isinstance(violations,list) or len(violations)>3:
                    raise ValueError("At most three concrete contradictions")
                failed={row["variant_key"] for row in rows if "fail" in row["checks"].values()}
                supported=set()
                for item in violations:
                    if (not isinstance(item,dict) or item.get("variant_key") not in expected
                        or not isinstance(item.get("source_quote"),str) or not item["source_quote"].strip()
                        or item["source_quote"] not in scoped or len(str(item.get("reason","")))>220
                        or not item.get("proposed")):
                        raise ValueError("A failure needs a real scoped screenplay quote and concrete proposed contradiction")
                    supported.add(item["variant_key"])
                if not failed<=supported:
                    raise ValueError("Unsupported failure; provide actual screenplay contradiction or remain unknown")
                break
            except (ValueError,TypeError,KeyError) as exc:
                error=director.capabilities.archive_result(sid,"scene-critic-invalid-protocol",json.dumps({
                    "location_key":name,"result":result,"error":str(exc),"protocol":PLAN_PROTOCOL},ensure_ascii=False))
                if retry:raise ValueError("Scoped scene critic invalid after two bounded attempts: "+str(exc))
                request["format_correction"]=str(exc)
        archive=director.capabilities.archive_result(sid,"scene-location-plan-review",json.dumps({
            "kind":"scene_location_plan_review","protocol":PLAN_PROTOCOL,"source_key":context_key(state),
            "request":request,"review":result},ensure_ascii=False))
        groups[name]={"review":result,"evidence_file":archive["path"],"evidence_sha256":archive["sha256"]}
        director.update(root["task_id"],scene_plan_critique={"key":key,"groups":groups,"completed":len(groups),"total":len(candidate["locations"])})
    rows=[r for group in groups.values() for r in group["review"]["variants"]]
    checks={}
    for k in ("location_binding","day_night","layout","story_props"):
        values=[r["checks"][k] for r in rows]
        checks[k]="fail" if "fail" in values else "unknown" if "unknown" in values else "pass"
    return {"accepted":all(v=="pass" for v in checks.values()),"checks":checks,
        "observations":[r["observed"] for r in rows],
        "violations":[item for group in groups.values() for item in group["review"].get("violations",[])],
        "group_evidence":[{"evidence_file":g["evidence_file"],"sha256":g["evidence_sha256"]} for g in groups.values()],
        "protocol":PLAN_PROTOCOL}



async def make_plan(director,root,state,flow):
    sid=root["session_id"]; key=context_key(state)
    failures=[]; candidate=None
    draft_path=flow.get("candidate_evidence_file")
    draft_sha,draft=evidence(draft_path)
    if (draft_sha and draft_sha==flow.get("candidate_evidence_sha256") and draft.get("source_key")==key
        and draft.get("kind") in {"scene_plan_review","scene_reference_draft"}):
        candidate=draft.get("candidate")
    for attempt in range(2):
        scene_retake=state.get("scene_retake") or {}
        request={"script":state["script"],"shots":[{k:v for k,v in shot.items() if k in ("shot_id","scene_id","scene","scene_en","prompt_en","action")} for shot in state["shots"]],"previous_candidate":candidate,"corrections":failures,
            "director_scene_constraints":scene_retake.get("constraints")}
        instruction=("你是本地导演的场景美术规划师。先依据原剧本和每个镜头规划场景参考，禁止修改剧情、人物、分镜或对白。"
            "若给出导演场景约束，必须逐项落实到地点几何和九格机位顺序，不得改成通用角度描述："+str(scene_retake.get("constraints") or "无额外约束")+"。"
            "面试房座位硬约束：exactly two chairs on opposite NORTH and SOUTH ends of the central desk; the SOUTH chair is Chen Mo's and faces NORTH; the NORTH chair is Lao Chen's and faces SOUTH. Never place the two chairs side-by-side on the east and west edges of the desk."
            "地点按真实空间合并，不能按场景编号直接合并；同一场有多地点必须分开，同地点跨场复用布局。"
            "日夜和不同光照独立variant，但相同地点的门窗、桌椅、电脑、通道、材质等空间几何必须一致。"
            "道具特写也绑定其所属实际地点。原文未给出的次要布景可作合理美术决定，但不得改变关键道具与叙事。"
            "每地点/光照生成一张同空间的3x3九宫格，全部九格填满，不是九个不同场景，无人物、字幕、标识、水印；"
            "精确屏幕文字留给单镜道具修复，不在场景参考上生成文字。只返回JSON："
            '{"locations":[{"location_key":"英文slug","name":"实际地点","geometry_en":"英文具体布局/固定物件/材质",'
            '"lighting_variants":[{"variant_key":"英文slug","lighting_en":"英文具体日夜/光源",'
            '"shot_ids":["真实shot_id"]}]}]}。每镜恰好绑定一次。')
        director.update(root["task_id"],"planning",current_tool="scene_reference:plan",read_only_rounds=0)
        try:
            if candidate is None or attempt:
                candidate=await evidence_json_turn(director,sid,[{"role":"user","content":json.dumps(request,ensure_ascii=False)}],instruction)
            validate_plan(candidate,state)
            draft=director.capabilities.archive_result(sid,"scene-reference-draft",json.dumps({
                "kind":"scene_reference_draft","candidate":candidate,"source_key":key,"protocol":PLAN_PROTOCOL},ensure_ascii=False))
            flow={**flow,"source_key":key,"candidate_evidence_file":draft["path"],"candidate_evidence_sha256":draft["sha256"],"planner_protocol":PLAN_PROTOCOL,"status":"planning"}
            if not write(director,sid,key,{"scene_reference_workflow":flow}):return True
            critic=await critique_plan(director,root,state,candidate)
            proof={"kind":"scene_plan_review","scope":"per_location_variant","source_key":key,"candidate":candidate,"review":critic}
            archive=director.capabilities.archive_result(sid,"scene-reference-plan-review",json.dumps(proof,ensure_ascii=False))
            bound_flow={**flow,"plan":candidate,"plan_evidence_file":archive["path"],"plan_evidence_sha256":archive["sha256"],
                "scene_retake_constraints":(state.get("scene_retake") or {}).get("constraints")}
            plan_holds=[{"contract_key":ckey,"location":loc["name"],"variant":var["variant_key"],"status":"unknown",
                "reason":"Scoped plan review has not passed; retain exact group evidence and do not generate this variant."}
                for loc,var,ckey in entries(candidate) if not plan_binding_reviewed(bound_flow,loc,var)]
            ready_count=len(entries(candidate))-len(plan_holds)
            if plan_holds and ready_count and "fail" not in critic.get("checks",{}).values():
                write(director,sid,key,{"scene_reference_required":True,"scene_reference_workflow":{
                    **bound_flow,"status":"preparing_with_plan_holds","plan_holds":plan_holds,"variant_admission_version":"per_variant_v1"},
                    "next_action":"先生成并实际审核已通过方案核对的场景；未知地点/光照保留待办，不放行该镜或整集剪辑。"})
                return True
            if critic.get("accepted") is not True or not critic.get("observations") or any(
                critic.get("checks",{}).get(k)!="pass" for k in ("location_binding","day_night","layout","story_props")):
                failures=critic.get("violations") or ["Scene plan critique did not verify all requirements"]
                continue
            new={**flow,"source_key":key,"plan":candidate,"plan_evidence_file":archive["path"],"plan_evidence_sha256":archive["sha256"],
                 "status":"preparing","errors":[],"planner_protocol":PLAN_PROTOCOL,
                 "scene_retake_constraints":(state.get("scene_retake") or {}).get("constraints")}
            write(director,sid,key,{"scene_reference_required":True,"scene_reference_workflow":new,
                "next_action":"先完成真实地点/日夜九宫格审核与镜头绑定，再提交新视频；保留现有素材。"})
            return True
        except (ValueError,KeyError,TypeError,RuntimeError) as exc:
            failures=[str(exc)]
            director.capabilities.archive_result(sid,"scene-reference-plan-error",json.dumps(
                {"source_key":key,"attempt":attempt+1,"candidate":candidate,"error":str(exc)},ensure_ascii=False))
    write(director,sid,key,{"scene_reference_required":True,"scene_reference_workflow":{
        **flow,"source_key":key,"plan":None,"status":"needs_plan_revision","errors":failures,"planner_protocol":PLAN_PROTOCOL,"variant_admission_version":"per_variant_v1"}})
    return hold(director,root["task_id"],"场景规划两种候选仍未通过核对："+str(failures))

async def review_reference(director,sid,state,location,variant,key,record):
    data,mime=await director.workbench.image(record["asset_id"])
    actual=hashlib.sha256(data).hexdigest()
    if objection_blocks(state,key,{**record,"image_sha256":actual}):
        return {**record,"status":"needs_evidence","image_sha256":actual,"error":"Actual-image contradiction remains unresolved; preserve its evidence and require actually repaired image content, not another ID or model assertion."}
    message=[{"type":"text","text":"实际生成的场景九宫格。合同："+json.dumps(contract(location,variant),ensure_ascii=False)},
        {"type":"image_url","image_url":{"url":f"data:{mime};base64,{base64.b64encode(data).decode()}"}}]
    # Compare the same real location under another lighting; do not compare unrelated places.
    comparisons=[]
    for other_location,other_variant,other_key in entries(state["scene_reference_workflow"]["plan"]):
        if other_key==key or other_location["location_key"]!=location["location_key"]:
            continue
        other=reference_for(state,other_variant["shot_ids"][0])
        if other:
            reference,refmime=await director.workbench.image(other["asset_id"])
            if hashlib.sha256(reference).hexdigest()!=other["image_sha256"]:
                raise ValueError("Earlier scene anchor changed; stop for rereview")
            message.extend([{"type":"text","text":"同一地点已审核的其他光照参考；只对比固定空间几何："+other["asset_id"]},
                {"type":"image_url","image_url":{"url":f"data:{refmime};base64,{base64.b64encode(reference).decode()}"}}])
            comparisons.append({"asset_id":other["asset_id"],"sha256":other["image_sha256"]})
    result=await evidence_json_turn(director,sid,[{"role":"user","content":message}],
        '你是场景美术验收员，只依据实际图片检查，不用提示词或生成成功证明通过。'
        '九格应同一实际空间、固定物件位置/建筑一致、指定日夜/光照一致，全部格填满且无人物/字幕/水印。'
        '导演有明确的九格机位及空间方位约束时，逐格核对方位顺序和门/桌/座位方位；有任一格无法从图像确认就标unknown，不得仅凭提示词判pass。'
        '若导演约束指定南北两侧隔桌相对的座位，正面格必须可见一把椅子在桌南侧、另一把在桌北侧；桌子东西两侧不得各放一把椅子。北墙门应位于北侧座位后方。可见位置不符时spatial_consistency为fail。'
        '同地点跨光照参考只可改变照明，不得改变结构或材质。'
        '每格核对可见窗外明暗、自然光方向及人工灯；暖色或室内提亮不能证明清晨。'
        '清晨合同但可见窗外仍黑且只有人工灯时lighting为fail；窗外不可见且无明确自然光证据时保持unknown。'
        '逐格核对photographic材质与绘画/浮雕/锐化描边；混用画风、裂纹或床品纹理处理不一致时visual_style_consistency为fail。'
        'panels每格记录实际窗口/光源证据和材质画风，不得依据提示词补写看不见的晨光。模糊或看不清保持unknown。返回JSON'
        '{"checks":{"nine_panel_layout":"pass|fail|unknown","same_location":"pass|fail|unknown",'
        '"spatial_consistency":"pass|fail|unknown","lighting":"pass|fail|unknown","required_props":"pass|fail|unknown",'
        '"no_people_or_overlays":"pass|fail|unknown","visual_style_consistency":"pass|fail|unknown"},"panels":[{"panel":1,"observed":"该格实际角度/布局/光源/窗口/材质画风"}],'
        '"defects":["具体可见问题"],"correction_en":"仅针对已证实失败的英文修正"}。panels恰好1到9，每格写实际观察。')
    checks=result.get("checks") or {}
    if not isinstance(checks,dict) or any(checks.get(k) not in {"pass","fail","unknown"} for k in CHECKS):
        raise ValueError("Invalid scene review judgments")
    panels=result.get("panels")
    if not isinstance(panels,list) or len(panels)!=9 or {p.get("panel") for p in panels if isinstance(p,dict)}!=set(range(1,10)) or any(not p.get("observed") for p in panels):
        checks["nine_panel_layout"]="unknown"
    proof={**result,"checks":checks,"kind":"scene_reference_review","scope":"actual_nine_grid_image",
        "asset_id":record["asset_id"],"image_sha256":actual,"contract_key":key,"contract":contract(location,variant),
        "script_revision":state.get("script_revision"),"comparisons":comparisons}
    archive=director.capabilities.archive_result(sid,"scene-reference-review",json.dumps(proof,ensure_ascii=False))
    passed=all(checks.get(c)=="pass" for c in CHECKS)
    hard=any(checks.get(c)=="fail" for c in CHECKS)
    status="reviewed" if passed else "needs_correction" if hard and record.get("attempt",0)<1 else "needs_evidence"
    return {**record,"status":status,"script_revision":state.get("script_revision"),"image_sha256":actual,
        "evidence_file":archive["path"],"evidence_sha256":archive["sha256"],
        "checks":checks,"defects":proof.get("defects",[]),"correction_en":proof.get("correction_en","")}

async def revise_held_plan(director,root,state,flow):
    """One scoped proposal + actual independent critique, never relabel old unknown."""
    from copy import deepcopy
    sid=root["session_id"];source=context_key(state)
    holds=flow.get("plan_holds") or []
    if not holds:return None
    recovery=flow.get("held_plan_revision") or {}
    if recovery.get("source_key")==source and recovery.get("status") in {"needs_evidence","completed"}:
        return None
    old_sha,old=evidence(flow.get("plan_evidence_file"))
    if old_sha!=flow.get("plan_evidence_sha256") or old.get("candidate")!=flow.get("plan"):
        return None
    def save(patch):
        current=director.capabilities.project_read(sid)
        if (context_key(current["state"])!=source or
            (current["state"].get("scene_reference_workflow") or {}).get("plan_evidence_sha256")!=old_sha):
            return False
        director.capabilities.project_write(sid,current["revision"],patch)
        return True
    held_keys={h["contract_key"] for h in holds}
    actual=[(l,v,k) for l,v,k in entries(flow["plan"]) if k in held_keys]
    if len(actual)!=len(held_keys):return None
    requests=[]
    for loc,var,key in actual:
        group=None;row=None
        for archived in old.get("review",{}).get("group_evidence",[]):
            sha,item=evidence(archived.get("evidence_file"))
            if sha!=archived.get("sha256") or item.get("request",{}).get("location_plan")!=loc:continue
            rows=[r for r in item.get("review",{}).get("variants",[]) if r.get("variant_key")==var["variant_key"]]
            if len(rows)==1:group=item;row=rows[0];break
        if not group or any(row.get("checks",{}).get(k)!="pass" for k in ("location_binding","layout","story_props")) or row["checks"].get("day_night")!="unknown":
            return None  # Other unknowns need their own strategy, not a lighting rewrite.
        requests.append({"contract_key":key,"location":loc,"held_variant":var,
            "original_script_sections":group["request"]["original_script_sections"],
            "actual_bound_shots":group["request"]["actual_bound_shots"],"prior_review":row})
    candidate=None
    if recovery.get("source_key")==source and recovery.get("status")=="proposed":
        sha,draft=evidence(recovery.get("draft_file"))
        if sha==recovery.get("draft_sha256") and draft.get("source_key")==source and draft.get("prior_plan_sha256")==old_sha:
            candidate=draft.get("candidate")
    director.update(root["task_id"],"planning",current_tool="scene_reference:revise_held_lighting",read_only_rounds=0)
    try:
        if candidate is None:
            result=await evidence_json_turn(director,sid,[{"role":"user","content":json.dumps({"held_variants":requests},ensure_ascii=False)}],
                '只为这些日夜未决的室内镜头提出一次局部场景光照修订，不修改剧本、镜头、剧情、人物、几何或叙事道具。'
                '旧审核unknown保留，不能改成pass。仅原文没有指定具体时间时，可选中性室内人工光，不断言白天/夜晚，不生成窗外天空、太阳或时间文字。'
                '若原文确实规定时间，返回edits为空并解释，不能改要求。每项使用不同的新variant_key；保持原shot_ids。'
                '返回JSON {"edits":[{"contract_key":"原key","source_quote":"所给原剧本的真实镜头原句",'
                '"variant_key":"新的英文slug","lighting_en":"中性人工光英文描述，不附加具体日夜",'
                '"reason":"说明保留原时间未决与原剧情，为什么方案可以独立复核"}],"reason":"整体说明"}。')
            edits=result.get("edits")
            if not isinstance(edits,list) or {e.get("contract_key") for e in edits}!=held_keys or len(edits)!=len(held_keys):
                raise ValueError("Scoped lighting revision must cover each held variant once; no unrelated changes")
            candidate=deepcopy(flow["plan"])
            for item in edits:
                request=next(r for r in requests if r["contract_key"]==item["contract_key"])
                quote=item.get("source_quote")
                if not isinstance(quote,str) or not quote.strip() or quote not in request["original_script_sections"] or not item.get("reason"):
                    raise ValueError("Lighting revision needs a real source quote and explicit rationale")
                new_key=item.get("variant_key");light=item.get("lighting_en")
                if not isinstance(new_key,str) or not re.fullmatch(r"[a-z0-9_-]{1,64}",new_key) or new_key==request["held_variant"]["variant_key"]:
                    raise ValueError("Use a distinct valid variant key, preserve previous plan evidence")
                if (not isinstance(light,str) or len(light)<20 or not re.search(r"artificial|LED|ceiling|fixture|fluorescent",light,re.I)
                    or re.search(r"daytime|nighttime|morning|dawn|dusk|noon|sunrise|sunset|moonlight|sunlight|daylight",light,re.I)):
                    raise ValueError("Do not invent a time of day; use a concrete artificial interior-light proposal")
                location=next(l for l in candidate["locations"] if l["location_key"]==request["location"]["location_key"])
                variant=next(v for v in location["lighting_variants"] if v["variant_key"]==request["held_variant"]["variant_key"])
                variant.update(variant_key=new_key,lighting_en=light)
            validate_plan(candidate,state)
            draft=director.capabilities.archive_result(sid,"held-scene-lighting-proposal",json.dumps({
                "kind":"held_scene_lighting_proposal","source_key":source,"prior_plan_sha256":old_sha,
                "prior_plan":flow["plan"],"prior_review":old["review"],"prior_holds":holds,
                "proposal":result,"candidate":candidate,"no_media_approval":True},ensure_ascii=False))
            recovery={"source_key":source,"status":"proposed","draft_file":draft["path"],"draft_sha256":draft["sha256"]}
            if not save({"scene_reference_workflow":{"held_plan_revision":recovery}}):return True
        # Reuse only unchanged location proof, independently critique each changed location.
        groups={}
        for loc in candidate["locations"]:
            for archived in old.get("review",{}).get("group_evidence",[]):
                sha,group=evidence(archived.get("evidence_file"))
                if sha==archived.get("sha256") and group.get("source_key")==source and group.get("request",{}).get("location_plan")==loc:
                    groups[loc["location_key"]]={"review":group["review"],"evidence_file":archived["evidence_file"],"evidence_sha256":sha};break
        existing=(director.store.get(root["task_id"]).get("result") or {}).get("scene_plan_critique") or {}
        candidate_key=digest([source,candidate,PLAN_PROTOCOL])
        if existing.get("key")!=candidate_key:
            director.update(root["task_id"],scene_plan_critique={"key":candidate_key,"groups":groups,"completed":len(groups),"total":len(candidate["locations"])})
        critic=await critique_plan(director,root,state,candidate)
        proof={"kind":"scene_plan_review","scope":"per_location_variant","source_key":source,"candidate":candidate,"review":critic,
            "supersedes_proposal_only":recovery,"prior_plan_evidence_file":flow["plan_evidence_file"],"prior_plan_evidence_sha256":old_sha}
        archive=director.capabilities.archive_result(sid,"revised-scene-plan-review",json.dumps(proof,ensure_ascii=False))
        changed={**flow,"plan":candidate,"plan_evidence_file":archive["path"],"plan_evidence_sha256":archive["sha256"]}
        pending=[{"contract_key":k,"location":l["name"],"variant":v["variant_key"],"status":"unknown",
            "reason":"New scoped lighting proposal not independently verified; previous unknown evidence preserved."}
            for l,v,k in entries(candidate) if not plan_binding_reviewed(changed,l,v)]
        if pending:
            recovery={**recovery,"status":"needs_evidence","review_file":archive["path"],"review_sha256":archive["sha256"]}
            save({"scene_reference_workflow":{"held_plan_revision":recovery}})
            return True  # Stop after this one distinct proposal, no repeated same strategy.
        recovery={**recovery,"status":"completed","review_file":archive["path"],"review_sha256":archive["sha256"]}
        changed.update(held_plan_revision=recovery,plan_holds=[],status="preparing",prior_plan_evidence_file=flow["plan_evidence_file"],prior_plan_evidence_sha256=old_sha)
        patch={k:changed[k] for k in ("plan","plan_evidence_file","plan_evidence_sha256","held_plan_revision","plan_holds","status","prior_plan_evidence_file","prior_plan_evidence_sha256")}
        save({"scene_reference_workflow":patch})
        return True
    except (ValueError,KeyError,TypeError,RuntimeError) as exc:
        archive=director.capabilities.archive_result(sid,"held-scene-lighting-revision-error",json.dumps({"source_key":source,"error":str(exc),"candidate":candidate,"prior_plan_evidence_file":flow["plan_evidence_file"]},ensure_ascii=False))
        save({"scene_reference_workflow":{"held_plan_revision":{"source_key":source,"status":"needs_evidence","error":str(exc),"error_file":archive["path"]}}})
        return True

async def advance(director,root_id,catalog):
    """None means ready; True progressed; False means a concrete held checkpoint."""
    root=director.store.get(root_id);sid=root["session_id"]
    state=director.capabilities.project_read(sid)["state"];key=context_key(state)
    if (state.get("scene_retake") or {}).get("mode")=="four_angles":
        return await advance_four_angles(director,root_id,catalog,state)
    flow=state.get("scene_reference_workflow") or {}
    if flow.get("source_key")!=key or not flow.get("plan"):
        if flow.get("source_key")==key and flow.get("status")=="needs_plan_revision" and flow.get("planner_protocol")==PLAN_PROTOCOL and flow.get("variant_admission_version")=="per_variant_v1":
            return hold(director,root_id,"场景方案仍待具体修正："+str(flow.get("errors")))
        return await make_plan(director,root,state,flow)
    plan_sha,plan_proof=evidence(flow.get("plan_evidence_file"))
    if (not plan_sha or plan_sha!=flow.get("plan_evidence_sha256") or plan_proof.get("candidate")!=flow["plan"]
        or plan_proof.get("source_key")!=key):
        return hold(director,root_id,"场景镜头映射与原方案核对证据不一致，须具体修正后重审。")
    try:validate_plan(flow["plan"],state)
    except (ValueError,TypeError,KeyError) as exc:
        return hold(director,root_id,"场景方案结构失效："+str(exc))
    total=len(entries(flow["plan"]))
    completed=sum(bool(reference_for(state,v["shot_ids"][0])) for _,v,_ in entries(flow["plan"]))
    director.update(root_id,scene_reference_total=total,scene_reference_completed=completed)
    held=[]
    for location,variant,ckey in entries(flow["plan"]):
        if not plan_binding_reviewed(flow,location,variant):
            held.append(location["name"]+"/"+variant["variant_key"]+" 场景方案核对仍未知；保留门禁，先处理其他已核实场景。")
            continue
        if reference_for(state,variant["shot_ids"][0]):
            continue
        record=(flow.get("records") or {}).get(ckey) or {}
        if record.get("status") in {"needs_evidence","needs_reconciliation"} and record.get("script_revision")==state.get("script_revision"):
            held.append("场景 "+location["name"]+"/"+variant["variant_key"]+" 审核/回执未决："+str(record.get("defects") or record.get("error")))
            continue
        if record.get("asset_id") and record.get("status") not in {"needs_correction","submitting"}:
            director.update(root_id,"planning",current_tool="scene_reference:"+ckey+":review",read_only_rounds=0)
            try:
                result=await review_reference(director,sid,state,location,variant,ckey,record)
            except (ValueError,RuntimeError) as exc:
                result={**record,"status":"needs_evidence","script_revision":state.get("script_revision"),"error":str(exc)}
                director.capabilities.archive_result(sid,"scene-reference-review-error",json.dumps(result,ensure_ascii=False))
            write(director,sid,key,{"scene_reference_workflow":{"records":{ckey:result}}})
            return True
        attempt=int(record.get("attempt",-1)) if record.get("status")=="submitting" else int(record.get("attempt",-1))+1
        if attempt>1:
            held.append("场景参考一次定向修正仍未通过，保留版本改用具体修复。")
            continue
        if record.get("status")=="needs_correction" and not record.get("correction_en"):
            held.append("场景失败证据尚无可执行定向修正，保留门禁。")
            continue
        refs=[]
        for same,lighting,samekey in entries(flow["plan"]):
            if same["location_key"]==location["location_key"] and samekey!=ckey:
                anchor=reference_for(state,lighting["shot_ids"][0])
                if anchor:refs=[anchor["asset_id"]];break
        if record.get("asset_id"):refs=list(dict.fromkeys([*refs,record["asset_id"]]))
        prompt=("One empty real location reference sheet. SAME physical layout in all nine views. "
            +location["geometry_en"]+" Lighting: "+variant["lighting_en"]
            +" Exactly two chairs stand opposite each other across the central desk on its NORTH and SOUTH ends. The SOUTH chair is Chen Mo's, facing NORTH; the NORTH chair is Lao Chen's, facing SOUTH. Never place chairs side-by-side at the EAST and WEST edges. The north-wall door remains behind Lao Chen's north chair in the frontal south-looking-north view. Keep compass directions fixed in every camera view. "
            +" No actors or readable screen lettering. Preserve fixed doors/windows/furniture/materials. "
            +str(flow.get("scene_retake_constraints") or "")+" "
            +(record.get("correction_en","") if attempt else ""))
        generation_args=record.get("generation_args") if record.get("status")=="submitting" else None
        if not generation_args:generation_args={"prompts":[prompt],"reference_asset_ids":refs,"resolution":"720p"}
        call_id=record.get("call_id") if record.get("status")=="submitting" else "scene-ref-"+digest([root_id,ckey,state.get("script_revision"),attempt])[:24]
        pending={**record,"status":"submitting","attempt":attempt,"generation_args":generation_args,"call_id":call_id,"script_revision":state.get("script_revision")}
        if not write(director,sid,key,{"scene_reference_required":True,"scene_reference_workflow":{"records":{ckey:pending}},
            "execution_attempt":{"id":call_id,"shot_id":None,"reason":"场景前置九宫格，重启复用同一作业回执"}}):
            return True  # Reconcile current version before submitting an obsolete scene.
        director.update(root_id,"planning",current_tool="scene_reference:"+ckey+":generate",read_only_rounds=0)
        result=await director.invoke(root_id,{"id":call_id,"function":{"name":"generate_image_batch",
            "arguments":json.dumps(generation_args,ensure_ascii=False)}},catalog)
        assets=_assets(result)
        if result.get("error") or result.get("accepted") is False or not assets:
            pending.update(status="needs_reconciliation",error=str(result.get("error") or result))
            write(director,sid,key,{"scene_reference_workflow":{"records":{ckey:pending}}})
            return hold(director,root_id,"场景生成尚无真实素材回执；先对账，避免重复生成。")
        candidate={**pending,"asset_id":assets[0]["id"],"status":"pending_review",
            "previous_assets":[*record.get("previous_assets",[]),*([record["asset_id"]] if record.get("asset_id") else [])]}
        if not write(director,sid,key,{"scene_reference_workflow":{"records":{ckey:candidate}}}):
            director.capabilities.archive_result(sid,"unselected-scene-candidate",json.dumps(candidate,ensure_ascii=False))
        return True
    if held:
        revised=await revise_held_plan(director,root,state,flow)
        if revised is not None:return revised
        from .scene_recovery import recover
        recovered=await recover(director,root,state,flow,catalog)
        if recovered is not None:return recovered
        from .scene_recovery import recover_literal
        recovered=await recover_literal(director,root,state,flow,catalog)
        if recovered is not None:return recovered
        return hold(director,root_id,"; ".join(held))
    if flow.get("status")!="ready":
        write(director,sid,key,{"scene_reference_workflow":{"status":"ready"},"next_action":"场景参考真实审核已齐，新视频携带对应地点/日夜参考；现有片段须核对场景一致性。"})
        director.update(root_id,"planning",current_tool="scene_reference:ready",read_only_rounds=0)
        return True
    return None

