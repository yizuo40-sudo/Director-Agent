"""Real Windows long-path IO, not mocked MAX_PATH success or registry changes."""
import asyncio
import json
import os
from pathlib import Path
import sys

import pytest
from director_v2.rejection_guard import RejectionGuard, _extended_windows_path, _io_path, digest, encoded
from test_rejection_guard import Dispatch, archive_cap, call, outcome, scope


def home_at_length(tmp_path, length, marker="deep"):
    home = tmp_path / "io-home"
    assert len(str(home)) < length
    while len(str(home)) < length:
        remaining = length - len(str(home))
        if remaining == 1:
            home = home.with_name(home.name + "p")
        else:
            component = (marker + "_" + "p"*48)[:min(48, remaining-1)]
            home /= component
    assert len(str(home)) == length
    assert tmp_path in home.parents
    return home


def long_paths_setting():
    if os.name != "nt":
        return {"status": "not_windows"}
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\FileSystem",
                           access=winreg.KEY_READ) as key:
            value, kind = winreg.QueryValueEx(key, "LongPathsEnabled")
        return {"status": "read_only", "value": value, "kind": kind}
    except OSError as exc:
        return {"status": "unknown", "error": type(exc).__name__}


@pytest.mark.parametrize("home_length,marker", [(230,"deep"), (260,"deep"), (360,"电影_🎬"), (1024,"deep")])
def test_full_chain_real_io_beyond_260(tmp_path, monkeypatch, home_length, marker):
    home = home_at_length(tmp_path, home_length, marker)
    cap = archive_cap(home)
    before = long_paths_setting()
    control = {"attempt": "v1 unextended native archive at this home"}
    try:
        cap.archive_result("plain-control", "plain", '{"control":true}')
        control.update(status="succeeded_in_this_OS_environment")
    except OSError as exc:
        control.update(status="failed", winerror=getattr(exc,"winerror",None), errno=exc.errno)
    atomic = cap.atomic; atomic_paths = []
    def traced(path, text):
        atomic_paths.append(str(path))
        return atomic(path, text)
    monkeypatch.setattr(cap, "atomic", traced)
    guard = RejectionGuard(cap, scope(f"long-{home_length}")); dispatch = Dispatch()
    async def exercise():
        results = [await outcome(guard, call(i), dispatch) for i in range(5)]
        restarted = RejectionGuard(cap, scope(f"long-{home_length}"))
        results.append(await outcome(restarted, call(99), dispatch))
        return results
    results = asyncio.run(exercise())
    assert dispatch.calls == 3, results
    assert results[2]["frozen"]
    assert all(r["executed"] is False for r in results[3:])
    evidence = results[2]["run_evidence"]
    assert len(evidence["path"]) >= 260
    raw = _io_path(evidence["path"]).read_text(encoding="utf-8")
    assert digest(raw) == evidence["sha256"]
    assert json.loads(raw) == results[2]["gap_report"]
    assert results[-1]["run_evidence"] == evidence
    record_root = _io_path(cap.record_root("session"))
    state_paths = sorted(record_root.glob(digest(guard.archive_key)[:8]+"-*.json"))
    assert len(state_paths) == 6
    snapshots = [json.loads(p.read_text(encoding="utf-8")) for p in state_paths]
    assert sorted(x["sequence"] for x in snapshots) == list(range(1,7))
    assert len(list(record_root.glob("guard-lock-*.lock"))) == 1
    assert not list(record_root.glob(".director-*.tmp"))
    assert len(atomic_paths) == 7
    if os.name == "nt":
        assert all(p.startswith("\\\\?\\") for p in atomic_paths)
    assert long_paths_setting() == before
    report = results[2]["gap_report"]
    assert report["quality"] == "unknown" and not report["contract_check"]["reusable"]
    proof = {"platform": sys.platform, "python": sys.version, "real_filesystem_IO": True,
             "home_path": str(home), "home_chars": len(str(home)),
             "home_utf16_units": len(str(home).encode("utf-16-le"))//2,
             "report_path": evidence["path"], "report_path_chars": len(evidence["path"]),
             "state_path_chars": [len(str(cap.record_root("session")/p.name)) for p in state_paths],
             "native_atomic_calls": len(atomic_paths), "temporary_files_remaining": 0,
             "lock_file_exists": True, "dispatched": dispatch.calls,
             "fourth_fifth_and_restarted_sixth_executed": False,
             "report_sha256_matches": True, "state_chain_sequences": list(range(1,7)),
             "quality": report["quality"], "M00_reusable": report["contract_check"]["reusable"],
             "long_paths_setting_before": before, "long_paths_setting_after": long_paths_setting(),
             "v1_unextended_archive_control": control}
    (tmp_path/"long_path_proof.json").write_text(json.dumps(proof,ensure_ascii=False,indent=2),encoding="utf-8")


@pytest.mark.parametrize("spelling,expected", [
    (r"C:\one\two\..\three", r"\\?\C:\one\three"),
    (r"\\server\share\one\..\two", r"\\?\UNC\server\share\two"),
    (r"\\?\C:\already\prefixed", r"\\?\C:\already\prefixed"),
    (r"\\?\UNC\server\share\already", r"\\?\UNC\server\share\already"),
    ("C:/one/two", r"\\?\C:\one\two"),
])
def test_pure_drive_unc_and_existing_prefix_conversion(spelling, expected):
    # UNC is spelling-only; never connect to a share or use it for filesystem IO.
    assert _extended_windows_path(spelling) == expected
    assert _extended_windows_path(expected) == expected


def test_long_path_freeze_survives_success_change_and_return(tmp_path):
    cap = archive_cap(home_at_length(tmp_path, 360)); guard = RejectionGuard(cap, scope())
    refused = Dispatch()
    async def exercise():
        for i in range(3): await outcome(guard, call(i), refused)
        assert (await outcome(guard, call(4, {"id":"another"}), Dispatch({"ok":True})))["ok"]
        return await outcome(RejectionGuard(cap, scope()), call("changed-id"), refused)
    result = asyncio.run(exercise())
    assert refused.calls == 3 and result["executed"] is False


@pytest.mark.parametrize("ambiguous", [{"accepted":False,"error":"timeout"},
                                       {"accepted":False,"error":"x","status":"unknown"}])
def test_long_path_ambiguous_outcomes_do_not_freeze(tmp_path, ambiguous):
    guard = RejectionGuard(archive_cap(home_at_length(tmp_path, 360)), scope()); dispatch = Dispatch(ambiguous)
    async def exercise():
        for i in range(4):
            result = await outcome(guard, call(i), dispatch)
            assert result == ambiguous
    asyncio.run(exercise())
    assert dispatch.calls == 4 and not guard.state["streaks"] and not guard.state["frozen"]


def test_long_path_real_lock_contention_not_a_refusal(tmp_path):
    cap = archive_cap(home_at_length(tmp_path,360)); one = RejectionGuard(cap, scope()); two = RejectionGuard(cap,scope())
    dispatch = Dispatch()
    async def exercise():
        with one._process_lock() as acquired:
            assert acquired
            busy = await two.execute(call(),dispatch)
            assert busy["deferred"] and busy["executed"] is False
        return await outcome(two,call(2),dispatch)
    assert asyncio.run(exercise())["error"].startswith("ApprovalError:")
    assert dispatch.calls == 1


def test_long_path_cancelled_dispatch_restores_as_unknown(tmp_path):
    cap = archive_cap(home_at_length(tmp_path,360)); dispatch = Dispatch(asyncio.CancelledError())
    async def exercise():
        guard = RejectionGuard(cap,scope())
        with pytest.raises(asyncio.CancelledError): await guard.execute(call(),dispatch)
        return await RejectionGuard(cap,scope()).execute(call(99),dispatch)
    result = asyncio.run(exercise())
    assert dispatch.calls == 1 and result["unknown"] and result["executed"] is False


def test_long_path_corrupt_chain_still_fails_closed(tmp_path):
    cap = archive_cap(home_at_length(tmp_path,360)); guard = RejectionGuard(cap,scope()); dispatch=Dispatch()
    async def exercise():
        await outcome(guard,call(),dispatch)
        paths = list(_io_path(cap.record_root("session")).glob(digest(guard.archive_key)[:8]+"-*.json"))
        paths[0].write_text("corrupt",encoding="utf-8")
        return await RejectionGuard(cap,scope()).execute(call(9),dispatch)
    result = asyncio.run(exercise())
    assert dispatch.calls == 1 and result["error"] == "rejection_guard_state_unavailable"


def test_short_archive_receipt_and_contents_match_native_v1(tmp_path):
    cap=archive_cap(tmp_path);guard=RejectionGuard(cap,scope())
    expected=cap.archive_result("session","comparison",encoded({"x":"合成"}))
    actual=guard._archive("session","comparison",encoded({"x":"合成"}))
    assert actual == expected
    assert Path(expected["path"]).read_bytes() == _io_path(actual["path"]).read_bytes()


def test_long_path_no_prefix_when_using_non_windows_io_policy(tmp_path,monkeypatch):
    # Exercise the pure non-Windows branch without patching os.name globally,
    # which would change pathlib classes and unrelated standard-library behavior.
    import director_v2.rejection_guard as module
    monkeypatch.setattr(module,"os",type("NonWindows",(),{"name":"posix"}))
    assert module._io_path(tmp_path) == tmp_path
