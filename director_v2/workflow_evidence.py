"""Explicit evidence scope and actionable queues; no verdict from absent perception."""
from .production_sequence import pipeline_state,review_matches,review_approved

def full_review_approved(record):
    checks=record.get('checks') or {}
    if record.get('kind')!='host_media_review' or record.get('scope')!='full_media':return False
    if not all(checks.get(k)=='pass' for k in ('picture','coverage','audio','continuous_action')):return False
    audio=record.get('audio_evidence') or {}
    if audio.get('audio_quality')!='pass' or audio.get('sound_design')!='pass':return False
    if (record.get('contract') or {}).get('required_dialogue'):
        if not all(audio.get(k)=='pass' for k in ('speaker_identity','emotion','lip_sync')):return False
    return True

def review_work_queue(state,reviews):
    """Only wait once all selected takes have actual reviews and no active retake path."""
    if not state.get('shots'):return None
    if not all(review_matches(state,s['shot_id'],reviews.get(s['shot_id'])) for s in state['shots']):return None
    pipe=pipeline_state(state);queue=[]
    from .candidate_safety import pending_for
    if any(pending_for(state,key) for key in pipe.get('takes',{})):return None
    for shot in state['shots']:
        key=shot['shot_id'];v=reviews[key]
        if review_approved(state,key,v):continue
        deferred=(state.get('deferred_repairs') or {}).get(key) or {}
        if v.get('hard_failure'):
            bound=(deferred.get('asset_id')==v.get('asset_id') and deferred.get('plan_id')==pipe['plan_id'] and deferred.get('script_revision')==state.get('script_revision') and deferred.get('evidence_sha256')==v.get('evidence_sha256'))
            safety=(state.get('candidate_review_queue') or {}).get(key) or {}
            safety_held=safety.get('plan_id')==pipe['plan_id'] and safety.get('status') in {'needs_evidence','needs_human_review'}
            if not safety_held and (not bound or deferred.get('status') not in {'needs_local_repair','needs_evidence','needs_plan_revision','needs_capability'}):return None
        queue.append({'shot_id':key,'asset_id':v['asset_id'],'plan_id':pipe['plan_id'],'script_revision':state.get('script_revision'),'evidence_file':v['evidence_file'],'evidence_sha256':v['evidence_sha256'],'work':deferred.get('status') if v.get('hard_failure') else 'needs_full_review_evidence','checks':v.get('checks',{}),'required_action':shot['action']})
    return queue or None


def reconcile_deferred_review(director,sid,shot_id,review):
    import json
    from .production_sequence import evidence_digest
    p=director.capabilities.project_read(sid);state=p['state'];pipe=pipeline_state(state)
    if not review_matches(state,shot_id,review):return
    old=(state.get('deferred_repairs') or {}).get(shot_id) or {}
    hold=(state.get('review_holds') or {}).get(shot_id) or {}
    if not old and not hold:return
    binding={k:review[k] for k in ('asset_id','plan_id','script_revision','evidence_file','evidence_sha256')}
    patch={}
    if old and (old.get('asset_id')!=review['asset_id'] or old.get('evidence_sha256')!=review['evidence_sha256']):
        previous=director.capabilities.archive_result(sid,'superseded-deferred-review',json.dumps(old,ensure_ascii=False))
        status=('needs_local_repair' if int(pipe['takes'][shot_id].get('attempt',0))>=3 else 'needs_plan_revision') if review.get('hard_failure') else 'needs_evidence'
        patch['deferred_repairs']={shot_id:{**binding,'status':status,'previous_binding_evidence':previous['path'],
            'generation_attempts':int(pipe['takes'][shot_id].get('attempt',0)),'required_action':next(s['action'] for s in state['shots'] if s['shot_id']==shot_id),
            'checks':review.get('checks',{}),'reason':'Latest selected repair has been reviewed; retain every remaining unknown and preserve previous failed version.'}}
    if hold and (hold.get('asset_id')!=review['asset_id'] or hold.get('evidence_sha256')!=review['evidence_sha256']):
        patch['review_holds']={shot_id:{**binding,'status':'unknown','requirements':hold.get('requirements',[]),
            'checks':review.get('checks',{}),'reason':'Updated evidence binding does not imply full approval.'}}
    if patch:director.capabilities.project_write(sid,p['revision'],patch)
