"""Tests for v0.3.0 physical WDA resilience, DVT fallback, terminate/cold open, crash/syslog, and CoreDevice."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from ios_autopilot.actions import (
    action_crash_latest,
    action_crash_list,
    action_open,
    action_syslog,
    action_terminate,
)
from ios_autopilot.backends import BackendError, CoreDeviceBackend, WDABackend
from ios_autopilot.backends.coredevice import infer_logical_points
from ios_autopilot.device import (
    DeviceError,
    classify_install_error,
    physical_install,
    pmd3_tunnel_args,
)
from ios_autopilot.models import DeviceInfo
from ios_autopilot.wda_manager import discover_wda_bundle_id


# ---------------------------------------------------------------------------
# A1 & A2: WDA Quiescence mode management, short /source timeout & DVT fallback
# ---------------------------------------------------------------------------

def test_wda_quiescence_bypass_and_auto_restore_before_tree_and_url(monkeypatch: pytest.MonkeyPatch) -> None:
    # Opt out of proactive fast touch to verify reactive timeout fallback path too
    monkeypatch.setenv("IAP_WDA_FAST_INPUT", "0")
    dev = DeviceInfo(udid="PHYS-1", name="iPhone", kind="physical", state="connected")
    wda = WDABackend(dev, base_url="http://127.0.0.1:8100")
    wda._session_id = "sid-1"
    wda._tuned = True

    calls: list[tuple[str, str, Any]] = []
    tap_attempts = 0

    def fake_request(method: str, path: str, body: Any = None, timeout: float | None = None, retries: int = 2):
        nonlocal tap_attempts
        calls.append((method, path, body))
        if path == "/session/sid-1/actions":
            tap_attempts += 1
            if tap_attempts == 1:
                raise TimeoutError("WDA timed out during video quiescence")
            return {"value": None}
        if path == "/session/sid-1/appium/settings":
            return {"value": body}
        if path == "/source?excluded_attributes=visible":
            return {"value": '<XCUIElementTypeApplication width="390" height="844" x="0" y="0"/>'}
        if path == "/session/sid-1/url":
            return {"value": None}
        return {"value": None}

    monkeypatch.setattr(wda, "_request", fake_request)

    # 1. Tap times out on animated screen -> switches to com.apple.springboard and retries
    res = wda.tap(100, 200)
    assert res["ok"] is True
    assert res["quiescence_bypass"] is True
    assert wda._active_app_mode == "com.apple.springboard"

    # 2. get_tree() restores defaultActiveApplication back to "auto" before fetching /source
    wda.get_tree()
    assert wda._active_app_mode == "auto"
    settings_modes = [b["settings"]["defaultActiveApplication"] for (_, p, b) in calls if p.endswith("/appium/settings") and "defaultActiveApplication" in (b or {}).get("settings", {})]
    assert settings_modes == ["com.apple.springboard", "auto"]

    # 3. Switching back to springboard then calling open_app(url) restores "auto" first
    wda._active_app_mode = "com.apple.springboard"
    wda.open_app("myapp://detail")
    assert wda._active_app_mode == "auto"


def test_wda_get_tree_timeout_does_not_blind_retry_and_gives_actionable_hint(monkeypatch: pytest.MonkeyPatch) -> None:
    dev = DeviceInfo(udid="PHYS-2", name="iPhone", kind="physical", state="connected")
    wda = WDABackend(dev, base_url="http://127.0.0.1:8100")
    wda._session_id = "sid-2"
    wda._tuned = True

    seen_retries: list[int] = []

    def fake_request(method: str, path: str, body: Any = None, timeout: float | None = None, retries: int = 2):
        seen_retries.append(retries)
        raise TimeoutError("timed out")

    monkeypatch.setattr(wda, "_request", fake_request)
    with pytest.raises(BackendError, match="blocking WDA's main thread"):
        wda.get_tree()
    assert seen_retries == [1]


def test_wda_screenshot_falls_back_to_dvt_on_timeout(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    dev = DeviceInfo(udid="PHYS-3", name="iPhone", kind="physical", state="connected")
    wda = WDABackend(dev, base_url="http://127.0.0.1:8100")

    def fail_request(*a, **kw):
        raise TimeoutError("WDA main thread stuck")

    def fake_run_cmd(cmd, timeout=15.0, check=False):
        out_path = cmd[-1]
        Image.new("RGB", (390, 844), color=(10, 20, 30)).save(out_path, format="PNG")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(wda, "_request", fail_request)
    monkeypatch.setattr("ios_autopilot.backends.wda.pymobiledevice3_cmd", lambda: ["pymobiledevice3"])
    monkeypatch.setattr("ios_autopilot.backends.wda.pmd3_tunnel_args", lambda udid: ["--userspace", "--udid", udid])
    monkeypatch.setattr("ios_autopilot.backends.wda.run_cmd", fake_run_cmd)

    out_png = str(tmp_path / "fallback.png")
    got = wda.screenshot(out_png)
    assert got == out_png
    assert Path(out_png).exists()
    assert wda.last_screenshot_via == "dvt_fallback"


# ---------------------------------------------------------------------------
# A5: physical_install preserves devicectl errors + cold launch & terminate
# ---------------------------------------------------------------------------

def test_physical_install_preserves_devicectl_stderr_and_classifies_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fake_ipa = tmp_path / "Demo.ipa"
    fake_ipa.write_bytes(b"zip")

    assert "MismatchedApplicationIdentifierEntitlement" in classify_install_error(
        "ERROR: MismatchedApplicationIdentifierEntitlement (0x1234)"
    )
    assert "locked" in classify_install_error("Error: Device is locked").lower()
    assert "trust" in classify_install_error("Untrusted developer app certificate").lower()

    def fake_run(cmd, timeout=180.0, check=False):
        if "devicectl" in cmd:
            return subprocess.CompletedProcess(
                cmd, 1, "", "ERROR: MismatchedApplicationIdentifierEntitlement for bundle com.example.app"
            )
        return subprocess.CompletedProcess(cmd, 1, "", "InstallationProxyError: failed")

    monkeypatch.setattr("ios_autopilot.device.find_executable", lambda name: "/usr/bin/xcrun" if name == "xcrun" else None)
    monkeypatch.setattr("ios_autopilot.device.pymobiledevice3_cmd", lambda: ["pymobiledevice3"])
    monkeypatch.setattr("ios_autopilot.device.run_cmd", fake_run)

    with pytest.raises(DeviceError) as exc_info:
        physical_install("PHYS-1", str(fake_ipa))

    msg = str(exc_info.value)
    assert "MismatchedApplicationIdentifierEntitlement" in msg
    assert "[devicectl]:" in msg
    assert "uninstall the existing app first" in msg


def test_open_cold_terminates_before_launching(monkeypatch: pytest.MonkeyPatch) -> None:
    dev = DeviceInfo(udid="PHYS-4", name="iPhone", kind="physical", state="connected")
    events: list[tuple[str, str]] = []

    class _MockBE:
        name = "wda"

        def terminate_app(self, bid: str) -> dict[str, Any]:
            events.append(("terminate", bid))
            return {"ok": True, "bundle_id": bid, "backend": "wda"}

        def open_app(self, target: str) -> dict[str, Any]:
            events.append(("open", target))
            return {"ok": True, "bundle_id": target, "backend": "wda"}

    monkeypatch.setattr("ios_autopilot.actions.get_backend", lambda *a, **kw: _MockBE())
    monkeypatch.setattr("ios_autopilot.actions.time.sleep", lambda s: None)

    res = action_open(dev, "com.example.app", cold=True)
    assert res["cold_launch"] is True
    assert events == [("terminate", "com.example.app"), ("open", "com.example.app")]

    t_res = action_terminate(dev, "com.example.app")
    assert t_res["ok"] is True


# ---------------------------------------------------------------------------
# A6: CoreDevice dynamic resolution, tunnel fallback, crash & live syslog
# ---------------------------------------------------------------------------

def test_coredevice_dynamic_resolution_and_rootless_tunnel_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    assert infer_logical_points(1179, 2556) == (393, 852)
    assert infer_logical_points(1242, 2688) == (414, 896)
    assert infer_logical_points(1206, 2622) == (402, 874)
    assert infer_logical_points(1640, 2360) == (820, 1180)

    monkeypatch.delenv("IAP_PMD3_TUNNEL", raising=False)
    monkeypatch.setattr("ios_autopilot.device.is_tunneld_running", lambda port=49151: False)
    assert pmd3_tunnel_args("PHYS-U") == ["--userspace", "--udid", "PHYS-U"]

    monkeypatch.setattr("ios_autopilot.device.is_tunneld_running", lambda port=49151: True)
    assert pmd3_tunnel_args("PHYS-U") == ["--tunnel", "PHYS-U"]

    dev = DeviceInfo(udid="PHYS-U", name="iPhone", kind="physical", state="connected")
    monkeypatch.setattr("ios_autopilot.backends.coredevice.pymobiledevice3_cmd", lambda: ["pymobiledevice3"])
    cd = CoreDeviceBackend(dev)

    def fake_shot(out_path: str) -> str:
        Image.new("RGB", (1179, 2556), color=(0, 0, 0)).save(out_path, format="PNG")
        return out_path

    monkeypatch.setattr(cd, "screenshot", fake_shot)
    assert cd.get_screen_size() == (393, 852)


def test_crash_list_and_latest_distinguish_jetsam_from_app_crash(monkeypatch: pytest.MonkeyPatch) -> None:
    dev = DeviceInfo(udid="PHYS-C", name="iPhone", kind="physical", state="connected")
    ls_output = "\n".join(
        [
            "JetsamEvent-2026-12-11-120000.ips",
            "MyApp-2026-12-11-110000.ips",
            "DiagnosticLogs/",
        ]
    )

    jetsam_ips = (
        json.dumps({"bug_type": "298", "name": "JetsamEvent"})
        + "\n"
        + json.dumps({"largestProcess": "MyApp"})
    )

    def fake_run(cmd, timeout=25.0, check=False):
        if "ls" in cmd:
            return subprocess.CompletedProcess(cmd, 0, ls_output, "")
        if "pull" in cmd:
            out_dir = Path(cmd[-2])
            (out_dir / "JetsamEvent-2026-12-11-120000.ips").write_text(jetsam_ips, encoding="utf-8")
            return subprocess.CompletedProcess(cmd, 0, "", "")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr("ios_autopilot.device.pymobiledevice3_cmd", lambda: ["pymobiledevice3"])
    monkeypatch.setattr("ios_autopilot.device.run_cmd", fake_run)

    listed = action_crash_list(dev, limit=10)
    assert listed["count"] == 2
    by_name = {c["name"]: c["kind"] for c in listed["crashes"]}
    assert by_name["JetsamEvent-2026-12-11-120000.ips"] == "jetsam_oom"
    assert by_name["MyApp-2026-12-11-110000.ips"] == "app_crash"

    latest = action_crash_latest(dev, process="Jetsam")
    assert latest["found"] is True
    assert latest["is_jetsam_oom"] is True
    assert "largestProcess=MyApp" in latest["exception"]


def test_physical_syslog_uses_live_stream_not_collect(monkeypatch: pytest.MonkeyPatch) -> None:
    dev = DeviceInfo(udid="PHYS-LOG", name="iPhone", kind="physical", state="connected")
    launched_cmds: list[list[str]] = []

    class _FakeProc:
        def __init__(self) -> None:
            self.stdout = self
            self._lines = iter(["line A from MyApp\n", "line B from MyApp\n"])

        def readline(self) -> str:
            return next(self._lines, "")

        def poll(self):
            return None

        def terminate(self) -> None:
            pass

        def wait(self, timeout: float = 2.0) -> int:
            return 0

        def kill(self) -> None:
            pass

    def fake_popen(cmd, **kw):
        launched_cmds.append(cmd)
        return _FakeProc()

    monkeypatch.setattr("ios_autopilot.actions.pymobiledevice3_cmd", lambda: ["pymobiledevice3"])
    monkeypatch.setattr("ios_autopilot.actions.subprocess.Popen", fake_popen)
    monkeypatch.setattr("ios_autopilot.actions.select.select", lambda r, w, x, t: (r, [], []))

    res = action_syslog(dev, process="MyApp", duration=1.0, lines=2)
    assert res["ok"] is True
    assert res["lines"] == ["line A from MyApp", "line B from MyApp"]
    assert "live" in launched_cmds[0]
    assert "collect" not in launched_cmds[0]
    assert "--process-name" in launched_cmds[0]


def test_discover_wda_bundle_id_finds_custom_runner(monkeypatch: pytest.MonkeyPatch) -> None:
    dev = DeviceInfo(udid="PHYS-W", name="iPhone", kind="physical", state="connected")
    monkeypatch.setattr(
        "ios_autopilot.wda_manager.list_apps",
        lambda d, filter_text=None: [
            {"bundle_id": "com.custom.team.WebDriverAgentRunner.xctrunner", "name": "WDA"}
        ],
    )
    assert discover_wda_bundle_id(dev) == "com.custom.team.WebDriverAgentRunner.xctrunner"
