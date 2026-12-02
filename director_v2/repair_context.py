"""Same actual source and scene context for planner/critic; no media approval."""
import hashlib
import re
VERSION='source-scene-context-v1'

def _locked_script_scene(text, scene_id):
    """Read the scene-level heading used by the locked screenplay format.

    Some approved scripts use ``**场景：...**`` followed by a short location
    description, rather than the episode-planning ``### 【场景...】`` format
    parsed by production_sequence.scene_sections. Only the pre-shot scene block
    is returned; shot prose is never promoted to scene-wide constraints.
    """
    if not isinstance(text, str) or not isinstance(scene_id, str):
        return None
    headings=list(re.finditer(r'(?m)^\*\*场景[：:](.*?)\*\*\s*$',text))
    if not headings:
        return None
    number=re.search(r'(\d+)$',scene_id)
    if len(headings)==1:
        index=0
    elif number and 1 <= int(number.group(1)) <= len(headings):
        index=int(number.group(1))-1
    else:
        return None
    heading=headings[index]
    next_scene=headings[index+1].start() if index+1<len(headings) else len(text)
    first_shot=re.search(r'(?m)^\*\*S\d+\*\*\s*$',text[heading.end():next_scene])
    end=heading.end()+first_shot.start() if first_shot else next_scene
    excerpt=text[heading.start():end].strip()
    if not excerpt:
        return None
    return {'scene_id':scene_id,'text':excerpt,'source':'locked_script_scene_heading'}

def build(director,sid,reviewed,source):
    read=getattr(director.capabilities,'project_read',None)
    if not read:return {'protocol':VERSION,'status':'unavailable'}
    state=read(sid)['state'];contract=reviewed['contract'];shot_id=contract.get('shot_id')
    from .production_sequence import scene_sections,pipeline_state
    from .scene_reference import reference_for,evidence
    text=(state.get('script') or {}).get('text','')
    shot=next((s for s in state.get('shots',[]) if s.get('shot_id')==shot_id),None)
    scene=next((s for s in scene_sections(text) if shot and s['scene_id']==shot.get('scene_id')),None)
    if scene is None and shot:
        scene=_locked_script_scene(text,shot.get('scene_id'))
    pipe=pipeline_state(state) if shot else {}
    current=(pipe.get('takes') or {}).get(shot_id) or {}
    bound=bool(shot and current.get('asset_id')==reviewed.get('asset_id') and state.get('script_revision')==reviewed.get('script_revision'))
    ref=reference_for(state,shot_id) if bound else None
    if ref and (ref['asset_id']!=reviewed.get('scene_asset_id') or ref['evidence_sha256']!=reviewed.get('scene_reference_sha256')):ref=None
    scene_review=None
    if ref:
        review_sha,proof=evidence(ref.get('evidence_file'))
        if (review_sha==ref.get('evidence_sha256') and proof.get('kind')=='scene_reference_review'
            and proof.get('scope')=='actual_nine_grid_image' and proof.get('asset_id')==ref.get('asset_id')
            and proof.get('image_sha256')==ref.get('image_sha256') and proof.get('contract')==ref.get('contract')
            and isinstance(proof.get('panels'),list) and len(proof['panels'])==9
            and all(proof.get('checks',{}).get(k)=='pass' for k in
                ('nine_panel_layout','same_location','spatial_consistency','lighting','required_props','no_people_or_overlays','visual_style_consistency'))):
            scene_review={'kind':proof['kind'],'scope':proof['scope'],'evidence_sha256':review_sha,
                'checks':proof['checks'],'panels':proof['panels'],'defects':proof.get('defects',[])}
    from .cinematic_preferences import context
    preferences=context(director,state)
    return {'production_preferences':preferences,'protocol':VERSION,'status':'bound' if bound and scene and ref else 'incomplete',
        'script_revision':state.get('script_revision'),'script_sha256':hashlib.sha256(text.encode()).hexdigest(),
        'plan_id':pipe.get('plan_id'),'shot_id':shot_id,'asset_id':reviewed.get('asset_id'),
        'original_scene':scene if bound else None,
        'scene_reference':{k:ref[k] for k in ('asset_id','image_sha256','evidence_sha256','contract')} if ref else None,
        'scene_reference_review':scene_review,
        'source_task_id':source.get('task_id') if source else None,'source_job_id':source.get('job_id') if source else None,
        'authority':'Original screenplay and approved scene contract outrank old generation parameters. Scene text is context; only current shot events belong in this take. Missing evidence stays unknown.'}

def recovery_protocol(state,shot,review,pending):
    if pending.get('status')!='needs_plan_revision' or pending.get('source_scene_recovery_protocol')==VERSION:return None
    from .production_sequence import pipeline_state
    from .scene_reference import evidence,reference_for
    pipe=pipeline_state(state);take=(pipe.get('takes') or {}).get(shot['shot_id']) or {}
    if not take.get('asset_id'):return None
    if any(pending.get(k)!=v for k,v in {'asset_id':take['asset_id'],'plan_id':pipe['plan_id'],'script_revision':state.get('script_revision'),'evidence_sha256':review.get('evidence_sha256')}.items()):return None
    sha,plan=evidence(pending.get('plan_evidence_file'))
    if not sha or plan.get('repair_context',{}).get('protocol')==VERSION or plan.get('next_call') or plan.get('plan_check',{}).get('accepted') is not False:return None
    ref=reference_for(state,shot['shot_id'])
    from .production_sequence import scene_sections
    if not ref or not any(s['scene_id']==shot.get('scene_id') for s in scene_sections(state['script']['text'])):return None
    return VERSION
