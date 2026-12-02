import pytest
from director_v2.audio_review import audio_contract_check,dialogue_findings,AUDIO_CONTRACT_VERSION
from director_v2.production_sequence import review_passed

def signal_evidence(status='transcribed',text='',audible=True,**signal):
 return {'status':status,'transcript':text,'segments':[],'signal':{'status':'measured','audible':audible,'decoded_samples':16000,'digital_silence':False,'clipped_fraction':0,**signal}}

@pytest.mark.parametrize('contract',[
 {'required_dialogue':[],'soundscape_en':'Light rhythmic footsteps in a quiet office.'},
 {'required_dialogue':[],'soundscape_en':'Fabric rustle and bed creak.'},
 {'required_dialogue':[],'soundscape_en':'Silence, at most a faint slow exhale.'},
 {},
])
def test_empty_asr_with_signal_does_not_approve_non_dialogue_sound(contract):
 assert audio_contract_check(signal_evidence(),contract)=='unknown'
 assert dialogue_findings(signal_evidence(),contract)==[]

def test_uncertain_or_unavailable_transcription_does_not_approve_audio():
 for status in ['uncertain','unavailable']:
  assert audio_contract_check(signal_evidence(status),{'required_dialogue':[]})=='unknown'

def test_unexpected_transcript_does_not_approve_no_dialogue_contract():
 assert audio_contract_check(signal_evidence(text='hello'),{'required_dialogue':[]})=='unknown'

def test_digital_silence_cannot_satisfy_required_foley():
 assert audio_contract_check(signal_evidence(audible=False,digital_silence=True),{'soundscape_en':'Rhythmic footsteps.'})=='fail'

def test_intentionally_quiet_contract_keeps_perceptual_uncertainty():
 assert audio_contract_check(signal_evidence(audible=False,digital_silence=True),{'soundscape_en':'Silence, perhaps a faint breath.'})=='unknown'

def test_hard_clipping_signal_failure_is_preserved():
 assert audio_contract_check(signal_evidence(clipped_fraction=.02),{'required_dialogue':[]})=='fail'

def test_exact_required_dialogue_keeps_limited_text_result():
 e=signal_evidence(text='testing');c={'required_dialogue':['testing']}
 assert audio_contract_check(e,c)=='pass'
 for key in ['require_speaker_identity','require_lip_sync','require_emotional_audio']:
  assert audio_contract_check(e,{**c,key:True})=='unknown'

def test_unknown_audio_blocks_review_without_hard_failure_findings():
 e=signal_evidence();c={'soundscape_en':'Footsteps.'}
 checks={'picture':'pass','coverage':'pass','audio':audio_contract_check(e,c),'subtitles':'pass','identity':'pass'}
 assert not review_passed(checks)
 assert dialogue_findings(e,c)==[]
 assert AUDIO_CONTRACT_VERSION=='audio-signal-dialogue-only-v2'
