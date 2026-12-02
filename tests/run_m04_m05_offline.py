"""Reuse M02's approved 263-test runner and isolation; append M04/M05 tests."""
import argparse
from pathlib import Path
import runpy
import sys
from unittest.mock import patch


def main():
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--dependency-root", type=Path)
    options, _ = parser.parse_known_args()
    sys.dont_write_bytecode = True
    if options.dependency_root:
        sys.path.insert(0, str(options.dependency_root.resolve()))
    import pytest
    existing = Path(__file__).with_name("run_m02_offline.py")
    original = pytest.main
    def include_batch(args):
        return original(args + [str(existing.with_name(name)) for name in
                               ("test_voice_studio_adapter.py", "test_asr_evaluation.py")])
    runner = runpy.run_path(str(existing))
    with patch.object(pytest, "main", include_batch):
        return runner["main"]()


if __name__ == "__main__":
    raise SystemExit(main())
