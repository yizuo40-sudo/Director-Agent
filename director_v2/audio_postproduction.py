"""Assemble supplied audio stems on CPU; never synthesize or approve voices."""
from __future__ import annotations
import hashlib
import json
import math
import re
import subprocess
import tempfile
from pathlib import Path
from .postprocess import DEFAULT_EDIT_DIR, DEFAULT_FFMPEG, _safe_name


def probe_duration(tool, source):
    result=subprocess.run([str(tool),'-hide_banner','-i',str(source)],capture_output=True,
                          text=True,encoding='utf8',errors='replace',timeout=30)
    match=re.search(r'Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)',result.stderr)
    if not match or 'Audio:' not in result.stderr:
        raise ValueError('Audio source has no decodable audio duration')
    hours,minutes,seconds=map(float,match.groups())
    return hours*3600+minutes*60+seconds


def mix_stems(tracks,duration_seconds,*,audio_dir=None,ffmpeg=None):
    root=Path(audio_dir or DEFAULT_EDIT_DIR.parent).resolve()
    tool=Path(ffmpeg or DEFAULT_FFMPEG).resolve()
    duration=float(duration_seconds)
    if not math.isfinite(duration) or not 0<duration<=600 or not 1<=len(tracks)<=12:
        raise ValueError('Use 1-12 tracks and a finite duration up to 600 seconds')
    canonical=[];sources=[]
    for track in tracks:
        source=(root/_safe_name(track['filename'])).resolve()
        if source.parent!=root or source.suffix.lower() not in {'.wav','.mp3','.m4a','.flac','.aac','.ogg'}:
            raise ValueError('Audio stem must be an actual audio file in Deliverables')
        if not source.is_file():raise FileNotFoundError(source)
        start,begin,end,gain=map(float,(track.get('start',0),track['source_in'],track['source_out'],track.get('gain_db',0)))
        if (not all(map(math.isfinite,(start,begin,end,gain))) or start<0 or start>=duration
                or begin<0 or end<=begin or not -40<=gain<=12 or start+end-begin>duration+.02):
            raise ValueError('Invalid audio source range, timing or gain')
        if track['role'] not in {'dialogue','music','effect','ambience'}:raise ValueError('Unknown stem role')
        if end>probe_duration(tool,source)+.02:raise ValueError('Audio trim exceeds actual source duration')
        with source.open('rb') as stream:digest=hashlib.file_digest(stream,'sha256').hexdigest()
        canonical.append({'filename':source.name,'source_sha256':digest,'role':track['role'],
                          'start':start,'source_in':begin,'source_out':end,'gain_db':gain})
        sources.append(source)
    signature=hashlib.sha256(json.dumps({'tracks':canonical,'duration':duration,'version':'stems-cpu-v1'},
                                      sort_keys=True).encode()).hexdigest()
    output=root/('director_mix_'+signature[:20]+'.wav');receipt=output.with_suffix('.json')
    if output.is_file() and receipt.is_file():
        old=json.loads(receipt.read_text(encoding='utf8'))
        if old.get('intent_sha256')==signature and old.get('audio_sha256')==hashlib.sha256(output.read_bytes()).hexdigest():
            return {**old,'reused':True}
        raise ValueError('Existing content-addressed output changed; preserve it and reconcile')
    if output.exists() or receipt.exists():raise ValueError('Partial audio output needs reconciliation')
    filters=[];groups={k:[] for k in ('dialogue','music','effect','ambience')}
    for i,track in enumerate(canonical):
        label=f't{i}';delay=round(track['start']*1000)
        filters.append(f"[{i}:a:0]atrim=start={track['source_in']}:end={track['source_out']},asetpts=PTS-STARTPTS,aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,volume={track['gain_db']}dB,adelay={delay}:all=1,apad,atrim=duration={duration}[{label}]")
        groups[track['role']].append(label)
    buses=[]
    for role,labels in groups.items():
        if not labels:continue
        inputs=''.join(f'[{label}]' for label in labels)
        filters.append(inputs+f'amix=inputs={len(labels)}:normalize=0:duration=longest[{role}]')
        buses.append(role)
    ducked=bool(groups['dialogue'] and groups['music'])
    if ducked:
        filters.extend(['[dialogue]asplit=2[voice_out][voice_side]',
                        '[music][voice_side]sidechaincompress=threshold=0.02:ratio=8:attack=20:release=400[ducked_music]'])
        buses=[{'dialogue':'voice_out','music':'ducked_music'}.get(b,b) for b in buses]
    filters.append(''.join(f'[{b}]' for b in buses)+f'amix=inputs={len(buses)}:normalize=0:duration=longest,alimiter=limit=0.89125:level=false:latency=true,atrim=duration={duration}[mixed]')
    root.mkdir(parents=True,exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='director-stems-') as scratch:
        temporary=Path(scratch)/'mix.wav'
        command=[str(tool),'-v','error','-nostdin']
        for source in sources:command+=['-i',str(source)]
        command+=['-filter_complex',';'.join(filters),'-map','[mixed]','-c:a','pcm_s24le','-ar','48000','-ac','2',str(temporary)]
        result=subprocess.run(command,capture_output=True,text=True,encoding='utf8',errors='replace',timeout=600)
        if result.returncode or not temporary.is_file():raise RuntimeError('Audio mix failed: '+result.stderr[-800:])
        actual=probe_duration(tool,temporary)
        if abs(actual-duration)>.03:raise ValueError('Actual mixed duration differs from timeline')
        # Exclusive creation avoids silently replacing a concurrent or existing render.
        with output.open('xb') as dest,temporary.open('rb') as source:
            while chunk:=source.read(1024*1024):dest.write(chunk)
    proof={'audio_filename':output.name,'path':str(output),'audio_sha256':hashlib.sha256(output.read_bytes()).hexdigest(),
           'intent_sha256':signature,'tracks':canonical,'duration_seconds':actual,'sample_rate':48000,'channels':2,
           'music_ducked_by_dialogue':ducked,'reused':False,'status':'rendered_pending_sound_and_sync_review',
           'checks':{'voice_identity':'unknown','emotion':'unknown','lip_sync':'unknown','artistic_quality':'unknown'},
           'voice_generated':False,'media_approval_changed':False}
    with receipt.open('x',encoding='utf8') as dest:json.dump(proof,dest,ensure_ascii=False,indent=2)
    return proof
