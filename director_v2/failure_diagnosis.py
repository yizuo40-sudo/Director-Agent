"""Evidence-bound repair triage. Exposure is not runtime or artistic competence."""
VERSION='capability-first-diagnosis-v1'
CATEGORIES=('capability_gap','execution_fault','logic_fault','evidence_gap','uncertain')
def snapshot(reviewed,allowed,source,context):
    audio=reviewed.get('audio_evidence') or {}
    return {'protocol':VERSION,'asset_id':reviewed.get('asset_id'),'script_revision':reviewed.get('script_revision'),
        'review_evidence_sha256':reviewed.get('evidence_sha256'),'evidence_file':reviewed.get('evidence_file'),
        'shot_id':reviewed.get('shot_id') or (reviewed.get('contract') or {}).get('shot_id'),
        'plan_id':reviewed.get('plan_id'),'exposed_tools':sorted(allowed),
        'runtime_verification':'unknown','source_receipt_available':bool(source),'source_scene_binding':context.get('status'),
        'unknown_checks':[k for k,v in (reviewed.get('checks') or {}).items() if v=='unknown'],
        'audio_limitations':audio.get('limitations'),
        'meaning':'Only actual schemas are exposed; installation and model claims do not prove capability. Unknown checks require evidence, not a new take. Causes remain hypotheses until reproduced.'}
def targeted_repair_basis(reviewed,snapshot,user_instruction):
    """A verified, user-scoped hard failure is enough to plan one local correction."""
    import re
    if not isinstance(user_instruction,str) or not user_instruction.strip():return None
    shot_id=snapshot.get('shot_id')
    if not shot_id or snapshot.get('source_scene_binding')!='bound' or not snapshot.get('review_evidence_sha256'):
        return None
    targets=list(dict.fromkeys(re.findall(r'(?i)(?<![A-Z0-9])S\d{2}(?![A-Z0-9])',user_instruction)))
    if targets!=[shot_id]:return None
    failures=[]
    for item in reviewed.get('findings') or []:
        if (isinstance(item,dict) and item.get('priority')=='hard' and item.get('status')=='fail'
            and isinstance(item.get('observed'),str) and item['observed'].strip()):
            failures.append({'requirement':item.get('requirement'),'observed':item['observed']})
    if not failures:return None
    return {'status':'verified_targeted_repair','shot_id':shot_id,'plan_id':snapshot.get('plan_id'),
        'script_revision':snapshot.get('script_revision'),'asset_id':snapshot.get('asset_id'),
        'review_evidence_sha256':snapshot.get('review_evidence_sha256'),
        'source_scene_binding':'bound','hard_failures':failures}


def issues(proposal,snapshot,targeted_basis=None):
    assessment=proposal.get('problem_assessment');call=proposal.get('next_call')
    if not call and proposal.get('decision')=='need_evidence':return []
    result=[]
    def reject(issue):
        result.append({'issue':issue,'evidence':{'asset_id':snapshot.get('asset_id'),'protocol':VERSION},
            'required_change':'先查能力、实际回执与方案逻辑；缺能力先补并验证，缺证据先取证，不反复补拍。'})
    if not isinstance(assessment,dict):
        reject('修复前缺少能力/执行/逻辑诊断');return result
    category=assessment.get('category')
    if category not in CATEGORIES:reject('问题分类无效；不能以态度评价替代实际执行证据')
    if not isinstance(assessment.get('facts'),list) or not any(isinstance(x,str) and x.strip() for x in assessment['facts']):
        reject('问题诊断必须列当前审片或日志事实，原因只是假设')
    if not isinstance(assessment.get('strategy'),str) or not assessment['strategy'].strip():
        reject('诊断缺少对应的能力补齐/执行修复/方案修正或取证步骤')
    if call and proposal.get('decision')=='need_evidence':reject('取证待办不能夹带生成或剪辑调用')
    if call and category in ('capability_gap','evidence_gap','uncertain') and not (
        category=='evidence_gap' and targeted_basis and targeted_basis.get('status')=='verified_targeted_repair'
        and targeted_basis.get('shot_id')==snapshot.get('shot_id')
        and targeted_basis.get('review_evidence_sha256')==snapshot.get('review_evidence_sha256')):
        reject('能力缺口或证据未明时不能直接执行补拍/剪辑；先补齐并验证对应能力或证据')
    if call and call.get('name') not in snapshot['exposed_tools']:
        reject('当前实际工具目录没有该能力，禁止虚构工具执行')
    return result


def bound_plan(proof,review,shot_id=None,plan_id=None):
    snap=proof.get('capability_snapshot') or {}
    directed=proof.get('targeted_repair_basis')
    return (proof.get('diagnosis_protocol')==VERSION and snap.get('protocol')==VERSION
        and snap.get('asset_id')==review.get('asset_id')
        and snap.get('script_revision')==review.get('script_revision')
        and snap.get('review_evidence_sha256')==review.get('evidence_sha256')
        and (not directed or (shot_id is not None and plan_id is not None
            and snap.get('shot_id')==shot_id and snap.get('plan_id')==plan_id))
        and isinstance(snap.get('exposed_tools'),list)
        and not issues(proof,snap,proof.get('targeted_repair_basis')))
