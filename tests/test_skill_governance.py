"""G06: temporary, synthetic approvals only; never enable a production Skill."""
import copy
import hashlib
import json
import shutil
import socket
import subprocess
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from director_v2.capabilities import BY_NAME, DirectorCapabilities
from director_v2.skill_governance import ApprovalError, SkillStore, validate_approval


def content(body="candidate", version="1.0"):
    return f'---\nname: sample-skill\ndescription: Synthetic test candidate\nversion: "{version}"\n---\n{body}\n'


def approval_for(cap, name="sample-skill", approval_id="a" * 32, files=None):
    path = cap.skills / name / "SKILL.md"
    info = SkillStore(cap)._info(path)
    return {
        "protocol": "director-skill-approval-v1", "approval_id": approval_id,
        "decision": "approved", "approved_by": "project-owner", "skill_id": "managed:" + name,
        "skill_sha256": info["sha256"], "skill_version": info["version"],
        "approved_at": "2000-01-01T00:00:00+00:00",
        "scope": {"action": "enable", "sessions": "all"},
        "conflict_review": {"status": "clear", "unresolved": [], "note": "Synthetic fixture review only"},
        "files": files or {"SKILL.md": info["sha256"]},
    }


def provision(cap, record):
    # Simulate the TRUSTED HOST in a temporary directory; not a native tool.
    root = cap.home / "director-skill-approvals"
    root.mkdir(exist_ok=True)
    path = root / (record["approval_id"] + ".json")
    path.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")
    return path


class SkillGovernanceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="M03-test-")
        self.addCleanup(self.temp.cleanup)
        self.cap = DirectorCapabilities(self.temp.name, shared_roots=[])
        self.created = self.cap.manage("write", "sample-skill", content())
        self.sha = self.created["sha256"]

    def enable(self, record=None):
        record = record or approval_for(self.cap)
        provision(self.cap, record)
        return self.cap.manage("enable", "sample-skill", expected_sha256=self.sha, approval_id=record["approval_id"])

    def assert_blocked(self):
        self.assertFalse(self.cap.listing()[0]["enabled"])
        with self.assertRaises(ApprovalError):
            self.cap.call("s", "skills_read", {"id": "managed:sample-skill"})
        with self.assertRaises(ApprovalError):
            self.cap.call("s", "read_file", {"path": str(self.cap.skills / "sample-skill/SKILL.md")})

    def test_g06_new_write_is_disabled_without_activation_or_approval(self):
        self.assertFalse(self.created["enabled"])
        self.assert_blocked()
        with self.cap.db() as db:
            self.assertEqual(db.execute("SELECT enabled FROM skill_flags").fetchall(), [(0,)])
            self.assertEqual(db.execute("SELECT * FROM skill_activations").fetchall(), [])
        self.assertFalse((self.cap.home / "director-skill-approvals").exists())

    def test_g06_enable_without_host_approval_is_rejected(self):
        for approval_id in (None, "unknown", "../escape", "a" * 32):
            with self.subTest(id=approval_id), self.assertRaises(ApprovalError):
                self.cap.manage("enable", "sample-skill", expected_sha256=self.sha, approval_id=approval_id)
        self.assert_blocked()

    def test_g06_candidate_cannot_supply_inline_or_self_written_approval(self):
        record = approval_for(self.cap)
        with self.assertRaises(TypeError):
            self.cap.call("s", "skill_manage", {"action": "enable", "name": "sample-skill",
                "expected_sha256": self.sha, "approval": record})
        (self.cap.skills / "sample-skill" / (record["approval_id"] + ".json")).write_text(json.dumps(record), encoding="utf-8")
        with self.assertRaises(ApprovalError):
            self.cap.manage("enable", "sample-skill", expected_sha256=self.sha, approval_id=record["approval_id"])
        with self.assertRaises(ApprovalError):
            self.cap.manage("write", "sample-skill", content(), self.sha, record["approval_id"])

    def test_g06_exact_host_approval_enables_and_registers_actual_read(self):
        result = self.enable()
        self.assertTrue(result["enabled"])
        page = self.cap.call("s", "skills_read", {"id": "managed:sample-skill"})
        self.assertEqual(page["sha256"], self.sha)
        self.assertEqual(page["text"], content())
        self.assertFalse(page["reference_only"])
        self.assertEqual(SkillStore(self.cap).active_reads("s"), [("managed:sample-skill", "SKILL.md", self.sha)])

    def test_g06_content_change_disables_clears_reads_and_preserves_old_version(self):
        self.enable()
        self.cap.call("s", "skills_read", {"id": "managed:sample-skill"})
        updated = self.cap.manage("write", "sample-skill", content("changed", "2.0"), self.sha)
        self.assertFalse(updated["enabled"])
        self.assert_blocked()
        self.assertEqual(SkillStore(self.cap).active_reads("s"), [])
        with self.cap.db() as db:
            self.assertEqual(db.execute("SELECT content FROM skill_versions WHERE sha256=?", (self.sha,)).fetchone()[0], content())
        with self.assertRaises(ApprovalError):
            self.cap.manage("enable", "sample-skill", expected_sha256=updated["sha256"], approval_id="a" * 32)

    def test_g06_external_content_change_rejects_existing_activation(self):
        self.enable()
        (self.cap.skills / "sample-skill/SKILL.md").write_text(content("external edit"), encoding="utf-8")
        self.assert_blocked()

    def test_g06_version_mismatch_rejects_approval(self):
        record = approval_for(self.cap)
        record["skill_version"] = "2.0"
        with self.assertRaisesRegex(ApprovalError, "approval_version_mismatch"):
            self.enable(record)
        self.assert_blocked()

    def test_g06_unresolved_conflicts_never_enable(self):
        for review in (
            {"status": "pending", "unresolved": [], "note": "Pending"},
            {"status": "resolved", "unresolved": ["C01"], "note": "Still unresolved"},
            {"status": "clear", "unresolved": [], "note": "unknown"},
            {"status": "clear", "unresolved": []},
        ):
            record = approval_for(self.cap)
            record["conflict_review"] = review
            with self.subTest(review=review), self.assertRaisesRegex(ApprovalError, "approval_conflicts_unresolved"):
                self.enable(record)
        self.assert_blocked()

    def test_g06_disable_blocks_both_read_paths_and_history(self):
        self.enable()
        old_page = self.cap.call("s", "skills_read", {"id": "managed:sample-skill"})
        before = copy.deepcopy(old_page)
        self.cap.manage("disable", "sample-skill")
        self.assert_blocked()
        self.assertEqual(SkillStore(self.cap).active_reads("s"), [])
        filtered = self.cap.filter_skill_page(old_page)
        self.assertNotIn("text", filtered)
        self.assertEqual(old_page, before)
        with self.cap.db() as db:
            self.assertEqual(db.execute("SELECT * FROM skill_reads").fetchall(), [])

    def test_g06_stale_history_hash_and_fabricated_text_are_hidden(self):
        self.enable()
        page = self.cap.call("s", "skills_read", {"id": "managed:sample-skill"})
        self.assertIn("text", self.cap.filter_skill_page(page))
        for key, value in (("sha256", "b" * 64), ("text", "fabricated instructions"), ("offset", True),
                           ("path", str(self.cap.skills / "sample-skill/SKILL.md") + "\x00")):
            stale = {**page, key: value}
            self.assertNotIn("text", self.cap.filter_skill_page(stale))
        raw_page = {key: value for key, value in page.items() if key != "id"}
        self.cap.manage("disable", "sample-skill")
        self.assertNotIn("text", self.cap.filter_skill_page(raw_page))

    def test_g06_enable_requires_cas_even_with_valid_approval(self):
        record = approval_for(self.cap)
        provision(self.cap, record)
        for expected in (None, "", "b" * 64):
            with self.subTest(expected=expected), self.assertRaisesRegex(ValueError, "revision conflict"):
                self.cap.manage("enable", "sample-skill", expected_sha256=expected, approval_id=record["approval_id"])
        self.assert_blocked()

    def test_g06_identical_content_cannot_bypass_cas_or_reenable(self):
        with self.assertRaisesRegex(ValueError, "revision conflict"):
            self.cap.manage("write", "sample-skill", content(), "b" * 64)
        result = self.cap.manage("write", "sample-skill", content(), self.sha)
        self.assertTrue(result["unchanged"])
        self.assertFalse(result["enabled"])
        self.enable()
        self.assertTrue(self.cap.manage("write", "sample-skill", content(), self.sha)["enabled"])
        self.cap.manage("disable", "sample-skill")
        self.assertFalse(self.cap.manage("write", "sample-skill", content(), self.sha)["enabled"])

    def test_g06_concurrent_cas_across_two_instances_has_one_winner(self):
        other = DirectorCapabilities(self.temp.name, shared_roots=[])
        barrier = threading.Barrier(2)
        def update(cap, body):
            barrier.wait(timeout=5)
            try:
                return ("saved", cap.manage("write", "sample-skill", content(body), self.sha)["sha256"])
            except ValueError as exc:
                return ("conflict", str(exc))
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(update, cap, body) for cap, body in ((self.cap, "one"), (other, "two"))]
            results = [future.result(timeout=10) for future in futures]
        self.assertEqual(sorted(result[0] for result in results), ["conflict", "saved"])
        with self.cap.db() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM skill_versions").fetchone()[0], 2)
        self.assert_blocked()

    def test_g06_concurrent_create_cannot_overwrite_first_file(self):
        other = DirectorCapabilities(self.temp.name, shared_roots=[])
        barrier = threading.Barrier(2)
        def create(cap, body):
            barrier.wait(timeout=5)
            text = content(body).replace("sample-skill", "new-skill")
            try:
                cap.manage("write", "new-skill", text)
                return "saved"
            except ValueError:
                return "conflict"
        with ThreadPoolExecutor(max_workers=2) as pool:
            a = pool.submit(create, self.cap, "one")
            b = pool.submit(create, other, "two")
            self.assertEqual(sorted((a.result(timeout=10), b.result(timeout=10))), ["conflict", "saved"])

    def test_g06_scope_authority_time_and_identity_fail_closed(self):
        cases = (
            ("approved_by", "Agent"), ("approved_by", "unknown"), ("decision", "revoked"),
            ("skill_id", "managed:other-skill"), ("approval_id", "b" * 32),
            ("approved_at", "2099-01-01T00:00:00+00:00"), ("approved_at", "2026-10-02"),
            ("approved_at", "2000-01-01T00:00:00"), ("scope", {"action": "enable", "sessions": "s"}),
        )
        for key, value in cases:
            record = approval_for(self.cap)
            record[key] = value
            with self.subTest(key=key, value=value), self.assertRaises(ApprovalError):
                provision(self.cap, record)
                self.cap.manage("enable", "sample-skill", expected_sha256=self.sha, approval_id="a" * 32)
        self.assert_blocked()

    def test_g06_revocation_or_removed_record_invalidates_activation_and_reads(self):
        self.enable()
        self.cap.call("s", "skills_read", {"id": "managed:sample-skill"})
        record = approval_for(self.cap)
        record["decision"] = "revoked"
        path = provision(self.cap, record)
        self.assert_blocked()
        self.assertEqual(SkillStore(self.cap).active_reads("s"), [])
        path.unlink()
        self.assert_blocked()

    def test_g06_appendix_requires_hash_and_change_invalidates_entire_skill(self):
        folder = self.cap.skills / "sample-skill"
        appendix = folder / "references/rules.md"
        appendix.parent.mkdir()
        appendix.write_bytes(b"Synthetic appendix\r\n")
        self.enable()
        with self.assertRaisesRegex(ApprovalError, "skill_file_not_approved"):
            self.cap.call("s", "skills_read", {"id": "managed:sample-skill", "file": "references/rules.md"})
        files = {"SKILL.md": self.sha, "references/rules.md": hashlib.sha256(appendix.read_bytes()).hexdigest()}
        self.enable(approval_for(self.cap, files=files))
        self.assertEqual(self.cap.call("s", "skills_read", {"id": "managed:sample-skill", "file": "references/rules.md"})["text"], "Synthetic appendix\r\n")
        appendix.write_bytes(b"Changed appendix")
        self.assert_blocked()

    def test_g06_invalid_file_manifest_and_traversal_are_rejected(self):
        for name in ("../other.md", "a/../other.md", "a//b.md", "C:/other.md", "a\\b.md", "other.py"):
            record = approval_for(self.cap)
            record["files"][name] = self.sha
            with self.subTest(name=name), self.assertRaisesRegex(ApprovalError, "approval_files_invalid"):
                self.enable(record)
        self.enable()
        with self.assertRaises(ValueError):
            self.cap.call("s", "skills_read", {"id": "managed:sample-skill", "file": "../outside.md"})

    def test_g06_registry_is_not_a_native_read_file_root(self):
        self.enable()
        with self.assertRaisesRegex(ValueError, "outside"):
            self.cap.call("s", "read_file", {"path": str(self.cap.home / "director-skill-approvals" / ("a" * 32 + ".json"))})
        schema = BY_NAME["skill_manage"]["function"]["parameters"]
        self.assertNotIn("approval", schema["properties"])
        self.assertIn("approval_id", schema["properties"])
        self.assertFalse(schema["additionalProperties"])

    def test_g06_duplicate_or_oversized_approval_json_rejects(self):
        record = approval_for(self.cap)
        path = provision(self.cap, record)
        raw = json.dumps(record)
        for bad in ('{"decision":"approved",' + raw[1:], " " * 128_001, "{bad json}"):
            path.write_text(bad, encoding="utf-8")
            with self.assertRaises(ApprovalError):
                self.cap.manage("enable", "sample-skill", expected_sha256=self.sha, approval_id="a" * 32)

    def test_g06_legacy_three_skills_keep_bytes_but_flags_do_not_grant_approval(self):
        source = Path(__file__).resolve().parent / "fixtures" / "native_reliability" / "skills"
        expected = {"director-cinema-review", "director-local-chat-baseline", "director-production-handbook"}
        self.assertTrue(expected <= {p.name for p in source.iterdir() if p.is_dir()})
        for name in expected:
            shutil.copytree(source / name, self.cap.skills / name)
            with self.cap.db() as db:
                db.execute("INSERT INTO skill_flags VALUES (?,1)", (name,))
                db.execute("INSERT INTO skill_reads VALUES (?,?,?,?)", ("s", "managed:" + name, "SKILL.md", "a" * 64))
        reopened = DirectorCapabilities(self.temp.name, shared_roots=[])
        for entry in reopened.listing():
            self.assertFalse(entry["enabled"])
            if entry["name"] in expected:
                self.assertEqual((source / entry["name"] / "SKILL.md").read_bytes(), Path(entry["path"]).read_bytes())
                self.assertEqual(entry["approval_status"], "approval_missing")
        local = next(entry for entry in reopened.listing() if entry["name"] == "director-local-chat-baseline")
        self.assertEqual(local["version"], "sha256:" + local["sha256"])
        self.assertEqual(SkillStore(reopened).active_reads("s"), [])

    def test_g06_existing_flag_without_activation_fails_closed(self):
        with self.cap.db() as db:
            db.execute("UPDATE skill_flags SET enabled=1")
        self.assert_blocked()

    def test_g06_io_failure_after_replace_cannot_leave_new_content_enabled(self):
        self.enable()
        original = self.cap.atomic
        def fail_after_replace(path, text):
            original(path, text)
            raise OSError("Simulated IO failure after replace")
        with patch.object(self.cap, "atomic", fail_after_replace), self.assertRaises(OSError):
            self.cap.manage("write", "sample-skill", content("replacement"), self.sha)
        self.assert_blocked()

    def test_g06_shared_documents_stay_reference_only_and_never_activate(self):
        shared = Path(self.temp.name) / "shared-library"
        shared.mkdir()
        (shared / "SKILL.md").write_text(content("reference"), encoding="utf-8")
        cap = DirectorCapabilities(self.temp.name, shared_roots=[shared])
        entry = next(item for item in cap.listing() if not item["writable"])
        page = cap.call("s", "skills_read", {"id": entry["id"]})
        self.assertTrue(page["reference_only"])
        self.assertFalse(page["enabled"])
        self.assertEqual(SkillStore(cap).active_reads("s"), [])
        self.assertTrue(cap.call("s", "read_file", {"path": str(shared / "SKILL.md")})["reference_only"])

    def test_g06_context_filters_old_registered_reads_without_destroying_history(self):
        self.enable()
        self.cap.call("s", "skills_read", {"id": "managed:sample-skill"})
        with patch.object(self.cap, "history_context", return_value=""):
            self.assertIn(self.sha, self.cap.context("s"))
            record = approval_for(self.cap)
            record["decision"] = "revoked"
            provision(self.cap, record)
            self.assertNotIn(self.sha, self.cap.context("s"))
        with self.cap.db() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM skill_reads").fetchone()[0], 1)

    def test_g06_real_reliability_recall_requires_approved_active_skills(self):
        from director_v2.reliability import ProductionReliability
        source = Path(__file__).resolve().parent / "fixtures" / "native_reliability" / "skills"
        for name in ("director-production-handbook", "director-cinema-review"):
            shutil.copytree(source / name, self.cap.skills / name)
            with self.cap.db() as db:
                db.execute("INSERT INTO skill_flags VALUES (?,1)", (name,))
        reliability = ProductionReliability(self.cap)
        self.assertNotIn("先建立角色", reliability.recall("s"))
        self.assertNotIn("希区柯克", reliability.recall("s", review=True))
        for name, approval_id in (("director-production-handbook", "b" * 32), ("director-cinema-review", "c" * 32)):
            record = approval_for(self.cap, name=name, approval_id=approval_id)
            provision(self.cap, record)
            self.cap.manage("enable", name, expected_sha256=record["skill_sha256"], approval_id=record["approval_id"])
        self.assertIn("希区柯克", reliability.recall("s", review=True))
        self.assertIn("先建立角色", reliability.recall("s"))
        self.cap.manage("disable", "director-production-handbook")
        self.assertNotIn("先建立角色", reliability.recall("s"))

    def test_g06_crlf_hash_and_version_history_preserve_exact_text(self):
        crlf = content("CRLF").replace("\n", "\r\n")
        result = self.cap.manage("write", "sample-skill", crlf, self.sha)
        self.assertEqual(Path(result["path"]).read_bytes(), crlf.encode("utf-8"))
        self.sha = result["sha256"]
        self.enable()
        self.assertTrue(self.cap.listing()[0]["enabled"])
        self.cap.manage("write", "sample-skill", content("later"), self.sha)
        with self.cap.db() as db:
            old = db.execute("SELECT content FROM skill_versions WHERE sha256=?", (self.sha,)).fetchone()[0]
        self.assertEqual(old.encode("utf-8"), crlf.encode("utf-8"))

    def test_g06_no_network_or_subprocess_in_lifecycle(self):
        def forbidden(*args, **kwargs):
            raise AssertionError("External execution forbidden")
        with patch.object(socket.socket, "connect", forbidden), patch.object(subprocess, "Popen", forbidden):
            self.enable()
            self.cap.call("s", "skills_read", {"id": "managed:sample-skill"})
            self.cap.manage("disable", "sample-skill")
        self.assert_blocked()


if __name__ == "__main__":
    unittest.main()
