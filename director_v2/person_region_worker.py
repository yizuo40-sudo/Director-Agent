"""Offline pinned detector, explicit CPU device; no GPU or media approval."""
import os
os.environ['CUDA_VISIBLE_DEVICES']=''
import sys,json,hashlib,io,contextlib
from pathlib import Path
import av,numpy as np,torch
from PIL import Image
UNKNOWN={k:'unknown' for k in ['continuous_action','identity','audio','emotion','lipsync','artistic_quality']}
def digest(p):return hashlib.sha256(Path(p).read_bytes()).hexdigest()
def main():
 a=json.loads(sys.stdin.read());source=Path(a['source']);model_path=Path(a['model'])
 if digest(source)!=a['source_sha256'] or digest(model_path)!=a['model_sha256']:raise ValueError('Changed pinned input')
 first=a['first'];count=a['count']
 if type(first)is not int or type(count)is not int or not 0<=first<=6000 or not 2<=count<=12:raise ValueError('Unbounded detector request')
 torch.set_num_threads(2)
 with contextlib.redirect_stdout(sys.stderr):
  from ultralytics import YOLO
  model=YOLO(str(model_path))
 if model.names[0]!='person':raise ValueError('Pinned class mismatch')
 frames=[]
 with av.open(str(source)) as c:
  for i,f in enumerate(c.decode(video=0)):
   if i<first:continue
   if f.pts is None or f.time_base is None:raise ValueError('Missing actual PTS')
   im=f.to_image().convert('RGB');rgb=np.asarray(im);width,height=im.size
   with contextlib.redirect_stdout(sys.stderr):result=model.predict(im,device='cpu',imgsz=640,conf=.25,iou=.7,classes=[0],verbose=False)[0]
   boxes=[]
   for b in result.boxes:
    x0,y0,x1,y1=b.xyxy[0].tolist();x0=max(0,min(width,x0));x1=max(0,min(width,x1));y0=max(0,min(height,y0));y1=max(0,min(height,y1))
    if x1<=x0 or y1<=y0:continue
    boxes.append({'xyxy':[x0,y0,x1,y1],'confidence':float(b.conf[0]),'clipped_box_area_ratio':(x1-x0)*(y1-y0)/(width*height)})
   preview=im.copy();preview.thumbnail((448,448))
   if max(preview.size)<256:
    scale=256/max(preview.size);preview=preview.resize((round(preview.width*scale),round(preview.height*scale)))
   buf=io.BytesIO();preview.save(buf,format='PNG')
   frames.append({'frame_index':i,'timestamp':float(f.pts*f.time_base),'pts':f.pts,'time_base':str(f.time_base),'resolution':[width,height],'original_rgb_sha256':hashlib.sha256(rgb.tobytes()).hexdigest(),'preview_sha256':hashlib.sha256(buf.getvalue()).hexdigest(),'person_boxes':boxes})
   if len(frames)==count:break
 if len(frames)!=count or digest(source)!=a['source_sha256'] or digest(model_path)!=a['model_sha256']:raise ValueError('Partial window or changed inputs')
 if torch.cuda.is_initialized():raise ValueError('GPU initialized unexpectedly')
 import importlib.metadata
 return {'source_sha256':a['source_sha256'],'model_sha256':a['model_sha256'],'parameters':{'device':'cpu','imgsz':640,'conf':0.25,'iou':0.7,'classes':[0],'threads':2},'runtime':{k:importlib.metadata.version(k) for k in ['ultralytics','torch','av']},'gpu_initialized':False,'frames':frames,'unique_people_count':None,'checks':UNKNOWN,'production_gate_enabled':False}
try:print(json.dumps(main(),ensure_ascii=True))
except Exception as e:print(str(e),file=sys.stderr);sys.exit(1)
