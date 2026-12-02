"""Persistent user cinematic preferences and once-per-project NPC casting."""
from copy import deepcopy
import hashlib,json,re,secrets
from pathlib import Path
VERSION='cinematic-preferences-v1'
RULES="""用户已确认的制作方法：从数据库选非本剧人物作为NPC，先筛选风格/角色适配再随机，每个NPC在整集内固定身份；匿名NPC不能替换剧本有名有台词的角色，也不能新增对白。手持手机下落、翻转、递接、复杂打字运动不作为新生成镜头设计；用静置手机插入、人物反应特写和必要画外音效传达同一剧情。原剧情信息须保留在source_beats/edit_notes及验收说明，不把关键因果删掉，不声称静帧证明完整轨迹。带身体运动或运镜的镜头只用简单自然表情；复杂情绪拆成固定机位脸部特写，不堆叠表情切换与运动。手机消息文字由后期气泡实际显示，其他屏幕/文档的剧情文字另走确定性合成。当前已有素材不因方法更新自动作废、放行或整集重拍；每个改变须有具体候选和复审。"""
PHONE=re.compile(r'phone|smartphone|手机',re.I)
TRAJECTORY=re.compile(r'fall|drop|slip|throw|toss|flip|rotat|pass.{0,12}(?:phone)|掉落|滑落|摔|抛|翻转|旋转|递接',re.I)
MOVEMENT=re.compile(r'walk|run|turn.{0,8}(?:body|head)|track|dolly|orbit|走|跑|转身|跟拍|推拉|环绕',re.I)
COMPLEX=re.compile(r'exaggerat|complex.{0,8}express|rapid.{0,12}express|multi.{0,8}express|夸张|复杂表情|连续变脸|表情切换',re.I)

def read(director):
 home=getattr(director.capabilities,'home',None)
 if home is None:return None
 file=Path(home)/'director-production-preferences.json'
 if not file.exists():return None
 config=json.loads(file.read_text(encoding='utf8'));raw=Path(config['authorization_file']).read_bytes()
 if hashlib.sha256(raw).hexdigest()!=config['authorization_sha256']:raise ValueError('Production preference authorization evidence changed')
 proof=json.loads(raw)
 if proof.get('approved_by')!='user' or proof.get('version')!=VERSION or proof.get('policy')!=config.get('policy') or proof.get('authorization_quote')!=config.get('authorization_quote'):raise ValueError('Production preferences must match actual user authorization')
 return {**config,'sha256':hashlib.sha256(file.read_bytes()).hexdigest()}

def context(director,state):
 pref=read(director)
 return {'version':VERSION,'authorization_quote':pref['authorization_quote'],'policy_sha256':pref['sha256'],'rules':RULES,'npc_cast':state.get('npc_cast',[])} if pref else None

def visual_issues(args,pref):
 if not pref:return []
 text=' '.join(str(args.get(k) or '') for k in ('prompt','camera'))
 text+=' '+' '.join(str(s.get(k) or '') for s in args.get('shots',[]) for k in ('start_state','action','end_state'))
 issues=[]
 if pref['policy'].get('phone_static_language') and PHONE.search(text) and TRAJECTORY.search(text):issues.append('Phone trajectory still present in generated visual instructions; use authorized static insert/reaction language and retain story through explicit edit mapping.')
 if pref['policy'].get('simple_expression_with_motion') and MOVEMENT.search(text) and COMPLEX.search(text):issues.append('Complex expression combined with body/camera movement; split emotion into a stationary facial close-up.')
 return issues

def cast_rows(state):return [*state.get('cast',[]),*state.get('npc_cast',[])]

def eligible(catalog,state,pref):
 excluded={c.get('character_package_id') for c in state.get('cast',[])}
 refs={c.get('asset_id') for c in state.get('cast',[])};allowed={r['package_id']:r for r in pref['policy'].get('npc_reference_pool',[])};out=[];seen=set()
 for package in catalog.get('characters',[]):
  item=allowed.get(package.get('id'));ids=set(package.get('refs') or [])
  if not item or package.get('same_person_confirmed') is not True or package['id'] in excluded or ids & refs or item['asset_id'] not in ids or ids & seen:continue
  seen.update(ids);out.append({**item,'database_name':package.get('name'),'all_reference_ids':sorted(ids)})
 return out

async def ensure_npc(director,root_id,state,catalog):
 pref=read(director)
 if not pref or not pref['policy'].get('npc_database_selection'):return False
 # Only anonymous colleagues/extras required by the original script are eligible.
 script=state.get('script') or {}
 text=script.get('text','') if isinstance(script,dict) else ''
 if not re.search(r'同事|路人|群众|人群|colleagues|extras',text,re.I):return False
 old=state.get('npc_cast_binding') or {}
 main_sha=hashlib.sha256(json.dumps(state.get('cast',[]),sort_keys=True,ensure_ascii=False).encode()).hexdigest()
 if old.get('policy_sha256')==pref['sha256'] and old.get('script_revision')==state.get('script_revision'):
  if old.get('main_cast_sha256')!=main_sha:raise ValueError('Main cast changed; NPC identity binding requires new validation, do not redraw silently')
  raw=Path(old['evidence_file']).read_bytes();proof=json.loads(raw)
  if hashlib.sha256(raw).hexdigest()!=old['evidence_sha256'] or proof.get('npc_cast')!=state.get('npc_cast'):raise ValueError('NPC registry evidence changed; do not silently redraw identities')
  return False
 if 'list_characters' not in catalog:raise ValueError('Actual list_characters tool is required for NPC selection')
 actual=await director.workbench.call('list_characters',{});pool=eligible(actual,state,pref)
 required=int(pref['policy'].get('npc_count',2))
 if len(pool)<required:raise ValueError('Not enough approved style-compatible distinct non-cast NPC identities; cannot substitute main cast or unrelated animation/horror identities')
 secrets.SystemRandom().shuffle(pool);chosen=pool[:required];rows=[]
 for index,item in enumerate(chosen):
  raw,mime=await director.workbench.image(item['asset_id'])
  if hashlib.sha256(raw).hexdigest()!=item['image_sha256']:raise ValueError('Selected NPC reference image changed')
  rows.append({'name':f'匿名同事NPC{index+1:02d}','character_id':'npc_'+item['package_id'],'character_package_id':item['package_id'],'asset_id':item['asset_id'],'image_sha256':item['image_sha256'],'database_name':item['database_name'],'scope':'Anonymous extras only; fixed identity for this project, no added dialogue'})
 sid=director.store.get(root_id)['session_id'];proof={'kind':'native_npc_cast_selection','main_cast_sha256':main_sha,'script_revision':state.get('script_revision'),'policy_sha256':pref['sha256'],'npc_cast':rows,'eligible_package_ids':[p['package_id'] for p in pool],'selection':'Random selection once, persisted before generation; actual database and image hashes verified'}
 archive=director.capabilities.archive_result(sid,'npc-cast-selection',json.dumps(proof,ensure_ascii=False));current=director.capabilities.project_read(sid)
 if current['state'].get('script_revision')!=state.get('script_revision'):return False
 director.capabilities.project_write(sid,current['revision'],{'npc_cast':rows,'npc_cast_binding':{'main_cast_sha256':main_sha,'script_revision':state.get('script_revision'),'policy_sha256':pref['sha256'],'evidence_file':archive['path'],'evidence_sha256':archive['sha256']}})
 director.update(root_id,npc_cast_selection={'status':'bound','npc_count':len(rows),'evidence_file':archive['path']});return True

def review_references(director,sid,state,shot,take):
 ids=[c['asset_id'] for c in shot['characters']];known={c['asset_id'] for c in cast_rows(state)}
 # Use actual selected generation args rather than claiming every registered NPC appeared.
 if sid:
  source=next((t for t in director.store.list(sid) if any(a.get('id')==take['asset_id'] for a in (t.get('result') or {}).get('assets',[]))),None)
  if source:ids.extend(x for x in (source.get('tool_args') or {}).get('character_asset_ids',[]) if x in known)
 ids=list(dict.fromkeys(ids))
 if len(ids)>9:raise ValueError('Selected take has more than nine identity references; do not silently truncate NPC evidence')
 return ids
