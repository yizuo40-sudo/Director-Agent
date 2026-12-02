"""Native director Skill management and session-isolated persistent state."""
from __future__ import annotations
import hashlib
import json
import os
import re
import sqlite3
import tempfile
import threading
from contextlib import contextmanager
from pathlib import Path

def frontmatter(text):
    """Read only required scalar metadata; never evaluate arbitrary YAML."""
    match = re.match(r"\A---\s*\r?\n(.*?)\r?\n---\s*(?:\r?\n|\Z)", text, re.S)
    if not match:
        return {}
    result = {}
    lines = match.group(1).splitlines()
    for i, line in enumerate(lines):
        found = re.match(r"^\s*(name|description|version):\s*(.*)$", line)
        if not found:
            continue
        value = found.group(2).strip()
        if value in {"|", "|-", ">", ">-"}:
            block = []
            for subsequent in lines[i + 1:]:
                if subsequent and not subsequent[0].isspace():
                    break
                block.append(subsequent.strip())
            value = " ".join(block)
        elif value.startswith('"'):
            try:
                value = json.loads(value)
            except ValueError:
                return {}
        elif value.startswith("'") and value.endswith("'"):
            value = value[1:-1].replace("''", "'")
        result[found.group(1)] = value
    return result


def tool(name, description, properties, required=()):
    return {"type": "function", "function": {"name": name, "description": description,
            "parameters": {"type": "object", "properties": properties, "required": list(required), "additionalProperties": False}}}


from .motion_window import WINDOW_PROPERTIES
from .motion_seam import PROPERTIES as SEAM_PROPERTIES
from .person_region import PROPERTIES as PERSON_PROPERTIES
from .evidence_contract import PROPERTIES as EVIDENCE_PROPERTIES, REQUIRED as EVIDENCE_REQUIRED
from .skill_governance import SkillStore
from .inspection_receipts import PROPERTIES as INSPECTION_PROPERTIES, REQUIRED as INSPECTION_REQUIRED

from .blind_package import PROPERTIES as BLIND_PROPERTIES, REQUIRED as BLIND_REQUIRED

from .voice_studio_adapter import PROPERTIES as VOICE_PROPERTIES, REQUIRED as VOICE_REQUIRED
from .asr_evaluation import PROPERTIES as ASR_PROPERTIES, REQUIRED as ASR_REQUIRED

TOOLS = [
    tool("request_voiceover", "Call local VoiceStudio with the locked SuTang reference. Host config pins mounted URLs, runtime manifest and reference SHA. Bounded automatic retries only before confirmed submission; ambiguous POSTs degrade without duplicate rendering. Output is an unapproved candidate with section-specific problems and unknown voice/artistic quality; watermark settings are never written. Native async entry, not audio mixing.", VOICE_PROPERTIES, VOICE_REQUIRED),
    tool("assess_asr_alignment", "Pure ASR v1 CER and boundary comparison of supplied unchanged CPU worker receipts, audio metadata, timeline truth and six-field sidecars. No new ASR or media execution. Refusal/insufficient evidence stays unknown. Technical usability is not voice identity, artistic quality or production approval.", ASR_PROPERTIES, ASR_REQUIRED),
    tool("import_blind_package_statistics", "Read-only import of exact supplied B handoff JSON and original feedback CSV, pinned hashes/six-field bindings. Same-shot related versions and identical-byte sources are separate groups; statistical independence stays unknown. Descriptive statistics retain overall human words, never component labels. No fitting, threshold decision, approval, IO or production updates.", BLIND_PROPERTIES, BLIND_REQUIRED),
    tool("aggregate_person_window_evidence", "Join existing bounded detector receipts against supplied complete-window PTS/RGB metadata. Numeric all-person rectangle union only; target foreground and quality stay unknown. Default pure join; explicit verify_workbench_metadata=true routes through the asynchronous existing read-only MCP inspector. No new decode/model/media write or approval; expectations do not authenticate host SHA.", INSPECTION_PROPERTIES, INSPECTION_REQUIRED),
    tool("localize_audio_track_evidence", "Join existing full-track PCM sample metadata and measured dBFS bins; report technical energy candidates with unknown identity/quality. Default pure join; verify_workbench_metadata=true explicitly uses the asynchronous read-only MCP inspector. No new FFT/decoder/ASR/media changes or gate.", INSPECTION_PROPERTIES, INSPECTION_REQUIRED),
    tool("validate_readonly_evidence", "Read-only diagnostic of supplied six-field evidence bindings, units/sample scope and exact UTF-8 raw receipt hash. valid describes record integrity; reusable only matches caller-supplied expectations. Neither proves execution, authenticates current state/receipt IDs, verifies quality, nor grants production approval. No IO, measurement or historical-record change.", EVIDENCE_PROPERTIES, EVIDENCE_REQUIRED),
    tool("prepare_person_regions", "Measure overlapping person bounding rectangles on2-12 current-take full-resolution frames using a pinned CPU detector. Not unique people count, head/segmentation area or absence proof. Identity, motion, audio and artistic checks stay unknown; no retake or approval.",PERSON_PROPERTIES,["shot_id","asset_id"]),
    tool("prepare_motion_seam", "Measure two current-take consecutive-frame windows on CPU using actual PTS, bound PNG/source hashes and optical-flow direction/speed. No model load, no source change, all action/audio/lip/artistic gates stay unknown.", SEAM_PROPERTIES,["left","right"]),
    tool("director_candidate_list","Read bounded immutable candidate history for this session. Receipts and comparisons are not media approval.",{"limit":{"type":"integer","minimum":1,"maximum":40}},[]),
    tool("director_candidate_read","Read an actual current-session candidate entry by its returned hash ID.",{"id":{"type":"string","pattern":"^[a-f0-9]{64}$"}},["id"]),
    tool("prepare_motion_window", "CPU-decode2-12 consecutive encoded frames of the current session shot take with actual PTS, hashes and script/plan binding. Optional pixel ROI. Does not load models, modify source, approve motion or create formal edits.", WINDOW_PROPERTIES,["shot_id","asset_id"]),
    tool("observe_motion_window", "Prepare the same bounded CPU window and request ordered visual observations under the host GPU lock if media queue is idle. Reports model assertions separately; all quality gates stay unknown. Not a complete motion/audio or artistic review.", WINDOW_PROPERTIES,["shot_id","asset_id"]),
    tool("prepare_postproduction_audio", "Mix actual supplied dialogue/music/effect/ambience files from Deliverables on CPU into a new content-addressed WAV. Music ducks under dialogue. Does not synthesize voices or approve sound/lip sync; use existing replace_video_audio for a reviewed new picture version and re-audit before subtitles.", {"duration_seconds":{"type":"number","exclusiveMinimum":0,"maximum":600},"tracks":{"type":"array","minItems":1,"maxItems":12,"items":{"type":"object","additionalProperties":False,"properties":{"filename":{"type":"string","maxLength":140},"role":{"type":"string","enum":["dialogue","music","effect","ambience"]},"start":{"type":"number","minimum":0},"source_in":{"type":"number","minimum":0},"source_out":{"type":"number","exclusiveMinimum":0},"gain_db":{"type":"number","minimum":-40,"maximum":12}},"required":["filename","role","source_in","source_out"]}}},["tracks","duration_seconds"]),
    tool("director_reference_search", "Search pinned official Agent/MCP/tool documents with literal keywords. Returns source paragraphs, commit and SHA; reference data are not current instructions or media approval. CPU only.", {"query":{"type":"string","minLength":2,"maxLength":200},"repo":{"type":"string"},"limit":{"type":"integer","minimum":1,"maximum":8}},["query"]),
    tool("director_reference_read", "Read actual pinned reference document by returned document_id and source line. Changed versions are rejected; no arbitrary filesystem access.", {"document_id":{"type":"string"},"start_line":{"type":"integer","minimum":1},"length":{"type":"integer","minimum":1,"maximum":80}},["document_id"]),
    tool("director_code_review_list", "List host-created OCR review snapshots. These are code review inputs, not automatic verdicts or autonomous repair evidence.", {}),
    tool("director_code_review_read", "Read real OCR file selection, resolved rules, git diff or validation for a listed immutable snapshot. Review every file; no model execution or arbitrary shell.", {"packet_id":{"type":"string","pattern":"^[a-z0-9-]{1,64}$"},"part":{"type":"string","enum":["preview","rules","diff","validation"]},"offset":{"type":"integer","minimum":0},"length":{"type":"integer","minimum":1,"maximum":10000}},["packet_id"]),
    tool("director_memory_candidates", "读取本会话未验证的改进候选，选择实际回归/实操验证；不能把候选当作已学会或审核通过。", {"limit":{"type":"integer","minimum":1,"maximum":10}}),
    tool("director_memory_issues", "检索历史陪跑故障与未决项快照，保留原状态及来源，不视为实时状态或已修好；再用当前工作台回执复验。", {"query":{"type":"string","maxLength":200},"limit":{"type":"integer","minimum":1,"maximum":10}}),
    tool("director_memory_status", "查看用户授权导入的导演历史记忆状态；不是当前制作状态。", {}),
    tool("director_memory_search", "按关键词检索授权的导演相关历史原文。用空格分开关键词；每个结果带来源/时间/角色。历史用户话不自动恢复任务，助手说完成必须复核证据。", {"query":{"type":"string","minLength":2,"maxLength":200},"limit":{"type":"integer","minimum":1,"maximum":10},"thread_id":{"type":"string"},"role":{"type":"string","enum":["user","assistant"]}},["query"]),
    tool("director_memory_read", "按实际检索message_id分页读取来源原文，不读任意磁盘或无关聊天。", {"message_id":{"type":"string","pattern":"^[0-9a-f]{32}$"},"offset":{"type":"integer","minimum":0},"length":{"type":"integer","minimum":1,"maximum":6000}},["message_id"]),
    tool("director_memory_lessons", "查已验证的工作流教训，证据/代码版本不符时不采纳；不是剧情事实或媒体验收结果。", {"query":{"type":"string","maxLength":200},"limit":{"type":"integer","minimum":1,"maximum":8}}),
    tool("director_memory_feedback", "记录失败、原因假设和拟改方法为待验证学习候选。不能自报学会，不能激活规则或放行素材；成功须另做实际回归/实操并由宿主登记证据。", {"source_message_ids":{"type":"array","maxItems":12,"items":{"type":"string","pattern":"^[0-9a-f]{32}$"}},"failure":{"type":"string","minLength":1,"maxLength":2000},"proposed_change":{"type":"string","minLength":1,"maxLength":2000},"evidence":{"type":"string","maxLength":3000}},["source_message_ids","failure","proposed_change","evidence"]),
    tool("skills_list", "List actual director Skills, their source, enabled state and content hash. Managed Skills are writable; shared Skills are reference-only.", {}),
    tool("skills_read", "Read only an enabled, host-approved managed Skill or hash-approved Markdown appendix. Disabled/unapproved managed bodies are blocked. Shared documents are reference-only. Managed reads are registered in SQLite.",
         {"id": {"type": "string"}, "file": {"type": "string", "default": "SKILL.md"}, "offset": {"type": "integer", "minimum": 0}, "length": {"type": "integer", "minimum": 1, "maximum": 12000}}, ["id"]),
    tool("skill_manage", "Write a disabled managed Skill candidate or disable a Skill. Changed content clears activation. enable requires current expected_sha256 and an approval_id from the trusted host Xiaoying approval registry; agents cannot issue approvals. CAS applies even to unchanged writes. Preserve old versions.",
         {"action": {"type": "string", "enum": ["write", "enable", "disable"]}, "name": {"type": "string"}, "content": {"type": "string"}, "expected_sha256": {"type": "string"}, "approval_id": {"type": "string", "pattern": "^[0-9a-f]{32}$"}}, ["action", "name"]),
    tool("project_state_read", "Read current chat's durable project state, revision and real file path. Use it after restart; never import another chat's story/cast automatically.", {}),
    tool("project_state_write", "Merge project state for this chat: script/cast/scene versions, job ids, chosen takes, timeline, defects, checkpoint and next action. CAS revision prevents stale overwrites. This saves facts, not an approval or production-completion claim.",
         {"expected_revision": {"type": "integer", "minimum": 0}, "patch": {"type": "object"}}, ["expected_revision", "patch"]),
    tool("read_file", "Read allowed Markdown/JSON. Chat history archives expose original user/assistant dialogue, excluding recursive tool receipts. Use dialogue_index and message_index to read the exact script directly, then save project state. Offsets address the returned view, not raw JSON. Does not read other chats or arbitrary disk paths.",
         {"path": {"type": "string"}, "offset": {"type": "integer", "minimum": 0}, "length": {"type": "integer", "minimum": 1, "maximum": 12000}, "message_index": {"type": "integer", "minimum": 0}}, ["path"])]
BY_NAME = {t["function"]["name"]: t for t in TOOLS}


class DirectorCapabilities:
    def __init__(self, home, shared_roots=None):
        self.home = Path(home).resolve()
        self.skills = self.home / "director-skills"
        self.skills.mkdir(parents=True, exist_ok=True)
        configured_shared = os.environ.get("DIRECTOR_SHARED_SKILLS", "")
        default_shared = [item for item in configured_shared.split(os.pathsep) if item.strip()]
        self.shared = [Path(p).expanduser().resolve() for p in (shared_roots if shared_roots is not None else default_shared)]
        self.path = self.home / "director-capabilities.sqlite3"
        self.lock = threading.RLock()
        with self.db() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS skill_flags(name TEXT PRIMARY KEY, enabled INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS skill_activations(name TEXT PRIMARY KEY, approval_id TEXT NOT NULL, sha256 TEXT NOT NULL, version TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS skill_versions(name TEXT, sha256 TEXT, content TEXT, PRIMARY KEY(name,sha256));
                CREATE TABLE IF NOT EXISTS projects(session_id TEXT PRIMARY KEY, revision INTEGER NOT NULL, state TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS project_versions(session_id TEXT,revision INTEGER,state TEXT,PRIMARY KEY(session_id,revision));
                CREATE TABLE IF NOT EXISTS skill_reads(session_id TEXT,skill_id TEXT,file TEXT,sha256 TEXT,PRIMARY KEY(session_id,skill_id,file));
            """)

    @contextmanager
    def db(self):
        db = sqlite3.connect(self.path, timeout=30)
        try:
            with db:
                yield db
        finally:
            db.close()

    @staticmethod
    def slug(name):
        if not re.fullmatch(r"[a-z][a-z0-9-]{0,62}", name):
            raise ValueError("Skill name must be a lowercase slug, for example director-editing-lessons")
        return name

    info_header = staticmethod(frontmatter)

    @staticmethod
    def info(path):
        data = path.read_bytes()
        text = data.decode("utf-8-sig")
        metadata = frontmatter(text)
        return {"name": metadata.get("name") or path.parent.name, "description": str(metadata.get("description") or "")[:160],
                "version": metadata.get("version"),
                "sha256": hashlib.sha256(data).hexdigest(), "path": str(path)}

    def listing(self):
        return SkillStore(self).listing()

    def resolve_skill(self, skill_id, relative="SKILL.md"):
        return SkillStore(self).resolve(skill_id, relative)

    @staticmethod
    def page(path, offset=0, length=2000, message_index=None):
        if offset < 0 or not 1 <= length <= 12000:
            raise ValueError("Invalid text page")
        data = path.read_bytes()
        text = data.decode("utf-8-sig")
        metadata = {}
        try:
            value = json.loads(text) if path.suffix.lower() == '.json' else None
        except ValueError:
            value = None
        if isinstance(value, list) and value and all(isinstance(m, dict) and m.get('role') in {'user','assistant','tool','system'} for m in value):
            dialogue = [(i,m) for i,m in enumerate(value) if m.get('role') in {'user','assistant'} and not m.get('tool_calls') and isinstance(m.get('content'),str) and m['content'].strip() and not m['content'].startswith(('历史工具返回数据','更早聊天资料','以上是刚执行','以上是本轮实际'))]
            metadata = {'view':'conversation_dialogue','dialogue_index':[{'message_index':i,'role':m['role'],'chars':len(m['content']),'preview':m['content'][:100]} for i,m in dialogue[-30:]], 'note':'原始文件保留完整工具回执；本视图只读实际对话，不递归读取工具回执。用message_index直接取原剧本。'}
            if message_index is not None:
                match = next((m for i,m in dialogue if i == message_index),None)
                if match is None:raise ValueError('message_index belongs to a different archive. Valid original dialogue indices for THIS path: '+str([i for i,m in dialogue]))
                text = match['content']
                metadata['message_index'] = message_index
            else:
                text = '\n\n'.join(f'[{i}] {m["role"]}\n{m["content"]}' for i,m in dialogue)
        elif message_index is not None:
            raise ValueError('message_index requires a conversation archive')
        return {**metadata, "path": str(path), "sha256": hashlib.sha256(data).hexdigest(), "offset": offset, "total_chars": len(text),
                "text": text[offset:offset + length], "next_offset": offset + length if offset + length < len(text) else None}

    @staticmethod
    def atomic(path, text):
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, temp = tempfile.mkstemp(prefix=".director-", suffix=".tmp", dir=path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf8", newline="\n") as file:
                file.write(text); file.flush(); os.fsync(file.fileno())
            os.replace(temp, path)
        finally:
            if os.path.exists(temp):
                os.remove(temp)

    def manage(self, action, name, content=None, expected_sha256=None, approval_id=None):
        return SkillStore(self).manage(action, name, content, expected_sha256, approval_id)

    def project_path(self, sid):
        return self.home / "director-projects" / hashlib.sha256(sid.encode()).hexdigest()[:16] / "state.json"

    def project_read(self, sid):
        with self.db() as db:
            row = db.execute("SELECT revision,state FROM projects WHERE session_id=?", (sid,)).fetchone()
        return {"session_id": sid, "revision": row[0] if row else 0, "state": json.loads(row[1]) if row else {},
                "path": str(self.project_path(sid)), "exists": row is not None}

    @staticmethod
    def merge(base, patch):
        output = dict(base)
        for key, value in patch.items():
            output[key] = DirectorCapabilities.merge(output[key], value) if isinstance(value, dict) and isinstance(output.get(key), dict) else value
        return output

    def project_write(self, sid, expected_revision, patch):
        with self.lock, self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT revision,state FROM projects WHERE session_id=?", (sid,)).fetchone()
            revision, state = (row[0], json.loads(row[1])) if row else (0, {})
            if revision != expected_revision:
                raise ValueError(f"Project revision conflict: current={revision}; read current state and merge your change")
            new_state = self.merge(state, patch)
            frozen_script = state.get("script")
            if isinstance(frozen_script, dict) and (frozen_script.get("checkpoint") or {}).get("locked"):
                changed_script = new_state.get("script")
                if (not isinstance(changed_script, dict) or changed_script.get("text") != frozen_script.get("text")
                        or (changed_script.get("checkpoint") or {}).get("locked") is not True
                        or new_state.get("script_revision") != state.get("script_revision")):
                    raise ValueError("剧本已锁定，不可修改或解锁；请创建新对话任务，封存旧任务")
            board_lock = state.get("storyboard_checkpoint") or {}
            if board_lock.get("locked") and new_state.get("shots") != state.get("shots"):
                raise ValueError("分镜已锁定，不可修改；请创建新对话任务")
            from .candidate_safety import validate_selection_patch
            validate_selection_patch(state,new_state,self.record_root(sid))
            if new_state.get('script_revision') and isinstance(new_state.get('script'),dict) and new_state['script'].get('text'):
                from .shot_planning import validate_plan
                new_state['shot_plan_validation']=validate_plan(new_state)
            encoded = json.dumps(new_state, ensure_ascii=False, sort_keys=True)
            if new_state == state and row:
                return {"saved": True, "unchanged": True, **self.project_read(sid)}
            db.execute("INSERT OR REPLACE INTO projects VALUES (?,?,?)", (sid, revision + 1, encoded))
            db.execute("INSERT INTO project_versions VALUES (?,?,?)", (sid, revision + 1, encoded))
        # The SQLite commit is authoritative; state.json is a recoverable view.
        result = self.project_read(sid)
        self.atomic(self.project_path(sid), json.dumps(result, ensure_ascii=False, indent=2))
        return {"saved": True, **result, 'planning_validation':result['state'].get('shot_plan_validation')}

    def history_context(self):
        from .source_memory import SourceMemory
        return SourceMemory(self.home).context()

    def call(self, sid, name, args):
        if name == "request_voiceover":
            from .voice_studio_adapter import receipt
            return receipt(args, "async_adapter_required")
        if name == "assess_asr_alignment":
            from .asr_evaluation import assess_native
            return assess_native(args)
        if name == "import_blind_package_statistics":
            from .blind_package import assess, _result
            if not isinstance(args, dict) or set(args) != {"documents", "expected"}:
                return _result("error", "invalid_input")
            return assess(args["documents"], args["expected"])
        if name in {'aggregate_person_window_evidence', 'localize_audio_track_evidence'}:
            from .inspection_receipts import assess, receipt
            if not isinstance(args, dict) or not {'evidence', 'expected'} <= set(args) or not set(args) <= {'evidence', 'expected', 'verify_workbench_metadata'}:
                return receipt('error', 'invalid_input')
            if type(args.get('verify_workbench_metadata', False)) is not bool:
                return receipt('error', 'invalid_input')
            if args.get('verify_workbench_metadata'):
                return receipt('unknown', 'async_adapter_required')
            kind = 'person_window' if name == 'aggregate_person_window_evidence' else 'audio_track'
            return assess(kind, args['evidence'], args['expected'])
        if name == "validate_readonly_evidence":
            from .evidence_contract import assess
            return assess(**args)
        if name=='director_candidate_list':
            from .candidate_safety import list_entries
            return list_entries(self,sid,args.get('limit',20))
        if name=='director_candidate_read':
            from .candidate_safety import read_entry
            return read_entry(self,sid,args['id'])
        if name=='prepare_person_regions':
            from .person_region import prepare
            with self.lock:return prepare(self,sid,args)
        if name=='prepare_motion_seam':
            from .motion_seam import prepare
            with self.lock:return prepare(self,sid,args)
        if name in {'prepare_motion_window','observe_motion_window'}:
            from .motion_window import prepare
            with self.lock:
                result=prepare(self,sid,args)
                proof=self.archive_result(sid,'motion-window-preparation',json.dumps(result,ensure_ascii=False))
                return {**result,'evidence_file':proof['path'],'evidence_sha256':proof['sha256']}
        if name == 'prepare_postproduction_audio':
            from .audio_postproduction import mix_stems
            from .production_sequence import pipeline_state
            with self.lock:
                project = self.project_read(sid)
                state = project['state']
                result = mix_stems(**args)
                result = {**result, 'script_revision':state.get('script_revision'),
                          'shot_plan_id':pipeline_state(state)['plan_id'],
                          'project_revision':project['revision']}
                proof = self.archive_result(sid, 'postproduction-audio-candidate', json.dumps(result,ensure_ascii=False))
                return {**result, 'evidence_file':proof['path'], 'evidence_sha256':proof['sha256']}
        if name.startswith('director_reference_'):
            from .engineering_reference import EngineeringReference
            reference = EngineeringReference(self.home)
            if name == 'director_reference_search':return reference.search(**args)
            if name == 'director_reference_read':return reference.read(**args)
        if name.startswith('director_code_review_'):
            from .code_review_packet import CodeReviewPackets
            packets = CodeReviewPackets(self.home)
            if name == 'director_code_review_list':return packets.listing()
            if name == 'director_code_review_read':return packets.read(**args)
        if name.startswith('director_memory_'):
            from .source_memory import SourceMemory
            memory=SourceMemory(self.home)
            action=name.removeprefix('director_memory_')
            if action=='status':return memory.status()
            if action=='search':return memory.search(**args)
            if action=='read':return memory.read(**args)
            if action=='lessons':return memory.lessons(**args)
            if action=='issues':return memory.issues(**args)
            if action=='feedback':return memory.feedback(sid,**args)
            if action=='candidates':return memory.candidates(sid,**args)
            raise ValueError('Unknown director source-memory capability')
        if name == "skills_list":
            return {"skills": self.listing(), "managed_root": str(self.skills)}
        if name == "skills_read":
            return SkillStore(self).read(sid, args["id"], args.get("file", "SKILL.md"),
                                        args.get("offset", 0), args.get("length", 2000))
        if name == "skill_manage":
            return self.manage(**args)
        if name == "project_state_read":
            return self.project_read(sid)
        if name == "project_state_write":
            return self.project_write(sid, **args)
        if name == "read_file":
            path = Path(args["path"]).resolve()
            approval_root = self.home / "director-skill-approvals"
            if path == approval_root or approval_root in path.parents:
                raise ValueError("Trusted approval registry is outside native file-read roots")
            if self.skills in path.parents:
                if args.get("message_index") is not None:
                    raise ValueError("Skill files do not support message_index")
                return SkillStore(self).read_path(sid, path, args.get("offset", 0), args.get("length", 2000))
            if path == self.project_path(sid).resolve():
                result = self.project_read(sid)
                if not result["exists"]:
                    raise ValueError("Current chat has no saved project state yet")
                self.atomic(path, json.dumps(result, ensure_ascii=False, indent=2))
            elif not any(r in path.parents for r in [self.skills, *self.shared, self.record_root(sid)]) or path.suffix.lower() not in {".md", ".json"}:
                raise ValueError("File is outside listed Skill roots/current chat state")
            page = self.page(path, args.get("offset", 0), args.get("length", 2000), args.get('message_index'))
            if any(root in path.parents for root in self.shared):
                page = {**page, "enabled": False, "reference_only": True}
            return page
        raise ValueError("Unknown director capability")

    def record_root(self, sid):
        return self.home / "director-tool-results" / hashlib.sha256(sid.encode()).hexdigest()[:16]

    def archive_result(self, sid, key, content):
        """Content addressed full receipts; compact views never replace evidence."""
        digest = hashlib.sha256(content.encode("utf8")).hexdigest()
        label = hashlib.sha256(key.encode()).hexdigest()[:8]
        # Short names also work below deep Windows workspace paths. The full
        # digest remains in the receipt for verification.
        path = self.record_root(sid) / f"{label}-{digest[:32]}.json"
        with self.lock:
            if not path.is_file():
                self.atomic(path, content)
        return {"path": str(path), "sha256": digest, "bytes": len(content.encode("utf8"))}

    def context(self, sid):
        state = self.project_read(sid)
        index = [{"id": s["id"], "enabled": s["enabled"], "description": s["description"][:90]} for s in self.listing()]
        # Active instructions are selected by actual reads, rather than injecting
        # every installed Skill into every decision. State remains session-bound.
        reads = SkillStore(self).active_reads(sid)
        return "\n导演可用 Skill 索引（需时 skills_read，当前用户指令优先）：" + json.dumps(index, ensure_ascii=False) + "\n本聊天已读取 Skill 版本：" + json.dumps(reads) + "\n项目状态入口：" + json.dumps({"revision": state["revision"], "path": state["path"], "exists": state["exists"]}, ensure_ascii=False) + self.history_context()

    def filter_skill_page(self, page):
        return SkillStore(self).filter_history_page(page)

    def status(self):
        from .reliability import VERSION
        from .audio_review import AUDIO_CONTRACT_VERSION
        from .source_memory import SourceMemory
        from .engineering_reference import EngineeringReference
        from .code_review_packet import CodeReviewPackets
        audio_installed=(self.home/'audio-runtime'/'lib'/'faster_whisper').is_dir() and (self.home/'audio-runtime'/'models').is_dir()
        return {"engineering_reference":EngineeringReference(self.home).status(), "code_review":CodeReviewPackets(self.home).listing(), "source_memory": SourceMemory(self.home).status(), "reliability_version": VERSION, "production_tools": ["review_media_evidence", "transcribe_media_audio", "create_review_draft"], "candidate_safety": {"version":"candidate-safety-v1","selection":"append_only_receipts_then_program_and_review_comparison","final_gate":"exact_full_media_file_review","subject_focus":"inactive_skeleton_pending_media_experiment"},
                "audio_review": "cpu_transcription_only" if audio_installed else "runtime_unavailable", "audio_contract_version": AUDIO_CONTRACT_VERSION, "tools": list(BY_NAME), "managed_skill_root": str(self.skills), "state_store": str(self.path),
                "project_state_scope": "current_chat_only", "shared_skill_roots": [str(r) for r in self.shared],
                "skill_activation": "host_approval_sha_version_scope_and_explicit_read", "skills": self.listing()}
