"""Distinguish limited detector marks from an overall media verdict."""
import json


def flags(record):
    from .production_sequence import review_passed
    from .workflow_evidence import full_review_approved
    checks=record.get('checks') or {}
    overall=bool(full_review_approved(record) and review_passed(checks)
        and checks.get('scene_consistency')=='pass'
        and all(v in {'pass','not_applicable'} for v in checks.values()))
    return {'passed':overall,'limited_checks_passed':review_passed(checks),
        'review_scope':record.get('scope'),'approval_schema':'full-media-v1'}


def normalize_existing(director,root_id):
    from .production_sequence import evidence_digest
    from .scene_reference import evidence
    root=director.store.get(root_id);reviews=(root.get('result') or {}).get('shot_reviews',{});updates={}
    for shot_id,review in reviews.items():
        if review.get('approval_schema')=='full-media-v1':continue
        sha,record=evidence(review.get('evidence_file'))
        valid=bool(sha and sha==review.get('evidence_sha256') and record.get('asset_id')==review.get('asset_id'))
        values=flags(record) if valid else {'passed':False,'limited_checks_passed':False,'review_scope':'unverified','approval_schema':'full-media-v1'}
        updates[shot_id]={**review,**values}
    if updates:
        director.capabilities.archive_result(root['session_id'],'superseded-review-verdict-flags',json.dumps({
            'old_records':{k:reviews[k] for k in updates},'reason':'Actual sampled/unknown evidence cannot be an overall media pass'},ensure_ascii=False))
        director.update(root_id,shot_reviews={**reviews,**updates})
    return bool(updates)
