"""Tests for v0.8-P2 Simulator `.ips` crash parsing, UDID scoping, baseline diff, PID probe, and fault logs."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from ios_autopilot.device import (
    DeviceError,
    crash_latest,
    crash_list,
    get_app_pid,
    list_crash_ids,
    new_crashes_since,
    sim_crash_latest,
    sim_crash_list,
    sim_fault_logs,
)
from ios_autopilot.models import DeviceInfo


SIM_A_UDID = "11111111-AAAA-4444-8888-111111111111"
SIM_B_UDID = "22222222-BBBB-4444-8888-222222222222"


def _write_ips(path: Path, header: dict, body: dict) -> Path:
    text = json.dumps(header) + "\n" + json.dumps(body, indent=2)
    path.write_text(text, encoding="utf-8")
    return path


def _make_sim_crash_ips(
    directory: Path,
    filename: str,
    *,
    udid: str,
    proc_name: str = "MyApp",
    bundle_id: str = "com.example.MyApp",
    pid: int = 41001,
    timestamp: str = "2026-12-31 12:00:00.00 +0800",
    exc_type: str = "EXC_BAD_ACCESS",
    exc_signal: str = "SIGSEGV",
    term_ns: str = "SIGNAL",
    term_code: int = 11,
    term_indicator: str = "Segmentation fault: 11",
    udid_location: str = "procPath",
) -> Path:
    header = {
        "app_name": proc_name,
        "timestamp": timestamp,
        "bundleID": bundle_id,
        "bug_type": "309",
        "platform": 7,
        "name": proc_name,
    }
    sim_path = (
        f"/Users/tester/Library/Developer/CoreSimulator/Devices/{udid}"
        f"/data/Containers/Bundle/Application/ABCD/{proc_name}.app/{proc_name}"
    )
    body: dict = {
        "captureTime": timestamp,
        "pid": pid,
        "procName": proc_name,
        "coalitionName": bundle_id,
        "exception": {
            "type": exc_type,
            "signal": exc_signal,
            "subtype": "KERN_INVALID_ADDRESS at 0x0000000000000000",
        },
        "termination": {
            "namespace": term_ns,
            "code": term_code,
            "indicator": term_indicator,
        },
        "asi": {"libswiftCore.dylib": ["Fatal error: Unexpectedly found nil"]},
        "faultingThread": 0,
        "threads": [
            {
                "frames": [
                    {"imageIndex": 0, "symbol": "MyViewController.boom()", "symbolLocation": 44},
                ]
            }
        ],
        "usedImages": [{"name": proc_name, "path": sim_path if udid_location == "usedImages" else "/usr/lib/dyld"}],
    }
    if udid_location == "procPath":
        body["procPath"] = sim_path
    elif udid_location == "coalitionName":
        body["coalitionName"] = f"com.apple.CoreSimulator.SimDevice.{udid}"
    return _write_ips(directory / filename, header, body)


# ---------------------------------------------------------------------------
# 1. Strict Multi-Simulator UDID Isolation (R1-5 / R2-5)
# ---------------------------------------------------------------------------


def test_sim_crash_list_strict_multi_simulator_and_host_isolation(tmp_path: Path) -> None:
    """Sim A, Sim B, and macOS host all crash as `MyApp` -> strictly scoped to target UDID."""
    _make_sim_crash_ips(
        tmp_path,
        "MyApp-2026-12-31-120001.ips",
        udid=SIM_A_UDID,
        pid=1001,
        timestamp="2026-12-31 12:00:01.00 +0800",
        exc_type="EXC_BAD_ACCESS",
        exc_signal="SIGSEGV",
    )
    _make_sim_crash_ips(
        tmp_path,
        "MyApp-2026-12-31-120002.ips",
        udid=SIM_B_UDID,
        pid=2002,
        timestamp="2026-12-31 12:00:02.00 +0800",
        exc_type="EXC_CRASH",
        exc_signal="SIGABRT",
    )
    # macOS host app with the exact same app name and bundle ID
    _write_ips(
        tmp_path / "MyApp-2026-12-31-120003.ips",
        {
            "app_name": "MyApp",
            "timestamp": "2026-12-31 12:00:03.00 +0800",
            "bundleID": "com.example.MyApp",
            "bug_type": "309",
            "platform": 1,
            "name": "MyApp",
        },
        {
            "captureTime": "2026-12-31 12:00:03.00 +0800",
            "pid": 3003,
            "procName": "MyApp",
            "procPath": "/Applications/MyApp.app/Contents/MacOS/MyApp",
            "exception": {"type": "EXC_BAD_ACCESS", "signal": "SIGSEGV"},
        },
    )

    sim_a_crashes = sim_crash_list(SIM_A_UDID, reports_dir=tmp_path)
    assert len(sim_a_crashes) == 1
    assert sim_a_crashes[0]["name"] == "MyApp-2026-12-31-120001.ips"
    assert sim_a_crashes[0]["pid"] == 1001
    assert sim_a_crashes[0]["crash_type"] == "crash"
    assert sim_a_crashes[0]["exception_type"] == "EXC_BAD_ACCESS (SIGSEGV)"

    sim_b_crashes = sim_crash_list(SIM_B_UDID, reports_dir=tmp_path)
    assert len(sim_b_crashes) == 1
    assert sim_b_crashes[0]["name"] == "MyApp-2026-12-31-120002.ips"
    assert sim_b_crashes[0]["pid"] == 2002
    assert sim_b_crashes[0]["exception_type"] == "EXC_CRASH (SIGABRT)"

    # Even if caller passes host PID or Sim B PID when querying Sim A, both must be rejected!
    assert len(sim_crash_list(SIM_A_UDID, pid=2002, reports_dir=tmp_path)) == 1
    assert len(sim_crash_list(SIM_A_UDID, pid=3003, reports_dir=tmp_path)) == 1


def test_sim_crash_list_matches_used_images_coalition_legacy_and_pid_fallback(tmp_path: Path) -> None:
    """UDID match via usedImages, coalitionName, legacy text, and explicit PID fallback."""
    _make_sim_crash_ips(
        tmp_path,
        "AppViaImages-2026-12-31-120001.ips",
        udid=SIM_A_UDID,
        proc_name="AppViaImages",
        timestamp="2026-12-31 12:00:01.00 +0800",
        udid_location="usedImages",
    )
    _make_sim_crash_ips(
        tmp_path,
        "AppViaCoalition-2026-12-31-120002.ips",
        udid=SIM_A_UDID,
        proc_name="AppViaCoalition",
        timestamp="2026-12-31 12:00:02.00 +0800",
        udid_location="coalitionName",
    )
    # Legacy plain-text .crash report
    (tmp_path / "LegacyApp-2026-12-31-120003.crash").write_text(
        "\n".join(
            [
                "Process:               LegacyApp [7777]",
                f"Path:                  /Users/tester/Library/Developer/CoreSimulator/Devices/{SIM_A_UDID}/data/LegacyApp.app/LegacyApp",
                "Identifier:            com.example.LegacyApp",
                "Date/Time:             2026-12-31 12:00:03.00 +0800",
                "Exception Type:        EXC_BREAKPOINT (SIGTRAP)",
                "Termination Reason:    Namespace SIGNAL, Code 5 Trace/BPT trap: 5",
            ]
        ),
        encoding="utf-8",
    )
    # Minimal simulator .ips lacking CoreSimulator path, matched ONLY when explicit pid=8888 is supplied
    (tmp_path / "NoPathApp-2026-12-31-120004.ips").write_text(
        json.dumps(
            {
                "procName": "NoPathApp",
                "bundleID": "com.example.NoPathApp",
                "pid": 8888,
                "captureTime": "2026-12-31 12:00:04.00 +0800",
                "exception": {"type": "EXC_CRASH", "signal": "SIGABRT"},
            }
        ),
        encoding="utf-8",
    )

    # Without pid: 3 UDID-matched reports (NoPathApp excluded)
    without_pid = sim_crash_list(SIM_A_UDID, reports_dir=tmp_path)
    assert [c["name"] for c in without_pid] == [
        "LegacyApp-2026-12-31-120003.crash",
        "AppViaCoalition-2026-12-31-120002.ips",
        "AppViaImages-2026-12-31-120001.ips",
    ]
    legacy = without_pid[0]
    assert legacy["process"] == "LegacyApp"
    assert legacy["bundle_id"] == "com.example.LegacyApp"
    assert legacy["pid"] == 7777
    assert legacy["crash_type"] == "crash"
    assert "EXC_BREAKPOINT" in legacy["exception_type"]
    assert "Trace/BPT trap" in legacy["termination_reason"]

    # With pid=8888: NoPathApp single-JSON report is also matched and sorted newest-first
    with_pid = sim_crash_list(SIM_A_UDID, pid=8888, reports_dir=tmp_path)
    assert len(with_pid) == 4
    assert with_pid[0]["name"] == "NoPathApp-2026-12-31-120004.ips"
    assert with_pid[0]["pid"] == 8888
    assert with_pid[0]["crash_type"] == "crash"


# ---------------------------------------------------------------------------
# 2. Shared Real-Crash vs Jetsam Classifier & Schema Parity
# ---------------------------------------------------------------------------


def test_sim_crash_classifier_real_crash_vs_jetsam_and_schema(tmp_path: Path) -> None:
    """Verify real crash vs JetsamEvent / memorystatus classification and full structured schema."""
    _make_sim_crash_ips(
        tmp_path,
        "MyApp-2026-12-31-120000.ips",
        udid=SIM_A_UDID,
        proc_name="MyApp",
        bundle_id="com.example.MyApp",
        pid=5001,
        timestamp="2026-12-31 12:00:00.00 +0800",
        exc_type="EXC_BAD_ACCESS",
        exc_signal="SIGSEGV",
    )
    # JetsamEvent report (bug_type 298 + largestProcess) scoped to Sim A
    _write_ips(
        tmp_path / "JetsamEvent-2026-12-31-120010.ips",
        {
            "bug_type": "298",
            "name": "JetsamEvent",
            "timestamp": "2026-12-31 12:00:10.00 +0800",
        },
        {
            "captureTime": "2026-12-31 12:00:10.00 +0800",
            "largestProcess": "MyApp",
            "procPath": f"/Users/tester/Library/Developer/CoreSimulator/Devices/{SIM_A_UDID}/data/MyApp.app/MyApp",
            "processes": [{"pid": 5002, "name": "MyApp"}],
        },
    )
    # App-named .ips killed by memorystatus/JETSAM namespace
    _write_ips(
        tmp_path / "MyApp-2026-12-31-120005.ips",
        {
            "app_name": "MyApp",
            "bundleID": "com.example.MyApp",
            "timestamp": "2026-12-31 12:00:05.00 +0800",
            "bug_type": "309",
        },
        {
            "captureTime": "2026-12-31 12:00:05.00 +0800",
            "pid": 5003,
            "procName": "MyApp",
            "procPath": f"/Users/tester/Library/Developer/CoreSimulator/Devices/{SIM_A_UDID}/data/MyApp.app/MyApp",
            "termination": {
                "namespace": "JETSAM",
                "indicator": "memorystatus per-process-limit",
            },
        },
    )

    entries = sim_crash_list(SIM_A_UDID, process="MyApp", reports_dir=tmp_path)
    assert len(entries) == 3
    # Sorted by timestamp descending (12:00:10 -> 12:00:05 -> 12:00:00)
    assert [e["name"] for e in entries] == [
        "JetsamEvent-2026-12-31-120010.ips",
        "MyApp-2026-12-31-120005.ips",
        "MyApp-2026-12-31-120000.ips",
    ]

    jetsam_evt, memstatus_evt, real_crash = entries
    assert jetsam_evt["crash_type"] == "jetsam"
    assert jetsam_evt["kind"] == "jetsam_oom"
    assert jetsam_evt["is_jetsam_oom"] is True
    assert "largestProcess=MyApp" in jetsam_evt["termination_reason"]

    assert memstatus_evt["crash_type"] == "jetsam"
    assert memstatus_evt["kind"] == "jetsam_oom"
    assert memstatus_evt["is_jetsam_oom"] is True
    assert "JETSAM" in memstatus_evt["termination_reason"]

    assert real_crash["crash_type"] == "crash"
    assert real_crash["kind"] == "app_crash"
    assert real_crash["is_jetsam_oom"] is False
    assert real_crash["exception_type"] == "EXC_BAD_ACCESS (SIGSEGV)"
    assert "Segmentation fault: 11" in real_crash["termination_reason"]
    assert any("MyViewController.boom()" in line for line in real_crash["summary_lines"])

    # Verify required structured schema keys exist on every entry
    required_keys = {
        "name",
        "path",
        "process",
        "bundle_id",
        "pid",
        "timestamp",
        "crash_type",
        "exception_type",
        "termination_reason",
        "summary_lines",
    }
    for entry in entries:
        assert required_keys.issubset(entry.keys())
        assert isinstance(entry["summary_lines"], list)
        assert len(entry["summary_lines"]) > 0

    # sim_crash_latest returns newest matching entry with full schema + excerpt
    latest = sim_crash_latest(SIM_A_UDID, process="MyApp", reports_dir=tmp_path)
    assert latest["ok"] is True
    assert latest["found"] is True
    assert latest["name"] == "JetsamEvent-2026-12-31-120010.ips"
    assert latest["crash_type"] == "jetsam"
    assert latest["is_jetsam_oom"] is True
    assert isinstance(latest["excerpt"], str) and len(latest["excerpt"]) > 0

    # Process filter mismatch & missing directory return empty/not-found cleanly
    assert sim_crash_list(SIM_A_UDID, process="NoSuchApp", reports_dir=tmp_path) == []
    not_found = sim_crash_latest(SIM_A_UDID, process="NoSuchApp", reports_dir=tmp_path)
    assert not_found["ok"] is True and not_found["found"] is False
    assert sim_crash_list(SIM_A_UDID, reports_dir=tmp_path / "does-not-exist") == []


# ---------------------------------------------------------------------------
# 3. Clock-Skew-Free Baseline Set-Diff (`list_crash_ids` + `new_crashes_since`)
# ---------------------------------------------------------------------------


def test_list_crash_ids_and_new_crashes_since_simulator_clock_skew_immune(tmp_path: Path) -> None:
    """Baseline set-diff detects newly added crashes regardless of skewed timestamps."""
    sim = DeviceInfo(udid=SIM_A_UDID, name="iPhone 17", kind="simulator", state="booted")

    # Pre-existing crash with a FAR FUTURE timestamp (2099)
    _make_sim_crash_ips(
        tmp_path,
        "MyApp-2099-01-01-000000.ips",
        udid=SIM_A_UDID,
        pid=100,
        timestamp="2099-01-01 00:00:00.00 +0000",
    )

    baseline = list_crash_ids(sim, process="MyApp", reports_dir=tmp_path)
    assert baseline == ["MyApp-2099-01-01-000000.ips"]
    assert new_crashes_since(sim, baseline, process="MyApp", reports_dir=tmp_path) == []

    # New crash arrives with a PAST timestamp (2020) -> clock-based filtering would MISS this,
    # but set-diff catches it cleanly!
    _make_sim_crash_ips(
        tmp_path,
        "MyApp-2020-01-01-000000.ips",
        udid=SIM_A_UDID,
        pid=101,
        timestamp="2020-01-01 00:00:00.00 +0000",
        exc_type="EXC_CRASH",
        exc_signal="SIGABRT",
    )
    # Also add a crash on Sim B -> must NOT be reported for Sim A
    _make_sim_crash_ips(
        tmp_path,
        "MyApp-2026-12-31-120099.ips",
        udid=SIM_B_UDID,
        pid=202,
        timestamp="2026-12-31 12:00:99.00 +0000",
    )

    fresh = new_crashes_since(sim, baseline, process="MyApp", reports_dir=tmp_path)
    assert len(fresh) == 1
    assert fresh[0]["name"] == "MyApp-2020-01-01-000000.ips"
    assert fresh[0]["crash_type"] == "crash"
    assert fresh[0]["exception_type"] == "EXC_CRASH (SIGABRT)"


def test_list_crash_ids_and_new_crashes_since_physical(monkeypatch: pytest.MonkeyPatch) -> None:
    """Physical device baseline snapshot + pull/parse of newly arrived crash only."""
    phys = DeviceInfo(udid="00008140-0011223344556677", name="iPhone", kind="physical", state="connected")
    remote_files = ["MyApp-2026-12-31-110000.ips"]
    pulled_paths: list[str] = []

    new_ips_content = (
        json.dumps(
            {
                "app_name": "MyApp",
                "bundleID": "com.example.MyApp",
                "bug_type": "309",
                "timestamp": "2026-12-31 11:05:00.00 +0800",
            }
        )
        + "\n"
        + json.dumps(
            {
                "procName": "MyApp",
                "pid": 6123,
                "captureTime": "2026-12-31 11:05:00.00 +0800",
                "exception": {"type": "EXC_BAD_ACCESS", "signal": "SIGSEGV"},
                "termination": {"namespace": "SIGNAL", "code": 11, "indicator": "Segmentation fault: 11"},
            }
        )
    )

    def fake_run(cmd, timeout=25.0, check=False):
        if "ls" in cmd:
            return subprocess.CompletedProcess(cmd, 0, "\n".join(remote_files), "")
        if "pull" in cmd:
            out_dir = Path(cmd[-2])
            target = cmd[-1]
            pulled_paths.append(target)
            (out_dir / Path(target).name).write_text(new_ips_content, encoding="utf-8")
            return subprocess.CompletedProcess(cmd, 0, "", "")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr("ios_autopilot.device.pymobiledevice3_cmd", lambda: ["pymobiledevice3"])
    monkeypatch.setattr("ios_autopilot.device.run_cmd", fake_run)

    baseline = list_crash_ids(phys, process="MyApp")
    assert baseline == ["MyApp-2026-12-31-110000.ips"]

    # New crash appears on device
    remote_files.append("MyApp-2026-12-31-110500.ips")
    fresh = new_crashes_since(phys, baseline, process="MyApp")
    assert len(fresh) == 1
    assert pulled_paths == ["MyApp-2026-12-31-110500.ips"]
    assert fresh[0]["name"] == "MyApp-2026-12-31-110500.ips"
    assert fresh[0]["pid"] == 6123
    assert fresh[0]["bundle_id"] == "com.example.MyApp"
    assert fresh[0]["crash_type"] == "crash"
    assert fresh[0]["exception_type"] == "EXC_BAD_ACCESS (SIGSEGV)"

    # Physical crash_list and crash_latest share the exact same structured schema
    listed = crash_list(phys.udid, limit=5)
    assert len(listed) == 2
    assert listed[0]["crash_type"] == "crash"
    latest = crash_latest(phys.udid, process="MyApp")
    assert latest["found"] is True
    assert latest["crash_type"] == "crash"
    assert latest["pid"] == 6123
    assert latest["exception_type"] == "EXC_BAD_ACCESS (SIGSEGV)"
    assert isinstance(latest["summary_lines"], list) and latest["summary_lines"]


def test_list_crash_ids_graceful_empty_on_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """`list_crash_ids` must never raise even if pymobiledevice3 is missing or fails."""
    phys = DeviceInfo(udid="00008140-0011223344556677", name="iPhone", kind="physical", state="connected")
    monkeypatch.setattr("ios_autopilot.device.pymobiledevice3_cmd", lambda: None)
    assert list_crash_ids(phys) == []
    assert new_crashes_since(phys, []) == []


# ---------------------------------------------------------------------------
# 4. Lightweight App PID Probe (`get_app_pid`)
# ---------------------------------------------------------------------------


def test_get_app_pid_simulator_launchctl_running_and_stopped(monkeypatch: pytest.MonkeyPatch) -> None:
    sim = DeviceInfo(udid=SIM_A_UDID, name="iPhone 17", kind="simulator", state="booted")
    seen_cmds: list[list[str]] = []

    launchctl_output = "\n".join(
        [
            "PID\tStatus\tLabel",
            "-\t0\tcom.apple.SafariViewService",
            "-\t0\tUIKitApplication:com.example.MyApp[old1][rb-legacy]",
            "43210\t0\tUIKitApplication:com.example.MyApp[new2][rb-legacy]",
            "-\t0\tUIKitApplication:com.example.StoppedApp[abcd][rb-legacy]",
            "99999\t0\tUIKitApplication:com.example.StoppedAppExtension[ef01][rb-legacy]",
            "55123\t0\tcom.custom.service.CustomBinaryName",
        ]
    )

    def fake_run(cmd, timeout=10.0, check=False):
        seen_cmds.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, launchctl_output, "")

    monkeypatch.setattr("ios_autopilot.device.find_executable", lambda name: "/usr/bin/xcrun" if name == "xcrun" else None)
    monkeypatch.setattr("ios_autopilot.device.resolve_bundle_executable", lambda d, b: "MyAppExec" if "MyApp" in b else "CustomBinaryName")
    monkeypatch.setattr("ios_autopilot.device.run_cmd", fake_run)

    # Running app (ignores stale '-' entry and picks active PID 43210)
    assert get_app_pid(sim, "com.example.MyApp") == 43210
    assert seen_cmds[-1] == ["/usr/bin/xcrun", "simctl", "spawn", SIM_A_UDID, "launchctl", "list"]

    # Stopped app ('-'): must NOT falsely pick StoppedAppExtension's PID 99999
    assert get_app_pid(sim, "com.example.StoppedApp") is None

    # Fallback match via executable name when bundle_id isn't in launchctl label
    assert get_app_pid(sim, "com.example.AliasApp", executable="CustomBinaryName") == 55123

    # Unknown app not in list
    assert get_app_pid(sim, "com.example.NotRunning", executable="NotRunning") is None


def test_get_app_pid_physical_pmd3_pgrep(monkeypatch: pytest.MonkeyPatch) -> None:
    phys = DeviceInfo(udid="00008140-0011223344556677", name="iPhone", kind="physical", state="connected")
    seen_cmds: list[list[str]] = []
    stdout_box = {"text": "\x1b[32m9100 MyAppWidget\x1b[0m\n4821 MyApp\n", "rc": 0}

    def fake_run(cmd, timeout=10.0, check=False):
        seen_cmds.append(list(cmd))
        return subprocess.CompletedProcess(cmd, stdout_box["rc"], stdout_box["text"], "")

    monkeypatch.setattr("ios_autopilot.device.pymobiledevice3_cmd", lambda: ["pymobiledevice3"])
    monkeypatch.setattr("ios_autopilot.device.resolve_bundle_executable", lambda d, b: "MyApp")
    monkeypatch.setattr("ios_autopilot.device.run_cmd", fake_run)

    # Prefers exact executable name match (4821 MyApp) over prefix match (9100 MyAppWidget)
    assert get_app_pid(phys, "com.example.MyApp") == 4821
    assert seen_cmds[-1] == ["pymobiledevice3", "processes", "pgrep", "--udid", phys.udid, "MyApp"]

    # Plain single integer output
    stdout_box["text"] = "7777\n"
    assert get_app_pid(phys, "com.example.MyApp", executable="MyApp") == 7777

    # Not running (empty output)
    stdout_box["text"] = ""
    assert get_app_pid(phys, "com.example.MyApp", executable="MyApp") is None

    # Non-zero exit code
    stdout_box["text"] = "4821 MyApp\n"
    stdout_box["rc"] = 1
    assert get_app_pid(phys, "com.example.MyApp", executable="MyApp") is None

    # pmd3 unavailable -> None cleanly
    monkeypatch.setattr("ios_autopilot.device.pymobiledevice3_cmd", lambda: None)
    assert get_app_pid(phys, "com.example.MyApp", executable="MyApp") is None


def test_get_app_pid_resolve_executable_fallback_to_last_segment(monkeypatch: pytest.MonkeyPatch) -> None:
    phys = DeviceInfo(udid="00008140-0011223344556677", name="iPhone", kind="physical", state="connected")
    seen_cmds: list[list[str]] = []

    def fail_resolve(d, b):
        raise DeviceError("cannot inspect app")

    def fake_run(cmd, timeout=10.0, check=False):
        seen_cmds.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, "3333 FallbackTarget\n", "")

    monkeypatch.setattr("ios_autopilot.device.pymobiledevice3_cmd", lambda: ["pymobiledevice3"])
    monkeypatch.setattr("ios_autopilot.device.resolve_bundle_executable", fail_resolve)
    monkeypatch.setattr("ios_autopilot.device.run_cmd", fake_run)

    assert get_app_pid(phys, "com.example.FallbackTarget") == 3333
    assert seen_cmds[-1] == ["pymobiledevice3", "processes", "pgrep", "--udid", phys.udid, "FallbackTarget"]


# ---------------------------------------------------------------------------
# 5. Simulator Fault Log Helper (`sim_fault_logs`)
# ---------------------------------------------------------------------------


def test_sim_fault_logs_predicate_filtering_and_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    seen_cmds: list[list[str]] = []
    raw_log = "\n".join(
        [
            'Filtering the log data using "process == "MyApp" AND messageType == fault"',
            "Skipping info and debug messages, pass --info and/or --debug to include.",
            "Timestamp               Ty Process[PID:TID]",
            "2026-12-31 12:00:01.000 F  MyApp[1234:1] Fault line 1",
            "2026-12-31 12:00:02.000 F  MyApp[1234:1] Fault line 2",
            "2026-12-31 12:00:03.000 F  MyApp[1234:1] Fault line 3",
        ]
    )

    def fake_run(cmd, timeout=15.0, check=False):
        seen_cmds.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, raw_log, "")

    monkeypatch.setattr("ios_autopilot.device.find_executable", lambda name: "/usr/bin/xcrun" if name == "xcrun" else None)
    monkeypatch.setattr("ios_autopilot.device.run_cmd", fake_run)

    lines = sim_fault_logs(SIM_A_UDID, "MyApp", last="30s", limit=2)
    assert seen_cmds[-1] == [
        "/usr/bin/xcrun",
        "simctl",
        "spawn",
        SIM_A_UDID,
        "log",
        "show",
        "--last",
        "30s",
        "--style",
        "compact",
        "--predicate",
        'process == "MyApp" AND messageType == fault',
    ]
    assert lines == [
        "2026-12-31 12:00:02.000 F  MyApp[1234:1] Fault line 2",
        "2026-12-31 12:00:03.000 F  MyApp[1234:1] Fault line 3",
    ]

    # Graceful empty list on failure or blank executable
    monkeypatch.setattr("ios_autopilot.device.run_cmd", lambda *a, **kw: subprocess.CompletedProcess([], 1, "", "err"))
    assert sim_fault_logs(SIM_A_UDID, "MyApp") == []
    assert sim_fault_logs(SIM_A_UDID, "   ") == []
