"""Run-local adaptation after definitive refusals; never an approval authority.

The existing content-addressed receipt archive stores an append-only state chain.
No new DB writes, external calls, inferred media binding or autonomous retry here.
"""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import wraps
import hashlib
import json
import ntpath
import os
from pathlib import Path
import uuid
from weakref import WeakValueDictionary

from jsonschema import ValidationError
from .evidence_contract import BINDING_FIELDS, VERSION as CONTRACT_VERSION, assess
from .skill_governance import ApprovalError
from .workbench import WorkbenchError

VERSION = "director-rejection-guard-v1"
STATE_VERSION = "director-rejection-state-v1"
LIMIT = 3
CURRENT_RUN = ContextVar("director_rejection_run", default=None)


class GuardStorageError(RuntimeError):
    pass


def storage_io(function, *args, **kwargs):
    try:
        return function(*args, **kwargs)
    except OSError as exc:
        raise GuardStorageError(f"{type(exc).__name__}: {exc}") from exc


def encoded(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _extended_windows_path(path):
    """Pure spelling conversion; do not resolve/stat an unprefixed long path."""
    text = os.fspath(path)
    if text.startswith("\\\\?\\"):
        return text
    text = ntpath.abspath(text)
    if text.startswith("\\\\"):
        return "\\\\?\\UNC\\" + text[2:]
    return "\\\\?\\" + text


def _io_path(path):
    return Path(_extended_windows_path(path)) if os.name == "nt" else Path(path)


class _GuardArchivePaths:
    """Adapt only guard IO paths, retaining the native archive/atomic writer.

    No mutation of the shared capabilities object or other tools' path policy.
    """
    def __init__(self, capabilities):
        self.cap = capabilities

    def record_root(self, sid):
        return _io_path(self.cap.record_root(sid))

    def __getattr__(self, name):
        return getattr(self.cap, name)


def call_key(call):
    name = call["function"]["name"]
    raw = call["function"].get("arguments") or "{}"
    invalid_syntax = False
    try:
        args = json.loads(raw)
        normalized = encoded(args)
    except (ValueError, TypeError, UnicodeError):
        # Invalid JSON remains a distinct input. The original dispatch validator
        # still rejects it; do not rewrite it into a valid tool invocation.
        args = {"invalid_arguments": raw}
        normalized = encoded(["invalid-json", raw])
        try:
            json.loads(raw)
        except json.JSONDecodeError:
            invalid_syntax = True
        except (ValueError, TypeError):
            pass
    return name, digest(normalized), args, invalid_syntax


def definitive_rejection(payload, exception=None):
    if isinstance(exception, (TimeoutError, ConnectionError)):
        return False
    if isinstance(exception, (ApprovalError, ValidationError)):
        return True
    if type(exception) is ValueError and str(exception).startswith("Skill revision conflict;"):
        return True  # Existing SkillStore CAS rejection, before any write.
    if isinstance(exception, WorkbenchError):
        # MCP isError alone does not prove refusal before execution. Count only
        # the same explicit accepted=False contract, never transport wrappers.
        if exception.__cause__ is not None:
            return False
        try:
            payload = json.loads(str(exception))
        except (ValueError, TypeError):
            return False
    if not isinstance(payload, dict) or payload.get("accepted") is not False or not payload.get("error"):
        return False
    if any(payload.get(k) is True for k in ("deferred", "unknown", "timed_out", "timeout")):
        return False
    if any(str(payload.get(k, "")).casefold() in {
            "unknown", "timeout", "timed_out", "deferred", "pending", "waiting", "submitted"}
           for k in ("status", "receipt_type", "submission_status")):
        return False
    error = str(payload["error"]).casefold()
    return not any(word in error for word in ("timeout", "timed out", "unknown", "uncertain", "回执未知", "不确定"))


@dataclass
class RunScope:
    run_id: str
    session_id: str
    binding: dict
    sources: dict
    guards: dict = field(default_factory=dict)


@contextmanager
def run_scope(run_id, session_id, *, message=None, binding=None, sources=None):
    """Host-only Python context; no new HTTP fields or tool parameters.

    The live API observes message UTF-8 bytes, not the original uploaded prompt
    file's bytes. Preserve that distinction; unavailable media fields stay unknown.
    """
    fields = {key: "unknown" for key in BINDING_FIELDS}
    provenance = {key: "unavailable in this host context" for key in BINDING_FIELDS}
    if isinstance(message, str):
        fields["source_sha"] = digest(message)
        provenance["source_sha"] = "host-observed request.message UTF-8 SHA256; not original file or media SHA"
    if binding is not None:
        fields.update({key: binding[key] for key in BINDING_FIELDS if key in binding})
    if sources is not None:
        provenance.update({key: sources[key] for key in BINDING_FIELDS if key in sources})
    scope = RunScope(str(run_id), session_id, fields, provenance)
    token = CURRENT_RUN.set(scope)
    try:
        yield scope
    finally:
        CURRENT_RUN.reset(token)


def chat_run(function):
    """Reuse the API run across nested chat entry points; separate direct calls."""
    @wraps(function)
    async def wrapped(self, sid, *args, **kwargs):
        current = CURRENT_RUN.get()
        if current is not None and current.session_id == sid:
            return await function(self, sid, *args, **kwargs)
        message = args[0] if args and isinstance(args[0], str) else kwargs.get("message")
        with run_scope(uuid.uuid4().hex, sid, message=message) as scope:
            try:
                return await function(self, sid, *args, **kwargs)
            finally:
                getattr(self, "_rejection_guards", {}).pop((sid, scope.run_id), None)
    return wrapped


class RejectionGuard:
    def __init__(self, capabilities, scope):
        self.cap = capabilities
        self.scope = scope
        self.lock = asyncio.Lock()
        self.state = {"streaks": {}, "frozen": {}, "uncertain": {}}
        self.sequence = 0
        self.previous = None
        self.unavailable = None

    @property
    def archive_key(self):
        return "rejection-guard-state:" + self.scope.run_id

    def _archive(self, sid, key, content):
        archive = self.cap.archive_result
        if os.name == "nt":
            from .capabilities import DirectorCapabilities
            if getattr(archive, "__func__", None) is DirectorCapabilities.archive_result:
                result = archive.__func__(_GuardArchivePaths(self.cap), sid, key, content)
                # Keep the public receipt path identical to v1's logical path.
                # The extended spelling is private to guard filesystem calls.
                return {**result, "path": str(self.cap.record_root(sid) / Path(result["path"]).name)}
        return archive(sid, key, content)

    def _restore(self):
        self.state = {"streaks": {}, "frozen": {}, "uncertain": {}}
        self.sequence, self.previous = 0, None
        label = digest(self.archive_key)[:8]
        rows = []
        try:
            for path in _io_path(self.cap.record_root(self.scope.session_id)).glob(label + "-*.json"):
                raw = path.read_text(encoding="utf-8")
                checksum = digest(raw)
                if path.name != label + "-" + checksum[:32] + ".json":
                    raise ValueError("state archive hash mismatch")
                row = json.loads(raw)
                if (row.get("protocol") != STATE_VERSION or row.get("run_id") != self.scope.run_id
                        or row.get("session_id") != self.scope.session_id):
                    raise ValueError("state archive association mismatch")
                rows.append((row["sequence"], checksum, row))
            for seq, checksum, row in sorted(rows, key=lambda item: item[0]):
                if type(seq) is not int or seq != self.sequence + 1 or row["previous_sha256"] != self.previous:
                    raise ValueError("state archive chain conflict")
                state = row["state"]
                if not isinstance(state, dict) or set(state) != {"streaks", "frozen", "uncertain"}:
                    raise ValueError("invalid state fields")
                if any(not isinstance(state[k], dict) for k in ("streaks", "frozen", "uncertain")):
                    raise ValueError("invalid state tables")
                if not self.state["frozen"].keys() <= state["frozen"].keys():
                    raise ValueError("frozen calls cannot be removed")
                for key, value in self.state["frozen"].items():
                    if state["frozen"][key] != value:
                        raise ValueError("frozen evidence cannot be changed")
                for streak in state["streaks"].values():
                    if (set(streak) != {"key", "attempts"} or not isinstance(streak["attempts"], list)
                            or not 1 <= len(streak["attempts"]) <= LIMIT):
                        raise ValueError("invalid streak")
                for frozen in state["frozen"].values():
                    if frozen["report"]["attempts"] != LIMIT or frozen["report"]["run_id"] != self.scope.run_id:
                        raise ValueError("invalid frozen report")
                for pending in state["uncertain"].values():
                    if set(pending) != {"tool_call_id", "tool_name", "arguments_sha256"}:
                        raise ValueError("invalid pending dispatch")
                self.state, self.sequence, self.previous = state, seq, checksum
        except Exception as exc:
            self.unavailable = f"{type(exc).__name__}: {exc}"

    @contextmanager
    def _process_lock(self):
        """Nonblocking OS lock for concurrent requests/processes sharing one run.

        Keep the lock file's inode; unlinking it would allow competing locks.
        Contention is a deferred outcome, never a refusal or automatic retry.
        """
        path = _io_path(self.cap.record_root(self.scope.session_id)) / ("guard-lock-" + digest(self.scope.run_id)[:24] + ".lock")
        storage_io(path.parent.mkdir, parents=True, exist_ok=True)
        descriptor = storage_io(os.open, path, os.O_CREAT | os.O_RDWR, 0o600)
        locked = False
        try:
            if os.name == "nt":
                import msvcrt
                try:
                    msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)
                    locked = True
                except OSError as exc:
                    if exc.errno not in (11, 13, 36):
                        raise GuardStorageError(f"{type(exc).__name__}: {exc}") from exc
            else:
                import fcntl
                try:
                    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    locked = True
                except BlockingIOError:
                    pass
                except OSError as exc:
                    raise GuardStorageError(f"{type(exc).__name__}: {exc}") from exc
            yield locked
        finally:
            try:
                if locked:
                    if os.name == "nt":
                        storage_io(msvcrt.locking, descriptor, msvcrt.LK_UNLCK, 1)
                    else:
                        storage_io(fcntl.flock, descriptor, fcntl.LOCK_UN)
            finally:
                storage_io(os.close, descriptor)

    def _save(self):
        raw = encoded({"protocol": STATE_VERSION, "run_id": self.scope.run_id,
                       "session_id": self.scope.session_id, "sequence": self.sequence + 1,
                       "previous_sha256": self.previous, "state": self.state})
        self._archive(self.scope.session_id, self.archive_key, raw)
        self.sequence += 1
        self.previous = digest(raw)

    def _report(self, call, name, key, args, attempts):
        context = self.scope.binding
        binding = {field: context.get(field, "unknown") for field in BINDING_FIELDS}
        # R12 supplied a version object. M00 requires a string: preserve the full
        # object as canonical JSON text, with its original context/provenance too.
        if isinstance(binding["tool_version"], dict):
            binding["tool_version"] = encoded(binding["tool_version"])
        last = attempts[-1]
        scope = {"method": "consecutive_definitive_refusals", "unit": "calls", "sample_count": LIMIT,
                 "sample_range": {"start": 0, "end": LIMIT, "unit": "calls", "end_exclusive": True}}
        record = {"protocol": CONTRACT_VERSION, "binding": binding, "quality": "unknown", "scope": scope,
                  "receipt": {"kind": "tool_call", "sha256": last["receipt_sha256"],
                              "request_id": last["tool_call_id"],
                              "response_id": "host-refusal-" + last["receipt_sha256"], "tool_name": name},
                  "values": {"rejected_call": {"tool_name": name, "arguments": args,
                                               "arguments_sha256": key}, "attempts": attempts}}
        check = assess(record, binding, scope, last["raw_receipt"])
        return {"protocol": VERSION, "run_id": self.scope.run_id, "session_id": self.scope.session_id,
                "rejected_call": {"tool_name": name, "arguments": args, "arguments_sha256": key},
                "rejection_reason": last["reason"], "attempts": LIMIT,
                "gap_description": "The same call was definitively refused three consecutive times for this tool; its unmet prerequisite remains unresolved.",
                "next_action": "Agent must plan another lawful path using this report; no approval bypass and no automatic resubmission.",
                "binding_context": context, "binding_sources": self.scope.sources,
                "record": record, "contract_check": check, "quality": "unknown",
                "scope": "diagnostic refusal evidence only; not media approval",
                "receipt_association": "host-generated refusal response ID; not a remote service execution receipt"}

    @staticmethod
    def _frozen_payload(frozen):
        return {"error": "call_frozen_after_three_definitive_rejections", "accepted": False,
                "executed": False, "frozen": True, "gap_report": frozen["report"],
                "run_evidence": frozen["evidence"]}

    async def execute(self, call, invoke, scope=None):
        # Serialize the check/dispatch/outcome transition, including batches of
        # concurrent same-key calls; a fourth cannot slip past the third result.
        async with self.lock:
            if scope is not None:
                self.scope = scope
            try:
                with self._process_lock() as acquired:
                    if not acquired:
                        return {"accepted": False, "executed": False, "deferred": True,
                                "error": "rejection_guard_run_busy", "run_id": self.scope.run_id}
                    self._restore()
                    return await self._execute_locked(call, invoke)
            except GuardStorageError as exc:
                self.unavailable = f"{type(exc).__name__}: {exc}"
                return {"accepted": False, "executed": None, "error": "rejection_guard_state_unavailable",
                        "reason": self.unavailable, "run_id": self.scope.run_id}

    async def _execute_locked(self, call, invoke):
        if self.unavailable:
            return {"accepted": False, "executed": False, "error": "rejection_guard_state_unavailable",
                    "reason": self.unavailable, "run_id": self.scope.run_id}
        name, key, args, invalid_syntax = call_key(call)
        frozen_key = encoded([name, key])
        if frozen_key in self.state["frozen"]:
            return self._frozen_payload(self.state["frozen"][frozen_key])
        if frozen_key in self.state["uncertain"]:
            return {"accepted": False, "executed": False, "unknown": True,
                    "error": "rejection_guard_dispatch_receipt_unknown", "run_id": self.scope.run_id,
                    "pending_call": self.state["uncertain"][frozen_key],
                    "next_action": "Reconcile the prior receipt using other lawful tools; no resubmission of this call."}
        previous_streak = self.state["streaks"].get(name)
        if previous_streak and previous_streak["key"] != key:
            # Parameter changes reset only the streak, never the frozen table.
            self.state["streaks"].pop(name)
        # Persist before dispatch. A cancellation/crash between dispatch and its
        # outcome cannot silently produce a fourth attempt after a restart.
        self.state["uncertain"][frozen_key] = {"tool_call_id": call["id"], "tool_name": name,
                                               "arguments_sha256": key}
        try:
            self._save()
        except Exception as exc:
            self.unavailable = f"{type(exc).__name__}: {exc}"
            return {"error": "rejection_guard_state_unavailable", "accepted": False, "executed": False,
                    "reason": self.unavailable, "run_id": self.scope.run_id}
        exception = None
        try:
            payload = await invoke()
        except Exception as exc:
            exception = exc
            payload = {"error": f"{type(exc).__name__}: {exc}"}
        try:
            self.state["uncertain"].pop(frozen_key)
            if definitive_rejection(payload, exception) or (invalid_syntax and isinstance(exception, json.JSONDecodeError)):
                streak = self.state["streaks"].setdefault(name, {"key": key, "attempts": []})
                raw = json.dumps(payload, ensure_ascii=False, allow_nan=False)
                streak["attempts"].append({"tool_call_id": call["id"], "reason": str(payload["error"]),
                                           "raw_receipt": raw, "receipt_sha256": digest(raw)})
                if len(streak["attempts"]) == LIMIT:
                    report = self._report(call, name, key, args, streak["attempts"])
                    evidence = self._archive(self.scope.session_id,
                                             "rejection-gap:" + self.scope.run_id, encoded(report))
                    self.state["frozen"][frozen_key] = {"report": report, "evidence": evidence}
                    self._save()
                    return {**payload, "accepted": False, "frozen": True,
                            "gap_report": report, "run_evidence": evidence}
                self._save()
            elif self.state["streaks"].pop(name, None) is not None:
                # Success and ambiguous/error outcomes break a *consecutive*
                # refusal streak. Other tools do not erase this tool's streak.
                self._save()
            else:
                self._save()
        except Exception as exc:
            self.unavailable = f"{type(exc).__name__}: {exc}"
            return {"error": "rejection_guard_state_unavailable", "accepted": False,
                    "executed": None, "original_result": payload, "reason": self.unavailable,
                    "run_id": self.scope.run_id}
        if exception is not None:
            raise exception  # Preserve the original refusal/error for calls 1–2.
        return payload

async def guarded_call(director, sid, call, invoke, *, root_id=None):
    scope = CURRENT_RUN.get()
    if root_id is not None:
        # Background production tasks own a different lifetime from the API chat
        # request that scheduled them. Do not inherit that request's freeze table.
        if scope is None or scope.session_id != sid or scope.run_id != root_id:
            scope = RunScope(root_id, sid, {k: "unknown" for k in BINDING_FIELDS},
                             {k: "not supplied by the production task host" for k in BINDING_FIELDS})
    if scope is None or scope.session_id != sid:
        raise RuntimeError("rejection_guard_run_context_missing")
    guards = director.__dict__.setdefault("_rejection_guards", WeakValueDictionary())
    cache_key = (sid, scope.run_id)
    guard = guards.get(cache_key)
    if guard is None:
        guard = RejectionGuard(director.capabilities, scope)
        guards[cache_key] = guard
    scope.guards[id(director)] = guard
    return await guard.execute(call, invoke, scope)
