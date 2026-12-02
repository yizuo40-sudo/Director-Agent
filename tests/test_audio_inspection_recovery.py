import asyncio,json
from pathlib import Path
from test_workflow_gaps import reviewed_fixture
from director_v2.audio_inspection_recovery import advance
from director_v2.production_sequence import phase_error

def setup(tmp_path):
 d,store,wb,tid=reviewed_fixture(tmp_path);root=store.get(tid);r=root['result']['shot_reviews']['s0'];old=json.loads(Path(r['evidence_file']).read_text());old.update(kind='host_media_review',scope='sampled_frames',asset_id=r['asset_id'],script_revision=r['script_revision'],scene_asset_id=r['scene_asset_id'],scene_reference_sha256=r['scene_reference_sha256'],contract={'required_dialogue':[]},checks={'picture':'pass','identity':'unknown','coverage':'pass','audio':'unknown','subtitles':'pass','scene_consistency':'pass','continuous_action':'unknown'},audio_evidence={'status':'unavailable','error':'WorkbenchError: Output already exists; pass overwrite:true to replace it.'})
 a=d.capabilities.archive_result('s','actual-old-review',json.dumps(old));new={**r,'evidence_file':a['path'],'evidence_sha256':a['sha256'],'checks':old['checks'],'passed':False};d.update(tid,shot_reviews={**root['result']['shot_reviews'],'s0':new});p=d.capabilities.project_read('s');d.capabilities.project_write('s',p['revision'],{'review_holds':{'s0':{**new,'status':'unknown','requirements':['unresolved identity and continuous action']}}});return d,store,tid,new,old

def audio(d,r,asset=None):
 out={'status':'uncertain','source_asset_id':asset or r['asset_id'],'source_sha256':'actual-test-copy-sha','source_offset_seconds':0,'transcript':'','segments':[],'signal':{'status':'measured','audible':True,'clipped_fraction':0},'audio_quality':'unknown','speaker_identity':'unknown','lip_sync':'unknown'}
 a=d.capabilities.archive_result('s','audio-evidence',json.dumps(out));return {**out,'evidence_file':a['path']}

def test_native_audio_collision_recovery_updates_only_audio_and_retains_full_gate(tmp_path,monkeypatch):
 d,store,tid,r,old=setup(tmp_path);before=Path(r['evidence_file']).read_bytes();out=audio(d,r);calls=[]
 async def transcribe(d,sid,args):calls.append(args);return out
 monkeypatch.setattr('director_v2.audio_review.transcribe',transcribe)
 assert asyncio.run(advance(d,tid));fresh=store.get(tid)['result']['shot_reviews']['s0'];proof=json.loads(Path(fresh['evidence_file']).read_text())
 assert calls==[{'asset_id':r['asset_id']}] and fresh['checks']['audio']=='unknown' and fresh['checks']['identity']=='unknown' and fresh['checks']['continuous_action']=='unknown' and not fresh['passed']
 assert proof['audio_contract_version']=='audio-signal-dialogue-only-v2'
 assert Path(r['evidence_file']).read_bytes()==before and proof['audio_inspection_recovery']['source_review_sha256']==r['evidence_sha256']
 s=d.capabilities.project_read('s')['state'];assert s['review_holds']['s0']['status']=='unknown' and phase_error(s,'create_edit_timeline',store.get(tid)['result']['shot_reviews'])
 assert not asyncio.run(advance(d,tid)) and len(calls)==1

def test_failed_audio_recovery_is_bounded_without_changing_review(tmp_path,monkeypatch):
 d,store,tid,r,old=setup(tmp_path);calls=[]
 async def transcribe(*args):calls.append(1);return {'status':'unknown','reason':'copy hash not reconciled'}
 monkeypatch.setattr('director_v2.audio_review.transcribe',transcribe)
 assert asyncio.run(advance(d,tid)) and not asyncio.run(advance(d,tid));assert len(calls)==1 and store.get(tid)['result']['shot_reviews']['s0']==r

def test_gpu_busy_never_calls_audio_recovery(tmp_path,monkeypatch):
 d,store,tid,r,old=setup(tmp_path)
 async def busy():return True
 async def forbidden(*args):raise AssertionError('GPU busy')
 d.busy=busy;monkeypatch.setattr('director_v2.audio_review.transcribe',forbidden);assert not asyncio.run(advance(d,tid))

def test_audio_from_other_source_cannot_replace_review(tmp_path,monkeypatch):
 d,store,tid,r,old=setup(tmp_path);out=audio(d,r,'wrong-source')
 async def transcribe(*args):return out
 monkeypatch.setattr('director_v2.audio_review.transcribe',transcribe);assert asyncio.run(advance(d,tid)) and store.get(tid)['result']['shot_reviews']['s0']==r

def test_stale_changed_review_is_not_overwritten_on_cpu_return(tmp_path,monkeypatch):
 d,store,tid,r,old=setup(tmp_path);out=audio(d,r)
 async def transcribe(*args):
  root=store.get(tid);d.update(tid,shot_reviews={**root['result']['shot_reviews'],'s0':{**r,'evidence_sha256':'new-concurrent-evidence'}});return out
 monkeypatch.setattr('director_v2.audio_review.transcribe',transcribe);assert asyncio.run(advance(d,tid));assert store.get(tid)['result']['shot_reviews']['s0']['evidence_sha256']=='new-concurrent-evidence'
