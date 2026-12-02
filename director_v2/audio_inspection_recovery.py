"""One native CPU reconciliation for exact QA output collisions; no media waiver."""
import json
from .audio_inspection import VERSION

async def advance(director,root_id):
    if await director.busy():return False
    from .production_sequence import review_matches
    from .scene_reference import evidence
    root=director.store.get(root_id);sid=root['session_id'];state=director.capabilities.project_read(sid)['state']
    marks=(root.get('result') or {}).get('audio_inspection_recovery_attempts') or {}
    for shot,review in ((root.get('result') or {}).get('shot_reviews') or {}).items():
        if not review_matches(state,shot,review):continue
        sha,record=evidence(review.get('evidence_file'))
        if not sha or sha!=review.get('evidence_sha256') or 'Output already exists' not in str(record.get('audio_evidence',{}).get('error','')):continue
        key=review['asset_id']+':'+sha+':'+VERSION
        if key in marks:continue
        director.update(root_id,'planning',current_tool='audio_reconcile:'+shot,audio_inspection_recovery_attempts={**marks,key:{'status':'started','source_review_file':review['evidence_file']}})
        from .audio_review import transcribe,audio_contract_check,dialogue_findings,AUDIO_CONTRACT_VERSION
        try:audio=await transcribe(director,sid,{'asset_id':review['asset_id']})
        except Exception as exc:audio={'status':'unavailable','error':str(exc),'audio_quality':'unknown'}
        latest=director.store.get(root_id);fresh=director.capabilities.project_read(sid)['state'];current=latest.get('result',{}).get('shot_reviews',{}).get(shot) or {}
        audio_sha,audio_doc=evidence(audio.get('evidence_file'))
        audio_valid=bool(audio_sha and audio_doc.get('source_asset_id')==review['asset_id'] and audio_doc.get('source_sha256') and audio_doc.get('source_offset_seconds',0)==0 and audio_doc=={k:v for k,v in audio.items() if k!='evidence_file'})
        success=bool(audio_valid and current.get('evidence_sha256')==sha and review_matches(fresh,shot,current))
        completion={'status':'evidence_recovered' if success else 'still_unknown','source_review_file':review['evidence_file'],'audio_evidence_file':audio.get('evidence_file'),'error':audio.get('error') or audio.get('reason')}
        director.update(root_id,audio_inspection_recovery_attempts={**latest.get('result',{}).get('audio_inspection_recovery_attempts',{}),key:completion})
        if not success:return True
        record['audio_evidence']=audio;record.setdefault('checks',{})['audio']=audio_contract_check(audio,record.get('contract') or {})
        record['audio_contract_version']=AUDIO_CONTRACT_VERSION
        record['audio_check_scope']='Decoded signal and ASR dialogue only; empty transcript does not approve foley, ambience, silence quality, voice, emotion or lip sync.'
        extra=dialogue_findings(audio,record.get('contract') or {});record['findings']=[*(record.get('findings') or []),*extra]
        if extra:record['checks']['audio']='fail'
        record['audio_inspection_recovery']={'protocol':VERSION,'source_review_file':review['evidence_file'],'source_review_sha256':sha,'scope':'CPU source audio evidence only; all other unknown and full-media gates remain.'}
        archived=director.capabilities.archive_result(sid,'audio-reconciled-media-review',json.dumps(record,ensure_ascii=False))
        from .media_approval import flags
        updated={**current,'checks':record['checks'],'evidence_file':archived['path'],'evidence_sha256':archived['sha256'],**flags(record),'hard_failure':any(record['checks'].get(k)=='fail' for k in ('picture','identity','coverage','audio','subtitles'))}
        reviews=director.store.get(root_id).get('result',{}).get('shot_reviews',{})
        if reviews.get(shot,{}).get('evidence_sha256')!=sha:return True
        director.update(root_id,shot_reviews={**reviews,shot:updated})
        from .workflow_evidence import reconcile_deferred_review
        reconcile_deferred_review(director,sid,shot,updated)
        return True
    return False
