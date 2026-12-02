import pytest,json
from pathlib import Path
from director_v2.interaction_admission import issues

def args(start,action):return {'shots':[{'start_state':start,'action':action}]}
def test_face_down_person_and_above_face_fall_rejected():
 out=issues(args('Su Tang is slumped face-down on a workstation desk.','The smartphone drops and hits her face.'))
 assert [x['issue'] for x in out]==['interaction_geometry_contradiction']

def test_supported_visible_target_is_not_rejected():
 assert not issues(args('A woman rests her cheek on her folded arm, exposed cheek facing upward.','The smartphone drops onto the upward-facing cheek and comes to rest supported by it.'))

def test_object_face_down_orientation_does_not_mean_actor_face_down():
 assert not issues(args('The smartphone is face-down on the desk beside a seated woman.','A second smartphone drops and hits her face.'))

def test_wrong_target_is_not_silently_rewritten():
 a=args('A woman is face-down on a table.','The phone falls onto the table.');assert not issues(a);assert 'table' in a['shots'][0]['action']
 # Scope is explicit contradiction only, not story/action approval.

@pytest.mark.parametrize('text',['若仍无音频证据则标记待验证，不阻塞交付。','Audio unverified but does not block final delivery.','Unknown motion: deliver anyway.'])
def test_unknown_waivers_rejected(text):assert issues({'shots':[]},{'next_step':text})[0]['issue']=='unknown_delivery_waiver'

@pytest.mark.parametrize('text',['音频未验证，不能交付。','不得将无音频证据标记为不阻塞交付。','Unknown evidence blocks delivery; obtain actual audio review.'])
def test_prohibitions_and_correct_holds_remain_valid(text):assert not issues({'shots':[]},{'next_step':text})

def test_actual_current_plan_rejected_without_media_verdict():
 fixture=json.loads(Path(__file__).with_name('interaction_plan_fixture.json').read_text(encoding='utf-8'))
 out=issues(fixture['arguments'],fixture['check'])
 assert {x['issue'] for x in out}=={'interaction_geometry_contradiction','unknown_delivery_waiver'}
 assert all('passed' not in item for item in out)
