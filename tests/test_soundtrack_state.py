import asyncio,json
from types import SimpleNamespace
import pytest
from director_v2.autonomous import AutonomousDirector
from director_v2.service import DirectorService
from director_v2.task_store import TaskStore
from director_v2.workbench import ToolSpec
from director_v2.soundtrack_state import active_revision,bind_review,review_revision,subtitle_error,delivery_error,subtitle_complete

ARGS={'filename':'picture.mp4','audio_filename':'mix.wav','output_filename':'mixed_v1.mp4','fade_seconds':1}

def fixture(tmp_path):
    store=TaskStore(tmp_path/'tasks.db')
    class WB:
        def __init__(self):self.calls=[];self.fail=False;self.hook=None
        async def tools(self):return {'replace_video_audio':ToolSpec('replace_video_audio','replace',{'type':'object','required':['audio_filename','output_filename'],'properties':{'filename':{'type':'string'},'asset_id':{'type':'string'},'audio_filename':{'type':'string'},'output_filename':{'type':'string'},'fade_seconds':{'type':'number'}}})}
        async def call(self,name,args):
            if self.hook:self.hook()
            self.calls.append((name,args))
            if self.fail:raise RuntimeError('lost after external acceptance')
            return {'filename':args['output_filename']}
    async def busy():return False
    wb=WB();d=AutonomousDirector(DirectorService(store,SimpleNamespace(),wb),asyncio.Lock(),busy)
    d.capabilities.project_write('s',0,{'script_revision':'v1','rough_cut':{'filename':'picture.mp4'},'delivery':{'filename':'old_final.mp4','audio_revision':'old'},'subtitles':{'filename':'old_caption.mp4','audio_revision':'old'}})
    root=store.create('s','project','make film');tid=root['task_id'];store.transition(tid,'created','planning',result={'goal_kind':'project','picture_and_sound_locked':True,'picture_lock_filename':'picture.mp4'})
    return d,store,wb,tid

def invoke(d,wb,tid,args=ARGS,call_id='one'):
    return asyncio.run(AutonomousDirector.invoke(d,tid,{'id':call_id,'function':{'name':'replace_video_audio','arguments':json.dumps(args)}},asyncio.run(wb.tools())))

def state(d):return d.capabilities.project_read('s')['state']

def record(filename='mixed_v1.mp4',scope='full_media'):
    return {'kind':'host_media_review','scope':scope,'filename':filename,'script_revision':'v1',
        'checks':{k:'pass' for k in ('picture','coverage','audio','continuous_action','subtitles')},
        'audio_evidence':{'audio_quality':'pass','sound_design':'pass'},'contract':{}}

def approve(d,tid):
    rev=active_revision(state(d));bound,ok=bind_review(d,'s',record(),rev);assert ok
    d.update(tid,picture_and_sound_locked=True,picture_lock_filename='mixed_v1.mp4',picture_lock_audio_revision=rev)
    return rev,bound

def test_audio_change_revokes_locks_before_external_call_and_preserves_versions(tmp_path):
    d,store,wb,tid=fixture(tmp_path)
    def check():
        assert state(d)['audio_postproduction']['status']=='mutation_pending'
        assert store.get(tid)['result']['picture_and_sound_locked'] is False
        assert subtitle_error(state(d),store.get(tid)['result'],'picture.mp4')
        assert delivery_error(state(d))
    wb.hook=check
    assert invoke(d,wb,tid)['filename']=='mixed_v1.mp4'
    s=state(d);assert s['audio_postproduction']['status']=='review_required'
    assert s['delivery']['filename']=='old_final.mp4' and s['subtitles']['filename']=='old_caption.mp4'
    assert s['subtitles']['status']=='invalidated_by_soundtrack_change'
    assert len(list(d.capabilities.record_root('s').glob('*.json')))>=2

def test_acknowledged_replay_does_not_replace_or_revoke_new_review(tmp_path):
    d,store,wb,tid=fixture(tmp_path);invoke(d,wb,tid);rev,proof=approve(d,tid)
    invoke(d,wb,tid,call_id='another-model-call')
    assert len(wb.calls)==1 and state(d)['audio_postproduction']['status']=='reviewed'
    assert store.get(tid)['result']['picture_and_sound_locked'] is True

@pytest.mark.parametrize('args',[{**ARGS,'output_filename':'picture.mp4'},{**ARGS,'output_filename':'../escape.mp4'},{**ARGS,'output_filename':'old_final.mp4'},{**ARGS,'filename':'old_subtitles_v2.mp4'}])
def test_invalid_audio_replacement_creates_no_unknown_ledger_or_mutation(tmp_path,args):
    d,store,wb,tid=fixture(tmp_path);r=invoke(d,wb,tid,args)
    assert r['accepted'] is False and len(wb.calls)==0 and not state(d).get('audio_postproduction')
    with d.reliability.db() as db:assert db.execute('select count(*) from operations').fetchone()[0]==0
    assert store.get(tid)['result']['picture_and_sound_locked'] is True

def test_unknown_acceptance_keeps_fail_closed_barrier_without_resubmit(tmp_path):
    d,store,wb,tid=fixture(tmp_path);wb.fail=True
    with pytest.raises(RuntimeError,match='lost'):invoke(d,wb,tid)
    assert state(d)['audio_postproduction']['status']=='mutation_pending'
    wb.fail=False;r=invoke(d,wb,tid,call_id='retry')
    assert r.get('error') and len(wb.calls)==1
    assert subtitle_error(state(d),store.get(tid)['result'],'picture.mp4') and delivery_error(state(d))

def test_stale_and_sampled_reviews_cannot_approve_changed_audio(tmp_path):
    d,store,wb,tid=fixture(tmp_path);invoke(d,wb,tid);rev=active_revision(state(d))
    bound,ok=bind_review(d,'s',record(),None)
    assert not ok and bound['soundtrack_binding']=='stale_or_unmatched'
    assert state(d)['audio_postproduction']['status']=='review_required'
    bound,ok=bind_review(d,'s',record(scope='sampled_frames'),rev)
    assert ok and bound['soundtrack_revision']==rev and state(d)['audio_postproduction']['status']=='review_required'
    _,bound=approve(d,tid)
    assert not subtitle_error(state(d),store.get(tid)['result'],'mixed_v1.mp4')
    assert subtitle_error(state(d),store.get(tid)['result'],'picture.mp4')
    assert delivery_error(state(d))  # Old final remains invalid even with a new sound review.

def test_subtitle_receipt_and_final_review_bind_current_soundtrack(tmp_path):
    d,store,wb,tid=fixture(tmp_path);invoke(d,wb,tid);rev,proof=approve(d,tid)
    args={'filename':'mixed_v1.mp4','cues':[{'start':1,'end':2,'text':'原台词'}]}
    subtitle_complete(d,tid,args,{'filename':'mixed_v1_subtitles_v2_hash.mp4'})
    s=state(d);assert s['subtitles']['audio_revision']==rev
    assert review_revision(s,s['subtitles']['filename'])==rev
    result,ok=bind_review(d,'s',record(s['subtitles']['filename']),rev)
    assert ok and result['soundtrack_revision']==rev


def test_second_mix_and_old_receipt_replay_do_not_revive_old_approval(tmp_path):
    d,store,wb,tid=fixture(tmp_path);invoke(d,wb,tid);rev,_=approve(d,tid)
    args={**ARGS,'output_filename':'mixed_v2.mp4'};invoke(d,wb,tid,args,'second')
    new=active_revision(state(d));assert new!=rev
    old,ok=bind_review(d,'s',record(),rev);assert not ok
    invoke(d,wb,tid,call_id='replay-first')
    assert len(wb.calls)==2 and active_revision(state(d))==new
    assert not store.get(tid)['result']['picture_and_sound_locked']


def test_delivery_validator_rejects_prior_soundtrack_review_even_if_model_rebinds_state(tmp_path):
    d,store,wb,tid=fixture(tmp_path);invoke(d,wb,tid);rev,proof=approve(d,tid)
    original=record();old=d.capabilities.archive_result('s','old-acceptable-film',json.dumps(original))
    p=d.capabilities.project_read('s');d.capabilities.project_write('s',p['revision'],{'delivery':{'filename':'mixed_v1.mp4','audio_revision':rev,'script_revision':'v1','reviews':{k:{'evidence_file':old['path']} for k in ('picture','audio','subtitles','coverage')}}})
    result=d.reliability.check_delivery('s',store.get(tid),[])
    assert not result['passed'] and any('audio 缺少' in v for v in result['gaps'])


def test_pending_user_change_blocks_audio_before_intent(tmp_path):
    d,store,wb,tid=fixture(tmp_path);p=d.capabilities.project_read('s');d.capabilities.project_write('s',p['revision'],{'change_sequence':2,'processed_change_sequence':1,'latest_user_change':'对白改动'})
    r=invoke(d,wb,tid);assert r['accepted'] is False and len(wb.calls)==0 and not state(d).get('audio_postproduction')
