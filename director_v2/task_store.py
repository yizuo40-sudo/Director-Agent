"""Durable production ledger with atomic, auditable state changes."""

from __future__ import annotations

import json
import os
import re
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

import psutil

from .config import LEGACY_MODEL_IDS

TERMINAL = frozenset({"complete", "failed", "cancelled"})


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class TransitionError(ValueError):
    pass


def _process_identity() -> tuple[int, float]:
    process = psutil.Process(os.getpid())
    return process.pid, process.create_time()


def _owner_alive(pid: int | None, started: float | None) -> bool:
    if pid is None or started is None:
        return False
    try:
        return abs(psutil.Process(pid).create_time() - started) < 0.01
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        # AccessDenied cannot prove the owner died; preserve the task.
        return isinstance(pid, int) and psutil.pid_exists(pid)


class TaskStore:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._db() as db:
            db.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS asset_names (
                    asset_id TEXT PRIMARY KEY, session_id TEXT NOT NULL,
                    kind TEXT NOT NULL, ordinal INTEGER NOT NULL, name TEXT NOT NULL,
                    UNIQUE(session_id, kind, ordinal)
                );
                CREATE TABLE IF NOT EXISTS cast_contracts (
                    task_id TEXT PRIMARY KEY, roster TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS tasks (
                    task_id TEXT PRIMARY KEY, session_id TEXT NOT NULL,
                    kind TEXT NOT NULL, instruction TEXT NOT NULL,
                    phase TEXT NOT NULL, tool_name TEXT, tool_args TEXT,
                    job_id TEXT, job_ids TEXT, result TEXT, error TEXT,
                    owner_pid INTEGER, owner_started REAL,
                    idempotency_key TEXT UNIQUE,
                    created_at TEXT NOT NULL, updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS tasks_session ON tasks(session_id, created_at DESC);
                CREATE TABLE IF NOT EXISTS events (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL,
                    event_type TEXT NOT NULL, detail TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    FOREIGN KEY(task_id) REFERENCES tasks(task_id)
                );
                CREATE TABLE IF NOT EXISTS histories (
                    session_id TEXT PRIMARY KEY, messages TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS sessions (
                    session_id TEXT PRIMARY KEY, title TEXT NOT NULL,
                    archived INTEGER NOT NULL DEFAULT 0,
                    authorization_mode TEXT NOT NULL DEFAULT 'local_safe',
                    model_name TEXT,
                    created_at TEXT NOT NULL, updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS uploads (
                    file_key TEXT PRIMARY KEY, name TEXT NOT NULL,
                    media_kind TEXT NOT NULL, mime_type TEXT NOT NULL,
                    size INTEGER NOT NULL, path TEXT NOT NULL, asset_id TEXT,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS task_sources (
                    task_id TEXT PRIMARY KEY, asset_ids TEXT NOT NULL,
                    FOREIGN KEY(task_id) REFERENCES tasks(task_id)
                );
                CREATE TABLE IF NOT EXISTS session_cast (
                    session_id TEXT PRIMARY KEY, asset_ids TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS chat_runs (
                    run_id TEXT PRIMARY KEY, session_id TEXT NOT NULL,
                    message TEXT NOT NULL, status TEXT NOT NULL,
                    created_at TEXT NOT NULL, updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS chat_runs_session ON chat_runs(session_id, created_at DESC);
                CREATE TABLE IF NOT EXISTS chat_run_steps (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT NOT NULL,
                    text TEXT NOT NULL, created_at TEXT NOT NULL,
                    FOREIGN KEY(run_id) REFERENCES chat_runs(run_id)
                );
                CREATE TABLE IF NOT EXISTS research_sources (
                    url TEXT PRIMARY KEY, title TEXT NOT NULL, excerpt TEXT NOT NULL,
                    query TEXT NOT NULL, extracted INTEGER NOT NULL DEFAULT 0,
                    fetched_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS research_sources_fetched ON research_sources(fetched_at DESC);
            """)
            columns = {row[1] for row in db.execute("PRAGMA table_info(tasks)")}
            for name, type_name in (("owner_pid", "INTEGER"), ("owner_started", "REAL"), ("job_ids", "TEXT")):
                if name not in columns:
                    db.execute(f"ALTER TABLE tasks ADD COLUMN {name} {type_name}")
            session_columns = {row[1] for row in db.execute("PRAGMA table_info(sessions)")}
            if "authorization_mode" not in session_columns:
                db.execute("ALTER TABLE sessions ADD COLUMN authorization_mode TEXT NOT NULL DEFAULT 'local_safe'")
            if "model_name" not in session_columns:
                db.execute("ALTER TABLE sessions ADD COLUMN model_name TEXT")
            for old_name, default_name in LEGACY_MODEL_IDS.items():
                db.execute("UPDATE sessions SET model_name=? WHERE model_name=?", (default_name, old_name))
            # Retire the old user-input and manual-reconciliation states while
            # preserving their task IDs, media, arguments and diagnostic events.
            db.execute("UPDATE tasks SET phase='failed' WHERE phase='needs_input'")
            db.execute("UPDATE tasks SET phase='recovering' WHERE phase='reconcile'")
            # A process that died during an external call cannot know its outcome.
            # Do not disturb a different live process that is still submitting.
            rows = db.execute("SELECT task_id,owner_pid,owner_started FROM tasks WHERE phase='submitting'").fetchall()
            for row in rows:
                if _owner_alive(row["owner_pid"], row["owner_started"]):
                    continue
                db.execute("UPDATE tasks SET phase='recovering', updated_at=? WHERE task_id=?", (_now(), row[0]))
                self._event(db, row[0], "recovering", {"reason": "restart during submission"})
            legacy_sessions = db.execute("""SELECT t.session_id, MIN(t.instruction) AS title
                                            FROM tasks t LEFT JOIN sessions s ON s.session_id=t.session_id
                                            WHERE s.session_id IS NULL GROUP BY t.session_id""").fetchall()
            for row in legacy_sessions:
                self._ensure_session(db, row["session_id"], row["title"])

    @contextmanager
    def _db(self) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self.path, timeout=30)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA busy_timeout=30000")
        db.execute("PRAGMA foreign_keys=ON")
        try:
            with db:
                yield db
        finally:
            db.close()

    def _event(self, db: sqlite3.Connection, task_id: str, name: str, detail: dict[str, Any]) -> None:
        # Keep the wait contract queryable from every single event. Non-waiting
        # events use nulls; waiting transitions fill these from workflow_wait.
        detail = {"waiting_for": None, "missing_what": None, "owner": None, **detail}
        db.execute("INSERT INTO events(task_id,event_type,detail,created_at) VALUES(?,?,?,?)",
                   (task_id, name, json.dumps(detail, ensure_ascii=False), _now()))

    @staticmethod
    def _ensure_session(db: sqlite3.Connection, session_id: str, first_text: str = "") -> None:
        title = first_text.strip().replace("\n", " ")[:60] or "新任务"
        ts = _now()
        db.execute("INSERT OR IGNORE INTO sessions(session_id,title,created_at,updated_at) VALUES(?,?,?,?)",
                   (session_id, title, ts, ts))
        if first_text.strip():
            db.execute("UPDATE sessions SET title=? WHERE session_id=? AND title='新任务'", (title, session_id))
        db.execute("UPDATE sessions SET updated_at=? WHERE session_id=?", (ts, session_id))

    def create_session(self, title: str = "新任务") -> dict[str, Any]:
        session_id = str(uuid.uuid4())
        with self._db() as db:
            self._ensure_session(db, session_id, title)
            return dict(db.execute("SELECT * FROM sessions WHERE session_id=?", (session_id,)).fetchone())

    def list_sessions(self, include_archived: bool = False) -> list[dict[str, Any]]:
        with self._db() as db:
            clause = "" if include_archived else "WHERE archived=0"
            rows = db.execute(f"SELECT * FROM sessions {clause} ORDER BY updated_at DESC").fetchall()
            return [dict(row) for row in rows if not self._internal_session(row["session_id"])]

    @staticmethod
    def _internal_session(session_id: str) -> bool:
        return (any(tag in session_id for tag in (":plan:", ":repair:")) or
                session_id.endswith(":project-plan") or
                session_id.startswith(("codex-web-research-check-", "codex-fast-chat-check-")))

    def rename_session(self, session_id: str, title: str) -> dict[str, Any]:
        clean = title.strip()[:100]
        if not clean:
            raise ValueError("session title must not be empty")
        with self._db() as db:
            result = db.execute("UPDATE sessions SET title=?, updated_at=? WHERE session_id=?",
                                (clean, _now(), session_id))
            if result.rowcount != 1:
                raise KeyError(session_id)
            return dict(db.execute("SELECT * FROM sessions WHERE session_id=?", (session_id,)).fetchone())

    def authorization_mode(self, session_id: str) -> str:
        with self._db() as db:
            row = db.execute("SELECT authorization_mode FROM sessions WHERE session_id=?", (session_id,)).fetchone()
            return row[0] if row else "local_safe"

    def bound_cast(self, session_id: str) -> list[str]:
        with self._db() as db:
            row = db.execute("SELECT asset_ids FROM session_cast WHERE session_id=?", (session_id,)).fetchone()
            return json.loads(row[0]) if row else []

    def bind_cast(self, session_id: str, asset_ids: list[str]) -> list[str]:
        if not asset_ids:
            return self.bound_cast(session_id)
        with self._db() as db:
            db.execute("INSERT OR IGNORE INTO session_cast(session_id,asset_ids) VALUES(?,?)",
                       (session_id, json.dumps(list(dict.fromkeys(asset_ids)))))
            return json.loads(db.execute("SELECT asset_ids FROM session_cast WHERE session_id=?", (session_id,)).fetchone()[0])

    def clear_foreign_cast(self, session_id: str, expected_asset_ids: list[str]) -> None:
        """Remove only the exact erroneous binding whose provenance was checked."""
        with self._db() as db:
            db.execute("DELETE FROM session_cast WHERE session_id=? AND asset_ids=?",
                       (session_id, json.dumps(list(dict.fromkeys(expected_asset_ids)))))

    def set_authorization_mode(self, session_id: str, mode: str) -> dict[str, Any]:
        if mode not in {"local_safe", "full_authorized"}:
            raise ValueError("invalid authorization mode")
        with self._db() as db:
            updated = db.execute("UPDATE sessions SET authorization_mode=?,updated_at=? WHERE session_id=?",
                                 (mode, _now(), session_id))
            if updated.rowcount != 1:
                raise KeyError(session_id)
            return dict(db.execute("SELECT * FROM sessions WHERE session_id=?", (session_id,)).fetchone())

    def session_model(self, session_id: str) -> str | None:
        with self._db() as db:
            row = db.execute("SELECT model_name FROM sessions WHERE session_id=?", (session_id,)).fetchone()
            return row[0] if row else None

    def set_session_model(self, session_id: str, model_name: str) -> dict[str, Any]:
        with self._db() as db:
            updated = db.execute("UPDATE sessions SET model_name=?,updated_at=? WHERE session_id=?",
                                 (model_name, _now(), session_id))
            if updated.rowcount != 1:
                raise KeyError(session_id)
            return dict(db.execute("SELECT * FROM sessions WHERE session_id=?", (session_id,)).fetchone())

    def archive_session(self, session_id: str) -> dict[str, Any]:
        with self._db() as db:
            result = db.execute("UPDATE sessions SET archived=1, updated_at=? WHERE session_id=?",
                                (_now(), session_id))
            if result.rowcount != 1:
                raise KeyError(session_id)
            return dict(db.execute("SELECT * FROM sessions WHERE session_id=?", (session_id,)).fetchone())

    def unarchive_session(self, session_id: str) -> dict[str, Any]:
        with self._db() as db:
            result = db.execute("UPDATE sessions SET archived=0, updated_at=? WHERE session_id=?",
                                (_now(), session_id))
            if result.rowcount != 1:
                raise KeyError(session_id)
            return dict(db.execute("SELECT * FROM sessions WHERE session_id=?", (session_id,)).fetchone())

    def save_upload(self, file_key: str, name: str, media_kind: str, mime_type: str,
                    size: int, path: str) -> dict[str, Any]:
        with self._db() as db:
            db.execute("""INSERT INTO uploads(file_key,name,media_kind,mime_type,size,path,created_at)
                          VALUES(?,?,?,?,?,?,?)""", (file_key, name, media_kind, mime_type, size, path, _now()))
        return self.get_upload(file_key)

    def get_upload(self, file_key: str) -> dict[str, Any] | None:
        with self._db() as db:
            row = db.execute("SELECT * FROM uploads WHERE file_key=?", (file_key,)).fetchone()
            return dict(row) if row else None

    def set_upload_asset(self, file_key: str, asset_id: str) -> None:
        with self._db() as db:
            result = db.execute("UPDATE uploads SET asset_id=? WHERE file_key=?", (asset_id, file_key))
            if result.rowcount != 1:
                raise KeyError(file_key)

    def set_task_sources(self, task_id: str, asset_ids: list[str]) -> None:
        with self._db() as db:
            db.execute("""INSERT INTO task_sources(task_id,asset_ids) VALUES(?,?)
                          ON CONFLICT(task_id) DO UPDATE SET asset_ids=excluded.asset_ids""",
                       (task_id, json.dumps(asset_ids)))

    def reserve_asset_name(self, task_id: str, asset_id: str, kind: str, role_name: str = "") -> str:
        """Persist names before external promotion; retries reuse the same reservation."""
        if kind not in {"角色图", "场景图"} or not asset_id:
            raise ValueError("Invalid reference asset kind or ID")
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            previous = db.execute("SELECT name FROM asset_names WHERE asset_id=?", (asset_id,)).fetchone()
            if previous:
                return previous[0]
            task = db.execute("SELECT session_id,created_at FROM tasks WHERE task_id=?", (task_id,)).fetchone()
            if task is None:
                raise KeyError(task_id)
            session = db.execute("SELECT created_at FROM sessions WHERE session_id=?", (task[0],)).fetchone()
            local = timezone(timedelta(hours=8))
            date = datetime.fromisoformat(task[1]).astimezone(local).strftime("%Y%m%d")
            chat_time = datetime.fromisoformat(session[0]).astimezone(local).strftime("%H%M%S")
            ordinal = db.execute("SELECT COALESCE(MAX(ordinal),0)+1 FROM asset_names WHERE session_id=? AND kind=?",
                                 (task[0], kind)).fetchone()[0]
            suffix = re.sub(r'[\\/:*?"<>|\r\n]', "", role_name).strip()[:40]
            name = f"{kind}_{date}_{chat_time}_{ordinal:03d}" + (f"_{suffix}" if suffix else "")
            db.execute("INSERT INTO asset_names VALUES (?,?,?,?,?)", (asset_id, task[0], kind, ordinal, name))
            return name

    def bind_cast_contract(self, task_id: str, roster: list[dict]) -> list[dict]:
        with self._db() as db:
            db.execute("INSERT INTO cast_contracts VALUES (?, ?) ON CONFLICT(task_id) DO UPDATE SET roster=excluded.roster WHERE cast_contracts.roster='[]'",
                       (task_id, json.dumps(roster, ensure_ascii=False)))
        return self.cast_contract(task_id) or []

    def cast_contract(self, task_id: str) -> list[dict] | None:
        with self._db() as db:
            row = db.execute("SELECT roster FROM cast_contracts WHERE task_id=?", (task_id,)).fetchone()
        if not row:
            return None
        from .cast_request import role_record
        return [{**role_record(r['name'], r.get('brief', ''), r.get('alias', '')), **r}
                for r in json.loads(row[0])]

    def task_sources(self, task_id: str) -> list[str]:
        with self._db() as db:
            row = db.execute("SELECT asset_ids FROM task_sources WHERE task_id=?", (task_id,)).fetchone()
            return json.loads(row[0]) if row else []

    def create(self, session_id: str, kind: str, instruction: str, idempotency_key: str | None = None) -> dict[str, Any]:
        if not session_id.strip() or not instruction.strip():
            raise ValueError("session_id and instruction are required")
        with self._db() as db:
            self._ensure_session(db, session_id, instruction)
            if idempotency_key:
                existing = db.execute("SELECT * FROM tasks WHERE idempotency_key=?", (idempotency_key,)).fetchone()
                if existing:
                    task = self._decode(existing)
                    if (task["session_id"], task["kind"], task["instruction"]) != (session_id, kind, instruction):
                        raise ValueError("idempotency key reused for a different request")
                    return task
            task_id, ts = str(uuid.uuid4()), _now()
            try:
                db.execute("INSERT INTO tasks(task_id,session_id,kind,instruction,phase,idempotency_key,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?)",
                           (task_id, session_id, kind, instruction, "created", idempotency_key, ts, ts))
            except sqlite3.IntegrityError:
                if not idempotency_key:
                    raise
                existing = db.execute("SELECT * FROM tasks WHERE idempotency_key=?", (idempotency_key,)).fetchone()
                if existing is None:
                    raise
                task = self._decode(existing)
                if (task["session_id"], task["kind"], task["instruction"]) != (session_id, kind, instruction):
                    raise ValueError("idempotency key reused for a different request")
                return task
            self._event(db, task_id, "created", {"kind": kind})
            return self._decode(db.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone())

    @staticmethod
    def _decode(row: sqlite3.Row) -> dict[str, Any]:
        item = dict(row)
        for key in ("tool_args", "job_ids", "result"):
            item[key] = json.loads(item[key]) if item[key] else None
        return item

    def get(self, task_id: str) -> dict[str, Any] | None:
        with self._db() as db:
            row = db.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
            return self._decode(row) if row else None

    def latest(self, session_id: str) -> dict[str, Any] | None:
        with self._db() as db:
            row = db.execute("SELECT * FROM tasks WHERE session_id=? ORDER BY created_at DESC LIMIT 1", (session_id,)).fetchone()
            return self._decode(row) if row else None

    def find_recent(self, session_id: str, kind: str, instruction: str, hours: int = 24) -> dict[str, Any] | None:
        cutoff = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
        with self._db() as db:
            row = db.execute("""SELECT * FROM tasks WHERE session_id=? AND kind=? AND instruction=?
                                AND created_at>=? ORDER BY created_at DESC LIMIT 1""",
                             (session_id, kind, instruction, cutoff)).fetchone()
            return self._decode(row) if row else None

    def find_latest_exact(self, session_id: str, kind: str, instruction: str) -> dict[str, Any] | None:
        with self._db() as db:
            row = db.execute("""SELECT * FROM tasks WHERE session_id=? AND kind=? AND instruction=?
                                ORDER BY created_at DESC LIMIT 1""",
                             (session_id, kind, instruction)).fetchone()
            return self._decode(row) if row else None

    def list(self, session_id: str | None = None) -> list[dict[str, Any]]:
        with self._db() as db:
            if session_id:
                rows = db.execute("SELECT * FROM tasks WHERE session_id=? ORDER BY created_at DESC", (session_id,)).fetchall()
            else:
                rows = db.execute("SELECT * FROM tasks ORDER BY created_at DESC").fetchall()
            return [self._decode(row) for row in rows]

    def events(self, task_id: str) -> list[dict[str, Any]]:
        with self._db() as db:
            rows = db.execute("SELECT * FROM events WHERE task_id=? ORDER BY seq", (task_id,)).fetchall()
            return [{**dict(row), "detail": json.loads(row["detail"])} for row in rows]

    def start_run(self, run_id: str, session_id: str, message: str) -> None:
        with self._db() as db:
            self._ensure_session(db, session_id, message)
            now = _now()
            db.execute("INSERT OR IGNORE INTO chat_runs(run_id,session_id,message,status,created_at,updated_at) VALUES(?,?,?,?,?,?)",
                       (run_id, session_id, message[:1000], "running", now, now))
            row = db.execute("SELECT session_id FROM chat_runs WHERE run_id=?", (run_id,)).fetchone()
            if row[0] != session_id:
                raise ValueError("run_id belongs to another session")

    def run_step(self, run_id: str, text: str) -> None:
        with self._db() as db:
            db.execute("INSERT INTO chat_run_steps(run_id,text,created_at) VALUES(?,?,?)",
                       (run_id, text[:300], _now()))
            db.execute("UPDATE chat_runs SET updated_at=? WHERE run_id=?", (_now(), run_id))

    def finish_run(self, run_id: str, status: str) -> None:
        if status not in {"complete", "failed"}:
            raise ValueError("invalid run status")
        with self._db() as db:
            db.execute("UPDATE chat_runs SET status=?,updated_at=? WHERE run_id=?", (status, _now(), run_id))

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        with self._db() as db:
            row = db.execute("SELECT * FROM chat_runs WHERE run_id=?", (run_id,)).fetchone()
            if row is None:
                return None
            steps = db.execute("SELECT text,created_at FROM chat_run_steps WHERE run_id=? ORDER BY seq", (run_id,)).fetchall()
            return {**dict(row), "steps": [dict(step) for step in steps]}

    def list_runs(self, session_id: str, limit: int = 50) -> list[dict[str, Any]]:
        with self._db() as db:
            rows = db.execute("SELECT run_id FROM chat_runs WHERE session_id=? ORDER BY created_at DESC LIMIT ?",
                              (session_id, max(1, min(limit, 100)))).fetchall()
        return [run for row in reversed(rows) if (run := self.get_run(row[0])) is not None]

    def history(self, session_id: str) -> list[dict[str, Any]]:
        with self._db() as db:
            row = db.execute("SELECT messages FROM histories WHERE session_id=?", (session_id,)).fetchone()
            return json.loads(row[0]) if row else []

    def append_history(self, session_id: str, message: dict[str, Any]) -> None:
        """Do not lose incoming user turns when a worker appends a receipt."""
        with self._db() as db:
            db.execute('BEGIN IMMEDIATE')
            row=db.execute('SELECT messages FROM histories WHERE session_id=?',(session_id,)).fetchone()
            messages=json.loads(row[0]) if row else []
            messages.append(message)
            first_user=next((m.get('content','') for m in messages if m.get('role')=='user'),'')
            self._ensure_session(db,session_id,first_user if isinstance(first_user,str) else '')
            db.execute('INSERT INTO histories(session_id,messages,updated_at) VALUES(?,?,?) ON CONFLICT(session_id) DO UPDATE SET messages=excluded.messages,updated_at=excluded.updated_at',
                       (session_id,json.dumps(messages,ensure_ascii=False,default=str),_now()))

    def save_history(self, session_id: str, messages: list[dict[str, Any]]) -> None:
        with self._db() as db:
            first_user = next((item.get("content", "") for item in messages if item.get("role") == "user"), "")
            self._ensure_session(db, session_id, first_user if isinstance(first_user, str) else "")
            db.execute("""INSERT INTO histories(session_id,messages,updated_at) VALUES(?,?,?)
                          ON CONFLICT(session_id) DO UPDATE SET messages=excluded.messages,
                          updated_at=excluded.updated_at""",
                       (session_id, json.dumps(messages, ensure_ascii=False, default=str), _now()))

    def save_research_sources(self, query: str, sources: list[dict[str, Any]]) -> int:
        """Keep attributed web evidence separately from conversational memory."""
        saved = 0
        with self._db() as db:
            for item in sources:
                url = str(item.get("url") or "")
                if not url.startswith("https://"):
                    continue
                db.execute("""INSERT INTO research_sources(url,title,excerpt,query,extracted,fetched_at)
                              VALUES(?,?,?,?,?,?) ON CONFLICT(url) DO UPDATE SET
                              title=excluded.title,excerpt=excluded.excerpt,query=excluded.query,
                              extracted=excluded.extracted,fetched_at=excluded.fetched_at""",
                           (url[:500], str(item.get("title") or "")[:160],
                            str(item.get("description") or "")[:1200], query[:300],
                            int(bool(item.get("extracted"))), _now()))
                saved += 1
        return saved

    def list_research_sources(self, limit: int = 40) -> list[dict[str, Any]]:
        with self._db() as db:
            rows = db.execute("SELECT * FROM research_sources ORDER BY fetched_at DESC LIMIT ?",
                              (max(1, min(limit, 500)),)).fetchall()
            return [dict(row) for row in rows]

    def research_source_count(self) -> int:
        with self._db() as db:
            return int(db.execute("SELECT COUNT(*) FROM research_sources").fetchone()[0])

    def find_research_sources(self, message: str, limit: int = 6) -> list[dict[str, Any]]:
        terms: set[str] = set()
        for run in re.findall(r"[\u4e00-\u9fff]{2,}|[A-Za-z]{3,}", message.lower()):
            if re.fullmatch(r"[a-z]+", run):
                terms.add(run)
            else:
                terms.update(run[index:index + 2] for index in range(len(run) - 1))
        terms.difference_update({"你现", "现在", "可以", "帮我", "看看", "一下", "是否", "什么", "怎么", "我们", "这个", "那个"})
        if not terms:
            return []
        scored = []
        for item in self.list_research_sources(500):
            heading = (item["title"] + " " + item["query"]).lower()
            excerpt = item["excerpt"].lower()
            score = sum(3 if term in heading else 1 if term in excerpt else 0 for term in terms)
            if score >= 2:
                scored.append((score, item))
        scored.sort(key=lambda pair: pair[0], reverse=True)
        return [item for _, item in scored[:max(1, min(limit, 20))]]

    def transition(self, task_id: str, expected: str | set[str], phase: str, **fields: Any) -> dict[str, Any]:
        expected_set = {expected} if isinstance(expected, str) else set(expected)
        allowed = {"tool_name", "tool_args", "job_id", "job_ids", "result", "error"}
        if not fields.keys() <= allowed:
            raise ValueError("invalid task fields")
        if phase == "submitting":
            fields["owner_pid"], fields["owner_started"] = _process_identity()
        with self._db() as db:
            row = db.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
            if row is None:
                raise KeyError(task_id)
            if row["phase"] not in expected_set:
                raise TransitionError(f"{task_id}: expected {expected_set}, found {row['phase']}")
            for key in ("tool_args", "job_ids", "result"):
                if key in fields:
                    fields[key] = json.dumps(fields[key], ensure_ascii=False)
            assignments = ", ".join(["phase=?", "updated_at=?"] + [f"{name}=?" for name in fields])
            values = [phase, _now(), *fields.values(), task_id, row["phase"]]
            result = db.execute(f"UPDATE tasks SET {assignments} WHERE task_id=? AND phase=?", values)
            if result.rowcount != 1:
                raise TransitionError("concurrent task transition")
            detail = {"from": row["phase"], **{k: v for k, v in fields.items() if k not in {"tool_args", "result"}}}
            result_value = fields.get("result")
            if result_value is None and row["result"]:
                result_value = json.loads(row["result"])
            elif isinstance(result_value, str):
                result_value = json.loads(result_value)
            wait = (result_value or {}).get("workflow_wait") or {}
            if phase in {"awaiting_director_decision","awaiting_system_evidence","degraded_recovery"}:
                if not wait.get("waiting_for") or not wait.get("missing_what") or not wait.get("owner") or not wait.get("timeout_at"):
                    raise ValueError("waiting phases require waiting_for, missing_what, owner, and timeout_at")
            if phase in {"awaiting_director_decision", "awaiting_system_evidence", "degraded_recovery"}:
                detail.update({key: wait.get(key) for key in ("waiting_for", "missing_what", "owner", "timeout_at")})
            self._event(db, task_id, phase, detail)
            return self._decode(db.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone())
