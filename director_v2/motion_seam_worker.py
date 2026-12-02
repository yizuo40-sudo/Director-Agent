"""CPU seam measurements, not a media acceptance gate. No local model loaded."""
from pathlib import Path
import collections,hashlib,json,math
import cv2
import numpy as np
VERSION='cpu-seam-evidence-v1'
OFFICIAL_SOURCE='https://docs.opencv.org/4.x/dc/d6b/group__video__track.html'
def digest(path):
 with Path(path).open('rb') as f:return hashlib.file_digest(f,'sha256').hexdigest()
def flow_summary(a,b,fps):
 if a.shape!=b.shape:raise ValueError('Frame geometry differs')
 gray_a=cv2.cvtColor(a,cv2.COLOR_BGR2GRAY);gray_b=cv2.cvtColor(b,cv2.COLOR_BGR2GRAY)
 flow=cv2.calcOpticalFlowFarneback(gray_a,gray_b,None,.5,3,15,3,5,1.2,0)
 mag=np.linalg.norm(flow,axis=2);mask=mag>.25
 if int(mask.sum())<16:
  return {'status':'unknown_low_motion_or_texture','moving_fraction':float(mask.mean()),'velocity_xy_frame_fraction_per_second':None}
 xy=np.median(flow[mask],axis=0);speed=float(np.linalg.norm(xy))
 if speed<.25:
  return {'status':'unknown_cancelling_motion','moving_fraction':float(mask.mean()),'velocity_xy_frame_fraction_per_second':None}
 return {'status':'measured','moving_fraction':float(mask.mean()),'velocity_xy_frame_fraction_per_second':[float(xy[0]*fps/a.shape[1]),float(xy[1]*fps/a.shape[0])]}
def compare_windows(left,right,left_fps,right_fps,left_times=None,right_times=None):
 if len(left)<2 or len(right)<2:raise ValueError('At least two frames per side are required')
 if left[-1].shape!=right[0].shape:raise ValueError('Canvas mismatch: never silently resize')
 if left_fps<=0 or right_fps<=0:raise ValueError('Invalid FPS')
 pre=[flow_summary(a,b,1/(left_times[i+1]-left_times[i]) if left_times is not None else left_fps) for i,(a,b) in enumerate(zip(left,left[1:]))]
 post=[flow_summary(a,b,1/(right_times[i+1]-right_times[i]) if right_times is not None else right_fps) for i,(a,b) in enumerate(zip(right,right[1:]))]
 def representative(rows):
  vs=[r['velocity_xy_frame_fraction_per_second'] for r in rows if r['status']=='measured']
  if len(vs)<max(1,math.ceil(len(rows)/2)):return None
  return np.median(vs,axis=0)
 v1=representative(pre);v2=representative(post)
 a=left[-1].astype(np.float32);b=right[0].astype(np.float32)
 mse=float(np.mean((a-b)**2));diff=float(np.mean(np.abs(a-b))/255)
 cosine=ratio=None
 if v1 is not None and v2 is not None:
  n1=float(np.linalg.norm(v1));n2=float(np.linalg.norm(v2))
  if n1>0 and n2>0:cosine=float(np.clip(np.dot(v1,v2)/(n1*n2),-1,1));ratio=n2/n1
 return {'boundary_mae_fraction':diff,'boundary_psnr_db':None if mse==0 else 10*math.log10(255**2/mse),'boundary_exact_match':mse==0,
   'left_flow':pre,'right_flow':post,'direction_cosine':cosine,'speed_ratio_right_over_left':ratio,
   'fps_left':left_fps,'fps_right':right_fps,'analysis':'measured' if cosine is not None else 'unknown_motion_evidence',
   'continuous_action':'unknown','production_gate_enabled':False,
   'limitations':['Texture, occlusion, camera motion and multiple opposing objects can mislead optical flow.',
    'Image similarity does not prove identity, action completion, lips or artistic continuity.',
    'No H3 on/off experiment or acceptance threshold is established by these measurements.']}

if __name__=='__main__':
 import sys
 try:
  data=json.load(sys.stdin);images={};times={}
  for side in ['left','right']:
   rows=data[side]
   if not 2<=len(rows)<=12:raise ValueError('Unbounded seam evidence')
   images[side]=[];times[side]=[]
   for row in rows:
    if digest(row['path'])!=row['sha256']:raise ValueError('Changed input frame')
    im=cv2.imread(row['path'])
    if im is None:raise ValueError('Undecodable bound PNG')
    images[side].append(im);times[side].append(row['timestamp'])
   if any(b<=a for a,b in zip(times[side],times[side][1:])):raise ValueError('Invalid actual PTS sequence')
  rate=lambda side:(len(times[side])-1)/(times[side][-1]-times[side][0])
  result=compare_windows(images['left'],images['right'],rate('left'),rate('right'),times['left'],times['right'])
  result.update(opencv_version=cv2.__version__,measurement_geometry=list(images['left'][0].shape[:2][::-1]),timestamp_method='actual decoded PTS, no assumed constant FPS')
  print(json.dumps(result,allow_nan=False))
 except Exception as exc:print(str(exc),file=sys.stderr);sys.exit(1)
