"""Tests for v0.5.0 P0 reliability fixes, P1 open --env/--restart & app-info, and P2 ergonomics."""

from __future__ import annotations

import json
import os
import plistlib
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

import click
import pytest
from click.testing import CliRunner

from ios_autopilot.actions import action_click, action_scroll_to
from ios_autopilot.backends import BackendError, CoreDeviceBackend, IOSBackend, SimulatorBackend, WDABackend
from ios_autopilot.batch import parse_batch_steps, run_batch
from ios_autopilot.cli import cli
from ios_autopilot.daemon import (
    _execute_cli_argv,
    daemon_status,
    send_daemon_request,
    serve_daemon,
    stop_daemon,
)
from ios_autopilot.device import get_app_info
from ios_autopilot.models import Bounds, DeviceInfo, TreeSnapshot, UIElement
from ios_autopilot.ui_tree import parse_wda_xml


class _StubBackend(IOSBackend):
    name = "fake"
    tier = "L2"

    def __init__(self, device: DeviceInfo, snapshots: list[TreeSnapshot] | None = None) -> None:
        super().__init__(device)
        self._snapshots = list(snapshots or [])
        self._idx = 0
        self.taps: list[tuple[int, int]] = []
        self.swipes: list[tuple[int, int, int, int, float]] = []
        self.tree_calls: list[dict[str, Any]] = []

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
        self.tree_calls.append({"top_window": top_window, "max_elements": max_elements})
        snap = self._snapshots[min(self._idx, len(self._snapshots) - 1)]
        self._idx += 1
        return snap

    def tap(self, x: int, y: int) -> dict[str, Any]:
        self.taps.append((x, y))
        return {"ok": True, "x": x, "y": y, "backend": self.name, "elapsed_ms": 10.0}

    def type_text(self, text: str, clear: bool = False, verify: bool = True) -> dict[str, Any]:
        return {"ok": True, "text": text, "cleared": clear, "backend": self.name, "elapsed_ms": 10.0}

    def swipe(self, x1: int, y1: int, x2: int, y2: int, duration_s: float = 0.35) -> dict[str, Any]:
        self.swipes.append((x1, y1, x2, y2, duration_s))
        return {"ok": True, "from": [x1, y1], "to": [x2, y2], "backend": self.name, "elapsed_ms": 20.0}

    def press_key(self, key: str) -> dict[str, Any]:
        return {"ok": True, "key": key, "backend": self.name, "elapsed_ms": 5.0}

    def screenshot(self, out_path: str) -> str:
        return out_path

    def open_app(
        self,
        target: str,
        env: dict[str, str] | None = None,
        restart: bool = False,
    ) -> dict[str, Any]:
        return {"ok": True, "target": target, "env": env, "restart": restart, "backend": self.name}


# ---------------------------------------------------------------------------
# P0-1: Daemon & Batch must propagate non-zero exit codes from Click 8.x
# ---------------------------------------------------------------------------

def test_p0_1_daemon_propagates_nonzero_exit_code_on_click_not_found(monkeypatch: pytest.MonkeyPatch) -> None:
    dev = DeviceInfo(udid="PHYS-ERR-1", name="Test iPhone", kind="physical", state="connected")
    empty = TreeSnapshot(udid=dev.udid, backend="fake", screen_width=393, screen_height=852, elements=[])
    be = _StubBackend(dev, [empty])

    monkeypatch.setattr("ios_autopilot.cli.resolve_device", lambda *a, **kw: dev)
    monkeypatch.setattr("ios_autopilot.actions.get_backend", lambda *a, **kw: be)

    resp = _execute_cli_argv(["click", "--label", "DoesNotExist"], env_overrides={}, cwd=None)
    assert resp["ok"] is False
    assert resp["exit_code"] == 1
    assert "Element not found" in resp["stderr"]


def test_p0_1_daemon_socket_roundtrip_returns_nonzero_exit_code(tmp_path: Path) -> None:
    sock_path = f"/tmp/iap-test-exit-{os.getpid()}.sock"
    thread = threading.Thread(
        target=serve_daemon,
        kwargs={"socket_path": sock_path, "idle_timeout": 30},
        daemon=True,
    )
    thread.start()

    try:
        deadline = time.perf_counter() + 5.0
        while time.perf_counter() < deadline:
            if daemon_status(sock_path).get("running"):
                break
            time.sleep(0.05)

        # `click` without any selector raises ValueError -> _fail() -> click.exceptions.Exit(1)
        resp = send_daemon_request(
            {"action": "exec", "argv": ["-u", "00008110-001234567890001E", "click"], "env": {}, "cwd": str(tmp_path)},
            socket_path=sock_path,
        )
        assert resp["ok"] is False
        assert resp["exit_code"] == 1
        assert "Error:" in resp["stderr"]
    finally:
        stop_daemon(sock_path)
        thread.join(timeout=3.0)


def test_p0_1_batch_fail_fast_and_continue_on_error_with_click_exit(monkeypatch: pytest.MonkeyPatch) -> None:
    dev = DeviceInfo(udid="BATCH-TEST-1", name="Sim", kind="simulator", state="booted")
    monkeypatch.setattr("ios_autopilot.batch.resolve_device", lambda *a, **kw: dev)
    executed: list[str] = []

    @click.group()
    @click.option("-u", "--udid", default=None)
    @click.option("--no-daemon", is_flag=True)
    @click.option("--json", "json_output", is_flag=True)
    @click.pass_context
    def dummy_cli(ctx, udid, no_daemon, json_output):
        ctx.obj = {"udid": udid, "json_output": json_output}

    @dummy_cli.command("failstep")
    @click.pass_context
    def cmd_fail(ctx):
        executed.append("failstep")
        if ctx.obj["json_output"]:
            click.echo(json.dumps({"ok": False, "error": "Element not found"}))
        else:
            click.echo("Error: Element not found", err=True)
        raise click.exceptions.Exit(1)

    @dummy_cli.command("after")
    def cmd_after():
        executed.append("after")
        click.echo("after ok")

    # 1. Fail-fast (default): stops immediately after step 1 returns Exit(1)
    executed.clear()
    res = run_batch(dummy_cli, steps=[["failstep"], ["after"]], udid=None, continue_on_error=False)
    assert res["ok"] is False
    assert res["steps_total"] == 2
    assert res["steps_passed"] == 0
    assert len(res["results"]) == 1
    assert res["results"][0]["ok"] is False
    assert "Element not found" in res["results"][0]["error"]
    assert executed == ["failstep"]

    # 2. step_json=True extracts error message from JSON stdout even when stderr is empty
    executed.clear()
    res_json = run_batch(dummy_cli, steps=[["failstep"], ["after"]], udid=None, step_json=True)
    assert res_json["ok"] is False
    assert res_json["results"][0]["error"] == "Element not found"
    assert executed == ["failstep"]

    # 3. continue_on_error=True runs subsequent steps while still marking overall ok=False
    executed.clear()
    res_cont = run_batch(dummy_cli, steps=[["failstep"], ["after"]], udid=None, continue_on_error=True)
    assert res_cont["ok"] is False
    assert res_cont["steps_passed"] == 1
    assert len(res_cont["results"]) == 2
    assert executed == ["failstep", "after"]


# ---------------------------------------------------------------------------
# P0-2: --top-window ignores floating debug/FPS windows + action_click fallback
# ---------------------------------------------------------------------------

def test_p0_2_top_window_skips_floating_fps_and_debug_overlays() -> None:
    # 3 windows: Main business screen (w1), Real modal sheet (w2), Floating FPS/debug overlay (w3)
    xml_3win = """<?xml version="1.0" encoding="UTF-8"?>
    <AppiumAUT>
      <XCUIElementTypeApplication width="393" height="852" x="0" y="0">
        <XCUIElementTypeWindow width="393" height="852" x="0" y="0">
          <XCUIElementTypeButton label="HomeTab" x="10" y="790" width="90" height="44" enabled="true" accessible="true"/>
          <XCUIElementTypeButton label="FeedTab" x="110" y="790" width="90" height="44" enabled="true" accessible="true"/>
          <XCUIElementTypeButton label="SearchBtn" x="300" y="60" width="70" height="40" enabled="true" accessible="true"/>
          <XCUIElementTypeStaticText label="Main Feed" x="20" y="120" width="200" height="30" enabled="true"/>
          <XCUIElementTypeCell label="Post 1" x="0" y="160" width="393" height="120" enabled="true" accessible="true"/>
        </XCUIElementTypeWindow>
        <XCUIElementTypeWindow width="393" height="852" x="0" y="0">
          <XCUIElementTypeStaticText label="Confirm Action" x="60" y="340" width="270" height="28" enabled="true"/>
          <XCUIElementTypeStaticText label="Are you sure?" x="60" y="376" width="270" height="40" enabled="true"/>
          <XCUIElementTypeButton label="Cancel" x="60" y="430" width="130" height="44" enabled="true" accessible="true"/>
          <XCUIElementTypeButton label="Proceed" x="200" y="430" width="130" height="44" enabled="true" accessible="true"/>
        </XCUIElementTypeWindow>
        <XCUIElementTypeWindow width="393" height="852" x="0" y="0">
          <XCUIElementTypeStaticText label="60 FPS" x="320" y="48" width="55" height="20" enabled="true"/>
          <XCUIElementTypeButton label="FLEX" x="320" y="72" width="55" height="24" enabled="true" accessible="true"/>
        </XCUIElementTypeWindow>
      </XCUIElementTypeApplication>
    </AppiumAUT>
    """
    snap = parse_wda_xml(xml_3win, udid="p0-2-3win", top_window=True)
    labels = [el.label for el in snap.elements]
    assert "Proceed" in labels
    assert "Cancel" in labels
    assert "60 FPS" not in labels
    assert "HomeTab" not in labels

    # 2 windows: Main business screen (w1) + small floating debug UIWindow (w2)
    xml_2win_small_overlay = """<?xml version="1.0" encoding="UTF-8"?>
    <AppiumAUT>
      <XCUIElementTypeApplication width="393" height="852" x="0" y="0">
        <XCUIElementTypeWindow width="393" height="852" x="0" y="0">
          <XCUIElementTypeButton label="Submit" x="20" y="400" width="353" height="48" enabled="true" accessible="true"/>
          <XCUIElementTypeStaticText label="Checkout" x="20" y="100" width="200" height="30" enabled="true"/>
        </XCUIElementTypeWindow>
        <XCUIElementTypeWindow width="72" height="32" x="310" y="120">
          <XCUIElementTypeButton label="Debug" x="310" y="120" width="72" height="32" enabled="true" accessible="true"/>
        </XCUIElementTypeWindow>
      </XCUIElementTypeApplication>
    </AppiumAUT>
    """
    snap2 = parse_wda_xml(xml_2win_small_overlay, udid="p0-2-2win", top_window=True)
    assert [el.label for el in snap2.elements] == ["Submit", "Checkout"]


def test_p0_2_action_click_top_window_auto_fallback_and_strict_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    dev = DeviceInfo(udid="PHYS-TW", name="iPhone", kind="physical", state="connected")
    modal_only = TreeSnapshot(
        udid=dev.udid,
        backend="fake",
        screen_width=393,
        screen_height=852,
        window_count=2,
        elements=[UIElement(index=1, role="Button", label="ModalClose", bounds=Bounds(300, 100, 60, 40), interactive=True, window_index=2)],
    )
    all_windows = TreeSnapshot(
        udid=dev.udid,
        backend="fake",
        screen_width=393,
        screen_height=852,
        window_count=2,
        elements=[
            UIElement(index=1, role="Button", label="MainTarget", bounds=Bounds(40, 300, 120, 44), interactive=True, window_index=1),
            UIElement(index=2, role="Button", label="ModalClose", bounds=Bounds(300, 100, 60, 40), interactive=True, window_index=2),
        ],
    )

    class _DynamicTopWinBackend(_StubBackend):
        def get_tree(self, **kw):
            self.tree_calls.append(kw)
            return modal_only if kw.get("top_window") else all_windows

    be = _DynamicTopWinBackend(dev)
    monkeypatch.setattr("ios_autopilot.actions.get_backend", lambda *a, **kw: be)

    # Default --top-window falls back to all windows when 0 matches in top window
    res = action_click(dev, label="MainTarget", top_window=True)
    assert res["ok"] is True
    assert res["top_window_fallback"] is True
    assert be.taps == [(100, 322)]
    assert [c["top_window"] for c in be.tree_calls] == [True, False]

    # --strict-top-window disables fallback and fails cleanly
    be.tree_calls.clear()
    be.taps.clear()
    with pytest.raises(BackendError, match="Element not found"):
        action_click(dev, label="MainTarget", top_window=True, strict_top_window=True)
    assert [c["top_window"] for c in be.tree_calls] == [True]
    assert be.taps == []


# ---------------------------------------------------------------------------
# P0-3: scroll-to --click viewport filtering & safe-area centering nudge
# ---------------------------------------------------------------------------

def test_p0_3_scroll_to_filters_offscreen_cached_cells_and_nudges_top_bottom_edges(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("ios_autopilot.actions.time.sleep", lambda s: None)
    dev = DeviceInfo(udid="PHYS-SCR", name="iPhone", kind="physical", state="connected")

    # Step 0: target cell is preloaded off-screen (y=1050) + another barely peeking below bottom (y=842, h=44 -> cy=864 >= 852)
    snap0 = TreeSnapshot(
        udid=dev.udid,
        backend="fake",
        screen_width=393,
        screen_height=852,
        elements=[
            UIElement(index=1, role="Cell", label="Row 1", bounds=Bounds(0, 120, 393, 60), interactive=True),
            UIElement(index=2, role="Cell", label="TargetRow", bounds=Bounds(0, 1050, 393, 60), interactive=True),
            UIElement(index=3, role="Cell", label="TargetRow", bounds=Bounds(0, 842, 393, 44), interactive=True),
        ],
    )
    # Step 1 (after 1 swipe): TargetRow lands under top status bar (y=16, h=44 -> cy=38 < 90)
    snap1_top_edge = TreeSnapshot(
        udid=dev.udid,
        backend="fake",
        screen_width=393,
        screen_height=852,
        elements=[
            UIElement(index=1, role="Cell", label="TargetRow", bounds=Bounds(0, 16, 393, 44), interactive=True),
        ],
    )
    # After centering nudge swipe DOWN: TargetRow moves to safe center (y=260, h=44 -> cy=282)
    snap2_centered = TreeSnapshot(
        udid=dev.udid,
        backend="fake",
        screen_width=393,
        screen_height=852,
        elements=[
            UIElement(index=1, role="Cell", label="TargetRow", bounds=Bounds(0, 260, 393, 44), interactive=True),
        ],
    )

    be = _StubBackend(dev, [snap0, snap1_top_edge, snap2_centered])
    monkeypatch.setattr("ios_autopilot.actions.get_backend", lambda *a, **kw: be)

    res = action_scroll_to(dev, label="TargetRow", max_swipes=3, click_found=True)
    assert res["ok"] is True
    assert res["found"] is True
    # Did NOT mis-match on swipe 0!
    assert res["swipes"] == 1
    assert res["safe_area_nudge"] is True
    assert res["nudged_from"] == [196, 38]
    assert res["nudged_to"] == [196, 282]
    # First swipe was scroll UP (y1 > y2); second swipe was centering nudge DOWN (y1 < y2, away from status bar)
    assert len(be.swipes) == 2
    assert be.swipes[0][1] > be.swipes[0][3]
    assert be.swipes[1][1] < be.swipes[1][3]
    assert be.swipes[1][1] >= 200
    assert be.taps == [(196, 282)]

    # Bottom safe-area edge case (cy=822 > 852 - 90 = 762)
    snap_bot_edge = TreeSnapshot(
        udid=dev.udid,
        backend="fake",
        screen_width=393,
        screen_height=852,
        elements=[UIElement(index=1, role="Cell", label="BottomRow", bounds=Bounds(0, 800, 393, 44), interactive=True)],
    )
    snap_bot_centered = TreeSnapshot(
        udid=dev.udid,
        backend="fake",
        screen_width=393,
        screen_height=852,
        elements=[UIElement(index=1, role="Cell", label="BottomRow", bounds=Bounds(0, 560, 393, 44), interactive=True)],
    )
    be2 = _StubBackend(dev, [snap_bot_edge, snap_bot_centered])
    monkeypatch.setattr("ios_autopilot.actions.get_backend", lambda *a, **kw: be2)
    res_bot = action_scroll_to(dev, label="BottomRow", max_swipes=2, click_found=True)
    assert res_bot["safe_area_nudge"] is True
    # Centering nudge swipes UP (y1 > y2) to push content away from bottom edge
    assert len(be2.swipes) == 1
    assert be2.swipes[0][1] > be2.swipes[0][3]
    assert be2.taps == [(196, 582)]


# ---------------------------------------------------------------------------
# P1-4: iap open --env '<json>' --restart (physical devicectl & simulator simctl)
# ---------------------------------------------------------------------------

def test_p1_4_open_env_restart_physical_wda_and_coredevice(monkeypatch: pytest.MonkeyPatch) -> None:
    dev = DeviceInfo(udid="00008110-001234567890001E", name="iPhone", kind="physical", state="connected")
    events: list[Any] = []
    launched_cmds: list[list[str]] = []

    def fake_run_cmd(cmd, timeout=30.0, check=False, env=None):
        launched_cmds.append(list(cmd))
        events.append(("devicectl_launch", cmd))
        return subprocess.CompletedProcess(cmd, 0, "Launched", "")

    monkeypatch.setattr("ios_autopilot.device.find_executable", lambda name: "/usr/bin/xcrun" if name == "xcrun" else None)
    monkeypatch.setattr("ios_autopilot.device.run_cmd", fake_run_cmd)

    # 1. WDABackend: terminate -> sleep(1.0) -> devicectl launch --environment-variables (NO --terminate-existing)
    wda = WDABackend(dev, base_url="http://127.0.0.1:8100")
    monkeypatch.setattr(wda, "terminate_app", lambda bid: events.append(("wda_terminate", bid)) or {"ok": True})
    monkeypatch.setattr("ios_autopilot.backends.wda.time.sleep", lambda s: events.append(("sleep", s)))

    res_wda = wda.open_app("com.example.corp", env={"MOCK": "1", "ENV": "qa"}, restart=True)
    assert res_wda["ok"] is True
    assert res_wda["restarted"] is True
    assert res_wda["via"] == "devicectl"
    assert res_wda["env_keys"] == ["ENV", "MOCK"]
    assert events[0] == ("wda_terminate", "com.example.corp")
    assert events[1] == ("sleep", 1.0)
    cmd = launched_cmds[0]
    assert "--terminate-existing" not in cmd
    assert "--environment-variables" in cmd
    env_arg = json.loads(cmd[cmd.index("--environment-variables") + 1])
    assert env_arg == {"MOCK": "1", "ENV": "qa"}

    # 2. CoreDeviceBackend: terminate -> sleep(1.0) -> devicectl launch --environment-variables
    events.clear()
    launched_cmds.clear()
    cd = CoreDeviceBackend(dev)
    monkeypatch.setattr(cd, "terminate_app", lambda bid: events.append(("cd_terminate", bid)) or {"ok": True})
    monkeypatch.setattr("ios_autopilot.backends.coredevice.time.sleep", lambda s: events.append(("sleep", s)))

    res_cd = cd.open_app("com.example.corp", env={"PROXY": "127.0.0.1:8888"}, restart=True)
    assert res_cd["ok"] is True
    assert res_cd["restarted"] is True
    assert events[0] == ("cd_terminate", "com.example.corp")
    assert events[1] == ("sleep", 1.0)
    assert "--terminate-existing" not in launched_cmds[0]
    assert "--environment-variables" in launched_cmds[0]


def test_p1_4_open_env_restart_simulator_adds_simctl_child_prefix(monkeypatch: pytest.MonkeyPatch) -> None:
    dev = DeviceInfo(udid="11111111-2222-3333-4444-555555555555", name="Sim", kind="simulator", state="booted")
    captured_envs: list[dict[str, str] | None] = []
    terminated: list[str] = []

    def fake_run_cmd(cmd, timeout=30.0, check=False, env=None):
        if "terminate" in cmd:
            terminated.append(cmd[-1])
        else:
            captured_envs.append(env)
        return subprocess.CompletedProcess(cmd, 0, "com.example.sim: 1234", "")

    monkeypatch.setattr("ios_autopilot.device.run_cmd", fake_run_cmd)
    monkeypatch.setattr("ios_autopilot.backends.simulator.find_executable", lambda name: None)
    monkeypatch.setattr("ios_autopilot.backends.simulator.time.sleep", lambda s: None)

    sim = SimulatorBackend(dev)
    res = sim.open_app(
        "com.example.sim",
        env={"API_ENV": "staging", "SIMCTL_CHILD_KEEP": "yes"},
        restart=True,
    )
    assert res["ok"] is True
    assert res["restarted"] is True
    assert terminated == ["com.example.sim"]
    assert captured_envs[0] is not None
    assert captured_envs[0]["SIMCTL_CHILD_API_ENV"] == "staging"
    assert captured_envs[0]["SIMCTL_CHILD_KEEP"] == "yes"
    assert "SIMCTL_CHILD_SIMCTL_CHILD_KEEP" not in captured_envs[0]


# ---------------------------------------------------------------------------
# P1-5: iap app-info <bundle_id> [--key ...]
# ---------------------------------------------------------------------------

def test_p1_5_app_info_physical_parses_entitlements_and_indexed_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    dev = DeviceInfo(udid="00008110-001234567890001E", name="Test iPhone", kind="physical", state="connected")
    sample_apps = {
        "com.example.demo": {
            "CFBundleIdentifier": "com.example.demo",
            "CFBundleDisplayName": "DemoApp",
            "CFBundleShortVersionString": "3.2.1",
            "CFBundleVersion": "456",
            "ApplicationType": "User",
            "MinimumOSVersion": "15.0",
            "AppIdentifierPrefix": "ABC1234567.",
            "Entitlements": {
                "get-task-allow": False,
                "application-identifier": "ABC1234567.com.example.demo",
                "com.apple.developer.team-identifier": "ABC1234567",
            },
            "LSApplicationQueriesSchemes": ["weixin", "alipay", "taobao"],
        }
    }
    seen_cmds: list[tuple[list[str], dict[str, str] | None]] = []

    def fake_run_cmd(cmd, timeout=25.0, check=False, env=None):
        seen_cmds.append((list(cmd), env))
        # Wrap with ANSI codes to verify stripping even on older pymobiledevice3
        ansi_json = f"\x1b[32m{json.dumps(sample_apps)}\x1b[0m"
        return subprocess.CompletedProcess(cmd, 0, ansi_json, "")

    monkeypatch.setattr("ios_autopilot.device.pymobiledevice3_cmd", lambda: ["pymobiledevice3"])
    monkeypatch.setattr("ios_autopilot.device.run_cmd", fake_run_cmd)
    monkeypatch.setattr("ios_autopilot.cli.resolve_device", lambda *a, **kw: dev)

    runner = CliRunner()
    out = runner.invoke(
        cli,
        ["--no-daemon", "app-info", "com.example.demo", "--key", "LSApplicationQueriesSchemes"],
    )
    assert out.exit_code == 0, out.output
    # Uses `-t User` without `--no-color`, passes NO_COLOR=1
    assert seen_cmds[0][0] == ["pymobiledevice3", "apps", "list", "--udid", dev.udid, "-t", "User"]
    assert seen_cmds[0][1] is not None and seen_cmds[0][1].get("NO_COLOR") == "1"
    assert "3.2.1 (456)" in out.output
    assert "AppPrefix  : ABC1234567." in out.output
    assert "get-task-allow=False" in out.output
    assert "[0] weixin" in out.output
    assert "[1] alipay" in out.output
    assert "[2] taobao" in out.output

    # JSON output includes 0-based indexed items
    out_json = runner.invoke(
        cli,
        ["--no-daemon", "--json", "app-info", "com.example.demo", "--key", "LSApplicationQueriesSchemes"],
    )
    assert out_json.exit_code == 0
    payload = json.loads(out_json.output)
    assert payload["signing"]["get_task_allow"] is False
    assert payload["signing"]["app_identifier_prefix"] == "ABC1234567."
    assert payload["keys"]["LSApplicationQueriesSchemes"]["items"] == [
        {"index": 0, "value": "weixin"},
        {"index": 1, "value": "alipay"},
        {"index": 2, "value": "taobao"},
    ]


def test_p1_5_app_info_physical_falls_back_to_any_for_system_app_and_supports_simulator(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    phys = DeviceInfo(udid="00008110-001234567890001E", name="Phone", kind="physical", state="connected")
    calls: list[str] = []

    def fake_run(cmd, timeout=25.0, check=False, env=None):
        t_val = cmd[cmd.index("-t") + 1]
        calls.append(t_val)
        if t_val == "User":
            return subprocess.CompletedProcess(cmd, 0, "{}", "")
        return subprocess.CompletedProcess(
            cmd,
            0,
            json.dumps({"com.apple.Preferences": {"CFBundleDisplayName": "Settings", "ApplicationType": "System"}}),
            "",
        )

    monkeypatch.setattr("ios_autopilot.device.pymobiledevice3_cmd", lambda: ["pymobiledevice3"])
    monkeypatch.setattr("ios_autopilot.device.run_cmd", fake_run)

    res = get_app_info(phys, "com.apple.Preferences")
    assert calls == ["User", "Any"]
    assert res["name"] == "Settings"
    assert res["type"] == "System"

    # Simulator reads Info.plist directly from app container
    app_dir = tmp_path / "Demo.app"
    app_dir.mkdir()
    (app_dir / "Info.plist").write_bytes(
        plistlib.dumps(
            {
                "CFBundleIdentifier": "com.example.sim",
                "CFBundleDisplayName": "SimDemo",
                "CFBundleShortVersionString": "1.0.0",
                "LSApplicationQueriesSchemes": ["schemeA", "schemeB"],
            }
        )
    )
    sim = DeviceInfo(udid="SIM-INFO-1", name="Sim", kind="simulator", state="booted")
    monkeypatch.setattr("ios_autopilot.device.sim_get_app_container", lambda u, b, container="app": str(app_dir))
    monkeypatch.setattr("ios_autopilot.device.find_executable", lambda name: None)
    monkeypatch.setattr("ios_autopilot.device.os.path.isfile", lambda p: False)

    sim_res = get_app_info(sim, "com.example.sim", keys=["LSApplicationQueriesSchemes"])
    assert sim_res["version"] == "1.0.0"
    assert sim_res["keys"]["LSApplicationQueriesSchemes"]["items"] == [
        {"index": 0, "value": "schemeA"},
        {"index": 1, "value": "schemeB"},
    ]


# ---------------------------------------------------------------------------
# P2-6: `launch` alias, typo hints, and large-list timeout error guidance
# ---------------------------------------------------------------------------

def test_p2_6_launch_alias_typo_hints_and_large_list_timeout_hint(monkeypatch: pytest.MonkeyPatch) -> None:
    dev = DeviceInfo(udid="PHYS-ALIAS", name="iPhone", kind="physical", state="connected")
    opened: list[dict[str, Any]] = []

    def fake_open(device, target, backend_pref="auto", wda_url=None, cold=False, restart=False, env_vars=None):
        opened.append({"target": target, "restart": restart, "env_vars": env_vars})
        return {"ok": True, "bundle_id": target, "backend": "wda", "via": "devicectl", "restarted": restart, "env_keys": sorted((env_vars or {}).keys())}

    monkeypatch.setattr("ios_autopilot.cli.resolve_device", lambda *a, **kw: dev)
    monkeypatch.setattr("ios_autopilot.cli.action_open", fake_open)

    runner = CliRunner()
    res = runner.invoke(
        cli,
        ["--no-daemon", "launch", "com.example.app", "--restart", "--env", '{"PORT": 8080, "MOCK": true}'],
    )
    assert res.exit_code == 0, res.output
    assert opened == [{"target": "com.example.app", "restart": True, "env_vars": {"PORT": "8080", "MOCK": "true"}}]
    assert "Opened com.example.app" in res.output
    assert "env=2 vars" in res.output

    # Batch JSON step with `launch` & `env` dict parses cleanly
    steps = parse_batch_steps(
        commands_text='[{"cmd": "launch", "target": "com.example.app", "restart": true, "env": {"A": "1"}}]'
    )
    assert steps == [["launch", "com.example.app", "--restart", "--env", '{"A": "1"}']]

    # Unknown command suggests close match (`tap` -> `click`)
    res_typo = runner.invoke(cli, ["--no-daemon", "tap", "--label", "OK"])
    assert res_typo.exit_code != 0
    assert "Did you mean 'click'?" in res_typo.output

    # action_click surfaces large-list/video-stream `--xy` hint on WDA GET /source 12s timeout
    class _TimeoutTreeBackend(_StubBackend):
        def get_tree(self, **kw):
            raise BackendError("WDA `GET /source` timed out after 12s")

    monkeypatch.setattr("ios_autopilot.actions.get_backend", lambda *a, **kw: _TimeoutTreeBackend(dev))
    with pytest.raises(BackendError, match="超大列表或视频流请先筛选或改用 --xy"):
        action_click(dev, label="SomeRow")
