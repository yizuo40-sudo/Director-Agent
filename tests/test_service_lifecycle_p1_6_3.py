import importlib.util
import os
import pytest
import hashlib
import json
import sys
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import patch


AGENT_ROOT = Path(__file__).resolve().parents[1]
WORKBENCH_ROOT = Path(os.environ["DIRECTOR_WORKBENCH_ROOT"]).expanduser().resolve() if os.environ.get("DIRECTOR_WORKBENCH_ROOT") else None
if WORKBENCH_ROOT is None or not WORKBENCH_ROOT.is_dir():
    pytest.skip("set DIRECTOR_WORKBENCH_ROOT to run Workbench integration tests", allow_module_level=True)
sys.path.insert(0, str(WORKBENCH_ROOT))

from service_lifecycle import (
    LifecycleError, ServiceLifecycle, authorize_admin, classify_job_snapshot,
    frozen_file_identity,
)
import server as workbench_server


class LifecycleTests(unittest.TestCase):
    def test_maintenance_drain_blocks_safe_stop_until_requests_and_jobs_are_clear(self):
        import tempfile
        with tempfile.TemporaryDirectory() as directory:
            audit = Path(directory) / "audit.jsonl"
            manager = ServiceLifecycle("fake-workbench", {"build_id": "fake"}, audit_path=audit)
            manager.begin_maintenance("tester", "isolated maintenance test")
            manager.request_started()
            with self.assertRaisesRegex(LifecycleError, "active HTTP request"):
                manager.mark_safe_to_stop("tester", "wait", acknowledged_unknown_ids=[], current_admin_requests=0)
            manager.request_finished()
            manager.set_job_snapshot(["live-job"], [])
            with self.assertRaisesRegex(LifecycleError, "active jobs remain"):
                manager.mark_safe_to_stop("tester", "wait", acknowledged_unknown_ids=[])
            manager.set_job_snapshot([], [])
            state = manager.mark_safe_to_stop("tester", "drained", acknowledged_unknown_ids=[])
            self.assertEqual(state["lifecycle_state"], "SAFE_TO_STOP")
            manager.request_shutdown("tester", "drained")
            self.assertTrue(manager.snapshot()["shutdown_requested"])
            events = [json.loads(line)["event"] for line in audit.read_text(encoding="utf-8").splitlines()]
            self.assertEqual(events, ["MAINTENANCE_DRAINING", "SAFE_TO_STOP", "SHUTDOWN_REQUESTED"])

    def test_unknown_jobs_require_explicit_preserve_ack_and_are_never_rewritten(self):
        rows = [{"prompt_id": "orphan-unknown", "state": "queued"}]
        observed = classify_job_snapshot(rows, set(), {})
        self.assertEqual(observed["unknown_job_ids"], ["orphan-unknown"])
        self.assertFalse(observed["auto_resume"])
        self.assertFalse(observed["auto_resubmit"])
        self.assertEqual(rows[0]["state"], "queued")
        manager = ServiceLifecycle("fake", {})
        manager.begin_maintenance("tester", "test")
        manager.set_job_snapshot([], observed["unknown_job_ids"])
        with self.assertRaisesRegex(LifecycleError, "explicitly acknowledged"):
            manager.mark_safe_to_stop("tester", "test", acknowledged_unknown_ids=[])
        state = manager.mark_safe_to_stop("tester", "preserve orphan", acknowledged_unknown_ids=["orphan-unknown"])
        self.assertEqual(state["unknown_job_ids"], ["orphan-unknown"])

    def test_job_reconciliation_distinguishes_queue_terminal_and_missing_evidence(self):
        manifests = [{"prompt_id": key, "state": "queued"} for key in ("active", "interrupted", "orphan")]
        result = classify_job_snapshot(manifests, {"active"}, {
            "active": {"queue_state": "running"},
            "interrupted": {"status": "error", "events": ["execution_interrupted"]},
        })
        self.assertEqual(result["active_job_ids"], ["active"])
        self.assertEqual(result["terminal_job_ids"], ["interrupted"])
        self.assertEqual(result["unknown_job_ids"], ["orphan"])
        self.assertTrue(all(row["state"] == "queued" for row in manifests))

    def test_maintenance_auth_requires_loopback_and_long_configured_token(self):
        token = "a" * 43
        self.assertTrue(authorize_admin("127.0.0.1", token, token))
        self.assertTrue(authorize_admin("::ffff:127.0.0.1", token, token))
        self.assertFalse(authorize_admin("192.168.1.20", token, token))
        self.assertFalse(authorize_admin("127.0.0.1", token, "short"))
        self.assertFalse(authorize_admin("127.0.0.1", "wrong", token))

    def test_build_identity_is_a_frozen_startup_snapshot(self):
        import tempfile
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "source.py"
            source.write_text("old", encoding="utf-8")
            identity = frozen_file_identity("fake", [source], source_revision="test-rev")
            original = identity["files"][0]["sha256"]
            source.write_text("new", encoding="utf-8")
            self.assertEqual(identity["files"][0]["sha256"], original)
            self.assertEqual(identity["source_revision"], "test-rev")

    def test_operation_id_is_atomically_reserved_and_never_reused(self):
        import tempfile
        with tempfile.TemporaryDirectory() as directory, patch.object(workbench_server, "JOBS", Path(directory)):
            operation = "023e4567-e89b-42d3-a456-426614174000"
            first, existing = workbench_server.reserve_job_manifest(operation, {
                "prompt_id": operation, "client_operation_id": operation,
                "state": "preparing", "auto_resubmit": False,
            })
            second, previous = workbench_server.reserve_job_manifest(operation, {
                "prompt_id": operation, "state": "preparing-again",
            })
            self.assertTrue(first)
            self.assertIsNone(existing)
            self.assertFalse(second)
            self.assertEqual(previous["state"], "preparing")
            self.assertEqual(workbench_server.read_job_manifest(operation)["state"], "preparing")

    def test_scene_preflight_uses_production_graph_builder_without_comfy_or_job_writes(self):
        prompt = "深夜无人修表铺，暖色台灯、木柜台、后墙工具架，保持空间结构一致；无人物。"
        with patch.object(workbench_server, "start_local_comfy", side_effect=AssertionError("dry-run started ComfyUI")), \
             patch.object(workbench_server, "comfy_request", side_effect=AssertionError("dry-run contacted ComfyUI")):
            result = workbench_server.compile_scene_route_preflight({
                "asset_type": "SCENE", "prompt": prompt,
                "scene_layout_mode": "reference_sheet", "prompt_mode": "literal",
            })
        self.assertEqual(result["route_assertion_verdict"], "PASS")
        self.assertEqual(result["workflow_id"], "c3d954ef-364b-4b12-8dbf-70c3e887c8b4")
        self.assertEqual(result["active_prompt_node"], "515")
        self.assertEqual(result["consumer_node"], "517")
        self.assertEqual(result["output_node"], "483")
        self.assertEqual(result["reference_policy"], "none")
        self.assertTrue(result["prompt_sha"])
        compiled_prompt = workbench_server._DIRECTOR_IMAGE_STANDARD.apply_standard(
            "generate_image_batch", {"prompts": [prompt], "prompt_mode": "literal"}, asset_type="SCENE"
        )["prompts"][0]
        self.assertEqual(result["prompt_sha"], hashlib.sha256(compiled_prompt.encode("utf-8")).hexdigest())
        self.assertFalse(result["gpu_submitted"])
        self.assertFalse(result["model_loaded"])
        self.assertFalse(result["task_state_changed"])

    def test_scene_preflight_rejects_references_and_invalid_prompt_without_side_effects(self):
        with self.assertRaisesRegex(ValueError, "text-only"):
            workbench_server.compile_scene_route_preflight({
                "asset_type": "SCENE", "prompt": "a scene", "reference_asset_ids": ["character-id"]
            })
        with self.assertRaisesRegex(ValueError, "ROUTE_ASSERTION_FAILED"):
            workbench_server.compile_scene_route_preflight({
                "asset_type": "SCENE", "prompt": "frontal headshot of the same individual, hairstyle and costume"
            })

    def test_fake_workbench_http_admin_requires_auth_and_shuts_down_only_after_safe_gate(self):
        import tempfile
        from http.server import ThreadingHTTPServer

        token = "maintenance-test-token-" + "x" * 32
        with tempfile.TemporaryDirectory() as directory:
            manager = ServiceLifecycle("fake-workbench-http", {"build_id": "fake"},
                                       audit_path=Path(directory) / "audit.jsonl")
            fake_server = ThreadingHTTPServer(("127.0.0.1", 0), workbench_server.Handler)
            fake_server.daemon_threads = True
            port = fake_server.server_address[1]
            with patch.object(workbench_server, "LIFECYCLE", manager), \
                 patch.object(workbench_server, "MAINTENANCE_TOKEN", token), \
                 patch.object(workbench_server, "HTTP_SERVER", fake_server), \
                 patch.object(workbench_server, "read_only_job_snapshot", return_value={
                     "active_job_ids": [], "unknown_job_ids": [], "active_job_count": 0,
                     "unknown_job_count": 0, "auto_resume": False, "auto_resubmit": False,
                 }):
                thread = threading.Thread(target=fake_server.serve_forever, daemon=True)
                thread.start()

                def post(route, body, auth=None):
                    headers = {"Content-Type": "application/json"}
                    if auth:
                        headers["X-Director-Maintenance-Token"] = auth
                    req = urllib.request.Request(
                        f"http://127.0.0.1:{port}{route}",
                        data=json.dumps(body).encode("utf-8"), headers=headers, method="POST",
                    )
                    try:
                        with urllib.request.urlopen(req, timeout=4) as response:
                            return response.status, json.loads(response.read())
                    except urllib.error.HTTPError as exc:
                        return exc.code, json.loads(exc.read())

                try:
                    self.assertEqual(post("/admin/maintenance", {"reason": "test"})[0], 403)
                    code, _ = post("/admin/maintenance", {"reason": "isolated test"}, token)
                    self.assertEqual(code, 200)
                    code, safe = post("/admin/safe-to-stop", {"reason": "isolated test"}, token)
                    self.assertEqual(code, 200)
                    self.assertTrue(safe["safe_to_stop"])
                    self.assertEqual(post("/admin/shutdown", {"reason": "test"})[0], 403)
                    code, _ = post("/admin/shutdown", {"reason": "isolated test"}, token)
                    self.assertEqual(code, 202)
                    thread.join(timeout=5)
                    self.assertFalse(thread.is_alive())
                    manager.mark_stopped()
                    self.assertEqual(manager.snapshot()["lifecycle_state"], "STOPPED")
                finally:
                    if thread.is_alive():
                        fake_server.shutdown()
                        thread.join(timeout=2)
                    fake_server.server_close()


if __name__ == "__main__":
    unittest.main()
