import hashlib
import json

import pytest

from director_v2.production_sequence import bind_review_evidence, _targeted_repair_instruction
from director_v2.failure_diagnosis import snapshot, targeted_repair_basis, issues
from director_v2.repair_admission import targeted_plan_matches


def test_repair_diagnosis_receives_hash_and_shot_binding(tmp_path):
    payload = {
        "asset_id": "take-01",
        "checks": {"picture": "fail"},
        "findings": [{"issue": "visible window", "time": 0.1}],
        "contract": {"shot_id": "S01", "required_events": ["enter room"]},
    }
    evidence_file = tmp_path / "review.json"
    evidence_file.write_text(json.dumps(payload), encoding="utf-8")
    digest = hashlib.sha256(evidence_file.read_bytes()).hexdigest()
    review = {
        "asset_id": "take-01",
        "evidence_file": str(evidence_file),
        "evidence_sha256": digest,
    }

    bound = bind_review_evidence(payload, review, "S01", "plan-1", 2)
    cap = snapshot(bound, {"submit_video": {}}, {"task_id": "source"}, {"status": "bound"})

    assert cap["review_evidence_sha256"] == digest
    assert bound["shot_id"] == "S01"
    assert bound["plan_id"] == "plan-1"
    assert bound["script_revision"] == 2


def test_repair_diagnosis_rejects_stale_or_wrong_take_evidence(tmp_path):
    evidence_file = tmp_path / "review.json"
    evidence_file.write_text('{"asset_id":"take-01"}', encoding="utf-8")
    review = {
        "asset_id": "take-01",
        "evidence_file": str(evidence_file),
        "evidence_sha256": "0" * 64,
    }
    with pytest.raises(ValueError, match="hash"):
        bind_review_evidence({"asset_id": "take-01"}, review, "S01", "plan-1", 2)

    review["evidence_sha256"] = hashlib.sha256(evidence_file.read_bytes()).hexdigest()
    with pytest.raises(ValueError, match="asset"):
        bind_review_evidence({"asset_id": "take-02"}, review, "S01", "plan-1", 2)


def test_explicit_targeted_repair_uses_concrete_hard_failure_without_global_capability_proof():
    review = {
        "asset_id": "take-01", "evidence_sha256": "a" * 64,
        "shot_id": "S01", "plan_id": "plan-1", "script_revision": 2,
        "contract": {"shot_id": "S01"},
        "findings": [{"priority": "hard", "status": "fail", "observed": "A window appears at 0.1s"}],
        "checks": {"picture": "fail"},
    }
    cap = snapshot(review, {"submit_video": {}}, {"task_id": "source"}, {"status": "bound"})
    basis = targeted_repair_basis(review, cap, "仅修S01，封闭无窗墙面")
    proposal = {"problem_assessment": {"category": "evidence_gap", "facts": ["window visible"], "strategy": "fix scene only"},
                "decision": "retake", "next_call": {"name": "submit_video"}}

    assert basis and basis["status"] == "verified_targeted_repair"
    assert issues(proposal, cap, basis) == []
    plan = {"scope": "S01 only", "capability_snapshot": cap, "targeted_repair_basis": basis}
    assert targeted_plan_matches(plan, "S01", "plan-1", 2)
    assert targeted_plan_matches({**plan, "scope": "S01"}, "S01", "plan-1", 2)
    assert not targeted_plan_matches({**plan, "scope": "S01-S02"}, "S01", "plan-1", 2)
    assert not targeted_plan_matches(plan, "S02", "plan-1", 2)
    assert not targeted_plan_matches(plan, "S01", "other-plan", 2)
    assert not targeted_plan_matches(plan, "S01", "plan-1", 3)


def test_unknown_or_unbound_review_cannot_authorize_directed_repair():
    review = {"asset_id": "take-01", "evidence_sha256": "a" * 64,
              "contract": {"shot_id": "S01"}, "findings": [], "checks": {"picture": "unknown"}}
    cap = snapshot(review, {"submit_video": {}}, {"task_id": "source"}, {"status": "bound"})
    assert targeted_repair_basis(review, cap, "仅修S01") is None
    review["findings"] = [{"priority": "hard", "status": "fail", "observed": "window"}]
    unbound = snapshot(review, {"submit_video": {}}, {"task_id": "source"}, {"status": "unknown"})
    assert targeted_repair_basis(review, unbound, "仅修S01") is None


def test_consumed_directive_reopens_only_for_stale_evidence_binding():
    task = {"result": {
        "latest_user_decision": {"decision_id": 49, "summary": "只针对S01修复窗户问题"},
        "processed_repair_directive_ids": [49],
        "review_work_queue": [{"shot_id": "S01", "asset_id": "take-01", "plan_id": "plan-1",
                               "script_revision": 2, "evidence_sha256": "a" * 64}],
        "repair_plan": {"decision": "need_evidence", "next_call": None,
                         "capability_snapshot": {"asset_id": "take-01", "review_evidence_sha256": None}},
    }}
    assert _targeted_repair_instruction(task, "S01") is not None

    task["result"]["repair_plan"]["capability_snapshot"] = {
        "asset_id": "take-01", "review_evidence_sha256": "a" * 64,
        "shot_id": "S01", "plan_id": "plan-1", "script_revision": 2,
    }
    assert _targeted_repair_instruction(task, "S01") is None

    task["result"]["review_work_queue"][0]["asset_id"] = "different-take"
    assert _targeted_repair_instruction(task, "S01") is None


def test_consumed_directive_reopens_once_for_fixed_scope_alias_guard():
    sha = "a" * 64
    cap = {"asset_id": "take-01", "review_evidence_sha256": sha,
           "shot_id": "S01", "plan_id": "plan-1", "script_revision": 2}
    basis = {"status": "verified_targeted_repair", "asset_id": "take-01",
             "review_evidence_sha256": sha, "shot_id": "S01", "plan_id": "plan-1",
             "script_revision": 2}
    task = {"result": {
        "latest_user_decision": {"decision_id": 49, "summary": "只针对S01修复窗户问题"},
        "processed_repair_directive_ids": [49],
        "review_work_queue": [{"shot_id": "S01", "asset_id": "take-01", "plan_id": "plan-1",
                               "script_revision": 2, "evidence_sha256": sha}],
        "repair_plan": {"scope": "S01", "decision": "need_evidence", "next_call": None,
                         "capability_snapshot": cap, "targeted_repair_basis": basis,
                         "plan_check": {"accepted": False,
                             "violations": [{"issue": "定向返修计划绑定不匹配"}]}},
    }}
    reopened = _targeted_repair_instruction(task, "S01")
    assert reopened and reopened["scope_compatibility_replay"] is True
    task["result"]["repair_directive_scope_replay_ids"] = [49]
    assert _targeted_repair_instruction(task, "S01") is None


def _materialized_project_repair_fixture(tmp_path):
    script = "locked screenplay"
    script_sha = hashlib.sha256(script.encode("utf-8")).hexdigest()
    source = tmp_path / "user-decision-44.json"
    source.write_text('{"decision_id":44}', encoding="utf-8")
    source_sha = hashlib.sha256(source.read_bytes()).hexdigest()
    evidence = tmp_path / "S02-review.json"
    evidence.write_text(json.dumps({"asset_id":"take-02","findings":[
        {"priority":"hard","status":"fail","observed":"window visible"}]}), encoding="utf-8")
    evidence_sha = hashlib.sha256(evidence.read_bytes()).hexdigest()
    materialization = {
        "protocol":"user-change-materialization-v1", "decision_id":44,
        "source_file":str(source), "source_sha256":source_sha,
        "source_message":"Fix only S01-S14 shots with explicit hard_failure; preserve passing originals.",
        "locked_script_sha256":script_sha, "script_revision":2,
    }
    state = {
        "change_sequence":"conversation-44", "processed_change_sequence":"conversation-44",
        "script_revision":2, "script":{"text":script},
        "user_change_materialization":materialization,
        "production_pipeline":{"plan_id":"plan-1","takes":{"S02":{"asset_id":"take-02"}}},
        "candidate_qc_history":{}, "candidate_review_queue":{},
    }
    review = {"shot_id":"S02","asset_id":"take-02","hard_failure":True,
        "evidence_file":str(evidence),"evidence_sha256":evidence_sha}
    task = {"result":{"latest_user_decision":{"decision_id":49,
        "summary":"Only S01 has a later shot-specific direction."},
        "review_work_queue":[{"shot_id":"S02","asset_id":"take-02","plan_id":"plan-1",
            "script_revision":2,"evidence_file":str(evidence),"evidence_sha256":evidence_sha}],
        "shot_reviews":{"S02":review}}}
    return task, state, review


def test_materialized_authorization_applies_to_one_verified_hard_failed_shot(tmp_path):
    task, state, review = _materialized_project_repair_fixture(tmp_path)
    directive = _targeted_repair_instruction(task, "S02", state, review)
    assert directive["decision_id"] == 44
    assert directive["authorization_scope"]["kind"] == "materialized_project_hard_failure"
    assert directive["authorization_scope"]["review_evidence_sha256"] == review["evidence_sha256"]
    assert "S02" in directive["summary"] and "S01" not in directive["summary"]
    assert _targeted_repair_instruction(task, "S03", state, review) is None


def test_materialized_scope_allows_one_retry_after_exact_h3_compiler_rejection(tmp_path):
    task, state, review = _materialized_project_repair_fixture(tmp_path)
    task['error'] = '定向补拍未取得实际素材：原制作意图回执未知，须先对账；不会重复执行'
    task['result']['current_tool'] = 'retake:S02'
    events = [
        {'event_type':'failed','detail':{'error':task['error']}},
        {'event_type':'failed','detail':{'error':'WorkbenchError: detailed_description: 请将否定禁令改成具体可见/可听的正向描述；审核禁令保留在元数据中。'}},
    ]
    task['result']['processed_repair_directive_scopes'] = [{
        'decision_id':44,'shot_id':'S02','kind':'materialized_project_hard_failure',
        'source_sha256':state['user_change_materialization']['source_sha256'],
        'review_evidence_sha256':review['evidence_sha256'],'plan_id':'plan-1',
        'script_revision':2,'candidate_limit':1,
    }]
    retry = _targeted_repair_instruction(task, 'S02', state, review, events)
    assert retry and retry['scope_compatibility_replay'] is True
    assert retry['scope_compatibility_replay_id'] == 'materialized-prompt-replay-44-S02'
    task['result']['repair_directive_scope_replay_ids'] = [retry['scope_compatibility_replay_id']]
    assert _targeted_repair_instruction(task, 'S02', state, review) is None


def test_materialized_scope_does_not_retry_for_unrelated_submission_failure(tmp_path):
    task, state, review = _materialized_project_repair_fixture(tmp_path)
    task['error'] = 'WorkbenchError: GPU unavailable'
    task['result']['current_tool'] = 'retake:S02'
    task['result']['processed_repair_directive_scopes'] = [{
        'decision_id':44,'shot_id':'S02','kind':'materialized_project_hard_failure',
        'source_sha256':state['user_change_materialization']['source_sha256'],
        'review_evidence_sha256':review['evidence_sha256'],'plan_id':'plan-1',
        'script_revision':2,'candidate_limit':1,
    }]
    assert _targeted_repair_instruction(task, 'S02', state, review) is None


@pytest.mark.parametrize("mutation", ["sequence", "script", "evidence", "asset", "not_hard_failure", "already_candidate"])
def test_materialized_authorization_fails_closed_on_stale_or_nonhard_evidence(tmp_path, mutation):
    task, state, review = _materialized_project_repair_fixture(tmp_path)
    if mutation == "sequence":
        state["processed_change_sequence"] = "conversation-43"
    elif mutation == "script":
        state["script"]["text"] = "changed screenplay"
    elif mutation == "evidence":
        review["evidence_sha256"] = "0" * 64
        task["result"]["review_work_queue"][0]["evidence_sha256"] = "0" * 64
    elif mutation == "asset":
        state["production_pipeline"]["takes"]["S02"]["asset_id"] = "other-take"
    elif mutation == "not_hard_failure":
        review["hard_failure"] = False
    elif mutation == "already_candidate":
        state["candidate_qc_history"]["S02"] = [{"quality_conclusion":"fail"}]
    assert _targeted_repair_instruction(task, "S02", state, review) is None
