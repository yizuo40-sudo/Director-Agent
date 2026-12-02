from copy import deepcopy
import json
import pytest
from director_v2.identity_census import enforce,recheck_required,VERSION
from test_workflow_gaps import reviewed_fixture
from director_v2.production_sequence import pipeline_state,review_matches,phase_error

def person(region,relation='matches',ref='lead',visible=True):return {'region':region,'role':'lead' if relation=='matches' else 'colleague','reference_id':ref,'relation':relation,'face_visible':visible}
def record(people):return {'checks':{'identity':'pass','picture':'pass'},'observations':[{'at_seconds':.1,'visible_people':len(people),'people':people}],'findings':[]}

def test_seated_face_matching_same_lead_is_counted_as_duplicate():
 raw=record([person('center aisle walking'),person('near left seated')]);before=deepcopy(raw);r=enforce(raw,[.1],['lead'])
 assert r['checks']['identity']=='fail' and r['checks']['picture']=='fail' and r['identity_census']['duplicates'][0]['regions']==['center aisle walking','near left seated']
 assert raw==before and r['findings'][0]['status']=='fail'

def test_distinct_screenplay_colleagues_are_permitted():
 r=enforce(record([person('walking'),person('near left seated','distinct',None),person('near right seated','distinct',None)]),[.1],['lead'])
 assert r['checks']['identity']=='pass' and r['identity_census']['status']=='complete' and not r['findings']

@pytest.mark.parametrize('people',[None,[],[person('left','unknown',None)],[person('left','matches','made-up')],[person('left','matches','lead',False)]])
def test_incomplete_or_ambiguous_census_cannot_pass_identity_or_trigger_retake(people):
 raw=record(people or []);raw['observations'][0]['visible_people']=3 if people is None or not people else len(people)
 if people is None:raw['observations'][0].pop('people')
 r=enforce(raw,[.1],['lead']);assert r['checks']['identity']=='unknown' and r['identity_census']['status']=='needs_evidence' and not r['findings']

def test_every_supplied_time_needs_actual_census_and_old_hard_failure_stays():
 raw=record([person('walking')]);r=enforce(raw,[.1,1.5],['lead']);assert r['checks']['identity']=='unknown'
 raw['checks']['identity']='fail';r=enforce(raw,[.1,1.5],['lead']);assert r['checks']['identity']=='fail'

def test_same_clothes_and_similar_face_unknown_are_not_called_duplicate():
 r=enforce(record([person('walk'),person('right','unknown',None)]),[.1],['lead']);assert not r['identity_census']['duplicates'] and not r['findings']

def request_fixture(tmp_path):
 d,store,wb,tid=reviewed_fixture(tmp_path);p=d.capabilities.project_read('s');state=p['state'];review=store.get(tid)['result']['shot_reviews']['s0'];pipe=pipeline_state(state)
 actual=d.capabilities.archive_result('s','identity-objection',json.dumps({'asset_id':review['asset_id'],'status':'unknown'}))
 req={'status':'needs_census','asset_id':review['asset_id'],'plan_id':pipe['plan_id'],'script_revision':state['script_revision'],'scene_reference_sha256':review['scene_reference_sha256'],'evidence_file':actual['path'],'evidence_sha256':actual['sha256']}
 d.capabilities.project_write('s',p['revision'],{'identity_review_requests':{'s0':req}});return d,store,tid,d.capabilities.project_read('s')['state'],review

def test_targeted_matching_request_rechecks_once_version_without_approving_media(tmp_path):
 d,store,tid,state,review=request_fixture(tmp_path);assert recheck_required(state,'s0',review) and not review_matches(state,'s0',review)
 from pathlib import Path
 r=json.loads(Path(review['evidence_file']).read_text());r['asset_id']=review['asset_id'];r['identity_census']={'protocol':VERSION,'status':'needs_evidence'};a=d.capabilities.archive_result('s','actual-rereview',json.dumps(r));fresh={**review,'evidence_file':a['path'],'evidence_sha256':a['sha256'],'passed':False}
 assert not recheck_required(state,'s0',fresh) and review_matches(state,'s0',fresh)
 assert phase_error(state,'create_edit_timeline',{'s0':fresh})

def test_old_request_does_not_loop_on_changed_asset_and_lost_evidence_cannot_clear(tmp_path):
 d,store,tid,state,review=request_fixture(tmp_path);bad=deepcopy(state);bad['identity_review_requests']['s0']['asset_id']='old';assert not recheck_required(bad,'s0',review)
 bad=deepcopy(state);bad['identity_review_requests']['s0']['evidence_sha256']='tampered';assert recheck_required(bad,'s0',review)

def test_native_review_uses_targeted_observation_and_does_not_keep_uncounted_pass(tmp_path):
 import asyncio,base64
 from test_native_reliability import make_director
 from director_v2.media_review import review
 d,store,wb=make_director(tmp_path);p=d.capabilities.project_read('s')
 d.capabilities.project_write('s',p['revision'],{'script_revision':'v1','identity_review_requests':{'s0':{'asset_id':'actual','script_revision':'v1','requirements':['Inspect near left and near right seated faces, not just walking lead']}}})
 async def call(name,args):return {'id':'actual','duration_seconds':2.0,'preview_at_seconds':args['at_seconds'],'_images':[{'data':base64.b64encode(b'actual test-frame').decode(),'mime_type':'image/png'}]}
 async def image(asset):return b'actual reference','image/png'
 wb.call=call;wb.image=image;requests=[]
 def turn(sid,messages,*args,**kwargs):
  requests.append(messages)
  return {'content':json.dumps({'checks':{'picture':'pass','coverage':'pass','identity':'pass','subtitles':'pass'},'observations':[{'at_seconds':0,'foreground_people':1,'roles':['lead']}],'findings':[]})}
 d.kernel.director_turn=turn
 r=asyncio.run(review(d,'s',{'asset_id':'actual','times':[0],'reference_ids':['lead'],'include_audio':False,'contract':{'shot_id':'s0'}}))
 assert r['checks']['identity']=='unknown' and r['identity_census']['protocol']==VERSION
 assert r['contract']['identity_recheck_requirements']==['Inspect near left and near right seated faces, not just walking lead']
 assert 'ALL visible people' in str(requests) and r['raw_identity_model_result']['checks']['identity']=='pass'

def test_actual_bound_supplemental_frame_minimum_cannot_be_ignored():
 r=enforce(record([person('walking')]),[.1],['lead'],[{'at_seconds':.1,'minimum':3}]);assert r['checks']['identity']=='unknown' and not r['identity_census']['duplicates']
 r=enforce(record([person('walking')]),[.1],['lead'],[{'at_seconds':1.5,'minimum':3}]);assert r['checks']['identity']=='pass'
