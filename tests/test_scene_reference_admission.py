import asyncio,json
from copy import deepcopy
import pytest
from director_v2 import scene_reference as scene
from director_v2.autonomous import AutonomousDirector,reference_submission_rejected
from director_v2.production_sequence import advance,pipeline_state,digest,raw_video_args
from test_production_sequence import setup

ERROR='Director Workbench returned HTTP 400: {"ok":false,"error":"视频生成台只能选用已经定稿的资产。"}'
def rejected(**extra):return {'phase':'recovering','tool_name':'submit_video','job_id':None,'job_ids':None,'result':{},'error':ERROR,**extra}

def test_only_actual_verified_image_promoted_once_and_take_gates_preserved(tmp_path):
    d,_,_,_=setup(tmp_path);before=d.capabilities.project_read('s')['state'];calls=[];role='candidate'
    async def call(name,args):
        nonlocal role
        calls.append((name,deepcopy(args)))
        if name=='list_assets':return {'assets':[{'id':'a1234567','kind':'image','role':role,'category':'scene'}]}
        assert name=='promote_asset' and args['id']=='a1234567' and args['category']=='scene'
        assert 'never a video' in args['validation_summary'];role='approved';return {'ok':True}
    d.workbench.call=call
    out=asyncio.run(scene.video_arguments(d,before,{'prompt':'unchanged action'},sid='s'))
    assert out=={'prompt':'unchanged action','scene_asset_id':'a1234567'}
    again=asyncio.run(scene.video_arguments(d,before,{'prompt':'unchanged action'},sid='s'))
    assert again==out and sum(n=='promote_asset' for n,_ in calls)==1
    assert d.capabilities.project_read('s')['state']==before

def test_changed_scene_image_or_unknown_review_never_promoted(tmp_path):
    d,_,_,_=setup(tmp_path);state=d.capabilities.project_read('s')['state'];calls=[]
    async def call(*args):calls.append(args);raise AssertionError('No promotion or listing')
    d.workbench.call=call
    async def changed(asset):return b'changed','image/png'
    d.workbench.image=changed
    with pytest.raises(ValueError,match='内容已改变'):asyncio.run(scene.video_arguments(d,state,{},sid='s'))
    held=deepcopy(state);key=scene.entries(held['scene_reference_workflow']['plan'])[0][2]
    held['scene_reference_workflow']['records'][key]['status']='needs_evidence'
    with pytest.raises(ValueError,match='未实际审核'):asyncio.run(scene.video_arguments(d,held,{},sid='s'))
    assert not calls

@pytest.mark.parametrize('extra',[{'job_id':'actual-job'},{'job_ids':['actual-job']},{'result':{'prompt_id':'actual-job'}},{'result':{'reference_rejection_retry':1}},{'phase':'submitting'},{'error':'timeout: '+ERROR.replace('HTTP 400','HTTP 500')},{'error':'HTTP 400 duration wrong'}])
def test_unknown_accepted_or_spent_rejection_never_retried(extra):assert not reference_submission_rejected(rejected(**extra))

def test_exact_rejected_retake_reuses_child_frozen_args_and_single_attempt(tmp_path,monkeypatch):
    d,store,wb,tid=setup(tmp_path);catalog=asyncio.run(wb.tools())
    for _ in range(6):asyncio.run(advance(d,tid,catalog))
    state=d.capabilities.project_read('s')['state'];pipe=pipeline_state(state);shot_id='s0';attempt_id='retake-'+digest([pipe['plan_id'],shot_id,1])
    p=d.capabilities.project_read('s');d.capabilities.project_write('s',p['revision'],{'execution_attempt':{'id':attempt_id,'shot_id':shot_id,'reason':'actual night mismatch'}})
    args=raw_video_args(state['shots'][0],state)
    intent,_,_=d.reliability.reserve('s',tid,'submit_video',args,attempt_id)
    child=store.create('s','video',store.get(tid)['instruction'],f'project:{tid}:native:intent-{intent}')
    child=store.transition(child['task_id'],'created','recovering',tool_name='submit_video',tool_args=args,error=ERROR)
    reviews=store.get(tid)['result']['shot_reviews'];reviews['s0']={**reviews['s0'],'passed':False,'hard_failure':True}
    d.update(tid,video_task_id=child['task_id'],shot_reviews=reviews)
    async def forbidden(*args):raise AssertionError('Frozen rejected input must not be replanned')
    monkeypatch.setattr('director_v2.media_review.plan_repair',forbidden)
    assert asyncio.run(advance(d,tid,catalog))
    fresh=d.capabilities.project_read('s')['state'];take=pipeline_state(fresh)['takes']['s0']
    assert take['attempt']==1 and take['asset_id']=='clip1'
    assert fresh['production_pipeline']['pending_candidates']['s0']['asset_id']=='clip4'
    assert store.get(child['task_id'])['phase']=='complete' and store.get(child['task_id'])['tool_args']==args
    assert len(wb.calls)==4 and wb.calls[-1][1]==args
    assert store.get(tid)['result']['shot_reviews']['s0']['asset_id']=='clip1'
    assert d.reliability.reserve('s',tid,'submit_video',args,attempt_id)[1]=='acknowledged'

def test_host_context_elision_plan_gets_one_recovery_without_clearing_media_hold(tmp_path,monkeypatch):
    d,store,wb,tid=setup(tmp_path);catalog=asyncio.run(wb.tools())
    for _ in range(6):asyncio.run(advance(d,tid,catalog))
    state=d.capabilities.project_read('s')['state'];pipe=pipeline_state(state);review=store.get(tid)['result']['shot_reviews']['s0']
    actual_review=d.capabilities.archive_result('s','actual-review-fixture',json.dumps({'asset_id':pipe['takes']['s0']['asset_id'],'checks':{'scene_consistency':'fail'}}))
    review={**review,'evidence_file':actual_review['path'],'evidence_sha256':actual_review['sha256']}
    failed=d.capabilities.archive_result('s','actual-invalid-context-plan',json.dumps({'evidence':{'access_status':'unavailable_in_current_context'},'ready_for_execution':False}))
    binding={'asset_id':pipe['takes']['s0']['asset_id'],'plan_id':pipe['plan_id'],'script_revision':state['script_revision'],'evidence_sha256':review['evidence_sha256'],'evidence_file':review['evidence_file']}
    p=d.capabilities.project_read('s');d.capabilities.project_write('s',p['revision'],{'deferred_repairs':{'s0':{**binding,'status':'needs_plan_revision','plan_evidence_file':failed['path']}},'review_holds':{'s0':{**binding,'status':'unknown'}}})
    reviews=store.get(tid)['result']['shot_reviews'];reviews['s0']={**review,'passed':False,'hard_failure':True};d.update(tid,shot_reviews=reviews)
    calls=[]
    async def plan(*args):calls.append(args);return {'decision':'need_evidence','next_call':None,'ready_for_execution':False,'verification':[]}
    monkeypatch.setattr('director_v2.media_review.plan_repair',plan)
    async def no_assembly(*args):return False
    monkeypatch.setattr('director_v2.assembly_sequence.advance',no_assembly)
    assert asyncio.run(advance(d,tid,catalog))
    assert asyncio.run(advance(d,tid,catalog)) is False
    fresh=d.capabilities.project_read('s')['state'];pending=fresh['deferred_repairs']['s0']
    assert len(calls)==1 and pending['context_recovery_protocol']=='inline-evidence-v2'
    assert fresh['review_holds']['s0']['status']=='unknown' and len(wb.calls)==3
    assert pipeline_state(fresh)['takes']==pipe['takes']
