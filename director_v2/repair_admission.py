"""Permit a checked retake candidate, never approve its uncorrected media."""
import json
from pathlib import Path


def targeted_plan_matches(plan,shot_id,plan_id,script_revision):
    snap=plan.get('capability_snapshot') or {}
    basis=plan.get('targeted_repair_basis') or {}
    return (snap.get('shot_id')==shot_id and snap.get('plan_id')==plan_id
        and snap.get('script_revision')==script_revision
        and basis.get('status')=='verified_targeted_repair'
        and basis.get('shot_id')==shot_id and basis.get('plan_id')==plan_id
        and basis.get('script_revision')==script_revision
        and basis.get('asset_id')==snap.get('asset_id')
        and basis.get('review_evidence_sha256')==snap.get('review_evidence_sha256')
        and plan.get('scope') in (shot_id, f'{shot_id} only'))


def admitted_plan(state,shot_id,review,args=None):
    from .production_sequence import pipeline_state,review_matches,digest,evidence_digest
    from .scene_reference import reference_for,evidence
    execution=state.get('execution_attempt') or {};pipe=pipeline_state(state)
    take=pipe.get('takes',{}).get(shot_id) or {};attempt=int(take.get('attempt',0))+1
    if execution.get('shot_id')!=shot_id or not 1<=attempt<=3:return None
    scope_replay_id=execution.get('scope_replay_id')
    expected_scope=f'materialized-prompt-replay-44-{shot_id}'
    if scope_replay_id not in (None,expected_scope):return None
    expected_id=('retake-'+digest([pipe['plan_id'],shot_id,attempt]) if scope_replay_id is None
        else 'retake-'+digest([pipe['plan_id'],shot_id,attempt,scope_replay_id]))
    if execution.get('id')!=expected_id:return None
    if not review_matches(state,shot_id,review) or review.get('hard_failure') is not True:return None
    sha,grant=evidence(execution.get('repair_admission_file'))
    if not sha or sha!=execution.get('repair_admission_sha256') or grant.get('kind')!='checked_retake_admission':return None
    binding={'asset_id':take['asset_id'],'plan_id':pipe['plan_id'],'script_revision':state.get('script_revision'),
        'review_sha256':review.get('evidence_sha256'),'attempt_id':execution['id'],'attempt':attempt,
        'scope_replay_id':scope_replay_id}
    if any(grant.get(k)!=v for k,v in binding.items()):return None
    ref=reference_for(state,shot_id)
    if not ref or grant.get('scene_asset_id')!=ref['asset_id'] or grant.get('scene_reference_sha256')!=ref['evidence_sha256']:return None
    sha,plan=evidence(grant.get('checked_plan_file'))
    if not sha or sha!=grant.get('checked_plan_sha256'):return None
    check=plan.get('plan_check') or {};call=plan.get('next_call') or {}
    if (plan.get('ready_for_execution') is not True or plan.get('schema_valid') is not True
        or check.get('accepted') is not True or check.get('violations') or call.get('name')!='submit_video'
        or not isinstance(call.get('arguments'),dict) or call['arguments']!=grant.get('candidate_arguments')):return None
    from .failure_diagnosis import bound_plan
    if not bound_plan(plan,review,shot_id,pipe['plan_id']):return None
    if plan.get('targeted_repair_basis') and not targeted_plan_matches(plan,shot_id,pipe['plan_id'],state.get('script_revision')):return None
    from .interaction_admission import issues
    if issues(call['arguments'],check):return None
    from .media_review import h3_prompt_issues
    if h3_prompt_issues(call['arguments']):return None
    if args is not None and args!=call['arguments']:
        from .production_sequence import prepare_source_video_args
        prepared=prepare_source_video_args({**call['arguments'],'scene_asset_id':ref['asset_id']})
        if args!=prepared:return None
    return {**plan,'checked_evidence_file':grant['checked_plan_file']}


def save_admission(director,sid,state,shot_id,review,diagnosis,scope_replay_id=None):
    from .production_sequence import pipeline_state,review_matches,digest
    from .scene_reference import reference_for,evidence
    pipe=pipeline_state(state);take=pipe['takes'][shot_id];attempt=int(take.get('attempt',0))+1
    if not 1<=attempt<=3 or not review_matches(state,shot_id,review) or review.get('hard_failure') is not True:
        raise ValueError('Only a bound actual hard failure within the unchanged retake budget may admit a checked repair')
    path=diagnosis.get('checked_evidence_file');sha,proof=evidence(path)
    if not path or director.capabilities.record_root(sid) not in Path(path).resolve().parents or not sha:
        raise ValueError('Checked retake plan has no actual project archive')
    call=proof.get('next_call') or {};check=proof.get('plan_check') or {}
    if (proof.get('ready_for_execution') is not True or proof.get('schema_valid') is not True
        or check.get('accepted') is not True or check.get('violations')
        or call.get('name')!='submit_video' or call!=diagnosis.get('next_call')):
        raise ValueError('The actual archived candidate has not passed independent pre-execution review')
    from .failure_diagnosis import bound_plan
    if not bound_plan(proof,review,shot_id,pipe['plan_id']):raise ValueError('Checked candidate lacks a current shot/plan/evidence-bound diagnosis')
    if proof.get('targeted_repair_basis') and not targeted_plan_matches(proof,shot_id,pipe['plan_id'],state.get('script_revision')):
        raise ValueError('Checked candidate targets a different shot, plan, script revision, or repair decision')
    from .interaction_admission import issues
    preflight=issues(call.get('arguments') or {},check)
    if preflight:raise ValueError('Interaction plan has explicit contradictions or an unknown delivery waiver: '+json.dumps(preflight,ensure_ascii=False))
    from .media_review import h3_prompt_issues
    prompt_issues=h3_prompt_issues(call.get('arguments') or {})
    if prompt_issues:raise ValueError('H3 candidate contains compiler-rejected negative wording: '+json.dumps(prompt_issues,ensure_ascii=False))
    ref=reference_for(state,shot_id)
    if not ref:raise ValueError('Actual scene reference remains unreviewed')
    expected_scope=f'materialized-prompt-replay-44-{shot_id}'
    if scope_replay_id not in (None,expected_scope):
        raise ValueError('Prompt-replay admission is not bound to the exact materialized shot scope')
    attempt_id=('retake-'+digest([pipe['plan_id'],shot_id,attempt]) if scope_replay_id is None
        else 'retake-'+digest([pipe['plan_id'],shot_id,attempt,scope_replay_id]))
    grant={'kind':'checked_retake_admission','asset_id':take['asset_id'],'plan_id':pipe['plan_id'],
        'script_revision':state.get('script_revision'),'review_sha256':review['evidence_sha256'],
        'review_file':review['evidence_file'],'attempt_id':attempt_id,'attempt':attempt,
        'scope_replay_id':scope_replay_id,
        'scene_asset_id':ref['asset_id'],'scene_reference_sha256':ref['evidence_sha256'],
        'checked_plan_file':path,'checked_plan_sha256':sha,'candidate_arguments':call['arguments'],
        'scope':'Only this checked retake input; all original media holds remain unknown until actual rereview'}
    archive=director.capabilities.archive_result(sid,'checked-retake-admission',json.dumps(grant,ensure_ascii=False))
    return {'id':attempt_id,'shot_id':shot_id,'reason':diagnosis.get('diagnosis'),
        'scope_replay_id':scope_replay_id,
        'repair_admission_file':archive['path'],'repair_admission_sha256':archive['sha256']}
