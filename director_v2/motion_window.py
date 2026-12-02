"""Bounded CPU chronological evidence; never an action/audio approval gate."""
import base64,hashlib,json,os,re,subprocess,sys
from pathlib import Path
import os
VERSION='motion-window-v1'
UNKNOWN={k:'unknown' for k in ['continuous_action','identity','audio','emotion','lipsync','artistic_quality']}
def validate_frames(frames,first,count):
 if len(frames)!=count or [f['frame_index'] for f in frames]!=list(range(first,first+count)) or any(b['timestamp']<=a['timestamp'] for a,b in zip(frames,frames[1:])):raise ValueError('Invalid consecutive frame coverage')
def validate_manifest(r,folder,binding):
 if r.get('binding')!=binding or any(r.get(k)!=v for k,v in binding.items()) or r.get('overall_passed') is not False or r.get('media_approval_changed') is not False or r.get('checks')!=UNKNOWN:raise ValueError('Changed window manifest or approval boundary')
 validate_frames(r['frames'],binding['first_frame'],binding['frame_count'])
 if r.get('coverage')!={'first_frame':binding['first_frame'],'last_frame':binding['first_frame']+binding['frame_count']-1,'decoded_count':binding['frame_count'],'sampled_or_skipped_within_window':False}:raise ValueError('Changed window coverage')
 for f in r['frames']:
  target=Path(f['path']).resolve()
  if target.parent!=folder.resolve() or digest(target)!=f['sha256']:raise ValueError('Changed frame evidence')
_PROJECT_ROOT=Path(__file__).resolve().parents[1]
_DATA_ROOT=Path(os.environ.get('DIRECTOR_V2_HOME', str(_PROJECT_ROOT / 'data'))).expanduser()
DEFAULT_ASSET_DIR=Path(os.environ.get('DIRECTOR_V2_ASSET_DIR', str(_DATA_ROOT / 'assets'))).expanduser()
# The bounded decoder is a CPU-only subprocess. Keep it inside the Agent's
# locked Python environment; ComfyUI's separate runtime is for Comfy nodes.
DEFAULT_PYTHON=Path(os.environ.get('DIRECTOR_MOTION_PYTHON', sys.executable)).expanduser()
WINDOW_PROPERTIES={'question':{'type':'string','maxLength':320},'shot_id':{'type':'string'},'asset_id':{'type':'string','pattern':'^[a-f0-9]{8,32}$'},'first_frame':{'type':'integer','minimum':0,'maximum':6000},'frame_count':{'type':'integer','minimum':2,'maximum':12},'roi':{'type':'array','minItems':4,'maxItems':4,'items':{'type':'integer','minimum':0,'maximum':8192}}}
def digest(path):
 with Path(path).open('rb') as f:return hashlib.file_digest(f,'sha256').hexdigest()
def check_binding(cap,sid,result):
 from .production_sequence import pipeline_state
 p=cap.project_read(sid);s=p['state'];pipe=pipeline_state(s)
 return (s.get('script_revision')==result['script_revision'] and pipe['plan_id']==result['shot_plan_id'] and p['revision']==result['project_revision'] and (pipe.get('takes',{}).get(result['shot_id']) or {}).get('asset_id')==result['asset_id'] and digest(Path(result['source_path']))==result['source_sha256'] and digest(Path(result['asset_metadata_path']))==result['asset_metadata_sha256'] and digest(Path(__file__).with_name('motion_window_worker.py'))==result['decoder_sha256'])
def prepare(cap,sid,args,*,asset_dir=None,python=None):
 from .production_sequence import pipeline_state
 first=args.get('first_frame',0);count=args.get('frame_count',8);roi=args.get('roi');question=args.get('question','')
 if not isinstance(question,str) or len(question)>320:raise ValueError('Visual question must be at most320 characters')
 if type(first) is not int or type(count) is not int or not 0<=first<=6000 or not 2<=count<=12:raise ValueError('Use a bounded consecutive window of2-12 frames')
 if roi is not None and (not isinstance(roi,list) or len(roi)!=4 or any(type(x)is not int or not 0<=x<=8192 for x in roi) or roi[2]<=roi[0] or roi[3]<=roi[1]):raise ValueError('Invalid pixel ROI')
 ident=args['asset_id']
 if not re.fullmatch(r'[a-f0-9]{8,32}',ident):raise ValueError('Invalid asset id')
 p=cap.project_read(sid);s=p['state'];pipe=pipeline_state(s);take=pipe.get('takes',{}).get(args['shot_id']) or {}
 if take.get('asset_id')!=ident:raise ValueError('Only the current shot take from this session may be inspected')
 root=Path(asset_dir or os.getenv('DIRECTOR_V2_ASSET_DIR') or DEFAULT_ASSET_DIR).resolve();meta=(root/(ident+'.json')).resolve()
 if meta.parent!=root or not meta.is_file():raise ValueError('Asset metadata outside actual library')
 data=json.loads(meta.read_text(encoding='utf8'));source=(root/str(data.get('file',''))).resolve()
 if data.get('id')!=ident or data.get('kind')!='video' or data.get('role')=='trash' or root not in source.parents or source.suffix.lower() not in {'.mp4','.mkv','.mov','.webm'} or not source.is_file():raise ValueError('Asset unavailable or outside actual library')
 binding={'protocol':VERSION,'asset_id':ident,'shot_id':args['shot_id'],'script_revision':s.get('script_revision'),'shot_plan_id':pipe['plan_id'],'project_revision':p['revision'],'source_path':str(source),'source_sha256':digest(source),'asset_metadata_path':str(meta),'asset_metadata_sha256':digest(meta),'decoder_sha256':digest(Path(__file__).with_name('motion_window_worker.py')),'first_frame':first,'frame_count':count,'roi':roi,'max_side':448,'min_preview_side':256,'question':question}
 intent=hashlib.sha256(json.dumps(binding,sort_keys=True).encode()).hexdigest();folder=cap.record_root(sid)/('motion-'+intent[:24]);manifest=folder/'manifest.json'
 if folder.exists():
  if not manifest.is_file():raise ValueError('Partial window evidence; preserve and reconcile')
  r=json.loads(manifest.read_text(encoding='utf8'))
  if digest(manifest)!=(folder/'manifest.sha256').read_text(encoding='ascii').strip():raise ValueError('Changed window manifest hash')
  validate_manifest(r,folder,binding)
  return {**r,'reused':True}
 executable=Path(python or os.getenv('DIRECTOR_MOTION_PYTHON') or DEFAULT_PYTHON)
 proc=subprocess.run([str(executable),'-I',str(Path(__file__).with_name('motion_window_worker.py')),str(source),str(first),str(count),json.dumps(roi)],capture_output=True,text=True,encoding='utf8',timeout=90,env={**os.environ,'CUDA_VISIBLE_DEVICES':'','PYTHONIOENCODING':'utf-8'})
 if proc.returncode:raise ValueError('CPU window decode failed: '+proc.stderr[-600:])
 raw=json.loads(proc.stdout)
 if raw['source_sha256']!=binding['source_sha256'] or not check_binding(cap,sid,binding):raise ValueError('Source/project changed while preparing window')
 validate_frames(raw['frames'],first,count)
 folder.mkdir(parents=True,exist_ok=False);frames=[]
 for f in raw['frames']:
  png=base64.b64decode(f.pop('data'),validate=True)
  if hashlib.sha256(png).hexdigest()!=f['sha256']:raise ValueError('Worker frame integrity failure')
  target=folder/f"frame-{f['frame_index']:06d}.png";target.write_bytes(png);frames.append({**f,'path':str(target)})
 r={**binding,'binding':binding,'intent_sha256':intent,'frames':frames,'reused':False,'status':'prepared_limited_window','scope':'Consecutive encoded frames in this window only; ROI omits the rest of picture; not whole-shot motion or artistic approval','source_resolution':raw['source_resolution'],'fps':raw['fps'],'coverage':{'first_frame':first,'last_frame':first+count-1,'decoded_count':len(frames),'sampled_or_skipped_within_window':False},'overall_passed':False,'media_approval_changed':False,'checks':dict(UNKNOWN)}
 validate_manifest(r,folder,binding)
 manifest.write_text(json.dumps(r,ensure_ascii=False,indent=2),encoding='utf8')
 (folder/'manifest.sha256').write_text(digest(manifest),encoding='ascii');return r
async def observe(director,sid,result):
 """Use host GPU lock; record model assertions separately, never promote checks."""
 cap=director.capabilities
 if not check_binding(cap,sid,result):raise ValueError('Prepared window is stale')
 if await director.busy():return {**result,'status':'prepared_gpu_deferred','reason':'Media queue busy; CPU evidence only'}
 validate_manifest(result,cap.record_root(sid)/('motion-'+result['intent_sha256'][:24]),result['binding'])
 frames=result['frames'];content=[{'type':'text','text':'这些独立图片按实际编码帧号顺序排列，时间码见元数据。只描述本窗口内看见的变化、未决项和可疑点。不要推断窗口外动作、未提供的声音或身份；ROI省略其他画面。pixel_change是预览缩放前的实际编码RGB差分，仅表示像素变化，不能据此推断动作、物体身份或质量通过；存在时间定位疑问应明确未知。不得输出整镜通过；细节与像素证据不符时保持unknown。JSON字段observations（字符串数组）、uncertainties（字符串数组）。\n'+json.dumps({k:result[k] for k in ['asset_id','shot_id','script_revision','shot_plan_id','coverage','roi']},ensure_ascii=False)+'\n'+json.dumps({'visual_question':result['question']},ensure_ascii=False)+'\n'+json.dumps([{'image':i+1,'frame_index':f['frame_index'],'timestamp':f['timestamp'],'pixel_change':f.get('pixel_change')} for i,f in enumerate(frames)])}]
 for f in frames:
  path=Path(f['path']).resolve()
  if path.parent!=cap.record_root(sid).resolve()/('motion-'+result['intent_sha256'][:24]) or digest(path)!=f['sha256']:raise ValueError('Frame altered before observation')
  content.append({'type':'image_url','image_url':{'url':'data:image/png;base64,'+base64.b64encode(path.read_bytes()).decode()}})
 async with director.model_lock:
  if await director.busy():return {**result,'status':'prepared_gpu_deferred','reason':'Media queue busy after lock; no model call'}
  import asyncio
  budget=2048*len(frames)+len(content[0]['text'])//2+800
  kernel=director.kernel
  await asyncio.to_thread(kernel.prepare_text_gpu)
  context=await asyncio.to_thread(kernel._runtime_context_length,kernel._selected_model(sid))
  if context is None or budget>context:return {**result,'status':'prepared_context_deferred','reason':'All ordered frames exceed verified context; choose a shorter consecutive window','estimated_tokens':budget,'verified_context_length':context}
  if await director.busy():return {**result,'status':'prepared_gpu_deferred','reason':'Media queue changed before observation; no inference'}
  answer=await asyncio.to_thread(director.kernel.director_turn,sid,[{'role':'user','content':content}],'你是有限窗口视觉观察助手。模型自述不是审核通过，未证实项保持unknown。',[],thinking=False,json_mode=True,output_tokens=500)
 status='observed_pending_crosscheck';parsed=None
 try:
  parsed=json.loads(answer.get('content') or '')
  if not isinstance(parsed,dict) or any(not isinstance(parsed.get(k),list) or any(not isinstance(v,str) for v in parsed[k]) for k in ['observations','uncertainties']):raise ValueError('Invalid observation schema')
 except (ValueError,TypeError):status='observation_incomplete'
 if getattr(director.kernel,'_last_finish_reason',None)=='length':status='observation_incomplete'
 if not check_binding(cap,sid,result):status='observation_stale'
 observed={**result,'status':status,'model_observations':parsed,'estimated_tokens':budget,'verified_context_length':context,'model_output':answer.get('content'),'model_assertions_verified':False,'checks':result['checks'],'overall_passed':False,'media_approval_changed':False}
 proof=cap.archive_result(sid,'motion-window-observation',json.dumps(observed,ensure_ascii=False));return {**observed,'observation_evidence_file':proof['path'],'observation_evidence_sha256':proof['sha256']}
