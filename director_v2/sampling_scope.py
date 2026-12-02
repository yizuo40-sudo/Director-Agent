"""Sparse stills cannot disprove a brief event between sampled timestamps."""
from copy import deepcopy
import json
import re

VERSION = 'sampled-temporal-uncertainty-v1'
MOTION = re.compile(r'\b(?:slip\w*|fall\w*|drop\w*|impact|strik\w*|hitting|hits|throw\w*|travel\w*|mid.air|blink\w*)\b|手.{0,3}滑|滑落|打滑|滑脱|掉落|坠落|下落|跌落|砸|撞|摔|闪烁', re.I)
ABSENCE = re.compile(r'\b(no|not|never|missing|without|static|controlled)\b|未|没有|没见|缺失|静止|缺乏', re.I)
STATIC = re.compile(r'text|message|label|version|duplicate|extra person|文字|字符|消息|版本|字幕|重复人物', re.I)
WRONG_TARGET = re.compile(r'(hit|struck|strike|throw).{0,30}(desk|table|floor)|砸.{0,12}[桌地]|摔.{0,12}[桌地]', re.I)

def temporal_absence(finding):
    if finding.get('status') != 'fail':return False
    observed = str(finding.get('observed') or '')
    expected = str(finding.get('requirement') or '') + ' ' + str(finding.get('expected') or '')
    if STATIC.search(observed) or WRONG_TARGET.search(observed):return False
    return bool(MOTION.search(expected) and ABSENCE.search(observed))

def enforce(record):
    """Return a new conservative record; never mutate or approve its source."""
    if record.get('scope') != 'sampled_frames' or record.get('sampling_scope_version') == VERSION:return record, False
    fresh = deepcopy(record);changed = []
    for index, finding in enumerate(fresh.get('findings') or []):
        if temporal_absence(finding):
            original = deepcopy(finding)
            finding.update(status='unknown', evidence_basis='sparse_stills_temporal_inference', evidence_limit='A brief event may occur between supplied stills. These images do not prove its absence; obtain actual continuous motion evidence.')
            changed.append({'finding_index':index,'original_finding':original})
    fresh['sampling_scope_version'] = VERSION
    if not changed:return fresh, False
    checks = fresh['checks'];remaining = [f for f in fresh.get('findings', []) if f.get('priority') == 'hard' and f.get('status') == 'fail']
    checks['continuous_action'] = 'unknown'
    if not remaining:
        if checks.get('coverage') == 'fail':checks['coverage'] = 'unknown'
        if checks.get('picture') == 'fail' and not any(checks.get(k) == 'fail' for k in ('identity','subtitles','scene_consistency')):checks['picture'] = 'unknown'
        fresh['unverified_defect_claims'] = fresh.get('defects', []);fresh['defects'] = [];fresh['decision'] = 'need_evidence'
    fresh['sampling_scope_corrections'] = changed
    fresh['next_action'] = 'Preserve source and contract. Obtain continuous video evidence for temporal claims; do not retake based only on absence in sparse stills. Other actual visible failures retain their gates.'
    return fresh, True

def normalize_current_reviews(director, root_id):
    """Migrate only current, hash-valid reviews; keep the old evidence archived."""
    from .production_sequence import review_matches
    from .scene_reference import evidence
    from .media_approval import flags
    from .workflow_evidence import reconcile_deferred_review
    root = director.store.get(root_id);sid = root['session_id'];reviews = (root.get('result') or {}).get('shot_reviews', {});count = 0
    for shot_id, review in reviews.items():
        state = director.capabilities.project_read(sid)['state']
        if not review_matches(state, shot_id, review):continue
        sha, original = evidence(review.get('evidence_file'))
        if not sha or sha != review.get('evidence_sha256'):continue
        corrected, changed = enforce(original)
        if not changed:continue
        corrected['superseded_sampling_inference'] = {'path':review['evidence_file'],'sha256':sha}
        archive = director.capabilities.archive_result(sid, 'sampling-scope-corrected-review', json.dumps(corrected, ensure_ascii=False))
        updated = {**review, **flags(corrected), 'checks':corrected['checks'], 'evidence_file':archive['path'], 'evidence_sha256':archive['sha256'], 'sampling_scope_version':VERSION, 'hard_failure':any(corrected['checks'].get(k) == 'fail' for k in ('picture','identity','coverage','audio','subtitles','scene_consistency'))}
        latest = director.store.get(root_id)['result'].get('shot_reviews', {});director.update(root_id, shot_reviews={**latest, shot_id:updated})
        reconcile_deferred_review(director, sid, shot_id, updated);count += 1
    return count
