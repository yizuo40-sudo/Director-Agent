"""Isolated HTTP contract for queue admission and lease persistence.

Hardware/process attestation is injected only in this unit test. Production
resource_coordinator remains fail-closed and is not claimed as live-GPU proof.
"""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from director_v2 import resource_coordinator as rc


@pytest.fixture
def comfy_queue(tmp_path, monkeypatch):
    state = {"queue_running": [], "queue_pending": []}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path != "/queue":
                self.send_error(404)
                return
            payload = json.dumps(state).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setenv("DIRECTOR_COMFY_URL", f"http://127.0.0.1:{server.server_port}")
    monkeypatch.setenv("DIRECTOR_RESOURCE_HOME", str(tmp_path / "resource"))
    try:
        yield state
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_isolated_comfy_empty_queue_allows_owner_record(comfy_queue, monkeypatch):
    monkeypatch.setattr(rc, "_capture_listener_pids", lambda: {"8188": 321})
    monkeypatch.setattr(
        rc,
        "_listener_process",
        lambda _port: {"pid": 321, "exe": "C:/isolated/python.exe", "cmdline": ["python", "main.py", "--port", "8188"]},
    )
    monkeypatch.setattr(rc, "_gpu_snapshot", lambda: {"total_mib": 24576, "used_mib": 0, "free_mib": 24576})

    lease = rc.record_ready("director")

    assert lease["phase"] == "ready"
    assert lease["gpu_owner"] == "director"
    assert lease["listener_pids"] == {"8188": 321}
    assert rc.state_path().is_file()


@pytest.mark.parametrize(
    "queue_state",
    [
        {"queue_running": ["running-task"], "queue_pending": []},
        {"queue_running": [], "queue_pending": ["pending-task"]},
    ],
)
def test_isolated_comfy_busy_queue_denies_owner_record(comfy_queue, monkeypatch, queue_state):
    comfy_queue.update(queue_state)
    monkeypatch.setattr(rc, "_capture_listener_pids", lambda: pytest.fail("must deny before listener attestation"))
    with pytest.raises(rc.ResourceBusy, match="queued or running work"):
        rc.record_ready("director")
    assert not rc.state_path().exists()


def test_isolated_comfy_unreachable_service_fails_closed(monkeypatch):
    monkeypatch.setenv("DIRECTOR_COMFY_URL", "http://127.0.0.1:1")
    with pytest.raises(rc.ResourceBusy, match="Cannot verify ComfyUI queue"):
        rc.ensure_comfy_idle()
