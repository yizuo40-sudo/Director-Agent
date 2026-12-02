"""Bounded workflow waits and explicit recovery choices."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone


DIRECTOR_DECISION_TIMEOUT_SECONDS = 30 * 60
SYSTEM_EVIDENCE_TIMEOUT_SECONDS = 5 * 60
WAIT_PHASES = frozenset({"awaiting_director_decision", "awaiting_system_evidence", "degraded_recovery"})


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def deadline(seconds: int) -> str:
    return (utc_now() + timedelta(seconds=seconds)).isoformat()


def workflow_wait(*, waiting_for: str, missing_what: str, owner: str, timeout_seconds: int,
                  recovery_options: list[str] | None = None) -> dict:
    return {
        "waiting_for": waiting_for,
        "missing_what": missing_what,
        "owner": owner,
        "timeout_at": deadline(timeout_seconds),
        "timeout_seconds": timeout_seconds,
        "recovery_options": list(recovery_options or []),
    }


def expire_due_waits(store, *, now: datetime | None = None) -> list[str]:
    """Fail expired waits deterministically; never keep an ownerless hold alive."""
    now = now or utc_now()
    expired = []
    for task in store.list():
        if task.get("phase") not in WAIT_PHASES:
            continue
        result = task.get("result") or {}
        wait = result.get("workflow_wait") or {}
        raw = wait.get("timeout_at")
        if not raw:
            timeout_seconds = 1800 if task.get("phase") == "awaiting_director_decision" else 300
            updated_at=task.get("updated_at") or now.isoformat()
            try:created=datetime.fromisoformat(updated_at.replace("Z","+00:00"))
            except ValueError:created=now
            wait = {**wait,"waiting_for":wait.get("waiting_for") or "legacy_wait_reconciliation",
                    "missing_what":wait.get("missing_what") or "legacy wait lacked a deadline",
                    "owner":wait.get("owner") or ("director" if task.get("phase")=="awaiting_director_decision" else "system"),
                    "timeout_at":(created+timedelta(seconds=timeout_seconds)).isoformat()}
            result={**result,"workflow_wait":wait}
            store.transition(task["task_id"],task["phase"],task["phase"],result=result)
            raw=wait["timeout_at"]
        try:
            until = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except (TypeError, ValueError):
            until = now
        if until > now:
            continue
        error = (f"workflow wait timed out: owner={wait.get('owner')}; "
                 f"waiting_for={wait.get('waiting_for')}; missing_what={wait.get('missing_what')}")
        result = {**result, "workflow_wait": {**wait, "status": "expired", "expired_at": now.isoformat()},
                  "response": error}
        store.transition(task["task_id"], task["phase"], "failed", error=error, result=result)
        expired.append(task["task_id"])
    return expired
