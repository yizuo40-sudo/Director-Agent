"""Exercise the pinned Hermes turn loop against a local fake model server."""

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from director_v2.config import Settings
from director_v2.kernel import HermesKernel
from director_v2.task_store import TaskStore


def test_final_response_is_saved_when_hermes_message_is_empty(tmp_path,monkeypatch):
    settings = Settings(tmp_path / "home", "http://127.0.0.1:1/v1", "test", "local",
                        "http://127.0.0.1:2/mcp", None)
    store = TaskStore(tmp_path / "tasks.db")
    kernel = HermesKernel(settings, store)

    class FakeAgent:
        def run_conversation(self, **_kwargs):
            return {"final_response": "答复内容", "messages": [
                {"role": "user", "content": "提问"}, {"role": "assistant", "content": ""},
            ]}

        def close(self):
            pass

    monkeypatch.setattr(kernel,"prepare_text_gpu",lambda:None)
    monkeypatch.setattr(kernel,"unload_local_models",lambda **kwargs:None)
    kernel._agents["s"] = FakeAgent()
    assert kernel.complete("s", "提问") == "答复内容"
    assert store.history("s")[-1]["content"] == "答复内容"
    kernel.close()


def test_real_hermes_kernel_persists_history_and_exposes_no_tools(tmp_path,monkeypatch):
    requests = []
    releases=[]
    monkeypatch.setattr("director_v2.gpu.release_idle_comfy",lambda **kwargs:releases.append(kwargs))
    monkeypatch.setattr("director_v2.gpu.handoff_receipt", lambda *args, **kwargs: None)

    class FakeModel(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_GET(self):
            replies={"/api/ps":{"models":[{"name":"director-local-test","context_length":32768}]},"/api/version":{"version":"test-fixture"}}
            if self.path not in replies:
                self.send_error(404);return
            body=json.dumps(replies[self.path]).encode()
            self.send_response(200);self.send_header("Content-Type","application/json");self.send_header("Content-Length",str(len(body)));self.end_headers();self.wfile.write(body)

        def do_POST(self):
            size = int(self.headers.get("Content-Length", 0))
            request = json.loads(self.rfile.read(size))
            if not self.path.endswith("/chat/completions"):
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            requests.append(request)
            text = f"reply-{len(requests)}"
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            for part in (
                {"id": "mock", "object": "chat.completion.chunk", "created": 0,
                 "model": request["model"], "choices": [{"index": 0,
                 "delta": {"role": "assistant", "content": text}, "finish_reason": None}]},
                {"id": "mock", "object": "chat.completion.chunk", "created": 0,
                 "model": request["model"], "choices": [{"index": 0,
                 "delta": {}, "finish_reason": "stop"}]},
            ):
                self.wfile.write(("data: " + json.dumps(part) + "\n\n").encode())
                self.wfile.flush()
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()

    server = ThreadingHTTPServer(("127.0.0.1", 0), FakeModel)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    settings = Settings(
        home=tmp_path / "home",
        model_base_url=f"http://127.0.0.1:{server.server_port}/v1",
        model_name="director-local-test",
        model_api_key="local-test",
        workbench_url="http://127.0.0.1:1/mcp",
        workbench_token_file=None,
    )
    try:
        store = TaskStore(tmp_path / "tasks.db")
        kernel = HermesKernel(settings, store)
        assert kernel.complete("session-a", "first") == "reply-1"
        assert kernel.complete("session-a", "second") == "reply-2"
        kernel.close()
        assert store.history("session-a")
        assert len(requests) == 2
        assert releases==[{"minimum_free_gib":1.5,"strict":True},{"minimum_free_gib":1.5,"strict":True}]
        assert all(not req.get("tools") for req in requests)
        assert any(msg.get("content") == "first" for msg in requests[1]["messages"])
    finally:
        server.shutdown()
        server.server_close()
