"""Durable, schema-bounded assembly of already reviewed takes, preserving audio."""
import asyncio
import json
import os
import subprocess
from pathlib import Path
from .production_sequence import digest,pipeline_state,review_approved,evidence_digest
from .postprocess import DEFAULT_EDIT_DIR,DEFAULT_FFMPEG
from .reliability import verify_file

def clip_sequence(state):
    p=pipeline_state(state);clips=[]
    for shot in state['shots']:
        asset=p['takes'][shot['shot_id']]['asset_id'];selected=(state.get('selected_ranges') or {}).get(shot['shot_id']) or {}
        start=0;duration=shot['edit_duration_s']
        if selected:
            if (selected.get('asset_id')!=asset or selected.get('plan_id')!=p['plan_id'] or selected.get('script_revision')!=state.get('script_revision') or
                selected.get('status')!='verified' or not selected.get('evidence_sha256') or selected['evidence_sha256']!=evidence_digest(selected.get('evidence_file'))):
                raise ValueError('选区间证据与当前素材、剧本或分镜不匹配')
            start=float(selected['source_in']);end=float(selected['source_out']);duration=end-start
            if start<0 or duration<=0 or abs(duration-shot['edit_duration_s'])>.05:raise ValueError('采用区间须正序且保留原剪辑时长；不能暗中删减必需剧情')
        clips.append({'asset_id':asset,'start_seconds':start,'duration_seconds':duration})
        for transition in shot.get('edit_after',[]):
            clips.append({'black':True,'duration_seconds':transition['duration'],'source_beats':transition['source_beats']})
    return clips

def chunk_sequence(clips):
    chunks=[];group=[];seconds=0
    for clip in clips:
        if group and (len(group)>=20 or seconds+clip['duration_seconds']>120):
            chunks.append(group);group=[];seconds=0
        group.append(clip);seconds+=clip['duration_seconds']
    if group:chunks.append(group)
    return chunks

def black_file(duration,aspect):
    directory=Path(os.getenv('DIRECTOR_V2_EDIT_DIR') or DEFAULT_EDIT_DIR)
    directory.mkdir(parents=True,exist_ok=True)
    name='script_black_'+digest([duration,aspect])+'.mp4';target=directory/name
    if target.is_file():return name
    size={'16:9':'1280x720','9:16':'720x1280','1:1':'720x720'}[aspect]
    ffmpeg=str(os.getenv('DIRECTOR_V2_FFMPEG') or DEFAULT_FFMPEG)
    temporary=directory/(target.stem+'.partial.mp4')
    result=subprocess.run([ffmpeg,'-v','error','-y','-f','lavfi','-i',f'color=c=black:s={size}:r=24',
        '-f','lavfi','-i','anullsrc=r=48000:cl=stereo','-t',str(duration),'-c:v','libx264','-c:a','aac','-shortest',str(temporary)],capture_output=True,timeout=60)
    if result.returncode:raise RuntimeError('原剧本黑屏转场未生成：'+result.stderr.decode('utf8',errors='replace')[-400:])
    temporary.replace(target)
    return name

async def advance(director,root_id,state,catalog):
    root=director.store.get(root_id);sid=root['session_id']
    reviews=root['result'].get('shot_reviews',{})
    if not all(review_approved(state,s['shot_id'],reviews.get(s['shot_id'])) for s in state['shots']):return False
    clips=clip_sequence(state);version=digest({'plan':pipeline_state(state)['plan_id'],'clips':clips})
    saved=root['result'].get('assembly') or {}
    if saved.get('version')!=version:saved={'version':version,'chunks':{}}
    if saved.get('filename'):
        # Actual assembly exists; the model may now review sound/picture and
        # author timed subtitles. Neither assembly nor prose is final approval.
        return False
    for clip in clips:
        if clip.get('black'):
            duration=clip['duration_seconds']
            filename=await asyncio.to_thread(black_file,duration,state.get('aspect','16:9'))
            clip.clear();clip.update(filename=filename,start_seconds=0,duration_seconds=duration)
    # Probe every actual selected source before any formal editing mutation.
    preflight=[]
    for clip in clips:
        if not clip.get('asset_id'):continue
        actual=await director.workbench.video_duration(clip['asset_id'])
        if clip['start_seconds']+clip['duration_seconds']>actual+.001:
            preflight.append({'asset_id':clip['asset_id'],'actual_duration_s':actual,'requested_start_s':clip['start_seconds'],'requested_duration_s':clip['duration_seconds'],'status':'needs_range_or_source_repair'})
    if preflight:
        proof=director.capabilities.archive_result(sid,'edit-preflight-hold',json.dumps({'plan_id':pipeline_state(state)['plan_id'],'script_revision':state.get('script_revision'),'gaps':preflight},ensure_ascii=False))
        director.wait_for(root_id,'awaiting_system_evidence',waiting_for='edit_source_evidence',
            missing_what='; '.join(str(item) for item in preflight),owner='system',timeout_seconds=300,response='剪辑前置缺少源片证据，已保存待补项。',
            current_tool='edit_preflight',edit_preflight_hold={**proof,'gaps':preflight})
        return False
    chunks=chunk_sequence(clips)
    for index,group in enumerate(chunks):
        key=str(index)
        if key in saved['chunks']:continue
        filename=f'episode_{version}_part{index+1}.mp4'
        args={'output_filename':filename,'clips':group,'aspect':state.get('aspect','16:9'),'target_resolution':'1080p','target_fps':24,'preserve_source':True,'overwrite':False}
        director.update(root_id,'editing',current_tool=f'assemble:{index+1}/{len(chunks)}')
        result=await director.invoke(root_id,{'id':'assemble-'+digest([version,index]),'function':{'name':'create_edit_timeline','arguments':json.dumps(args)}},catalog)
        if result.get('error'):raise RuntimeError('剪辑步骤未完成，首轮与验收进度保留：'+str(result['error']))
        file=await asyncio.to_thread(verify_file,filename)
        saved['chunks'][key]={**file,'duration_seconds':sum(c['duration_seconds'] for c in group)}
        director.update(root_id,assembly=saved)
        return True
    filename=f'episode_{version}_picture_sound.mp4'
    parts=[{'filename':saved['chunks'][str(i)]['filename'],'start_seconds':0,'duration_seconds':saved['chunks'][str(i)]['duration_seconds']} for i in range(len(chunks))]
    if len(parts)>20:raise RuntimeError('当前拼接超过400个源镜头，须扩展分层拼接；已保存全部分段文件。')
    args={'output_filename':filename,'clips':parts,'aspect':state.get('aspect','16:9'),'target_resolution':'1080p','preserve_source':True,'overwrite':False}
    director.update(root_id,'editing',current_tool='assemble:final')
    result=await director.invoke(root_id,{'id':'assemble-final-'+version,'function':{'name':'create_edit_timeline','arguments':json.dumps(args)}},catalog)
    if result.get('error'):raise RuntimeError('合并剪辑未完成：'+str(result['error']))
    file=await asyncio.to_thread(verify_file,filename)
    director.update(root_id,assembly={**saved,**file},current_tool='review_assembly')
    current=director.capabilities.project_read(sid)
    director.capabilities.project_write(sid,current['revision'],{'stage':'assembly_review','rough_cut':{**file,'version':version,'source_clips':clips,'scope':'unsubtitled_assembly_not_final_delivery'},'next_action':f'所有片段已验收且按顺序拼接；调用review_media_evidence审查{filename}的整片画面和真实声音。通过后依据实际音轨时间调用finish_reviewed_subtitles统一加字幕，再复验、登记交付；不得把无字幕剪辑标成已交付。'})
    return True

async def review_draft(director,root_id,filename):
    """Explicit CPU review draft; never a formal assembly, picture lock or delivery."""
    from .production_sequence import remaining
    from .postprocess import _safe_name
    root=director.store.get(root_id);sid=root['session_id'];state=director.capabilities.project_read(sid)['state']
    name=_safe_name(filename)
    if not name.startswith('review_draft_') or not name.endswith('.mp4'):raise ValueError('Draft output must use review_draft_*.mp4')
    if remaining(state) or not state.get('shots'):raise ValueError('Every first-pass source must exist before a full review draft')
    clips=clip_sequence(state)
    for clip in clips:
        if clip.get('asset_id'):
            actual=await director.workbench.video_duration(clip['asset_id'])
            if clip['start_seconds']+clip['duration_seconds']>actual+.001:raise ValueError('Draft source range exceeds actual file')
        elif clip.get('black'):
            seconds=clip['duration_seconds']
            file=await asyncio.to_thread(black_file,seconds,state.get('aspect','16:9'))
            clip.clear();clip.update(filename=file,start_seconds=0,duration_seconds=seconds)
    async def render(output,group,index):
        args={'output_filename':output,'clips':group,'aspect':state.get('aspect','16:9'),'target_resolution':'1080p','preserve_source':True,'overwrite':False}
        intent,status,saved=director.reliability.reserve(sid,root_id,'create_review_draft',args,'draft-'+digest([pipeline_state(state)['plan_id'],name,index]))
        if status=='unknown':raise ValueError('Draft receipt is unknown; reconcile it instead of rendering twice')
        if status=='acknowledged':return await asyncio.to_thread(verify_file,output)
        receipt=await director.workbench.call('create_edit_timeline',args)
        if receipt.get('error') or receipt.get('accepted') is False:raise ValueError('Draft render failed; retain unresolved receipt')
        file=await asyncio.to_thread(verify_file,output)
        director.reliability.acknowledge(intent,{**receipt,**file,'scope':'review_draft_not_final','approved':False})
        return file
    groups=chunk_sequence(clips);parts=[]
    for i,group in enumerate(groups):
        output=name if len(groups)==1 else name[:-4]+f'_part{i+1}.mp4'
        file=await render(output,group,i)
        parts.append({'filename':file['filename'],'start_seconds':0,'duration_seconds':sum(c['duration_seconds'] for c in group)})
    if len(parts)>20:raise ValueError('Draft needs another assembly layer; preserve part receipts')
    if len(parts)>1:file=await render(name,parts,'join')
    result={**file,'scope':'review_draft_not_final','approved':False,'plan_id':pipeline_state(state)['plan_id'],'source_clips':clips}
    proof=director.capabilities.archive_result(sid,'review-draft-receipt',json.dumps(result,ensure_ascii=False))
    return {**result,'evidence_file':proof['path'],'evidence_sha256':proof['sha256']}
