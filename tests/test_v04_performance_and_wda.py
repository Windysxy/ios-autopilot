"""Tests for v0.4.0 performance optimizations and physical WDA resilience (P0-1, P0-2, P1-1, P1-2)."""

from __future__ import annotations

import os
import time
from typing import Any

import click
import pytest

from ios_autopilot.actions import action_click
from ios_autopilot.backends import WDABackend
from ios_autopilot.batch import run_batch
from ios_autopilot.device import (
    invalidate_device_cache,
    resolve_device,
)
from ios_autopilot.entrypoint import _collect_forwarded_env, _should_use_daemon
from ios_autopilot.models import Bounds, DeviceInfo, TreeSnapshot, UIElement


# ---------------------------------------------------------------------------
# P0-1: resolve_device() TTL cache, UDID fast-paths, batch & entrypoint
# ---------------------------------------------------------------------------

def test_p0_1_physical_udid_fast_path_skips_simctl_and_uses_ttl_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    invalidate_device_cache()
    monkeypatch.setenv("IAP_DEVICE_CACHE_TTL_SEC", "30")

    sim_calls = 0
    phys_calls = 0
    phys_dev = DeviceInfo(udid="00008110-001234567890001E", name="Test iPhone", kind="physical", state="connected")

    def fake_sims(include_shutdown: bool = True):
        nonlocal sim_calls
        sim_calls += 1
        return []

    def fake_phys():
        nonlocal phys_calls
        phys_calls += 1
        return [phys_dev]

    monkeypatch.setattr("ios_autopilot.device.list_simulators", fake_sims)
    monkeypatch.setattr("ios_autopilot.device.list_physical_devices", fake_phys)

    # First call with physical UDID must skip simctl completely and call list_physical_devices once
    d1 = resolve_device("00008110-001234567890001E")
    assert d1.udid == phys_dev.udid
    assert sim_calls == 0
    assert phys_calls == 1

    # Second call within TTL hits in-process cache -> 0 discovery calls
    d2 = resolve_device("00008110-001234567890001E")
    assert d2.udid == phys_dev.udid
    assert sim_calls == 0
    assert phys_calls == 1

    # use_cache=False bypasses TTL cache (used by `iap devices`)
    d3 = resolve_device("00008110-001234567890001E", use_cache=False)
    assert d3.udid == phys_dev.udid
    assert phys_calls == 2
    assert sim_calls == 0

    invalidate_device_cache()


def test_p0_1_simulator_uuid_fast_path_skips_devicectl(monkeypatch: pytest.MonkeyPatch) -> None:
    invalidate_device_cache()
    sim_calls = 0
    phys_calls = 0
    sim_dev = DeviceInfo(
        udid="11111111-2222-3333-4444-555555555555",
        name="iPhone Sim",
        kind="simulator",
        state="booted",
    )

    def fake_sims(include_shutdown: bool = True):
        nonlocal sim_calls
        sim_calls += 1
        return [sim_dev]

    def fake_phys():
        nonlocal phys_calls
        phys_calls += 1
        return []

    monkeypatch.setattr("ios_autopilot.device.list_simulators", fake_sims)
    monkeypatch.setattr("ios_autopilot.device.list_physical_devices", fake_phys)

    d = resolve_device("11111111-2222-3333-4444-555555555555")
    assert d.kind == "simulator"
    assert sim_calls == 1
    assert phys_calls == 0
    invalidate_device_cache()


def test_p0_1_batch_resolves_device_only_once_across_all_steps(monkeypatch: pytest.MonkeyPatch) -> None:
    invalidate_device_cache()
    monkeypatch.setenv("IAP_DEVICE_CACHE_TTL_SEC", "0")  # Even with TTL=0, batch scopes DeviceInfo!

    phys_calls = 0
    dev = DeviceInfo(udid="00008110-001234567890001E", name="Phone", kind="physical", state="connected")

    def fake_phys():
        nonlocal phys_calls
        phys_calls += 1
        return [dev]

    monkeypatch.setattr("ios_autopilot.device.list_physical_devices", fake_phys)

    @click.group()
    @click.option("-u", "--udid", default=None)
    @click.option("--no-daemon", is_flag=True)
    @click.pass_context
    def dummy_cli(ctx, udid, no_daemon):
        ctx.obj = {"udid": udid}

    @dummy_cli.command("noop")
    @click.pass_context
    def cmd_noop(ctx):
        d = resolve_device(ctx.obj["udid"])
        click.echo(d.udid)

    res = run_batch(
        dummy_cli,
        steps=[["noop"], ["noop"], ["noop"], ["noop"], ["noop"]],
        udid=dev.udid,
    )
    assert res["ok"] is True
    assert res["steps_passed"] == 5
    # Resolved exactly ONCE for a 5-step batch!
    assert phys_calls == 1


def test_p0_1_entrypoint_forwards_batch_in_non_tty_and_all_iap_env_vars(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    fake_sock = tmp_path / "fake.sock"
    fake_sock.write_text("", encoding="utf-8")
    monkeypatch.setenv("IAP_DAEMON_SOCKET", str(fake_sock))
    monkeypatch.delenv("IAP_NO_DAEMON", raising=False)

    # Simulate non-TTY subprocess (AI coding agent)
    class _FakeStdin:
        def isatty(self) -> bool:
            return False

    monkeypatch.setattr("ios_autopilot.entrypoint.sys.stdin", _FakeStdin())

    # `iap batch -c "..."` and `iap batch -f file.txt` MUST still use daemon even when stdin is non-TTY!
    assert _should_use_daemon(["batch", "-c", "tree -i; state"]) is True
    assert _should_use_daemon(["batch", "-f", "steps.txt"]) is True
    # Only stdin-reading batch invocations bypass daemon
    assert _should_use_daemon(["batch", "-f", "-"]) is False
    assert _should_use_daemon(["batch"]) is False

    # All IAP_* runtime tuning vars are collected for daemon forwarding
    monkeypatch.setenv("IAP_WDA_FAST_INPUT", "0")
    monkeypatch.setenv("IAP_WDA_TREE_TIMEOUT", "15")
    monkeypatch.setenv("IAP_WDA_INPUT_TIMEOUT", "6")
    monkeypatch.setenv("IAP_WDA_SCREENSHOT_TIMEOUT", "5")
    monkeypatch.setenv("IAP_PMD3_TUNNEL", "userspace")
    forwarded = _collect_forwarded_env()
    assert forwarded["IAP_WDA_FAST_INPUT"] == "0"
    assert forwarded["IAP_WDA_TREE_TIMEOUT"] == "15"
    assert forwarded["IAP_WDA_INPUT_TIMEOUT"] == "6"
    assert forwarded["IAP_WDA_SCREENSHOT_TIMEOUT"] == "5"
    assert forwarded["IAP_PMD3_TUNNEL"] == "userspace"
    assert "IAP_DAEMON_SOCKET" not in forwarded


# ---------------------------------------------------------------------------
# P0-2: Proactive SpringBoard fast-touch default + pause=60 + get_screen_size
# ---------------------------------------------------------------------------

def test_p0_2_proactive_springboard_touch_pause_60_and_safe_screen_size(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("IAP_WDA_FAST_INPUT", raising=False)
    dev = DeviceInfo(udid="00008110-001234567890001E", name="Phone", kind="physical", state="connected")
    wda = WDABackend(dev, base_url="http://127.0.0.1:8100")

    recorded: list[tuple[str, str, Any, float | None, int]] = []

    def fake_request(method: str, path: str, body: Any = None, timeout: float | None = None, retries: int = 2):
        recorded.append((method, path, body, timeout, retries))
        if path == "/status":
            return {"sessionId": "sid-p02"}
        if path == "/session/sid-p02/window/size":
            return {"value": {"width": 393, "height": 852}}
        return {"value": None}

    monkeypatch.setattr(wda, "_request", fake_request)

    # 1. Initial speed settings reset defaultActiveApplication = "auto"
    res = wda.tap(200, 400)
    assert res["ok"] is True
    assert res["quiescence_bypass"] is True

    settings_bodies = [b["settings"] for (_, p, b, _, _) in recorded if p.endswith("/appium/settings")]
    assert settings_bodies[0]["defaultActiveApplication"] == "auto"
    assert settings_bodies[1]["defaultActiveApplication"] == "com.apple.springboard"

    # 2. W3C tap pause is 60ms (not 40ms)
    action_bodies = [b for (_, p, b, _, _) in recorded if p.endswith("/actions")]
    pause_step = [a for a in action_bodies[0]["actions"][0]["actions"] if a["type"] == "pause"][0]
    assert pause_step["duration"] == 60

    # 3. get_screen_size uses springboard mode with 5s single-attempt timeout
    w, h = wda.get_screen_size()
    assert (w, h) == (393, 852)
    size_calls = [(t, r) for (_, p, _, t, r) in recorded if p.endswith("/window/size")]
    assert size_calls == [(5.0, 1)]


# ---------------------------------------------------------------------------
# P1-1: WDA type_text(..., clear=True) native clear before 40 backspaces
# ---------------------------------------------------------------------------

def test_p1_1_wda_type_clear_uses_native_element_clear_first(monkeypatch: pytest.MonkeyPatch) -> None:
    dev = DeviceInfo(udid="00008110-001234567890001E", name="Phone", kind="physical", state="connected")
    wda = WDABackend(dev, base_url="http://127.0.0.1:8100")
    wda._session_id = "sid-clr"
    wda._tuned = True
    wda._active_app_mode = "com.apple.springboard"

    paths: list[tuple[str, str, Any]] = []

    def fake_request(method: str, path: str, body: Any = None, timeout: float | None = None, retries: int = 2):
        paths.append((method, path, body))
        if path == "/session/sid-clr/element/active":
            return {"value": {"ELEMENT": "elem-99"}}
        return {"value": None}

    monkeypatch.setattr(wda, "_request", fake_request)

    res = wda.type_text("hello", clear=True)
    assert res["ok"] is True
    assert res["clear_method"] == "native"
    # Restored `auto` mode before typing, cleared via `/element/elem-99/clear`, and did NOT send 40 backspaces!
    assert wda._active_app_mode == "auto"
    assert any(p == "/session/sid-clr/element/elem-99/clear" for (_, p, _) in paths)
    assert not any(p.endswith("/wda/keys") and body and body.get("value") == ["\b"] * 40 for (_, p, body) in paths)

    # Fallback case: when /element/active fails, falls back cleanly to 40 backspaces
    paths.clear()

    def fake_request_no_active(method: str, path: str, body: Any = None, timeout: float | None = None, retries: int = 2):
        paths.append((method, path, body))
        if path == "/session/sid-clr/element/active":
            raise RuntimeError("no active element")
        return {"value": None}

    monkeypatch.setattr(wda, "_request", fake_request_no_active)
    res_fb = wda.type_text("hi", clear=True)
    assert res_fb["clear_method"] == "backspaces"
    assert any(p.endswith("/wda/keys") and body and body.get("value") == ["\b"] * 40 for (_, p, body) in paths)


# ---------------------------------------------------------------------------
# P1-2: Honest total elapsed_ms on semantic action_click with breakdown
# ---------------------------------------------------------------------------

def test_p1_2_semantic_click_reports_honest_total_elapsed_and_breakdown(monkeypatch: pytest.MonkeyPatch) -> None:
    dev = DeviceInfo(udid="SIM-TIME", name="Sim", kind="simulator", state="booted")
    el = UIElement(index=1, role="Button", label="Save", bounds=Bounds(10, 100, 100, 44), interactive=True)
    snap = TreeSnapshot(udid=dev.udid, backend="fake", screen_width=393, screen_height=852, elements=[el])

    class _SlowTreeBackend:
        name = "fake"

        def get_tree(self, **kw):
            time.sleep(0.06)
            return snap

        def tap(self, x: int, y: int):
            time.sleep(0.03)
            return {"ok": True, "x": x, "y": y, "backend": "fake", "elapsed_ms": 30.0}

    monkeypatch.setattr("ios_autopilot.actions.get_backend", lambda *a, **kw: _SlowTreeBackend())

    res = action_click(dev, label="Save")
    assert res["tap_elapsed_ms"] == 30.0
    assert res["tree_elapsed_ms"] >= 50.0
    assert res["elapsed_ms"] >= res["tree_elapsed_ms"] + 25.0
