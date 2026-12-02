import asyncio,hashlib,json
from pathlib import Path
from copy import deepcopy
from types import SimpleNamespace
import pytest
from director_v2.cinematic_preferences import read,eligible,ensure_npc,visual_issues,review_references,context,VERSION
from director_v2.media_review import proposal_context,REVIEW
from director_v2.kernel import HermesKernel
from test_production_sequence import setup

def configure(d,home):
 d.capabilities.home=home
 rawrefs={x:('actual-'+x).encode() for x in ('extraA','extraB')}
 policy={'npc_database_selection':True,'npc_count':2,'phone_static_language':True,'simple_expression_with_motion':True,'phone_messages_postproduction':True,'npc_reference_pool':[{'package_id':'pkg'+x,'asset_id':x,'image_sha256':hashlib.sha256(rawrefs[x]).hexdigest()} for x in rawrefs]}
 proof={'approved_by':'user','version':VERSION,'authorization_quote':'NPC来自非本剧人物；手机静态；表情特写；气泡','policy':policy}
 evidence=home/'authorization.json';evidence.write_text(json.dumps(proof,ensure_ascii=False),encoding='utf8')
 cfg={**proof,'authorization_file':str(evidence),'authorization_sha256':hashlib.sha256(evidence.read_bytes()).hexdigest()}
 (home/'director-production-preferences.json').write_text(json.dumps(cfg,ensure_ascii=False),encoding='utf8')
 return rawrefs,read(d)

def test_once_cast_selection_actual_images_and_no_approval_mutation(tmp_path):
 d,store,wb,tid=setup(tmp_path);images,pref=configure(d,tmp_path);p=d.capabilities.project_read('s');d.capabilities.project_write('s',p['revision'],{'script':{'text':'同事惊讶望向主角'}});before=d.capabilities.project_read('s')['state'];calls=[]
 async def call(name,args):
  calls.append(name);return {'characters':[{'id':'pkg'+x,'refs':[x],'name':x,'same_person_confirmed':True} for x in images]}
 async def image(x):return images[x],'image/png'
 wb.call=call;wb.image=image
 assert asyncio.run(ensure_npc(d,tid,before,{'list_characters':True}))
 after=d.capabilities.project_read('s')['state'];assert len(after['npc_cast'])==2
 for k in ('cast','shots','production_pipeline','review_holds'):assert after.get(k)==before.get(k)
 assert not asyncio.run(ensure_npc(d,tid,after,{})) and calls==['list_characters']
 assert context(d,after)['npc_cast']==after['npc_cast']
 evidence=Path(after['npc_cast_binding']['evidence_file']);raw=evidence.read_bytes();assert hashlib.sha256(raw).hexdigest()==after['npc_cast_binding']['evidence_sha256']
 p=d.capabilities.project_read('s');d.capabilities.project_write('s',p['revision'],{'cast':[{'asset_id':'newmain'}]})
 with pytest.raises(ValueError,match='Main cast changed'):asyncio.run(ensure_npc(d,tid,d.capabilities.project_read('s')['state'],{}))
 assert evidence.read_bytes()==raw

def test_pool_excludes_cast_unconfirmed_and_shared_identity(tmp_path):
 d,_,_,_=setup(tmp_path);_,pref=configure(d,tmp_path)
 actual={'characters':[{'id':'pkgextraA','refs':['extraA','cast1'],'same_person_confirmed':True},{'id':'pkgextraB','refs':['extraB'],'same_person_confirmed':False}]}
 assert eligible(actual,{'cast':[{'asset_id':'cast1'}]},pref)==[]
 actual={'characters':[{'id':'pkg'+x,'refs':[x,'same-person'],'same_person_confirmed':True} for x in ('extraA','extraB')]}
 assert len(eligible(actual,{'cast':[]},pref))==1

def test_authorization_quote_and_policy_tamper_rejected(tmp_path):
 d,_,_,_=setup(tmp_path);_,pref=configure(d,tmp_path)
 path=tmp_path/'director-production-preferences.json';value=json.loads(path.read_text(encoding="utf8"));value['authorization_quote']='fake';path.write_text(json.dumps(value))
 with pytest.raises(ValueError,match='authorization'):read(d)

def test_phone_audio_event_kept_but_visual_trajectory_rejected(tmp_path):
 d,_,_,_=setup(tmp_path);_,pref=configure(d,tmp_path)
 assert not visual_issues({'prompt':'Static phone on desk','shots':[{'action':'Stationary facial reaction'}],'soundscape':'phone falling impact sound'},pref)
 assert visual_issues({'prompt':'Phone falls and flips into her face'},pref)
 assert visual_issues({'prompt':'手机翻转递接'},pref)
 assert visual_issues({'prompt':'walking with exaggerated rapidly changing expressions'},pref)
 assert not visual_issues({'prompt':'stationary close-up with complex expressions'},pref)
 assert not visual_issues({'prompt':'walking with a simple natural smile'},pref)

def test_review_keeps_all_actual_identity_refs_not_first_three(tmp_path):
 d,store,_,tid=setup(tmp_path);task=store.create('s','video','actual');store.transition(task['task_id'],task['phase'],task['phase'],tool_args={'character_asset_ids':['cast1','extraA','extraB','extraC']},result={'assets':[{'id':'selected'}]})
 state={'cast':[{'asset_id':'cast1'}],'npc_cast':[{'asset_id':x} for x in ('extraA','extraB','extraC')]}
 assert review_references(d,'s',state,{'characters':[{'asset_id':'cast1'}]},{'asset_id':'selected'})==['cast1','extraA','extraB','extraC']
 assert REVIEW['function']['parameters']['properties']['reference_ids']['maxItems']==9

def test_proposal_context_preserves_decision_but_not_recursive_host_inputs():
 actual={'diagnosis':[{'fact':'real scene mismatch'}],'verification':[{'requirement':'exact dialogue','observable_test':'actual audio'}],'next_call':{'name':'submit_video','arguments':{'prompt':'exact parameters'}},'repair_context':{'full_source':'x'*90000},'plan_check':{'old':'y'*90000}}
 compact=proposal_context(actual)
 for k in ('diagnosis','verification','next_call'):assert compact[k]==actual[k]
 assert 'repair_context' not in compact and 'plan_check' not in compact
 assert actual['repair_context']['full_source']=='x'*90000


def test_native_submit_cannot_bypass_phone_static_rule(tmp_path):
 from director_v2.autonomous import AutonomousDirector
 from director_v2.production_sequence import raw_video_args
 d,store,wb,tid=setup(tmp_path);configure(d,tmp_path);state=d.capabilities.project_read('s')['state'];args=raw_video_args(state['shots'][0],state);args['prompt']='Phone falls and flips into her face'
 before=d.capabilities.project_read('s');catalog=asyncio.run(wb.tools())
 call={'id':'native-static-policy-test','function':{'name':'submit_video','arguments':json.dumps(args)}}
 out=asyncio.run(AutonomousDirector.invoke(d,tid,call,catalog))
 assert out['accepted'] is False and out['no_generation_submitted'] is True
 assert not wb.calls and before==d.capabilities.project_read('s')
