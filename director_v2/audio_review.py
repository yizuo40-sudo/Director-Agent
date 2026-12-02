"""CPU transcription of real Workbench audio, with source/time mapping and uncertainty."""
from __future__ import annotations
import asyncio
import hashlib
import json
import os
import subprocess
import sys
import re
import math
from array import array
from pathlib import Path
from .capabilities import tool

AUDIO_CONTRACT_VERSION = "audio-signal-dialogue-only-v2"
from .postprocess import DEFAULT_EDIT_DIR, DEFAULT_FFMPEG, _safe_name

def pcm_measurements(raw):
    samples=array('h');samples.frombytes(raw)
    if not samples:return {'audible':False,'decoded_samples':0,'scope':'signal_only'}
    power=sum(v*v for v in samples)/len(samples)
    rms_dbfs=20*math.log10(max(math.sqrt(power)/32768,1e-9))
    return {'audible':rms_dbfs>-55,'rms_dbfs':round(rms_dbfs,2),'decoded_samples':len(samples),
            'digital_silence':not any(samples),'clipped_fraction':sum(abs(v)>=32760 for v in samples)/len(samples),'scope':'signal_only_not_perceptual_quality'}

def signal_evidence(path):
    ffmpeg=Path(os.getenv('DIRECTOR_V2_FFMPEG') or DEFAULT_FFMPEG)
    result=subprocess.run([str(ffmpeg),'-v','error','-i',str(path),'-map','0:a:0','-vn','-ac','1','-ar','16000','-f','s16le','pipe:1'],capture_output=True,timeout=120)
    if result.returncode:return {'status':'unavailable','error':result.stderr.decode('utf8',errors='replace')[-400:]}
    return {'status':'measured',**pcm_measurements(result.stdout)}

def normalize_spoken_text(text):
    """Canonicalize typography and the observed unambiguous 鐘/钟 ASR variant.
    Raw ASR remains archived; never normalize synonyms, numbers or different spoken words.
    """
    import unicodedata
    return re.sub(r'[^\w\u4e00-\u9fff]','',unicodedata.normalize('NFKC',str(text)).translate(str.maketrans({'鐘':'钟'})))

def audio_contract_check(evidence,contract):
    """Only certify measurable audibility and exact expected transcription."""
    signal=evidence.get('signal') or {}
    if signal.get('status')!='measured':return 'unknown'
    if signal.get('audible') is False:
        # RMS alone cannot prove absent required foley or a defective intentional quiet take.
        # Preserve uncertainty; only measured digital silence is a confirmed absence.
        soundscape=str(contract.get('soundscape_en') or '')
        intentional_quiet=not contract.get('required_dialogue') and bool(re.match(r'^\s*(?:silence(?:[.,;:]|$)|静默|安静|无声)',soundscape,re.I))
        return 'fail' if signal.get('digital_silence') is True and signal.get('decoded_samples',0)>0 and not intentional_quiet else 'unknown'
    if signal.get('clipped_fraction',0)>.01:return 'fail'
    if any(contract.get(k) for k in ('require_speaker_identity','require_lip_sync','require_emotional_audio')):return 'unknown'
    lines=contract.get('required_dialogue') or []
    if isinstance(lines,dict):lines=list(lines.values())
    normalize=normalize_spoken_text
    expected=[normalize(line) for line in lines if normalize(line)]
    transcript=normalize(evidence.get('transcript',''))
    if not expected:
        # Signal energy and an empty ASR transcript cannot establish required
        # foley, ambience, silence quality or absence of unrecognized speech.
        # Unknown never becomes a retake trigger or a media approval.
        return 'unknown'
    if evidence.get('status')!='transcribed':return 'unknown'
    return 'pass' if all(transcript.count(line)==1 for line in expected) else 'unknown'

TRANSCRIBE = tool('transcribe_media_audio',
    'Read actual dialogue from a Workbench video or AgentEdits file using offline CPU ASR. Asset input creates/reuses a protected QA inspection copy via Workbench; this is not a formal edit or delivery. Returns timestamps and uncertainty, not speaker identity, emotion or lip-sync approval. Never supply expected screenplay as an ASR prompt.',
    {'asset_id':{'type':'string'},'filename':{'type':'string'},
     'start_seconds':{'type':'number','minimum':0,'maximum':3600},
     'duration_seconds':{'type':'number','minimum':0.25,'maximum':120}}, [])


def dialogue_findings(evidence, contract):
    """Detect confident repeated required lines; never infer speaker/acting quality."""
    if evidence.get('status')!='transcribed':
        return []
    normalize=normalize_spoken_text
    transcript=normalize(evidence.get('transcript',''))
    lines=contract.get('required_dialogue') or {}
    lines=list(lines.values()) if isinstance(lines,dict) else lines
    findings=[]
    for line in lines:
        expected=normalize(line)
        if len(expected)<2:
            continue
        occurrences=transcript.count(expected)
        if occurrences>1:
            findings.append({'requirement':'原剧本本镜对白不重复','priority':'hard','status':'fail',
                'times':[[s['start']+evidence.get('source_offset_seconds',0),s['end']+evidence.get('source_offset_seconds',0)] for s in evidence.get('segments',[])],
                'observed':f"真实音轨ASR转写中 '{line}' 出现{occurrences}次；转写：{evidence.get('transcript')}",
                'expected':f"本镜指定对白 '{line}' 出现一次；不是按提示词推定声音",
                'cause_hypothesis':'音轨可能重复对白；先核对可用时间区间，能裁取或修声音则不重拍',
                'confidence':'medium','evidence_file':evidence.get('evidence_file'),'evidence_type':'ASR, not speaker identity or human listening'})
    return findings


async def transcribe(director,sid,args,*,lib_dir=None,models_dir=None):
    if bool(args.get('asset_id')) == bool(args.get('filename')):
        raise ValueError('Exactly one asset_id or filename is required')
    runtime=director.capabilities.home/'audio-runtime'
    library=lib_dir or runtime/'lib'
    models=models_dir or runtime/'models'
    python=Path(os.getenv('DIRECTOR_ASR_PYTHON') or sys.executable).expanduser()
    if not python.is_file() or not (Path(library)/'faster_whisper').is_dir() or not Path(models).is_dir():
        return {'status':'unavailable','audio':'unknown','reason':'CPU audio runtime/model not installed; no audio conclusion possible'}
    directory=Path(os.getenv('DIRECTOR_V2_EDIT_DIR') or DEFAULT_EDIT_DIR).resolve()
    offset=float(args.get('start_seconds',0))
    if args.get('asset_id'):
        info=await director.workbench.call('inspect_asset_video',{'id':args['asset_id']})
        total=float(info['duration_seconds'])
        duration=float(args.get('duration_seconds',min(120,total-offset)))
        if offset+duration>total+0.01 or duration<=0:
            raise ValueError('Audio interval exceeds actual source duration')
        scope=hashlib.sha256(sid.encode()).hexdigest()[:8]
        name=f"qa_audio_{args['asset_id']}_{scope}_{round(offset*1000)}_{round(duration*1000)}.mp4"
        target=directory/_safe_name(name)
        params={'output_filename':name,'clips':[{'asset_id':args['asset_id'],'start_seconds':offset,'duration_seconds':duration}],
                'target_resolution':'720p','preserve_source':True,'overwrite':False}
        from .audio_inspection import ensure
        inspection=await ensure(director,sid,args,params,target)
        if inspection['status']!='ready':return inspection
        if inspection.get('inspection_file'):target=directory/_safe_name(inspection['inspection_file'])
    else:
        target=directory/_safe_name(args['filename'])
        if offset or args.get('duration_seconds'):
            raise ValueError('For a local edit file, transcribe the full file; interval requests use asset_id')
    target=target.resolve()
    if target.parent!=directory or not target.is_file():
        raise ValueError('Audio inspection source is unavailable or outside AgentEdits')
    with target.open('rb') as stream:
        digest=hashlib.file_digest(stream,'sha256').hexdigest()
    if args.get('asset_id') and digest!=inspection['file_sha256']:
        return {'status':'unknown','reason':'QA file changed after receipt validation; do not use it as audio evidence.'}
    folder=director.capabilities.record_root(sid)
    folder.mkdir(parents=True,exist_ok=True)
    transcript_path=folder/f'audio-{digest[:24]}.json'
    if not transcript_path.is_file():
        command=[str(python),'-I',str(Path(__file__).with_name('asr_worker.py')),
                 '--lib',str(Path(library).resolve()),'--models',str(Path(models).resolve()),
                 '--input',str(target),'--output',str(transcript_path)]
        result=await asyncio.to_thread(subprocess.run,command,capture_output=True,timeout=900)
        if result.returncode or not transcript_path.is_file():
            raise RuntimeError('CPU ASR failed: '+result.stderr.decode('utf8',errors='replace')[-1000:])
    evidence=json.loads(transcript_path.read_text(encoding='utf8'))
    uncertain=not evidence.get('segments') or any(float(s.get('avg_logprob',-100)) < -0.8 or float(s.get('no_speech_prob',1)) > .5 for s in evidence.get('segments',[]))
    output={**evidence,'source_asset_id':args.get('asset_id'),'source_filename':args.get('filename'),
            'inspection_file':target.name,'inspection_receipt':inspection if args.get('asset_id') else None,'source_sha256':digest,'source_offset_seconds':offset,
            'status':'uncertain' if uncertain else 'transcribed',
            'audio_quality':'unknown','speaker_identity':'unknown','lip_sync':'unknown'}
    output['signal']=await asyncio.to_thread(signal_evidence,target)
    output['verified_scope']='Decoded audible signal and ASR words only; not voice identity, emotion, lip sync or artistic sound quality.'
    reference=director.capabilities.archive_result(sid,'audio-evidence',json.dumps(output,ensure_ascii=False))
    return {**output,'evidence_file':reference['path']}
