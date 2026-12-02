import asyncio,json
from pathlib import Path
from director_v2.capabilities import DirectorCapabilities
from director_v2.kernel import HermesKernel
from test_native_reliability import make_director

def test_history_page_excludes_recursive_receipts_and_reads_script_directly(tmp_path):
    p=tmp_path/'history.json'
    script='第一集原剧本，不改台词。'*600
    h=[{'role':'user','content':'按这个剧本制作'}, {'role':'assistant','content':script},
       {'role':'assistant','tool_calls':[{'id':'read'}]},
       {'role':'tool','content':json.dumps({'text':'嵌套工具归档'*90000})}]
    p.write_text(json.dumps(h,ensure_ascii=False),encoding='utf8')
    page=DirectorCapabilities.page(p,length=12000)
    assert page['view']=='conversation_dialogue'
    assert '嵌套工具归档' not in page['text']
    assert page['dialogue_index'][1]['message_index']==1
    exact=DirectorCapabilities.page(p,message_index=1,length=12000)
    assert exact['text']==script and exact['next_offset'] is None
    assert len(json.loads(p.read_text(encoding='utf8')))==4

def test_page_offsets_cover_long_script_without_skipping(tmp_path):
    p=tmp_path/'history.json'; script='原台词'*8000
    p.write_text(json.dumps([{'role':'assistant','content':script}]),encoding='utf8')
    offset=0; parts=[]
    while offset is not None:
        r=DirectorCapabilities.page(p,offset=offset,length=12000,message_index=0)
        parts.append(r['text']);offset=r['next_offset']
    assert ''.join(parts)==script and len(parts)==2

def test_large_completed_batch_fits_and_preserves_protocol_and_user():
    user={'role':'user','content':'沿原剧本制作第一集，不得改写对白。'}
    calls=[{'id':f'c{i}','type':'function','function':{'name':'read_file','arguments':json.dumps({'path':'E:/archive/history.json','offset':i*12000})}} for i in range(32)]
    h=[user,{'role':'assistant','tool_calls':calls}]+[{'role':'tool','tool_call_id':c['id'],'content':json.dumps({'text':'记录'*1500,'path':'E:/archive/history.json','offset':i*12000},ensure_ascii=False)} for i,c in enumerate(calls)]
    r=HermesKernel._director_context(h,'必要规则'*1500,[],32768,lambda:{'path':'full.json','sha256':'abc'})
    assert user in r and len(h)==34
    ids={c['id'] for m in r for c in m.get('tool_calls',[])}
    assert ids=={m['tool_call_id'] for m in r if m['role']=='tool'}
    assert 'c31' in ids and 'full.json' in str(r)

def test_query_loop_stops_instead_of_40_minute_spin(tmp_path):
    director,store,wb=make_director(tmp_path)
    async def query(*args, **kwargs):
        return {'role':'assistant','tool_calls':[{'id':str(len(store.history('s'))),'type':'function','function':{'name':'project_state_read','arguments':'{}'}}]}
    director.choice=query
    root=store.create('s','project','制作第一集')
    store.transition(root['task_id'],'created','planning',result={'autonomous':True})
    asyncio.run(director.run(root['task_id']))
    final=store.get(root['task_id'])
    assert final['phase']=='failed' and '连续16轮' in final['error']
    assert final['result']['read_only_rounds']==16 and not wb.calls

def test_real_failed_history_fits_without_llm():
    p=Path(__file__).resolve().parents[2]/'history.json'
    if not p.exists():return
    h=json.loads(p.read_text(encoding='utf8'))
    r=HermesKernel._director_context(h,'必要规则'*1000,[],32768,lambda:{'path':'actual-history.json'})
    assert any('以确认验收的Example Character' in str(m.get('content')) for m in r)
    ids={c['id'] for m in r for c in m.get('tool_calls',[])}
    assert ids=={m['tool_call_id'] for m in r if m['role']=='tool'}

def test_confirmed_script_is_visible_without_rereading_archive(tmp_path):
    director,store,wb=make_director(tmp_path)
    del director.choice
    script='第一集已确认原文。对白不能改。'*350
    director.capabilities.project_write('s',0,{'script_revision':'ep1','script':{'text':script,'source':{'path':'script.json'}},'cast':[{'character_name':'Example Character','asset_id':'real-id'}]})
    store.append_history('s',{'role':'user','content':'按原剧本制作第一集'})
    def turn(sid,messages,system,tools,**kwargs):
        assert script in system and 'real-id' in system
        assert [t['function']['name'] for t in tools]==['project_state_write']
        assert 'patch保存shots数组' in system
        HermesKernel._director_context(messages,system,tools,32768,lambda:{'path':'history.json'})
        return {'role':'assistant','content':'已直接读取剧本'}
    director.kernel.director_turn=turn
    asyncio.run(director.choice('s',asyncio.run(wb.tools())))

def test_scene_outline_cannot_be_submitted_as_episode_shots():
    from director_v2.shot_planning import validate_plan
    state={'script':{'text':'**时长**：约2分30秒（150秒）'},'shots':[{'shot_id':str(i),'duration_s':d,'action':'快切：多个场景'} for i,d in enumerate([8,12,15,15,15,15,5])]}
    r=validate_plan(state)
    assert not r['passed'] and r['edit_seconds']==85 and r['target_seconds']==150
    assert any('蒙太奇' in x for x in r['issues'])

def test_continuous_shots_and_trimmed_flashback_budget_pass():
    from director_v2.shot_planning import validate_plan
    shots=[{'shot_id':str(i),'scene_id':'s1','duration_s':5,'edit_duration_s':5,'continuous_action':True,'action':'她自然说完一句台词'} for i in range(30)]
    assert validate_plan({'script':{'text':'时长约2分30秒（150秒）'},'shots':shots})['passed']
    shots[0].update(duration_s=3,edit_duration_s=2)
    assert validate_plan({'script':{'text':'时长约2分30秒（150秒）'},'shots':shots})['passed']

def test_latest_large_saved_plan_can_be_archived_without_losing_user():
    user={'role':'user','content':'制作原第一集'}
    h=[user,{'role':'assistant','tool_calls':[{'id':'save','type':'function','function':{'name':'project_state_write','arguments':json.dumps({'shots':'详细镜头'*14000},ensure_ascii=False)}}]}, {'role':'tool','tool_call_id':'save','content':'{"saved":true}'}]
    r=HermesKernel._director_context(h,'当前原剧本'*1500,[],32768,lambda:{'path':'full.json'},8192)
    assert user in r and 'full.json' in str(r)
    assert {c['id'] for m in r for c in m.get('tool_calls',[])}=={m['tool_call_id'] for m in r if m['role']=='tool'}

def test_invalid_plan_blocks_new_video_but_existing_job_can_reconcile(tmp_path):
    from director_v2.workbench import ToolSpec
    director,store,wb=make_director(tmp_path)
    director.capabilities.project_write('s',0,{'script_revision':'ep1','script':{'text':'时长150秒'},'shots':[]})
    root=store.create('s','project','整集制作')
    store.transition(root['task_id'],'created','planning',result={'autonomous':True,'goal_kind':'project'})
    args={'prompt':'first shot'}
    call={'id':'c','function':{'name':'submit_video','arguments':json.dumps(args)}}
    catalog={'submit_video':ToolSpec('submit_video','video',{'type':'object','properties':{'prompt':{'type':'string'}}})}
    result=asyncio.run(director.invoke(root['task_id'],call,catalog))
    assert result['accepted'] is False and not wb.calls
    child=store.create('s','video','old take',f"project:{root['task_id']}:native:old")
    store.transition(child['task_id'],'created','waiting',tool_name='submit_video',tool_args=args,job_id='real-existing-job')
    async def reconcile(*a):return {'reconciled':True,'job_id':'real-existing-job'}
    director._invoke=reconcile
    assert asyncio.run(director.invoke(root['task_id'],call,catalog))['reconciled']

def test_resume_checkpoint_retains_user_and_new_pairs_but_not_failed_read_loop(tmp_path):
    director,store,wb=make_director(tmp_path)
    user={'role':'user','content':'制作第一集，保留原对白'}
    old={'role':'assistant','tool_calls':[{'id':'old','type':'function','function':{'name':'read_file','arguments':'{}'}}]}
    marker={'role':'system','content':'宿主执行检查点：已保存项目版本'}
    new={'role':'assistant','tool_calls':[{'id':'new','type':'function','function':{'name':'project_state_read','arguments':'{}'}}]}
    raw=[user,old,{'role':'tool','tool_call_id':'old','content':'{}'},marker,new,{'role':'tool','tool_call_id':'new','content':'{}'}]
    store.save_history('s',raw)
    result=director.request_history('s')
    assert result[0]==user and marker in result and new in result and old not in result
    assert store.history('s')==raw
    assert {m['tool_call_id'] for m in result if m['role']=='tool'}=={'new'}
