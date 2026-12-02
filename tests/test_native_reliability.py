import asyncio
import hashlib
import json
import shutil
from pathlib import Path
from types import SimpleNamespace
import pytest
from director_v2.capabilities import DirectorCapabilities
from director_v2.reliability import ProductionReliability, verify_file
from director_v2.autonomous import AutonomousDirector
from director_v2.task_store import TaskStore
from director_v2.service import DirectorService
from director_v2.workbench import ToolSpec
from director_v2.postprocess import finish_edit


@pytest.fixture
def reliability(tmp_path):
    cap = DirectorCapabilities(tmp_path, shared_roots=[])
    source = Path(__file__).resolve().parent / "fixtures" / "native_reliability" / "skills"
    for name in ("director-production-handbook", "director-cinema-review"):
        shutil.copytree(source / name, cap.skills / name)
        # Fixture-only trusted-host approvals in tmp_path, never production.
        entry = next(item for item in cap.listing() if item['id'] == 'managed:' + name)
        approval_id = hashlib.sha256(name.encode()).hexdigest()[:32]
        record = {
            'protocol': 'director-skill-approval-v1', 'approval_id': approval_id,
            'decision': 'approved', 'approved_by': 'project-owner', 'skill_id': entry['id'],
            'skill_sha256': entry['sha256'], 'skill_version': entry['version'],
            'approved_at': '2000-01-01T00:00:00+00:00',
            'scope': {'action': 'enable', 'sessions': 'all'},
            'conflict_review': {'status': 'clear', 'unresolved': [], 'note': 'Synthetic fixture only'},
            'files': {p.relative_to(cap.skills / name).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
                      for p in (cap.skills / name).rglob('*.md')},
        }
        approval_root = cap.home / 'director-skill-approvals'
        approval_root.mkdir(exist_ok=True)
        (approval_root / (approval_id + '.json')).write_text(json.dumps(record, ensure_ascii=False), encoding='utf-8')
        cap.manage('enable', name, expected_sha256=entry['sha256'], approval_id=approval_id)
    return ProductionReliability(cap)


def test_recall_contains_current_state_and_actual_skill_text(reliability):
    cap = reliability.capabilities
    cap.project_write("one", 0, {"script_revision": "rev2", "active_jobs": ["job-9"], "selection": ["take-3"]})
    text = reliability.recall("one")
    assert "rev2" in text and "job-9" in text and "take-3" in text
    assert "先建立角色" in text
    assert "rev2" not in reliability.recall("two")
    with reliability.db() as db:
        record = json.loads(db.execute("SELECT record FROM decisions WHERE session_id='one'").fetchone()[0])
    assert len(record["skills"]) == 2 and record["project_revision"] == 1


def test_review_gets_cinema_rules_and_unknown_boundaries(reliability):
    text = reliability.recall("one", review=True)
    assert "Synthetic review handbook" in text and "unknown" in text


def test_unknown_receipt_survives_restart_and_changed_call_id(reliability):
    intent, state, _ = reliability.reserve("s", "root", "submit_video", {"prompt": "a"}, "call1")
    reopened = ProductionReliability(reliability.capabilities)
    assert reopened.reserve("s", "root", "submit_video", {"prompt": "a"}, "call2")[:2] == (intent, "unknown")
    with pytest.raises(RuntimeError, match="回执未知"):
        reopened.reserve("s", "root", "submit_video", {"prompt": "b"}, "call3")
    reopened.acknowledge(intent, {"job_id": "real-job"})
    assert reopened.reserve("s", "root", "submit_video", {"prompt": "a"}, "call4")[2]["job_id"] == "real-job"


def test_definitive_rejection_releases_same_kind_guard_without_retrying_same_intent(reliability):
    args = {"action": "finalize", "handoff_id": "missing-source"}
    intent, state, _ = reliability.reserve("s", "root", "handoff_character_grid", args, "call1")
    assert state == "new"
    rejection = {"error": "Asset not found: 73a1a35286a9"}
    reliability.reject(intent, rejection)

    same_intent, state, saved = reliability.reserve("s", "root", "handoff_character_grid", args, "call2")
    assert same_intent == intent
    assert state == "rejected"
    assert saved == rejection
    next_intent, state, _ = reliability.reserve(
        "s", "root", "handoff_character_grid", {"action": "split", "asset_id": "replacement-grid"}, "call3"
    )
    assert state == "new"
    assert next_intent != intent


def test_plain_text_or_forged_state_cannot_complete(reliability):
    cap = reliability.capabilities
    cap.project_write("s", 0, {"script_revision": "new", "delivery": {"script_revision": "old", "filename": "film.mp4", "reviews": {"audio": {"pass": True}}}})
    result = reliability.check_delivery("s", {"task_id": "root", "result": {}}, [])
    assert not result["passed"]
    assert any("剧本" in gap for gap in result["gaps"])
    assert any("audio" in gap for gap in result["gaps"])


def test_failed_latest_change_cannot_use_old_delivery(reliability):
    cap = reliability.capabilities
    cap.project_write("s", 0, {"change_sequence": 2, "processed_change_sequence": 1})
    result = reliability.check_delivery("s", {"task_id": "root", "result": {"pending_messages": ["change"]}}, [])
    assert "最新修改尚未处理" in result["gaps"] and "仍有未处理用户修改" in result["gaps"]


def make_director(tmp_path):
    store = TaskStore(tmp_path / "tasks.db")
    class WB:
        def __init__(self): self.calls = []
        async def tools(self):
            return {"create_edit_timeline": ToolSpec("create_edit_timeline", "edit", {"type": "object", "properties": {"output_filename": {"type": "string"}}})}
        async def call(self, name, args):
            self.calls.append((name, args))
            return {"filename": args["output_filename"]}
    async def busy(): return False
    wb = WB()
    director = AutonomousDirector(DirectorService(store, SimpleNamespace(), wb), asyncio.Lock(), busy)
    async def choice(*args, **kwargs): return {"role": "assistant", "content": "完成了"}
    director.choice = choice
    return director, store, wb


def test_production_first_text_cannot_drop_goal(tmp_path):
    director, store, _ = make_director(tmp_path)
    reply = asyncio.run(director.begin("s", "请制作第一集完整影片", lambda _: None))
    assert reply.route == "project" and reply.task["result"]["goal_kind"] == "project"
    asyncio.run(director.run(reply.task["task_id"]))
    task = store.get(reply.task["task_id"])
    assert task["phase"] in {"awaiting_system_evidence","failed"}
    assert task["result"].get("workflow_wait",{}).get("owner")=="system" or task["result"].get("blocked")


def test_explicit_scoped_step_skips_understand_planning(tmp_path):
    director, store, _ = make_director(tmp_path)
    async def unexpected_planning(*args, **kwargs):
        raise AssertionError("explicit scoped step must not call model understand/planning")
    director.understand = unexpected_planning
    reply = asyncio.run(director.begin("s", "从第6步视频生成开始，14镜全重拍 S01-S14。", lambda _: None))
    assert reply.route == "project"
    assert reply.task["result"]["direct_execution"]["start_step"] == 6
    assert reply.task["result"]["direct_execution"]["status"] == "preflight"
    assert reply.task["result"]["latest_user_decision"]["execution_mode"] == "direct_step"


def test_pure_discussion_stays_chat(tmp_path):
    director, store, wb = make_director(tmp_path)
    reply = asyncio.run(director.begin("s", "这部电影的节奏应该如何处理？", lambda _: None))
    assert reply.route == "chat" and not store.list("s") and not wb.calls


def test_edit_receipt_reused_across_call_ids(tmp_path):
    director, store, wb = make_director(tmp_path)
    task = store.create("s", "project", "make film")
    store.transition(task["task_id"], "created", "created", result={"autonomous": True})
    async def run():
        catalog = await wb.tools()
        for call_id in ("a", "b"):
            await director.invoke(task["task_id"], {"id": call_id, "function": {"name": "create_edit_timeline", "arguments": '{"output_filename":"film.mp4"}'}}, catalog)
    asyncio.run(run())
    assert len(wb.calls) == 1


def test_pending_change_stops_old_side_effect(tmp_path):
    director, store, wb = make_director(tmp_path)
    task = store.create("s", "project", "make film")
    store.transition(task["task_id"], "created", "created", result={"autonomous": True, "pending_messages": ["change"]})
    async def run():
        return await director.invoke(task["task_id"], {"id": "a", "function": {"name": "create_edit_timeline", "arguments": '{"output_filename":"film.mp4"}'}}, await wb.tools())
    assert asyncio.run(run())["deferred"] and not wb.calls


def test_empty_subtitles_do_not_claim_completion(tmp_path):
    (tmp_path / "film.mp4").write_bytes(b"placeholder")
    with pytest.raises(ValueError, match="字幕为空"):
        finish_edit("film.mp4", [], edit_dir=tmp_path)


def test_double_burn_rejected(tmp_path):
    (tmp_path / "film_subtitles_v2.mp4").write_bytes(b"placeholder")
    with pytest.raises(ValueError, match="再次烧录"):
        finish_edit("film_subtitles_v2.mp4", [{"start": 0, "end": 1, "text": "a"}], edit_dir=tmp_path)


def test_delivery_path_escape_rejected(tmp_path):
    with pytest.raises(ValueError):
        verify_file("../film.mp4", edit_dir=tmp_path)


def test_long_run_after_one_user_turn_keeps_goal_and_last_receipt():
    from director_v2.kernel import HermesKernel
    request = {"role": "user", "content": "继续第一集，人物卡ABC，禁止旁白"}
    history = [request]
    for number in range(80):
        history.extend([{"role": "assistant", "tool_calls": [{"id": str(number), "function": {"name": "preview_asset_video", "arguments": "{}"}}]},
                        {"role": "tool", "tool_call_id": str(number), "content": json.dumps({"visual_analysis": "visible fact " * 300})}])
    archived = []
    def archive():
        archived.append(True)
        return {"path": "full-history.json", "sha256": "hash"}
    result = HermesKernel._director_context(history, "当前剧本v2，作业job9", [], 16000, archive)
    assert archived and request in result
    assert result[-1]["tool_call_id"] == "79"
    assert len(result) < 10
    assert len(history) == 161


def test_rejected_repair_is_not_submitted(reliability):
    args={"prompt":"wrong action"}
    reliability.audit("s", {"rejected_mutation":{"name":"submit_video","arguments":args}})
    with pytest.raises(ValueError, match="一致性检查"):
        reliability.reserve("s","root","submit_video",args,"new-call")


def test_review_keeps_hard_failure_and_audio_unknown(tmp_path):
    from director_v2.media_review import review
    import base64
    director,store,wb=make_director(tmp_path)
    async def call(name,args):
        wb.calls.append((name,args))
        return {"id":"asset", "duration_seconds":2.0, "preview_at_seconds":args['at_seconds'], "_images":[{"data":base64.b64encode(b'actual-frame').decode(),"mime_type":"image/png"}]}
    async def image(asset_id): return b'actual-reference','image/png'
    wb.call,wb.image=call,image
    answers=iter([
        {"checks":{"picture":"pass","identity":"fail","audio":"pass"},
         "findings":[{"requirement":"one mother","priority":"hard","status":"fail","times":[1],"observed":"two mothers"}],
         "decision":"retake"},
        {"next_call":None,"decision":"need_evidence","changes":[]},
        {"accepted":False,"violations":[{"issue":"missing executable change"}]},
        {"next_call":None,"decision":"need_evidence","changes":[]},
        {"accepted":False,"violations":[{"issue":"missing executable change"}]}])
    def turn(*args,**kwargs): return {"content":json.dumps(next(answers))}
    director.kernel.director_turn=turn
    result=asyncio.run(review(director,'s',{'asset_id':'asset','times':[0,1],'reference_ids':['cast'],'contract':{'required_events':['throw']}}))
    assert result['checks']['picture']=='fail'
    assert result['checks']['audio']=='unknown'
    assert not result['repair_plan']['ready_for_execution']
    assert Path(result['evidence_file']).is_file()
    assert all(name=='preview_asset_video' for name,_ in wb.calls)


def test_review_rejects_unordered_or_ambiguous_media(tmp_path):
    from director_v2.media_review import review
    director,_,_=make_director(tmp_path)
    with pytest.raises(ValueError,match='Exactly one'):
        asyncio.run(review(director,'s',{'asset_id':'a','filename':'f','times':[1,0],'reference_ids':[],'contract':{}}))
    with pytest.raises(ValueError,match='chronological'):
        asyncio.run(review(director,'s',{'asset_id':'a','times':[1,0],'reference_ids':[],'contract':{}}))


def test_reasoning_only_when_requested_and_reserves_output(monkeypatch):
    import threading
    from io import BytesIO
    import director_v2.kernel as module
    kernel=object.__new__(module.HermesKernel)
    kernel._lock=threading.RLock()
    kernel._selected_model=lambda sid:'local-test'
    kernel.unload_local_models=lambda **kw:None
    kernel.prepare_text_gpu=lambda:None
    kernel._runtime_context_length=lambda model:32768
    kernel.settings=SimpleNamespace(model_base_url='http://localhost/v1',model_api_key='test')
    sent=[]
    def urlopen(request,**kwargs):
        sent.append(json.loads(request.data))
        return BytesIO(json.dumps({'choices':[{'message':{'role':'assistant','content':'{}'}}]}).encode())
    monkeypatch.setattr(module,'urlopen',urlopen)
    kernel.director_turn('s',[{'role':'user','content':'repair'}],'director',[],thinking=True)
    kernel.director_turn('s',[{'role':'user','content':'status'}],'director',[])
    assert sent[0]['chat_template_kwargs']['enable_thinking'] is True
    assert sent[0]['max_tokens']==8192
    assert sent[1]['chat_template_kwargs']['enable_thinking'] is False
    assert sent[1]['max_tokens']==4096


def test_explicit_new_take_can_follow_acknowledged_take(reliability):
    key,_,_=reliability.reserve('s','r','submit_video',{'prompt':'one'},'call1')
    reliability.acknowledge(key,{'job_id':'job1'})
    reliability.capabilities.project_write('s',0,{'execution_attempt':{'id':'shot1-retake1','reason':'identity defect'}})
    key2,status,_=reliability.reserve('s','r','submit_video',{'prompt':'one'},'call2')
    assert key2 != key and status=='new'


def test_standalone_generation_does_not_claim_episode_quality(tmp_path):
    director,store,_=make_director(tmp_path)
    root=store.create('s','project','generate one video')
    store.transition(root['task_id'],'created','planning',result={'autonomous':True,'goal_kind':'video'})
    child=store.create('s','video','one video',f"project:{root['task_id']}:native:call")
    store.transition(child['task_id'],'created','complete',result={'assets':[{'id':'actual-video'}]})
    asyncio.run(director.run(root['task_id']))
    task=store.get(root['task_id'])
    assert task['phase']=='complete'
    assert task['result']['delivery_validation']['scope']=='requested_asset_generation_not_episode_quality'


def test_actual_asr_duplicate_is_failure_but_uncertain_asr_not_proof():
    from director_v2.audio_review import dialogue_findings
    evidence={'status':'transcribed','transcript':'签了，滚。签了，滚。','segments':[{'start':0,'end':1},{'start':3.24,'end':5.08}]}
    result=dialogue_findings(evidence,{'required_dialogue':{'man':'签了，滚。'}})
    assert result[0]['status']=='fail' and result[0]['times'][1][0]==3.24
    assert not dialogue_findings({**evidence,'status':'uncertain'},{'required_dialogue':{'man':'签了，滚。'}})


def test_audio_runtime_missing_reports_unknown(tmp_path):
    from director_v2.audio_review import transcribe
    director,_,wb=make_director(tmp_path)
    result=asyncio.run(transcribe(director,'s',{'asset_id':'clip'}))
    assert result['status']=='unavailable' and result['audio']=='unknown' and not wb.calls

def test_schema_discovery_preserves_long_user_and_selected_constraints(tmp_path):
    from director_v2.kernel import HermesKernel
    director,store,wb=make_director(tmp_path)
    del director.choice
    original='原剧本不能改字。'*650
    store.save_history('s',[{'role':'user','content':original}])
    director.system=lambda *a:'保留全部用户指令。'*250
    catalog={f'tool{i}':ToolSpec(f'tool{i}','description',{'type':'object','description':'约束说明'*600,'properties':{'n':{'type':'integer','minimum':3,'maximum':8}}}) for i in range(20)}
    sent=[]
    def turn(sid,messages,system,tools,**kw):
        compacted=HermesKernel._director_context(messages,system,tools,32768,lambda:{'path':'saved'})
        sent.append((compacted,tools))
        return {'role':'assistant','tool_calls':[{'id':'load','type':'function','function':{'name':'select_workbench_tools','arguments':'{"names":["tool3"]}'}}]}
    director.kernel.director_turn=turn
    answer=asyncio.run(director.choice('s',catalog))
    assert any(m.get('content')==original for m in sent[-1][0])
    assert sent[-1][1] == [] or 'select_workbench_tools' in [t['function']['name'] for t in sent[-1][1]]
    root=store.create('s','project',original)
    result=asyncio.run(director.invoke(root['task_id'],answer['tool_calls'][0],catalog))
    assert not wb.calls and result['executed'] is False
    director.append('s',answer)
    director.append('s',{'role':'tool','tool_call_id':'load','name':'select_workbench_tools','content':json.dumps(result)})
    asyncio.run(director.choice('s',catalog))
    selected=next(t for t in sent[-1][1] if t['function']['name']=='tool3')
    assert selected['function']['parameters']==catalog['tool3'].input_schema
    assert any(m.get('content')==original for m in sent[-1][0])
    with pytest.raises(ValueError,match='Unknown'):
        director.select_tools({'names':['invented']},catalog)

def test_conversation_remembers_confirmed_not_tentative_and_survives_restart(tmp_path):
    from director_v2.conversation import ConversationMemory
    cap=DirectorCapabilities(tmp_path,shared_roots=[])
    mem=ConversationMemory(ProductionReliability(cap))
    def save(message,status,value):
        d={'intent':'revise','execute':False,'goal_kind':'project','summary':message,'reply':'已记录','updates':[{'key':'角色.女儿.年龄','value':value,'status':status,'quote':message}]}
        return mem.accept('s',message,[],{'content':json.dumps(d,ensure_ascii=False)})
    save('女儿五岁','confirmed','五岁')
    save('如果七岁呢','tentative','七岁')
    assert mem.state('s')['confirmed']['角色.女儿.年龄']['value']=='五岁'
    save('正式改为六岁','confirmed','六岁')
    restored=ConversationMemory(ProductionReliability(cap))
    assert restored.state('s')['confirmed']['角色.女儿.年龄']['value']=='六岁'
    assert not restored.state('s')['tentative'] and not restored.state('other')['confirmed']
    assert cap.project_read('s')['state']['change_sequence'].startswith('conversation-')
    with pytest.raises(ValueError,match='source'):
        mem.accept('s','聊天',[],{'content':json.dumps({'intent':'revise','execute':False,'goal_kind':'project','summary':'x','reply':'x','updates':[{'key':'k','value':'v','status':'confirmed','quote':'没说过'}]})})


def test_question_never_revives_failed_production(tmp_path):
    director,store,_=make_director(tmp_path)
    director.kernel.director_turn=lambda *a,**kw:None
    async def understand(*a):return {'intent':'status','execute':False,'goal_kind':'project','summary':'问进度','reply':'未完成','updates':[]}
    director.understand=understand
    root=store.create('s','project','开始第一集')
    store.transition(root['task_id'],'created','failed',result={'autonomous':True},error='old failure')
    reply=asyncio.run(director.begin('s','现在是什么情况？',lambda _:None))
    assert reply.route=='chat' and store.get(root['task_id'])['phase']=='failed'
    assert len(store.list('s'))==1


def test_explicit_resume_uses_original_task(tmp_path):
    director,store,_=make_director(tmp_path)
    director.kernel.director_turn=lambda *a,**kw:None
    async def understand(*a):return {'intent':'resume','execute':True,'goal_kind':'project','summary':'继续原任务','reply':'继续','updates':[]}
    director.understand=understand
    root=store.create('s','project','开始第一集')
    store.transition(root['task_id'],'created','failed',result={'autonomous':True})
    reply=asyncio.run(director.begin('s','按最新设定继续原任务',lambda _:None))
    assert reply.task['task_id']==root['task_id'] and len(store.list('s'))==1

def test_confirmed_change_must_reach_project_before_media(tmp_path):
    director,store,wb=make_director(tmp_path)
    director.capabilities.project_write('s',0,{'change_sequence':'conversation-2','latest_user_change':{'summary':'六岁'}})
    root=store.create('s','project','制作')
    call={'id':'edit','function':{'name':'create_edit_timeline','arguments':'{"output_filename":"cut.mp4"}'}}
    result=asyncio.run(director.invoke(root['task_id'],call,asyncio.run(wb.tools())))
    assert result['accepted'] is False and not wb.calls
    state=director.capabilities.project_read('s')
    director.capabilities.project_write('s',state['revision'],{'processed_change_sequence':'conversation-2','script_revision':'rev2'})
    result=asyncio.run(director.invoke(root['task_id'],call,asyncio.run(wb.tools())))
    assert result['filename']=='cut.mp4' and len(wb.calls)==1


def test_queued_pause_prevents_next_production(tmp_path):
    director,store,wb=make_director(tmp_path)
    director.kernel.director_turn=lambda *a,**kw:None
    async def understand(*a):return {'intent':'pause','execute':False,'goal_kind':'project','reply':'已暂停','updates':[]}
    director.understand=understand
    root=store.create('s','project','拍第一集')
    store.transition(root['task_id'],'created','planning',result={'autonomous':True,'pending_messages':['先停下']})
    asyncio.run(director.run(root['task_id']))
    assert store.get(root['task_id'])['phase']=='cancelled' and not wb.calls


def test_atomic_history_append_keeps_concurrent_user_and_receipts(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    store=TaskStore(tmp_path/'tasks.db')
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda i:store.append_history('s',{'role':'user' if i%2 else 'assistant','content':str(i)}),range(30)))
    assert {m['content'] for m in store.history('s')}=={str(i) for i in range(30)}

def test_newest_completed_skill_batch_is_paged_without_dropping_user():
    from director_v2.kernel import HermesKernel
    user={'role':'user','content':'完整原剧本要求'*900}
    calls=[{'id':f'c{i}','type':'function','function':{'name':'skills_read','arguments':'{}'}} for i in range(4)]
    messages=[user,{'role':'assistant','content':'','tool_calls':calls}]+[
        {'role':'tool','name':'skills_read','tool_call_id':f'c{i}','content':json.dumps({'path':f'skill{i}.md','text':'本阶段详细规则'*1400},ensure_ascii=False)} for i in range(4)]
    result=HermesKernel._director_context(messages,'宿主规则'*500,[],32768,lambda:{'path':'full-history.json','sha256':'hash'})
    assert user in result
    assert len([m for m in result if m['role']=='tool'])==4
    paged=[json.loads(m['content']) for m in result if m['role']=='tool' and 'full_history_file' in m['content']]
    assert paged and all(p['full_history_file']['path']=='full-history.json' for p in paged)
    assert all('本阶段详细规则'*1400 in m['content'] for m in messages if m['role']=='tool')

def test_oversized_host_context_is_paged_not_user_request(tmp_path):
    from director_v2.kernel import HermesKernel
    director,store,wb=make_director(tmp_path)
    del director.choice
    original='请沿原剧本制作第一集，保留所有人物要求。'*250
    store.append_history('s',{'role':'user','content':original})
    director.system=lambda *a:'不可全部重复注入的规则正文。'*4000
    sent=[]
    def turn(sid,messages,system,tools,**kwargs):
        result=HermesKernel._director_context(messages,system,tools,32768,lambda:{'path':'history.json'})
        sent.append((result,system))
        return {'role':'assistant','content':'读取当前项目'}
    director.kernel.director_turn=turn
    asyncio.run(director.choice('s',asyncio.run(wb.tools())))
    assert any(m.get('content')==original for m in sent[-1][0])
    assert 'full_rules_and_records' in sent[-1][1]


def test_episode_goal_cannot_be_closed_as_single_video(tmp_path):
    from director_v2.conversation import ConversationMemory
    mem=ConversationMemory(ProductionReliability(DirectorCapabilities(tmp_path,shared_roots=[])))
    answer={'intent':'start','execute':True,'goal_kind':'video','summary':'制作第一集','reply':'开始','updates':[]}
    result=mem.accept('s','开始制作第一集',[],{'content':json.dumps(answer,ensure_ascii=False)})
    assert result['goal_kind']=='project'

