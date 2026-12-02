import asyncio,json
from copy import deepcopy
from pathlib import Path
import pytest
from director_v2.production_sequence import phase_error,advance,pipeline_state,raw_video_args,evidence_digest,_targeted_repair_instruction
from director_v2.repair_admission import save_admission,admitted_plan
from director_v2.media_approval import flags,normalize_existing
from test_workflow_gaps import reviewed_fixture

def fixture(tmp_path):
 d,store,wb,tid=reviewed_fixture(tmp_path);p=d.capabilities.project_read('s');state=p['state'];pipe=pipeline_state(state)
 args=raw_video_args(state['shots'][0],state)
 record={'kind':'host_media_review','scope':'sampled_frames','asset_id':pipe['takes']['s0']['asset_id'],'checks':{'picture':'fail','coverage':'pass','identity':'pass','subtitles':'pass','audio':'unknown','scene_consistency':'fail','continuous_action':'unknown'}}
 actual=d.capabilities.archive_result('s','actual-hard-review-fixture',json.dumps(record))
 old=store.get(tid)['result']['shot_reviews']['s0'];review={**old,'passed':False,'hard_failure':True,'checks':record['checks'],'evidence_file':actual['path'],'evidence_sha256':actual['sha256']}
 reviews=store.get(tid)['result']['shot_reviews'];d.update(tid,shot_reviews={**reviews,'s0':review})
 d.capabilities.project_write('s',p['revision'],{'deferred_repairs':{'s0':{**review,'status':'needs_plan_revision'}},'review_holds':{'s0':{**review,'status':'unknown','requirements':['full motion and sound']}}})
 proposal={'schema_valid':True,'ready_for_execution':True,'plan_check':{'accepted':True,'violations':[]},'next_call':{'name':'submit_video','arguments':args},'diagnosis':[{'fact':'Actual daylight at night','cause_hypothesis':'possible omitted scene binding'}]}
 from director_v2.failure_diagnosis import snapshot,VERSION
 proposal.update(problem_assessment={'category':'logic_fault','facts':['Observed daylight conflicts with required night'],'strategy':'bind approved night scene and rereview'},capability_snapshot=snapshot(review,{'submit_video':{}},None,{}),diagnosis_protocol=VERSION)
 archive=d.capabilities.archive_result('s','checked-repair-plan',json.dumps(proposal))
 proposal={**proposal,'checked_evidence_file':archive['path']}
 return d,store,wb,tid,review,proposal

def install(d,review,proposal):
 p=d.capabilities.project_read('s');execution=save_admission(d,'s',p['state'],'s0',review,proposal)
 d.capabilities.project_write('s',p['revision'],{'execution_attempt':execution});return d.capabilities.project_read('s')['state']

def test_only_checked_candidate_admitted_without_clearing_media_or_assembly_hold(tmp_path):
 d,store,wb,tid,review,proposal=fixture(tmp_path);state=install(d,review,proposal);args=proposal['next_call']['arguments'];reviews=store.get(tid)['result']['shot_reviews']
 assert admitted_plan(state,'s0',review,args)
 assert not phase_error(state,'submit_video',reviews,arguments=args)
 assert phase_error(state,'submit_video',reviews) and phase_error(state,'create_edit_timeline',reviews)
 assert phase_error(state,'submit_video',reviews,arguments={**args,'prompt':'Different plot'})
 assert state['deferred_repairs']['s0']['status']=='needs_plan_revision' and state['review_holds']['s0']['status']=='unknown'

def test_exact_prompt_replay_scope_is_bound_through_admission_and_execution_id(tmp_path):
 d,store,wb,tid,review,proposal=fixture(tmp_path);p=d.capabilities.project_read('s')
 scope='materialized-prompt-replay-44-s0'
 execution=save_admission(d,'s',p['state'],'s0',review,proposal,scope_replay_id=scope)
 assert execution['scope_replay_id']==scope
 assert execution['id']=='retake-'+__import__('director_v2.production_sequence',fromlist=['digest']).digest(
     [pipeline_state(p['state'])['plan_id'],'s0',1,scope])
 d.capabilities.project_write('s',p['revision'],{'execution_attempt':execution})
 state=d.capabilities.project_read('s')['state']
 assert admitted_plan(state,'s0',review,proposal['next_call']['arguments'])
 assert admitted_plan(state,'s0',review,proposal['next_call']['arguments'])['checked_evidence_file']==proposal['checked_evidence_file']

def test_prompt_replay_scope_cannot_be_forged_or_candidate_with_h3_negative_text_admitted(tmp_path):
 d,store,wb,tid,review,proposal=fixture(tmp_path);p=d.capabilities.project_read('s')
 with pytest.raises(ValueError,match='exact materialized shot scope'):
  save_admission(d,'s',p['state'],'s0',review,proposal,scope_replay_id='materialized-prompt-replay-44-other')
 bad=json.loads(json.dumps(proposal));bad['next_call']['arguments']['prompt']='Room with no windows.'
 bad['schema_valid']=True
 archived=d.capabilities.archive_result('s','negative-h3-candidate',json.dumps(bad))
 bad['checked_evidence_file']=archived['path']
 # Even a syntactically valid and independently archived plan cannot bypass H3's prompt compiler gate.
 with pytest.raises(ValueError):
  save_admission(d,'s',p['state'],'s0',review,bad)
 state=install(d,review,proposal);execution=deepcopy(state['execution_attempt'])
 execution['scope_replay_id']='materialized-prompt-replay-44-other'
 tampered=deepcopy(state);tampered['execution_attempt']=execution
 assert not admitted_plan(tampered,'s0',review,proposal['next_call']['arguments'])

def test_only_proven_no_asset_replay_reopens_consumed_h3_retry_scope(tmp_path):
 d,store,wb,tid,review,proposal=fixture(tmp_path)
 p=d.capabilities.project_read('s'); state=deepcopy(p['state'])
 plan=pipeline_state(state);take=plan['takes'].pop('s0');plan['takes']['S02']=take
 state['production_pipeline']=plan
 state['script_revision']=2;state['change_sequence']='conversation-44';state['processed_change_sequence']='conversation-44'
 script=state.get('script') or {'text':'locked script fixture'};state['script']=script
 root=Path(d.capabilities.record_root('s'));root.mkdir(parents=True,exist_ok=True)
 source=root/'decision-44.json';source.write_text(json.dumps({'decision_id':44}),encoding='utf-8')
 source_sha=__import__('hashlib').sha256(source.read_bytes()).hexdigest()
 state['user_change_materialization']={'protocol':'user-change-materialization-v1','decision_id':44,
     'source_sha256':source_sha,'source_file':str(source),'script_revision':2,
     'locked_script_sha256':__import__('hashlib').sha256(script['text'].encode()).hexdigest(),
     'active_directed_shot':None,'source_message':'hard_failure applies to S01-S14'}
 review={**review,'shot_id':'S02'};take['asset_id']=review['asset_id']
 evidence=root/'review.json';evidence.write_text(json.dumps(review),encoding='utf-8')
 review['evidence_file']=str(evidence);review['evidence_sha256']=__import__('hashlib').sha256(evidence.read_bytes()).hexdigest()
 rejection={'kind':'reconciled_definitive_workbench_rejection','side_effect_conclusion':'rejected_before_generation',
     'evidence':'Workbench returned HTTP 400 from deterministic H3 prompt compiler validation.',
     'shot_id':'S02','task_id':'task-fixture','session_id':'s','task_event_seq':1}
 reject=root/'rejection.json';reject.write_text(json.dumps(rejection),encoding='utf-8')
 grant={'kind':'checked_retake_admission','asset_id':take['asset_id'],'plan_id':plan['plan_id'],
     'script_revision':2,'review_sha256':review['evidence_sha256'],'attempt_id':'retake-original',
     'scope_replay_id':None,'candidate_arguments':{'prompt':'Plain walls, no windows.'}}
 grant_file=root/'grant.json';grant_file.write_text(json.dumps(grant),encoding='utf-8')
 state['execution_attempt']={'id':'retake-original','shot_id':'S02','scope_replay_id':None,
     'repair_admission_file':str(grant_file),
     'repair_admission_sha256':__import__('hashlib').sha256(grant_file.read_bytes()).hexdigest()}
 pending={'asset_id':take['asset_id'],'plan_id':plan['plan_id'],'script_revision':2,
     'evidence_sha256':review['evidence_sha256'],'h3_prompt_retry_available':True,
     'prompt_rejection_evidence':str(reject),
     'prompt_rejection_evidence_sha256':__import__('hashlib').sha256(reject.read_bytes()).hexdigest()}
 state['deferred_repairs']={'S02':pending};state['candidate_review_queue']={};state['candidate_qc_history']={}
 state['production_pipeline']['pending_candidates']={}
 result={'current_tool':'retake:S02','repair_directive_scope_replay_ids':['materialized-prompt-replay-44-S02'],
     'processed_repair_directive_scopes':[{'decision_id':44,'shot_id':'S02','h3_prompt_retry_used':True}],
     'review_work_queue':[{'shot_id':'S02','asset_id':take['asset_id'],'plan_id':plan['plan_id'],
         'script_revision':2,'evidence_file':str(evidence),'evidence_sha256':review['evidence_sha256']}],
     'shot_reviews':{'S02':review}}
 events=[{'seq':1,'event_type':'failed','detail':{'error':'HTTP 400: compiler rejected'}},
     {'seq':2,'event_type':'failed','detail':{'error':'RuntimeError: result had no assets: None'}}]
 root_task={'task_id':'task-fixture','session_id':'s','error':None,'result':result}
 directive=_targeted_repair_instruction(root_task,'S02',project_state=state,review=review,task_events=events)
 assert directive and directive['scope_compatibility_replay'] is True
 assert directive['scope_compatibility_replay_id']=='materialized-prompt-replay-44-S02'
 state['candidate_review_queue']={'S02':{'generation_attempts':1}}
 assert _targeted_repair_instruction(root_task,'S02',project_state=state,review=review,task_events=events) is None

@pytest.mark.parametrize('mutation',['review_sha','asset','script','attempt','scene_sha','plan_tamper','grant_tamper'])
def test_stale_changed_or_spent_grants_do_not_admit(tmp_path,mutation):
 d,store,wb,tid,review,proposal=fixture(tmp_path);state=install(d,review,proposal);state=deepcopy(state);review=deepcopy(review)
 if mutation=='review_sha':review['evidence_sha256']='bad'
 if mutation=='asset':state['production_pipeline']['takes']['s0']['asset_id']='new-selected'
 if mutation=='script':state['script_revision']='changed'
 if mutation=='attempt':state['production_pipeline']['takes']['s0']['attempt']=3
 if mutation=='scene_sha':
  key=next(iter(state['scene_reference_workflow']['records']));state['scene_reference_workflow']['records'][key]['evidence_sha256']='bad'
 if mutation=='plan_tamper':Path(proposal['checked_evidence_file']).write_text('{"ready_for_execution":true}')
 if mutation=='grant_tamper':Path(state['execution_attempt']['repair_admission_file']).write_text('{}')
 assert not admitted_plan(state,'s0',review,proposal['next_call']['arguments'])

def test_ready_candidate_survives_restart_and_runs_once_without_replanning(tmp_path,monkeypatch):
 d,store,wb,tid,review,proposal=fixture(tmp_path);state=install(d,review,proposal);catalog=asyncio.run(wb.tools())
 async def forbidden(*args):raise AssertionError('Reuse actual checked input; no new model plan')
 monkeypatch.setattr('director_v2.media_review.plan_repair',forbidden)
 assert asyncio.run(advance(d,tid,catalog))
 fresh=d.capabilities.project_read('s')['state'];take=pipeline_state(fresh)['takes']['s0']
 assert len(wb.calls)==4 and take['attempt']==1 and take['asset_id']=='clip1'
 assert fresh['production_pipeline']['pending_candidates']['s0']['asset_id']=='clip4'
 assert fresh['review_holds']['s0']['status']=='unknown' and fresh['deferred_repairs']['s0']['status']=='needs_plan_revision'
 assert store.get(tid)['result']['shot_reviews']['s0']==review
 assert phase_error(fresh,'create_edit_timeline',store.get(tid)['result']['shot_reviews'])

def test_sampled_or_unknown_cannot_be_an_overall_pass_and_old_record_is_preserved(tmp_path):
 record={'kind':'host_media_review','scope':'sampled_frames','asset_id':'actual','checks':{k:'pass' for k in ('picture','coverage','identity','subtitles','audio','scene_consistency')}}
 record['checks']['continuous_action']='unknown'
 assert flags(record)['limited_checks_passed'] and not flags(record)['passed']
 record['scope']='full_media';record['audio_evidence']={'audio_quality':'pass','sound_design':'pass'}
 assert not flags(record)['passed'];record['checks']['continuous_action']='pass';assert flags(record)['passed']
 record['contract']={'required_dialogue':['exact']};assert not flags(record)['passed']
 d,store,wb,tid,review,proposal=fixture(tmp_path)
 actual=d.capabilities.archive_result('s','actual-limited-fixture',json.dumps({**record,'scope':'sampled_frames','asset_id':review['asset_id']}))
 before=store.get(tid)['result']['shot_reviews'];bad={**review,'passed':True,'evidence_file':actual['path'],'evidence_sha256':actual['sha256']}
 bad.pop('approval_schema',None)
 bad.pop('approval_schema',None)
 d.update(tid,shot_reviews={**before,'s0':bad});old=Path(actual['path']).read_bytes()
 assert normalize_existing(d,tid)
 fresh=store.get(tid)['result']['shot_reviews']['s0'];assert not fresh['passed'] and fresh['limited_checks_passed']
 assert Path(actual['path']).read_bytes()==old and not normalize_existing(d,tid)
