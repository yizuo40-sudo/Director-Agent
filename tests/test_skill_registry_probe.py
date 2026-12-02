"""New v2 branch unit tests; these are NOT A's original boundary probe."""
import errno
import json
import os
import secrets
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from director_v2.capabilities import DirectorCapabilities
from director_v2.skill_governance import ApprovalError, SkillStore


class RegistryProbeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="M03-v2-unit-")
        self.addCleanup(self.temp.cleanup)
        self.cap = DirectorCapabilities(self.temp.name, shared_roots=[])
        self.root = self.cap.home / "director-skill-approvals"
        self.root.mkdir()
        self.store = SkillStore(self.cap)
        self.real_open = os.open

    def deny_probe(self, path, flags, mode=0o777, **kwargs):
        if Path(path).parent == self.root and Path(path).name.startswith(".registry-write-probe-"):
            self.assertTrue(flags & os.O_CREAT)
            self.assertTrue(flags & os.O_EXCL)
            raise PermissionError(errno.EACCES, "Simulated kernel ACL denial", str(path))
        return self.real_open(path, flags, mode, **kwargs)

    def test_writable_registry_creates_cleans_and_refuses(self):
        with self.assertLogs("director_v2.skill_governance", level="INFO"):
            with self.assertRaisesRegex(ApprovalError, "^approval_registry_not_trusted$"):
                self.store._probe_registry()
        self.assertEqual(list(self.root.iterdir()), [])
        self.assertTrue(self.store.registry_probe["probe_removed"])
        self.assertEqual(self.store.registry_probe["reason"], "exclusive_create_succeeded")

    def test_permission_error_only_is_accepted_even_when_os_access_is_true(self):
        with patch("director_v2.skill_governance.os.open", side_effect=self.deny_probe), \
                patch("director_v2.skill_governance.os.access", return_value=True):
            self.store._probe_registry()
        self.assertTrue(self.store.registry_probe["os_access_w_ok"])
        self.assertEqual(self.store.registry_probe["result"], "creation_denied")
        self.assertEqual(list(self.root.iterdir()), [])

    def test_os_access_false_does_not_override_successful_creation(self):
        with patch("director_v2.skill_governance.os.access", return_value=False):
            with self.assertRaisesRegex(ApprovalError, "approval_registry_not_trusted"):
                self.store._probe_registry()
        self.assertFalse(self.store.registry_probe["os_access_w_ok"])
        self.assertEqual(list(self.root.iterdir()), [])

    def test_missing_directory_is_untrusted_without_creating_it(self):
        self.root.rmdir()
        with self.assertRaisesRegex(ApprovalError, "approval_registry_not_trusted"):
            self.store._probe_registry()
        self.assertFalse(self.root.exists())

    def test_non_directory_is_untrusted(self):
        self.root.rmdir()
        self.root.write_bytes(b"not a directory")
        with self.assertRaisesRegex(ApprovalError, "approval_registry_not_trusted"):
            self.store._probe_registry()

    def test_other_os_errors_fail_closed(self):
        for error in (errno.ENOENT, errno.ENOSPC, errno.EIO, errno.EEXIST):
            with self.subTest(error=error), patch("director_v2.skill_governance.os.open", side_effect=OSError(error, "unit test")):
                with self.assertRaisesRegex(ApprovalError, "approval_registry_not_trusted"):
                    self.store._probe_registry()
        self.assertEqual(list(self.root.iterdir()), [])

    def test_stat_permission_error_is_not_an_open_time_pass(self):
        with patch.object(Path, "stat", side_effect=PermissionError(errno.EACCES, "unit stat denial")):
            with self.assertRaisesRegex(ApprovalError, "approval_registry_not_trusted"):
                self.store._probe_registry()

    def test_probe_does_not_reuse_cached_trust(self):
        with patch("director_v2.skill_governance.os.open", side_effect=self.deny_probe):
            self.store._probe_registry()
        with self.assertRaisesRegex(ApprovalError, "approval_registry_not_trusted"):
            self.store._probe_registry()

    def test_cleanup_failure_never_grants_trust(self):
        with patch("director_v2.skill_governance.secrets.token_hex", return_value="unit_cleanup"), \
                patch.object(Path, "unlink", side_effect=PermissionError(errno.EACCES, "unit cleanup denial")):
            with self.assertRaisesRegex(ApprovalError, "approval_registry_not_trusted"):
                self.store._probe_registry()
        self.assertFalse(self.store.registry_probe["probe_removed"])
        # Remove only the known test-created file after lifting the mock.
        (self.root / ".registry-write-probe-unit_cleanup.tmp").unlink()

    def test_collision_does_not_delete_preexisting_file(self):
        prior = self.root / ".registry-write-probe-unit_collision.tmp"
        prior.write_bytes(b"existing bytes")
        with patch("director_v2.skill_governance.secrets.token_hex", return_value="unit_collision"):
            with self.assertRaisesRegex(ApprovalError, "approval_registry_not_trusted"):
                self.store._probe_registry()
        self.assertEqual(prior.read_bytes(), b"existing bytes")

    def prepare_approval(self):
        text = '---\nname: unit-skill\ndescription: unit data only\nversion: "1"\n---\nunit\n'
        result = self.cap.manage("write", "unit-skill", text)
        record = {
            "protocol": "director-skill-approval-v1", "approval_id": "a" * 32,
            "decision": "approved", "approved_by": "project-owner", "skill_id": "managed:unit-skill",
            "skill_sha256": result["sha256"], "skill_version": result["version"],
            "approved_at": "2000-01-01T00:00:00+00:00", "scope": {"action": "enable", "sessions": "all"},
            "conflict_review": {"status": "clear", "unresolved": [], "note": "Synthetic record, not production approval"},
            "files": {"SKILL.md": result["sha256"]},
        }
        path = self.root / ("a" * 32 + ".json")
        path.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")
        return result, path

    def test_enable_rejects_full_valid_record_in_writable_registry(self):
        result, path = self.prepare_approval()
        before = path.read_bytes()
        with self.assertRaisesRegex(ApprovalError, "approval_registry_not_trusted"):
            self.cap.manage("enable", "unit-skill", expected_sha256=result["sha256"], approval_id="a" * 32)
        self.assertEqual(path.read_bytes(), before)
        self.assertFalse(self.cap.listing()[0]["enabled"])

    def test_listing_and_both_read_paths_recheck_probe(self):
        result, path = self.prepare_approval()
        with patch("director_v2.skill_governance.os.open", side_effect=self.deny_probe):
            self.assertTrue(self.cap.manage("enable", "unit-skill", expected_sha256=result["sha256"], approval_id="a" * 32)["enabled"])
            self.assertTrue(self.cap.call("s", "skills_read", {"id": "managed:unit-skill"})["enabled"])
        # Simulated ACL is now absent: the unchanged flag/record cannot bypass it.
        entry = self.cap.listing()[0]
        self.assertFalse(entry["enabled"])
        self.assertEqual(entry["approval_status"], "approval_registry_not_trusted")
        for name, args in (("skills_read", {"id": entry["id"]}), ("read_file", {"path": entry["path"]})):
            with self.subTest(name=name), self.assertRaisesRegex(ApprovalError, "approval_registry_not_trusted"):
                self.cap.call("s", name, args)
        self.assertEqual({p.name for p in self.root.iterdir()}, {path.name})


if __name__ == "__main__":
    unittest.main()
