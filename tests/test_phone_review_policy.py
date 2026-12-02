from copy import deepcopy
import json
from pathlib import Path
import pytest
from director_v2.phone_review_policy import enforce,normalize_current_reviews
from director_v2.media_approval import flags
from test_workflow_gaps import reviewed_fixture

def record():
 return {'kind':'host_media_review','scope':'sampled_frames','contract':{'shot_id':'s0','phone_story_text_presentation':{'mode':'postproduction_floating_phone_chat','policy_sha256':'test-policy','messages':[{'text':'好的，顾总。','spoken':False}]}},'checks':{'picture':'fail','coverage':'unknown','identity':'not_applicable','subtitles':'pass','scene_consistency':'unknown','audio':'unknown','continuous_action':'unknown'},'findings':[{'requirement':'Phone reply text 好的，顾总。','priority':'hard','status':'fail','observed':'Phone screen shows garbled Chinese text, the reply is not legible.'}],'defects':['Phone screen text does not match the required message content.'],'decision':'retake','repair':{'change':['Regenerate legible phone glyphs']}}

def test_lettering_exemption_never_approves_source_or_final():
 r=record();before=deepcopy(r);out,changed=enforce(r)
 assert changed and r==before and out['findings'][0]['status']=='not_applicable'
 assert out['checks']['picture']=='unknown' and out['checks']['coverage']=='unknown'
 assert all(out['checks'][k]=='unknown' for k in ('audio','continuous_action','scene_consistency'))
 assert not flags(out)['passed'] and out['decision']=='need_evidence' and not out['repair']['change']
 assert out['policy_conflicting_defect_claims']==before['defects'] and out['phone_story_text_status']=='postproduction_pending' and not enforce(out)[1]

@pytest.mark.parametrize('change',['no_binding','no_messages','wrong_mode','full_media','wrong_text_source'])
def test_other_sources_not_exempt(change):
 r=record()
 if change=='no_binding':r['contract'].pop('phone_story_text_presentation')
 if change=='no_messages':r['contract']['phone_story_text_presentation']['messages']=[]
 if change=='wrong_mode':r['contract']['phone_story_text_presentation']['mode']='generate_text'
 if change=='full_media':r['scope']='full_media'
 if change=='wrong_text_source':r['findings'][0].update(observed='Computer report text 第47版 is garbled.',requirement='Computer report 第47版')
 assert not enforce(r)[1]

@pytest.mark.parametrize('observed',['The phone is deformed and text is garbled.','The phone has extra fingers and unreadable text.','手机掉落过程异常，同时消息乱码。','Phone screen text is illegible and wrong character is visible.'])
def test_mixed_observation_not_exempt(observed):
 r=record();r['findings'][0]['observed']=observed;assert not enforce(r)[1]

@pytest.mark.parametrize('key',['identity','scene_consistency','audio','subtitles','continuous_action'])
def test_other_hard_check_retained(key):
 r=record();r['checks'][key]='fail';r['findings'].append({'priority':'hard','status':'fail','requirement':key,'observed':'Actual separate defect'});r['defects'].append('Actual separate defect');out,changed=enforce(r)
 assert changed and out['checks'][key]=='fail' and out['checks']['picture']=='fail' and out['findings'][1]['status']=='fail' and 'Actual separate defect' in out['defects'] and not flags(out)['passed']

def test_unclassified_defect_retained():
 r=record();r['defects'].append('Unclassified defect');out,changed=enforce(r);assert changed and out['checks']['picture']=='fail' and out['defects']==['Unclassified defect']

def test_native_migration_preserves_evidence_takes_and_unknown_hold(tmp_path,monkeypatch):
 d,store,wb,tid=reviewed_fixture(tmp_path);reviews=store.get(tid)['result']['shot_reviews'];old=reviews['s0'];r=record();r['asset_id']=old['asset_id'];proof=d.capabilities.archive_result('s','test-phone-mismatch',json.dumps(r));old={**old,'passed':False,'hard_failure':True,'checks':r['checks'],'evidence_file':proof['path'],'evidence_sha256':proof['sha256']};d.update(tid,shot_reviews={**reviews,'s0':old})
 p=d.capabilities.project_read('s');d.capabilities.project_write('s',p['revision'],{'deferred_repairs':{'s0':{**old,'status':'needs_plan_revision'}},'review_holds':{'s0':{**old,'status':'unknown','requirements':['Full motion and audio']}}});monkeypatch.setattr('director_v2.phone_chat.review_contract',lambda state,contract:contract)
 raw=Path(proof['path']).read_bytes();take=d.capabilities.project_read('s')['state']['production_pipeline']['takes']['s0'];assert normalize_current_reviews(d,tid)==1
 fresh=store.get(tid)['result']['shot_reviews']['s0'];s=d.capabilities.project_read('s')['state'];assert not fresh['hard_failure'] and not fresh['passed'] and fresh['checks']['picture']=='unknown'
 assert s['deferred_repairs']['s0']['status']=='needs_evidence' and s['review_holds']['s0']['status']=='unknown' and s['review_holds']['s0']['requirements']==['Full motion and audio']
 assert s['production_pipeline']['takes']['s0']==take and Path(proof['path']).read_bytes()==raw and fresh['evidence_file']!=proof['path'] and normalize_current_reviews(d,tid)==0
