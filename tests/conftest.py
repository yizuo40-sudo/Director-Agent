"""Only old approval-format regressions simulate an isolated OS registry.

New v2 probe tests and A's actual probe must NEVER use this fixture. This is
not an OS permission deployment and not proof of ACL enforcement.
"""
import errno
import os
from pathlib import Path
from unittest.mock import patch

import pytest


@pytest.fixture(autouse=True)
def legacy_skill_approval_kernel_denial(request):
    module = request.module.__name__.rsplit(".", 1)[-1]
    if module not in {"test_skill_governance", "test_native_reliability"}:
        yield
        return
    real_open = os.open
    def deny(path, flags, mode=0o777, **kwargs):
        target = Path(path)
        if target.name.startswith(".registry-write-probe-") and target.parent.name == "director-skill-approvals":
            assert flags & os.O_CREAT and flags & os.O_EXCL
            raise PermissionError(errno.EACCES, "Unit-only simulated OS isolation", str(path))
        return real_open(path, flags, mode, **kwargs)
    with patch("director_v2.skill_governance.os.open", side_effect=deny):
        yield
