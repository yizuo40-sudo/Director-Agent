import asyncio,json,hashlib
from copy import deepcopy
import pytest
import director_v2.scene_reference as scene
import director_v2.scene_recovery as recovery
from test_production_sequence import setup
from test_scene_reference import IMAGE,model_result


def fixture(d):
    p=d.capabilities.project_read("s");state=p["state"];flow=state["scene_reference_workflow"];loc,var,key=scene.entries(flow["plan"])[0];r=flow["records"][key]
    negative={"kind":"scene_reference_objection","asset_id":r["asset_id"],"image_sha256":r["image_sha256"],"script_revision":state.get("script_revision"),"contract_key":key,"checks":{"lighting":"fail","visual_style_consistency":"fail"},"observations":["Dark window and mixed embossed textures."]}
    a=d.capabilities.archive_result("s","actual-objection-fixture",json.dumps(negative));r.update(status="needs_evidence",attempt=1,previous_assets=["b1234567"],review_objection={"asset_id":r["asset_id"],"evidence_file":a["path"],"evidence_sha256":a["sha256"]})
    d.capabilities.project_write("s",p["revision"],{"scene_reference_workflow":flow})
    return d.capabilities.project_read("s")["state"],key


def plan():return {"execute":True,"strategy":"relight_photographic_master","source_asset_id":"b1234567","edit_prompt_en":"Preserve all photographic materials and fixed nine camera views. Correct only actual window exterior and natural dawn illumination.","observed_source":"Photographic walls and bedding in preserved actual source.","diagnosis":"Failed blended references propagated night lighting and embossed texture; use one photographic master only."}


def critic(**changes):return {"accepted":True,"checks":{k:changes.get(k,"pass") for k in recovery.PLAN_CHECKS},"observations":["Actual source image and targeted relighting instruction independently inspected."]}


def mock_models(monkeypatch,calls,review=None):
    async def model(director,sid,messages,context,**kwargs):
        calls.append((messages,context))
        return critic(**(review or {})) if '独立审核场景修复方案' in context else plan()
    monkeypatch.setattr(recovery,"evidence_json_turn",model)


def test_recovery_uses_one_real_photographic_master_and_new_candidate_requires_review(tmp_path,monkeypatch):
    d,store,_,tid=setup(tmp_path);state,key=fixture(d);calls=[];mock_models(monkeypatch,calls);submitted=[]
    async def invoke(root,call,catalog):submitted.append(call);return {"assets":[{"id":"c1234567","kind":"image"}]}
    d.invoke=invoke
    assert asyncio.run(recovery.recover(d,store.get(tid),state,state["scene_reference_workflow"],{}))
    after=d.capabilities.project_read("s")["state"];r=after["scene_reference_workflow"]["records"][key];rec=after["scene_reference_workflow"]["scene_recovery"][key]
    assert len(calls)==2 and len(submitted)==1
    assert json.loads(submitted[0]["function"]["arguments"])["reference_asset_ids"]==["b1234567"]
    assert r["asset_id"]=="c1234567" and r["status"]=="pending_review" and r["attempt"]==1
    assert r["review_objection"]["asset_id"]=="a1234567" and rec["status"]=="candidate_created"
    assert scene.reference_for(after,"s0") is None and after["shots"]==state["shots"]
    assert all(len([c for c in m[0]["content"] if c["type"]=="image_url"])==2 for m,_ in calls)
    original_image=d.workbench.image
    async def repaired_image(asset_id):
        return (b"actually-changed-dawn-image","image/png") if asset_id=="c1234567" else await original_image(asset_id)
    d.workbench.image=repaired_image
    async def image_review(*a,**kw):return model_result()
    monkeypatch.setattr(scene,"evidence_json_turn",image_review)
    assert asyncio.run(scene.advance(d,tid,{}))
    assert scene.reference_for(d.capabilities.project_read("s")["state"],"s0") is not None


def test_unknown_recovery_critic_never_generates_or_retries(tmp_path,monkeypatch):
    d,store,_,tid=setup(tmp_path);state,key=fixture(d);calls=[];mock_models(monkeypatch,calls,{"source_appropriate":"unknown"})
    async def forbidden(*a,**kw):raise AssertionError("Unknown plan cannot execute")
    d.invoke=forbidden
    assert asyncio.run(recovery.recover(d,store.get(tid),state,state["scene_reference_workflow"],{}))
    after=d.capabilities.project_read("s")["state"];assert after["scene_reference_workflow"]["scene_recovery"][key]["status"]=="needs_evidence"
    assert asyncio.run(recovery.recover(d,store.get(tid),after,after["scene_reference_workflow"],{})) is None and len(calls)==2
    assert after["scene_reference_workflow"]["records"][key]["asset_id"]=="a1234567"


def test_interrupted_generation_reuses_frozen_plan_call_and_args_without_model_replay(tmp_path,monkeypatch):
    d,store,_,tid=setup(tmp_path);state,key=fixture(d);calls=[];mock_models(monkeypatch,calls);submissions=[]
    async def interrupted(root,call,catalog):submissions.append(call);raise asyncio.CancelledError()
    d.invoke=interrupted
    with pytest.raises(asyncio.CancelledError):asyncio.run(recovery.recover(d,store.get(tid),state,state["scene_reference_workflow"],{}))
    after=d.capabilities.project_read("s")["state"];assert after["scene_reference_workflow"]["scene_recovery"][key]["status"]=="submitting"
    async def receipt(root,call,catalog):submissions.append(call);return {"assets":[{"id":"c1234567","kind":"image"}]}
    d.invoke=receipt
    assert asyncio.run(recovery.recover(d,store.get(tid),after,after["scene_reference_workflow"],{}))
    assert len(calls)==2 and submissions[0]==submissions[1]


def test_same_asset_return_or_missing_receipt_never_erases_objection_or_resubmits(tmp_path,monkeypatch):
    for result in ({"assets":[{"id":"a1234567","kind":"image"}]},{"accepted":True,"error":"Unknown receipt"}):
        d,store,_,tid=setup(tmp_path/str(bool(result.get("assets"))));state,key=fixture(d);calls=[];mock_models(monkeypatch,calls);submitted=[]
        async def invoke(*a,**kw):submitted.append(a);return result
        d.invoke=invoke
        assert asyncio.run(recovery.recover(d,store.get(tid),state,state["scene_reference_workflow"],{}))
        after=d.capabilities.project_read("s")["state"];r=after["scene_reference_workflow"]["records"][key]
        assert r["asset_id"]=="a1234567" and r["status"]=="needs_evidence"
        assert asyncio.run(recovery.recover(d,store.get(tid),after,after["scene_reference_workflow"],{})) is None and len(submitted)==1


def test_stale_source_or_tampered_contradiction_cannot_trigger_recovery(tmp_path,monkeypatch):
    d,store,_,tid=setup(tmp_path);state,key=fixture(d)
    state["scene_reference_workflow"]["records"][key]["review_objection"]["evidence_sha256"]="wrong"
    async def forbidden(*a,**kw):raise AssertionError("No verified actual negative evidence")
    monkeypatch.setattr(recovery,"evidence_json_turn",forbidden)
    assert asyncio.run(recovery.recover(d,store.get(tid),state,state["scene_reference_workflow"],{})) is None


def test_concurrent_selection_during_recovery_keeps_new_selection(tmp_path,monkeypatch):
    d,store,_,tid=setup(tmp_path);state,key=fixture(d);calls=[];mock_models(monkeypatch,calls)
    async def invoke(*a,**kw):
        p=d.capabilities.project_read("s");d.capabilities.project_write("s",p["revision"],{"scene_reference_workflow":{"records":{key:{"asset_id":"external-new-choice","status":"needs_evidence"}}}})
        return {"assets":[{"id":"c1234567","kind":"image"}]}
    d.invoke=invoke
    assert asyncio.run(recovery.recover(d,store.get(tid),state,state["scene_reference_workflow"],{}))
    r=d.capabilities.project_read("s")["state"]["scene_reference_workflow"]["records"][key]
    assert r["asset_id"]=="external-new-choice" and r["status"]=="needs_evidence"


def test_failed_recovery_output_does_not_reset_budget(tmp_path,monkeypatch):
    d,store,_,tid=setup(tmp_path);state,key=fixture(d);calls=[];mock_models(monkeypatch,calls)
    async def invoke(*a,**kw):return {"assets":[{"id":"c1234567","kind":"image"}]}
    d.invoke=invoke;asyncio.run(recovery.recover(d,store.get(tid),state,state["scene_reference_workflow"],{}))
    async def failed(*a,**kw):return model_result(lighting="fail")
    monkeypatch.setattr(scene,"evidence_json_turn",failed);asyncio.run(scene.advance(d,tid,{}))
    after=d.capabilities.project_read("s")["state"];assert after["scene_reference_workflow"]["records"][key]["status"]=="needs_evidence"
    assert asyncio.run(recovery.recover(d,store.get(tid),after,after["scene_reference_workflow"],{})) is None and len(calls)==2


def test_changed_scene_contract_before_receipt_cannot_overwrite_new_plan(tmp_path,monkeypatch):
    d,store,_,tid=setup(tmp_path);state,key=fixture(d);calls=[];mock_models(monkeypatch,calls)
    async def invoke(*a,**kw):
        p=d.capabilities.project_read("s");changed=deepcopy(p["state"]["scene_reference_workflow"]["plan"]);changed["locations"][0]["geometry_en"]="New approved layout in another room, preserved by this test."
        d.capabilities.project_write("s",p["revision"],{"scene_reference_workflow":{"plan":changed}})
        return {"assets":[{"id":"c1234567","kind":"image"}]}
    d.invoke=invoke;assert asyncio.run(recovery.recover(d,store.get(tid),state,state["scene_reference_workflow"],{}))
    after=d.capabilities.project_read("s")["state"]
    assert after["scene_reference_workflow"]["records"][key]["asset_id"]=="a1234567"
    assert after["scene_reference_workflow"]["plan"]["locations"][0]["geometry_en"].startswith("New approved")


def test_changed_script_context_refuses_stale_recovery_before_model(tmp_path,monkeypatch):
    d,store,_,tid=setup(tmp_path);state,key=fixture(d);state["shots"][0]["prompt_en"]="Changed source contract."
    async def forbidden(*a,**kw):raise AssertionError("Stale scene plan must not recover")
    monkeypatch.setattr(recovery,"evidence_json_turn",forbidden)
    assert asyncio.run(recovery.recover(d,store.get(tid),state,state["scene_reference_workflow"],{})) is None


def literal_catalog():
    from director_v2.workbench import ToolSpec
    return {"generate_image_batch":ToolSpec("generate_image_batch","",{"properties":{"prompt_mode":{"enum":["enhance","literal"]}}})}


def exhausted_literal_fixture(d):
    state,key=fixture(d);p=d.capabilities.project_read("s")
    d.capabilities.project_write("s",p["revision"],{"scene_reference_workflow":{"scene_recovery":{key:{"source_key":scene.context_key(state),"status":"candidate_created","candidate_asset_id":"a1234567"}}}})
    return d.capabilities.project_read("s")["state"],key


def test_literal_route_requires_live_capability_and_exhausted_enhanced_candidate(tmp_path,monkeypatch):
    d,store,_,tid=setup(tmp_path);state,key=fixture(d)
    async def forbidden(*a,**kw):raise AssertionError("No verified new execution adapter")
    monkeypatch.setattr(recovery,"evidence_json_turn",forbidden)
    assert asyncio.run(recovery.recover_literal(d,store.get(tid),state,state["scene_reference_workflow"],{})) is None
    assert asyncio.run(recovery.recover_literal(d,store.get(tid),state,state["scene_reference_workflow"],literal_catalog())) is None


def test_literal_route_preserves_old_budget_pins_mode_and_never_repeats(tmp_path,monkeypatch):
    d,store,_,tid=setup(tmp_path);state,key=exhausted_literal_fixture(d);calls=[];mock_models(monkeypatch,calls);submitted=[]
    original=deepcopy(state["scene_reference_workflow"]["scene_recovery"][key])
    async def invoke(root,call,catalog):submitted.append(call);return {"assets":[{"id":"c1234567","kind":"image"}]}
    d.invoke=invoke
    assert asyncio.run(recovery.recover_literal(d,store.get(tid),state,state["scene_reference_workflow"],literal_catalog()))
    after=d.capabilities.project_read("s")["state"];f=after["scene_reference_workflow"]
    assert f["scene_recovery"][key]==original and f["scene_literal_recovery"][key]["status"]=="candidate_created"
    assert json.loads(submitted[0]["function"]["arguments"])["prompt_mode"]=="literal"
    assert submitted[0]["id"].startswith("scene-literal-recovery-")
    assert scene.reference_for(after,"s0") is None
    # A changed image/evidence cannot reset the literal lifetime budget.
    p=d.capabilities.project_read("s");d.capabilities.project_write("s",p["revision"],{"scene_reference_workflow":{"records":{key:{"status":"needs_evidence"}}}})
    after=d.capabilities.project_read("s")["state"]
    assert asyncio.run(recovery.recover_literal(d,store.get(tid),after,after["scene_reference_workflow"],literal_catalog())) is None
    assert len(submitted)==1 and len(calls)==2


def test_literal_interruption_recovers_exact_frozen_arguments(tmp_path,monkeypatch):
    d,store,_,tid=setup(tmp_path);state,key=exhausted_literal_fixture(d);calls=[];mock_models(monkeypatch,calls);submissions=[]
    async def interrupted(root,call,catalog):submissions.append(call);raise asyncio.CancelledError()
    d.invoke=interrupted
    with pytest.raises(asyncio.CancelledError):asyncio.run(recovery.recover_literal(d,store.get(tid),state,state["scene_reference_workflow"],literal_catalog()))
    after=d.capabilities.project_read("s")["state"]
    async def receipt(root,call,catalog):submissions.append(call);return {"assets":[{"id":"c1234567","kind":"image"}]}
    d.invoke=receipt
    assert asyncio.run(recovery.recover_literal(d,store.get(tid),after,after["scene_reference_workflow"],literal_catalog()))
    assert submissions[0]==submissions[1] and len(calls)==2


def test_nonexecutable_plan_is_archived_with_actual_reason_not_retried(tmp_path,monkeypatch):
    d,store,_,tid=setup(tmp_path);state,key=exhausted_literal_fixture(d)
    rejected={"execute":False,"diagnosis":"Actual preserved sources cannot establish fixed geometry."}
    async def model(*a,**kw):return rejected
    monkeypatch.setattr(recovery,"evidence_json_turn",model)
    async def forbidden(*a,**kw):raise AssertionError("Rejected source plan cannot generate")
    d.invoke=forbidden
    assert asyncio.run(recovery.recover_literal(d,store.get(tid),state,state["scene_reference_workflow"],literal_catalog()))
    after=d.capabilities.project_read("s")["state"];rec=after["scene_reference_workflow"]["scene_literal_recovery"][key]
    _,proof=scene.evidence(rec["error_file"])
    assert proof["model_plan"]==rejected and proof["prompt_mode"]=="literal"
    assert asyncio.run(recovery.recover_literal(d,store.get(tid),after,after["scene_reference_workflow"],literal_catalog())) is None
