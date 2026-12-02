"""Host-owned recall, side-effect receipts and delivery checks for the native loop."""
from __future__ import annotations
import hashlib
import json
import os
import sqlite3
import subprocess
import time
from contextlib import contextmanager
from pathlib import Path
from .postprocess import DEFAULT_EDIT_DIR, DEFAULT_FFMPEG, _safe_name

VERSION = "2026.10.06.1"
HANDBOOK = "managed:director-production-handbook"
CINEMA = "managed:director-cinema-review"


class ProductionReliability:
    def __init__(self, capabilities):
        self.capabilities = capabilities
        self.path = capabilities.home / "director-reliability.sqlite3"
        with self.db() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS decisions(id INTEGER PRIMARY KEY, session_id TEXT, created REAL, record TEXT);
                CREATE TABLE IF NOT EXISTS operations(intent TEXT PRIMARY KEY, session_id TEXT, root_id TEXT,
                    name TEXT, args TEXT, state TEXT, result TEXT, created REAL);
            """)

    @contextmanager
    def db(self):
        connection = sqlite3.connect(self.path, timeout=30)
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def audit(self, sid, record):
        with self.db() as db:
            db.execute("INSERT INTO decisions(session_id,created,record) VALUES(?,?,?)",
                       (sid, time.time(), json.dumps(record, ensure_ascii=False)))

    def recall(self, sid, review=False):
        """Read real content on every decision, including after context compaction."""
        project = self.capabilities.project_read(sid)
        state = project["state"]
        phase = str(state.get("stage") or state.get("phase") or "")
        references = [(HANDBOOK, "SKILL.md"), (HANDBOOK, "references/state-recall.md")]
        if review:
            references = [(CINEMA, "SKILL.md"), (CINEMA, "references/review-rubric.md")]
        elif any(x in phase for x in ("角色", "场景", "character", "scene", "prepar")):
            references.append((HANDBOOK, "references/character-scene-continuity.md"))
        elif any(x in phase for x in ("review", "审", "deliver", "字幕")):
            references.append((HANDBOOK, "references/review-delivery.md"))
        loaded, evidence = [], []
        for skill_id, file in references:
            try:
                entry, path = self.capabilities.resolve_skill(skill_id, file)
                if not entry["enabled"]:
                    continue
                page = self.capabilities.call(sid, "skills_read", {"id": skill_id, "file": file, "length": 12000})
                loaded.append(page["text"])
                evidence.append({"id": skill_id, "file": file, "sha256": page["sha256"], "chars": len(page["text"])})
            except ValueError:
                continue
        encoded = json.dumps(state, ensure_ascii=False)
        reference = self.capabilities.archive_result(sid, "state-recall", json.dumps(project, ensure_ascii=False))
        # Preserve structured current pointers; large originals are paged by tools.
        def bounded(value, limit=800):
            text = json.dumps(value, ensure_ascii=False)
            return value if len(text) <= limit else {"excerpt": text[:limit], "requires_read": reference}
        short = {key: bounded(state[key]) for key in (
            "project_id", "episode", "script_revision", "character_revision", "scene_revision", "stage", "phase",
            "change_sequence", "processed_change_sequence", "active_jobs", "selection", "unfinished", "defects",
            "checkpoint", "next_action", "delivery", "review_context", "phone_story_text_presentation", "postproduction_story_text", "phone_chat_render") if key in state}
        if len(encoded) <= 5000:
            short = state
        receipt = {"version": VERSION, "project_revision": project["revision"], "state_sha256": reference["sha256"],
                   "state_file": reference["path"], "skills": evidence, "review": review}
        self.audit(sid, receipt)
        return "\n宿主本轮实际取回的项目状态（当前版本优先于旧故事锚点）：\n" + json.dumps(
            {"revision": project["revision"], "state": short, "full_state": reference}, ensure_ascii=False) + (
            "\n本轮已加载工作规则：\n" + "\n".join(loaded))

    def reserve(self, sid, root_id, name, args, call_id):
        """Freeze an intent before a side effect; new call IDs cannot bypass unknown receipts."""
        canonical = json.dumps(args, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        with self.db() as db:
            for (encoded,) in db.execute("SELECT record FROM decisions WHERE session_id=? AND record LIKE '%rejected_mutation%' ORDER BY id DESC LIMIT 100", (sid,)):
                rejected = json.loads(encoded).get("rejected_mutation") or {}
                if rejected.get("name") == name and rejected.get("arguments") == args:
                    raise ValueError("该补拍参数未通过剧本与修改计划一致性检查；先修正计划，不能直接执行原候选")
        state = self.capabilities.project_read(sid)["state"]
        attempt = state.get("execution_attempt") or {}
        attempt_id = attempt.get("id", "default") if isinstance(attempt, dict) else str(attempt)
        intent = hashlib.sha256(f"{root_id}:{attempt_id}:{name}:{canonical}".encode()).hexdigest()
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT state,result FROM operations WHERE intent=?", (intent,)).fetchone()
            if row:
                return intent, row[0], json.loads(row[1]) if row[1] else None
            # Unknown operations of the same kind must be reconciled before another submission.
            unknown = db.execute("SELECT intent FROM operations WHERE root_id=? AND name=? AND state='unknown'",
                                 (root_id, name)).fetchone()
            if unknown:
                raise RuntimeError(f"提交回执未知，先对账原制作意图 {unknown[0]}；更改参数或调用ID不能重复提交")
            db.execute("INSERT INTO operations VALUES(?,?,?,?,?,?,?,?)",
                       (intent, sid, root_id, name, canonical, "unknown", None, time.time()))
        return intent, "new", None

    def acknowledge(self, intent, result):
        with self.db() as db:
            db.execute("UPDATE operations SET state='acknowledged',result=? WHERE intent=?",
                       (json.dumps(result, ensure_ascii=False), intent))

    def reject(self, intent, result):
        """Record a definitive no-side-effect rejection; ambiguous failures stay unknown."""
        with self.db() as db:
            db.execute("UPDATE operations SET state='rejected',result=? WHERE intent=? AND state='unknown'",
                       (json.dumps(result, ensure_ascii=False), intent))

    def reject_explicit_workbench_http400(self, root_id, name, args, *, task_id, error):
        """Reconcile an exact Workbench HTTP 400 before allowing corrected arguments."""
        if "Director Workbench returned HTTP 400:" not in str(error or ""):
            return False
        canonical = json.dumps(args, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        result = {"task_id": task_id, "error": str(error), "no_side_effect": True,
                  "basis": "Workbench returned explicit HTTP 400 before acceptance; no job receipt exists"}
        with self.db() as db:
            row = db.execute("SELECT intent FROM operations WHERE root_id=? AND name=? AND args=? AND state='unknown'",
                             (root_id, name, canonical)).fetchone()
            if not row:
                return False
            db.execute("UPDATE operations SET state='rejected',result=? WHERE intent=? AND state='unknown'",
                       (json.dumps(result, ensure_ascii=False), row[0]))
        return True

    def check_delivery(self, sid, root, tasks):
        """Fail closed on missing evidence; model prose cannot mark a film delivered."""
        state = self.capabilities.project_read(sid)["state"]
        delivery = state.get("delivery") or {}
        gaps = []
        from .soundtrack_state import delivery_error,active_revision
        audio_gap=delivery_error(state)
        if audio_gap:gaps.append(audio_gap)
        from .phone_chat import delivery_error as phone_delivery_error
        try:phone_gap=phone_delivery_error(state)
        except ValueError as exc:phone_gap=str(exc)
        if phone_gap:gaps.append(phone_gap)
        if root["result"].get("pending_messages"):
            gaps.append("仍有未处理用户修改")
        if state.get("processed_change_sequence") != state.get("change_sequence"):
            gaps.append("最新修改尚未处理")
        if not state.get("script_revision") or delivery.get("script_revision") != state.get("script_revision"):
            gaps.append("交付没有绑定当前剧本版本")
        if state.get("defects") or state.get("unfinished"):
            gaps.append("仍有未解决缺陷或未完成对象")
        related = [t for t in tasks if str(t.get("idempotency_key") or "").startswith(f"project:{root['task_id']}:")]
        if any(t["phase"] not in {"complete", "failed", "cancelled"} for t in related):
            gaps.append("仍有活动作业或回执未知")
        with self.db() as db:
            if db.execute("SELECT 1 FROM operations WHERE root_id=? AND state='unknown'", (root["task_id"],)).fetchone():
                gaps.append("存在未对账制作意图")
        filename = delivery.get("filename")
        registered = [t for t in related if t.get("tool_name") == "register_edit_video" and t["phase"] == "complete"
                      and (t.get("tool_args") or {}).get("filename") == filename]
        if not registered:
            gaps.append("缺少当前成片文件的真实登记回执")
        # Require host-produced review evidence, not an arbitrary state pass flag.
        required = ("picture", "audio", "subtitles", "coverage")
        for aspect in required:
            review = (delivery.get("reviews") or {}).get(aspect) or {}
            evidence = review.get("evidence_file")
            valid = False
            if evidence:
                path = Path(evidence).resolve()
                if self.capabilities.record_root(sid) in path.parents and path.is_file():
                    try:
                        record = json.loads(path.read_text(encoding="utf8"))
                        from .workflow_evidence import full_review_approved
                        valid = (full_review_approved(record) and record.get("filename") == filename
                                 and record.get("script_revision") == state.get("script_revision")
                                 and (record.get("checks") or {}).get(aspect) == "pass"
                                 and (not active_revision(state) or record.get("soundtrack_revision")==active_revision(state)))
                    except (ValueError, OSError):
                        pass
            if not valid:
                gaps.append(f"{aspect} 缺少当前版本真实媒体审查证据，不能用模型自述代替")
        from .production_sequence import review_approved
        if state.get('shots') and not all(review_approved(state,shot['shot_id'],root['result'].get('shot_reviews',{}).get(shot['shot_id'])) for shot in state['shots']):
            gaps.append('选用镜头仍有当前版本未决审核，不得用整片样帧覆盖逐镜门禁')
        file_result = None
        if filename and registered:
            try:
                file_result = verify_file(filename)
                if delivery.get("sha256") != file_result["sha256"]:
                    gaps.append("交付文件哈希未绑定或已变化")
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
                gaps.append(str(exc))
        result = {"passed": not gaps, "gaps": gaps, "file": file_result, "validator": VERSION}
        self.audit(sid, {"delivery_check": result, "root_id": root["task_id"]})
        return result


def verify_file(filename, edit_dir=None, ffmpeg=None):
    directory = (edit_dir or Path(os.getenv("DIRECTOR_V2_EDIT_DIR") or DEFAULT_EDIT_DIR)).resolve()
    path = (directory / _safe_name(filename)).resolve()
    if path.parent != directory or not path.is_file() or not path.stat().st_size:
        raise ValueError("成片文件不存在或越界")
    executable = ffmpeg or Path(os.getenv("DIRECTOR_V2_FFMPEG") or DEFAULT_FFMPEG)
    result = subprocess.run([str(executable), "-v", "error", "-xerror", "-i", str(path), "-map", "0:v:0",
                             "-map", "0:a?", "-f", "null", "-"], capture_output=True, timeout=1800)
    if result.returncode:
        raise RuntimeError("成片不能完整解码：" + result.stderr.decode("utf8", errors="replace")[-600:])
    with path.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    return {"filename": filename, "sha256": digest, "bytes": path.stat().st_size, "decode": "pass"}




