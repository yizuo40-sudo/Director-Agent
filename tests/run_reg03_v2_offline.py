"""Keep the v1 runner and every old test intact; append long-path tests."""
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
    existing = Path(__file__).with_name("run_reg03_offline.py")
    original = pytest.main
    def include_revision(args):
        return original(args + [str(existing.with_name("test_rejection_guard_long_paths.py"))])
    runner = runpy.run_path(str(existing))
    with patch.object(pytest, "main", include_revision):
        return runner["main"]()


if __name__ == "__main__":
    raise SystemExit(main())
