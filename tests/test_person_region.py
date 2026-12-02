import json,subprocess
from copy import deepcopy
import pytest
from director_v2.capabilities import DirectorCapabilities,TOOLS
from director_v2.production_sequence import pipeline_state
from director_v2.motion_window import digest,UNKNOWN
from director_v2.postprocess import DEFAULT_FFMPEG
import director_v2.person_region as person
@pytest.fixture
def case(tmp_path,monkeypatch):
 assets=tmp_path/'assets';assets.mkdir();ident='abcdef123456'
 subprocess.run([str(DEFAULT_FFMPEG),'-v','error','-f','lavfi','-i','testsrc2=size=128x96:rate=24','-t','1','-c:v','libx264',str(assets/(ident+'.mp4'))],check=True)
 (assets/(ident+'.json')).write_text(json.dumps({'id':ident,'kind':'video','file':ident+'.mp4'}))
 monkeypatch.setenv('DIRECTOR_V2_ASSET_DIR',str(assets))
 cap=DirectorCapabilities(tmp_path/'home',[]);s={'script_revision':'v1','shots':[{'shot_id':'S1','action':'original'}],'review_holds':{'S1':{'status':'unknown'}}}
 plan=pipeline_state(s)['plan_id'];s['production_pipeline']={'plan_id':plan,'takes':{'S1':{'asset_id':ident,'plan_id':plan}}};cap.project_write('s',0,s)
 return cap,{'shot_id':'S1','asset_id':ident,'first_frame':0,'frame_count':2}
def test_real_native_cpu_negative_is_not_absence_or_quality_pass(case):
 cap,args=case;before=deepcopy(cap.project_read('s'));r=cap.call('s','prepare_person_regions',args)
 assert r['checks']==UNKNOWN and not r['overall_passed'] and not r['media_approval_changed'] and r['unique_people_count'] is None
 m=r['measurement'];assert not m['gpu_initialized'] and not m['production_gate_enabled'] and m['parameters']['device']=='cpu'
 assert [f['frame_index'] for f in m['frames']]==[0,1] and m['frames'][1]['timestamp']==pytest.approx(1/24)
 assert all(not f['person_boxes'] for f in m['frames'])
 assert digest(r['evidence_file'])==r['evidence_sha256'] and cap.project_read('s')==before
 assert any(t['function']['name']=='prepare_person_regions' for t in TOOLS)
@pytest.mark.parametrize('fault',['foreign_asset','count','roi','path','threshold'])
def test_reject_unbound_or_policy_override(case,fault):
 cap,a=case
 if fault=='foreign_asset':a['asset_id']='12345678'
 elif fault=='count':a['frame_count']=13
 elif fault=='roi':a['roi']=[0,0,30,30]
 elif fault=='path':a['path']='C:/unrelated.mp4'
 else:a['conf']=.01
 before=deepcopy(cap.project_read('s'))
 with pytest.raises(ValueError):cap.call('s','prepare_person_regions',a)
 assert cap.project_read('s')==before
@pytest.mark.parametrize('fault',['source','pixel','timestamp','gpu','pass','census','box_area'])
def test_reject_corrupt_or_overclaiming_receipt(case,monkeypatch,fault):
 cap,a=case;native_run=person.subprocess.run
 def corrupt(*args,**kw):
  proc=native_run(*args,**kw)
  if 'person_region_worker.py' not in str(args[0]):return proc
  r=json.loads(proc.stdout)
  if fault=='source':r['source_sha256']='0'*64
  elif fault=='pixel':r['frames'][0]['preview_sha256']='0'*64
  elif fault=='timestamp':r['frames'][0]['timestamp']=1
  elif fault=='gpu':r['gpu_initialized']=True
  elif fault=='pass':r['checks']['identity']='pass'
  elif fault=='census':r['unique_people_count']=0
  else:r['frames'][0]['person_boxes']=[{'xyxy':[0,0,10,10],'confidence':.8,'clipped_box_area_ratio':.9}]
  proc.stdout=json.dumps(r);return proc
 monkeypatch.setattr(person.subprocess,'run',corrupt)
 before=deepcopy(cap.project_read('s'))
 with pytest.raises(ValueError):cap.call('s','prepare_person_regions',a)
 assert cap.project_read('s')==before
