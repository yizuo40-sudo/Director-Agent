"""User-approved phone story text moves to an evidence-bound postproduction layer."""
import hashlib,json,math
from copy import deepcopy
from pathlib import Path

def digest(value):
 return hashlib.sha256(json.dumps(value,ensure_ascii=False,sort_keys=True).encode()).hexdigest()

def policy(state):
 p=state.get('phone_story_text_presentation')
 if not p:return None
 from .production_sequence import pipeline_state
 text=(state.get('script') or {}).get('text','')
 if (p.get('approved_by')!='user' or p.get('mode')!='postproduction_floating_phone_chat' or
     p.get('script_revision')!=state.get('script_revision') or p.get('plan_id')!=pipeline_state(state)['plan_id'] or
     p.get('script_sha256')!=hashlib.sha256(text.encode()).hexdigest()):
  raise ValueError('手机文字后期决策与当前用户授权、剧本或分镜不匹配，须重新确认绑定')
 try:
  raw=Path(p['authorization_evidence_file']).read_bytes();proof=json.loads(raw)
  if hashlib.sha256(raw).hexdigest()!=p['authorization_evidence_sha256']:raise ValueError('authorization hash')
  # Archive is immutable; fields subsequently added to the live policy are metadata only.
  if any(proof.get(k)!=p.get(k) for k in ('authorization_quote','approved_by','mode','script_revision','script_sha256','plan_id','cues','style')):raise ValueError('authorization contents')
 except (KeyError,OSError,ValueError,TypeError) as exc:raise ValueError('手机文字用户决策证据无效，不能自动放宽源片要求') from exc
 for sid,cue in p.get('cues',{}).items():
  if sid not in {s['shot_id'] for s in state.get('shots',[])}:raise ValueError('未知手机消息镜头')
  for m in cue['messages']:
   i=m['source_char_index']
   if not m['text'] or text[i:i+len(m['text'])]!=m['text'] or m.get('spoken') is not False:raise ValueError('手机文字必须逐字绑定原剧本，不新增口播')
 return p

def for_shot(state,sid):
 p=policy(state)
 if p and sid in p['cues']:return {'policy_sha256':digest(p),'mode':p['mode'],'messages':p['cues'][sid]['messages'],'source_requirement':p['source_text_requirement'],'final_requirement':p['final_text_requirement']}
 return None

def review_contract(state,contract):
 c=deepcopy(contract);binding=for_shot(state,c.get('shot_id'))
 if binding:c['phone_story_text_presentation']=binding
 return c

SOURCE_RULE=' USER-APPROVED PHONE PRESENTATION: exact message glyphs are added as floating chat bubbles in postproduction. Do not generate legible message wording in the source phone; preserve phone viewing/typing actions, framing, characters and scene. No baked-in chat bubbles in source footage.'

def source_arguments(state,sid,args):
 if not for_shot(state,sid):return args
 a=deepcopy(args)
 a['prompt']=str(a.get('prompt',''))+SOURCE_RULE
 for shot in a.get('shots',[]):shot['completion_evidence']=str(shot.get('completion_evidence',''))+SOURCE_RULE
 return a

def review_matches(state,sid,record):
 b=for_shot(state,sid)
 return not b or (record or {}).get('phone_story_text_policy_sha256')==b['policy_sha256']

def resolve_cues(state,cues):
 p=policy(state)
 if not p:
  if cues:raise ValueError('未授权手机气泡')
  return []
 # Use the actual native assembly receipts; budgets alone cannot invent a timeline.
 from .assembly_sequence import clip_sequence
 from .production_sequence import pipeline_state
 from .postprocess import DEFAULT_EDIT_DIR,_safe_name
 from .reliability import verify_file
 rough=state.get('rough_cut') or {};actual=rough.get('source_clips') or [];expected=clip_sequence(state)
 if len(actual)!=len(expected):raise ValueError('缺少当前实际剪辑镜头时间线')
 for a,e in zip(actual,expected):
  if e.get('black'):
   if not a.get('filename') or abs(float(a.get('duration_seconds',0))-float(e['duration_seconds']))>.001:raise ValueError('原黑场实际剪辑不匹配')
  elif a!=e:raise ValueError('实际剪辑与当前素材/选区间不匹配')
 # Verify the actual assembled file receipt before any timing claim.
 vf=verify_file(rough.get('filename',''))
 if vf['sha256']!=rough.get('sha256'):raise ValueError('无字幕剪辑文件已改变')
 bounds={};offset=0.;shots=iter(state['shots'])
 for clip in actual:
  if clip.get('asset_id'):
   shot=next(shots);bounds[shot['shot_id']]=(offset,offset+float(clip['duration_seconds']))
  offset+=float(clip['duration_seconds'])
 resolved=[];seen=set();previous=-1
 for c in cues or []:
  key=(c.get('shot_id'),c.get('message_index'))
  if key in seen:raise ValueError('手机消息重复')
  try:m=p['cues'][key[0]]['messages'][key[1]];lo,hi=bounds[key[0]]
  except (KeyError,IndexError,TypeError):raise ValueError('未登记的手机消息')
  if not isinstance(key[1],int) or key[1]<0:raise ValueError('无效消息序号')
  start,end,x,y=[float(c[k]) for k in ('start','end','x','y')]
  if not all(map(math.isfinite,(start,end,x,y))) or not lo<=start<end<=hi+.001 or start<previous:raise ValueError('消息时间必须在真实对应镜头内且正序')
  if not .05<=x<=.75 or not .06<=y<=.65 or c.get('side') not in ('left','right'):raise ValueError('手机气泡须在安全区且避开底部对白字幕')
  if end-start<max(.7,len(m['text'])/10):raise ValueError('手机消息阅读时间过短')
  previous=start;seen.add(key);resolved.append({**c,'text':m['text'],'sender':m.get('sender'),'policy_sha256':digest(p)})
 required={(s,i) for s,c in p['cues'].items() for i in range(len(c['messages']))}
 if seen!=required:raise ValueError('原剧本手机消息/回复尚未完整安排')
 return resolved

def record_render(director,root_id,args,result):
 if result.get('error') or result.get('accepted') is False:return
 state=director.capabilities.project_read(director.store.get(root_id)['session_id'])
 p=policy(state['state'])
 if not p:return
 resolved=resolve_cues(state['state'],args.get('phone_chat_cues'))
 receipt=result.get('phone_chat') or {}
 if receipt.get('cues_sha256')!=digest(resolved) or receipt.get('policy_sha256')!=digest(p):raise ValueError('手机气泡缺少当前真实渲染回执')
 sid=director.store.get(root_id)['session_id']
 director.capabilities.project_write(sid,state['revision'],{'phone_chat_render':{**receipt,'filename':result['filename'],'status':'rendered_pending_full_review','messages':resolved}})

def delivery_error(state):
 p=policy(state)
 if not p:return None
 r=state.get('phone_chat_render') or {};d=state.get('delivery') or {}
 if r.get('policy_sha256')!=digest(p) or r.get('filename')!=d.get('filename'):return '手机聊天气泡尚未完成当前版本真实渲染'
 from .workflow_evidence import full_review_approved
 v=(d.get('reviews') or {}).get('phone_story_text') or {}
 try:
  raw=Path(v['evidence_file']).read_bytes();e=json.loads(raw)
  if v.get('evidence_sha256')!=hashlib.sha256(raw).hexdigest():return '手机文字复验哈希缺失或不符'
  valid=(full_review_approved(e) and e.get('filename')==d.get('filename') and e.get('script_revision')==state.get('script_revision') and e.get('phone_story_text_policy_sha256')==digest(p) and e.get('phone_chat_cues_sha256')==r.get('cues_sha256') and (e.get('checks') or {}).get('phone_story_text')=='pass')
 except (KeyError,OSError,TypeError,ValueError):valid=False
 if not valid:return '手机消息内容、发信人、时序、遮挡和美观缺少真实最终复验，不能用渲染回执当pass'
 return None
