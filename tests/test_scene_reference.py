import asyncio, hashlib, json
from pathlib import Path
from copy import deepcopy
import pytest
import director_v2.scene_reference as scene
from director_v2.production_sequence import phase_error, review_approved
from test_production_sequence import setup, WB

IMAGE=b"actual-image-bytes"

def plan_for(state):
    return {"locations":[{"location_key":"office","name":"办公室","geometry_en":"One fixed office, door left, window right, desk and monitor at the same place.",
        "lighting_variants":[{"variant_key":"night","lighting_en":"Night, dark windows, warm desk lamp.","shot_ids":[s["shot_id"] for s in state["shots"]]}]}]}

def verified_fixture(d):
    state=d.capabilities.project_read("s")["state"]
    plan=plan_for(state); location,variant,key=scene.entries(plan)[0]
    proof={"kind":"scene_reference_review","scope":"actual_nine_grid_image","asset_id":"a1234567",
        "script_revision":state.get("script_revision"),"contract_key":key,"contract":scene.contract(location,variant),
        "image_sha256":hashlib.sha256(IMAGE).hexdigest(),"checks":{k:"pass" for k in scene.CHECKS},
        "panels":[{"panel":i,"observed":"visible same-location panel"} for i in range(1,10)]}
    archive=d.capabilities.archive_result("s","unit-scene-proof",json.dumps(proof))
    record={**{k:proof[k] for k in ("asset_id","script_revision","image_sha256")},"status":"reviewed","attempt":0,
        "evidence_file":archive["path"],"evidence_sha256":archive["sha256"]}
    plan_proof={"kind":"scene_plan_review","source_key":scene.context_key(state),"candidate":plan,"review":{
        "accepted":True,"checks":{k:"pass" for k in ("location_binding","day_night","layout","story_props")},"observations":["Explicit mocked location/night mapping"]}}
    plan_archive=d.capabilities.archive_result("s","unit-scene-plan-proof",json.dumps(plan_proof))
    flow={"source_key":scene.context_key(state),"plan":plan,"status":"ready","records":{key:record},
        "plan_evidence_file":plan_archive["path"],"plan_evidence_sha256":plan_archive["sha256"]}
    p=d.capabilities.project_read("s")
    d.capabilities.project_write("s",p["revision"],{"scene_reference_required":True,"scene_reference_workflow":flow,
        "execution_attempt":{"id":"fixture-shot","shot_id":state["shots"][0]["shot_id"]}})
    async def image(asset_id):
        assert asset_id in {"a1234567","b1234567","c1234567"}
        return IMAGE,"image/png"
    d.workbench.image=image
    original_call=d.workbench.call
    async def call(name,args):
        if name=="list_assets":return {"assets":[{"id":args["query"],"kind":"image","role":"approved","category":"scene"}]}
        return await original_call(name,args)
    d.workbench.call=call
    original_image=d.workbench.image
    async def image(asset_id):
        if asset_id in {"cast1","cast-ref"}:return b"approved-character-reference","image/png"
        return await original_image(asset_id)
    d.workbench.image=image
    original_list=d.workbench.call
    async def list_call(name,args):
        if name=="list_assets" and args.get("query") in {"cast1","cast-ref"}:
            return {"assets":[{"id":args["query"],"kind":"image","role":"approved","category":"character"}]}
        return await original_list(name,args)
    d.workbench.call=list_call
    state=d.capabilities.project_read("s")["state"]
    cast=[]
    for row in state.get("cast",[]):
        if row.get("asset_id") in {"cast1","cast-ref"}:
            cast.append({**row,"character_package_id":row.get("character_package_id") or "fixture-approved-package",
                         "character_review_status":"pass"})
        else:cast.append(row)
    p=d.capabilities.project_read("s");d.capabilities.project_write("s",p["revision"],{"cast":cast})
    return flow

def write_flow(d,flow):
    p=d.capabilities.project_read("s")
    d.capabilities.project_write("s",p["revision"],{"scene_reference_workflow":None})
    p=d.capabilities.project_read("s")
    d.capabilities.project_write("s",p["revision"],{"scene_reference_workflow":flow})

def test_scene_plan_requires_every_shot_exactly_once(tmp_path):
    d,_,_,_=setup(tmp_path);state=d.capabilities.project_read("s")["state"]
    good=plan_for(state);scene.validate_plan(good,state)
    invalid=deepcopy(good);invalid["locations"][0]["lighting_variants"][0]["shot_ids"]+=["s0"]
    with pytest.raises(ValueError,match="exactly once"):scene.validate_plan(invalid,state)
    invalid=deepcopy(good);invalid["locations"][0]["lighting_variants"][0]["shot_ids"]=["s0","invented"]
    with pytest.raises(ValueError,match="exactly once"):scene.validate_plan(invalid,state)

def test_failed_unknown_or_tampered_scene_proof_never_admits(tmp_path):
    d,_,_,_=setup(tmp_path);state=d.capabilities.project_read("s")["state"]
    assert scene.reference_for(state,"s0")
    for change in ("sha","status","revision","asset","panels","unknown"):
        bad=deepcopy(state);flow=bad["scene_reference_workflow"];key=scene.entries(flow["plan"])[0][2];record=flow["records"][key]
        if change=="sha":record["evidence_sha256"]="bad"
        elif change=="status":record["status"]="candidate"
        elif change=="revision":record["script_revision"]="old"
        else:
            _,proof=scene.evidence(record["evidence_file"])
            if change=="asset":proof["asset_id"]="different"
            if change=="panels":proof["panels"]=proof["panels"][:8]
            if change=="unknown":proof["checks"]["lighting"]="unknown"
            archive=d.capabilities.archive_result("s","changed-proof",json.dumps(proof));record.update(evidence_file=archive["path"],evidence_sha256=archive["sha256"])
        assert scene.reference_for(bad,"s0") is None

def test_script_scene_or_prompt_change_invalidates_reference_but_not_takes(tmp_path):
    d,_,_,_=setup(tmp_path);state=d.capabilities.project_read("s")["state"]
    for field in ("script_revision","prompt_en","scene_en"):
        bad=deepcopy(state)
        if field=="script_revision":bad[field]="v2"
        else:bad["shots"][0][field]="Different real location at dawn."
        assert scene.reference_for(bad,"s0") is None
    assert scene.reference_for({**state,"total_duration_s":42},"s0")

def test_new_video_missing_reference_is_rejected_before_external_call(tmp_path):
    d,_,wb,tid=setup(tmp_path);write_flow(d,{})
    call={"id":"direct","function":{"name":"submit_video","arguments":json.dumps({"prompt":"a real action","shots":[{"duration":5}],"duration":5,"character_asset_ids":["cast1"]})}}
    result=asyncio.run(d.invoke(tid,call,asyncio.run(wb.tools())))
    assert result["accepted"] is False and "场景" in result["error"]
    assert not wb.calls

def test_reference_content_changed_blocks_new_video(tmp_path):
    d,_,_,_=setup(tmp_path);state=d.capabilities.project_read("s")["state"]
    async def changed(asset_id):return b"changed bytes","image/png"
    d.workbench.image=changed
    with pytest.raises(ValueError,match="内容已改变"):asyncio.run(scene.video_arguments(d,state,{},sid="s"))

def test_wrong_day_night_reference_rejected_correct_injected(tmp_path):
    d,_,_,_=setup(tmp_path);state=d.capabilities.project_read("s")["state"]
    with pytest.raises(ValueError,match="不一致"):asyncio.run(scene.video_arguments(d,state,{"scene_asset_id":"b1234567"},sid="s"))
    assert asyncio.run(scene.video_arguments(d,state,{"prompt":"preserve"},sid="s"))=={"prompt":"preserve","scene_asset_id":"a1234567"}

def model_result(**checks):
    return {"checks":{k:checks.get(k,"pass") for k in scene.CHECKS},"panels":[{"panel":i,"observed":"Actual wall and desk visible."} for i in range(1,10)],"correction_en":"Fix the missing bottom right panel.","defects":["specific visible defect"] if "fail" in checks.values() else []}

def prepare_pending(d,attempt=0):
    state=d.capabilities.project_read("s")["state"];flow=deepcopy(state["scene_reference_workflow"])
    key=scene.entries(flow["plan"])[0][2];flow["status"]="preparing";flow["records"][key].update(status="pending_review",attempt=attempt)
    write_flow(d,flow);return key

def test_actual_image_supplied_and_unknown_review_never_passes(tmp_path,monkeypatch):
    d,store,_,tid=setup(tmp_path);key=prepare_pending(d)
    requests=[]
    async def model(director,sid,messages,context,**kwargs):
        requests.append(messages)
        return model_result(lighting="unknown")
    monkeypatch.setattr(scene,"evidence_json_turn",model)
    assert asyncio.run(scene.advance(d,tid,{}))
    record=d.capabilities.project_read("s")["state"]["scene_reference_workflow"]["records"][key]
    assert record["status"]=="needs_evidence"
    assert requests[0][0]["content"][1]["type"]=="image_url"
    assert not asyncio.run(scene.advance(d,tid,{}))
    assert store.get(tid)["phase"]=="awaiting_system_evidence"
    assert scene.reference_for(d.capabilities.project_read("s")["state"],"s0") is None

def test_nine_observed_panels_required_even_model_claims_pass(tmp_path,monkeypatch):
    d,_,_,tid=setup(tmp_path);key=prepare_pending(d)
    async def model(*args,**kwargs):
        result=model_result();result["panels"]=result["panels"][:8];return result
    monkeypatch.setattr(scene,"evidence_json_turn",model)
    asyncio.run(scene.advance(d,tid,{}))
    r=d.capabilities.project_read("s")["state"]["scene_reference_workflow"]["records"][key]
    assert r["checks"]["nine_panel_layout"]=="unknown" and r["status"]=="needs_evidence"

def test_submitting_checkpoint_reuses_frozen_arguments_and_same_attempt(tmp_path):
    d,_,_,tid=setup(tmp_path);state=d.capabilities.project_read("s")["state"];flow=deepcopy(state["scene_reference_workflow"])
    key=scene.entries(flow["plan"])[0][2]
    frozen={"prompts":["Frozen geometry and lighting."],"reference_asset_ids":[],"resolution":"720p"}
    flow["status"]="preparing";flow["records"][key].update(status="submitting",attempt=1,call_id="old-job",generation_args=frozen)
    write_flow(d,flow);calls=[]
    async def invoke(root,call,catalog):
        calls.append(call);return {"assets":[{"id":"b1234567","kind":"image"}]}
    d.invoke=invoke
    assert asyncio.run(scene.advance(d,tid,{}))
    r=d.capabilities.project_read("s")["state"]["scene_reference_workflow"]["records"][key]
    assert calls[0]["id"]=="old-job" and json.loads(calls[0]["function"]["arguments"])==frozen
    assert r["attempt"]==1 and r["asset_id"]=="b1234567"
    assert "a1234567" in r["previous_assets"]

def test_one_targeted_scene_correction_then_hold_no_third_generation(tmp_path,monkeypatch):
    d,store,_,tid=setup(tmp_path);key=prepare_pending(d)
    async def model(*args,**kwargs):return model_result(nine_panel_layout="fail")
    monkeypatch.setattr(scene,"evidence_json_turn",model)
    asyncio.run(scene.advance(d,tid,{}));calls=[]
    async def invoke(root,call,catalog):
        calls.append(call);return {"assets":[{"id":"b1234567","kind":"image"}]}
    d.invoke=invoke
    asyncio.run(scene.advance(d,tid,{}));asyncio.run(scene.advance(d,tid,{}))
    assert not asyncio.run(scene.advance(d,tid,{}))
    assert len(calls)==1 and store.get(tid)["phase"]=="awaiting_system_evidence"
    r=d.capabilities.project_read("s")["state"]["scene_reference_workflow"]["records"][key]
    assert r["attempt"]==1 and r["status"]=="needs_evidence"
    assert r["previous_assets"]==["a1234567"]

def test_scene_plan_critic_unknown_cannot_trigger_generation_or_loop(tmp_path,monkeypatch):
    d,store,wb,tid=setup(tmp_path);write_flow(d,{})
    calls=[]
    async def model(director,sid,messages,context,**kwargs):
        calls.append(messages)
        if "独立核对" in context:return {"variants":[{"variant_key":"night","checks":{"location_binding":"pass","day_night":"unknown","layout":"pass","story_props":"pass"},"observed":"Time remains unknown."}],"violations":[]}
        return plan_for(d.capabilities.project_read(sid)["state"])
    monkeypatch.setattr(scene,"evidence_json_turn",model)
    assert not asyncio.run(scene.advance(d,tid,{}))
    assert len(calls)==3 and not wb.calls
    assert not asyncio.run(scene.advance(d,tid,{}))
    assert len(calls)==3 and store.get(tid)["phase"]=="awaiting_system_evidence"

def test_concurrent_script_change_archives_scene_result_without_selecting(tmp_path):
    d,_,_,tid=setup(tmp_path);state=d.capabilities.project_read("s")["state"];flow=deepcopy(state["scene_reference_workflow"])
    key=scene.entries(flow["plan"])[0][2];flow["status"]="preparing";flow["records"][key]={"status":"submitting","attempt":0,"call_id":"old-call","generation_args":{"prompts":["old scene"]}}
    write_flow(d,flow)
    async def invoke(root,call,catalog):
        p=d.capabilities.project_read("s");d.capabilities.project_write("s",p["revision"],{"script_revision":"v2"})
        return {"assets":[{"id":"b1234567","kind":"image"}]}
    d.invoke=invoke;asyncio.run(scene.advance(d,tid,{}))
    state=d.capabilities.project_read("s")["state"]
    assert state["script_revision"]=="v2"
    assert state["scene_reference_workflow"]["records"][key].get("asset_id") is None


def rebind_fixture_plan(d,flow,plan):
    flow["plan"]=plan;flow["status"]="preparing"
    proof={"kind":"scene_plan_review","source_key":flow["source_key"],"candidate":plan,"review":{"accepted":True,
        "checks":{k:"pass" for k in ("location_binding","day_night","layout","story_props")},"observations":["Explicit mocked mapping"]}}
    archive=d.capabilities.archive_result("s","updated-unit-plan",json.dumps(proof))
    flow.update(plan_evidence_file=archive["path"],plan_evidence_sha256=archive["sha256"])
    write_flow(d,flow)

def test_scene_mapping_cannot_change_without_matching_critique(tmp_path):
    d,store,_,tid=setup(tmp_path);state=d.capabilities.project_read("s")["state"]
    flow=deepcopy(state["scene_reference_workflow"])
    flow["plan"]["locations"][0]["lighting_variants"][0]["shot_ids"]=list(reversed(flow["plan"]["locations"][0]["lighting_variants"][0]["shot_ids"]))
    write_flow(d,flow)
    assert not scene.reference_for(d.capabilities.project_read("s")["state"],"s0")
    assert not asyncio.run(scene.advance(d,tid,{}))
    assert store.get(tid)["phase"]=="awaiting_system_evidence"

def test_unknown_scene_does_not_prevent_other_location_references(tmp_path):
    d,_,_,tid=setup(tmp_path);state=d.capabilities.project_read("s")["state"];flow=deepcopy(state["scene_reference_workflow"])
    plan=deepcopy(flow["plan"]);first=plan["locations"][0]["lighting_variants"][0]
    first["shot_ids"]=["s0"];plan["locations"].append({"location_key":"bedroom","name":"卧室","geometry_en":"Bedroom with fixed bed, wardrobe and curtains on the right.",
        "lighting_variants":[{"variant_key":"morning","lighting_en":"Morning sunlight through bedroom window.","shot_ids":["s1","s2"]}]})
    key=scene.entries(flow["plan"])[0][2];flow["records"][key]["status"]="needs_evidence"
    rebind_fixture_plan(d,flow,plan)
    calls=[]
    async def invoke(root,call,catalog):
        calls.append(json.loads(call["function"]["arguments"]));return {"assets":[{"id":"b1234567","kind":"image"}]}
    d.invoke=invoke
    assert asyncio.run(scene.advance(d,tid,{}))
    assert len(calls)==1 and "Bedroom" in calls[0]["prompts"][0]
    assert calls[0]["reference_asset_ids"]==[]  # unrelated place cannot anchor the room

def test_same_location_lighting_variant_uses_actual_reviewed_anchor(tmp_path,monkeypatch):
    d,_,_,tid=setup(tmp_path);state=d.capabilities.project_read("s")["state"];flow=deepcopy(state["scene_reference_workflow"])
    plan=deepcopy(flow["plan"]);plan["locations"][0]["lighting_variants"][0]["shot_ids"]=["s0"]
    plan["locations"][0]["lighting_variants"].append({"variant_key":"day","lighting_en":"Daylight through the same office windows.","shot_ids":["s1","s2"]})
    rebind_fixture_plan(d,flow,plan)
    calls=[]
    async def invoke(root,call,catalog):
        calls.append(json.loads(call["function"]["arguments"]));return {"assets":[{"id":"b1234567","kind":"image"}]}
    d.invoke=invoke
    assert asyncio.run(scene.advance(d,tid,{}))
    assert calls[0]["reference_asset_ids"]==["a1234567"]
    requests=[]
    async def model(director,sid,messages,context,**kwargs):
        requests.append(messages);return model_result()
    monkeypatch.setattr(scene,"evidence_json_turn",model)
    asyncio.run(scene.advance(d,tid,{}))
    assert len([c for c in requests[0][0]["content"] if c["type"]=="image_url"])==2
    assert scene.reference_for(d.capabilities.project_read("s")["state"],"s1")

def test_existing_recorded_video_can_recover_without_new_scene_or_new_generation(tmp_path):
    d,store,wb,tid=setup(tmp_path);write_flow(d,{})
    args={"prompt":"Original submitted prompt.","shots":[{"duration":5}],"duration":5,"character_asset_ids":["cast1"]}
    child=store.create("s","video",store.get(tid)["instruction"],f"project:{tid}:native:legacy-call")
    store.transition(child["task_id"],"created","complete",tool_name="submit_video",tool_args=args,job_id="recorded-real-job",
        result={"assets":[{"id":"original-video","kind":"video"}]})
    call={"id":"legacy-call","function":{"name":"submit_video","arguments":json.dumps(args)}}
    result=asyncio.run(d.invoke(tid,call,asyncio.run(wb.tools())))
    assert result["assets"][0]["id"]=="original-video" and not wb.calls
    assert store.get(child["task_id"])["tool_args"]==args


def test_scoped_critic_requires_actual_source_quote_for_failures(tmp_path,monkeypatch):
    d,store,_,tid=setup(tmp_path);state=d.capabilities.project_read("s")["state"]
    calls=[]
    async def model(director,sid,messages,context,**kwargs):
        calls.append(messages)
        return {"variants":[{"variant_key":"night","checks":{"location_binding":"pass","day_night":"fail","layout":"pass","story_props":"pass"},"observed":"A claimed conflict."}],
            "violations":[{"variant_key":"night","source_quote":"INVENTED SCRIPT LINE","proposed":"night","reason":"claimed day"}]}
    monkeypatch.setattr(scene,"evidence_json_turn",model)
    with pytest.raises(ValueError,match="bounded attempts"):
        asyncio.run(scene.critique_plan(d,store.get(tid),state,plan_for(state)))
    assert len(calls)==2

def test_scoped_critic_resumes_completed_groups_without_model_replay(tmp_path,monkeypatch):
    d,store,_,tid=setup(tmp_path);state=d.capabilities.project_read("s")["state"];candidate=plan_for(state);calls=[]
    async def model(director,sid,messages,context,**kwargs):
        request=json.loads(messages[0]["content"]);calls.append(request)
        assert len(request["actual_bound_shots"])==3
        return {"variants":[{"variant_key":"night","checks":{k:"pass" for k in ("location_binding","day_night","layout","story_props")},"observed":"Actual provided location and time preserved."}],"violations":[]}
    monkeypatch.setattr(scene,"evidence_json_turn",model)
    first=asyncio.run(scene.critique_plan(d,store.get(tid),state,candidate))
    again=asyncio.run(scene.critique_plan(d,store.get(tid),state,candidate))
    assert first["accepted"] is True and first==again and len(calls)==1



def test_partial_plan_keeps_unknown_variant_held_and_generates_verified_variant(tmp_path,monkeypatch):
    d,store,_,tid=setup(tmp_path);write_flow(d,{})
    state=d.capabilities.project_read("s")["state"];candidate=plan_for(state)
    candidate["locations"][0]["lighting_variants"][0]["shot_ids"]=["s0"]
    candidate["locations"].append({"location_key":"subway","name":"地铁","geometry_en":"Fixed subway seats and handrails, no exterior shown.",
        "lighting_variants":[{"variant_key":"interior","lighting_en":"Neutral artificial interior lighting.","shot_ids":["s1","s2"]}]})
    async def model(director,sid,messages,context,**kwargs):
        if isinstance(messages[0]["content"],list):return model_result()
        request=json.loads(messages[0]["content"])
        if "location_plan" not in request:return candidate
        loc=request["location_plan"];status="unknown" if loc["location_key"]=="subway" else "pass"
        return {"variants":[{"variant_key":v["variant_key"],"checks":{"location_binding":"pass","day_night":status,"layout":"pass","story_props":"pass"},"observed":"Scoped source reviewed; preserve unresolved time."} for v in loc["lighting_variants"]],"violations":[]}
    monkeypatch.setattr(scene,"evidence_json_turn",model)
    assert asyncio.run(scene.advance(d,tid,{}))
    state=d.capabilities.project_read("s")["state"];flow=state["scene_reference_workflow"]
    assert flow["status"]=="preparing_with_plan_holds" and len(flow["plan_holds"])==1
    assert scene.plan_binding_reviewed(flow,*scene.entries(candidate)[0][:2])
    assert not scene.plan_binding_reviewed(flow,*scene.entries(candidate)[1][:2])
    calls=[]
    async def invoke(root,call,catalog):
        calls.append(call);return {"assets":[{"id":"a1234567","kind":"image"}]}
    d.invoke=invoke
    assert asyncio.run(scene.advance(d,tid,{}))  # Only verified location generated.
    assert asyncio.run(scene.advance(d,tid,{}))  # Actual image review.
    assert asyncio.run(scene.advance(d,tid,{}))  # One bounded lighting proposal; invalid mocked response archived.
    assert not asyncio.run(scene.advance(d,tid,{}))
    assert len(calls)==1 and not scene.all_ready(d.capabilities.project_read("s")["state"])
    assert store.get(tid)["phase"]=="awaiting_system_evidence"
    assert scene.reference_for(d.capabilities.project_read("s")["state"],"s1") is None

def test_interrupted_critic_draft_checkpoint_is_resumable_without_replanning(tmp_path,monkeypatch):
    d,store,_,tid=setup(tmp_path);write_flow(d,{})
    candidate=plan_for(d.capabilities.project_read("s")["state"]);requests=[]
    async def model(director,sid,messages,context,**kwargs):
        request=json.loads(messages[0]["content"]);requests.append(request)
        if "location_plan" not in request:return candidate
        return {"variants":[{"variant_key":"night","checks":{k:"pass" for k in ("location_binding","day_night","layout","story_props")},"observed":"Provided source and proposed layout agree."}],"violations":[]}
    monkeypatch.setattr(scene,"evidence_json_turn",model)
    original=scene.critique_plan
    async def interrupted(*args):raise asyncio.CancelledError()
    monkeypatch.setattr(scene,"critique_plan",interrupted)
    with pytest.raises(asyncio.CancelledError):asyncio.run(scene.advance(d,tid,{}))
    flow=d.capabilities.project_read("s")["state"]["scene_reference_workflow"]
    assert flow["status"]=="planning" and flow.get("candidate_evidence_sha256")
    monkeypatch.setattr(scene,"critique_plan",original)
    assert asyncio.run(scene.advance(d,tid,{}))
    assert len([r for r in requests if "location_plan" not in r])==1



def test_same_image_objection_blocks_even_later_model_pass_or_lost_archive(tmp_path):
    d,_,_,_=setup(tmp_path);state=d.capabilities.project_read("s")["state"]
    key=scene.entries(state["scene_reference_workflow"]["plan"])[0][2]
    record=state["scene_reference_workflow"]["records"][key]
    record["review_objection"]={"asset_id":record["asset_id"],"status":"resolved","evidence_file":"lost","evidence_sha256":"wrong"}
    assert record["status"]=="reviewed" and scene.reference_for(state,"s0") is None
    record["review_objection"]["asset_id"]="old-distinct-candidate"
    assert scene.reference_for(state,"s0") is not None


def test_current_image_contradiction_does_not_invoke_model_again(tmp_path,monkeypatch):
    d,_,_,_=setup(tmp_path);state=d.capabilities.project_read("s")["state"]
    loc,var,key=scene.entries(state["scene_reference_workflow"]["plan"])[0]
    record=state["scene_reference_workflow"]["records"][key]
    record["review_objection"]={"asset_id":record["asset_id"],"status":"unresolved"}
    async def forbidden(*a,**kw):raise AssertionError("Cannot override actual contradiction with another model assertion")
    monkeypatch.setattr(scene,"evidence_json_turn",forbidden)
    result=asyncio.run(scene.review_reference(d,"s",state,loc,var,key,record))
    assert result["status"]=="needs_evidence" and result["review_objection"]==record["review_objection"]


def test_legacy_proof_missing_style_requires_actual_rereview(tmp_path):
    d,_,_,_=setup(tmp_path);state=d.capabilities.project_read("s")["state"]
    key=scene.entries(state["scene_reference_workflow"]["plan"])[0][2];record=state["scene_reference_workflow"]["records"][key]
    _,proof=scene.evidence(record["evidence_file"]);proof["checks"].pop("visual_style_consistency")
    archive=d.capabilities.archive_result("s","old-scene-review",json.dumps(proof));record.update(evidence_file=archive["path"],evidence_sha256=archive["sha256"])
    assert scene.reference_for(state,"s0") is None


def test_mixed_visual_style_after_correction_keeps_hold(tmp_path,monkeypatch):
    d,_,_,tid=setup(tmp_path);key=prepare_pending(d,attempt=1)
    contexts=[]
    async def model(director,sid,messages,context,**kwargs):
        contexts.append(context);return model_result(visual_style_consistency="fail")
    monkeypatch.setattr(scene,"evidence_json_turn",model)
    assert asyncio.run(scene.advance(d,tid,{}))
    record=d.capabilities.project_read("s")["state"]["scene_reference_workflow"]["records"][key]
    assert record["status"]=="needs_evidence" and record["checks"]["visual_style_consistency"]=="fail"
    assert "室内提亮不能证明清晨" in contexts[0] and "窗口/光源证据" in contexts[0]


def held_lighting_fixture(d):
    state=d.capabilities.project_read("s")["state"];flow=deepcopy(state["scene_reference_workflow"]);plan=deepcopy(flow["plan"])
    plan["locations"][0]["lighting_variants"][0]["shot_ids"]=["s0"]
    plan["locations"].append({"location_key":"subway","name":"subway","geometry_en":"Enclosed metal subway car, glass doors and fixed handrails.","lighting_variants":[{"variant_key":"old_day","lighting_en":"Daytime interior LED light.","shot_ids":["s1","s2"]}]})
    group_evidence=[]
    for loc in plan["locations"]:
        unknown=loc["location_key"]=="subway"
        proof={"kind":"scene_location_plan_review","source_key":scene.context_key(state),"request":{"location_plan":loc,"original_script_sections":state["script"]["text"],"actual_bound_shots":[x for x in state["shots"] if x["shot_id"] in loc["lighting_variants"][0]["shot_ids"]]},"review":{"variants":[{"variant_key":loc["lighting_variants"][0]["variant_key"],"checks":{k:("unknown" if unknown and k=="day_night" else "pass") for k in ("location_binding","day_night","layout","story_props")},"observed":"Source leaves time unspecified."}],"violations":[]}}
        a=d.capabilities.archive_result("s","held-light-test",json.dumps(proof));group_evidence.append({"evidence_file":a["path"],"sha256":a["sha256"]})
    old={"kind":"scene_plan_review","scope":"per_location_variant","source_key":scene.context_key(state),"candidate":plan,"review":{"accepted":False,"checks":{"day_night":"unknown"},"group_evidence":group_evidence}}
    a=d.capabilities.archive_result("s","held-plan-test",json.dumps(old));key=scene.entries(plan)[1][2]
    flow.update(plan=plan,plan_evidence_file=a["path"],plan_evidence_sha256=a["sha256"],status="preparing_with_plan_holds",plan_holds=[{"contract_key":key,"status":"unknown"}])
    write_flow(d,flow);return d.capabilities.project_read("s")["state"],key,old,a


def lighting_proposal(request,lighting="Steady neutral ceiling LED artificial light; enclosed interior with no visible sky."):
    item=request["held_variants"][0]
    return {"edits":[{"contract_key":item["contract_key"],"source_quote":item["original_script_sections"].splitlines()[0],"variant_key":"neutral_artificial","lighting_en":lighting,"reason":"Preserve unknown source time; propose steady interior LEDs without asserting day or night."}],"reason":"Scoped proposal only, not source time or media approval."}


def test_scoped_lighting_revision_preserves_old_unknown_and_reuses_unchanged_groups(tmp_path,monkeypatch):
    d,store,_,tid=setup(tmp_path);state,key,old,archive=held_lighting_fixture(d);calls=[]
    async def model(director,sid,messages,context,**kwargs):
        request=json.loads(messages[0]["content"]);calls.append(request)
        if "held_variants" in request:return lighting_proposal(request)
        assert request["location_plan"]["location_key"]=="subway"
        return {"variants":[{"variant_key":"neutral_artificial","checks":{k:"pass" for k in ("location_binding","day_night","layout","story_props")},"observed":"New proposal only specifies artificial interior light, compatible with source; it does not determine original story time."}],"violations":[]}
    monkeypatch.setattr(scene,"evidence_json_turn",model)
    assert asyncio.run(scene.revise_held_plan(d,store.get(tid),state,state["scene_reference_workflow"]))
    after=d.capabilities.project_read("s")["state"];flow=after["scene_reference_workflow"]
    assert flow["held_plan_revision"]["status"]=="completed" and not flow["plan_holds"]
    assert len(calls)==2 and scene.evidence(archive["path"])[1]==old
    assert after["shots"]==state["shots"] and after["script"]==state["script"]
    assert scene.reference_for(after,"s0") is not None and scene.reference_for(after,"s1") is None
    assert flow["plan"]["locations"][1]["lighting_variants"][0]["shot_ids"]==["s1","s2"]


def test_new_lighting_critic_unknown_retains_exact_old_plan_and_no_repeat(tmp_path,monkeypatch):
    d,store,_,tid=setup(tmp_path);state,key,old,archive=held_lighting_fixture(d);calls=[]
    async def model(director,sid,messages,context,**kwargs):
        request=json.loads(messages[0]["content"]);calls.append(request)
        if "held_variants" in request:return lighting_proposal(request)
        return {"variants":[{"variant_key":"neutral_artificial","checks":{k:("unknown" if k=="day_night" else "pass") for k in ("location_binding","day_night","layout","story_props")},"observed":"Unresolved despite new proposal."}],"violations":[]}
    monkeypatch.setattr(scene,"evidence_json_turn",model)
    assert asyncio.run(scene.revise_held_plan(d,store.get(tid),state,state["scene_reference_workflow"]))
    after=d.capabilities.project_read("s")["state"];flow=after["scene_reference_workflow"]
    assert flow["plan"]==state["scene_reference_workflow"]["plan"] and flow["plan_holds"]
    assert flow["held_plan_revision"]["status"]=="needs_evidence" and len(calls)==2
    assert asyncio.run(scene.revise_held_plan(d,store.get(tid),after,flow)) is None and len(calls)==2
    assert scene.evidence(archive["path"])[1]==old


def test_lighting_revision_cannot_invent_daylight_or_fake_source_quote(tmp_path,monkeypatch):
    for change in ("daylight","quote"):
        d,store,_,tid=setup(tmp_path/change);state,key,old,archive=held_lighting_fixture(d);calls=[]
        async def model(director,sid,messages,context,**kwargs):
            request=json.loads(messages[0]["content"]);calls.append(request);result=lighting_proposal(request)
            if change=="daylight":result["edits"][0]["lighting_en"]="Morning daylight through the window with ceiling LEDs."
            else:result["edits"][0]["source_quote"]="Invented screenplay quote"
            return result
        monkeypatch.setattr(scene,"evidence_json_turn",model)
        assert asyncio.run(scene.revise_held_plan(d,store.get(tid),state,state["scene_reference_workflow"]))
        flow=d.capabilities.project_read("s")["state"]["scene_reference_workflow"]
        assert flow["held_plan_revision"]["status"]=="needs_evidence" and len(calls)==1
        assert flow["plan"]==state["scene_reference_workflow"]["plan"]


def test_interrupted_lighting_critic_recovers_frozen_proposal_without_replanning(tmp_path,monkeypatch):
    d,store,_,tid=setup(tmp_path);state,key,old,archive=held_lighting_fixture(d);calls=[]
    async def model(director,sid,messages,context,**kwargs):
        request=json.loads(messages[0]["content"]);calls.append(request)
        if "held_variants" in request:return lighting_proposal(request)
        return {"variants":[{"variant_key":"neutral_artificial","checks":{k:"pass" for k in ("location_binding","day_night","layout","story_props")},"observed":"Scoped neutral artificial lighting proposal verified."}],"violations":[]}
    monkeypatch.setattr(scene,"evidence_json_turn",model);original=scene.critique_plan
    async def interrupted(*a,**kw):raise asyncio.CancelledError()
    monkeypatch.setattr(scene,"critique_plan",interrupted)
    with pytest.raises(asyncio.CancelledError):asyncio.run(scene.revise_held_plan(d,store.get(tid),state,state["scene_reference_workflow"]))
    after=d.capabilities.project_read("s")["state"];assert after["scene_reference_workflow"]["held_plan_revision"]["status"]=="proposed"
    monkeypatch.setattr(scene,"critique_plan",original)
    assert asyncio.run(scene.revise_held_plan(d,store.get(tid),after,after["scene_reference_workflow"]))
    assert sum("held_variants" in r for r in calls)==1


def test_lighting_revision_does_not_overwrite_concurrent_media_hold(tmp_path,monkeypatch):
    d,store,_,tid=setup(tmp_path);state,key,old,archive=held_lighting_fixture(d)
    kept=scene.entries(state["scene_reference_workflow"]["plan"])[0][2]
    async def model(director,sid,messages,context,**kwargs):
        request=json.loads(messages[0]["content"])
        if "held_variants" in request:return lighting_proposal(request)
        current=d.capabilities.project_read("s")
        d.capabilities.project_write("s",current["revision"],{"scene_reference_workflow":{"records":{kept:{"status":"needs_evidence","error":"New independent actual-image issue"}}}})
        return {"variants":[{"variant_key":"neutral_artificial","checks":{k:"pass" for k in ("location_binding","day_night","layout","story_props")},"observed":"New lighting is compatible; source time not asserted."}],"violations":[]}
    monkeypatch.setattr(scene,"evidence_json_turn",model)
    assert asyncio.run(scene.revise_held_plan(d,store.get(tid),state,state["scene_reference_workflow"]))
    flow=d.capabilities.project_read("s")["state"]["scene_reference_workflow"]
    assert flow["records"][kept]["status"]=="needs_evidence" and flow["records"][kept]["error"]=="New independent actual-image issue"


def test_lighting_revision_aborts_if_original_plan_changed_during_critic(tmp_path,monkeypatch):
    d,store,_,tid=setup(tmp_path);state,key,old,archive=held_lighting_fixture(d)
    async def model(director,sid,messages,context,**kwargs):
        request=json.loads(messages[0]["content"])
        if "held_variants" in request:return lighting_proposal(request)
        current=d.capabilities.project_read("s")
        d.capabilities.project_write("s",current["revision"],{"scene_reference_workflow":{"plan_evidence_sha256":"external-new-proof"}})
        return {"variants":[{"variant_key":"neutral_artificial","checks":{k:"pass" for k in ("location_binding","day_night","layout","story_props")},"observed":"Proposed neutral artificial lighting."}],"violations":[]}
    monkeypatch.setattr(scene,"evidence_json_turn",model)
    assert asyncio.run(scene.revise_held_plan(d,store.get(tid),state,state["scene_reference_workflow"]))
    flow=d.capabilities.project_read("s")["state"]["scene_reference_workflow"]
    assert flow["plan_evidence_sha256"]=="external-new-proof" and flow["plan"]==state["scene_reference_workflow"]["plan"]


def test_actual_objection_content_hash_blocks_same_bad_image_under_new_id(tmp_path,monkeypatch):
    d,_,_,_=setup(tmp_path);state=d.capabilities.project_read("s")["state"];loc,var,key=scene.entries(state["scene_reference_workflow"]["plan"])[0];record=state["scene_reference_workflow"]["records"][key]
    record["review_objection"]={"asset_id":"another-old-id","image_sha256":record["image_sha256"],"status":"unresolved"}
    assert scene.reference_for(state,"s0") is None
    async def forbidden(*a,**kw):raise AssertionError("Actual bad image bytes cannot earn a new model assertion")
    monkeypatch.setattr(scene,"evidence_json_turn",forbidden)
    r=asyncio.run(scene.review_reference(d,"s",state,loc,var,key,record));assert r["status"]=="needs_evidence"
    async def changed(a):return b"different-rendered-image","image/png"
    d.workbench.image=changed
    async def actual_review(*a,**kw):return model_result()
    monkeypatch.setattr(scene,"evidence_json_turn",actual_review)
    r=asyncio.run(scene.review_reference(d,"s",state,loc,var,key,record));assert r["status"]=="reviewed" and r["image_sha256"]!=record["image_sha256"]
