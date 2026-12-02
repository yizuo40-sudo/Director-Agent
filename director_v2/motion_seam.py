"""CPU-only bound seam instrument. Measurements never approve media."""
import json,os,subprocess
from pathlib import Path
from .motion_window import prepare as window,check_binding,digest,DEFAULT_PYTHON,UNKNOWN,WINDOW_PROPERTIES
VERSION='motion-seam-v1'
SIDE={'type':'object','properties':WINDOW_PROPERTIES,'required':['shot_id','asset_id','first_frame','frame_count'],'additionalProperties':False}
PROPERTIES={'left':SIDE,'right':SIDE}
def prepare(cap,sid,args):
 if set(args)!={'left','right'}:raise ValueError('Use left and right bounded current-take windows')
 for value in args.values():
  if not isinstance(value,dict) or not {'shot_id','asset_id','first_frame','frame_count'}<=set(value) or not set(value)<=set(WINDOW_PROPERTIES):raise ValueError('Invalid current-take window')
 left=window(cap,sid,args['left']);right=window(cap,sid,args['right'])
 if left['roi']!=right['roi'] or left['source_resolution']!=right['source_resolution']:raise ValueError('Canvas/ROI mismatch; seam measurements never silently resize')
 if left['asset_id']==right['asset_id'] and left['frames'][-1]['frame_index']+1!=right['frames'][0]['frame_index']:raise ValueError('Same-video seam windows must be immediately adjacent')
 worker=Path(__file__).with_name('motion_seam_worker.py');worker_sha=digest(worker)
 payload={'left':left['frames'],'right':right['frames']}
 executable=Path(os.getenv('DIRECTOR_MOTION_PYTHON') or DEFAULT_PYTHON)
 proc=subprocess.run([str(executable),'-I',str(worker)],input=json.dumps(payload),capture_output=True,text=True,encoding='utf8',timeout=90,env={**os.environ,'CUDA_VISIBLE_DEVICES':'','PYTHONIOENCODING':'utf-8'})
 if proc.returncode:raise ValueError('CPU seam worker failed: '+proc.stderr[-600:])
 result=json.loads(proc.stdout)
 if result.get('continuous_action')!='unknown' or result.get('production_gate_enabled') is not False:raise ValueError('CPU measurements cannot approve action')
 if not check_binding(cap,sid,left) or not check_binding(cap,sid,right) or digest(worker)!=worker_sha:raise ValueError('Source/project/worker changed during seam measurement')
 for frame in left['frames']+right['frames']:
  if digest(frame['path'])!=frame['sha256']:raise ValueError('Frame evidence changed during measurement')
 evidence={'protocol':VERSION,'method':'CPU OpenCV Farneback on bound consecutive preview PNGs; actual PTS intervals','worker_sha256':worker_sha,
  'left':left,'right':right,'metrics':result,'checks':dict(UNKNOWN),'overall_passed':False,'media_approval_changed':False,
  'scope':'Only these two bounded windows; not whole-shot motion, audio, lips or artistic approval'}
 proof=cap.archive_result(sid,'motion-seam-measurement',json.dumps(evidence,ensure_ascii=False))
 return {**evidence,'evidence_file':proof['path'],'evidence_sha256':proof['sha256']}
