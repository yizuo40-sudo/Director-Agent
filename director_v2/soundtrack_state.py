"""Version soundtracks and revoke stale sound/subtitle approval before mutation."""
import json
import hashlib
from .postprocess import _safe_name
from .workflow_evidence import full_review_approved

def active_revision(state):
    return (state.get('audio_postproduction') or {}).get('revision')

def intent_for(state,root_id,args):
    attempt=state.get('execution_attempt') or {}
    attempt_id=attempt.get('id','default') if isinstance(attempt,dict) else str(attempt)
    canonical=json.dumps(args,ensure_ascii=False,sort_keys=True,separators=(',',':'))
    return hashlib.sha256(f'{root_id}:{attempt_id}:replace_video_audio:{canonical}'.encode()).hexdigest()

def validate_replacement(state,args,intent):
    output=_safe_name(args['output_filename'])
    if not output.lower().endswith('.mp4'):raise ValueError('音轨替换输出须为新MP4文件')
    if output==args.get('filename'):raise ValueError('音轨替换必须保留原版，输出须使用新文件名')
    if '_subtitles_v2' in str(args.get('filename') or ''):
        raise ValueError('换音轨须使用无字幕母版，再按最终音轨重新制作字幕')
    for record in (state.get('soundtrack_operations') or {}).values():
        if record.get('output_filename')==output and record.get('intent_id')!=intent:
            raise ValueError('该输出文件名已有音轨制作意图，须保留旧版并使用新文件名')
    if not (state.get('soundtrack_operations') or {}).get(intent):
        existing=[(state.get(k) or {}).get('filename') for k in ('rough_cut','subtitles','delivery')]
        if output in existing:raise ValueError('音轨输出不得覆盖原剪辑、字幕版或交付片')
    current=state.get('audio_postproduction') or {}
    if current.get('intent_id')!=intent and current.get('status') in {'mutation_pending','needs_reconciliation'}:
        raise ValueError('原音轨制作回执仍待对账，不得再提交另一个换音轨操作')

def revoke_locks(director,root_id):
    director.update(root_id,picture_and_sound_locked=False,picture_lock_filename=None,
        picture_lock_plan_id=None,picture_lock_audio_revision=None,subtitle_audio_revision=None)

def begin(director,root_id,intent,args):
    root=director.store.get(root_id);sid=root['session_id']
    p=director.capabilities.project_read(sid);state=p['state']
    validate_replacement(state,args,intent)
    old=(state.get('soundtrack_operations') or {}).get(intent)
    if old:
        if active_revision(state)==intent and old.get('status') not in {'reviewed'}:revoke_locks(director,root_id)
        return
    snapshot={k:state.get(k) for k in ('audio_postproduction','subtitles','delivery')}
    snapshot['root_locks']={k:root['result'].get(k) for k in ('picture_and_sound_locked','picture_lock_filename','picture_lock_plan_id','picture_lock_audio_revision')}
    proof=director.capabilities.archive_result(sid,'pre-soundtrack-change',json.dumps(snapshot,ensure_ascii=False))
    operation={'intent_id':intent,'revision':intent,'status':'mutation_pending','script_revision':state.get('script_revision'),
        'source_filename':args.get('filename'),'source_asset_id':args.get('asset_id'),
        'audio_filename':args['audio_filename'],'output_filename':args['output_filename'],
        'previous_evidence':proof['path'],'review_evidence':None,'review_sha256':None}
    # Persist the fail-closed barrier BEFORE invoking the external audio tool.
    director.capabilities.project_write(sid,p['revision'],{
        'soundtrack_operations':{intent:operation},'audio_postproduction':operation,
        'subtitles':{'status':'invalidated_by_soundtrack_change','audio_revision':None},
        'delivery':{'status':'invalidated_by_soundtrack_change','audio_revision':None},
        'next_action':'音轨版本已变更；原声音审核和字幕时间码失效。保留原片，新版完成真实音画复审后再以最终音轨校时字幕。'})
    revoke_locks(director,root_id)

def complete(director,root_id,intent,result):
    sid=director.store.get(root_id)['session_id'];p=director.capabilities.project_read(sid)
    operation=(p['state'].get('soundtrack_operations') or {}).get(intent)
    if not operation:raise ValueError('音轨意图未保存，不能接纳替换结果')
    if operation.get('status') in {'reviewed','review_required'}:return
    proof=director.capabilities.archive_result(sid,'soundtrack-replacement-receipt',json.dumps(result,ensure_ascii=False))
    # A receipt is never perceptual approval, even when the external tool says done.
    patch={'status':'needs_reconciliation' if result.get('error') or result.get('accepted') is False else 'review_required',
           'receipt_evidence':proof['path'],'receipt_sha256':proof['sha256']}
    update={'soundtrack_operations':{intent:patch}}
    if active_revision(p['state'])==intent:update['audio_postproduction']=patch
    director.capabilities.project_write(sid,p['revision'],update)

def review_revision(state,filename):
    current=state.get('audio_postproduction') or {}
    if not current:return None
    if current.get('status') not in {'review_required','reviewed'}:return None
    if filename==current.get('output_filename'):return current['revision']
    subtitles=state.get('subtitles') or {}
    if subtitles.get('status')=='rendered_pending_final_review' and subtitles.get('filename')==filename and subtitles.get('audio_revision')==current['revision']:
        return current['revision']
    return None

def bind_review(director,sid,record,expected_revision):
    p=director.capabilities.project_read(sid);state=p['state']
    revision=review_revision(state,record.get('filename'))
    if active_revision(state) and (not revision or revision!=expected_revision):
        return {**record,'soundtrack_binding':'stale_or_unmatched','soundtrack_revision':None},False
    if not revision:return record,True  # Backwards-compatible original soundtrack.
    bound={**record,'soundtrack_revision':revision,'soundtrack_binding':'current'}
    proof=director.capabilities.archive_result(sid,'soundtrack-bound-media-review',json.dumps(bound,ensure_ascii=False))
    bound.update(evidence_file=proof['path'],evidence_sha256=proof['sha256'])
    if full_review_approved(bound) and bound.get('script_revision')==state.get('script_revision'):
        patch={'status':'reviewed','review_evidence':proof['path'],'review_sha256':proof['sha256']}
        director.capabilities.project_write(sid,p['revision'],{'audio_postproduction':patch,'soundtrack_operations':{revision:patch}})
    return bound,True

def subtitle_error(state,locked,filename):
    current=state.get('audio_postproduction') or {}
    if not current:return None
    if (current.get('status')!='reviewed' or locked.get('picture_lock_audio_revision')!=current.get('revision')
        or filename!=current.get('output_filename')):
        return '音轨已变更或新版声音尚未验收，旧字幕时间码不得沿用；先审查当前无字幕音画母版。'
    return None

def subtitle_complete(director,root_id,args,result):
    if result.get('error') or result.get('accepted') is False:return
    sid=director.store.get(root_id)['session_id'];p=director.capabilities.project_read(sid)
    revision=active_revision(p['state'])
    if not revision:return
    root=director.store.get(root_id)
    if subtitle_error(p['state'],root['result'],args['filename']):raise ValueError('字幕渲染期间音轨版本改变；结果保留但不能登记为当前字幕')
    proof=director.capabilities.archive_result(sid,'soundtrack-bound-subtitles',json.dumps({'arguments':args,'result':result,'audio_revision':revision},ensure_ascii=False))
    director.capabilities.project_write(sid,p['revision'],{'subtitles':{
        'status':'rendered_pending_final_review','filename':result['filename'],'source_filename':args['filename'],
        'audio_revision':revision,'evidence_file':proof['path'],'evidence_sha256':proof['sha256']}})
    director.update(root_id,subtitle_audio_revision=revision)

def delivery_error(state):
    current=state.get('audio_postproduction') or {}
    if not current:return None
    delivery=state.get('delivery') or {}
    if current.get('status')!='reviewed' or delivery.get('audio_revision')!=current.get('revision'):
        return '交付没有绑定当前已复审音轨版本，换音轨前的验收和字幕不得沿用'
    return None
