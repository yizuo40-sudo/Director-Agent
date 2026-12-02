import asyncio,json
from copy import deepcopy
import pytest
from director_v2.failure_diagnosis import snapshot,issues,bound_plan,VERSION
from director_v2.media_review import plan_repair
from test_review_request_recovery import plan_fixture,proposal
from test_checked_repair_admission import fixture,install
from director_v2.production_sequence import phase_error,advance,pipeline_state,stale_translated_dialogue_rejection,_targeted_repair_instruction

def test_targeted_user_repair_is_shot_scoped_and_consumed_once():
 task={'result':{'latest_user_decision':{'decision_id':46,'summary':'仅针对 S13 做一次定向修复，其他镜头不动'}}}
 directive=_targeted_repair_instruction(task,'S13')
 assert directive=={'decision_id':46,'shot_id':'S13','summary':'仅针对 S13 做一次定向修复，其他镜头不动'}
 assert _targeted_repair_instruction(task,'S12') is None
 task['result']['processed_repair_directive_ids']=[46]
 assert _targeted_repair_instruction(task,'S13') is None
 task={'result':{'latest_user_decision':{'decision_id':47,'summary':'仅针对S13已记录硬失败生成一个定向候选'}}}
 assert _targeted_repair_instruction(task,'S13')['decision_id']==47
 task={'result':{'latest_user_decision':{'decision_id':48,'summary':'仅针对S01已确认硬失败生成一个最小修正候选'}}}
 assert _targeted_repair_instruction(task,'S01')['decision_id']==48

@pytest.mark.parametrize('summary',["对 S13 和 S14 补拍", "修复 S13 和 S14", "仅检查 S13"])
def test_targeted_repair_requires_one_explicit_repair_scope(summary):
 task={'result':{'latest_user_decision':{'decision_id':8,'summary':summary}}}
 assert _targeted_repair_instruction(task,'S13') is None

def test_tool_schema_is_not_runtime_or_media_competence():
 r={'asset_id':'a','script_revision':'s','evidence_sha256':'sha','checks':{'continuous_action':'unknown','picture':'fail'},'audio_evidence':{'limitations':['ASR cannot establish voice emotion']}}
 original=deepcopy(r);s=snapshot(r,{'submit_video':{}},None,{'status':'incomplete'})
 assert s['runtime_verification']=='unknown' and s['exposed_tools']==['submit_video'] and s['unknown_checks']==['continuous_action']
 assert s['source_receipt_available'] is False and s['audio_limitations']==r['audio_evidence']['limitations'] and r==original

@pytest.mark.parametrize('category',['capability_gap','evidence_gap','uncertain'])
def test_model_acceptance_never_overrides_capability_or_evidence_gap(monkeypatch,category):
 bad=proposal();bad['problem_assessment']={'category':category,'facts':['No dynamic proof or usable repair control'],'strategy':'submit again'}
 yes={'accepted':True,'violations':[]};d,r,calls,audits,_=plan_fixture(monkeypatch,[deepcopy(bad),deepcopy(yes),deepcopy(bad),deepcopy(yes)])
 original=deepcopy(r);out=asyncio.run(plan_repair(d,'s',r))
 assert not out['ready_for_execution'] and not out['executed'] and len(calls)==4 and len(audits)==2 and r==original
 assert out['plan_check']['accepted'] is False and out['capability_snapshot']['unknown_checks']==['audio']
 assert out['diagnosis_protocol']==VERSION

@pytest.mark.parametrize('mode',['missing','attitude','fictional_tool','no_facts','need_evidence_call'])
def test_missing_facts_and_unsupported_calls_stay_unexecutable(mode):
 p=proposal();snap=snapshot({'asset_id':'a'}, {'submit_video':{}},None,{})
 if mode=='missing':p.pop('problem_assessment')
 if mode=='attitude':p['problem_assessment']['category']='lazy'
 if mode=='fictional_tool':p['next_call']['name']='magic_motion_repair'
 if mode=='no_facts':p['problem_assessment']['facts']=[]
 if mode=='need_evidence_call':p['decision']='need_evidence'
 assert issues(p,snap)

@pytest.mark.parametrize('mutation',['legacy','asset','review_sha','category'])
def test_archived_admission_cannot_bypass_new_diagnosis(tmp_path,mutation):
 d,store,wb,tid,review,p=fixture(tmp_path)
 from director_v2.repair_admission import save_admission
 if mutation=='legacy':p.pop('diagnosis_protocol')
 if mutation=='asset':p['capability_snapshot']['asset_id']='other'
 if mutation=='review_sha':p['capability_snapshot']['review_evidence_sha256']='stale'
 if mutation=='category':p['problem_assessment']['category']='capability_gap'
 archived=d.capabilities.archive_result('s','invalid-capability-plan',json.dumps(p));p['checked_evidence_file']=archived['path']
 with pytest.raises(ValueError,match='shot/plan/evidence-bound diagnosis'):save_admission(d,'s',d.capabilities.project_read('s')['state'],'s0',review,p)


def test_capability_hold_skips_repeat_planning_and_keeps_delivery_blocked(tmp_path,monkeypatch):
 d,store,wb,tid,review,p=fixture(tmp_path);state=d.capabilities.project_read('s')
 d.capabilities.project_write('s',state['revision'],{'deferred_repairs':{'s0':{**review,'status':'needs_capability','problem_assessment':{'category':'capability_gap','facts':['No tested local repair adapter'],'strategy':'validate adapter before repair'}}},'execution_attempt':{'shot_id':'s0'}})
 async def forbidden(*args):raise AssertionError('Do not replan or submit a held capability gap')
 monkeypatch.setattr('director_v2.media_review.plan_repair',forbidden)
 before=deepcopy(d.capabilities.project_read('s')['state']);calls=len(wb.calls)
 asyncio.run(advance(d,tid,asyncio.run(wb.tools())))
 after=d.capabilities.project_read('s')['state']
 assert len(wb.calls)==calls and after['review_holds']==before['review_holds'] and after['production_pipeline']['takes']==before['production_pipeline']['takes']
 assert phase_error(after,'submit_video',store.get(tid)['result']['shot_reviews'],arguments=p['next_call']['arguments'])
 assert phase_error(after,'create_edit_timeline',store.get(tid)['result']['shot_reviews'])


def test_safe_need_evidence_hold_does_not_require_invented_diagnosis():
 assert issues({'decision':'need_evidence','next_call':None},snapshot({}, {},None,{}))==[]

def test_only_archived_old_translation_mismatch_reopens_repair_planning(tmp_path):
 old=tmp_path/'old.json';old.write_text(json.dumps({'decision':'retake','schema_valid':False,
  'execution_error':'合同对白未保留在生成参数: translated contract versus source dialogue_lines'}),encoding='utf-8')
 assert stale_translated_dialogue_rejection({'plan_evidence_file':str(old)}) is True
 other=tmp_path/'other.json';other.write_text(json.dumps({'decision':'retake','schema_valid':False,
  'execution_error':'API schema mismatch'}),encoding='utf-8')
 assert stale_translated_dialogue_rejection({'plan_evidence_file':str(other)}) is False
 assert stale_translated_dialogue_rejection({'plan_evidence_file':str(tmp_path/'missing.json')}) is False
