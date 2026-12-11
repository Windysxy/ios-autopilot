"""Comprehensive regression tests for all 8 v0.2.0 feedback improvements."""

from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from ios_autopilot.actions import (
    action_click,
    action_observe,
    action_scroll_to,
    action_syslog,
    action_tree,
    action_wait,
)
from ios_autopilot.backends import IOSBackend, SimulatorBackend
from ios_autopilot.backends.simulator import _AxeServeSession
from ios_autopilot.cli import cli
from ios_autopilot.diagnostics import run_doctor
from ios_autopilot.models import Bounds, DeviceInfo, DoctorCheck, TreeSnapshot, UIElement
from ios_autopilot.ui_tree import (
    format_tree_text,
    load_element_cache,
    parse_axe_json,
    parse_wda_xml,
    save_element_cache,
)


class _RecordingBackend(IOSBackend):
    name = "fake"
    tier = "S2"

    def __init__(self, device: DeviceInfo, snapshots: list[TreeSnapshot]) -> None:
        super().__init__(device)
        self._snapshots = list(snapshots)
        self._idx = 0
        self.get_tree_calls: list[dict[str, Any]] = []
        self.taps: list[tuple[int, int]] = []
        self.screenshot_calls = 0

    def get_screen_size(self) -> tuple[int, int]:
        return (393, 852)

    def get_tree(
        self,
        interactive_only: bool = False,
        include_offscreen: bool = False,
        include_containers: bool = False,
        top_window: bool = False,
        max_elements: int = 120,
    ) -> TreeSnapshot:
        self.get_tree_calls.append(
            {
                "interactive_only": interactive_only,
                "include_offscreen": include_offscreen,
                "include_containers": include_containers,
                "top_window": top_window,
                "max_elements": max_elements,
            }
        )
        snap = self._snapshots[min(self._idx, len(self._snapshots) - 1)]
        self._idx += 1
        return snap

    def tap(self, x: int, y: int) -> dict[str, Any]:
        self.taps.append((x, y))
        return {"ok": True, "x": x, "y": y, "backend": self.name, "elapsed_ms": 10.0}

    def type_text(self, text: str, clear: bool = False, verify: bool = True) -> dict[str, Any]:
        return {"ok": True, "text": text, "cleared": clear, "backend": self.name, "elapsed_ms": 10.0}

    def swipe(self, x1: int, y1: int, x2: int, y2: int, duration_s: float = 0.35) -> dict[str, Any]:
        return {"ok": True, "from": [x1, y1], "to": [x2, y2], "backend": self.name, "elapsed_ms": 20.0}

    def press_key(self, key: str) -> dict[str, Any]:
        return {"ok": True, "key": key, "backend": self.name, "elapsed_ms": 5.0}

    def screenshot(self, out_path: str) -> str:
        self.screenshot_calls += 1
        from PIL import Image

        Image.new("RGB", (393, 852), color=(255, 255, 255)).save(out_path, format="PNG")
        return out_path

    def open_app(self, target: str) -> dict[str, Any]:
        return {"ok": True, "target": target, "backend": self.name}


# ---------------------------------------------------------------------------
# P0-1: Pure-layout Group pruning + truncation header + max_elements=0 lookup
# ---------------------------------------------------------------------------

def test_p0_1_prune_layout_groups_and_report_truncation() -> None:
    # Build 140 layout Group containers with auto-generated AXUniqueId wrapping 10 real buttons
    children: list[dict[str, Any]] = []
    for i in range(140):
        children.append(
            {
                "type": "Group",
                "AXUniqueId": f"UIStackView_container_{i}",
                "frame": {"x": 0, "y": 50 + (i % 10) * 50, "width": 393, "height": 44},
                "children": [
                    {
                        "type": "Button",
                        "AXLabel": f"Item {i}",
                        "frame": {"x": 16, "y": 50 + (i % 10) * 50, "width": 120, "height": 40},
                        "enabled": True,
                    }
                ],
            }
        )
    raw = {
        "type": "Application",
        "frame": {"x": 0, "y": 0, "width": 393, "height": 852},
        "children": children,
    }

    # Pure-layout Groups are pruned by default, leaving only the 140 Buttons
    snap_default = parse_axe_json(raw, udid="p0-1-sim", max_elements=120)
    assert all(el.role == "Button" for el in snap_default.elements)
    assert len(snap_default.elements) == 120
    assert snap_default.total_visible_elements == 140
    assert snap_default.truncated is True
    text = format_tree_text(snap_default)
    assert "truncated: showing 120 of 140" in text

    # Full scan (max_elements=0) returns all 140 buttons including the bottom ones
    snap_full = parse_axe_json(raw, udid="p0-1-sim", max_elements=0)
    assert len(snap_full.elements) == 140
    assert snap_full.truncated is False

    # Opt-in --include-containers retains the Group wrappers
    snap_containers = parse_axe_json(raw, udid="p0-1-sim", include_containers=True, max_elements=0)
    assert any(el.role == "Group" for el in snap_containers.elements)


def test_p0_1_click_wait_scroll_use_full_scan_max_elements_zero(monkeypatch: pytest.MonkeyPatch) -> None:
    dev = DeviceInfo(udid="p0-1-actions", name="Sim", kind="simulator", state="booted")
    el = UIElement(index=150, role="Button", label="TabProfile", bounds=Bounds(300, 800, 80, 44), interactive=True)
    snap = TreeSnapshot(udid=dev.udid, backend="fake", screen_width=393, screen_height=852, elements=[el])
    be = _RecordingBackend(dev, [snap])
    monkeypatch.setattr("ios_autopilot.actions.get_backend", lambda *a, **kw: be)

    action_click(dev, label="TabProfile")
    action_wait(dev, label="TabProfile", timeout=1.0)
    action_scroll_to(dev, label="TabProfile", max_swipes=1)

    assert len(be.get_tree_calls) == 3
    assert all(call["max_elements"] == 0 for call in be.get_tree_calls)


# ---------------------------------------------------------------------------
# P0-2: Avoid false opaque_ui_surface on tree -i + observe -i auto-fallback
# ---------------------------------------------------------------------------

def test_p0_2_tree_i_reports_no_interactive_roles_and_observe_falls_back(monkeypatch: pytest.MonkeyPatch) -> None:
    raw_uikit_list = {
        "type": "Application",
        "frame": {"x": 0, "y": 0, "width": 393, "height": 852},
        "children": [
            {"type": "StaticText", "AXLabel": "Row Alpha", "frame": {"x": 16, "y": 120, "width": 200, "height": 30}},
            {"type": "StaticText", "AXLabel": "Row Beta", "frame": {"x": 16, "y": 170, "width": 200, "height": 30}},
            {"type": "StaticText", "AXLabel": "Row Gamma", "frame": {"x": 16, "y": 220, "width": 200, "height": 30}},
        ],
    }
    snap_i = parse_axe_json(raw_uikit_list, udid="p0-2-sim", interactive_only=True)
    assert len(snap_i.elements) == 0
    assert snap_i.visible_static_text_count == 3
    assert any("no_interactive_roles" in w for w in snap_i.warnings)
    assert not any("opaque_ui_surface" in w for w in snap_i.warnings)

    snap_full = parse_axe_json(raw_uikit_list, udid="p0-2-sim", interactive_only=False)
    assert len(snap_full.elements) == 3

    dev = DeviceInfo(udid="p0-2-sim", name="Sim", kind="simulator", state="booted")
    be = _RecordingBackend(dev, [snap_i, snap_full])
    monkeypatch.setattr("ios_autopilot.actions.get_backend", lambda *a, **kw: be)

    obs = action_observe(dev, interactive_only=True)
    assert obs["tree"]["element_count"] == 3
    assert "auto_fallback_note" in obs
    assert "screenshot" not in obs
    assert be.screenshot_calls == 0


# ---------------------------------------------------------------------------
# P0-3: Non-ASCII Simulator paste verification warns on silent failure
# ---------------------------------------------------------------------------

def test_p0_3_non_ascii_paste_verification_detects_silent_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    dev = DeviceInfo(udid="p0-3-sim", name="Sim", kind="simulator", state="booted")
    monkeypatch.setattr("ios_autopilot.backends.simulator.find_executable", lambda name: "/opt/homebrew/bin/axe")
    be = SimulatorBackend(dev)

    executed: list[str] = []

    class _FakeSess:
        def execute(self, cmd: str) -> dict[str, Any]:
            executed.append(cmd)
            return {"ok": True}

    be._session = _FakeSess()  # type: ignore[assignment]
    monkeypatch.setattr("ios_autopilot.backends.simulator.subprocess.run", lambda *a, **kw: subprocess.CompletedProcess(a[0], 0, "", ""))
    monkeypatch.setattr("ios_autopilot.backends.simulator.time.sleep", lambda s: None)

    # Case 1: field stays empty before & after -> verified=False + actionable warning
    monkeypatch.setattr(be, "_snapshot_text_fields", lambda: [("SearchField", "search", "")])
    res_fail = be.type_text("你好世界", verify=True)
    assert res_fail["verified"] is False
    assert "Connect Hardware Keyboard" in res_fail["warning"]

    # Case 2: field updates to contain pasted Chinese text -> verified=True, no warning
    states = iter([[("SearchField", "search", "")], [("SearchField", "search", "你好世界")]])
    monkeypatch.setattr(be, "_snapshot_text_fields", lambda: next(states))
    res_ok = be.type_text("你好世界", verify=True)
    assert res_ok["verified"] is True
    assert "warning" not in res_ok


# ---------------------------------------------------------------------------
# P1-4: _AxeServeSession transient DTUHID retry & proactive rotation
# ---------------------------------------------------------------------------

def test_p1_4_axe_serve_retries_transient_dtuhid_and_rotates(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("IAP_AXE_ROTATE_CALLS", "2")
    monkeypatch.setattr("ios_autopilot.backends.simulator.time.sleep", lambda s: None)

    class _FakeStdin:
        def write(self, s: str) -> int:
            return len(s)

        def flush(self) -> None:
            pass

        def close(self) -> None:
            pass

    class _FakeStdout:
        def __init__(self, lines: list[str]) -> None:
            self._lines = iter(lines)

        def readline(self) -> str:
            return next(self._lines, "")

    class _FakeProc:
        def __init__(self, lines: list[str]) -> None:
            self.stdin = _FakeStdin()
            self.stdout = _FakeStdout(lines)
            self.stderr = _FakeStdout([])
            self._terminated = False

        def poll(self):
            return 0 if self._terminated else None

        def terminate(self) -> None:
            self._terminated = True

        def wait(self, timeout: float = 2.0) -> int:
            return 0

        def kill(self) -> None:
            self._terminated = True

    spawns = 0
    scripted = [
        # First spawn: ready, then transient DTUHID error on tap
        ['{"ready": true}\n', '{"error": "DTUHID initial guest barrier timed out"}\n'],
        # Second spawn (retry): ready, tap #1 ok, tap #2 ok
        ['{"ready": true}\n', '{"data": {"ok": true}}\n', '{"data": {"ok": true}}\n'],
        # Third spawn (rotated on 3rd HID call since limit=2): ready, tap #3 ok
        ['{"ready": true}\n', '{"data": {"ok": true}}\n'],
    ]

    def fake_popen(*args, **kwargs):
        nonlocal spawns
        idx = spawns
        spawns += 1
        return _FakeProc(scripted[idx])

    monkeypatch.setattr("ios_autopilot.backends.simulator.subprocess.Popen", fake_popen)

    sess = _AxeServeSession("/opt/homebrew/bin/axe", "SIM-UDID")
    # Call 1 hits transient DTUHID error on spawn 1 and succeeds via automatic retry on spawn 2
    assert sess.execute("tap -x 10 -y 20")["data"]["ok"] is True
    assert spawns == 2

    # Call 2 reuses spawn 2 (hid_calls becomes 2)
    assert sess.execute("tap -x 10 -y 20")["data"]["ok"] is True
    assert spawns == 2

    # Call 3 triggers proactive rotation (spawn 3) because hid_calls reached IAP_AXE_ROTATE_CALLS=2
    assert sess.execute("tap -x 10 -y 20")["data"]["ok"] is True
    assert spawns == 3
    sess.close()


# ---------------------------------------------------------------------------
# P1-5: Multi-window (--top-window), hidden/alpha=0 filtering, multi-match note
# ---------------------------------------------------------------------------

def test_p1_5_multi_window_top_window_and_alpha_zero_filtering(monkeypatch: pytest.MonkeyPatch) -> None:
    xml = """<?xml version="1.0" encoding="UTF-8"?>
    <AppiumAUT>
      <XCUIElementTypeApplication width="393" height="852" x="0" y="0">
        <XCUIElementTypeWindow width="393" height="852" x="0" y="0">
          <XCUIElementTypeButton label="Confirm" x="20" y="60" width="80" height="40" alpha="0" enabled="true" accessible="true"/>
          <XCUIElementTypeButton label="Confirm" x="20" y="200" width="80" height="40" enabled="true" accessible="true"/>
        </XCUIElementTypeWindow>
        <XCUIElementTypeWindow width="393" height="852" x="0" y="0">
          <XCUIElementTypeButton label="Confirm" x="120" y="700" width="140" height="48" enabled="true" accessible="true"/>
        </XCUIElementTypeWindow>
      </XCUIElementTypeApplication>
    </AppiumAUT>
    """
    # alpha=0 hidden button is filtered out; 2 visible Confirm buttons across 2 windows remain
    snap_all = parse_wda_xml(xml, udid="p1-5-wda")
    assert snap_all.window_count == 2
    assert len(snap_all.elements) == 2
    assert "[w2]" in format_tree_text(snap_all)

    # --top-window keeps only window 2 (the modal sheet button at y=700)
    snap_top = parse_wda_xml(xml, udid="p1-5-wda", top_window=True)
    assert len(snap_top.elements) == 1
    assert snap_top.elements[0].bounds is not None
    assert snap_top.elements[0].bounds.y == 700

    # Clicking without --top-window still prioritizes the frontmost window (w2) AND reports matched 2 (picked #0)
    dev = DeviceInfo(udid="p1-5-wda", name="Phone", kind="physical", state="connected")
    be = _RecordingBackend(dev, [snap_all])
    monkeypatch.setattr("ios_autopilot.actions.get_backend", lambda *a, **kw: be)
    monkeypatch.setattr("ios_autopilot.cli.resolve_device", lambda *a, **kw: dev)

    runner = CliRunner()
    out = runner.invoke(cli, ["--no-daemon", "click", "--label", "Confirm"])
    assert out.exit_code == 0
    assert "matched 2 (picked #0)" in out.output
    # Tapped center of w2 button (120+70=190, 700+24=724)
    assert be.taps == [(190, 724)]


# ---------------------------------------------------------------------------
# P1-6: Cache isolation (wait/click --label do not clobber tree --index) + stale warn
# ---------------------------------------------------------------------------

def test_p1_6_cache_isolation_and_stale_warning(monkeypatch: pytest.MonkeyPatch) -> None:
    dev = DeviceInfo(udid="p1-6-cache", name="Sim", kind="simulator", state="booted")
    el_a = UIElement(index=1, role="Button", label="Settings", bounds=Bounds(10, 100, 100, 40), interactive=True)
    el_b = UIElement(index=1, role="Button", label="OtherButton", bounds=Bounds(10, 300, 100, 40), interactive=True)

    snap_tree = TreeSnapshot(udid=dev.udid, backend="fake", screen_width=393, screen_height=852, elements=[el_a])
    snap_wait = TreeSnapshot(udid=dev.udid, backend="fake", screen_width=393, screen_height=852, elements=[el_b])

    be = _RecordingBackend(dev, [snap_tree, snap_wait, snap_wait])
    monkeypatch.setattr("ios_autopilot.actions.get_backend", lambda *a, **kw: be)

    # 1. Explicit `tree` writes [1] = Settings
    action_tree(dev)
    # 2. Subsequent `wait` and `click --label` see a different tree but MUST NOT overwrite `--index` cache!
    action_wait(dev, label="OtherButton", timeout=1.0)
    action_click(dev, label="OtherButton")

    # 3. `click --index 1` still taps Settings (from explicit `tree`)!
    res = action_click(dev, index=1)
    assert res["target"]["label"] == "Settings"
    assert res["from_cache_index"] == 1

    # 4. Stale cache warning triggers when cache age exceeds IAP_CACHE_STALE_SEC
    monkeypatch.setenv("IAP_CACHE_STALE_SEC", "5")
    cached = load_element_cache(dev.udid)
    assert cached is not None
    # Backdate cached_at by 60s directly on disk
    from ios_autopilot.ui_tree import _cache_path

    cached["cached_at"] = time.time() - 60.0
    _cache_path(dev.udid).write_text(json.dumps(cached), encoding="utf-8")

    res_stale = action_click(dev, index=1)
    assert res_stale["cache_stale"] is True
    assert "re-run `iap tree`" in res_stale["warning"]


# ---------------------------------------------------------------------------
# P2-7: Doctor physical preflight checks (DevToolsSecurity & tunneld)
# ---------------------------------------------------------------------------

def test_p2_7_doctor_checks_devtools_security_and_tunneld(monkeypatch: pytest.MonkeyPatch) -> None:
    phys_dev = DeviceInfo(udid="REAL-1", name="Test iPhone", kind="physical", state="connected", os_version="iOS 17.4.1")
    monkeypatch.setattr("ios_autopilot.diagnostics.platform.system", lambda: "Darwin")
    monkeypatch.setattr("ios_autopilot.diagnostics._check_macos_xcode", lambda: [DoctorCheck("macos", "ok", "macOS")])
    monkeypatch.setattr("ios_autopilot.diagnostics._check_simulators", lambda: (DoctorCheck("simulators", "info", "none"), []))
    monkeypatch.setattr("ios_autopilot.diagnostics._check_physical", lambda: (DoctorCheck("physical_devices", "ok", "1"), [phys_dev]))
    monkeypatch.setattr("ios_autopilot.diagnostics._check_pymobiledevice3", lambda: DoctorCheck("pymobiledevice3", "ok", "pmd3"))
    monkeypatch.setattr(
        "ios_autopilot.diagnostics._check_devtools_security",
        lambda: DoctorCheck("devtools_security", "warn", "disabled", hint="sudo DevToolsSecurity -enable"),
    )
    monkeypatch.setattr(
        "ios_autopilot.diagnostics._check_tunneld",
        lambda port=49151: DoctorCheck("tunneld", "warn", "not running", hint="sudo pymobiledevice3 remote tunneld"),
    )

    rep = run_doctor(wda_url="http://127.0.0.1:1", bridge_port=1)
    by_name = {c["name"]: c for c in rep["checks"]}
    assert "devtools_security" in by_name
    assert "tunneld" in by_name
    assert "tunneld" in rep["recommended_tiers"]["physical"]


# ---------------------------------------------------------------------------
# P2-8: CLI ergonomics (-o, --process, iap apps, iap devices default marker)
# ---------------------------------------------------------------------------

def test_p2_8_cli_ergonomics_process_apps_short_out_and_default_device(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    dev_sim = DeviceInfo(udid="SIM-1", name="iPhone 18 Pro", kind="simulator", state="booted", os_version="iOS 27.2")
    dev_phys = DeviceInfo(udid="PHYS-1", name="Real iPhone", kind="physical", state="connected", os_version="iOS 17.4.1")

    # 1. `iap devices` marks `(default)`
    monkeypatch.setattr("ios_autopilot.cli.list_devices", lambda include_shutdown=False: [dev_sim, dev_phys])
    monkeypatch.setattr("ios_autopilot.cli.resolve_device", lambda *a, **kw: dev_sim)
    runner = CliRunner()
    res_devs = runner.invoke(cli, ["--no-daemon", "devices"])
    assert res_devs.exit_code == 0
    assert "iPhone 18 Pro (iOS 27.2)  (default)" in res_devs.output
    assert "Real iPhone (iOS 17.4.1)  (default)" not in res_devs.output

    # 2. `iap apps --filter`
    monkeypatch.setattr(
        "ios_autopilot.actions.list_apps",
        lambda dev, filter_text=None, user_only=False: [
            {"bundle_id": "com.example.demo", "name": "DemoApp", "version": "1.2.3", "type": "User"}
        ],
    )
    res_apps = runner.invoke(cli, ["--no-daemon", "apps", "--filter", "demo"])
    assert res_apps.exit_code == 0
    assert "com.example.demo" in res_apps.output
    assert "DemoApp" in res_apps.output

    # 3. `iap snap -o` short option
    be = _RecordingBackend(dev_sim, [])
    monkeypatch.setattr("ios_autopilot.actions.get_backend", lambda *a, **kw: be)
    out_jpg = tmp_path / "short_out.jpg"
    res_snap = runner.invoke(cli, ["--no-daemon", "snap", "-o", str(out_jpg)])
    assert res_snap.exit_code == 0
    assert out_jpg.exists()

    # 4. `iap syslog --process MyApp` composes predicate cleanly
    captured_cmds: list[list[str]] = []

    def fake_run(cmd, timeout=25.0, check=False):
        captured_cmds.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, "line1\nline2\n", "")

    monkeypatch.setattr("ios_autopilot.actions.find_executable", lambda name: "/usr/bin/xcrun")
    monkeypatch.setattr("ios_autopilot.actions.run_cmd", fake_run)
    sys_res = action_syslog(dev_sim, process="MyApp", predicate='eventMessage CONTAINS "err"')
    assert sys_res["ok"] is True
    assert sys_res["predicate"] == '(process == "MyApp") AND (eventMessage CONTAINS "err")'
    assert "--predicate" in captured_cmds[0]
