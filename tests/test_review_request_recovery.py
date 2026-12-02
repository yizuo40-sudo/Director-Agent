import asyncio,json
from types import SimpleNamespace
import pytest
from director_v2.media_review import evidence_json_turn,plan_repair,_dialogue_integrity_error,_pin_source_dialogue

def make_director(turn):
    archives=[]
    async def busy():return False
    def archive(*args):archives.append(args);return {'path':'actual-archive','sha256':'actual-sha'}
    return SimpleNamespace(busy=busy,model_lock=asyncio.Lock(),kernel=SimpleNamespace(director_turn=turn),capabilities=SimpleNamespace(archive_result=archive)),archives

def test_one_repeat_fallback_preserves_authoritative_input_and_unknown():
    calls=[];messages=[{'role':'user','content':'unchanged actual contract, media evidence, no approval'}]
    def turn(sid,conversation,context,tools,**options):
        calls.append((conversation,context,options))
        if options['thinking']:raise RuntimeError('HTTP500 prediction aborted, token repeat limit reached')
        return {'content':json.dumps({'decision':'need_evidence','checks':{'coverage':'unknown'}})}
    d,archives=make_director(turn);result=asyncio.run(evidence_json_turn(d,'s',messages,'same standard',thinking=True,output_tokens=321))
    assert [c[2]['thinking'] for c in calls]==[True,False]
    assert all(c[0]==messages and c[1]=='same standard' and c[2]['json_mode'] is True and c[2]['output_tokens']==321 for c in calls)
    assert result['checks']['coverage']=='unknown' and len(archives)==1

def test_repeat_fallback_is_bounded_and_other_errors_propagate():
    for error,expected in [('prediction aborted, token repeat limit reached',[True,False]),('HTTP500 out of memory',[True])]:
        calls=[]
        def turn(*args,**options):calls.append(options['thinking']);raise RuntimeError(error)
        d,archives=make_director(turn)
        with pytest.raises(RuntimeError):asyncio.run(evidence_json_turn(d,'s',[{'role':'user','content':'evidence'}],'contract',thinking=True))
        assert calls==expected

def test_planner_and_critic_receive_actual_signal_and_tool_schema(monkeypatch):
    import director_v2.media_review as module
    calls=[];call_options=[]
    async def request(d,sid,messages,context,**options):
        calls.append(messages[0]['content'])
        call_options.append(options)
        return {'decision':'need_evidence','next_call':None} if len(calls)==1 else {'accepted':True,'violations':[]}
    monkeypatch.setattr(module,'evidence_json_turn',request)
    async def catalog():return {'submit_video':SimpleNamespace(description='actual tool',input_schema={'type':'object','properties':{'duration':{'type':'integer','minimum':5}}})}
    d,archives=make_director(None);d.store=SimpleNamespace(list=lambda sid:[]);d.workbench=SimpleNamespace(tools=catalog)
    reviewed={'asset_id':'real','contract':{'duration_s':3,'required_dialogue':[]},'observations':[],'findings':[],'checks':{'audio':'unknown'},'audio_evidence':{'signal':{'status':'measured','rms_dbfs':-55,'decoded_samples':49000},'speaker_identity':'unknown','lip_sync':'unknown','evidence_file':'actual-audio-evidence'}}
    user_direction='针对 S13 静置手机，不做手持动作；提示明确 visible tears 与 flat shadowless light。'
    result=asyncio.run(plan_repair(d,'s',reviewed,user_repair_instruction=user_direction))
    assert '"rms_dbfs": -55' in calls[0] and '"lip_sync": "unknown"' in calls[0]
    assert user_direction in calls[0]
    assert '"minimum": 5' in calls[1] and '"duration_s": 3' in calls[1]
    assert [item['thinking'] for item in call_options]==[False,False]
    assert [item['output_tokens'] for item in call_options]==[2400,1000]
    assert result['ready_for_execution'] is False and result['executed'] is False

def plan_fixture(monkeypatch,replies,dialogue=None):
    import director_v2.media_review as module
    calls=[];audits=[]
    async def request(d,sid,messages,context,**options):
        calls.append(messages[0]['content']);return replies[len(calls)-1]
    monkeypatch.setattr(module,'evidence_json_turn',request)
    async def catalog():return {'submit_video':SimpleNamespace(description='actual tool',input_schema={'type':'object','properties':{'duration':{'type':'integer','minimum':5},'soundscape':{'type':'string'}},'required':['duration','soundscape']})}
    d,archives=make_director(None);d.store=SimpleNamespace(list=lambda sid:[]);d.workbench=SimpleNamespace(tools=catalog);d.reliability=SimpleNamespace(audit=lambda sid,record:audits.append(record))
    reviewed={'asset_id':'real','contract':{'duration_s':3,'required_dialogue':dialogue or []},'observations':[],'findings':[{'status':'fail','expected':'source no captions'}],'checks':{'audio':'unknown'}}
    return d,reviewed,calls,audits,archives

def proposal(sound='exact original sound',duration=5):return {'problem_assessment':{'category':'logic_fault','facts':['source no captions requirement conflicts with generated captions'],'strategy':'remove caption instructions and verify original requirement'},'decision':'retake','next_call':{'name':'submit_video','arguments':{'duration':duration,'soundscape':sound}}}

def test_rejected_plan_gets_one_revision_and_independent_schema_check(monkeypatch):
    replies=[proposal('generic speech'),{'accepted':False,'violations':[{'issue':'missing dialogue','required_change':'keep exact 台词'}],'next_step':'把剧情保留说明写入 edit_notes'},proposal('spoken only 台词'),{'accepted':True,'violations':[]}]
    d,reviewed,calls,audits,archives=plan_fixture(monkeypatch,replies,['台词']);result=asyncio.run(plan_repair(d,'s',reviewed))
    assert len(calls)==4 and result['ready_for_execution'] is True and result['executed'] is False
    assert result['next_call']['arguments']['soundscape']=='spoken only 台词' and len(audits)==1
    assert 'authoritative_request' in calls[2] and 'missing dialogue' in calls[2] and '"minimum": 5' in calls[3]
    assert '逐条落实rejection.violations中的每个required_change' in calls[2]
    assert 'keep exact 台词' in calls[2] and '把剧情保留说明写入 edit_notes' in calls[2]
    assert result['revision_history'][0]['schema_error'] and len(archives)==4

def test_second_rejection_stays_unexecutable_without_third_proposal(monkeypatch):
    no={'accepted':False,'violations':[{'issue':'required action missing'}]}
    d,reviewed,calls,audits,_=plan_fixture(monkeypatch,[proposal(),no,proposal(),no]);result=asyncio.run(plan_repair(d,'s',reviewed))
    assert len(calls)==4 and result['ready_for_execution'] is False and len(audits)==2 and result['executed'] is False

def test_translated_review_dialogue_uses_exact_locked_source_lines_for_retake_integrity():
    source={'shots':[{'dialogue_lines':[
        {'speaker_id':'S2','language':'Chinese','text':'35 岁，之前在XX科技做 P7。'},
        {'speaker_id':'S1','language':'Chinese','text':'对，主动寻求新挑战。'}]}]}
    candidate={'shots':[{'dialogue_lines':[
        {'speaker_id':'S2','language':'Chinese','text':'35 岁，之前在XX科技做 P7。'},
        {'speaker_id':'S1','language':'Chinese','text':'对，主动寻求新挑战。'}]}]}
    translated=['Lao Chen: "35 years old, previously P7 at XX Tech." Chen Mo: "Yes, actively seeking new challenges."']
    assert _dialogue_integrity_error(translated,source,candidate) is None
    omitted={'shots':[{'dialogue_lines':candidate['shots'][0]['dialogue_lines'][:1]}]}
    assert '未逐字保留' in _dialogue_integrity_error(translated,source,omitted)
    assert '无原生对白来源可核' in _dialogue_integrity_error(translated,{},candidate)

def test_host_pins_exact_dialogue_source_and_refuses_ambiguous_restructure():
    source={'shots':[{'dialogue_lines':[{'speaker_id':'S2','text':'含原始引号“原话”'}]}]}
    candidate={'shots':[{'dialogue_lines':[{'speaker_id':'S2','text':'含被改写的引号"原话"'}]}]}
    assert _pin_source_dialogue(source,candidate)==1
    assert candidate['shots'][0]['dialogue_lines']==source['shots'][0]['dialogue_lines']
    assert _dialogue_integrity_error(['English review paraphrase'],source,candidate) is None
    split={'shots':[{'dialogue_lines':[]},{'dialogue_lines':[]}]}
    assert _pin_source_dialogue(source,split) is None

def test_model_acceptance_cannot_override_missing_dialogue_or_actual_schema(monkeypatch):
    yes={'accepted':True,'violations':[]}
    for bad in (proposal('generic speech'),proposal('台词',duration=3)):
        d,reviewed,calls,audits,_=plan_fixture(monkeypatch,[bad,yes,bad,yes],['台词']);result=asyncio.run(plan_repair(d,'s',reviewed))
        assert result['ready_for_execution'] is False and result.get('execution_error') and len(calls)==4 and result['executed'] is False
