"""Isolated CPU-only speech evidence worker. Never uses screenplay as an ASR prompt."""
from pathlib import Path
import argparse
import json
import os
import sys

def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--lib',required=True)
    parser.add_argument('--models',required=True)
    parser.add_argument('--input')
    parser.add_argument('--output')
    parser.add_argument('--download',action='store_true')
    args=parser.parse_args()
    os.environ['HF_HOME']=str(Path(args.models).resolve())
    os.environ['HF_HUB_DISABLE_TELEMETRY']='1'
    sys.path.insert(0,str(Path(args.lib).resolve()))
    from faster_whisper import WhisperModel
    model=WhisperModel('small',device='cpu',compute_type='int8',cpu_threads=4,
                       download_root=args.models,local_files_only=not args.download)
    if not args.input:
        print(json.dumps({'ready':True,'model':'Systran/faster-whisper-small','device':'cpu','precision':'int8'}))
        return
    segments,info=model.transcribe(args.input,language='zh',beam_size=5,word_timestamps=True,
                                   condition_on_previous_text=False,vad_filter=True)
    records=[]
    for segment in segments:
        records.append({'start':segment.start,'end':segment.end,'text':segment.text,
            'avg_logprob':segment.avg_logprob,'no_speech_prob':segment.no_speech_prob,
            'words':[{'start':w.start,'end':w.end,'word':w.word,'probability':w.probability} for w in segment.words or []]})
    result={'kind':'asr_evidence','model':'Systran/faster-whisper-small','device':'cpu','precision':'int8',
            'language':info.language,'duration':info.duration,'segments':records,
            'transcript':''.join(s['text'] for s in records),
            'limitations':'Machine transcription; does not certify speaker identity, emotion, sound design, or lip sync. No script prompt was supplied.'}
    Path(args.output).write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding='utf8')
    print(json.dumps({'segments':len(records),'saved':args.output}))

if __name__=='__main__':main()
