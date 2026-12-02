import json
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from director_v2.config import Settings
from director_v2.kernel import HermesKernel, PLANNING_REQUEST_TIMEOUT_SECONDS, PlanningRequestTimeout
from director_v2.task_store import TaskStore


def test_director_planning_transport_has_30_second_default():
    import inspect
    assert inspect.signature(HermesKernel.director_turn).parameters["request_timeout"].default == 30
    assert PLANNING_REQUEST_TIMEOUT_SECONDS == 30


def test_director_turn_surfaces_transport_timeout_as_planning_fuse(tmp_path, monkeypatch):
    class SlowModel(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_POST(self):
            length = int(self.headers.get("Content-Length", 0))
            self.rfile.read(length)
            time.sleep(.4)
            body = json.dumps({"choices": [{"message": {"role": "assistant", "content": "{}"}}]}).encode()
            try:
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), SlowModel)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    settings = Settings(tmp_path / "home", f"http://127.0.0.1:{server.server_port}/v1", "test", "local",
                        "http://127.0.0.1:1/mcp", None)
    kernel = HermesKernel(settings, TaskStore(tmp_path / "tasks.db"))
    monkeypatch.setattr(kernel, "_selected_model", lambda _sid: "local-test")
    monkeypatch.setattr(kernel, "_runtime_context_length", lambda _model: None)
    monkeypatch.setattr(kernel, "unload_local_models", lambda **_kwargs: None)
    monkeypatch.setattr(kernel, "prepare_text_gpu", lambda: None)
    try:
        with pytest.raises(PlanningRequestTimeout, match="exceeded 0.05s"):
            kernel.director_turn("s", [{"role": "user", "content": "test"}], "system", [], request_timeout=.05)
    finally:
        kernel.close()
        server.shutdown()
        server.server_close()

