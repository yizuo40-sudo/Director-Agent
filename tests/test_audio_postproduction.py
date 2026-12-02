import math
import wave
import struct
from pathlib import Path
import pytest
from director_v2.audio_postproduction import mix_stems
from director_v2.postprocess import DEFAULT_FFMPEG


def tones(root):
    for name,frequency,amp,voice in [('voice.wav',220,.6,True),('music.wav',880,.08,False)]:
        with wave.open(str(root/name),'wb') as out:
            out.setnchannels(1);out.setsampwidth(2);out.setframerate(48000)
            out.writeframes(b''.join(struct.pack('<h',round(32767*amp*math.sin(2*math.pi*frequency*i/48000)))
                                    if not voice or 2<=i/48000<4 else b'\x00\x00' for i in range(6*48000)))


def inputs():
    return [{'filename':'voice.wav','role':'dialogue','source_in':0,'source_out':6},
            {'filename':'music.wav','role':'music','source_in':0,'source_out':6}]


def amplitude(path,at,frequency):
    with wave.open(str(path),'rb') as source:
        assert source.getnchannels()==2 and source.getsampwidth()==3
        source.setpos(round(at*48000));data=source.readframes(4800)
    samples=[int.from_bytes(data[i:i+3],'little',signed=True)/(2**23) for i in range(0,len(data),6)]
    n=len(samples)
    return 2*abs(sum(v*complex(math.cos(-2*math.pi*frequency*i/48000),math.sin(-2*math.pi*frequency*i/48000))
                     for i,v in enumerate(samples)))/n


@pytest.mark.skipif(not DEFAULT_FFMPEG.is_file(),reason='Actual local CPU FFmpeg unavailable')
def test_real_mix_ducks_music_preserves_duration_and_reuses_identical_output(tmp_path):
    tones(tmp_path);before={p.name:p.read_bytes() for p in tmp_path.glob('*.wav')}
    result=mix_stems(inputs(),6,audio_dir=tmp_path)
    assert result['music_ducked_by_dialogue'] and abs(result['duration_seconds']-6)<.03
    assert all(v=='unknown' for v in result['checks'].values())
    output=Path(result['path'])
    quiet=amplitude(output,1,880);speech=amplitude(output,3,880)
    assert 20*math.log10(speech/quiet)<-10
    # Mono-to-stereo conversion uses equal-power (-3 dB) per channel.
    assert abs(amplitude(output,3,220)-.6/math.sqrt(2))<.002
    assert mix_stems(inputs(),6,audio_dir=tmp_path)['reused'] is True
    assert all((tmp_path/name).read_bytes()==data for name,data in before.items())
    output.write_bytes(b'changed')
    with pytest.raises(ValueError):mix_stems(inputs(),6,audio_dir=tmp_path)


@pytest.mark.parametrize('duration',[float('nan'),float('inf'),0,601])
def test_invalid_duration_fails_before_execution(tmp_path,duration):
    with pytest.raises(ValueError):mix_stems(inputs(),duration,audio_dir=tmp_path)


def test_parent_path_refused(tmp_path):
    with pytest.raises(ValueError):mix_stems([{'filename':'../voice.wav','role':'dialogue','source_in':0,'source_out':1}],1,audio_dir=tmp_path)


@pytest.mark.parametrize('changed_field',['script_revision','shots'])
def test_native_mix_binds_actual_plan_and_rebinding_preserves_old_evidence(tmp_path,monkeypatch,changed_field):
    import json
    import hashlib
    from copy import deepcopy
    from director_v2.capabilities import DirectorCapabilities
    from director_v2.production_sequence import pipeline_state
    caps=DirectorCapabilities(tmp_path,[])
    state={'script_revision':'script-v1','shot_plan_id':'stale-top-level-field',
           'shots':[{'shot_id':'SC1-01','action':'original'}],
           'review_holds':{'SC1-01':{'status':'unknown'}}}
    caps.project_write('s',0,state)
    monkeypatch.setattr('director_v2.audio_postproduction.mix_stems',lambda **kwargs:
                        {'audio_filename':'fixture.wav','reused':True,'checks':{'lip_sync':'unknown'},'media_approval_changed':False})
    before=caps.project_read('s')
    first=caps.call('s','prepare_postproduction_audio',{'tracks':[],'duration_seconds':1})
    assert first['shot_plan_id']==pipeline_state(before['state'])['plan_id']
    assert first['project_revision']==before['revision']
    assert first['script_revision']=='script-v1'
    assert caps.project_read('s')==before
    proof=Path(first['evidence_file']);original=proof.read_bytes()
    assert hashlib.sha256(original).hexdigest()==first['evidence_sha256']
    archived=json.loads(original)
    assert str(first['shot_plan_id']) in json.dumps(archived)
    changed=deepcopy(state)
    if changed_field=='script_revision':changed['script_revision']='script-v2'
    else:changed['shots'][0]['action']='revised action'
    caps.project_write('s',before['revision'],changed)
    current=caps.project_read('s')
    second=caps.call('s','prepare_postproduction_audio',{'tracks':[],'duration_seconds':1})
    assert second['shot_plan_id']==pipeline_state(current['state'])['plan_id']
    assert second['shot_plan_id']!=first['shot_plan_id']
    assert second['project_revision']==current['revision']
    assert second['evidence_file']!=first['evidence_file']
    assert proof.read_bytes()==original
    assert caps.project_read('s')==current
    assert current['state']['review_holds']['SC1-01']['status']=='unknown'
    assert second['checks']['lip_sync']=='unknown' and second['media_approval_changed'] is False
