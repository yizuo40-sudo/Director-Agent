import json
from copy import deepcopy
from pathlib import Path
import pytest
from director_v2.sampling_scope import enforce,normalize_current_reviews
from director_v2.production_sequence import phase_error
from test_workflow_gaps import reviewed_fixture

def motion_record():
 return {'kind':'host_media_review','scope':'sampled_frames','asset_id':'actual','checks':{'picture':'fail','coverage':'fail','identity':'pass','subtitles':'pass','scene_consistency':'pass','audio':'pass','continuous_action':'unknown'},'findings':[{'priority':'hard','status':'fail','requirement':'手一滑，手机掉落砸在脸上。','expected':'Visible slip, fall and impact.','observed':'The phone is held against her face. No visual evidence of a slip, fall or impact. The motion is static/controlled.','times':[.1,1,1.85]}],'defects':['The slip and impact are missing.'],'decision':'retake'}

def test_sparse_absence_is_unknown_not_failure_or_pass():
 r=motion_record();before=deepcopy(r);out,changed=enforce(r)
 assert changed and r==before and out['findings'][0]['status']=='unknown'
 assert out['checks']['picture']=='unknown' and out['checks']['coverage']=='unknown'
 assert out['checks']['continuous_action']=='unknown' and out['decision']=='need_evidence'
 assert out['unverified_defect_claims']==before['defects'] and not out['defects']
 assert not enforce(out)[1]

@pytest.mark.parametrize('observed',['The phone strikes the desk instead of her face.','Wrong text/version label is visible. No slip is visible.','The message text is replaced by grey placeholder blocks.','A duplicate character and no impact are visible.'])
def test_visible_wrong_target_text_or_cast_failure_retained(observed):
 r=motion_record();r['findings'][0]['observed']=observed;out,changed=enforce(r)
 assert not changed and out['findings'][0]['status']=='fail'

def test_mixed_actual_content_failure_stays_hard():
 r=motion_record();r['findings'].append({'priority':'hard','status':'fail','requirement':'Original scene at night','observed':'Bright outdoor daylight is visible.'})
 out,changed=enforce(r);assert changed and out['checks']['picture']=='fail'
 assert out['findings'][1]['status']=='fail'
 r['scope']='full_media';assert not enforce(r)[1]

def test_actual_review_migration_preserves_original_and_unknown_assembly_gate(tmp_path):
 d,store,wb,tid=reviewed_fixture(tmp_path);old=store.get(tid)['result']['shot_reviews']['s0'];r=motion_record();r['asset_id']=old['asset_id'];proof=d.capabilities.archive_result('s','sparse-motion-test',json.dumps(r))
 review={**old,'checks':r['checks'],'hard_failure':True,'passed':False,'evidence_file':proof['path'],'evidence_sha256':proof['sha256']};reviews=store.get(tid)['result']['shot_reviews'];d.update(tid,shot_reviews={**reviews,'s0':review});p=d.capabilities.project_read('s')
 d.capabilities.project_write('s',p['revision'],{'deferred_repairs':{'s0':{**review,'status':'needs_plan_revision'}},'review_holds':{'s0':{**review,'status':'unknown','requirements':['actual continuous slip and impact']}}})
 data=Path(proof['path']).read_bytes();take=d.capabilities.project_read('s')['state']['production_pipeline']['takes']['s0']
 assert normalize_current_reviews(d,tid)==1
 fresh=store.get(tid)['result']['shot_reviews']['s0'];state=d.capabilities.project_read('s')['state']
 assert not fresh['hard_failure'] and not fresh['passed'] and fresh['checks']['coverage']=='unknown'
 assert state['deferred_repairs']['s0']['status']=='needs_evidence' and state['review_holds']['s0']['status']=='unknown'
 assert state['production_pipeline']['takes']['s0']==take and Path(proof['path']).read_bytes()==data
 assert phase_error(state,'create_edit_timeline',store.get(tid)['result']['shot_reviews'])
 assert normalize_current_reviews(d,tid)==0


def test_floor_to_ceiling_scene_mismatch_is_not_a_temporal_claim():
 r=motion_record();r['findings'][0].update(requirement='落地玻璃墙、深色木桌、午後自然光',expected='落地玻璃墙和深色木桌',observed='未见落地玻璃墙，实际为百叶窗和浅色木桌。')
 assert not enforce(r)[1]
