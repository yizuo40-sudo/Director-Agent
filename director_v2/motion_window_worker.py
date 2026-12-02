"""Offline CPU PyAV worker; decodes actual frame indices/PTS, no torch/model import."""
import sys,json,hashlib,io,base64
from pathlib import Path
import av
import numpy as np
source=Path(sys.argv[1]);first=int(sys.argv[2]);count=int(sys.argv[3]);roi=json.loads(sys.argv[4])
def digest(p):
 with p.open('rb') as f:return hashlib.file_digest(f,'sha256').hexdigest()
try:
 before=digest(source);frames=[];previous=None
 with av.open(str(source)) as c:
  stream=c.streams.video[0];fps=float(stream.average_rate) if stream.average_rate else None
  for index,frame in enumerate(c.decode(stream)):
   if index<first:continue
   if frame.pts is None or frame.time_base is None:raise ValueError('Missing actual presentation timestamp')
   picture=frame.to_image().convert('RGB');resolution=[picture.width,picture.height]
   if roi:
    if roi[2]>picture.width or roi[3]>picture.height:raise ValueError('ROI exceeds actual source dimensions')
    picture=picture.crop(tuple(roi))
   pixels=np.asarray(picture,dtype=np.int16)
   change=None
   if previous is not None:
    if previous.shape!=pixels.shape:raise ValueError('ROI/source dimensions changed within window')
    delta=np.abs(pixels-previous)
    change={'comparison_to_frame':index-1,'mean_abs_rgb':float(delta.mean()),'fraction_channel_delta_gt8':float(np.mean(delta.max(axis=2)>8)),'channel_threshold':8,'scope':'Encoded RGB difference in fixed ROI before preview scaling; not action/object/audio approval'}
   previous=pixels
   picture.thumbnail((448,448))
   if max(picture.size)<256:
    scale=256/max(picture.size);picture=picture.resize((round(picture.width*scale),round(picture.height*scale)))
   buf=io.BytesIO();picture.save(buf,format='PNG');data=buf.getvalue()
   frames.append({'frame_index':index,'timestamp':float(frame.pts*frame.time_base),'pixel_change':change,'width':picture.width,'height':picture.height,'sha256':hashlib.sha256(data).hexdigest(),'data':base64.b64encode(data).decode()})
   if len(frames)==count:break
 if len(frames)!=count or any(b['timestamp']<=a['timestamp'] for a,b in zip(frames,frames[1:])):raise ValueError('Window outside actual frames or invalid chronological timestamps')
 if digest(source)!=before:raise ValueError('Source changed during decode')
 print(json.dumps({'source_sha256':before,'frames':frames,'source_resolution':resolution,'fps':fps}))
except Exception as e:print(str(e),file=sys.stderr);sys.exit(1)
