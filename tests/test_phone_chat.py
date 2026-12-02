import copy,hashlib,json,pytest
from pathlib import Path
from director_v2 import phone_chat as pc
from director_v2.production_sequence import pipeline_state

def state(tmp_path):
 s={'script':{'text':'收到信息好的'},'script_revision':'original','shots':[{'shot_id':'A','edit_duration_s':2}], 'production_pipeline':{}}
 plan=pipeline_state(s)['plan_id'];s['production_pipeline']={'plan_id':plan,'takes':{'A':{'asset_id':'source','plan_id':plan}}}
 p={'approved_by':'user','authorization_quote':'后期气泡','mode':'postproduction_floating_phone_chat','script_revision':'original','script_sha256':hashlib.sha256(s['script']['text'].encode()).hexdigest(),'plan_id':plan,'cues':{'A':{'messages':[{'text':'收到信息','sender':'角色甲','source_char_index':0,'spoken':False},{'text':'好的','sender':'角色乙','source_char_index':4,'spoken':False}]}},'style':{},'source_text_requirement':'源片手机无需汉字','final_text_requirement':'后期必须实际显示'}
 f=tmp_path/'decision.json';f.write_text(json.dumps(p,ensure_ascii=False),encoding='utf-8');p.update(authorization_evidence_file=str(f),authorization_evidence_sha256=hashlib.sha256(f.read_bytes()).hexdigest());s['phone_story_text_presentation']=p
 s['rough_cut']={'filename':'actual.mp4','sha256':'actualhash','source_clips':[{'asset_id':'source','start_seconds':0,'duration_seconds':2}]};return s

def cues():return [{'shot_id':'A','message_index':0,'start':0,'end':1,'x':.05,'y':.1,'side':'left'},{'shot_id':'A','message_index':1,'start':1,'end':2,'x':.55,'y':.4,'side':'right'}]
def actual(monkeypatch):monkeypatch.setattr('director_v2.reliability.verify_file',lambda n:{'sha256':'actualhash'})

def test_user_policy_only_changes_literal_stage_never_original_story(tmp_path):
 s=state(tmp_path);original=copy.deepcopy(s['shots']);c={'shot_id':'A','required_events':['看手机再打字'],'continuous_action':True};out=pc.review_contract(s,c)
 assert s['shots']==original and out['required_events']==c['required_events'] and out['continuous_action'] is True
 assert 'phone_story_text_presentation' not in c and out['phone_story_text_presentation']['messages'][1]['text']=='好的'
 assert not pc.review_matches(s,'A',{'passed':True})
 assert pc.review_matches(s,'A',{'phone_story_text_policy_sha256':pc.digest(s['phone_story_text_presentation'])})

def test_changed_script_cannot_reuse_approval(tmp_path):
 s=state(tmp_path);s['script']['text']+='新剧情'
 with pytest.raises(ValueError):pc.policy(s)

def test_forged_message_or_sender_cannot_reuse_authorization(tmp_path):
 s=state(tmp_path);s['phone_story_text_presentation']['cues']['A']['messages'][0]['sender']='伪造联系人'
 with pytest.raises(ValueError):pc.policy(s)

def test_exact_original_messages_resolve_only_actual_timeline(tmp_path,monkeypatch):
 actual(monkeypatch);s=state(tmp_path);out=pc.resolve_cues(s,cues());assert [x['text'] for x in out]==['收到信息','好的'];assert out[0]['sender']=='角色甲'
 s['rough_cut']['source_clips'][0]['duration_seconds']=3
 with pytest.raises(ValueError):pc.resolve_cues(s,cues())

@pytest.mark.parametrize('change',['missing','duplicate','outside','nonfinite','unsafe','negative_index'])
def test_incomplete_wrong_timed_or_unsafe_cues_block(tmp_path,monkeypatch,change):
 actual(monkeypatch);s=state(tmp_path);c=cues()
 if change=='missing':c.pop()
 if change=='duplicate':c.append(c[0])
 if change=='outside':c[1]['end']=3
 if change=='nonfinite':c[1]['start']=float('nan')
 if change=='unsafe':c[1]['y']=.9
 if change=='negative_index':c[0]['message_index']=-1
 with pytest.raises(ValueError):pc.resolve_cues(s,c)

def test_render_receipt_does_not_pass_final_text(tmp_path):
 s=state(tmp_path);s['delivery']={'filename':'result.mp4'};s['phone_chat_render']={'filename':'result.mp4','policy_sha256':pc.digest(s['phone_story_text_presentation']),'cues_sha256':'actual'}
 assert pc.delivery_error(s)

def test_rounded_vectors_escape_override_and_no_spoken_cues():
 from director_v2.postprocess import phone_chat_events
 text=phone_chat_events([{'text':'消息{\\an1}','sender':'角色甲','side':'right','x':.1,'y':.1,'start':0,'end':2}],1024,576)
 assert '\\p1' in text and '\\bord0' in text and '｛＼an1｝' in text and '&H00CEEFCF&' in text
 with pytest.raises(ValueError):phone_chat_events([{'text':'很'*100,'side':'left','x':.1,'y':.1,'start':0,'end':2}],1024,576)

def test_native_schema_accepts_real_message_refs_and_rejects_invented_text():
 from director_v2.autonomous import SUBTITLES
 from jsonschema import validate,ValidationError
 args={'filename':'actual.mp4','cues':[],'phone_chat_cues':cues()};validate(args,SUBTITLES['function']['parameters'])
 args['phone_chat_cues'][0]['text']='虚构台词'
 with pytest.raises(ValidationError):validate(args,SUBTITLES['function']['parameters'])
