"""Apply authorized phone lettering policy without approving source media."""
from copy import deepcopy
import json,re
VERSION='phone-source-lettering-policy-v1'
PHONE=re.compile(r'phone|手机',re.I)
LETTERING=re.compile(r'text|glyph|letter|word|message|reply|汉字|文字|字符|消息|回复',re.I)
LEGIBILITY=re.compile(r'garbl|legib|readab|read|nonsens|incorrect|mismatch|does not match|missing|乱码|可读|清晰|不符|错字|未显示|看不清',re.I)
OTHER_FAILURE=re.compile(r'melt|deform|duplicat|extra finger|wrong (?:person|character|scene|lighting)|slip|fall|drop|impact|grip|hold.{0,15}(?:wrong|fail)|字幕|水印|畸变|变形|多指|滑落|掉落|握持|人物错误|场景错误|错误人物|错误场景',re.I)
def lettering_claim(text):
 text=str(text or '')
 return bool(PHONE.search(text) and LETTERING.search(text) and LEGIBILITY.search(text) and not OTHER_FAILURE.search(text))
def enforce(record,contract=None):
 contract=contract or record.get('contract') or {};binding=contract.get('phone_story_text_presentation') or {}
 if (record.get('scope')!='sampled_frames' or binding.get('mode')!='postproduction_floating_phone_chat' or not binding.get('policy_sha256') or not binding.get('messages') or record.get('phone_review_policy_version')==VERSION):return record,False
 fresh=deepcopy(record);corrections=[]
 for index,finding in enumerate(fresh.get('findings') or []):
  if finding.get('status')!='fail':continue
  text=' '.join(str(finding.get(k) or '') for k in ('requirement','observed','expected'))
  if not lettering_claim(text):continue
  corrections.append({'finding_index':index,'original_finding':deepcopy(finding)})
  finding.update(status='not_applicable',evidence_basis='user_authorized_postproduction_lettering',policy_sha256=binding['policy_sha256'],evidence_limit='Only accurate phone message glyphs moved to final chat bubbles. No source action, cast, scene, sound or final-message approval.')
 if not corrections:return record,False
 defects=fresh.get('defects') or [];excluded=[d for d in defects if lettering_claim(d)];remaining=[d for d in defects if not lettering_claim(d)]
 fresh.update(defects=remaining,phone_review_policy_version=VERSION,phone_review_policy_corrections=corrections,policy_conflicting_defect_claims=excluded,phone_story_text_status='postproduction_pending')
 hard=any(f.get('priority')=='hard' and f.get('status')=='fail' for f in fresh.get('findings') or [])
 if not hard and not remaining:
  for key in ('picture','coverage'):
   if fresh.get('checks',{}).get(key)=='fail':fresh['checks'][key]='unknown'
  fresh['decision']='need_evidence';fresh['superseded_lettering_repair']=fresh.get('repair',{})
  fresh['repair']={'preserve':['Original footage and all unresolved gates'],'change':[],'verification':['Full motion/audio and final chat bubbles'],'affected_range':[]}
 fresh['next_action']='Do not regenerate source phone glyphs. Preserve other failures and unknowns; obtain missing source evidence and actually render/review the original final messages.'
 fresh['passed']=False
 return fresh,True

def normalize_current_reviews(director,root_id):
 from .production_sequence import review_matches
 from .phone_chat import review_contract
 from .scene_reference import evidence
 from .media_approval import flags
 from .workflow_evidence import reconcile_deferred_review
 root=director.store.get(root_id);sid=root['session_id'];count=0
 for shot_id,review in (root.get('result') or {}).get('shot_reviews',{}).items():
  state=director.capabilities.project_read(sid)['state']
  if not review_matches(state,shot_id,review):continue
  sha,original=evidence(review.get('evidence_file'))
  if not sha or sha!=review.get('evidence_sha256'):continue
  contract=review_contract(state,original.get('contract') or {})
  corrected,changed=enforce(original,contract)
  if not changed:continue
  corrected['superseded_phone_policy_review']={'path':review['evidence_file'],'sha256':sha}
  archive=director.capabilities.archive_result(sid,'phone-policy-corrected-review',json.dumps(corrected,ensure_ascii=False))
  updated={**review,**flags(corrected),'checks':corrected['checks'],'evidence_file':archive['path'],'evidence_sha256':archive['sha256'],'phone_review_policy_version':VERSION,'hard_failure':any(corrected['checks'].get(k)=='fail' for k in ('picture','identity','coverage','audio','subtitles','scene_consistency'))}
  latest=director.store.get(root_id)['result'].get('shot_reviews',{});director.update(root_id,shot_reviews={**latest,shot_id:updated})
  reconcile_deferred_review(director,sid,shot_id,updated);count+=1
 return count
