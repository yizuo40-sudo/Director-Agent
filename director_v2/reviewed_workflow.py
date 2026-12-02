"""Director's 2026-10-07 contract. Host owns transitions and tool arguments.

This ledger is deliberately separate from model-writable project_state. Every
human decision is a CAS transaction bound to the exact candidate revision.
"""
from __future__ import annotations

import asyncio
from copy import deepcopy
import hashlib
import json
import math
import os
import re
import sqlite3
import uuid
from datetime import datetime, timezone

from .service import _assets, _job_id, _queued_ids, _status

VERSION = "director-reviewed-workflow-v2-20261007"
REVIEW_CONTRACT_VERSION = "director-review-json-verdict-score100-v1"
LABELS = {1: "讨论剧本", 2: "剧本", 3: "分镜", 4: "人物九宫格", 5: "场景九宫格",
          6: "首轮全量镜头", 7: "补拍", 8: "剪辑", 9: "配音", 10: "字幕", 11: "交付", 12: "总导演验收"}
REVIEW_RETRY_LIMITS = {2: 3, 3: 3, 4: 3, 5: 3, 6: 2, 7: 2}
POLL_INTERVAL_SECONDS = 5
LONG_RUNNING_AFTER_SECONDS = int(os.getenv("DIRECTOR_JOB_LONG_RUNNING_SECONDS", "3600"))
HARD_TIMEOUT_SECONDS = int(os.getenv("DIRECTOR_JOB_HARD_TIMEOUT_SECONDS", "14400"))
REVIEW_RAW_RESPONSE_MAX_CHARS = 64_000


def now():
    return datetime.now(timezone.utc).isoformat()


def sha(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                    allow_nan=False).encode("utf8")).hexdigest()


def normalize_review_score(value):
    """Normalize only unambiguous 0..100 integer representations."""
    if isinstance(value, bool):
        raise ValueError("审核score必须是0到100的整数")
    if isinstance(value, int):
        score = value
    elif isinstance(value, float) and math.isfinite(value) and value.is_integer():
        score = int(value)
    elif isinstance(value, str) and re.fullmatch(r"\s*\d+\s*", value):
        score = int(value.strip())
    else:
        raise ValueError("审核score格式不明确；只接受0到100整数或其无损表示")
    if not 0 <= score <= 100:
        raise ValueError("审核score必须在0到100之间")
    return score


HUMAN_REVIEWER = "总导演（本机审核）"
AGENT_REVIEWER = "导演Agent（用户授权内部审核）"


def lock(value, actor=HUMAN_REVIEWER):
    return {"sha256": sha(value), "at": now(), "actor": actor}


def review_candidate(state):
    step = state["step"]
    if step in {2, 3, 4, 5}:
        return state[{2: "script", 3: "board", 4: "characters", 5: "scenes"}[step]]
    if step in {6, 7}:
        ids = [r["shot_id"] for r in state["board"]["shots"]] if step == 6 else state["retake_ids"]
        return {i: state.get("takes", {}).get(i) or {"status": "FAILED", "reason": state.get("shot_failures", {}).get(i)} for i in ids}
    return state.get("delivery_asset")


def validate_board(board):
    """Validate executable content, never ask a model to choose tools/settings."""
    if not isinstance(board, dict) or set(board) != {"characters", "scenes", "shots"}:
        raise ValueError("分镜需含 characters、scenes、shots")
    for key in ("characters", "scenes"):
        rows = board[key]
        if not isinstance(rows, list) or not 1 <= len(rows) <= 9:
            raise ValueError(f"{key} 数量必须为1–9")
        if any(not isinstance(r, dict) or set(r) != {"name", "description"}
               or not isinstance(r["name"], str) or not r["name"].strip()
               or not isinstance(r["description"], str) or len(r["description"]) < 8
               or len(r["description"]) > 3000 for r in rows):
            raise ValueError(f"{key} 需要唯一名字及完整描述")
        if len({r["name"] for r in rows}) != len(rows):
            raise ValueError(f"{key} 名字重复")
    names = {r["name"] for r in board["characters"]}
    scenes = {r["name"] for r in board["scenes"]}
    shots = board["shots"]
    if not isinstance(shots, list) or not 1 <= len(shots) <= 20:
        raise ValueError("分镜需1–20镜；14镜剧本必须完整保留14镜")
    fields = {"shot_id", "duration", "characters", "scene", "camera", "start_state",
              "action", "completion_evidence", "end_state", "dialogue"}
    for i, s in enumerate(shots, 1):
        if not isinstance(s, dict) or set(s) != fields or s["shot_id"] != f"S{i:02d}":
            raise ValueError("分镜字段不完整或镜号不连续")
        if type(s["duration"]) is not int or not 1 <= s["duration"] <= 8:
            raise ValueError("成片镜头长度必须1–8秒；生成素材另按模型最小时长执行")
        if not isinstance(s["characters"], list) or not s["characters"] or not set(s["characters"]) <= names:
            raise ValueError("镜头人物未登记")
        if s["scene"] not in scenes:
            raise ValueError("镜头场景未登记")
        if any(not isinstance(s[k], str) or not s[k].strip() or len(s[k]) > 1000
               for k in ("camera", "start_state", "action", "completion_evidence", "end_state")):
            raise ValueError("镜头动作及首尾状态必须完整")
        if not isinstance(s["dialogue"], list):
            raise ValueError("dialogue 必须为列表；无对白使用空列表")
        for line in s["dialogue"]:
            if not isinstance(line, dict) or set(line) != {"speaker", "text"} or line["speaker"] not in names:
                raise ValueError("对白需保留原说话人及原文")
            if not isinstance(line["text"], str) or not line["text"].strip() or len(line["text"]) > 1000:
                raise ValueError("对白文本为空或过长")
    return board


class WorkflowLedger:
    def __init__(self, store):
        self.store = store
        with store._db() as db:
            db.execute("CREATE TABLE IF NOT EXISTS reviewed_workflows (session_id TEXT PRIMARY KEY, task_id TEXT UNIQUE NOT NULL, revision INTEGER NOT NULL, state TEXT NOT NULL)")

    @staticmethod
    def decode(row):
        return {"session_id": row[0], "task_id": row[1], "revision": row[2], "state": json.loads(row[3])} if row else None

    def read(self, sid):
        with self.store._db() as db:
            return self.decode(db.execute("SELECT * FROM reviewed_workflows WHERE session_id=?", (sid,)).fetchone())

    def create(self, sid, instruction):
        with self.store._db() as db:
            session = db.execute("SELECT archived FROM sessions WHERE session_id=?", (sid,)).fetchone()
            if not session or session[0]:
                raise ValueError("需使用有效且未封存的对话")
        existing = self.read(sid)
        if existing:
            return existing
        task = self.store.create(sid, "project", instruction, idempotency_key="reviewed-workflow:" + sid)
        state = {"protocol": VERSION, "instruction": instruction, "step": 2, "status": "running",
                 "script": None, "board": None, "characters": {}, "scenes": {}, "takes": {},
                 "locks": {}, "operations": {}, "round": 0, "retake_ids": [], "feedback": {}, "audit": [],
                 "review_retries": {}, "review_errors": {}, "review_error_windows": {}, "review_resume_counts": {}, "shot_failures": {},
                 "first_pass_status": {}, "first_pass_completed_at": None}
        with self.store._db() as db:
            db.execute("INSERT OR IGNORE INTO reviewed_workflows VALUES (?,?,?,?)", (sid, task["task_id"], 0, json.dumps(state, ensure_ascii=False)))
        result = self.read(sid)
        self.sync(result)
        return result

    def sync(self, item):
        s = item["state"]
        phase = {"running": "planning", "review": "awaiting_director_review", "accepted": "complete",
                 "blocked": "workflow_error", "needs_director_attention": "awaiting_director_review"}[s["status"]]
        task = self.store.get(item["task_id"])
        candidate = (s.get("script") if s["step"] == 2 else s.get("board") if s["step"] == 3 else None)
        assets = list(s["characters"].values()) if s["step"] == 4 else list(s["scenes"].values()) if s["step"] == 5 else list(s["takes"].values()) if s["step"] in {6, 7} else ([s["delivery_asset"]] if s.get("delivery_asset") else [])
        self.store.transition(task["task_id"], task["phase"], phase, error=s.get("error"), result={
            "reviewed_workflow": True, "workflow_revision": item["revision"], "workflow_step": s["step"],
            "workflow_step_label": LABELS[s["step"]], "workflow_status": s["status"], "candidate": candidate,
            "assets": assets, "locks": s["locks"], "audit": s["audit"], "retake_ids": s["retake_ids"],
            "review_retries": s.get("review_retries", {}), "review_errors": s.get("review_errors", {}),
            "shot_failures": s.get("shot_failures", {}), "first_pass_status": s.get("first_pass_status", {}),
            "first_pass_completed_at": s.get("first_pass_completed_at"),
            "response": f"第{s['step']}步 · {LABELS[s['step']]} · " + ("等待总导演处理重试上限" if s["status"] == "needs_director_attention" else "等待导演审核" if s["status"] == "review" else "系统执行中" if s["status"] == "running" else "已验收封存" if s["status"] == "accepted" else "系统执行错误，断点已保存")})

    def write(self, item, state, event):
        # Every lock authenticates an immutable value, not merely a flag.
        for layer, proof in state["locks"].items():
            value = state["takes"].get(layer[5:]) if layer.startswith("shot:") else state.get(layer)
            if proof["sha256"] != sha(value):
                raise ValueError("锁定内容不可修改：" + layer)
        state["audit"].append({"event": event, "at": now(), "revision": item["revision"] + 1})
        with self.store._db() as db:
            db.execute("BEGIN IMMEDIATE")
            current = db.execute("SELECT revision FROM reviewed_workflows WHERE session_id=?", (item["session_id"],)).fetchone()
            if not current or current[0] != item["revision"]:
                raise ValueError("审核版本已改变，请刷新后审核当前产出")
            db.execute("UPDATE reviewed_workflows SET revision=?,state=? WHERE session_id=?",
                       (item["revision"] + 1, json.dumps(state, ensure_ascii=False), item["session_id"]))
            self.store._event(db, item["task_id"], "workflow:" + event, state["audit"][-1])
        updated = self.read(item["session_id"])
        self.sync(updated)
        return updated

    def review(self, sid, revision, passed, reason="", decisions=None, *, actor=HUMAN_REVIEWER, evidence=None):
        item = self.read(sid)
        if not item or item["revision"] != revision:
            raise ValueError("审核版本已改变，请刷新")
        if self.store.get(item["task_id"])["phase"] == "cancelled":
            raise ValueError("任务已停止，不可提交审核")
        s = deepcopy(item["state"])
        attention_review = s["status"] == "needs_director_attention" and actor == HUMAN_REVIEWER
        if s["status"] != "review" and not attention_review:
            raise ValueError("当前产出尚未到审核阶段")
        step = s["step"]
        if actor not in {HUMAN_REVIEWER, AGENT_REVIEWER}:
            raise ValueError("审核操作者无效")
        if actor == AGENT_REVIEWER:
            if self.store.authorization_mode(sid) != "full_authorized":
                raise ValueError("内部审核需要本对话的用户完整授权")
            if step == 12:
                raise ValueError("总导演本人验收不可由Agent代签")
            if not isinstance(evidence, dict) or evidence.get("candidate_sha256") != sha(review_candidate(s)):
                raise ValueError("内部审核证据必须绑定当前实际产出")
            if not all(isinstance(evidence.get(k), str) and evidence[k].strip() for k in ("method", "summary")):
                raise ValueError("内部审核缺少实际审核方法及结论")
        if step != 12 and not passed and actor == AGENT_REVIEWER:
            retries = s.setdefault("review_retries", {})
            layer = str(step)
            limit = REVIEW_RETRY_LIMITS.get(step, 2)
            if retries.get(layer, 0) >= limit:
                s["status"] = "needs_director_attention"
                s["error"] = f"AUTO_RETRY_EXHAUSTED: {LABELS[step]} 已达 {limit} 次审核返修上限"
                s["audit"].append({"event": "auto_retry_exhausted", "who": actor, "when": now(),
                                   "step": step, "limit": limit, "evidence": evidence})
                return self.write(item, s, "auto_retry_exhausted")
            retries[layer] = retries.get(layer, 0) + 1
        if step == 12:
            if not passed:
                raise ValueError("验收返修需明确人物、场景或镜号")
            s["status"] = "accepted"
        elif step in {6, 7}:
            ids = [r["shot_id"] for r in s["board"]["shots"]] if step == 6 else s["retake_ids"]
            if step == 6:
                failed_generation = set(s.get("shot_failures", {}))
                if decisions is None and failed_generation:
                    decisions = {shot_id: False if shot_id in failed_generation else passed for shot_id in ids}
            verdicts = decisions if decisions is not None else {i: passed for i in ids}
            if set(verdicts) != set(ids) or any(type(v) is not bool for v in verdicts.values()):
                raise ValueError("需逐镜提交全部当前待审镜头的过/不过")
            failed = []
            for shot_id, ok in verdicts.items():
                if ok:
                    s["locks"]["shot:" + shot_id] = lock(s["takes"][shot_id], actor)
                else:
                    if not reason.strip() and shot_id not in s.get("shot_failures", {}):
                        raise ValueError("不过需说明重拍原因")
                    failed.append(shot_id)
                    s["feedback"][shot_id] = reason or s.get("shot_failures", {}).get(shot_id, "首轮生成失败，需补拍")
            s["retake_ids"] = failed
            s["round"] += 1
            s["step"] = 7 if failed else 8
            s["status"] = "running"
        else:
            layer = {2: "script", 3: "board", 4: "characters", 5: "scenes"}[step]
            if passed:
                s["locks"][layer] = lock(s[layer], actor)
                s["step"] = step + 1
                if step == 4 and "scenes" in s["locks"]:
                    s["step"] = 7 if s["retake_ids"] else 6
                if step == 5 and s["retake_ids"]:
                    s["step"] = 7
            else:
                if not reason.strip():
                    raise ValueError("不过需说明重生成原因")
                s["feedback"][layer] = reason
                s[layer] = {} if step in {4, 5} else None
                s["round"] += 1
            s["status"] = "running"
        s["audit"].append({"event": "director_review", "who": actor, "when": now(),
                           "step": step, "passed": passed, "decisions": decisions, "why": reason,
                           "evidence": evidence})
        return self.write(item, s, "review")

    def resume_review(self, sid, revision, candidate_sha256, reason):
        """Explicitly restart review of the same candidate after review-service exhaustion."""
        item = self.read(sid)
        if not item or item["revision"] != revision:
            raise ValueError("审核版本已改变，请刷新")
        s = deepcopy(item["state"])
        task = self.store.get(item["task_id"])
        if not task or task["phase"] == "cancelled":
            raise ValueError("任务已停止，不可恢复审核")
        if self.store.authorization_mode(sid) != "full_authorized":
            raise ValueError("恢复内部审核需要本对话的用户完整授权")
        if s["status"] != "needs_director_attention" or not str(s.get("error") or "").startswith(
                "AUTO_RETRY_EXHAUSTED: 导演审核服务连续三次"):
            raise ValueError("当前任务不是审核服务重试耗尽状态")
        if s["step"] == 12 or s["step"] not in {2, 3, 4, 5, 6, 7}:
            raise ValueError("只允许恢复中间Director Review；总导演最终验收不可代签")
        actual_sha = sha(review_candidate(s))
        if not isinstance(candidate_sha256, str) or candidate_sha256 != actual_sha:
            raise ValueError("候选产物SHA不匹配；拒绝恢复或生成新资产")
        if not isinstance(reason, str) or len(reason.strip()) < 8:
            raise ValueError("恢复审核需记录明确授权原因")
        review_key = f"{s['step']}:{actual_sha}"
        error_windows = s.setdefault("review_error_windows", {})
        prior_window_errors = error_windows.get(review_key, 0)
        error_windows[review_key] = 0
        resume_counts = s.setdefault("review_resume_counts", {})
        resume_counts[review_key] = resume_counts.get(review_key, 0) + 1
        total_errors = s.setdefault("review_errors", {}).get(review_key, 0)
        s["status"] = "running"
        s.pop("error", None)
        s.setdefault("audit", []).append({"event": "human_resume_review", "who": HUMAN_REVIEWER,
            "when": now(), "step": s["step"], "candidate_sha256": actual_sha,
            "prior_window_errors": prior_window_errors, "total_prior_errors": total_errors,
            "resume_count": resume_counts[review_key], "action": "RESUME_REVIEW", "reason": reason.strip()})
        return self.write(item, s, "human_resume_review")

    def unlock(self, sid, revision, layer, shot_ids, reason):
        item = self.read(sid)
        if not item or item["revision"] != revision:
            raise ValueError("验收版本已改变，请刷新")
        s = deepcopy(item["state"])
        if s["step"] != 12 or s["status"] != "review":
            raise ValueError("选择性解锁仅在交付后总导演验收时开放")
        if not reason.strip() or layer not in {"characters", "scenes", "shots"}:
            raise ValueError("需明确返修层及原因；剧本与分镜永不解锁")
        ids = [r["shot_id"] for r in s["board"]["shots"]]
        affected = ids if layer != "shots" else shot_ids
        if not affected or len(set(affected)) != len(affected) or not set(affected) <= set(ids):
            raise ValueError("返修镜号无效")
        preserved = {k: v for k, v in s["locks"].items() if k not in {layer, *["shot:" + i for i in affected]}}
        s["locks"] = preserved
        for i in affected:
            s["feedback"][i] = reason
        s["retake_ids"] = list(affected)
        s["round"] += 1
        s["step"] = {"characters": 4, "scenes": 5, "shots": 7}[layer]
        if layer != "shots":
            s[layer] = {}
            s["feedback"][layer] = reason
        # The old delivered revision is preserved, never relabelled as current.
        s.setdefault("delivery_history", []).append({k: s.get(k) for k in ("delivery_asset", "delivery", "edit", "sound", "subtitles")})
        for k in ("delivery_asset", "delivery", "edit", "sound", "subtitles"):
            s.pop(k, None)
        s["status"] = "running"
        s["audit"].append({"event": "unlock", "who": "总导演（本机审核）", "when": now(), "why": reason,
                           "layer": layer, "shot_ids": affected,
                           "rerun_steps": ([s["step"]] if layer != "shots" else []) + list(range(7, 13)),
                           "preserved_locks": list(preserved)})
        return self.write(item, s, "unlock")


class ReviewedDirector:
    def __init__(self, director):
        self.director = director
        self.store = director.store
        self.ledger = WorkflowLedger(self.store)
        self.session_locks = {}

    def recover(self, sid):
        """Bounded retries for proven failures; ambiguous submissions stay held."""
        item = self.ledger.read(sid)
        if not item or item["state"]["status"] != "blocked":
            return False
        s = deepcopy(item["state"])
        operations = list(s["operations"].items())
        if not operations:
            return False
        key, op = operations[-1]
        safe_job_resume = op.get("outcome_class") in {"RUNNING", "RUNNING_UNKNOWN", "LONG_RUNNING", "HARD_TIMEOUT_UNKNOWN"} and bool(op.get("job_ids"))
        safe_reconcile = op.get("outcome_class") == "SUBMISSION_UNKNOWN" and bool(op.get("correlation_id"))
        safe_pre_dispatch_resume = op.get("phase") in {"WAITING_GPU", "GPU_ACQUIRED"} and op.get("outcome_class") == "SUBMITTING"
        safe = safe_job_resume or safe_reconcile or safe_pre_dispatch_resume or op["status"] in {"failed", "pre_submit_failed"} or (op["tool"] == "__author" and op["status"] == "unknown")
        if not safe:
            return False
        if safe_job_resume or safe_reconcile:
            s["status"] = "running"; s.pop("error", None)
            self.ledger.write(item, s, ("reconcile_submission:" if safe_reconcile else "resume_known_job:") + key)
            return True
        if safe_pre_dispatch_resume:
            s.setdefault("failed_operation_history", []).append({"key": key, **op, "recovery": "safe_pre_dispatch"})
            s["operations"].pop(key, None)
            s["status"] = "running"; s.pop("error", None)
            self.ledger.write(item, s, "resume_before_dispatch:" + key)
            return True
        retries = s.setdefault("system_retries", {})
        if retries.get(key, 0) >= 2:
            return False
        retries[key] = retries.get(key, 0) + 1
        s.setdefault("failed_operation_history", []).append({"key": key, **op})
        del s["operations"][key]
        s["status"] = "running"; s.pop("error", None)
        self.ledger.write(item, s, "system_retry:" + key)
        return True

    async def gpu(self, function, *, sid=None, key=None):
        last_persisted = None
        def persist(status):
            nonlocal last_persisted
            if status == last_persisted:
                return
            last_persisted = status
            if not sid or not key:
                return
            item = self.ledger.read(sid)
            if not item:
                return
            s = deepcopy(item["state"])
            op = s.get("operations", {}).get(key)
            if not op or op.get("status") in {"done", "failed", "unknown"}:
                return
            op.update(gpu_state=status, gpu_updated_at=now())
            self.ledger.write(item, s, "gpu:" + key + ":" + status.lower())
        while True:
            persist("WAITING_GPU")
            while await self.director.busy():
                await asyncio.sleep(2)
            async with self.director.model_lock:
                if await self.director.busy():
                    continue
                persist("GPU_ACQUIRED")
                return await function()

    async def reconcile_submission(self, sid, key, op):
        """Bind an uncertain submission only by exact Workbench correlation ID."""
        try:
            jobs = await self.director.workbench.call("list_jobs", {"limit": 100})
        except Exception as exc:
            fresh = self.ledger.read(sid); s = deepcopy(fresh["state"])
            s["status"] = "needs_director_attention"
            s["error"] = f"SUBMISSION_RECONCILIATION_UNAVAILABLE: {type(exc).__name__}: {exc}"
            self.ledger.write(fresh, s, "reconcile_unavailable:" + key)
            raise RuntimeError("无法读取 Workbench 任务清单；未知提交保持冻结，禁止重提") from exc
        rows = jobs.get("jobs", []) if isinstance(jobs, dict) else []
        matches = [row for row in rows if isinstance(row, dict)
                   and row.get("client_operation_id") == op.get("correlation_id")
                   and row.get("prompt_id")]
        if not matches and op.get("tool") == "submit_video" and op.get("workbench_prompt_id"):
            # H3 Workbench reserves and persists this UUID before the ComfyUI
            # request, so an exact precommitted prompt_id is safe to bind.
            matches = [row for row in rows if isinstance(row, dict)
                       and row.get("prompt_id") == op.get("workbench_prompt_id")
                       and row.get("state") in {"submission_unknown", "queued", "running", "completed", "done"}]
        if len(matches) != 1:
            fresh = self.ledger.read(sid); s = deepcopy(fresh["state"])
            s["status"] = "needs_director_attention"
            s["error"] = "SUBMISSION_UNKNOWN_UNRECONCILED: 未找到唯一的精确 Workbench correlation ID；禁止重提"
            self.ledger.write(fresh, s, "reconcile_ambiguous:" + key)
            raise RuntimeError("未知提交无法通过精确 correlation ID 对账；禁止重提")
        row = matches[0]
        fresh = self.ledger.read(sid); s = deepcopy(fresh["state"])
        current = s["operations"][key]
        current.update(job_ids=[row["prompt_id"]], status="waiting", outcome_class="RUNNING",
                       reconciled_at=now(), reconciliation_source="exact_client_operation_id",
                       workbench_state=row.get("state"))
        self.ledger.write(fresh, s, "reconciled:" + key)
        return True

    async def author(self, sid, step, state):
        if step == 2:
            prompt = "根据讨论生成完整剧本，保留人物、剧情和原对白。只输出剧本正文。\n" + state["instruction"]
            history = [m for m in self.store.history(sid) if m.get("role") in {"user", "assistant"} and not m.get("tool_calls")]
            prompt += "\n讨论：\n" + json.dumps(history[-12:], ensure_ascii=False)
        else:
            prompt = ('把已锁定剧本展开为完整逐镜分镜JSON，不能改变剧情或原对白。无需工具和执行计划。'
                      'characters与scenes为[{name,description}]。shots为[{shot_id:"S01",duration:5,characters:[人物名字],'
                      'scene:场景名字,camera:运镜,start_state:初态,action:动作,completion_evidence:动作完成证据,'
                      'end_state:末态,dialogue:[{speaker:人物名字,text:原文}]}]。镜号连续，duration是最终剪辑时长，每镜1–8秒整数，'
                      '短镜素材由宿主生成至少5秒再按锁定时长剪辑。严格保持剧本指定总秒数，'
                      '剧本有14镜就保留14镜。描述须具体，动作、机位和状态字段用英文，人物名字和对白保持原文。\n' + state["script"])
        feedback = state["feedback"].get("script" if step == 2 else "board", "")
        async def call():
            return await asyncio.to_thread(self.director.kernel.director_turn, sid,
                [{"role": "user", "content": prompt + "\n导演意见：" + feedback}],
                "你只创作当前阶段内容。状态迁移、审核、工具和参数由宿主控制。", [], json_mode=step == 3,
                output_tokens=10000, request_timeout=300)
        result = await self.gpu(call)
        if result.get("tool_calls"):
            raise ValueError("创作模型返回工具调用，宿主拒绝")
        text = str(result.get("content") or "").strip()
        if step == 2:
            if len(text) < 50:
                raise ValueError("剧本正文不完整")
            return text
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text)
        board = validate_board(json.loads(text))
        for shot in board["shots"]:
            if any(line["text"] not in state["script"] for line in shot["dialogue"]):
                raise ValueError("分镜对白未保留剧本原文")
        expected = re.search(r"(\d+)\s*镜", state["instruction"])
        if expected and len(board["shots"]) != int(expected[1]):
            raise ValueError("分镜镜数与导演要求不符")
        target = re.search(r"(\d+)\s*秒", state["instruction"])
        if target and sum(r["duration"] for r in board["shots"]) != int(target[1]):
            raise ValueError("分镜剪辑总时长与导演要求不符")
        return board

    async def operation(self, sid, key, name, args, *, generation=False):
        item = self.ledger.read(sid)
        op = item["state"]["operations"].get(key)
        if op and (op["tool"] != name or op["args_sha256"] != sha(args)):
            raise ValueError("执行内容与已登记操作不符")
        if op and op["status"] == "done":
            return op["receipt"]
        if op and name == "__author" and op["status"] in {"submitting", "unknown"}:
            # Text authoring has no external production side effect.
            fresh = self.ledger.read(sid); s = deepcopy(fresh["state"])
            del s["operations"][key]
            self.ledger.write(fresh, s, "retry_author:" + key)
            op = None
        if op and op.get("outcome_class") == "SUBMISSION_UNKNOWN" and op.get("correlation_id"):
            await self.reconcile_submission(sid, key, op)
            item = self.ledger.read(sid); op = item["state"]["operations"][key]
        elif op and op.get("outcome_class") == "SUBMISSION_UNKNOWN":
            fresh = self.ledger.read(sid); s = deepcopy(fresh["state"])
            s["status"] = "needs_director_attention"
            s["error"] = "SUBMISSION_UNKNOWN_UNRECONCILABLE: 没有可验证的 Workbench operation ID；禁止重提"
            self.ledger.write(fresh, s, "reconcile_no_correlation:" + key)
            raise RuntimeError("未知提交没有可对账 correlation ID；已升级人工处理，禁止重提")
        if op and op["status"] in {"submitting", "unknown", "failed"}:
            if op["status"] == "submitting" and name != "__author":
                fresh = self.ledger.read(sid); s = deepcopy(fresh["state"])
                s["operations"][key].update(status="unknown", outcome_class="SUBMISSION_UNKNOWN",
                    error="进程在提交事务期间退出；等待任务历史对账，禁止重复提交")
                self.ledger.write(fresh, s, "submission_unknown:" + key)
            raise RuntimeError("执行结果需系统对账，禁止重复提交：" + key)
        if not op:
            correlation_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"director:{sid}:{key}:{name}:{sha(args)}"))
            if generation:
                try:
                    catalog = await self.director.workbench.tools()
                    spec = catalog.get(name)
                    schema = spec.input_schema if spec else {}
                    props = schema.get("properties", {}) if isinstance(schema, dict) else {}
                    supports_id = "client_operation_id" in props
                except Exception as exc:
                    fresh = self.ledger.read(sid); blocked_state = deepcopy(fresh["state"])
                    blocked_state["status"] = "needs_director_attention"
                    blocked_state["error"] = f"CORRELATION_CAPABILITY_UNKNOWN: {type(exc).__name__}: {exc}"
                    self.ledger.write(fresh, blocked_state, "correlation_schema_unavailable:" + key)
                    raise RuntimeError("无法验证 Workbench 支持 client_operation_id；生产调用未发出") from exc
                if not supports_id:
                    fresh = self.ledger.read(sid); blocked_state = deepcopy(fresh["state"])
                    blocked_state["status"] = "needs_director_attention"
                    blocked_state["error"] = "CORRELATION_CAPABILITY_MISSING: Workbench 工具 schema 未声明 client_operation_id；生产调用未发出"
                    self.ledger.write(fresh, blocked_state, "correlation_capability_missing:" + key)
                    raise RuntimeError("Workbench MCP schema does not declare client_operation_id; generation was not submitted")
            s = deepcopy(item["state"])
            s["operations"][key] = {"tool": name, "args_sha256": sha(args), "arguments": args,
                "status": "submitting", "phase": "WAITING_GPU" if generation else "PREPARING",
                "outcome_class": "SUBMITTING", "correlation_id": correlation_id,
                "created_at": now(), "at": now()}
            self.ledger.write(item, s, "submit:" + key)
            dispatched = False
            definite_failure = False
            async def call():
                nonlocal dispatched
                if generation:
                    await self.director.service._release_model_for_render()
                if name == "__author":
                    return {"content": await self.author(sid, args["step"], s)}
                if name == "__voice":
                    from .voice_studio_adapter import request_native, load_config
                    from .voice_runtime_service import start, stop
                    async def voice_call():
                        config = load_config()
                        await self.director.service._release_model_for_render()
                        child, base = await asyncio.to_thread(start, self.director.capabilities.home, config)
                        try:
                            dispatched = True
                            return await request_native(self.director.capabilities, args)
                        finally:
                            await asyncio.to_thread(stop, child, base)
                    return await self.gpu(voice_call)
                if name == "__sound":
                    from .workflow_sound import render_sound
                    return await asyncio.to_thread(render_sound, **args)
                if name == "__subtitles":
                    from .postprocess import finish_edit
                    return await asyncio.to_thread(finish_edit, **args)
                dispatched = True
                fresh = self.ledger.read(sid); current = deepcopy(fresh["state"])
                current["operations"][key].update(phase="SUBMITTING", outcome_class="SUBMITTING", submitting_at=now())
                self.ledger.write(fresh, current, "submitting:" + key)
                args_with_operation_id = {**args, "client_operation_id": correlation_id}
                if name == "submit_video":
                    args_with_operation_id["workbench_prompt_id"] = correlation_id
                return await self.director.workbench.call(name, args_with_operation_id)
            try:
                payload = await self.gpu(call, sid=sid, key=key) if generation else await call()
                if payload.get("error") or _status(payload) in {"error", "failed", "partial_failure"}:
                    definite_failure = True
                    raise RuntimeError(str(payload))
            except Exception as exc:
                fresh = self.ledger.read(sid); s = deepcopy(fresh["state"])
                status = "failed" if definite_failure else "unknown" if dispatched else "pre_submit_failed"
                outcome = "FAILED_CONFIRMED" if definite_failure else "SUBMISSION_UNKNOWN" if dispatched else "PRE_SUBMIT_FAILED"
                if status == "unknown":
                    op = s["operations"][key]
                    op.update(status="unknown", phase="SUBMITTING", outcome_class=outcome, error=f"{type(exc).__name__}: {exc}")
                else:
                    s["operations"][key].update(status=status, phase="TERMINAL" if definite_failure else s["operations"][key].get("phase", "PREPARING"), outcome_class=outcome, error=f"{type(exc).__name__}: {exc}")
                self.ledger.write(fresh, s, "unknown:" + key)
                raise
            # First persist the returned IDs. Polling is read-only and restartable.
            ids = _queued_ids(payload) or ([_job_id(payload)] if _job_id(payload) and not _assets(payload) and generation else [])
            fresh = self.ledger.read(sid); s = deepcopy(fresh["state"])
            s["operations"][key].update(status="waiting" if ids else "done",
                phase="JOB_BOUND" if ids else "TERMINAL", outcome_class="RUNNING" if ids else "SUCCEEDED",
                job_ids=ids, receipt=payload, job_bound_at=now() if ids else None)
            self.ledger.write(fresh, s, "job_bound:" + key if ids else "receipt:" + key)
            op = s["operations"][key]
        if op["status"] == "waiting":
            outcomes = []
            job_started_at = op.get("job_bound_at") or op.get("submitted_at") or op.get("created_at") or now()
            while True:
                poll_started = now()
                fresh = self.ledger.read(sid); s = deepcopy(fresh["state"])
                s["operations"][key].update(phase="POLLING", last_poll_started_at=poll_started)
                self.ledger.write(fresh, s, "polling:" + key)
                try:
                    outcomes = [await self.director.workbench.call("get_job", {"prompt_id": j}) for j in op["job_ids"]]
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    fresh = self.ledger.read(sid); s = deepcopy(fresh["state"])
                    s["operations"][key].update(phase="POLLING", outcome_class="RUNNING_UNKNOWN", last_poll_error=f"{type(exc).__name__}: {exc}", last_poll_failed_at=now())
                    self.ledger.write(fresh, s, "running_unknown:" + key)
                    raise
                if any(_status(r) in {"error", "failed", "cancelled"} for r in outcomes):
                    fresh = self.ledger.read(sid); s = deepcopy(fresh["state"])
                    s["operations"][key].update(status="failed", phase="TERMINAL", outcome_class="FAILED_CONFIRMED", outcomes=outcomes, terminal_at=now())
                    self.ledger.write(fresh, s, "failed:" + key)
                    raise RuntimeError("生成任务失败：" + key)
                if all(_status(r) in {"done", "success", "complete", "completed", "succeeded"} for r in outcomes):
                    break
                try:
                    elapsed = (datetime.now(timezone.utc) - datetime.fromisoformat(job_started_at)).total_seconds()
                except (TypeError, ValueError):
                    elapsed = 0
                if elapsed >= HARD_TIMEOUT_SECONDS:
                    fresh = self.ledger.read(sid); s = deepcopy(fresh["state"])
                    s["operations"][key].update(status="waiting", phase="POLLING", outcome_class="HARD_TIMEOUT_UNKNOWN",
                        hard_timeout_at=now(), elapsed_seconds=int(elapsed), last_outcomes=outcomes)
                    self.ledger.write(fresh, s, "hard_timeout_unknown:" + key)
                    raise RuntimeError("异步任务达到硬超时但结果未确认；保留原 job_id，禁止重提")
                if elapsed >= LONG_RUNNING_AFTER_SECONDS and op.get("outcome_class") != "LONG_RUNNING":
                    fresh = self.ledger.read(sid); s = deepcopy(fresh["state"])
                    s["operations"][key].update(outcome_class="LONG_RUNNING", long_running_at=now(), elapsed_seconds=int(elapsed))
                    self.ledger.write(fresh, s, "long_running:" + key)
                await asyncio.sleep(5)
            payload = {"assets": [a for r in outcomes for a in _assets(r)], "jobs": outcomes}
            fresh = self.ledger.read(sid); s = deepcopy(fresh["state"])
            s["operations"][key].update(status="done", phase="TERMINAL", outcome_class="SUCCEEDED", receipt=payload, terminal_at=now())
            self.ledger.write(fresh, s, "done:" + key)
        return self.ledger.read(sid)["state"]["operations"][key]["receipt"]

    async def promote(self, sid, asset, category):
        await self.operation(sid, "promote:" + asset["id"], "promote_asset", {
            "id": asset["id"], "name": (asset.get("name") or asset["id"])[:160], "category": category,
            "validation_summary": "系统按当前制作账本的实际审核与锁定记录入库；审核操作者及证据见原任务日志。"})

    async def run(self, task_id):
        task = self.store.get(task_id)
        if not task:
            return
        sid = task["session_id"]
        async with self.session_locks.setdefault(sid, asyncio.Lock()):
            try:
                while True:
                    item = self.ledger.read(sid)
                    if not item or item["state"]["status"] != "running":
                        return
                    if self.store.get(task_id)["phase"] == "cancelled":
                        return
                    s = deepcopy(item["state"]); step = s["step"]
                    round_id = str(s["round"])
                    if step in {2, 3}:
                        payload = await self.operation(sid, f"author:{step}:{round_id}", "__author", {"step": step})
                        field = "script" if step == 2 else "board"
                        item = self.ledger.read(sid); s = deepcopy(item["state"])
                        s[field] = payload["content"]; s["status"] = "review"
                    elif step in {4, 5}:
                        layer = "characters" if step == 4 else "scenes"
                        asset_type = "CHARACTER" if layer == "characters" else "SCENE"
                        for row in s["board"][layer]:
                            if row["name"] in s[layer]:
                                continue
                            prefix = "A single uncut 3x3 nine-panel character turnaround grid. Same person, costume and hairstyle in all nine views. " if step == 4 else "A single 3x3 nine-panel scene grid. Same room layout, props and lighting, nine camera views. No people. "
                            prompt = prefix + row["description"] + "\n导演意见：" + s["feedback"].get(layer, "")
                            from .image_standard import apply_standard
                            image_args = apply_standard("generate_image_batch", {"prompts": [prompt], "resolution": "720p", "prompt_mode": "literal"}, asset_type=asset_type)
                            payload = await self.operation(sid, f"{layer}:{row['name']}:{round_id}", "generate_image_batch", image_args, generation=True)
                            assets = _assets(payload)
                            if len(assets) != 1 or not assets[0].get("id"):
                                raise RuntimeError("九宫格未返回唯一真实素材")
                            item = self.ledger.read(sid); s = deepcopy(item["state"])
                            s[layer][row["name"]] = {**assets[0], "name": row["name"] + " · " + LABELS[step]}
                            self.ledger.write(item, s, "candidate:" + row["name"])
                        item = self.ledger.read(sid); s = deepcopy(item["state"]); s["status"] = "review"
                    elif step in {6, 7}:
                        # One complete queue. No review/model call between shots.
                        if step == 6:
                            item = self.ledger.read(sid); s = deepcopy(item["state"])
                            statuses = s.setdefault("first_pass_status", {})
                            changed = False
                            for row in s["board"]["shots"]:
                                if row["shot_id"] not in statuses:
                                    statuses[row["shot_id"]] = "PENDING"; changed = True
                            if changed:
                                item = self.ledger.write(item, s, "first_pass_queue_created")
                                item = self.ledger.read(sid); s = deepcopy(item["state"])
                        for layer, category in (("characters", "face"), ("scenes", "scene")):
                            for asset in s[layer].values():
                                await self.promote(sid, asset, category)
                        targets = {r["shot_id"] for r in s["board"]["shots"]} if step == 6 else set(s["retake_ids"])
                        for shot in s["board"]["shots"]:
                            shot_id = shot["shot_id"]
                            if shot_id not in targets:
                                continue
                            if step == 6 and s.get("first_pass_status", {}).get(shot_id) == "FAILED_CONFIRMED":
                                continue
                            if step == 6 and shot_id in s["takes"]:
                                continue
                            action = shot["action"] + f" Complete this action within the first {shot['duration']} seconds, then hold the end state for the remaining footage."
                            args = {"prompt": action + " Clean footage, no captions or visible text. " + s["feedback"].get(shot_id, ""),
                                    "scene": next(r["description"] for r in s["board"]["scenes"] if r["name"] == shot["scene"]),
                                    "camera": shot["camera"], "soundscape": "Diegetic ambient sound only. Dialogue is added in postproduction.",
                                    "character_asset_ids": [s["characters"][n]["id"] for n in shot["characters"]],
                                    "scene_asset_id": s["scenes"][shot["scene"]]["id"], "duration": max(5, shot["duration"]),
                                    "resolution": "0.4", "aspect": "16:9", "shots": [{**{k: shot[k] for k in ("start_state", "completion_evidence", "end_state")}, "action": action, "duration": max(5, shot["duration"])}]}
                            try:
                                payload = await self.operation(sid, f"shot:{shot_id}:{round_id}", "submit_video", args, generation=True)
                                assets = _assets(payload)
                                if len(assets) != 1 or not assets[0].get("id"):
                                    raise RuntimeError("镜头未返回唯一真实视频：" + shot_id)
                                item = self.ledger.read(sid); s = deepcopy(item["state"])
                                s["takes"][shot_id] = {**assets[0], "shot_id": shot_id}
                                if step == 6:
                                    s.setdefault("first_pass_status", {})[shot_id] = "DONE"
                                self.ledger.write(item, s, "take:" + shot_id)
                            except asyncio.CancelledError:
                                raise
                            except Exception as exc:
                                # Isolate a shot-level generation failure. Ambiguous submissions
                                # remain in the ledger and are never replayed automatically.
                                item = self.ledger.read(sid); s = deepcopy(item["state"])
                                op = s["operations"].get(f"shot:{shot_id}:{round_id}", {})
                                if op.get("status") in {"unknown", "submitting", "waiting"}:
                                    raise
                                if step == 7 and s.get("review_retries", {}).get("7", 0) >= REVIEW_RETRY_LIMITS[7]:
                                    s["status"] = "needs_director_attention"
                                    s["error"] = f"AUTO_RETRY_EXHAUSTED: {shot_id} 补拍失败"
                                    s.setdefault("shot_failures", {})[shot_id] = f"补拍失败: {type(exc).__name__}: {exc}"
                                    self.ledger.write(item, s, "auto_retry_exhausted:" + shot_id)
                                    return
                                s.setdefault("shot_failures", {})[shot_id] = f"{type(exc).__name__}: {exc}"
                                if step == 6:
                                    s.setdefault("first_pass_status", {})[shot_id] = "FAILED_CONFIRMED"
                                s["retake_ids"] = list(dict.fromkeys([*s.get("retake_ids", []), shot_id]))
                                self.ledger.write(item, s, "shot_generation_failed:" + shot_id)
                        item = self.ledger.read(sid); s = deepcopy(item["state"])
                        if step == 6:
                            statuses = s.get("first_pass_status", {})
                            expected_ids = [row["shot_id"] for row in s["board"]["shots"]]
                            if any(statuses.get(shot_id) not in {"DONE", "FAILED_CONFIRMED"} for shot_id in expected_ids):
                                raise RuntimeError("首轮镜头队列尚未全部到达 DONE/FAILED_CONFIRMED")
                            if not s.get("first_pass_completed_at"):
                                s["first_pass_completed_at"] = now()
                                item = self.ledger.write(item, s, "first_pass_complete")
                                item = self.ledger.read(sid); s = deepcopy(item["state"])
                        s["status"] = "review"
                    else:
                        item, s = await self.postproduction(sid, s)
                    if s["status"] == "review" and s["step"] != 12 and self.store.authorization_mode(sid) == "full_authorized":
                        s.setdefault("audit", []).append({"event": "auto_director_review_started", "who": AGENT_REVIEWER,
                            "when": now(), "step": step, "candidate_sha256": sha(review_candidate(s))})
                        s["status"] = "running"
                        item = self.ledger.write(item, s, "auto_review_candidate:" + str(step))
                        item = self.ledger.read(sid)
                        evidence = None
                        candidate_sha = sha(review_candidate(item["state"]))
                        review_key = f"{item['state']['step']}:{candidate_sha}"
                        for _ in range(3):
                            try:
                                evidence = await self.direct_review(sid, item["state"])
                                break
                            except asyncio.CancelledError:
                                raise
                            except Exception as review_exc:
                                fresh = self.ledger.read(sid); current = deepcopy(fresh["state"])
                                error_counts = current.setdefault("review_errors", {})
                                review_attempt = error_counts.get(review_key, 0) + 1
                                error_counts[review_key] = review_attempt
                                error_windows = current.setdefault("review_error_windows", {})
                                window_attempt = error_windows.get(review_key, 0) + 1
                                error_windows[review_key] = window_attempt
                                resume_count = current.setdefault("review_resume_counts", {}).get(review_key, 0)
                                current["status"] = "running"
                                current.setdefault("audit", []).append({"event": "auto_review_error", "who": AGENT_REVIEWER,
                                    "when": now(), "step": current["step"], "attempt": review_attempt,
                                    "window_attempt": window_attempt, "resume_count": resume_count,
                                    "candidate_sha256": candidate_sha, "retry_key": review_key,
                                    "error": f"{type(review_exc).__name__}: {review_exc}"})
                                if window_attempt >= 3:
                                    current["status"] = "needs_director_attention"
                                    current["error"] = "AUTO_RETRY_EXHAUSTED: 导演审核服务连续三次未能返回有效结论"
                                    self.ledger.write(fresh, current, "auto_review_unavailable")
                                    return
                                item = self.ledger.write(fresh, current, "auto_review_retry:" + str(review_attempt))
                                item = self.ledger.read(sid)
                        if evidence is None:
                            return
                        latest = self.ledger.read(sid)
                        if latest["state"]["status"] != "review":
                            review_state = deepcopy(latest["state"]); review_state["status"] = "review"
                            item = self.ledger.write(latest, review_state, "auto_review_ready:" + str(review_state["step"]))
                            item = self.ledger.read(sid)
                        updated = self.ledger.review(sid, item["revision"], evidence["verdict"] == "PASS",
                            evidence.get("reason", ""), decisions=evidence.get("decisions"), actor=AGENT_REVIEWER, evidence=evidence)
                        if updated["state"]["status"] == "running":
                            continue
                        return
                    self.ledger.write(item, s, "stage:" + str(step))
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                item = self.ledger.read(sid)
                if item:
                    s = deepcopy(item["state"])
                    if s.get("status") != "needs_director_attention":
                        s.update(status="blocked", error=f"{type(exc).__name__}: {exc}")
                        self.ledger.write(item, s, "system_error")

    async def direct_review(self, sid, state):
        """Use Qwen as reviewer; the host validates and commits its structured decision."""
        import base64
        from io import BytesIO
        from PIL import Image

        candidate = review_candidate(state)
        step = state["step"]
        prompt = {"step": step, "label": LABELS[step], "candidate": candidate,
                  "locked_script": state.get("script") if step != 2 else None,
                  "instruction": state.get("instruction"), "shot_failures": state.get("shot_failures", {})}
        system = ("你是导演审核员。只判断本次实际候选，不调用工具、不改变状态、不签署最终验收。"
                  "严格遵守唯一Review Contract：verdict只能为PASS或FAIL；score必须为0到100的整数；"
                  "issues与retry_scope必须是字符串数组；reason必须是字符串。只输出JSON对象，不要Markdown或解释文字。"
                  "硬性要求不满足必须FAIL；不确定不得虚构PASS。PASS时retry_scope必须为空数组；"
                  "FAIL时只填写当前候选/当前镜头的返修范围。")

        def image_part(data, mime="image/jpeg"):
            picture = Image.open(BytesIO(data)).convert("RGB")
            picture.thumbnail((448, 448))
            output = BytesIO(); picture.save(output, format="JPEG", quality=72)
            encoded = base64.b64encode(output.getvalue()).decode("ascii")
            return {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{encoded}"}}

        async def ask(content):
            response = await self.gpu(lambda: asyncio.to_thread(self.director.kernel.director_turn, sid,
                [{"role": "user", "content": content}], system, [], json_mode=True,
                output_tokens=4000, request_timeout=300))
            raw_original = response.get("content") or ""
            if not isinstance(raw_original, str):
                raw_original = str(raw_original)
            raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw_original.strip())
            self._record_review_response(sid, step, sha(candidate), raw_original)
            try:
                decision = json.loads(raw)
            except Exception as exc:
                raise ValueError("导演审核返回无效JSON") from exc
            required_keys = {"verdict", "score", "issues", "reason", "retry_scope"}
            if not isinstance(decision, dict) or set(decision) != required_keys:
                raise ValueError("审核协议字段必须精确匹配Review Contract")
            if decision.get("verdict") not in {"PASS", "FAIL"}:
                raise ValueError("审核协议缺少有效verdict PASS/FAIL")
            decision["score"] = normalize_review_score(decision.get("score"))
            issues = decision.get("issues")
            if not isinstance(issues, list) or any(not isinstance(x, str) for x in issues):
                raise ValueError("导演审核issues格式无效")
            retry_scope = decision.get("retry_scope")
            if not isinstance(retry_scope, list) or any(not isinstance(x, str) or not x.strip() for x in retry_scope):
                raise ValueError("审核协议retry_scope格式无效")
            if not isinstance(decision.get("reason"), str):
                raise ValueError("审核协议reason必须是字符串")
            if decision["verdict"] == "PASS" and retry_scope:
                raise ValueError("PASS审核的retry_scope必须为空")
            return decision

        decisions = None
        if step in {4, 5}:
            layer = "characters" if step == 4 else "scenes"
            content = [{"type": "text", "text": "审核九宫格实际图片，而非prompt。检查九宫格完整、人物/场景类型正确、描述一致、没有明显畸形或错物。"
                        "只返回JSON {verdict:PASS|FAIL,score:0到100整数,issues:[字符串],reason:字符串,retry_scope:[字符串]}。PASS时retry_scope=[]；FAIL时只指当前候选。\n"
                        + json.dumps(prompt, ensure_ascii=False)}]
            for name, asset in state[layer].items():
                data, mime = await self.director.workbench.image(asset["id"])
                content.extend([{"type": "text", "text": f"实际候选图：{name} / {asset['id']}"}, image_part(data, mime)])
            decision = await ask(content)
        elif step in {6, 7}:
            shots = {shot["shot_id"]: shot for shot in state["board"]["shots"]}
            expected = list(shots) if step == 6 else state["retake_ids"]
            decisions = {}; issues = []; scores = []
            failures = state.get("shot_failures", {})
            for shot_id in expected:
                if shot_id in failures and shot_id not in state.get("takes", {}):
                    decisions[shot_id] = False; issues.append(f"{shot_id}: generation failed: {failures[shot_id]}"); continue
                take = state.get("takes", {}).get(shot_id)
                if not take or not take.get("id"):
                    decisions[shot_id] = False; issues.append(f"{shot_id}: no candidate asset"); continue
                duration = float(take.get("duration") or max(5, shots[shot_id]["duration"]))
                frames, _ = await self.director.workbench.video_frames(take["id"], [min(.2, duration / 8), duration * .5, max(.2, duration - .2)])
                content = [{"type": "text", "text": "审核该镜头真实视频抽帧。检查人物身份、场景、动作、首尾状态、镜头要求和画面文本。仅依据图片可见事实。"
                            "只返回JSON {verdict:PASS|FAIL,score:0到100整数,issues:[字符串],reason:字符串,retry_scope:[字符串]}。PASS时retry_scope=[]；FAIL时retry_scope只包含本镜号。\n镜头合同："
                            + json.dumps(shots[shot_id], ensure_ascii=False)}]
                for index, frame in enumerate(frames, 1):
                    content.extend([{"type": "text", "text": f"实际视频抽帧 {index}/{len(frames)}"}, image_part(frame)])
                for character in shots[shot_id]["characters"]:
                    ref = state["characters"][character]
                    data, mime = await self.director.workbench.image(ref["id"])
                    content.extend([{"type": "text", "text": f"锁定人物参考：{character}"}, image_part(data, mime)])
                scene = state["scenes"][shots[shot_id]["scene"]]
                data, mime = await self.director.workbench.image(scene["id"])
                content.extend([{"type": "text", "text": "锁定场景参考"}, image_part(data, mime)])
                result = await ask(content)
                decisions[shot_id] = result["verdict"] == "PASS"
                scores.append(float(result["score"]))
                issues.extend([f"{shot_id}: {item}" for item in result["issues"]])
            decision = {"verdict": "PASS" if all(decisions.values()) else "FAIL",
                        "score": round(sum(scores) / len(scores)) if scores else 0,
                        "issues": issues, "reason": "; ".join(issues),
                        "retry_scope": [k for k, v in decisions.items() if not v], "decisions": decisions}
        else:
            decision = await ask("审核当前文本产物，不要创作替代稿。严格按用户要求、完整性、一致性和可执行性审查。"
                "仅返回JSON {verdict:PASS|FAIL,score:0到100整数,issues:[字符串],reason:字符串,retry_scope:[字符串]}。"
                "PASS时retry_scope=[]；FAIL时retry_scope=[CURRENT_ARTIFACT]。\n" + json.dumps(prompt, ensure_ascii=False))

        issues = decision["issues"]
        if step in {6, 7}:
            if not isinstance(decisions, dict):
                raise ValueError("导演审核必须逐镜返回完整布尔结论")
            passed = all(decisions.values())
            if passed != (decision["verdict"] == "PASS"):
                raise ValueError("导演审核总结果与逐镜结论不一致")
        else:
            passed = decision["verdict"] == "PASS"
        reason = str(decision.get("reason") or "; ".join(issues))
        if not passed and not reason:
            raise ValueError("导演审核未通过时必须说明问题")
        return {"candidate_sha256": sha(candidate), "review_contract": REVIEW_CONTRACT_VERSION,
                "method": "Qwen Director multimodal review" if step in {4, 5, 6, 7} else "Qwen Director JSON review",
                "summary": f"{decision['verdict']} score={decision['score']}/100: " + ("; ".join(issues) or "无问题"),
                "verdict": decision["verdict"], "score": decision["score"], "issues": issues,
                "retry_scope": decision.get("retry_scope", []), "decisions": decisions, "reason": reason}

    def _record_review_response(self, sid, step, candidate_sha256, raw_response):
        item = self.ledger.read(sid)
        if not item:
            return
        s = deepcopy(item["state"])
        text = raw_response[:REVIEW_RAW_RESPONSE_MAX_CHARS]
        s.setdefault("audit", []).append({"event": "review_response_raw", "who": AGENT_REVIEWER,
            "when": now(), "step": step, "candidate_sha256": candidate_sha256,
            "review_contract": REVIEW_CONTRACT_VERSION,
            "response": text, "response_truncated": len(raw_response) > REVIEW_RAW_RESPONSE_MAX_CHARS,
            "response_sha256": hashlib.sha256(raw_response.encode("utf8", errors="replace")).hexdigest()})
        self.ledger.write(item, s, "review_response_raw:" + str(step))

    async def postproduction(self, sid, s):
        step = s["step"]; shots = s["board"]["shots"]; rid = str(s["round"])
        if not all("shot:" + r["shot_id"] in s["locks"] for r in shots):
            raise ValueError("所有镜头审核锁定后才可剪辑交付")
        for shot in shots:
            await self.promote(sid, s["takes"][shot["shot_id"]], "other")
        if step == 8:
            filename = "director_" + self.ledger.read(sid)["task_id"][:8] + "_r" + rid + ".mp4"
            result = await self.operation(sid, "edit:" + rid, "create_edit_timeline", {"output_filename": filename,
                "clips": [{"asset_id": s["takes"][r["shot_id"]]["id"], "start_seconds": 0, "duration_seconds": r["duration"]} for r in shots]})
            s["edit"] = {"filename": result.get("filename") or filename, "receipt": result}
        elif step == 9:
            from .voice_studio_adapter import VOICE_REF, TOOL_VERSION
            lines = []; cursor = 0
            for shot in shots:
                for index, line in enumerate(shot["dialogue"]):
                    key = f"voice:{shot['shot_id']}:{index}:{rid}"
                    binding = {"source_sha": s["locks"]["shot:" + shot["shot_id"]]["sha256"], "shot_id": shot["shot_id"],
                               "script_version": s["locks"]["script"]["sha256"], "board_version": s["locks"]["board"]["sha256"],
                               "predicate_id": key, "tool_version": TOOL_VERSION}
                    result = await self.operation(sid, key, "__voice", {"text": line["text"], "section_id": key,
                        "voice_config_ref": VOICE_REF, "binding": binding, "current_binding": binding})
                    if result.get("status") != "generated" or not (result.get("audio") or {}).get("candidate_path"):
                        raise RuntimeError("配音未完成：" + str(result.get("receipt_type")))
                    lines.append({"audio": result["audio"], "shot_id": shot["shot_id"], "text": line["text"],
                                  "start": cursor, "window": shot["duration"] / max(1, len(shot["dialogue"]))})
                    cursor += shot["duration"] / max(1, len(shot["dialogue"]))
                if not shot["dialogue"]:
                    cursor += shot["duration"]
            if lines:
                result = await self.operation(sid, "sound:" + rid, "__sound", {"filename": s["edit"]["filename"], "lines": lines})
                s["sound"] = result
            else:
                s["sound"] = {"filename": s["edit"]["filename"], "cues": [], "status": "no_dialogue"}
        elif step == 10:
            cues = s["sound"]["cues"]
            s["subtitles"] = await self.operation(sid, "subtitles:" + rid, "__subtitles", {"filename": s["sound"]["filename"], "cues": cues}) if cues else {"filename": s["sound"]["filename"], "status": "no_dialogue"}
        elif step == 11:
            filename = s["subtitles"]["filename"]
            result = await self.operation(sid, "register:" + rid, "register_edit_video", {"filename": filename, "name": "导演成片 · r" + rid})
            asset = result.get("asset") or next(iter(_assets(result)), None)
            if not asset or not asset.get("id"):
                raise RuntimeError("成片登记没有返回素材ID")
            await self.promote(sid, asset, "other")
            s["delivery_asset"] = asset
            s["delivery"] = await self.operation(sid, "delivery:" + rid, "export_approved_video", {"id": asset["id"], "filename": filename})
        item = self.ledger.read(sid)
        # Operations update the ledger; merge only this step's actual receipt.
        fresh = deepcopy(item["state"])
        for key in ("edit", "sound", "subtitles", "delivery_asset", "delivery"):
            if key in s:
                fresh[key] = s[key]
        fresh["step"] = step + 1
        if step == 11:
            fresh["status"] = "review"
        return item, fresh
