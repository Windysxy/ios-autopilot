"""Unit tests for v0.8-P1 Backends, Ports & Input (R3-1, R3-3, R3-5, R4-1)."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import threading
import time
import types
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import pytest

from ios_autopilot import bridge, diagnostics, wda_manager
from ios_autopilot.backends import coredevice as cd_mod
from ios_autopilot.backends import simulator as sim_mod
from ios_autopilot.backends import wda as wda_mod
from ios_autopilot.backends.coredevice import (
    CoreDeviceBackend,
    CoreDeviceHidPool,
    has_inprocess_pymobiledevice3,
    is_tunneld_running,
    transform_logical_to_digitizer,
)
from ios_autopilot.backends.simulator import SimulatorBackend, _AxeServeSession, _axe_clipboard_mode
from ios_autopilot.backends.wda import WDABackend
from ios_autopilot.bridge import BridgeClient, ensure_physical_bridge_forward
from ios_autopilot.models import DeviceInfo, DoctorCheck


# ---------------------------------------------------------------------------
# 1. CoreDevice digitizer coordinate transforms (all 4 orientations + ambiguous)
# ---------------------------------------------------------------------------

def test_transform_logical_to_digitizer_all_orientations_and_ambiguous() -> None:
    # Portrait (400 x 800): (100, 200) -> (0.25, 0.25)
    assert transform_logical_to_digitizer(100, 200, 400, 800, "PORTRAIT") == pytest.approx((0.25, 0.25))

    # Portrait upside down: (1 - nx, 1 - ny) -> (0.75, 0.75)
    assert transform_logical_to_digitizer(100, 200, 400, 800, "PORTRAIT_UPSIDE_DOWN") == pytest.approx((0.75, 0.75))

    # Notch-left / Home-right: HOME_RIGHT, UIInterfaceOrientationLandscapeRight,
    # LANDSCAPE_RIGHT, UIDeviceOrientationLandscapeLeft, UIA_DEVICE_ORIENTATION_LANDSCAPELEFT -> (1 - ny, nx)
    # Screen in landscape: 800 x 400, point (200, 40) -> nx=0.25, ny=0.1 -> (0.9, 0.25)
    for ori in (
        "HOME_RIGHT",
        "LANDSCAPE_RIGHT",
        "UIINTERFACEORIENTATIONLANDSCAPERIGHT",
        "UIA_DEVICE_ORIENTATION_LANDSCAPELEFT",
        "UIDEVICEORIENTATIONLANDSCAPELEFT",
    ):
        assert transform_logical_to_digitizer(200, 40, 800, 400, ori) == pytest.approx((0.9, 0.25))

    # Notch-right / Home-left: HOME_LEFT, UIInterfaceOrientationLandscapeLeft,
    # LANDSCAPE_LEFT, UIDeviceOrientationLandscapeRight, UIA_DEVICE_ORIENTATION_LANDSCAPERIGHT -> (ny, 1 - nx)
    # Screen in landscape: 800 x 400, point (200, 40) -> nx=0.25, ny=0.1 -> (0.1, 0.75)
    for ori in (
        "HOME_LEFT",
        "LANDSCAPE_LEFT",
        "UIINTERFACEORIENTATIONLANDSCAPELEFT",
        "UIA_DEVICE_ORIENTATION_LANDSCAPERIGHT",
        "UIDEVICEORIENTATIONLANDSCAPERIGHT",
    ):
        assert transform_logical_to_digitizer(200, 40, 800, 400, ori) == pytest.approx((0.1, 0.75))

    # Out-of-bounds clamped cleanly to [0, 1]
    assert transform_logical_to_digitizer(-50, 1200, 400, 800, "PORTRAIT") == pytest.approx((0.0, 1.0))

    # Ambiguous orientations MUST return None so callers fall back safely to WDA /actions
    for bad in ("FACEUP", "FACEDOWN", "UNKNOWN", "", "LANDSCAPE"):
        assert transform_logical_to_digitizer(100, 200, 400, 800, bad) is None


# ---------------------------------------------------------------------------
# 2. CoreDeviceHidPool single-tunnel safety, thread loop, and fallback
# ---------------------------------------------------------------------------

def test_coredevice_hid_pool_single_tunnel_guard_and_cached_tunneld_probe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pool = CoreDeviceHidPool()
    monkeypatch.delenv("IAP_COREDEVICE_FAST_HID", raising=False)

    # Absent in-process pymobiledevice3 -> always False
    monkeypatch.setattr(cd_mod, "has_inprocess_pymobiledevice3", lambda: False)
    monkeypatch.setattr(cd_mod, "is_tunneld_running", lambda: True)
    assert pool.can_use_fast_hid("UDID-1", has_wda=True) is False
    assert pool.can_use_fast_hid("UDID-1", has_wda=False) is False

    # Present in-process pymobiledevice3, NO tunneld:
    # - with WDA running -> MUST be False (single-tunnel rule!)
    # - without WDA (L3 CoreDevice) -> True
    monkeypatch.setattr(cd_mod, "has_inprocess_pymobiledevice3", lambda: True)
    monkeypatch.setattr(cd_mod, "is_tunneld_running", lambda: False)
    assert pool.can_use_fast_hid("UDID-1", has_wda=True) is False
    assert pool.can_use_fast_hid("UDID-1", has_wda=False) is True

    # Present in-process pymobiledevice3 + tunneld running -> True for both
    monkeypatch.setattr(cd_mod, "is_tunneld_running", lambda: True)
    assert pool.can_use_fast_hid("UDID-1", has_wda=True) is True
    assert pool.can_use_fast_hid("UDID-1", has_wda=False) is True


def test_is_tunneld_running_tcp_probe_and_caching(monkeypatch: pytest.MonkeyPatch) -> None:
    cd_mod._reset_tunneld_cache()
    probe_calls = 0

    class _DummySock:
        def __enter__(self) -> _DummySock:
            return self

        def __exit__(self, *args: Any) -> None:
            pass

    def fake_connect(addr: tuple[str, int], timeout: float = 0.25) -> _DummySock:
        nonlocal probe_calls
        probe_calls += 1
        return _DummySock()

    monkeypatch.setattr(cd_mod.socket, "create_connection", fake_connect)
    assert is_tunneld_running("127.0.0.1", 49151) is True
    assert is_tunneld_running("127.0.0.1", 49151) is True
    assert probe_calls == 1  # Cached within ~5s window
    cd_mod._reset_tunneld_cache()


def test_coredevice_hid_pool_async_thread_and_import_error_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pool = CoreDeviceHidPool()
    recorded: list[tuple[str, Any]] = []

    class _FakeHidService:
        async def tap(self, u: float, v: float) -> None:
            recorded.append(("tap", (u, v, threading.current_thread().name)))

        async def drag(self, u1: float, v1: float, u2: float, v2: float, duration: float = 0.35) -> None:
            recorded.append(("drag", (u1, v1, u2, v2, duration, threading.current_thread().name)))

        def close(self) -> None:
            recorded.append(("close", None))

    async def fake_open(udid: str) -> tuple[Any, Any]:
        return (object(), _FakeHidService())

    monkeypatch.setattr(pool, "_open_hid_service", fake_open)
    res_tap = pool.tap("UDID-ASYNC", 0.25, 0.5)
    assert res_tap["ok"] is True
    res_drag = pool.drag("UDID-ASYNC", 0.1, 0.2, 0.8, 0.9, duration_s=0.4)
    assert res_drag["ok"] is True
    assert recorded[0][0] == "tap"
    assert recorded[0][1][2] == "iap-coredevice-hid"
    assert recorded[1][0] == "drag"
    assert recorded[1][1][5] == "iap-coredevice-hid"
    pool.close()

    # CoreDeviceBackend L3 falls back seamlessly to CLI subprocess on ImportError / pool failure
    dev = DeviceInfo(udid="UDID-L3-FB", name="iPhone", kind="physical", state="connected")
    monkeypatch.setattr(cd_mod, "pymobiledevice3_cmd", lambda: ["pymobiledevice3"])
    cd = CoreDeviceBackend(dev)
    cd._screen_size = (400, 800)

    class _FailingPool:
        def can_use_fast_hid(self, udid: str, *, has_wda: bool) -> bool:
            assert has_wda is False
            return True

        def tap(self, udid: str, u: float, v: float, timeout: float = 5.0) -> dict[str, Any]:
            raise ImportError("No module named 'pymobiledevice3'")

        def drag(self, *a: Any, **kw: Any) -> dict[str, Any]:
            raise ImportError("No module named 'pymobiledevice3'")

    cli_cmds: list[list[str]] = []

    def fake_run(cmd: list[str], timeout: float = 15.0, check: bool = False) -> subprocess.CompletedProcess[str]:
        cli_cmds.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(cd_mod, "get_hid_pool", lambda: _FailingPool())
    monkeypatch.setattr(cd_mod, "pmd3_tunnel_args", lambda udid: ["--userspace", "--udid", udid])
    monkeypatch.setattr(cd_mod, "run_cmd", fake_run)

    r_tap = cd.tap(100, 200)
    assert r_tap["ok"] is True
    assert "touch_channel" not in r_tap
    assert any("tap" in c for c in cli_cmds[0])

    r_swipe = cd.swipe(100, 200, 300, 600)
    assert r_swipe["ok"] is True
    assert any("drag" in c for c in cli_cmds[1])


# ---------------------------------------------------------------------------
# 3. WDABackend Mode B fast touch, settings, pause=15, orientation, type verify
# ---------------------------------------------------------------------------

def test_wda_settings_pause_15_and_auto_port_resolution(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("IAP_WDA_URL", raising=False)
    monkeypatch.setattr(
        wda_manager,
        "get_wda_url_for_udid",
        lambda udid: "http://127.0.0.1:8123" if udid == "PHYS-AUTO-PORT" else None,
    )

    dev = DeviceInfo(udid="PHYS-AUTO-PORT", name="iPhone", kind="physical", state="connected")
    wda = WDABackend(dev)
    assert wda.base_url == "http://127.0.0.1:8123"
    assert wda._port == 8123

    # Explicit non-default base_url is NOT overridden
    wda_explicit = WDABackend(dev, base_url="http://127.0.0.1:8199")
    assert wda_explicit.base_url == "http://127.0.0.1:8199"

    # Settings inject maxTypingFrequency=600 and accessibilityDeadline=1.5, and tap pause=15
    recorded: list[tuple[str, str, Any]] = []

    def fake_request(method: str, path: str, body: Any = None, timeout: float | None = None, retries: int = 2):
        recorded.append((method, path, body))
        if path == "/status":
            return {"sessionId": "sid-v08"}
        return {"value": None}

    monkeypatch.setattr(wda, "_request", fake_request)
    monkeypatch.setattr(cd_mod, "has_inprocess_pymobiledevice3", lambda: False)

    res = wda.tap(120, 240)
    assert res["ok"] is True
    settings_bodies = [b["settings"] for (_, p, b) in recorded if p.endswith("/appium/settings")]
    assert settings_bodies[0]["maxTypingFrequency"] == 600
    assert settings_bodies[0]["accessibilityDeadline"] == 1.5
    assert settings_bodies[0]["waitForIdleTimeout"] == 0
    assert settings_bodies[0]["animationCoolOffTimeout"] == 0
    assert settings_bodies[0]["snapshotMaxDepth"] == 50

    action_bodies = [b for (_, p, b) in recorded if p.endswith("/actions")]
    pause_step = [a for a in action_bodies[0]["actions"][0]["actions"] if a["type"] == "pause"][0]
    assert pause_step["duration"] == 15


def test_wda_mode_b_fast_touch_zero_mode_pingpong_and_ambiguous_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dev = DeviceInfo(udid="PHYS-MODE-B", name="iPhone", kind="physical", state="connected")
    wda = WDABackend(dev, base_url="http://127.0.0.1:8100")
    wda._session_id = "sid-mb"
    wda._tuned = True
    wda._active_app_mode = "auto"
    wda._screen_size = (400, 800)

    wda_requests: list[tuple[str, str, Any]] = []

    def fake_request(method: str, path: str, body: Any = None, timeout: float | None = None, retries: int = 2):
        wda_requests.append((method, path, body))
        if path.endswith("/orientation"):
            return {"value": "UIA_DEVICE_ORIENTATION_LANDSCAPERIGHT"}
        return {"value": None}

    monkeypatch.setattr(wda, "_request", fake_request)

    hid_events: list[tuple[str, Any]] = []

    class _FakePool:
        def __init__(self, fail: bool = False) -> None:
            self.fail = fail

        def can_use_fast_hid(self, udid: str, *, has_wda: bool) -> bool:
            assert has_wda is True
            return True

        def tap(self, udid: str, u: float, v: float, timeout: float = 5.0) -> dict[str, Any]:
            if self.fail:
                raise RuntimeError("tunnel dropped")
            hid_events.append(("tap", udid, round(u, 4), round(v, 4)))
            return {"ok": True}

        def drag(
            self,
            udid: str,
            u1: float,
            v1: float,
            u2: float,
            v2: float,
            duration_s: float = 0.35,
            timeout: float = 8.0,
        ) -> dict[str, Any]:
            if self.fail:
                raise RuntimeError("tunnel dropped")
            hid_events.append(("drag", udid, round(u1, 4), round(v1, 4), round(u2, 4), round(v2, 4)))
            return {"ok": True}

    fake_pool = _FakePool()
    monkeypatch.setattr(wda_mod, "get_hid_pool", lambda: fake_pool)

    # 1. Portrait tap via IndigoHID -> ZERO WDA HTTP requests (no orientation query, no SpringBoard ping-pong!)
    r_tap = wda.tap(100, 200)
    assert r_tap["ok"] is True
    assert r_tap["touch_channel"] == "indigohid"
    assert wda_requests == []
    assert hid_events == [("tap", "PHYS-MODE-B", 0.25, 0.25)]

    # 2. Aspect flips to landscape (800x400) -> lazily queries /orientation ONCE and transforms coordinates
    wda._screen_size = (800, 400)
    r_swipe = wda.swipe(200, 100, 400, 200)
    assert r_swipe["ok"] is True
    assert r_swipe["touch_channel"] == "indigohid"
    ori_calls = [p for (_, p, _) in wda_requests if p.endswith("/orientation")]
    assert len(ori_calls) == 1
    # UIA_DEVICE_ORIENTATION_LANDSCAPERIGHT is Home-left / Notch-right -> (ny, 1 - nx):
    # (200, 100)/(800, 400) -> (0.25, 0.25) -> (0.25, 0.75); (400, 200) -> (0.5, 0.5) -> (0.5, 0.5)
    assert hid_events[-1] == ("drag", "PHYS-MODE-B", 0.25, 0.75, 0.5, 0.5)
    # Subsequent landscape tap uses cached orientation -> still 1 orientation call total
    wda.tap(200, 100)
    assert len([p for (_, p, _) in wda_requests if p.endswith("/orientation")]) == 1

    # 3. Ambiguous FACEUP orientation -> transform returns None -> falls back transparently to WDA /actions
    wda._orientation = "FACEUP"
    wda_requests.clear()
    r_faceup = wda.tap(200, 100)
    assert r_faceup["ok"] is True
    assert "touch_channel" not in r_faceup
    assert any(p.endswith("/actions") for (_, p, _) in wda_requests)

    # 4. Pool exception -> falls back transparently to WDA /actions
    wda._orientation = "PORTRAIT"
    wda._screen_size = (400, 800)
    wda._orientation_aspect_landscape = False
    fake_pool.fail = True
    wda_requests.clear()
    r_err_fb = wda.tap(100, 200)
    assert r_err_fb["ok"] is True
    assert "touch_channel" not in r_err_fb
    assert any(p.endswith("/actions") for (_, p, _) in wda_requests)


def test_wda_type_text_verify_plain_secure_and_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    dev = DeviceInfo(udid="PHYS-VERIFY", name="iPhone", kind="physical", state="connected")
    wda = WDABackend(dev, base_url="http://127.0.0.1:8100")
    wda._session_id = "sid-ver"
    wda._tuned = True
    wda._active_app_mode = "auto"

    # Case 1: Plain text field read-back succeeds
    vals = iter(["", "hello world"])

    def fake_plain(method: str, path: str, body: Any = None, timeout: float | None = None, retries: int = 2):
        if path.endswith("/element/active"):
            return {"value": {"ELEMENT": "e-1"}}
        if path.endswith("/element/e-1/attribute/value"):
            return {"value": next(vals)}
        return {"value": None}

    monkeypatch.setattr(wda, "_request", fake_plain)
    res_plain = wda.type_text("hello world", verify=True)
    assert res_plain["ok"] is True
    assert res_plain["verified"] is True

    # Case 2: SecureTextField bullet mask length/value change succeeds
    sec_vals = iter(["••", "••••••••"])

    def fake_secure(method: str, path: str, body: Any = None, timeout: float | None = None, retries: int = 2):
        if path.endswith("/element/active"):
            return {"value": {"element-6066-11e4-a52e-4f735466cecf": "e-sec"}}
        if path.endswith("/element/e-sec/attribute/value"):
            return {"value": next(sec_vals)}
        return {"value": None}

    monkeypatch.setattr(wda, "_request", fake_secure)
    res_sec = wda.type_text("secret", verify=True)
    assert res_sec["verified"] is True

    # Case 3: Field value unchanged -> verified=False
    unchanged = iter(["old", "old"])

    def fake_unchanged(method: str, path: str, body: Any = None, timeout: float | None = None, retries: int = 2):
        if path.endswith("/element/active"):
            return {"value": {"ELEMENT": "e-2"}}
        if path.endswith("/element/e-2/attribute/value"):
            return {"value": next(unchanged)}
        return {"value": None}

    monkeypatch.setattr(wda, "_request", fake_unchanged)
    res_fail = wda.type_text("newtext", verify=True)
    assert res_fail["verified"] is False

    # Case 4: verify=False omits read-back and `verified` key
    called_paths: list[str] = []

    def fake_no_verify(method: str, path: str, body: Any = None, timeout: float | None = None, retries: int = 2):
        called_paths.append(path)
        return {"value": None}

    monkeypatch.setattr(wda, "_request", fake_no_verify)
    res_nv = wda.type_text("abc", verify=False)
    assert "verified" not in res_nv
    assert not any("attribute/value" in p for p in called_paths)


# ---------------------------------------------------------------------------
# 4. SimulatorBackend AXe env, 3-tier clipboard probe, & daemon/sync restore
# ---------------------------------------------------------------------------

def test_simulator_axe_env_and_clipboard_mode_probe(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AXE_NO_TESTMANAGERD_RESTART", raising=False)
    sim_mod._reset_axe_clipboard_cache()

    # Verify AXE_NO_TESTMANAGERD_RESTART=1 in _AxeServeSession._ensure_started()
    captured_envs: list[dict[str, str]] = []

    class _FakePipe:
        def __init__(self, lines: list[str]) -> None:
            self._it = iter(lines)

        def readline(self) -> str:
            return next(self._it, "")

        def read(self) -> str:
            return ""

        def write(self, s: str) -> int:
            return len(s)

        def flush(self) -> None:
            pass

        def close(self) -> None:
            pass

    class _FakeProc:
        def __init__(self) -> None:
            self.stdin = _FakePipe([])
            self.stdout = _FakePipe(['{"ready": true}\n'])
            self.stderr = _FakePipe([])

        def poll(self) -> None:
            return None

        def terminate(self) -> None:
            pass

        def wait(self, timeout: float = 2.0) -> int:
            return 0

    def fake_popen(cmd: list[str], **kw: Any) -> _FakeProc:
        captured_envs.append(dict(kw.get("env") or {}))
        return _FakeProc()

    monkeypatch.setattr(sim_mod.subprocess, "Popen", fake_popen)
    sess = _AxeServeSession("/opt/homebrew/bin/axe", "SIM-ENV-1")
    sess._ensure_started()
    assert captured_envs[0]["AXE_NO_TESTMANAGERD_RESTART"] == "1"
    sess.close()

    # Verify _axe_clipboard_mode probe caching for copy_stdin, legacy, and none
    probe_calls: list[list[str]] = []

    def fake_run(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        probe_calls.append(list(cmd))
        assert (kw.get("env") or {}).get("AXE_NO_TESTMANAGERD_RESTART") == "1"
        axe_path = cmd[0]
        if axe_path == "/fake/axe-v2":
            return subprocess.CompletedProcess(
                cmd,
                0,
                "OVERVIEW: Copy text.\nUSAGE: axe clipboard <subcommand>\nSUBCOMMANDS:\n  copy  Copy UTF-8 text from stdin\n",
                "",
            )
        if axe_path == "/fake/axe-legacy":
            return subprocess.CompletedProcess(cmd, 0, "USAGE: axe clipboard <text> --udid <udid>\n", "")
        return subprocess.CompletedProcess(cmd, 1, "", "Error: unknown command 'clipboard'")

    monkeypatch.setattr(sim_mod.subprocess, "run", fake_run)
    assert _axe_clipboard_mode("/fake/axe-v2") == "copy_stdin"
    assert _axe_clipboard_mode("/fake/axe-v2") == "copy_stdin"  # Cached
    assert _axe_clipboard_mode("/fake/axe-legacy") == "legacy"
    assert _axe_clipboard_mode("/fake/axe-old") == "none"
    assert _axe_clipboard_mode(None) == "none"
    assert len(probe_calls) == 3
    sim_mod._reset_axe_clipboard_cache()


def test_simulator_non_ascii_3tier_paste_device_set_and_clipboard_restore(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sim_mod._reset_axe_clipboard_cache()
    dev = DeviceInfo(udid="SIM-CLIP-1", name="Sim", kind="simulator", state="booted")
    monkeypatch.setattr(sim_mod, "find_executable", lambda name: "/fake/axe-v2")
    monkeypatch.setattr(sim_mod.time, "sleep", lambda s: None)
    monkeypatch.delenv("AXE_DEVICE_SET_PATH", raising=False)

    be = SimulatorBackend(dev)

    class _FakeSess:
        def __init__(self) -> None:
            self.cmds: list[str] = []

        def execute(self, cmd: str) -> dict[str, Any]:
            self.cmds.append(cmd)
            return {"ok": True}

    be._session = _FakeSess()  # type: ignore[assignment]

    run_calls: list[tuple[list[str], str | None, dict[str, str] | None]] = []

    def fake_run(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        run_calls.append((list(cmd), kw.get("input"), kw.get("env")))
        if cmd[:3] == ["xcrun", "simctl", "pbpaste"]:
            return subprocess.CompletedProcess(cmd, 0, "PREV_CLIPBOARD", "")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(sim_mod.subprocess, "run", fake_run)

    # 1. Tier 1 (`copy_stdin`) + non-daemon sync clipboard restore
    monkeypatch.setattr(sim_mod, "_axe_clipboard_mode", lambda b: "copy_stdin")
    monkeypatch.setattr(sim_mod, "is_in_daemon_exec", lambda: False)
    states = iter([[("SearchField", "q", "")], [("SearchField", "q", "你好")]])
    monkeypatch.setattr(be, "_snapshot_text_fields", lambda: next(states))

    res1 = be.type_text("你好", verify=True)
    assert res1["method"] == "axe-clipboard-copy+paste"
    assert res1["verified"] is True
    # Copy command used `--stdin` and injected AXE_NO_TESTMANAGERD_RESTART=1
    copy_calls = [(c, inp, env) for (c, inp, env) in run_calls if "clipboard" in c]
    assert copy_calls[0][0] == ["/fake/axe-v2", "clipboard", "copy", "--stdin", "--udid", "SIM-CLIP-1"]
    assert copy_calls[0][1] == "你好"
    assert (copy_calls[0][2] or {}).get("AXE_NO_TESTMANAGERD_RESTART") == "1"
    # Synchronous restore ran BEFORE returning because is_in_daemon_exec() is False,
    # preferring Tier 1 `axe clipboard copy --stdin` over broken Xcode 27.2 `simctl pbcopy` (BUG-3).
    restore_calls = [
        (c, inp)
        for (c, inp, _) in run_calls
        if c == ["/fake/axe-v2", "clipboard", "copy", "--stdin", "--udid", "SIM-CLIP-1"] and inp == "PREV_CLIPBOARD"
    ]
    assert restore_calls == [(["/fake/axe-v2", "clipboard", "copy", "--stdin", "--udid", "SIM-CLIP-1"], "PREV_CLIPBOARD")]

    # 2. Tier 2 (`legacy`)
    run_calls.clear()
    monkeypatch.setattr(sim_mod, "_axe_clipboard_mode", lambda b: "legacy")
    states2 = iter([[("SearchField", "q", "")], [("SearchField", "q", "世界")]])
    monkeypatch.setattr(be, "_snapshot_text_fields", lambda: next(states2))
    res2 = be.type_text("世界", verify=True)
    assert res2["method"] == "axe-clipboard+paste"
    assert res2["verified"] is True
    assert any(c == ["/fake/axe-v2", "clipboard", "世界", "--udid", "SIM-CLIP-1"] for (c, _, _) in run_calls)

    # 3. AXE_DEVICE_SET_PATH set -> skips AXe clipboard and goes straight to Tier 3 simctl pbcopy
    run_calls.clear()
    monkeypatch.setenv("AXE_DEVICE_SET_PATH", "/tmp/custom-devices")
    monkeypatch.setattr(sim_mod, "_axe_clipboard_mode", lambda b: "copy_stdin")
    states3 = iter([[("SearchField", "q", "")], [("SearchField", "q", "测试")]])
    monkeypatch.setattr(be, "_snapshot_text_fields", lambda: next(states3))
    res3 = be.type_text("测试", verify=True)
    assert res3["method"] == "simctl-pbcopy+paste"
    assert res3["verified"] is True
    assert not any("clipboard" in c for (c, _, _) in run_calls)
    monkeypatch.delenv("AXE_DEVICE_SET_PATH", raising=False)

    # 4. Daemon exec mode (`is_in_daemon_exec() == True`) schedules daemon Timer(0.25, ...) instead of sync restore
    run_calls.clear()
    scheduled_timers: list[tuple[float, bool, Any]] = []

    class _FakeTimer:
        def __init__(self, interval: float, fn: Any) -> None:
            self.interval = interval
            self.fn = fn
            self.daemon = False

        def start(self) -> None:
            scheduled_timers.append((self.interval, self.daemon, self.fn))

    monkeypatch.setattr(sim_mod, "is_in_daemon_exec", lambda: True)
    monkeypatch.setattr(sim_mod.threading, "Timer", _FakeTimer)
    states4 = iter([[("SearchField", "q", "")], [("SearchField", "q", "中文")]])
    monkeypatch.setattr(be, "_snapshot_text_fields", lambda: next(states4))

    res4 = be.type_text("中文", verify=True)
    assert res4["verified"] is True
    assert len(scheduled_timers) == 1
    assert scheduled_timers[0][0] == pytest.approx(0.25)
    assert scheduled_timers[0][1] is True  # daemon=True
    # Not restored synchronously yet
    assert not any(inp == "PREV_CLIPBOARD" for (_c, inp, _) in run_calls)
    # Firing the timer restores the previous clipboard cleanly via 3-tier writer
    scheduled_timers[0][2]()
    assert any(
        c == ["/fake/axe-v2", "clipboard", "copy", "--stdin", "--udid", "SIM-CLIP-1"] and inp == "PREV_CLIPBOARD"
        for (c, inp, _) in run_calls
    )

    # 5. Tier 1 verify failure -> falls back once to Tier 3 (`simctl pbcopy`) and succeeds
    run_calls.clear()
    monkeypatch.setattr(sim_mod, "is_in_daemon_exec", lambda: False)
    monkeypatch.setattr(sim_mod, "_axe_clipboard_mode", lambda b: "copy_stdin")
    # 1st snapshot (before), 2nd snapshot (after Tier 1: unchanged -> fails verify), 3rd snapshot (after Tier 3: updated!)
    states5 = iter(
        [
            [("SearchField", "q", "")],
            [("SearchField", "q", "")],
            [("SearchField", "q", "回退成功")],
        ]
    )
    monkeypatch.setattr(be, "_snapshot_text_fields", lambda: next(states5))
    res5 = be.type_text("回退成功", verify=True)
    assert res5["method"] == "simctl-pbcopy+paste"
    assert res5["verified"] is True
    assert any(c[:3] == ["xcrun", "simctl", "pbcopy"] and inp == "回退成功" for (c, inp, _) in run_calls)
    assert any(
        c == ["/fake/axe-v2", "clipboard", "copy", "--stdin", "--udid", "SIM-CLIP-1"] and inp == "PREV_CLIPBOARD"
        for (c, inp, _) in run_calls
    )


def test_has_inprocess_pymobiledevice3_handles_import_error_and_present(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(sys.modules, "pymobiledevice3", types.ModuleType("pymobiledevice3"))
    assert has_inprocess_pymobiledevice3() is True

    monkeypatch.setitem(sys.modules, "pymobiledevice3", None)  # type: ignore[arg-type]
    assert has_inprocess_pymobiledevice3() is False


# ---------------------------------------------------------------------------
# 5. wda_manager multi-device non-colliding port allocation & get_wda_url_for_udid
# ---------------------------------------------------------------------------

def test_wda_manager_auto_port_allocation_and_url_lookup(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(wda_manager, "_state_path", lambda udid: tmp_path / f"{udid}.json")
    monkeypatch.setattr(wda_manager, "_probe_tcp_port", lambda port, timeout=0.4: False)
    monkeypatch.setattr(wda_manager, "_pid_alive", lambda pid: pid == 9999)

    # Device A gets 8100 / 9100
    p_a, mp_a = wda_manager._allocate_wda_ports("UDID-DEV-A", requested_port="auto")
    assert (p_a, mp_a) == (8100, 9100)

    # Mark Device A alive and verify get_wda_url_for_udid
    state_a = json.loads((tmp_path / "UDID-DEV-A.json").read_text(encoding="utf-8"))
    state_a["forward_pid"] = 9999
    (tmp_path / "UDID-DEV-A.json").write_text(json.dumps(state_a), encoding="utf-8")
    assert wda_manager.get_wda_url_for_udid("UDID-DEV-A") == "http://127.0.0.1:8100"

    # Device B with port="auto" MUST NOT collide with 8100/9100; gets deterministic 8101..8199 / 9101..9199
    p_b, mp_b = wda_manager._allocate_wda_ports("UDID-DEV-B", requested_port="auto")
    assert 8101 <= p_b <= 8199
    assert 9101 <= mp_b <= 9199
    assert p_b != p_a and mp_b != mp_a

    # Deterministic re-allocation for same UDID-DEV-B returns the same port
    p_b2, mp_b2 = wda_manager._allocate_wda_ports("UDID-DEV-B", requested_port="auto")
    assert (p_b2, mp_b2) == (p_b, mp_b)

    # Device C requesting default 8100 also avoids collision with Device A
    p_c, mp_c = wda_manager._allocate_wda_ports("UDID-DEV-C", requested_port=8100)
    assert 8101 <= p_c <= 8199
    assert p_c not in (p_a, p_b)
    assert mp_c not in (mp_a, mp_b)

    # Stale dead PID and closed TCP port -> get_wda_url_for_udid returns None
    state_c = json.loads((tmp_path / "UDID-DEV-C.json").read_text(encoding="utf-8"))
    state_c["forward_pid"] = 12345  # not alive per mock
    (tmp_path / "UDID-DEV-C.json").write_text(json.dumps(state_c), encoding="utf-8")
    assert wda_manager.get_wda_url_for_udid("UDID-DEV-C") is None


# ---------------------------------------------------------------------------
# 6. bridge.py physical auto-forward (18283..18299 when 18282 occupied)
# ---------------------------------------------------------------------------

def test_bridge_auto_forward_allocates_18283_plus_when_18282_occupied(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(bridge, "_bridge_state_path", lambda udid: tmp_path / f"{udid}.json")
    monkeypatch.setattr(bridge, "pymobiledevice3_cmd", lambda: ["pymobiledevice3"])

    # Simulate Simulator app occupying 18282 and another process occupying 18283
    occupied = {18282, 18283}
    spawned: list[list[str]] = []

    class _FakeProc:
        def __init__(self, pid: int, local_port: int) -> None:
            self.pid = pid
            self.returncode = None
            occupied.add(local_port)

        def poll(self) -> None:
            return None

    def fake_popen(cmd: list[str], **kw: Any) -> _FakeProc:
        spawned.append(list(cmd))
        lp = int(cmd[-2])
        return _FakeProc(pid=7000 + len(spawned), local_port=lp)

    monkeypatch.setattr(bridge, "_probe_tcp_port", lambda port, host="127.0.0.1", timeout=0.25: int(port) in occupied)
    monkeypatch.setattr(bridge, "_pid_alive", lambda pid: pid == 7001)
    monkeypatch.setattr(bridge.subprocess, "Popen", fake_popen)

    local_port = ensure_physical_bridge_forward("PHYS-BRIDGE-1", remote_port=18282)
    assert local_port == 18284
    assert spawned[0] == ["pymobiledevice3", "usbmux", "forward", "--udid", "PHYS-BRIDGE-1", "18284", "18282"]

    # State persisted and reused on second call without spawning a second process
    reused_port = ensure_physical_bridge_forward("PHYS-BRIDGE-1", remote_port=18282)
    assert reused_port == 18284
    assert len(spawned) == 1

    # BridgeClient with udid & device_kind="physical" auto-forwards when initial port is unreachable
    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            encoded = json.dumps({"ok": True, "forwarded": True}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def log_message(self, format: str, *args: Any) -> None:
            pass

    srv = HTTPServer(("127.0.0.1", 0), _Handler)
    srv_port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        monkeypatch.setattr(
            bridge,
            "ensure_physical_bridge_forward",
            lambda udid, remote_port=18282, preferred_local_port=None: srv_port,
        )
        # Port 1 fails initial connection -> triggers auto-forward -> succeeds on srv_port
        client = BridgeClient(port=1, timeout=1.0, udid="PHYS-BRIDGE-2", device_kind="physical")
        res = client.ping()
        assert res["ok"] is True
        assert res["data"]["forwarded"] is True
        assert client.port == srv_port
    finally:
        srv.shutdown()
        srv.server_close()


# ---------------------------------------------------------------------------
# 7. diagnostics.py extended run_doctor() fields & actionable IndigoHID hint
# ---------------------------------------------------------------------------

def test_diagnostics_doctor_reports_tunneld_inprocess_wda_ports_and_axe_caps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(diagnostics, "_check_macos_xcode", lambda: [DoctorCheck("macos", "ok", "macOS")])
    monkeypatch.setattr(diagnostics, "_check_simulators", lambda: (DoctorCheck("simulators", "info", "0"), []))
    monkeypatch.setattr(diagnostics, "_check_physical", lambda: (DoctorCheck("physical_devices", "info", "0"), []))
    monkeypatch.setattr(diagnostics, "_check_wda", lambda url: DoctorCheck("wda", "info", "stopped"))
    monkeypatch.setattr(diagnostics, "_check_bridge", lambda p: DoctorCheck("debug_bridge", "info", "stopped"))
    monkeypatch.setattr(diagnostics, "find_executable", lambda name: "/opt/homebrew/bin/axe" if name == "axe" else None)
    monkeypatch.setattr(diagnostics, "pymobiledevice3_cmd", lambda: ["/Users/test/.local/bin/pymobiledevice3"])
    monkeypatch.setattr(diagnostics, "has_inprocess_pymobiledevice3", lambda: False)
    monkeypatch.setattr(diagnostics, "coredevice_is_tunneld_running", lambda: True)
    monkeypatch.setattr(
        diagnostics,
        "list_wda_port_mappings",
        lambda: [{"udid": "PHYS-1", "port": 8105, "mjpeg_port": 9105, "url": "http://127.0.0.1:8105", "active": True}],
    )
    monkeypatch.setattr(diagnostics, "_axe_clipboard_mode", lambda b: "copy_stdin")
    monkeypatch.setattr(
        diagnostics,
        "run_cmd",
        lambda cmd, timeout=5.0, env=None: subprocess.CompletedProcess(
            cmd,
            0,
            "v2.2.0" if "--version" in cmd else "USAGE: axe stream-video --udid <udid>",
            "",
        ),
    )

    rep = diagnostics.run_doctor(wda_url="http://127.0.0.1:1", bridge_port=1)
    assert rep["tunneld_running"] is True
    assert rep["pymobiledevice3_inprocess"] is False
    assert rep["wda_port_mappings"] == [
        {"udid": "PHYS-1", "port": 8105, "mjpeg_port": 9105, "url": "http://127.0.0.1:8105", "active": True}
    ]
    assert rep["axe_capabilities"] == {"clipboard_mode": "copy_stdin", "stream_video": True}

    by_name = {c["name"]: c for c in rep["checks"]}
    assert (
        "Install 'ios-autopilot[device]' in the same Python environment to enable ~60ms persistent IndigoHID touch"
        in (by_name["pymobiledevice3"].get("hint") or "")
    )
    assert "wda_port_mappings" in by_name


# ---------------------------------------------------------------------------
# 8. QA-Fix regressions: P0-2 (session + native_pixel_size), P1-4, P2-10
# ---------------------------------------------------------------------------

def test_save_ref_meta_preserves_native_pixel_size_same_aspect_and_wait_stable_session(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import io
    from PIL import Image
    import ios_autopilot
    from ios_autopilot import daemon as daemon_mod
    from ios_autopilot import stream as stream_mod
    from ios_autopilot import vision as vision_mod

    assert ios_autopilot.__version__ == "0.8.0"

    udid = "QA-FIX-P02-DEV"
    p_full = tmp_path / "full.jpg"
    p_down = tmp_path / "down.jpg"
    p_land = tmp_path / "land.jpg"

    # Seed known Retina native_pixel_size in portrait for session "s_iso"
    vision_mod.save_ref_meta(
        str(p_full),
        screen_size=(393, 852),
        output_size=(540, 1170),
        native_pixel_size=(1179, 2556),
        udid=udid,
        session="s_iso",
    )

    # Downsampled snap omitting native_pixel_size in same orientation preserves [1179, 2556]
    preserved = vision_mod.save_ref_meta(
        str(p_down),
        screen_size=(393, 852),
        output_size=(540, 1170),
        native_pixel_size=None,
        udid=udid,
        session="s_iso",
    )
    assert preserved["native_pixel_size"] == [1179, 2556]

    # Landscape snap omitting native_pixel_size MUST NOT inherit portrait [1179, 2556]
    flipped = vision_mod.save_ref_meta(
        str(p_land),
        screen_size=(852, 393),
        output_size=(1170, 540),
        native_pixel_size=None,
        udid=udid,
        session="s_iso",
    )
    assert "native_pixel_size" not in flipped

    # wait_until_stable() passes session=current_session() so default session is NOT polluted
    buf = io.BytesIO()
    Image.new("RGB", (540, 1170), color=(30, 60, 90)).save(buf, format="JPEG", quality=80)
    jpeg_bytes = buf.getvalue()

    dev = DeviceInfo(udid="QA-FIX-STABLE-DEV", name="iPhone", kind="physical", state="connected")
    slot = stream_mod.FrameSlot(udid=dev.udid)
    slot.set_alive(True)
    slot.put(jpeg_bytes, width=540, height=1170, screen_size=(393, 852))

    class _FakeStreamMgr:
        def get_slot(self, u: str) -> Any:
            return slot if u == dev.udid else None

    class _FakeBackend:
        name = "fake"

        def get_screen_size(self) -> tuple[int, int]:
            return (393, 852)

        def get_foreground_app(self) -> str:
            return "com.example.iso"

    monkeypatch.setattr(stream_mod, "get_stream_manager", lambda: _FakeStreamMgr())
    monkeypatch.setattr(daemon_mod, "current_session", lambda: "worker_b")

    out_jpg = tmp_path / "stable_worker_b.jpg"
    res = vision_mod.wait_until_stable(dev, _FakeBackend(), max_ms=300, out_path=str(out_jpg))
    assert res["ok"] is True

    meta_worker = vision_mod.load_latest_ref_meta(dev.udid, session="worker_b")
    meta_default = vision_mod.load_latest_ref_meta(dev.udid, session=None)
    assert meta_worker is not None
    assert meta_worker.get("session") == "worker_b"
    assert meta_worker["path"] == os.path.abspath(str(out_jpg))
    assert meta_default is None


def test_record_manager_analyze_recording_uses_fps_hint_not_sample_fps(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from ios_autopilot import stream as stream_mod

    fake_vid = tmp_path / "clip.mp4"
    fake_vid.write_bytes(b"")

    seen_calls: list[tuple[str, float | None, float]] = []

    def strict_analyze_video_file(
        video_path: str,
        *,
        transition_threshold: float = 8.0,
        flash_return_threshold: float = 2.0,
        flash_jump_threshold: float = 12.0,
        fps_hint: float | None = None,
    ) -> dict[str, Any]:
        seen_calls.append((video_path, fps_hint, transition_threshold))
        return {"ok": True, "frames_analyzed": 12, "fps_hint": fps_hint}

    monkeypatch.setattr(stream_mod, "analyze_video_file", strict_analyze_video_file)

    mgr = stream_mod.RecordManager()
    # Default call: fps_hint=None (must NOT raise TypeError for unknown sample_fps)
    r1 = mgr.analyze_recording(str(fake_vid), udid="REC-DEV-1", session="s1")
    assert r1["ok"] is True
    assert r1["fps_hint"] is None
    assert mgr.get_last_analysis("REC-DEV-1", session="s1") is not None

    # Explicit fps_hint
    r2 = mgr.analyze_recording(str(fake_vid), fps_hint=24.0, transition_threshold=6.5)
    assert r2["fps_hint"] == 24.0

    # Legacy sample_fps alias forwarded as fps_hint
    r3 = mgr.analyze_recording(str(fake_vid), sample_fps=15.0)
    assert r3["fps_hint"] == 15.0

    assert seen_calls == [
        (str(fake_vid), None, 8.0),
        (str(fake_vid), 24.0, 6.5),
        (str(fake_vid), 15.0, 8.0),
    ]
