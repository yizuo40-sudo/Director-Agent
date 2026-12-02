import asyncio,json,sqlite3,hashlib
from pathlib import Path
import pytest
from director_v2.candidate_safety import stage,compare,ledger,PROGRAM_KEYS,pending_for,promote,final_export_error,probe_file
from director_v2.production_sequence import pipeline_state,phase_error,evidence_digest,advance
from director_v2.autonomous import AutonomousDirector
from test_checked_repair_admission import fixture,install
GOOD={k:'pass' for k in PROGRAM_KEYS}
@pytest.mark.parametrize('old,new,expected',[
 ({'picture':'pass'},{'picture':'fail'},False),
 ({'picture':'pass'},{'picture':'unknown','audio':'pass'},False),
 ({'picture':'fail'},{'picture':'fail'},False),
 ({'picture':'unknown'},{'picture':'unknown'},False),
 ({'picture':'fail','audio':'unknown'},{'picture':'pass','audio':'unknown'},True),
])
def test_comparison_never_counts_unknown_or_replaces_a_tie(old,new,expected):
 assert compare({'checks':old},{'checks':new},GOOD,GOOD)[0] is expected
def test_program_gate_and_overall_approval_cannot_be_traded_for_more_limited_passes():
 assert not compare({'checks':{}},{'checks':{'picture':'pass'}},GOOD,{**GOOD,'decode':'fail'})[0]
 assert not compare({'checks':{}},{'checks':{'picture':'pass'}},GOOD,{**GOOD,'duration':'unknown'})[0]
 assert not compare({'checks':{}},{'checks':{'picture':'pass'}},{},GOOD)[0]
 assert not compare({'passed':True,'checks':{}},{'passed':False,'checks':{'picture':'pass'}},GOOD,GOOD)[0]
def staged(tmp_path,attempt=1):
 d,store,wb,tid,old,proposal=fixture(tmp_path);p=d.capabilities.project_read('s');take=pipeline_state(p['state'])['takes']['s0']
 candidate=stage(d,'s',p,'s0',take,{'id':'new1'},{'assets':[{'id':'new1'}],'job_id':'real-ack-fixture'},attempt)
 return d,store,wb,tid,old,candidate
def test_staging_preserves_old_selection_review_and_immutable_receipts_after_restart(tmp_path):
 d,store,wb,tid,old,pending=staged(tmp_path);s=d.capabilities.project_read('s')['state'];p=pipeline_state(s)
 assert p['takes']['s0']['asset_id']==old['asset_id'] and p['takes']['s0']['attempt']==1
 assert store.get(tid)['result']['shot_reviews']['s0']==old
 assert pending_for(s,'s0')['asset_id']=='new1'
 assert phase_error(s,'register_edit_video',store.get(tid)['result']['shot_reviews'])
 with ledger(d.capabilities) as db:
  assert db.execute('SELECT COUNT(*) FROM entries').fetchone()[0]==1
  with pytest.raises(sqlite3.IntegrityError):db.execute('DELETE FROM entries')
 with pytest.raises(ValueError,match='unreviewed'):stage(d,'s',d.capabilities.project_read('s'),'s0',p['takes']['s0'],{'id':'second'}, {},2)
 def reopened():return d.capabilities.project_read('s')['state']
 assert pending_for(reopened(),'s0')==pending
 assert pending['parent_shot_id']=='s0' and pending['parent_asset_id']==old['asset_id']
 assert pending['review_task_id']==d.capabilities.project_read('s')['state']['candidate_review_queue']['s0']['review_task_id']
def fake_probe(tmp_path,asset):
 file=tmp_path/(asset+'.mp4');file.write_bytes(asset.encode());meta=tmp_path/(asset+'.json');meta.write_text('{}')
 return {'checks':dict(GOOD),'source_path':str(file),'source_sha256':evidence_digest(file),'metadata_path':str(meta),'metadata_sha256':evidence_digest(meta)}
def candidate_review(d,old,checks):
 evidence=d.capabilities.archive_result('s','new-review-fixture',json.dumps({'kind':'host_media_review','scope':'sampled_frames','asset_id':'new1','checks':checks}))
 return {**old,'asset_id':'new1','passed':False,'checks':checks,'evidence_file':evidence['path'],'evidence_sha256':evidence['sha256']}
def test_worse_and_unknown_candidate_is_preserved_without_selection_or_unknown_waiver(tmp_path,monkeypatch):
 d,store,wb,tid,old,pending=staged(tmp_path,3)
 monkeypatch.setattr('director_v2.candidate_safety.probe_file',lambda asset,shot:fake_probe(tmp_path,asset))
 r=candidate_review(d,old,{**old['checks'],'coverage':'fail'})
 out=asyncio.run(promote(d,tid,'s0',r));s=d.capabilities.project_read('s')['state']
 assert not out['promoted'] and s['production_pipeline']['takes']['s0']['asset_id']==old['asset_id']
 assert store.get(tid)['result']['shot_reviews']['s0']==old
 assert s['candidate_review_queue']['s0']['status']=='needs_human_review'
 assert s['review_holds']['s0']['status']=='unknown'
 with ledger(d.capabilities) as db:assert db.execute('SELECT COUNT(*) FROM entries').fetchone()[0]==2
def test_better_limited_candidate_can_move_best_pointer_but_not_overall_approval(tmp_path,monkeypatch):
 d,store,wb,tid,old,pending=staged(tmp_path)
 monkeypatch.setattr('director_v2.candidate_safety.probe_file',lambda asset,shot:fake_probe(tmp_path,asset))
 r=candidate_review(d,old,{**old['checks'],'picture':'pass','scene_consistency':'pass'})
 out=asyncio.run(promote(d,tid,'s0',r));s=d.capabilities.project_read('s')['state'];take=s['production_pipeline']['takes']['s0']
 assert out['promoted'] and take['asset_id']=='new1' and take['previous_assets']==[old['asset_id']]
 assert not store.get(tid)['result']['shot_reviews']['s0']['passed']
 assert s['review_holds']['s0']['status']=='unknown' and phase_error(s,'create_edit_timeline',store.get(tid)['result']['shot_reviews'])
 p=d.capabilities.project_read('s')
 with pytest.raises(ValueError,match='proof|promote'):d.capabilities.project_write('s',p['revision'],{'production_pipeline':{'takes':{'s0':{'asset_id':'bypass'}}}})
def test_unknown_receipt_or_infrastructure_exception_does_not_spend_budget(tmp_path,monkeypatch):
 d,store,wb,tid,old,proposal=fixture(tmp_path);install(d,old,proposal)
 async def broken(*args):raise RuntimeError('GPU process exited: no actual asset receipt')
 d.invoke=broken
 with pytest.raises(RuntimeError):asyncio.run(advance(d,tid,asyncio.run(wb.tools())))
 s=d.capabilities.project_read('s')['state'];assert s['production_pipeline']['takes']['s0'].get('attempt',0)==0
 assert not pending_for(s,'s0')
def test_unknown_candidate_not_automatically_retried_and_other_shots_still_advance(tmp_path,monkeypatch):
 d,store,wb,tid,old,pending=staged(tmp_path,3)
 monkeypatch.setattr('director_v2.candidate_safety.probe_file',lambda asset,shot:fake_probe(tmp_path,asset))
 asyncio.run(promote(d,tid,'s0',candidate_review(d,old,{**old['checks'],'coverage':'fail'})))
 # Another independently actionable shot is not in the waiting queue.
 reviews=store.get(tid)['result']['shot_reviews']
 proof=d.capabilities.archive_result('s','second-hard-failure-fixture',json.dumps({'kind':'host_media_review','asset_id':reviews['s1']['asset_id'],'checks':{'picture':'fail'}}))
 reviews['s1'].update(passed=False,hard_failure=True,evidence_file=proof['path'],evidence_sha256=proof['sha256'],checks={'picture':'fail'},approval_schema='full-media-v1');d.update(tid,shot_reviews=reviews)
 from director_v2.workflow_evidence import review_work_queue
 assert review_work_queue(d.capabilities.project_read('s')['state'],reviews) is None
 calls=[]
 async def planner(*args):calls.append(args);return {'decision':'need_evidence','ready_for_execution':False,'verification':['obtain real evidence']}
 monkeypatch.setattr('director_v2.media_review.plan_repair',planner)
 assert asyncio.run(advance(d,tid,asyncio.run(wb.tools())))
 assert len(calls)==1 and d.capabilities.project_read('s')['state']['deferred_repairs']['s1']['status']=='needs_evidence'
 assert len(wb.calls)==3
def test_native_review_routes_pending_asset_to_comparison_not_selected_review(tmp_path,monkeypatch):
 d,store,wb,tid,old,pending=staged(tmp_path)
 record={'kind':'host_media_review','scope':'sampled_frames','asset_id':'new1','script_revision':'v1','checks':{**old['checks'],'coverage':'fail'},
         'scene_asset_id':old['scene_asset_id'],'scene_reference_sha256':old['scene_reference_sha256']}
 evidence=d.capabilities.archive_result('s','native-review-fixture',json.dumps(record));record['evidence_file']=evidence['path']
 async def reviewed(*args):return record
 monkeypatch.setattr('director_v2.autonomous.review_media',reviewed)
 monkeypatch.setattr('director_v2.candidate_safety.probe_file',lambda asset,shot:fake_probe(tmp_path,asset))
 call={'id':'review-new','function':{'name':'review_media_evidence','arguments':json.dumps({'asset_id':'new1','times':[.1],'reference_ids':['cast1'],'contract':{}})}}
 result=asyncio.run(AutonomousDirector.invoke(d,tid,call,asyncio.run(wb.tools())))
 assert not result['candidate_comparison']['promoted'] and store.get(tid)['result']['shot_reviews']['s0']==old
def test_final_export_requires_exact_full_media_file_after_subtitles(tmp_path):
 d,store,wb,tid,old,proposal=fixture(tmp_path);s=d.capabilities.project_read('s')['state'];r=store.get(tid)['result']
 assert final_export_error(s,r,'final.mp4')
 for key,v in r['shot_reviews'].items():v.update(passed=True,checks={'continuous_action':'pass','scene_consistency':'pass'})
 s['review_holds']={};s['deferred_repairs']={}
 assert final_export_error(s,r,'review_draft_preview.mp4')
 record={'kind':'host_media_review','scope':'full_media','filename':'final.mp4','script_revision':'v1',
 'checks':{k:'pass' for k in ('picture','coverage','audio','continuous_action','subtitles')},'audio_evidence':{'audio_quality':'pass','sound_design':'pass'}}
 proof=d.capabilities.archive_result('s','final-proof-fixture',json.dumps(record))
 r.update(picture_lock_evidence_file=proof['path'],picture_lock_evidence_sha256=proof['sha256'],picture_lock_plan_id=pipeline_state(s)['plan_id'])
 assert final_export_error(s,r,'other.mp4') and final_export_error(s,{**r,'picture_lock_plan_id':'old'},'final.mp4')
 assert final_export_error(s,r,'final.mp4') is None
 Path(proof['path']).write_text('{}');assert final_export_error(s,r,'final.mp4')
def test_subject_focus_skeleton_is_closed_and_every_policy_is_inactive():
 from director_v2.subject_focus import VALUES,strategy
 assert len(VALUES)==4
 for value in VALUES:assert strategy(value)['active'] is False and strategy(value)['reference_assets'] is None
 with pytest.raises(ValueError):strategy('guess-anything')


def test_readonly_candidate_tools_are_session_isolated_and_receipts_append_only(tmp_path):
 from director_v2.candidate_safety import list_entries,read_entry
 from director_v2.capabilities import BY_NAME
 d,store,wb,tid,old,pending=staged(tmp_path)
 assert 'director_candidate_list' in BY_NAME and 'director_candidate_read' in BY_NAME
 records=d.capabilities.call('s','director_candidate_list',{'limit':4})['entries']
 assert len(records)==1 and read_entry(d.capabilities,'s',records[0]['id'])['asset_id']=='new1'
 with pytest.raises(ValueError):d.capabilities.call('other','director_candidate_read',{'id':records[0]['id']})
 p=d.capabilities.project_read('s')
 with pytest.raises(ValueError,match='budget'):d.capabilities.project_write('s',p['revision'],{'production_pipeline':{'takes':{'s0':{'attempt':0}}}})
def test_rejected_candidate_can_be_rereviewed_without_regeneration(tmp_path,monkeypatch):
 d,store,wb,tid,old,pending=staged(tmp_path)
 monkeypatch.setattr('director_v2.candidate_safety.probe_file',lambda asset,shot:fake_probe(tmp_path,asset))
 asyncio.run(promote(d,tid,'s0',candidate_review(d,old,{**old['checks'],'coverage':'fail'})))
 assert not pending_for(d.capabilities.project_read('s')['state'],'s0')
 out=asyncio.run(promote(d,tid,'s0',candidate_review(d,old,{**old['checks'],'picture':'pass','scene_consistency':'pass'})))
 assert out['promoted'] and len(wb.calls)==3
def test_review_draft_is_native_preserves_holds_and_cannot_register_as_final(tmp_path,monkeypatch):
 from director_v2.assembly_sequence import review_draft
 d,store,wb,tid,old,proposal=fixture(tmp_path);before=d.capabilities.project_read('s')
 async def duration(asset):return 5.5
 wb.video_duration=duration;calls=[]
 async def call(name,args):calls.append((name,args));return {'ok':True}
 wb.call=call
 monkeypatch.setattr('director_v2.assembly_sequence.verify_file',lambda name:{'filename':name,'path':str(tmp_path/name),'sha256':'test-draft'})
 args={'output_filename':'review_draft_cpu.mp4'}
 out=asyncio.run(AutonomousDirector.invoke(d,tid,{'id':'draft-test','function':{'name':'create_review_draft','arguments':json.dumps(args)}},asyncio.run(wb.tools())))
 assert out['approved'] is False and out['scope']=='review_draft_not_final' and len(calls)==1
 assert d.capabilities.project_read('s')==before and not store.get(tid)['result'].get('picture_and_sound_locked')
 assert asyncio.run(review_draft(d,tid,args['output_filename']))['approved'] is False and len(calls)==1
 rejected=asyncio.run(AutonomousDirector.invoke(d,tid,{'id':'draft-register','function':{'name':'register_edit_video','arguments':json.dumps({'filename':args['output_filename']})}},asyncio.run(wb.tools())))
 assert rejected.get('accepted') is False and len(calls)==1
def test_partial_draft_receipt_is_not_repeated_after_transport_failure(tmp_path):
 from director_v2.assembly_sequence import review_draft
 d,store,wb,tid,old,proposal=fixture(tmp_path);calls=[]
 async def duration(asset):return 5.5
 async def broken(*args):calls.append(args);raise RuntimeError('HTTP receipt lost')
 wb.video_duration=duration;wb.call=broken
 with pytest.raises(RuntimeError):asyncio.run(review_draft(d,tid,'review_draft_lost.mp4'))
 with pytest.raises(ValueError,match='unknown'):asyncio.run(review_draft(d,tid,'review_draft_lost.mp4'))
 assert len(calls)==1


def test_legacy_selected_asset_is_also_protected_without_migrating_project_state(tmp_path):
 d,store,wb,tid,old,proposal=fixture(tmp_path);p=d.capabilities.project_read('s')
 with pytest.raises(ValueError,match='promote'):d.capabilities.project_write('s',p['revision'],{'production_pipeline':{'takes':{'s0':{'asset_id':'blind-new'}}}})
 assert d.capabilities.project_read('s')==p
