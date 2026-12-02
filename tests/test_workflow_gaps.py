import asyncio,json
from pathlib import Path
from types import SimpleNamespace
import pytest
from director_v2.workflow_evidence import full_review_approved,review_work_queue,reconcile_deferred_review
from director_v2.production_sequence import advance,pipeline_state,evidence_digest
from director_v2.assembly_sequence import clip_sequence,advance as assemble
from test_production_sequence import setup

def test_sampled_picture_and_asr_cannot_lock_or_deliver_whole_film():
    record={'kind':'host_media_review','scope':'sampled_frames','checks':{k:'pass' for k in ('picture','coverage','audio','continuous_action')},'audio_evidence':{'audio_quality':'unknown','sound_design':'unknown'}}
    assert not full_review_approved(record)
    record['scope']='full_media';assert not full_review_approved(record)
    record['audio_evidence'].update(audio_quality='pass',sound_design='pass');assert full_review_approved(record)
    record['contract']={'required_dialogue':['exact']};assert not full_review_approved(record)
    record['audio_evidence'].update(speaker_identity='pass',emotion='pass',lip_sync='pass');assert full_review_approved(record)
    record['audio_evidence']['emotion']='unknown';assert not full_review_approved(record)

def test_unknown_queue_stops_read_loop_and_resume_preserves_original_jobs(tmp_path):
    d,store,wb,tid=setup(tmp_path)
    async def choice(*args):raise AssertionError('should not query a model to reread the same unknown evidence')
    d.choice=choice
    asyncio.run(d.run(tid));r=store.get(tid)
    assert r['phase']=='awaiting_system_evidence' and len(r['result']['review_work_queue'])==3 and len(wb.calls)==3
    asyncio.run(d.run(tid));assert len(wb.calls)==3 and store.get(tid)['phase']=='awaiting_system_evidence'

def reviewed_fixture(tmp_path):
    d,store,wb,tid=setup(tmp_path)
    async def run():
        cat=await wb.tools()
        for _ in range(6):await advance(d,tid,cat)
    asyncio.run(run());return d,store,wb,tid

def test_active_hard_repair_not_misclassified_as_waiting(tmp_path):
    d,store,wb,tid=reviewed_fixture(tmp_path);p=d.capabilities.project_read('s');reviews=store.get(tid)['result']['shot_reviews'];reviews['s0'].update(passed=False,hard_failure=True)
    assert review_work_queue(p['state'],reviews) is None
    v=reviews['s0'];d.capabilities.project_write('s',p['revision'],{'deferred_repairs':{'s0':{**v,'status':'needs_plan_revision'}}})
    assert review_work_queue(d.capabilities.project_read('s')['state'],reviews)

def test_selected_range_requires_bound_evidence_and_keeps_original_duration(tmp_path):
    d,store,wb,tid=reviewed_fixture(tmp_path);p=d.capabilities.project_read('s');state=p['state'];v=store.get(tid)['result']['shot_reviews']['s0'];selection={**v,'status':'verified','source_in':1,'source_out':6};state['selected_ranges']={'s0':selection}
    clips=clip_sequence(state);assert clips[0]['start_seconds']==1 and clips[0]['duration_seconds']==5
    selection['asset_id']='another';
    with pytest.raises(ValueError,match='不匹配'):clip_sequence(state)
    selection['asset_id']=v['asset_id'];selection['source_out']=4
    with pytest.raises(ValueError,match='时长'):clip_sequence(state)

def test_short_actual_source_blocks_every_formal_edit_before_mutation(tmp_path):
    d,store,wb,tid=reviewed_fixture(tmp_path);p=d.capabilities.project_read('s');reviews=store.get(tid)['result']['shot_reviews']
    for v in reviews.values():
        v['checks']={'continuous_action':'pass','scene_consistency':'pass'}
        v['passed']=True  # This test isolates duration preflight after media approval.
    d.update(tid,shot_reviews=reviews)
    async def duration(asset):return 3.75
    wb.video_duration=duration
    result=asyncio.run(assemble(d,tid,p['state'],asyncio.run(wb.tools())))
    assert result is False and len(wb.calls)==3 and store.get(tid)['phase']=='awaiting_system_evidence'
    assert len(store.get(tid)['result']['edit_preflight_hold']['gaps'])==3

def test_new_review_reconciles_old_pending_binding_without_approving(tmp_path):
    d,store,wb,tid=reviewed_fixture(tmp_path);p=d.capabilities.project_read('s');v=store.get(tid)['result']['shot_reviews']['s0'];d.capabilities.project_write('s',p['revision'],{'deferred_repairs':{'s0':{**v,'asset_id':'old-source','status':'needs_plan_revision'}},'review_holds':{'s0':{**v,'asset_id':'old-source','status':'unknown','requirements':['sound and full motion']}}})
    v={**v,'passed':False,'hard_failure':False,'checks':{'audio':'unknown','continuous_action':'unknown'}};reconcile_deferred_review(d,'s','s0',v);state=d.capabilities.project_read('s')['state']
    assert state['deferred_repairs']['s0']['asset_id']==v['asset_id'] and state['deferred_repairs']['s0']['status']=='needs_evidence'
    assert state['review_holds']['s0']['status']=='unknown' and state['review_holds']['s0']['requirements']==['sound and full motion']

def test_returning_old_review_does_not_overwrite_new_selected_asset_or_other_review(tmp_path,monkeypatch):
    from director_v2.autonomous import AutonomousDirector
    d,store,wb,tid=reviewed_fixture(tmp_path);before=store.get(tid)['result']['shot_reviews'];p=d.capabilities.project_read('s');asset=before['s0']['asset_id']
    async def reviewed(*args):
        current=d.capabilities.project_read('s');take=pipeline_state(current['state'])['takes']['s0']
        # Inject an out-of-process legacy state change to test stale-review defense.
        # Native project_state_write now rejects a selection change without promote().
        changed=d.capabilities.merge(current['state'],{'production_pipeline':{'takes':{'s0':{**take,'asset_id':'new-local-candidate'}}}})
        with d.capabilities.db() as db:
            db.execute('UPDATE projects SET revision=?,state=? WHERE session_id=?',(current['revision']+1,json.dumps(changed),'s'))
        d.update(tid,shot_reviews={**before,'another-review':{'asset_id':'also-new'}})
        return {'kind':'host_media_review','scope':'sampled_frames','asset_id':asset,'script_revision':'v1','checks':{'picture':'pass'}}
    monkeypatch.setattr('director_v2.autonomous.review_media',reviewed)
    args={'asset_id':asset,'times':[0.1],'reference_ids':['cast1'],'contract':{}}
    asyncio.run(AutonomousDirector.invoke(d,tid,{'id':'old-review','function':{'name':'review_media_evidence','arguments':json.dumps(args)}},asyncio.run(wb.tools())))
    assert pipeline_state(d.capabilities.project_read('s')['state'])['takes']['s0']['asset_id']=='new-local-candidate'
    assert store.get(tid)['result']['shot_reviews']['another-review']['asset_id']=='also-new'
    assert store.get(tid)['result']['shot_reviews']['s0']==before['s0']
