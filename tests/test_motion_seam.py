import json,subprocess
from copy import deepcopy
from pathlib import Path
import pytest
from director_v2.capabilities import DirectorCapabilities,TOOLS
from director_v2.production_sequence import pipeline_state
from director_v2.motion_window import digest,UNKNOWN
from director_v2.postprocess import DEFAULT_FFMPEG
@pytest.fixture
def case(tmp_path,monkeypatch):
 assets=tmp_path/'assets';assets.mkdir();ident='abcdef123456'
 subprocess.run([str(DEFAULT_FFMPEG),'-v','error','-f','lavfi','-i','testsrc2=size=128x96:rate=24','-t','2','-c:v','libx264',str(assets/(ident+'.mp4'))],check=True)
 (assets/(ident+'.json')).write_text(json.dumps({'id':ident,'kind':'video','file':ident+'.mp4'}))
 monkeypatch.setenv('DIRECTOR_V2_ASSET_DIR',str(assets))
 cap=DirectorCapabilities(tmp_path/'home',[]);s={'script_revision':'v1','shots':[{'shot_id':'S1','action':'original'}],'review_holds':{'S1':{'status':'unknown'}}}
 plan=pipeline_state(s)['plan_id'];s['production_pipeline']={'plan_id':plan,'takes':{'S1':{'asset_id':ident,'plan_id':plan}}};cap.project_write('s',0,s)
 left={'shot_id':'S1','asset_id':ident,'first_frame':12,'frame_count':12}
 return cap,{'left':left,'right':{**left,'first_frame':24}},assets
def test_actual_native_cpu_seam_and_immutable_gates(case):
 cap,args,_=case;before=deepcopy(cap.project_read('s'))
 result=cap.call('s','prepare_motion_seam',args)
 assert result['checks']==UNKNOWN and not result['overall_passed'] and not result['media_approval_changed']
 assert result['left']['frames'][-1]['timestamp']==pytest.approx(23/24)
 assert result['right']['frames'][0]['timestamp']==pytest.approx(1)
 assert result['metrics']['timestamp_method'].startswith('actual decoded PTS')
 assert result['metrics']['continuous_action']=='unknown' and not result['metrics']['production_gate_enabled']
 assert digest(result['evidence_file'])==result['evidence_sha256'] and cap.project_read('s')==before
 assert cap.call('s','prepare_motion_seam',args)['left']['reused']
 assert any(t['function']['name']=='prepare_motion_seam' for t in TOOLS)
@pytest.mark.parametrize('fault',['foreign_asset','gap','reverse','roi','unbounded','arbitrary_path'])
def test_native_seam_rejects_unbound_or_mismatched_evidence(case,fault):
 cap,a,_=case
 if fault=='foreign_asset':a['right']['asset_id']='12345678'
 elif fault=='gap':a['right']['first_frame']=25
 elif fault=='reverse':a['left'],a['right']=a['right'],a['left']
 elif fault=='roi':a['right']['roi']=[0,0,80,70]
 elif fault=='unbounded':a['left']['frame_count']=13
 else:a['right']['path']='C:/unrelated.mp4'
 before=deepcopy(cap.project_read('s'))
 with pytest.raises(ValueError):cap.call('s','prepare_motion_seam',a)
 assert cap.project_read('s')==before
