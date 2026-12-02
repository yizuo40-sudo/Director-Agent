import asyncio,json
from types import SimpleNamespace
from director_v2.autonomous import AutonomousDirector
from director_v2.service import DirectorService
from director_v2.task_store import TaskStore
from director_v2.workbench import ToolSpec
from director_v2.production_sequence import advance,phase_error,pipeline_state,CLEAN_FOOTAGE,raw_video_args,evidence_digest,review_matches,bind_approved_character_assets,dialogue_lines_for_shot
from director_v2.production_sequence import scene_sections,scene_issues,normalize_scene

def test_scripted_black_is_edit_transition_not_h3_generation():
    scene={'scene_id':'SC1','seconds':5,'beats':{'B1':'放下电话','B2':'黑屏。'}}
    s={**shot(0),'duration_s':3,'edit_duration_s':3,'scene_id':'SC1','source_beats':['B1']}
    black={'duration_s':2,'edit_duration_s':2,'characters':[],'source_beats':['B2']}
    shots=normalize_scene(scene,[s,black])
    assert len(shots)==1 and shots[0]['edit_after'][0]['duration']==2
    assert not scene_issues(scene,shots,{'cast':[{'asset_id':'cast1'}]})

def test_scene_budgets_come_from_script_ranges():
    parts=scene_sections('### 【场景一】办公室（0:00-0:15）\n**画面**：\n- 放下电话\n**声音**：\n脚步\n### 【场景二】房间（0:15-0:35）\n**画面**（快切）：\n| 1 | 睁眼 | 2s |\n**声音**：闹钟')
    assert [x['seconds'] for x in parts]==[15,20]
    assert parts[0]['beats']=={'B1':'放下电话'}
    assert len(parts[1]['beats'])==1

def test_scene_retry_receives_candidate_and_resume_preserves_done(tmp_path):
    d,store,wb,tid=setup(tmp_path)
    p=d.capabilities.project_read('s')
    text='时长10秒\n### 【场景一】房间（0:00-0:05）\n**画面**：\n- 放下电话\n**声音**：轻响\n### 【场景二】房间（0:05-0:10）\n**画面**：\n- 睁眼\n**声音**：闹钟'
    d.capabilities.project_write('s',p['revision'],{'script':{'text':text},'shots':[]})
    calls=[]
    def model(sid,messages,system,tools,**options):
        request=json.loads(messages[0]['content']);calls.append(request)
        scene=request['scene']['scene_id']
        s={**shot(0),'shot_id':scene+'_01','scene_id':scene,'source_beats':['B1']}
        if len(calls)==1:s['edit_duration_s']=3
        if len(calls)==2:
            assert request['previous_candidate']['shots'][0]['edit_duration_s']==3
            assert request['corrections']
            return {'content':json.dumps({'timing':[{'shot_id':scene+'_01','edit_duration_s':5,'reason':'动作与反应完整'}]})}
        return {'content':json.dumps({'shots':[s]},ensure_ascii=False)}
    d.kernel.director_turn=model
    asyncio.run(advance(d,tid,asyncio.run(wb.tools())))
    assert len(calls)==3
    assert len(store.get(tid)['result']['scene_planning']['scenes'])==2
    p=d.capabilities.project_read('s');d.capabilities.project_write('s',p['revision'],{'shots':[]})
    asyncio.run(advance(d,tid,asyncio.run(wb.tools())))
    assert len(calls)==3

def test_scene_duration_pass_cannot_hide_missing_story_beat():
    scene={'scene_id':'SC1','seconds':5,'beats':{'B1':'接电话','B2':'挂电话'}}
    s={**shot(0),'scene_id':'SC1','source_beats':['B1']}
    issues=scene_issues(scene,[s],{'cast':[{'asset_id':'cast1'}]})
    assert any('遗漏' in issue for issue in issues)

def test_role_names_bind_only_to_current_reviewed_package_assets():
    state={'script_revision':'script-v1','cast':[
        {'name':'Chen Mo','asset_id':'chen-ref','character_package_id':'chen-package','character_review_status':'pass'},
        {'name':'Lao Chen','asset_id':'lao-ref','character_package_id':'lao-package','character_review_status':'pass'}],
        'shots':[{'shot_id':'S01','characters':['Chen Mo','Lao Chen']}]}
    result=bind_approved_character_assets(state)
    assert result[0]['characters']==[
        {'name':'Chen Mo','asset_id':'chen-ref'},
        {'name':'Lao Chen','asset_id':'lao-ref'}]
    state['cast'][1]['character_review_status']='unknown'
    try:
        bind_approved_character_assets(state)
    except ValueError as exc:
        assert 'Lao Chen' in str(exc) and '已验收角色包' in str(exc)
    else:
        raise AssertionError('unreviewed cast asset was bound')


def test_character_reference_hash_is_bound_to_approved_version_and_mismatch_is_rejected(tmp_path):
    from director_v2.approved_references import bind_character_reference_sha
    d,store,wb,tid=setup(tmp_path)
    p=d.capabilities.project_read('s');state=p['state']
    state['cast']=[{'name':'Example Character','asset_id':'cast1','character_package_id':'package-v1','character_review_status':'pass'}]
    d.capabilities.project_write('s',p['revision'],{'cast':state['cast']})
    async def list_assets(name,args):return {'assets':[{'id':'cast1','kind':'image','role':'approved'}]}
    wb.call=list_assets
    args={'character_asset_ids':['cast1']}
    bindings=asyncio.run(bind_character_reference_sha(d,'s',state,args))
    assert bindings[0]['approved_version']=='package-v1'
    saved=d.capabilities.project_read('s')['state']['cast'][0]
    assert saved['approved_reference_sha256']==bindings[0]['sha256']
    assert saved['approved_reference_version']=='package-v1'
    original_image=wb.image
    async def changed(_asset):return b'changed bytes','image/png'
    wb.image=changed
    try:asyncio.run(bind_character_reference_sha(d,'s',state,args))
    except ValueError as exc:assert 'SHA' in str(exc)
    else:raise AssertionError('modified approved reference was accepted')
    wb.image=original_image

def test_video_args_use_verbatim_locked_dialogue_as_shot_lines():
    state={'script_revision':'v1','script':{'text':'**S01**\n陈默推门。\n陈默："你好，我来面试。"\n老陈没抬头："坐。"\n\n**S14**\n镜头拉远。\n墙上字幕"自救"。\n\n## 字幕\n"不把遗憾留给自己"'},
           'cast':[{'name':'Chen Mo','display_name':'陈默','asset_id':'chen-ref'},
                   {'name':'Lao Chen','display_name':'老陈','asset_id':'lao-ref'}],
           'shots':[{'shot_id':'S01','duration_s':5,'prompt_en':'A fixed medium shot.','characters':[
               {'name':'Chen Mo','asset_id':'chen-ref'},{'name':'Lao Chen','asset_id':'lao-ref'}]}]}
    args=raw_video_args(state['shots'][0],state)
    lines=args['shots'][0]['dialogue_lines']
    assert [line['text'] for line in lines]==['你好，我来面试。','坐。']
    assert [line['speaker_id'] for line in lines]==['S1','S2']
    assert all(line['language']=='Chinese' for line in lines)
    assert 'spoken' not in args['soundscape'].lower()
    assert dialogue_lines_for_shot({'shot_id':'S14'},state)==[]

def test_advance_binds_reviewed_cast_without_model_guess(tmp_path):
    d,store,wb,tid=setup(tmp_path)
    p=d.capabilities.project_read('s')
    state=p['state']
    state['cast']=[{'asset_id':'cast1','name':'Example Character','character_package_id':'package1','character_review_status':'pass'}]
    state['shots']=[{**s,'characters':['Example Character']} for s in state['shots']]
    d.capabilities.project_write('s',p['revision'],{'cast':state['cast'],'shots':state['shots']})
    # The planner only supplies role names. The host deterministically binds
    # them to the already reviewed package before scene/video tools can run.
    assert asyncio.run(advance(d,tid,asyncio.run(wb.tools())))
    saved=d.capabilities.project_read('s')['state']['shots']
    assert all(s['characters']==[{'name':'Example Character','asset_id':'cast1'}] for s in saved)
    assert store.get(tid)['result']['current_tool']=='bind_approved_character_assets'
    assert not wb.calls

def shot(i):
    return {'shot_id':f's{i}','scene_id':'office','duration_s':5,'edit_duration_s':5,'continuous_action':True,
            'action':'她完成一个动作','prompt_en':'At night she slowly puts down the phone. Single continuous medium shot.',
            'dialogue':'无','characters':[{'name':'Example Character','asset_id':'cast1'}],'acceptance':'动作完成'}

class WB:
    def __init__(self):self.calls=[]
    async def tools(self):return {'submit_video':ToolSpec('submit_video','video',{'type':'object','properties':{'shots':{'type':'array'},'duration':{'type':'integer'},'character_asset_ids':{'type':'array'}}})}
    async def call(self,name,args):
        self.calls.append((name,args))
        return {'assets':[{'id':f'clip{len(self.calls)}','kind':'video'}],'status':'done'}
    async def image(self,asset_id):return b'approved-image-bytes','image/png'

def setup(tmp_path):
    store=TaskStore(tmp_path/'tasks.db');wb=WB()
    async def busy():return False
    service=DirectorService(store,SimpleNamespace(),wb)
    async def release():pass
    service._release_model_for_render=release
    d=AutonomousDirector(service,asyncio.Lock(),busy)
    state={'script_revision':'v1','script':{'text':'时长15秒'},'cast':[{'asset_id':'cast1','name':'Example Character','character_package_id':'package1','character_review_status':'pass'}],'shots':[shot(i) for i in range(3)]}
    d.capabilities.project_write('s',0,state)
    root=store.create('s','project','先全部首轮，再验收，剪辑和字幕')
    store.transition(root['task_id'],'created','planning',result={'autonomous':True,'goal_kind':'project'})
    from test_scene_reference import verified_fixture
    verified_fixture(d)
    original=d.invoke
    d.review_calls=[]
    async def invoke(tid,call,catalog):
        if call['function']['name']!='review_media_evidence':return await original(tid,call,catalog)
        assert len(wb.calls)==3, 'No content review until every first take exists'
        args=json.loads(call['function']['arguments']);d.review_calls.append(args)
        p=pipeline_state(d.capabilities.project_read('s')['state'])
        key=next(k for k,v in p['takes'].items() if v['asset_id']==args['asset_id'])
        current=store.get(tid)['result'].get('shot_reviews',{})
        evidence=tmp_path/(key+'.json');evidence.write_text('{}')
        from director_v2.scene_reference import reference_for
        scene_ref=reference_for(d.capabilities.project_read('s')['state'],key)
        d.update(tid,shot_reviews={**current,key:{'scene_asset_id':scene_ref['asset_id'],'scene_reference_sha256':scene_ref['evidence_sha256'],'asset_id':args['asset_id'],'plan_id':p['plan_id'],'script_revision':'v1','evidence_file':str(evidence),'evidence_sha256':evidence_digest(evidence),'passed':True,'hard_failure':False}})
        return {'checks':{'picture':'pass'}}
    d.invoke=invoke
    return d,store,wb,root['task_id']

def test_all_first_takes_advance_without_model_and_survive_restart(tmp_path,monkeypatch):
    async def assembly_boundary(*args):return False
    monkeypatch.setattr('director_v2.assembly_sequence.advance',assembly_boundary)
    d,store,wb,tid=setup(tmp_path)
    async def run():
        catalog=await wb.tools()
        for i in range(3):
            assert await advance(d,tid,catalog)
            s=d.capabilities.project_read('s')['state']
            if i<2:assert phase_error(s,'review_media_evidence')
        for _ in range(3):assert await advance(d,tid,catalog)
        assert not await advance(d,tid,catalog)
        assert len(d.review_calls)==3
        assert len(wb.calls)==3
        s=d.capabilities.project_read('s')['state']
        assert pipeline_state(s)['stage']=='review'
        assert not phase_error(s,'review_media_evidence')
        assert phase_error(s,'create_edit_timeline')
        assert phase_error(s,'finish_reviewed_subtitles')
        async def busy():return False
        reopened=AutonomousDirector(d.service,asyncio.Lock(),busy)
        assert not await advance(reopened,tid,catalog)
        assert len(wb.calls)==3
    asyncio.run(run())
    for _,args in wb.calls:
        assert CLEAN_FOOTAGE in args['shots'][0]['forbidden_shortcuts']
        assert 'NO subtitles' in args['shots'][0]['forbidden_shortcuts']
        assert 'Audible' in args['soundscape']


def test_scene_step_five_locks_reference_and_stops_before_old_takes(tmp_path,monkeypatch):
    d,store,wb,tid=setup(tmp_path)
    from test_scene_reference import verified_fixture
    verified_fixture(d)
    p=d.capabilities.project_read('s');state=p['state']
    before=pipeline_state(state)
    d.capabilities.project_write('s',p['revision'],{
        'stage':'scene_reference',
        'scene_retake':{'status':'requested','constraints':'Door north; desk central; camera grid locked.'}})
    root=store.get(tid);store.transition(tid,root['phase'],root['phase'],result={**root['result'],
        'direct_execution':{'start_step':5,'status':'ready','objective':'重拍场景9宫格'}})
    async def ready(*args):return None
    monkeypatch.setattr('director_v2.scene_reference.advance',ready)
    assert asyncio.run(advance(d,tid,asyncio.run(wb.tools())))
    current=d.capabilities.project_read('s')['state']
    assert current['scene_retake']['status']=='locked'
    assert pipeline_state(current)==before
    assert store.get(tid)['phase']=='complete'
    assert not any(name=='submit_video' for name,_ in wb.calls)

def test_plan_change_does_not_reuse_old_takes(tmp_path):
    d,store,wb,tid=setup(tmp_path)
    asyncio.run(advance(d,tid,asyncio.run(wb.tools())))
    p=d.capabilities.project_read('s')
    changed=[shot(i) for i in range(3)];changed[0]['prompt_en']+=' Now she stands up.'
    d.capabilities.project_write('s',p['revision'],{'shots':changed})
    assert not pipeline_state(d.capabilities.project_read('s')['state'])['takes']

def test_structured_planning_never_replays_old_submit_calls(tmp_path):
    d,store,wb,tid=setup(tmp_path)
    p=d.capabilities.project_read('s')
    d.capabilities.project_write('s',p['revision'],{'shots':[]})
    calls=[]
    def model(sid,messages,system,tools,**options):
        calls.append((tools,options,messages))
        assert tools==[] and options['json_mode'] is True
        return {'role':'assistant','content':json.dumps({'shots':[shot(i) for i in range(3)]},ensure_ascii=False)}
    d.kernel.director_turn=model
    asyncio.run(advance(d,tid,asyncio.run(wb.tools())))
    assert len(calls)==1 and not wb.calls
    assert len(d.capabilities.project_read('s')['state']['shots'])==3

def test_subtitles_require_reviewed_first_pass_and_locked_edit(tmp_path):
    d,store,wb,tid=setup(tmp_path)
    async def run():
        for _ in range(3):await advance(d,tid,await wb.tools())
    asyncio.run(run())
    state=d.capabilities.project_read('s')['state']
    p=pipeline_state(state)
    evidence=tmp_path/'evidence.json';evidence.write_text('{}')
    reviews={s['shot_id']:{'passed':True,'checks':{'continuous_action':'pass','scene_consistency':'pass'},'scene_asset_id':__import__('director_v2.scene_reference',fromlist=['reference_for']).reference_for(state,s['shot_id'])['asset_id'],'scene_reference_sha256':__import__('director_v2.scene_reference',fromlist=['reference_for']).reference_for(state,s['shot_id'])['evidence_sha256'],'asset_id':p['takes'][s['shot_id']]['asset_id'],'plan_id':p['plan_id'],'script_revision':'v1','evidence_file':str(evidence),'evidence_sha256':evidence_digest(evidence)} for s in state['shots']}
    assert not phase_error(state,'create_edit_timeline',reviews)
    assert phase_error(state,'finish_reviewed_subtitles',reviews)
    assert not phase_error(state,'finish_reviewed_subtitles',reviews,True)
    reviews['s0']['asset_id']='wrong-video'
    assert phase_error(state,'create_edit_timeline',reviews)
    reviews['s0']['asset_id']=p['takes']['s0']['asset_id']
    evidence.write_text('{"changed":true}')
    assert phase_error(state,'create_edit_timeline',reviews)
