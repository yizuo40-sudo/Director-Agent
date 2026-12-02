import asyncio,json,hashlib
from copy import deepcopy
from types import SimpleNamespace
import pytest
from director_v2.repair_context import build,recovery_protocol,VERSION
from director_v2.media_review import plan_repair
from test_review_request_recovery import plan_fixture,proposal

TEXT='### 【场景一 办公室 0:00-0:08】\n清晨自然光\n**画面**\n- 她走入办公室\n**声音**\n轻快脚步'
LOCKED_SCRIPT_TEXT='**场景：面试间，日，内**\n\n*一间 10 平米的房间，一张桌子，两把椅子，没有窗户。日光灯管发出轻微的电流声。*\n\n**S01**\n陈默推门进来。\n\n**S13**\n陈默一个人坐在空房间里。'

def fixture(monkeypatch):
 state={'script':{'text':TEXT},'script_revision':'original','shots':[{'shot_id':'SC1-01','scene_id':'SC1','duration_s':3,'edit_duration_s':3,'continuous_action':True,'action':'她走入办公室','characters':[]}], 'production_pipeline':{'plan_id':'plan','takes':{'SC1-01':{'asset_id':'real','attempt':0}}}}
 from director_v2.production_sequence import pipeline_state
 pipe=pipeline_state(state);pipe['takes']={'SC1-01':{'asset_id':'real','attempt':0,'plan_id':pipe['plan_id']}};state['production_pipeline']=pipe
 ref={'asset_id':'scene-real','image_sha256':'image-sha','evidence_sha256':'scene-sha','contract':{'lighting':'清晨自然光'}}
 monkeypatch.setattr('director_v2.scene_reference.reference_for',lambda s,shot:ref)
 reviewed={'asset_id':'real','script_revision':'original','scene_asset_id':'scene-real','scene_reference_sha256':'scene-sha','contract':{'shot_id':'SC1-01'}}
 d=SimpleNamespace(capabilities=SimpleNamespace(project_read=lambda sid:{'state':state,'revision':1}))
 return d,state,reviewed,ref

def test_actual_context_binds_original_scene_and_source_without_changing_contract(monkeypatch):
 d,state,r,ref=fixture(monkeypatch);original=deepcopy(r)
 source={'task_id':'real-task','job_id':'real-job','tool_args':{'prompt':'wrong night lighting'}}
 context=build(d,'s',r,source)
 assert context['status']=='bound' and context['script_sha256']==hashlib.sha256(TEXT.encode()).hexdigest()
 assert context['original_scene']['text']==TEXT and context['scene_reference']['contract']==ref['contract']
 assert context['source_task_id']=='real-task' and context['source_job_id']=='real-job' and r==original

def test_locked_script_scene_heading_binds_scene_id_and_stops_before_first_shot(monkeypatch):
 state={'script':{'text':LOCKED_SCRIPT_TEXT},'script_revision':2,'shots':[{'shot_id':'S13','scene_id':'SCENE_01'}],
     'production_pipeline':{'plan_id':'plan','takes':{'S13':{'asset_id':'real','plan_id':'plan'}}}}
 from director_v2.production_sequence import pipeline_state
 pipe=pipeline_state(state);pipe['takes']={'S13':{'asset_id':'real','plan_id':pipe['plan_id']}};state['production_pipeline']=pipe
 ref={'asset_id':'scene-real','image_sha256':'image-sha','evidence_sha256':'scene-sha','contract':{'lighting':'冷色日光灯'}}
 monkeypatch.setattr('director_v2.scene_reference.reference_for',lambda s,shot:ref)
 reviewed={'asset_id':'real','script_revision':2,'scene_asset_id':'scene-real','scene_reference_sha256':'scene-sha','contract':{'shot_id':'S13'}}
 d=SimpleNamespace(capabilities=SimpleNamespace(project_read=lambda sid:{'state':state,'revision':84}))
 context=build(d,'s',reviewed,{'task_id':'task','job_id':'job'})
 assert context['status']=='bound'
 assert context['original_scene']=={'scene_id':'SCENE_01','text':'**场景：面试间，日，内**\n\n*一间 10 平米的房间，一张桌子，两把椅子，没有窗户。日光灯管发出轻微的电流声。*','source':'locked_script_scene_heading'}

def test_context_includes_only_hash_bound_actual_scene_review(monkeypatch):
 d,state,r,ref=fixture(monkeypatch)
 ref.update({'evidence_file':'scene-review.json','evidence_sha256':'scene-review-sha'})
 proof={'kind':'scene_reference_review','scope':'actual_nine_grid_image','asset_id':'scene-real',
     'image_sha256':'image-sha','contract':ref['contract'],
     'checks':{k:'pass' for k in ('nine_panel_layout','same_location','spatial_consistency','lighting','required_props','no_people_or_overlays','visual_style_consistency')},
     'panels':[{'panel':i,'observed':f'panel {i}'} for i in range(1,10)],'defects':[]}
 monkeypatch.setattr('director_v2.scene_reference.evidence',lambda path:('scene-review-sha',proof))
 r.update({'scene_asset_id':'scene-real','scene_reference_sha256':'scene-review-sha'})
 context=build(d,'s',r,None)
 assert context['scene_reference_review']['evidence_sha256']=='scene-review-sha'
 assert len(context['scene_reference_review']['panels'])==9
 monkeypatch.setattr('director_v2.scene_reference.evidence',lambda path:('tampered-sha',proof))
 assert build(d,'s',r,None)['scene_reference_review'] is None

@pytest.mark.parametrize('field,value',[('asset_id','other'),('script_revision','changed'),('scene_reference_sha256','changed')])
def test_stale_bindings_never_supply_authoritative_approved_scene(monkeypatch,field,value):
 d,state,r,ref=fixture(monkeypatch);r[field]=value
 c=build(d,'s',r,None);assert c['status']=='incomplete' and c['scene_reference'] is None

def test_both_roles_receive_same_actual_source_scene_and_audio(monkeypatch):
 d,r,calls,audits,archives=plan_fixture(monkeypatch,[{'decision':'need_evidence','next_call':None},{'accepted':True,'violations':[]}])
 context={'protocol':VERSION,'status':'bound','original_scene':{'text':'清晨自然光'},'scene_reference':{'asset_id':'actual-ref'}}
 monkeypatch.setattr('director_v2.repair_context.build',lambda *a:context)
 d.store=SimpleNamespace(list=lambda sid:[{'task_id':'t','result':{'assets':[{'id':'real'}]},'tool_args':{'prompt':'old actual prompt'}}])
 r['audio_evidence']={'lip_sync':'unknown'}
 result=asyncio.run(plan_repair(d,'s',r))
 for key in ('original_generation','repair_context','audio_evidence'):
  a=json.loads(calls[0].split('\n',1)[1]);b=json.loads(calls[1].split('\n',1)[1]);assert a[key]==b[key]
 assert result['repair_context']==context and not result['ready_for_execution']

def test_rejected_null_plan_gets_one_executable_revision(monkeypatch):
 replies=[{'decision':'retake','next_call':None},{'accepted':False,'violations':[{'issue':'missing executable call'}]},proposal(),{'accepted':True,'violations':[]}]
 d,r,calls,audits,archives=plan_fixture(monkeypatch,replies);result=asyncio.run(plan_repair(d,'s',r))
 assert len(calls)==4 and result['ready_for_execution'] and not result['executed'] and len(audits)==1

def test_rejected_null_second_time_stays_held_without_third_planning(monkeypatch):
 no={'accepted':False,'violations':[{'issue':'unresolved'}]};blank={'decision':'retake','next_call':None}
 d,r,calls,audits,archives=plan_fixture(monkeypatch,[deepcopy(blank),deepcopy(no),deepcopy(blank),deepcopy(no)])
 result=asyncio.run(plan_repair(d,'s',r));assert len(calls)==4 and not result['ready_for_execution'] and not result['executed'] and len(audits)==2

def test_legitimate_need_evidence_null_does_not_replan(monkeypatch):
 d,r,calls,audits,archives=plan_fixture(monkeypatch,[{'decision':'need_evidence','next_call':None},{'accepted':True,'violations':[]}]);result=asyncio.run(plan_repair(d,'s',r))
 assert len(calls)==2 and not result['ready_for_execution'] and not audits

def test_recovery_runs_once_only_for_matching_rejected_null_with_new_context(tmp_path,monkeypatch):
 d,state,r,ref=fixture(monkeypatch)
 from director_v2.production_sequence import pipeline_state
 pipe=pipeline_state(state);review={'evidence_sha256':'real-review'}
 p=tmp_path/'plan.json';p.write_text(json.dumps({'next_call':None,'plan_check':{'accepted':False}}))
 pending={'status':'needs_plan_revision','asset_id':'real','plan_id':pipe['plan_id'],'script_revision':'original','evidence_sha256':'real-review','plan_evidence_file':str(p)}
 shot=state['shots'][0]
 assert recovery_protocol(state,shot,review,pending)==VERSION
 assert recovery_protocol(state,shot,review,{**pending,'source_scene_recovery_protocol':VERSION}) is None
 assert recovery_protocol(state,shot,review,{**pending,'evidence_sha256':'stale'}) is None
 p.write_text(json.dumps({'next_call':None,'plan_check':{'accepted':False},'repair_context':{'protocol':VERSION}}));assert recovery_protocol(state,shot,review,pending) is None
 p.write_text(json.dumps({'next_call':{'name':'submit_video'},'plan_check':{'accepted':False}}));assert recovery_protocol(state,shot,review,pending) is None
