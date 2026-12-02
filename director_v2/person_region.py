"""CPU person boxes are evidence, never a census, identity or framing verdict."""
import json,os,subprocess,math
from pathlib import Path
from .motion_window import prepare as window,check_binding,digest,DEFAULT_PYTHON,UNKNOWN,WINDOW_PROPERTIES
PERSON_REGION_PYTHON=Path(os.environ.get('DIRECTOR_PERSON_REGION_PYTHON',str(DEFAULT_PYTHON))).expanduser()
VERSION='person-region-v1'
PROPERTIES={k:WINDOW_PROPERTIES[k] for k in ['shot_id','asset_id','first_frame','frame_count']}
_MODEL_ROOT=Path(os.environ.get('DIRECTOR_MODEL_DIR',str(Path(__file__).resolve().parents[1]/'data'/'models'))).expanduser()
MODEL=Path(os.environ.get('DIRECTOR_PERSON_REGION_MODEL',str(_MODEL_ROOT/'yolo11n.pt'))).expanduser()
MODEL_SHA='0ebbc80d4a7680d14987a577cd21342b65ecfd94632bd9a8da63ae6417644ee1'
PARAMETERS={'device':'cpu','imgsz':640,'conf':0.25,'iou':0.7,'classes':[0],'threads':2}
def validate(raw,w):
 if raw.get('source_sha256')!=w['source_sha256'] or raw.get('model_sha256')!=MODEL_SHA or raw.get('parameters')!=PARAMETERS or raw.get('gpu_initialized') is not False or raw.get('unique_people_count') is not None or raw.get('checks')!=UNKNOWN or raw.get('production_gate_enabled') is not False:raise ValueError('Unbound detector result or changed approval boundary')
 rows=raw.get('frames',[])
 if len(rows)!=len(w['frames']):raise ValueError('Incomplete person window')
 for r,f in zip(rows,w['frames']):
  if r['frame_index']!=f['frame_index']:raise ValueError('Detection frame index mismatch')
  if abs(r['timestamp']-f['timestamp'])>1e-9:raise ValueError(f"Detection timestamp mismatch at frame {f['frame_index']}: {r['timestamp']} != {f['timestamp']}")
  if r['preview_sha256']!=f['sha256']:raise ValueError(f"Detection preview hash mismatch at frame {f['frame_index']}")
  if r['resolution']!=w['source_resolution']:raise ValueError(f"Detection resolution mismatch at frame {f['frame_index']}: {r['resolution']} != {w['source_resolution']}")
  width,height=r['resolution']
  for b in r['person_boxes']:
   coords=b['xyxy'];score=b['confidence'];area=b['clipped_box_area_ratio']
   if len(coords)!=4 or any(type(v)not in (int,float) or not math.isfinite(v) for v in coords+[score,area]):raise ValueError('Invalid detector coordinates')
   x0,y0,x1,y1=coords
   if not (0<=x0<x1<=width and 0<=y0<y1<=height and .25<=score<=1) or abs(area-(x1-x0)*(y1-y0)/(width*height))>1e-6:raise ValueError('Invalid bounded box area or score')
def prepare(cap,sid,args):
 if not isinstance(args,dict) or not {'shot_id','asset_id'}<=set(args) or not set(args)<=set(PROPERTIES):raise ValueError('Use only bounded current-take full-canvas windows')
 w=window(cap,sid,args)
 if not MODEL.is_file() or digest(MODEL)!=MODEL_SHA:raise ValueError('Pinned official person detector unavailable or changed')
 worker=Path(__file__).with_name('person_region_worker.py');worker_sha=digest(worker)
 payload={'source':w['source_path'],'source_sha256':w['source_sha256'],'model':str(MODEL),'model_sha256':MODEL_SHA,'first':w['first_frame'],'count':w['frame_count']}
 env={**os.environ,'CUDA_VISIBLE_DEVICES':'','PYTHONIOENCODING':'utf-8','YOLO_CONFIG_DIR':str(cap.record_root(sid)/'person-detector-settings')}
 Path(env['YOLO_CONFIG_DIR']).mkdir(parents=True,exist_ok=True)
 result=subprocess.run([str(PERSON_REGION_PYTHON),'-I',str(worker)],input=json.dumps(payload),capture_output=True,text=True,encoding='utf8',timeout=90,env=env)
 if result.returncode:raise ValueError('CPU person-region worker failed: '+result.stderr[-600:])
 try:raw=json.loads(result.stdout)
 except ValueError as e:raise ValueError('Invalid CPU detector receipt')from e
 validate(raw,w)
 if not check_binding(cap,sid,w) or digest(worker)!=worker_sha or digest(MODEL)!=MODEL_SHA:raise ValueError('Source/project/detector changed during person measurement')
 for f in w['frames']:
  if digest(f['path'])!=f['sha256']:raise ValueError('Frame evidence changed')
 evidence={'protocol':VERSION,'window':w,'measurement':raw,'worker_sha256':worker_sha,'checks':dict(UNKNOWN),'overall_passed':False,'media_approval_changed':False,'unique_people_count':None,'scope':'Person bounding rectangles on these consecutive full-resolution frames, not segmentation/head area, identity, or whole-shot review. Overlapping detections and reference portraits are included. Zero detections cannot certify absence; no automatic retake, promotion or threshold gate.'}
 proof=cap.archive_result(sid,'person-region-measurement',json.dumps(evidence,ensure_ascii=False))
 return {**evidence,'evidence_file':proof['path'],'evidence_sha256':proof['sha256']}
