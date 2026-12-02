"""One evidence-backed scene recovery strategy after ordinary correction is exhausted."""
from __future__ import annotations
import base64, hashlib, json
from .scene_reference import context_key,contract,digest,evidence,entries,reference_for,write,plan_binding_reviewed
from .media_review import evidence_json_turn
from .service import _assets

PLAN_CHECKS=("source_appropriate","targeted_lighting_style","fixed_geometry","original_contract")

async def recover_literal(director,root,state,flow,catalog):
    spec=catalog.get("generate_image_batch")
    schema=getattr(spec,"input_schema",{})
    if "literal" not in schema.get("properties",{}).get("prompt_mode",{}).get("enum",[]):return None
    return await recover(director,root,state,flow,catalog,prompt_mode="literal")

async def recover(director,root,state,flow,catalog,*,prompt_mode="enhance"):
    namespace="scene_literal_recovery" if prompt_mode=="literal" else "scene_recovery"
    sid=root["session_id"];source=context_key(state)
    if flow.get("source_key")!=source:return None
    for loc,var,key in entries(flow["plan"]):
        if not plan_binding_reviewed(flow,loc,var):continue
        record=(flow.get("records") or {}).get(key) or {}
        if record.get("status")!="needs_evidence" or not record.get("asset_id") or int(record.get("attempt",0))<1:
            continue
        if prompt_mode=="literal" and (flow.get("scene_recovery") or {}).get(key,{}).get("status")!="candidate_created":
            continue  # Only a genuinely exhausted enhanced-path candidate earns this adapter-fixed trial.
        old=(flow.get(namespace) or {}).get(key) or {}
        # A source lifetime gets one distinct recovery. Approval or failure never resets its budget.
        if old.get("source_key")==source and old.get("status") in {"needs_evidence","needs_reconciliation","candidate_created","unselected"}:
            continue
        marker=record.get("review_objection") or {}
        negative_sha,negative=evidence(marker.get("evidence_file"))
        if (not negative_sha or negative_sha!=marker.get("evidence_sha256")
            or negative.get("kind")!="scene_reference_objection" or negative.get("asset_id")!=record["asset_id"]
            or negative.get("image_sha256")!=record.get("image_sha256")
            or negative.get("script_revision")!=state.get("script_revision") or negative.get("contract_key")!=key
            or not any(negative.get("checks",{}).get(k)=="fail" for k in (("lighting","visual_style_consistency","photographic_finish") if prompt_mode=="literal" else ("lighting","visual_style_consistency")))):
            continue
        candidates=list(dict.fromkeys(a for a in record.get("previous_assets",[]) if isinstance(a,str) and a!=record["asset_id"]))[-2:]
        if not candidates:continue
        signature=digest([source,key,record["asset_id"],record["image_sha256"],negative_sha]+(["literal-qwen-binding-v1"] if prompt_mode=="literal" else []))
        if old.get("source_key")==source and old.get("signature")!=signature:
            continue  # Changed evidence does not reset this source lifetime budget.
        recovery=old if old.get("signature")==signature else {}
        def save(patch):
            current=director.capabilities.project_read(sid);latest=current["state"]
            chosen=((latest.get("scene_reference_workflow") or {}).get("records") or {}).get(key) or {}
            latest_flow=latest.get("scene_reference_workflow") or {}
            same_contract=any(k==key and contract(l,v)==contract(loc,var) and plan_binding_reviewed(latest_flow,l,v) for l,v,k in entries(latest_flow.get("plan") or {}))
            if (context_key(latest)!=source or not same_contract or chosen.get("asset_id")!=record["asset_id"]
                or chosen.get("image_sha256")!=record.get("image_sha256")
                or chosen.get("review_objection",{}).get("evidence_sha256")!=negative_sha):
                return False
            director.capabilities.project_write(sid,current["revision"],patch);return True
        def store_recovery(value):
            return save({"scene_reference_workflow":{namespace:{key:value}}})
        plan=None
        try:
            current_bytes,mime=await director.workbench.image(record["asset_id"])
            if hashlib.sha256(current_bytes).hexdigest()!=record["image_sha256"]:
                raise ValueError("Held image content changed; reconcile it rather than execute stale repair")
            source_images={};content=[{"type":"text","text":json.dumps({"original_contract":contract(loc,var),
                "actual_negative_evidence":negative,"failed_args":record.get("generation_args"),
                "allowed_source_asset_ids":candidates,"strategy":"relight_photographic_master","ordinary_attempts_spent":record["attempt"],"execution_adapter_mode":prompt_mode,"execution_adapter_difference":"literal binds exact instructions directly to Qwen encoder, excluding LTX2 rewriting" if prompt_mode=="literal" else "legacy enhanced prompt route"},ensure_ascii=False)},
                {"type":"text","text":"Rejected current image, for defect diagnosis only. Do not use as repair input."},
                {"type":"image_url","image_url":{"url":f"data:{mime};base64,{base64.b64encode(current_bytes).decode()}"}}]
            for aid in candidates:
                data,typ=await director.workbench.image(aid);source_images[aid]=hashlib.sha256(data).hexdigest()
                content.extend([{"type":"text","text":"Preserved potential photographic master: "+aid},
                    {"type":"image_url","image_url":{"url":f"data:{typ};base64,{base64.b64encode(data).decode()}"}}])
            plan=None;plan_archive=None
            if recovery.get("status") in {"proposed","approved","submitting"}:
                sha,proof=evidence(recovery.get("proposal_file"))
                if (sha!=recovery.get("proposal_sha256") or proof.get("signature")!=signature or proof.get("source_images")!=source_images):
                    raise ValueError("Frozen repair proposal or its actual source image changed")
                plan=proof["plan"];plan_archive={"path":recovery["proposal_file"],"sha256":sha}
            else:
                director.update(root["task_id"],"planning",current_tool="scene_reference:"+key+":repair_plan",read_only_rounds=0)
                plan=await evidence_json_turn(director,sid,[{"role":"user","content":content}],
                    '你是场景局部修复规划师，实际查看候选图及具体反证。常规定向修正已失败，只允许一次不同策略。'
                    '策略固定relight_photographic_master：仅从给出的保留版本选一张材质写实且几何符合原合同的九宫格，固定该图各格的相机/布局/门窗/物件/材质，'
                    '只做必要的真实光照/一致写实材质修正。不得以被拒当前图或其他夜景图作混合参考，不改原剧本日夜要求或空间。'
                    '清晨需要真实可见的窗外晨光和室内自然照明，不能只提亮曝光；关闭不合时的灯，九格保持统一摄影材质，不能浮雕/绘画化。'+
                    ('本次执行层已新增literal入口，精确指令直接传Qwen图像编码器，跳过LTX2改写；这是一次有限的适配器修正验证，不能重复旧回执或当作验收。' if prompt_mode=='literal' else '')+
                    '不能确认源图适用时不要执行。返回JSON {"execute":true|false,"strategy":"relight_photographic_master",'
                    '"source_asset_id":"给定一个保留ID","edit_prompt_en":"保持九格布局，仅修正具体光源和写实材质的英文指令",'
                    '"observed_source":"实际源图观察","diagnosis":"旧失败原因和此次不同点"}。该计划不是图像或视频验收。')
                if (plan.get("execute") is not True or plan.get("strategy")!="relight_photographic_master"
                    or plan.get("source_asset_id") not in source_images or len(str(plan.get("edit_prompt_en","")))<40
                    or not plan.get("observed_source") or not plan.get("diagnosis")):
                    raise ValueError("No executable, actual-source-grounded distinct repair plan")
                plan_archive=director.capabilities.archive_result(sid,"scene-recovery-proposal",json.dumps({
                    "kind":"scene_recovery_proposal","signature":signature,"source_key":source,"contract_key":key,
                    "negative_evidence_file":marker["evidence_file"],"negative_evidence_sha256":negative_sha,
                    "source_images":source_images,"plan":plan,"contract":contract(loc,var),"no_media_approval":True},ensure_ascii=False))
                recovery={"source_key":source,"signature":signature,"status":"proposed","strategy":"relight_photographic_master",
                    "proposal_file":plan_archive["path"],"proposal_sha256":plan_archive["sha256"],"failed_asset_id":record["asset_id"],"source_images":source_images,"prompt_mode":prompt_mode}
                if not store_recovery(recovery):return True
            if recovery.get("status")=="proposed":
                director.update(root["task_id"],"planning",current_tool="scene_reference:"+key+":repair_critique",read_only_rounds=0)
                request=[*content,{"type":"text","text":"Proposed plan only, not a rendered repair: "+json.dumps(plan,ensure_ascii=False)}]
                critic=await evidence_json_turn(director,sid,[{"role":"user","content":request}],
                    '独立审核场景修复方案，实际检查源图和被拒图。原合同/原时间不能改变，只能修光照和一致摄影材质，固定九格几何/相机。'
                    '确认仅使用给出的适合写实保留源图，与失败的混合参考策略有具体不同，针对真实反证。不能确认保持unknown。'
                    '返回JSON {"accepted":true|false,"checks":{"source_appropriate":"pass|fail|unknown",'
                    '"targeted_lighting_style":"pass|fail|unknown","fixed_geometry":"pass|fail|unknown","original_contract":"pass|fail|unknown"},'
                    '"observations":["实际图和指令的依据"]}。这是方案审核，不是修后素材通过。')
                a=director.capabilities.archive_result(sid,"scene-recovery-plan-review",json.dumps({"kind":"scene_recovery_plan_review",
                    "signature":signature,"proposal_sha256":plan_archive["sha256"],"review":critic,"no_media_approval":True},ensure_ascii=False))
                recovery.update(review_file=a["path"],review_sha256=a["sha256"])
                if critic.get("accepted") is not True or not critic.get("observations") or any(critic.get("checks",{}).get(k)!="pass" for k in PLAN_CHECKS):
                    recovery.update(status="needs_evidence",reason="Distinct scene recovery proposal not independently verified")
                    store_recovery(recovery);return True
                recovery["status"]="approved"
                if not store_recovery(recovery):return True
            sha,proof=evidence(recovery.get("review_file"))
            if (sha!=recovery.get("review_sha256") or proof.get("signature")!=signature
                or proof.get("proposal_sha256")!=plan_archive["sha256"] or proof.get("review",{}).get("accepted") is not True
                or any(proof.get("review",{}).get("checks",{}).get(k)!="pass" for k in PLAN_CHECKS)):
                raise ValueError("Repair plan critique is stale or incomplete")
            # Pin exact arguments/call before mutation, use existing tool ledger for recovery.
            args=recovery.get("generation_args") or {"prompts":["Edit the supplied photographic nine-grid master. Preserve all nine camera views, fixed geometry, doors, windows, furniture and photographic materials. "
                +loc["geometry_en"]+" Required unchanged lighting contract: "+var["lighting_en"]+" "+plan["edit_prompt_en"]
                +" No people, captions, watermark or extra overlays. Keep all nine panels full."],
                "reference_asset_ids":[plan["source_asset_id"]],"resolution":"720p",**({"prompt_mode":"literal"} if prompt_mode=="literal" else {})}
            call_id=recovery.get("call_id") or ("scene-literal-recovery-" if prompt_mode=="literal" else "scene-recovery-")+signature[:24]
            recovery.update(status="submitting",generation_args=args,call_id=call_id)
            if not save({"scene_reference_workflow":{namespace:{key:recovery}},
                "execution_attempt":{"id":call_id,"shot_id":None,"reason":"Once verified photographic-master relighting; reuse frozen actual receipt"}}):return True
            director.update(root["task_id"],"planning",current_tool="scene_reference:"+key+":repair_generate",read_only_rounds=0)
            result=await director.invoke(root["task_id"],{"id":call_id,"function":{"name":"generate_image_batch","arguments":json.dumps(args,ensure_ascii=False,sort_keys=prompt_mode=="literal")}},catalog)
            assets=_assets(result)
            if result.get("error") or result.get("accepted") is False or not assets:
                recovery.update(status="needs_reconciliation",error=str(result.get("error") or result));store_recovery(recovery);return True
            if assets[0]["id"] in {record["asset_id"],*candidates}:
                raise ValueError("Recovery did not return a distinct candidate; preserve actual contradiction")
            recovery.update(status="candidate_created",candidate_asset_id=assets[0]["id"])
            candidate={"asset_id":assets[0]["id"],"status":"pending_review","previous_assets":[*record.get("previous_assets",[]),record["asset_id"]],
                "generation_args":args,"call_id":call_id,"scene_recovery_signature":signature,"script_revision":state.get("script_revision")}
            # Never mutate an old ID or erase its actual contradiction. New ID earns a real rereview.
            if not save({"scene_reference_workflow":{namespace:{key:recovery},"records":{key:candidate}}}):
                director.capabilities.archive_result(sid,"unselected-scene-recovery",json.dumps({"recovery":recovery,"candidate":candidate},ensure_ascii=False))
            return True
        except (ValueError,KeyError,TypeError,RuntimeError,OSError) as exc:
            a=director.capabilities.archive_result(sid,"scene-recovery-error",json.dumps({"source_key":source,"contract_key":key,"signature":signature,"error":str(exc),"prompt_mode":prompt_mode,"model_plan":plan},ensure_ascii=False))
            store_recovery({**recovery,"source_key":source,"signature":signature,"status":"needs_evidence","error":str(exc),"error_file":a["path"]})
            return True
    return None

