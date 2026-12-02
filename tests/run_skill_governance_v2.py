"""Run unchanged v1 G06 tests under a scoped kernel-denial simulation.

Only v1 format/logic tests use this mock. New v2 branch tests use actual temp
creation and their own targeted mocks. This driver never represents a real ACL
deployment or A's original boundary probe, which must be verified separately.
"""
import errno
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

project = Path(__file__).resolve().parents[1]
sys.dont_write_bytecode = True
sys.path.insert(0, str(project))
sys.path.insert(0, str(project / "tests"))


def legacy_kernel_denial(real_open):
    def deny(path, flags, mode=0o777, **kwargs):
        target = Path(path)
        if target.name.startswith(".registry-write-probe-") and target.parent.name == "director-skill-approvals":
            if not flags & os.O_CREAT or not flags & os.O_EXCL:
                raise AssertionError("Probe must exclusively create a random new file")
            raise PermissionError(errno.EACCES, "Unit-only simulated OS isolation", str(path))
        return real_open(path, flags, mode, **kwargs)
    return deny


class LegacyG06Suite(unittest.TestSuite):
    def run(self, result, debug=False):
        with patch("director_v2.skill_governance.os.open", side_effect=legacy_kernel_denial(os.open)):
            return super().run(result, debug)


def suite():
    loader = unittest.TestLoader()
    legacy = loader.discover(str(project / "tests"), pattern="test_skill_governance.py")
    return unittest.TestSuite([
        LegacyG06Suite(legacy),
        loader.discover(str(project / "tests"), pattern="test_skill_registry_probe.py"),
        loader.discover(str(project / "tests"), pattern="test_evidence_contract.py"),
    ])


if __name__ == "__main__":
    outcome = unittest.TextTestRunner(verbosity=2).run(suite())
    sys.exit(0 if outcome.wasSuccessful() else 1)
