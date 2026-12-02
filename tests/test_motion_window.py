import asyncio,json,subprocess
from pathlib import Path
from types import SimpleNamespace
from copy import deepcopy
import pytest
from director_v2.capabilities import DirectorCapabilities
from director_v2.production_sequence import pipeline_state
from director_v2.motion_window import prepare,observe,digest,UNKNOWN
from director_v2.postprocess import DEFAULT_FFMPEG
@pytest.fixture
def case(tmp_path,monkeypatch):
 a=tmp_path/'assets';a.mkdir();ident='abcdef123456'
 subprocess.run([str(DEFAULT_FFMPEG),'-hide_banner','-loglevel','error','-f','lavfi','-i','testsrc2=size=128x96:rate=12','-t','2','-c:v','libx264','-pix_fmt','yuv420p',str(a/(ident+'.mp4'))],check=True)
 (a/(ident+'.json')).write_text(json.dumps({'id':ident,'file':ident+'.mp4','kind':'video','role':'candidate'}));monkeypatch.setenv('DIRECTOR_V2_ASSET_DIR',str(a))
 c=DirectorCapabilities(tmp_path/'home',[]);s={'script_revision':'v1','shots':[{'shot_id':'S1','action':'original'}],'review_holds':{'S1':{'status':'unknown'}}};p=pipeline_state(s)['plan_id'];s['production_pipeline']={'plan_id':p,'takes':{'S1':{'asset_id':ident,'plan_id':p}}};c.project_write('s',0,s)
 return c,a,{'shot_id':'S1','asset_id':ident,'first_frame':4,'frame_count':8,'roi':[20,20,80,70]}
def test_real_cpu_order_pts_reuse_and_gates(case):
 c,_,a=case;b=deepcopy(c.project_read('s'));r=c.call('s','prepare_motion_window',a)
 assert [f['frame_index'] for f in r['frames']]==list(range(4,12)) and [f['timestamp'] for f in r['frames']]==pytest.approx([i/12 for i in range(4,12)])
 assert r['source_resolution']==[128,96] and all((f['width'],f['height'])==(256,213) for f in r['frames'])
 assert r['checks']==UNKNOWN and not r['overall_passed'] and not r['media_approval_changed'] and c.call('s','prepare_motion_window',a)['reused'] and c.project_read('s')==b and digest(r['evidence_file'])==r['evidence_sha256']
@pytest.mark.parametrize('field,value',[('frame_count',1),('frame_count',13),('frame_count',True),('first_frame',-1),('first_frame',6001),('roi',[0,0,0,3]),('roi',[0,0,4,True]),('asset_id','../bad'),('asset_id','12345678')])
def test_bad_args(case,field,value):
 c,_,a=case;a[field]=value
 with pytest.raises(ValueError):prepare(c,'s',a)
@pytest.mark.parametrize('change',['frame','manifest','coverage','approval'])
def test_tampering(case,change):
 c,_,a=case;r=prepare(c,'s',a);folder=Path(r['frames'][0]['path']).parent
 if change=='frame':Path(r['frames'][0]['path']).write_bytes(b'bad')
 else:
  p=folder/'manifest.json';d=json.loads(p.read_text())
  if change=='coverage':d['frames'].reverse()
  elif change=='approval':d['overall_passed']=True
  else:d['scope']='whole film'
  p.write_text(json.dumps(d))
  if change in {'coverage','approval'}:(folder/'manifest.sha256').write_text(digest(p))
 with pytest.raises(ValueError):prepare(c,'s',a)
@pytest.mark.parametrize('change',['script','plan','metadata'])
def test_provenance_change_preserves_old(case,change):
 c,assets,a=case;r=prepare(c,'s',a);old=Path(r['frames'][0]['path']).read_bytes()
 if change=='metadata':
  p=assets/(a['asset_id']+'.json');d=json.loads(p.read_text());d['name']='updated';p.write_text(json.dumps(d))
 else:
  p=c.project_read('s');s=p['state']
  if change=='script':s['script_revision']='v2'
  else:s['shots'][0]['action']='changed'
  plan=pipeline_state(s)['plan_id'];s['production_pipeline']={'plan_id':plan,'takes':{'S1':{'asset_id':a['asset_id'],'plan_id':plan}}};c.project_write('s',p['revision'],s)
 new=prepare(c,'s',a);assert not new['reused'] and new['intent_sha256']!=r['intent_sha256'] and Path(r['frames'][0]['path']).read_bytes()==old
@pytest.mark.parametrize('change',['outside_frames','outside_roi','metadata_escape'])
def test_actual_bounds(case,change,tmp_path):
 c,assets,a=case
 if change=='outside_frames':a['first_frame']=22
 elif change=='outside_roi':a['roi']=[0,0,200,100]
 else:
  outside=tmp_path/'other.mp4';outside.write_bytes((assets/(a['asset_id']+'.mp4')).read_bytes());p=assets/(a['asset_id']+'.json');d=json.loads(p.read_text());d['file']=str(outside);p.write_text(json.dumps(d))
 with pytest.raises(ValueError):prepare(c,'s',a)
 assert not list(c.record_root('s').glob('motion-*'))
class Kernel:
 def __init__(self):self.calls=[];self.loads=0;self.context=32768;self.callback=None;self.answer={'content':'{"observations":["change"],"uncertainties":["audio unknown"],"passed":true}'};self._last_finish_reason='stop'
 def prepare_text_gpu(self):self.loads+=1
 def _selected_model(self,s):return 'fixture'
 def _runtime_context_length(self,n):return self.context
 def director_turn(self,*a,**kw):
  self.calls.append((a,kw))
  if self.callback:self.callback()
  return self.answer
def run(c,r,k,seq=()):
 it=iter(seq)
 async def busy():return next(it,False)
 return asyncio.run(observe(SimpleNamespace(capabilities=c,kernel=k,busy=busy,model_lock=asyncio.Lock()),'s',r))
@pytest.mark.parametrize('seq',[[True],[False,True]])
def test_busy_no_model(case,seq):
 c,_,a=case;k=Kernel();out=run(c,prepare(c,'s',a),k,seq);assert out['status']=='prepared_gpu_deferred' and k.loads==0 and not k.calls
@pytest.mark.parametrize('kind',['valid','context','invalid_json','bad_schema','truncated','stale'])
def test_observation_boundaries(case,kind):
 c,_,a=case;r=prepare(c,'s',a);b=c.project_read('s');k=Kernel()
 if kind=='context':k.context=8192
 elif kind=='invalid_json':k.answer={'content':'not JSON'}
 elif kind=='bad_schema':k.answer={'content':'{"observations":"fake","uncertainties":[]}'}
 elif kind=='truncated':k._last_finish_reason='length'
 elif kind=='stale':
  def change():
   p=c.project_read('s');p['state']['other']='changed';c.project_write('s',p['revision'],p['state'])
  k.callback=change
 out=run(c,r,k);assert out['checks']==UNKNOWN and not out['overall_passed'] and not out['media_approval_changed']
 if kind=='context':assert out['status']=='prepared_context_deferred' and not k.calls and len(out['frames'])==8
 else:
  assert len(k.calls[0][0][1][0]['content'])==9 and not out['model_assertions_verified'] and digest(out['observation_evidence_file'])==out['observation_evidence_sha256']
  assert out['status']==('observed_pending_crosscheck' if kind=='valid' else 'observation_stale' if kind=='stale' else 'observation_incomplete')
 if kind!='stale':assert c.project_read('s')==b

@pytest.mark.parametrize('kind',['transition','static','outside_window'])
def test_lossless_known_pixel_transition_is_measured_before_preview_scaling(case,kind):
 c,assets,a=case;source=assets/'known.mkv';filter="color=black:size=128x96:rate=12"
 if kind!='static':filter+=",drawbox=x=20:y=20:w=4:h=20:color=white:t=fill:enable='gte(n,6)'"
 subprocess.run([str(DEFAULT_FFMPEG),'-hide_banner','-loglevel','error','-f','lavfi','-i',filter,'-t','2','-c:v','ffv1',str(source)],check=True)
 meta=assets/(a['asset_id']+'.json');d=json.loads(meta.read_text());d['file']='known.mkv';meta.write_text(json.dumps(d))
 a['roi']=None
 if kind=='outside_window':a['first_frame']=7
 r=prepare(c,'s',a);assert r['frames'][0]['pixel_change'] is None
 changes=[(f['frame_index'],f['pixel_change']) for f in r['frames'][1:]]
 nonzero=[i for i,x in changes if x['mean_abs_rgb']>0]
 assert nonzero==([6] if kind=='transition' else [])
 for index,x in changes:
  assert x['comparison_to_frame']==index-1 and x['channel_threshold']==8
  if index==6 and kind=='transition':
   assert x['fraction_channel_delta_gt8']==pytest.approx(80/(128*96)) and x['mean_abs_rgb']==pytest.approx(255*80/(128*96))
  else:assert x['fraction_channel_delta_gt8']==0
 assert r['checks']==UNKNOWN and not r['overall_passed']
