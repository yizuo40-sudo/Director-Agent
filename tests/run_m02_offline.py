"""Reuse the approved M01/M07 offline guard and 175-test list, append M02."""
import argparse
from pathlib import Path
import runpy
import sys
from unittest.mock import patch


def main():
    selector = argparse.ArgumentParser(add_help=False)
    selector.add_argument("--dependency-root", type=Path)
    options, _ = selector.parse_known_args()
    sys.dont_write_bytecode = True
    if options.dependency_root:
        sys.path.insert(0, str(options.dependency_root.resolve()))
    import pytest
    existing = Path(__file__).with_name("run_m01_m07_offline.py")
    original_main = pytest.main
    def include_m02(args):
        return original_main(args + [str(existing.with_name("test_blind_package.py"))])
    runner = runpy.run_path(str(existing))
    with patch.object(pytest, "main", include_m02):
        return runner["main"]()


if __name__ == "__main__":
    raise SystemExit(main())
