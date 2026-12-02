import asyncio,base64,json
from copy import deepcopy
import pytest
from director_v2.media_review import evidence_json_turn,validate_review_result,ReviewProtocolError
from director_v2.production_sequence import advance,pipeline_state,review_protocol_held,review_approved,phase_error
from director_v2.autonomous import AutonomousDirector
from test_review_request_recovery import make_director
from test_production_sequence import setup


def valid():return {"checks":{"picture":"pass","identity":"unknown","coverage":"unknown","subtitles":"pass","scene_consistency":"unknown"},"findings":[]}


@pytest.mark.parametrize('value',[["unknown"],{"status":"pass"},True,None])
def test_structured_status_rejected_without_coercion(value):
    candidate=valid();candidate['checks']['coverage']=value
    with pytest.raises(ValueError,match='scalar'):validate_review_result(candidate)
    assert candidate['checks']['coverage']==value


def test_schema_correction_reuses_actual_evidence_and_preserves_unknown():
    calls=[];bad=valid();bad['checks']['coverage']=['unknown'];messages=[{'role':'user','content':'actual source contract and sampled evidence'}]
    def turn(sid,conversation,context,tools,**options):
        calls.append(deepcopy(conversation));return {'content':json.dumps(bad if len(calls)==1 else valid())}
    d,archives=make_director(turn);result=asyncio.run(evidence_json_turn(d,'s',messages,'same standard',result_validator=validate_review_result))
    assert len(calls)==2 and calls[0][0]==calls[1][0]==messages[0] and result['checks']['coverage']=='unknown'
    assert len(archives)==1 and json.loads(archives[0][2])['raw']==json.dumps(bad)


def test_schema_failure_is_bounded_and_archives_each_actual_response():
    calls=[];bad=valid();bad['checks']['picture']=['pass','unknown']
    def turn(*args,**kwargs):calls.append(args);return {'content':json.dumps(bad)}
    d,archives=make_director(turn)
    with pytest.raises(ReviewProtocolError):asyncio.run(evidence_json_turn(d,'s',[{'role':'user','content':'evidence'}],'contract',result_validator=validate_review_result))
    assert len(calls)==3 and len(archives)==3


def test_protocol_hold_keeps_old_review_blocks_assembly_and_continues_other_shots(tmp_path,monkeypatch):
    d,store,wb,tid=setup(tmp_path);catalog=asyncio.run(wb.tools())
    for _ in range(3):asyncio.run(advance(d,tid,catalog))
    state=d.capabilities.project_read('s')['state'];take=pipeline_state(state)['takes']['s0'];old={'asset_id':take['asset_id'],'hard_failure':True,'passed':False,'prior_actual_failure':'preserve this'}
    d.update(tid,shot_reviews={'s0':old})
    calls=[];bad=valid();bad['checks']['picture']=['pass']
    def model(*args,**kwargs):calls.append(args);return {'content':json.dumps(bad)}
    d.kernel.director_turn=model
    async def preview(name,args):
        assert name=='preview_asset_video'
        return {'duration_seconds':5,'_images':[{'data':base64.b64encode(b'actual-target-frame').decode(),'mime_type':'image/png'}]}
    wb.call=preview
    params={'asset_id':take['asset_id'],'times':[.1,2,4.8],'reference_ids':['a1234567'],'contract':{'shot_id':'s0','required_events':['original event']},'include_audio':False}
    out=asyncio.run(AutonomousDirector.invoke(d,tid,{'id':'protocol-review','function':{'name':'review_media_evidence','arguments':json.dumps(params)}},catalog))
    after=d.capabilities.project_read('s')['state']
    assert out['protocol_error'] and len(calls)==3 and all(v=='unknown' for v in out['checks'].values())
    assert store.get(tid)['result']['shot_reviews']['s0']==old
    assert review_protocol_held(after,'s0') and not review_approved(after,'s0',old)
    assert phase_error(after,'create_edit_timeline',store.get(tid)['result']['shot_reviews'])
    # Fixture wrapper handles other real review steps, not the held shot.
    for _ in range(2):assert asyncio.run(advance(d,tid,catalog))
    assert len(d.review_calls)==2 and all(x['asset_id']!=take['asset_id'] for x in d.review_calls)
    assert asyncio.run(advance(d,tid,catalog)) is False
    assert store.get(tid)['phase']=='awaiting_system_evidence' and len(calls)==3
    assert after['production_pipeline']==state['production_pipeline']


    # Later actual valid review resolves only protocol hold; unknown media does not pass.
    d.kernel.director_turn=lambda *args,**kw:{'content':json.dumps(valid())}
    out=asyncio.run(AutonomousDirector.invoke(d,tid,{'id':'actual-valid-rereview','function':{'name':'review_media_evidence','arguments':json.dumps(params)}},catalog))
    after=d.capabilities.project_read('s')['state'];assert not review_protocol_held(after,'s0')
    assert after['media_review_protocol_holds']['s0']['status']=='resolved'
    assert after['media_review_protocol_holds']['s0']['resolved_by_evidence_file']==out['evidence_file']
    assert store.get(tid)['result']['shot_reviews']['s0']['passed'] is False
    assert not review_approved(after,'s0',store.get(tid)['result']['shot_reviews']['s0'])
