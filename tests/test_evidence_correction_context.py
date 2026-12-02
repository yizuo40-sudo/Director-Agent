import asyncio,json
from copy import deepcopy
from pathlib import Path
from director_v2.media_review import evidence_json_turn,validate_review_result,ReviewProtocolError
from director_v2.kernel import HermesKernel
from test_review_request_recovery import make_director

def test_large_malformed_json_does_not_evict_contract_on_correction():
    contract='原镜头必须夜景且无对白，不能把未知当通过。'
    request={'role':'user','content':contract+' actual submitted tool schema '+('schema '*2500)}
    images={'role':'user','content':[{'type':'text','text':'ACTUAL same frame and identity reference'}, {'type':'image_url','image_url':{'url':'data:image/png;base64,AAAA'}}]}
    calls=[];archives=[]
    def turn(sid,messages,context,tools,**kwargs):
        actual=HermesKernel._director_context(messages,context,tools,32768,lambda:{'path':'archive.json'},8192)
        calls.append(deepcopy(actual))
        if len(calls)<3:return {'content':'{"truncated":"'+('bad output '*10000)}
        return {'content':json.dumps({'checks':{'coverage':'unknown'},'findings':[]})}
    d,archives=make_director(turn)
    result=asyncio.run(evidence_json_turn(d,'s',[request,images],'source only',thinking=True,result_validator=validate_review_result))
    assert result['checks']['coverage']=='unknown' and len(calls)==3 and len(archives)==2
    for actual in calls:
        assert request in actual and images in actual
        assert not any(x.get('role')=='assistant' for x in actual)
        assert not any('更早聊天资料' in str(x.get('content')) for x in actual)
    assert all(len(x)<=3 for x in calls)
    assert all(json.loads(x[2])['raw']==('{"truncated":"'+('bad output '*10000)).strip() for x in archives)

def test_scalar_schema_error_reuses_all_input_messages_and_is_bounded():
    sources=[{'role':'user','content':'actual contract'},{'role':'user','content':'actual evidence'}]
    calls=[]
    def turn(sid,messages,*args,**kwargs):
        calls.append(deepcopy(messages));return {'content':json.dumps({'checks':{'coverage':['pass']},'findings':[]})}
    d,archives=make_director(turn)
    try:asyncio.run(evidence_json_turn(d,'s',sources,'contract',result_validator=validate_review_result))
    except ReviewProtocolError:pass
    else:raise AssertionError('schema failure must remain held')
    assert len(calls)==len(archives)==3
    assert all(x[:2]==sources for x in calls)
    assert all(x[-1]['role']=='system' for x in calls[1:])
    assert calls[1][-1]==calls[2][-1]
