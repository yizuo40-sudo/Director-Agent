"""Run specified pure/temporary-fixture tests under network/process denial.

No worker/media execution, no production connection. Third-party dependencies
must already be installed; --dependency-root only selects isolated test wheels.
"""
import argparse
import contextvars
import os
import pathlib
import platform
import shutil
import socket
import subprocess
import sys
import urllib.request
from unittest.mock import patch


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--dependency-root", type=pathlib.Path)
    parser.add_argument("--output", type=pathlib.Path, required=True)
    parser.add_argument("--temp", type=pathlib.Path, required=True)
    parser.add_argument("--native-fixtures", type=pathlib.Path,
                        help="Explicit offline Skill reference data; never a production approval")
    options = parser.parse_args()
    project = pathlib.Path(__file__).resolve().parents[1]
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(project))
    if options.dependency_root:
        dependencies = options.dependency_root.resolve()
        sys.path[:0] = [str(dependencies), str(dependencies / "win32"),
                       str(dependencies / "win32" / "lib"), str(dependencies / "Pythonwin")]
        dll_root = dependencies / "pywin32_system32"
        if dll_root.is_dir() and hasattr(os, "add_dll_directory"):
            dll_directory_handle = os.add_dll_directory(str(dll_root))
    if options.temp.exists():
        parser.error("Use a fresh temporary path; refusing pytest recursive cleanup of an existing directory")
    os.environ["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    import pytest
    waking = contextvars.ContextVar("stdlib_socketpair", default=False)
    def denied(*args, **kwargs):
        raise AssertionError("Offline guard: network/process execution denied")
    class DeniedPopen(subprocess.Popen):
        def __init__(self, *args, **kwargs):
            denied(*args, **kwargs)
    # Avoid Windows platform.py spawning 'ver' merely for pytest host metadata.
    host = platform.uname_result("Windows", "offline-test-host", "test-only", "test-only", "AMD64")
    real_connect, real_bind = socket.socket.connect, socket.socket.bind
    real_socketpair, real_copytree = socket.socketpair, shutil.copytree
    def guarded_connect(sock, address):
        if waking.get() and isinstance(address, tuple) and address[0] == "127.0.0.1":
            return real_connect(sock, address)
        return denied()
    def guarded_bind(sock, address):
        if waking.get() and address == ("127.0.0.1", 0):
            return real_bind(sock, address)
        return denied()
    def wake_socketpair(*args, **kwargs):
        # Windows stdlib asyncio's private self-wakeup pair only; no application
        # server or production endpoint is permitted. TCP port chosen by OS.
        token = waking.set(True)
        try:
            return real_socketpair(*args, **kwargs)
        finally:
            waking.reset(token)
    def fixture_copy(src, dst, *args, **kwargs):
        original = pathlib.Path(src).resolve()
        if options.native_fixtures and original.parent in {
                (project / "data" / "director-skills").resolve(), (project.parent / "handoff").resolve()}:
            candidate = options.native_fixtures.resolve() / original.name
            if candidate.is_dir():
                src = candidate
        return real_copytree(src, dst, *args, **kwargs)
    with patch.object(platform, "uname", return_value=host), \
         patch.object(socket.socket, "connect", guarded_connect), \
         patch.object(socket.socket, "connect_ex", denied), \
         patch.object(socket.socket, "bind", guarded_bind), \
         patch.object(socket.socket, "sendto", denied), \
         patch.object(subprocess, "Popen", DeniedPopen), \
         patch.object(urllib.request, "urlopen", denied), \
         patch.object(socket, "socketpair", wake_socketpair), \
         patch.object(shutil, "copytree", fixture_copy):
        args = ["-q", "-p", "no:cacheprovider", "--rootdir", str(project),
                "--basetemp", str(options.temp.resolve()), "--junitxml", str(options.output.resolve())]
        names = ["test_skill_governance.py", "test_skill_registry_probe.py", "test_evidence_contract.py",
                 "test_native_reliability.py", "test_inspection_receipts.py", "test_inspection_adapter.py"]
        return pytest.main(args + [str(project / "tests" / name) for name in names
                                  if (project / "tests" / name).is_file()])


if __name__ == "__main__":
    raise SystemExit(main())
