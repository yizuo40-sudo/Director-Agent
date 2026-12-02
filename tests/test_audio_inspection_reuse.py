import asyncio,json,hashlib
from pathlib import Path
from test_native_reliability import make_director
from director_v2.audio_inspection import ensure,digest

def fixture(tmp_path):
 d,store,wb=make_director(tmp_path);target=tmp_path/'qa.mp4';args={'asset_id':'real','start_seconds':0};params={'output_filename':target.name,'clips':[{'asset_id':'real','start_seconds':0,'duration_seconds':3}], 'target_resolution':'720p','preserve_source':True,'overwrite':False}
 return d,wb,target,args,params

def attempt(d,value):
 p=d.capabilities.project_read('s');d.capabilities.project_write('s',p['revision'],{'execution_attempt':{'id':value}})

def legacy(d,target,args,params):
 target.write_bytes(b'actual QA fixture output')
 intent,status,_=d.reliability.reserve('s','audio-inspection:'+args['asset_id'],'create_edit_timeline',params,'audio-probe');d.reliability.acknowledge(intent,{'output_file':str(target),'duration_seconds':3})
 a=d.capabilities.archive_result('s','audio-evidence',json.dumps({'source_asset_id':args['asset_id'],'inspection_file':target.name,'source_sha256':digest(target),'source_offset_seconds':0,'audio_quality':'unknown'}))
 return intent,a

def test_exact_legacy_output_reused_across_video_attempt_and_unknown_collision_reconciled(tmp_path):
 d,wb,target,args,params=fixture(tmp_path);old,a=legacy(d,target,args,params);before=target.read_bytes();attempt(d,'different-retake');collision,status,_=d.reliability.reserve('s','audio-inspection:real','create_edit_timeline',params,'audio-probe');assert status=='new'
 r=asyncio.run(ensure(d,'s',args,params,target));assert r['status']=='ready' and r['reused'] and not wb.calls and target.read_bytes()==before
 with d.reliability.db() as db:
  rows=db.execute('SELECT state,result FROM operations WHERE root_id=?',('audio-inspection:real',)).fetchall()
 assert len(rows)==2 and all(row[0]=='acknowledged' for row in rows) and any(json.loads(row[1]).get('reconciled_exact_prior_output') for row in rows)
 attempt(d,'third-retake');r=asyncio.run(ensure(d,'s',args,params,target));assert r['status']=='ready' and not wb.calls

def test_tampered_copy_remains_unknown_without_overwrite_or_new_edit(tmp_path):
 d,wb,target,args,params=fixture(tmp_path);legacy(d,target,args,params);assert asyncio.run(ensure(d,'s',args,params,target))['status']=='ready';target.write_bytes(b'changed bytes')
 r=asyncio.run(ensure(d,'s',args,params,target));assert r['status']=='unknown' and not wb.calls and target.read_bytes()==b'changed bytes'

def test_legacy_receipt_without_actual_hash_evidence_cannot_pass(tmp_path):
 d,wb,target,args,params=fixture(tmp_path);target.write_bytes(b'output');i,_,_=d.reliability.reserve('s','audio-inspection:real','create_edit_timeline',params,'audio-probe');d.reliability.acknowledge(i,{'output_file':str(target)})
 assert asyncio.run(ensure(d,'s',args,params,target))['status']=='unknown' and not wb.calls

def test_other_interval_cannot_reuse_same_filename(tmp_path):
 d,wb,target,args,params=fixture(tmp_path);legacy(d,target,args,params);different={**params,'clips':[{'asset_id':'real','start_seconds':.2,'duration_seconds':2.8}]}
 assert asyncio.run(ensure(d,'s',{**args,'start_seconds':.2},different,target))['status']=='unknown' and not wb.calls

def test_foreign_existing_file_is_preserved_without_reserving_new_mutation(tmp_path):
 d,wb,target,args,params=fixture(tmp_path);target.write_bytes(b'foreign');assert asyncio.run(ensure(d,'s',args,params,target))['status']=='unknown' and not wb.calls
 with d.reliability.db() as db:assert db.execute('SELECT count(*) FROM operations').fetchone()[0]==0

def test_new_copy_records_actual_hash_and_never_enables_overwrite(tmp_path):
 d,wb,target,args,params=fixture(tmp_path)
 async def call(name,p):
  assert name=='create_edit_timeline' and p==params and p['overwrite'] is False;wb.calls.append((name,p));target.write_bytes(b'new actual output');return {'output_file':str(target)}
 wb.call=call;r=asyncio.run(ensure(d,'s',args,params,target));assert r['status']=='ready' and not r['reused'] and r['file_sha256']==digest(target)
 attempt(d,'next-shot');r=asyncio.run(ensure(d,'s',args,params,target));assert r['status']=='ready' and r['reused'] and len(wb.calls)==1

def test_missing_acknowledged_output_gets_one_protected_replacement(tmp_path):
 d,wb,target,args,params=fixture(tmp_path);old,_=legacy(d,target,args,params);target.unlink();attempt(d,'second')
 collision,_,_=d.reliability.reserve('s','audio-inspection:real','create_edit_timeline',params,'audio-probe')
 async def call(name,p):
  assert p['overwrite'] is False and p['output_filename']!=target.name
  new=target.with_name(p['output_filename']);new.write_bytes(b'actual protected replacement');wb.calls.append((name,p));return {'output_file':str(new)}
 wb.call=call;r=asyncio.run(ensure(d,'s',args,params,target));assert r['status']=='ready' and r['prior_receipt_intent']==old and not target.exists() and len(wb.calls)==1
 replacement=target.with_name(r['inspection_file']);assert replacement.is_file()
 attempt(d,'third');again=asyncio.run(ensure(d,'s',args,params,target));assert again['status']=='ready' and again['reused'] and len(wb.calls)==1
 with d.reliability.db() as db:assert db.execute('SELECT state FROM operations WHERE intent=?',(collision,)).fetchone()[0]=='unknown'
 replacement.unlink();assert asyncio.run(ensure(d,'s',args,params,target))['status']=='unknown' and len(wb.calls)==1


def test_unknown_replacement_does_not_retry_after_attempt_changes(tmp_path):
 d,wb,target,args,params=fixture(tmp_path);legacy(d,target,args,params);target.unlink()
 async def call(name,p):wb.calls.append((name,p));raise RuntimeError('receipt lost')
 wb.call=call
 import pytest
 with pytest.raises(RuntimeError):asyncio.run(ensure(d,'s',args,params,target))
 attempt(d,'another-shot');assert asyncio.run(ensure(d,'s',args,params,target))['status']=='unknown' and len(wb.calls)==1


def test_missing_copy_wrong_known_path_cannot_reconstruct(tmp_path):
 d,wb,target,args,params=fixture(tmp_path);i,_,_=d.reliability.reserve('s','audio-inspection:real','create_edit_timeline',params,'audio-probe');d.reliability.acknowledge(i,{'output_file':str(tmp_path/'wrong.mp4')})
 assert asyncio.run(ensure(d,'s',args,params,target))['status']=='unknown' and not wb.calls

def test_unknown_receipt_cannot_retry_without_actual_known_output(tmp_path):
 d,wb,target,args,params=fixture(tmp_path);i,_,_=d.reliability.reserve('s','audio-inspection:real','create_edit_timeline',params,'audio-probe')
 assert asyncio.run(ensure(d,'s',args,params,target))['status']=='unknown' and not wb.calls
 with d.reliability.db() as db:assert db.execute('SELECT state FROM operations WHERE intent=?',(i,)).fetchone()[0]=='unknown'

def test_wrong_output_receipt_keeps_unknown_operation(tmp_path):
 d,wb,target,args,params=fixture(tmp_path)
 async def call(name,p):target.write_bytes(b'output');return {'output_file':str(tmp_path/'other.mp4')}
 wb.call=call;assert asyncio.run(ensure(d,'s',args,params,target))['status']=='unknown'
 with d.reliability.db() as db:assert db.execute('SELECT state FROM operations').fetchone()[0]=='unknown'

def test_generation_attempt_deduplication_remains_version_sensitive(tmp_path):
 d,wb,target,args,params=fixture(tmp_path);attempt(d,'retake-one');i,_,_=d.reliability.reserve('s','video-root','submit_video',{'prompt':'same'},'one');d.reliability.acknowledge(i,{'job_id':'real-old'})
 attempt(d,'retake-two');j,status,_=d.reliability.reserve('s','video-root','submit_video',{'prompt':'same'},'two');assert j!=i and status=='new'
