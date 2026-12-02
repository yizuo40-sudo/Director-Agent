from datetime import datetime, timedelta, timezone

from director_v2.task_store import TaskStore
from director_v2.workflow_waits import expire_due_waits, workflow_wait


def test_wait_events_name_owner_missing_evidence_and_deadline(tmp_path):
    store=TaskStore(tmp_path/"tasks.sqlite3")
    task=store.create("session","project","review task")
    wait=workflow_wait(waiting_for="candidate_review",missing_what="review evidence",owner="system",timeout_seconds=300)
    task=store.transition(task["task_id"],"created","awaiting_system_evidence",result={"workflow_wait":wait})
    event=store.events(task["task_id"])[-1]
    assert event["detail"]["waiting_for"]=="candidate_review"
    assert event["detail"]["missing_what"]=="review evidence"
    assert event["detail"]["owner"]=="system"
    assert event["detail"]["timeout_at"]==wait["timeout_at"]


def test_expired_wait_fails_with_reconstructable_reason(tmp_path):
    store=TaskStore(tmp_path/"tasks.sqlite3")
    task=store.create("session","project","review task")
    wait=workflow_wait(waiting_for="review",missing_what="candidate evidence",owner="system",timeout_seconds=1)
    store.transition(task["task_id"],"created","awaiting_system_evidence",result={"workflow_wait":wait})
    expired=expire_due_waits(store,now=datetime.now(timezone.utc)+timedelta(seconds=2))
    failed=store.get(task["task_id"])
    assert expired==[task["task_id"]] and failed["phase"]=="failed"
    assert "missing_what=candidate evidence" in failed["error"]
