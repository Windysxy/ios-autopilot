"""Unit tests for v0.8-P0 three-space coordinates, FrameSlot gate, guard aborts, session cache & CLI wiring."""

from __future__ import annotations

import io
import json
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner
from PIL import Image, ImageDraw

from ios_autopilot import daemon as daemon_mod
from ios_autopilot.actions import (
    action_click,
    action_observe,
    action_snap,
    action_swipe,
    action_type,
    resolve_input_coords,
)
from ios_autopilot.backends import IOSBackend
from ios_autopilot.cli import cli
from ios_autopilot.models import Bounds, DeviceInfo, TreeSnapshot, UIElement
from ios_autopilot.stream import FrameSlot, StreamManager
from ios_autopilot.ui_tree import _cache_path, load_element_cache, save_element_cache
from ios_autopilot.vision import load_latest_ref_meta, load_ref_meta, save_ref_meta


def _make_jpeg_bytes(img: Image.Image, quality: int = 85) -> bytes:
    buf = io.BytesIO()
    img.convert("RGB").save(buf, format="JPEG", quality=quality)
    return buf.getvalue()


class _Fake402Backend(IOSBackend):
    """Fake backend emulating an iPhone 16 Pro (402x874 pt, 1206x2622 native px)."""

    name = "wda"
    tier = "L2"

    def __init__(
        self,
        device: DeviceInfo,
        *,
        screen_size: tuple[int, int] = (402, 874),
        native_size: tuple[int, int] = (1206, 2622),
        frames: list[Image.Image] | None = None,
        fg_app: str | None = "com.example.app",
        elements: list[UIElement] | None = None,
    ) -> None:
        super().__init__(device)
        self._screen_size = screen_size
        self._native_size = native_size
        self._frames = list(frames or [Image.new("RGB", native_size, color=(80, 110, 140))])
        self._frame_idx = 0
        self.fg_app = fg_app
        self._elements = list(elements or [])
        self.screenshot_calls = 0
        self.taps: list[tuple[int, int]] = []
        self.swipes: list[tuple[int, int, int, int]] = []
        self.typed: list[tuple[str, bool, bool]] = []
        self.keys: list[str] = []

    def get_foreground_app(self) -> str | None:
        return self.fg_app

    def get_screen_size(self) -> tuple[int, int]:
        return self._screen_size

    def get_tree(self, **kw: Any) -> TreeSnapshot:
        w, h = self._screen_size
        return TreeSnapshot(
            udid=self.device.udid,
            backend=self.name,
            screen_width=w,
            screen_height=h,
            elements=list(self._elements),
            warnings=["opaque_ui_surface: test"] if not self._elements else [],
        )

    def tap(self, x: int, y: int) -> dict[str, Any]:
        self.taps.append((x, y))
        return {"ok": True, "x": x, "y": y, "backend": self.name, "elapsed_ms": 8.0}

    def type_text(self, text: str, clear: bool = False, verify: bool = True) -> dict[str, Any]:
        self.typed.append((text, clear, verify))
        return {"ok": True, "text": text, "backend": self.name, "elapsed_ms": 11.0}

    def swipe(self, x1: int, y1: int, x2: int, y2: int, duration_s: float = 0.35) -> dict[str, Any]:
        self.swipes.append((x1, y1, x2, y2))
        return {"ok": True, "from": [x1, y1], "to": [x2, y2], "backend": self.name, "elapsed_ms": 19.0}

    def press_key(self, key: str) -> dict[str, Any]:
        self.keys.append(key)
        return {"ok": True, "key": key, "backend": self.name, "elapsed_ms": 6.0}

    def screenshot(self, out_path: str) -> str:
        self.screenshot_calls += 1
        img = self._frames[min(self._frame_idx, len(self._frames) - 1)]
        self._frame_idx += 1
        img.save(out_path, format="PNG")
        return out_path

    def open_app(self, target: str, **kw: Any) -> dict[str, Any]:
        return {"ok": True, "target": target, "backend": self.name}


@pytest.fixture(autouse=True)
def _reset_session(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.delenv("IAP_SESSION", raising=False)
    daemon_mod.set_current_session("")
    yield
    daemon_mod.set_current_session("")


# ---------------------------------------------------------------------------
# 1. Step-0 Three-Space Coordinate Contract (points / capture / pixels / bounds / warning)
# ---------------------------------------------------------------------------


def test_resolve_input_coords_capture_pixels_bounds_and_warning(tmp_path: Path) -> None:
    udid = "COORD-402-DEV"
    ref_img = tmp_path / "snap540.jpg"
    Image.new("RGB", (540, 1174), color=(50, 50, 50)).save(ref_img, format="JPEG")
    save_ref_meta(
        str(ref_img),
        screen_size=(402, 874),
        output_size=(540, 1174),
        native_pixel_size=(1206, 2622),
        udid=udid,
    )

    # 1. --space capture: 540x1174 -> (270, 587) maps to (201, 437) on 402x874
    pt, meta = resolve_input_coords(
        270,
        587,
        space="capture",
        explicit_space=True,
        screen_size=(402, 874),
        udid=udid,
    )
    assert pt == (201, 437)
    assert meta["coord_space"]["space"] == "capture"
    assert meta["coord_space"]["resolved_pt"] == [201, 437]
    assert meta["coord_space"]["source_size"] == [540, 1174]
    assert "coord_space_warning" not in meta

    # 2. --space pixels: 1206x2622 -> (603, 1311) maps to (201, 437) on 402x874
    pt_px, meta_px = resolve_input_coords(
        603,
        1311,
        space="pixels",
        explicit_space=True,
        screen_size=(402, 874),
        udid=udid,
    )
    assert pt_px == (201, 437)
    assert meta_px["coord_space"]["space"] == "pixels"
    assert meta_px["coord_space"]["source_size"] == [1206, 2622]

    # 3. Out-of-bounds blocking (e.g. capture coords passed without --space capture)
    oob_pt, oob_res = resolve_input_coords(
        450,
        900,
        space="points",
        explicit_space=False,
        screen_size=(402, 874),
        udid=udid,
    )
    assert oob_pt is None
    assert oob_res["ok"] is False
    assert oob_res["blocked"] is True
    assert oob_res["error_code"] == "coordinate_out_of_bounds"
    assert "402x874" in oob_res["error"]
    assert "--space capture" in oob_res["hint"]

    # 4. --guard-ref without explicit --space emits coord_space_warning
    pt_warn, meta_warn = resolve_input_coords(
        201,
        437,
        space="points",
        explicit_space=False,
        screen_size=(402, 874),
        udid=udid,
        guard_ref=str(ref_img),
    )
    assert pt_warn == (201, 437)
    assert "coord_space_warning" in meta_warn
    assert "540x1174" in meta_warn["coord_space_warning"]

    # 5. Explicit --space points silences coord_space_warning
    pt_quiet, meta_quiet = resolve_input_coords(
        201,
        437,
        space="points",
        explicit_space=True,
        screen_size=(402, 874),
        udid=udid,
        guard_ref=str(ref_img),
    )
    assert pt_quiet == (201, 437)
    assert "coord_space_warning" not in meta_quiet

    # 6. Missing metadata returns missing_capture_metadata / missing_pixel_metadata
    miss_c_pt, miss_c = resolve_input_coords(
        100,
        200,
        space="capture",
        explicit_space=True,
        screen_size=(402, 874),
        udid="NO-META-UDID-XYZ",
    )
    assert miss_c_pt is None
    assert miss_c["blocked"] is True
    assert miss_c["error_code"] == "missing_capture_metadata"

    miss_p_pt, miss_p = resolve_input_coords(
        100,
        200,
        space="pixels",
        explicit_space=True,
        screen_size=(402, 874),
        udid="NO-META-UDID-XYZ",
    )
    assert miss_p_pt is None
    assert miss_p["blocked"] is True
    assert miss_p["error_code"] == "missing_pixel_metadata"


def test_action_click_and_swipe_three_space_and_bounds(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    dev = DeviceInfo(udid="CLK-SWP-402", name="iPhone 16 Pro", kind="physical", state="connected")
    be = _Fake402Backend(dev)
    monkeypatch.setattr("ios_autopilot.actions.get_backend", lambda *a, **kw: be)
    monkeypatch.setattr("ios_autopilot.actions.get_stream_manager", lambda: StreamManager())

    snap_jpg = tmp_path / "latest.jpg"
    res_snap = action_snap(dev, out_path=str(snap_jpg), max_width=540, quality=60)
    assert (res_snap["width"], res_snap["height"]) == (540, 1174)

    # Click via --space capture
    res_clk = action_click(dev, xy="270,587", space="capture", explicit_space=True)
    assert res_clk["ok"] is True
    assert be.taps == [(201, 437)]
    assert res_clk["coord_space"]["resolved_pt"] == [201, 437]

    # Click via --space pixels
    res_px = action_click(dev, xy="603,1311", space="pixels", explicit_space=True)
    assert res_px["ok"] is True
    assert be.taps[-1] == (201, 437)

    # Click out of bounds is blocked with 0 extra taps
    taps_before = len(be.taps)
    res_oob = action_click(dev, xy="500,1000", space="points", explicit_space=False)
    assert res_oob["ok"] is False
    assert res_oob["blocked"] is True
    assert res_oob["error_code"] == "coordinate_out_of_bounds"
    assert len(be.taps) == taps_before

    # Swipe via --space capture converts both start and end
    res_sw = action_swipe(dev, from_xy="270,900", to_xy="270,300", space="capture", explicit_space=True)
    assert res_sw["ok"] is True
    assert be.swipes == [(201, 670, 201, 223)]

    # Swipe out of bounds is blocked with 0 extra swipes
    swipes_before = len(be.swipes)
    res_sw_oob = action_swipe(dev, from_xy="200,500", to_xy="200,1200", space="points")
    assert res_sw_oob["ok"] is False
    assert res_sw_oob["blocked"] is True
    assert res_sw_oob["error_code"] == "coordinate_out_of_bounds"
    assert len(be.swipes) == swipes_before


# ---------------------------------------------------------------------------
# 2. action_type: single conversion (no double scaling!), --enter, and abort on blocked click
# ---------------------------------------------------------------------------


def test_action_type_single_conversion_enter_and_blocked_click_abort(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    dev = DeviceInfo(udid="TYPE-402-DEV", name="iPhone 16 Pro", kind="physical", state="connected")

    # Build reference screenshot with bright button at center (201, 437) pt -> (603, 1311) native px
    ref_native = Image.new("RGB", (1206, 2622), color=(20, 20, 20))
    ImageDraw.Draw(ref_native).rectangle([400, 1100, 800, 1500], fill=(230, 230, 230))
    be = _Fake402Backend(dev, frames=[ref_native], fg_app="com.example.chat")

    monkeypatch.setattr("ios_autopilot.actions.get_backend", lambda *a, **kw: be)
    monkeypatch.setattr("ios_autopilot.actions.get_stream_manager", lambda: StreamManager())

    snap_jpg = tmp_path / "chat.jpg"
    res_snap = action_snap(dev, out_path=str(snap_jpg), max_width=540, quality=60)
    assert (res_snap["width"], res_snap["height"]) == (540, 1174)

    # 1. action_type with --xy + --space capture + --enter converts ONCE (270,587 -> 201,437, NOT double-scaled!)
    res_ok = action_type(
        dev,
        content="hello world",
        xy="270,587",
        space="capture",
        explicit_space=True,
        enter=True,
        guard_ref=str(snap_jpg),
    )
    assert res_ok["ok"] is True
    assert be.taps == [(201, 437)]
    assert be.typed == [("hello world", False, True)]
    assert be.keys == ["enter"]
    assert res_ok["enter"] is True
    assert res_ok["coord_space"]["resolved_pt"] == [201, 437]

    # 2. Guard ROI changed -> action_click blocks -> action_type MUST abort immediately with 0 type_text() / press_key()
    changed_native = Image.new("RGB", (1206, 2622), color=(15, 15, 15))
    be_blocked = _Fake402Backend(dev, frames=[changed_native], fg_app="com.example.chat")
    monkeypatch.setattr("ios_autopilot.actions.get_backend", lambda *a, **kw: be_blocked)

    on_change = tmp_path / "type_changed.jpg"
    res_blk = action_type(
        dev,
        content="should not type",
        xy="270,587",
        space="capture",
        explicit_space=True,
        enter=True,
        guard_ref=str(snap_jpg),
        guard_threshold=8.0,
        on_change_out=str(on_change),
    )
    assert res_blk["ok"] is False
    assert res_blk["blocked"] is True
    assert res_blk["error_code"] == "guard_roi_changed"
    assert be_blocked.taps == []
    assert be_blocked.typed == []  # Zero type_text calls!
    assert be_blocked.keys == []  # Zero press_key calls!
    assert on_change.exists()
    # --on-change-out persisted output_size & native_pixel_size
    chg_meta = load_ref_meta(str(on_change))
    assert chg_meta is not None
    assert chg_meta["output_size"] == [540, 1174]
    assert chg_meta["native_pixel_size"] == [1206, 2622]

    # 3. Guard fg_app changed -> immediate abort with 0 type_text()
    be_wrong_app = _Fake402Backend(dev, frames=[ref_native], fg_app="com.apple.springboard")
    monkeypatch.setattr("ios_autopilot.actions.get_backend", lambda *a, **kw: be_wrong_app)
    res_app_blk = action_type(
        dev,
        content="secret",
        xy="201,437",
        guard_app="com.example.chat",
    )
    assert res_app_blk["ok"] is False
    assert res_app_blk["blocked"] is True
    assert res_app_blk["error_code"] == "guard_fg_app_changed"
    assert be_wrong_app.taps == []
    assert be_wrong_app.typed == []


# ---------------------------------------------------------------------------
# 3. CLI unified _handle_blocked_or_failed: exit 1 & "Blocked [<code>]:" (no KeyError!)
# ---------------------------------------------------------------------------


def test_cli_blocked_commands_exit_1_no_keyerror(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    dev = DeviceInfo(udid="CLI-BLK-DEV", name="iPhone 16 Pro", kind="physical", state="connected")
    be = _Fake402Backend(dev)
    monkeypatch.setattr("ios_autopilot.cli.resolve_device", lambda *a, **kw: dev)
    monkeypatch.setattr("ios_autopilot.actions.get_backend", lambda *a, **kw: be)
    monkeypatch.setattr("ios_autopilot.actions.get_stream_manager", lambda: StreamManager())

    runner = CliRunner()

    # 1. click blocked (out of bounds) -> exit 1, Blocked [coordinate_out_of_bounds]:
    r_clk = runner.invoke(cli, ["--no-daemon", "click", "--xy", "900,1900"])
    assert r_clk.exit_code == 1
    assert "Blocked [coordinate_out_of_bounds]:" in r_clk.output
    assert "--space capture" in r_clk.output

    # 2. type blocked (out of bounds) -> exit 1, Blocked [coordinate_out_of_bounds]: (no KeyError!)
    r_type = runner.invoke(cli, ["--no-daemon", "type", "hello", "--xy", "900,1900", "--enter"])
    assert r_type.exit_code == 1
    assert "Blocked [coordinate_out_of_bounds]:" in r_type.output
    assert be.typed == []

    # 3. swipe blocked (out of bounds) -> exit 1, Blocked [coordinate_out_of_bounds]: (no KeyError!)
    r_sw = runner.invoke(cli, ["--no-daemon", "swipe", "--from", "100,200", "--to", "100,2000"])
    assert r_sw.exit_code == 1
    assert "Blocked [coordinate_out_of_bounds]:" in r_sw.output
    assert be.swipes == []

    # 4. JSON mode emits structured blocked payload and exits 1
    r_sw_json = runner.invoke(
        cli, ["--no-daemon", "--json", "swipe", "--from", "100,200", "--to", "100,2000"]
    )
    assert r_sw_json.exit_code == 1
    sw_payload = json.loads(r_sw_json.output)
    assert sw_payload["ok"] is False
    assert sw_payload["blocked"] is True
    assert sw_payload["error_code"] == "coordinate_out_of_bounds"

    # 5. Policy-style blocked dict on scroll-to, key, open, bridge -> exit 1, no KeyError!
    policy_blocked = {
        "ok": False,
        "blocked": True,
        "error_code": "policy_blocked",
        "error": "App is read-only under daemon policy.",
        "hint": "Check IAP_READONLY_APPS.",
    }
    monkeypatch.setattr("ios_autopilot.cli.action_scroll_to", lambda *a, **kw: dict(policy_blocked))
    monkeypatch.setattr("ios_autopilot.cli.action_key", lambda *a, **kw: dict(policy_blocked))
    monkeypatch.setattr("ios_autopilot.cli.action_open", lambda *a, **kw: dict(policy_blocked))
    monkeypatch.setattr("ios_autopilot.cli.BridgeClient.route", lambda self, *a, **kw: dict(policy_blocked))

    for argv in (
        ["--no-daemon", "scroll-to", "--label", "About"],
        ["--no-daemon", "key", "home"],
        ["--no-daemon", "open", "com.example.readonly"],
        ["--no-daemon", "bridge", "route", "/settings"],
    ):
        r = runner.invoke(cli, argv)
        assert r.exit_code == 1, f"{argv} returned {r.exit_code}: {r.output}"
        assert "Blocked [policy_blocked]:" in r.output, f"{argv}: {r.output}"
        assert "Hint: Check IAP_READONLY_APPS." in r.output

    # 6. CLI --guard-ref without --space emits coord_space_warning; explicit --space points silences it
    snap_jpg = tmp_path / "warn_ref.jpg"
    action_snap(dev, out_path=str(snap_jpg), max_width=540, quality=60)
    r_warn = runner.invoke(
        cli, ["--no-daemon", "--json", "click", "--xy", "201,437", "--guard-ref", str(snap_jpg)]
    )
    assert r_warn.exit_code == 0, r_warn.output
    assert "coord_space_warning" in json.loads(r_warn.output)

    r_nowarn = runner.invoke(
        cli,
        ["--no-daemon", "--json", "click", "--xy", "201,437", "--guard-ref", str(snap_jpg), "--space", "points"],
    )
    assert r_nowarn.exit_code == 0, r_nowarn.output
    assert "coord_space_warning" not in json.loads(r_nowarn.output)


# ---------------------------------------------------------------------------
# 4. Session isolation (-S s1 vs -S s2) for element cache, CLI validation, daemon & record forwarding
# ---------------------------------------------------------------------------


def test_session_element_cache_isolation_and_cli_session_forwarding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    udid = "SESS-CACHE-DEV"
    snap_default = TreeSnapshot(
        udid=udid,
        backend="wda",
        screen_width=402,
        screen_height=874,
        elements=[UIElement(index=1, role="Button", label="DefaultBtn", bounds=Bounds(10, 20, 80, 40))],
    )
    snap_s1 = TreeSnapshot(
        udid=udid,
        backend="wda",
        screen_width=402,
        screen_height=874,
        elements=[UIElement(index=1, role="Button", label="SessionOneBtn", bounds=Bounds(10, 20, 80, 40))],
    )
    snap_s2 = TreeSnapshot(
        udid=udid,
        backend="wda",
        screen_width=402,
        screen_height=874,
        elements=[UIElement(index=1, role="Button", label="SessionTwoBtn", bounds=Bounds(10, 20, 80, 40))],
    )

    # Default session keeps exact <safe_udid>.json
    assert _cache_path(udid, session="").name == f"{udid}.json"
    assert _cache_path(udid, session="s1").name == f"{udid}-s1.json"
    assert _cache_path(udid, session="s2").name == f"{udid}-s2.json"

    save_element_cache(snap_default, mode="full", session="")
    save_element_cache(snap_s1, mode="full", session="s1")
    save_element_cache(snap_s2, mode="full", session="s2")

    assert load_element_cache(udid, session="")["elements"][0]["label"] == "DefaultBtn"
    assert load_element_cache(udid, session="s1")["elements"][0]["label"] == "SessionOneBtn"
    assert load_element_cache(udid, session="s2")["elements"][0]["label"] == "SessionTwoBtn"

    # Implicit resolution via current_session()
    daemon_mod.set_current_session("s1")
    assert load_element_cache(udid)["elements"][0]["label"] == "SessionOneBtn"
    daemon_mod.set_current_session("s2")
    assert load_element_cache(udid)["elements"][0]["label"] == "SessionTwoBtn"
    daemon_mod.set_current_session("")
    assert load_element_cache(udid)["elements"][0]["label"] == "DefaultBtn"

    # CLI -S validation & forwarding to daemon commands
    runner = CliRunner()
    r_bad = runner.invoke(cli, ["-S", "bad/session!", "daemon", "status"])
    assert r_bad.exit_code != 0
    assert "Invalid session name" in r_bad.output

    seen_daemon: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(
        "ios_autopilot.cli.start_daemon",
        lambda **kw: seen_daemon.append(("start", kw)) or {"ok": True, "pid": 1, "socket": "/tmp/s1.sock"},
    )
    monkeypatch.setattr(
        "ios_autopilot.cli.daemon_status",
        lambda **kw: seen_daemon.append(("status", kw)) or {"ok": True, "running": True, "pid": 1, "socket": "/tmp/s1.sock"},
    )
    monkeypatch.setattr(
        "ios_autopilot.cli.restart_daemon",
        lambda **kw: seen_daemon.append(("restart", kw)) or {"ok": True, "pid": 2, "socket": "/tmp/s1.sock"},
    )
    monkeypatch.setattr(
        "ios_autopilot.cli.stop_daemon",
        lambda **kw: seen_daemon.append(("stop", kw)) or {"ok": True, "stopped": True, "socket": "/tmp/s1.sock"},
    )
    monkeypatch.setattr(
        "ios_autopilot.cli.daemon_stream_start",
        lambda **kw: seen_daemon.append(("stream_start", kw)) or {"ok": True, "udid": "U", "mode": "mjpeg", "fps": 15, "max_size": 540},
    )
    monkeypatch.setattr(
        "ios_autopilot.cli.daemon_stream_status",
        lambda **kw: seen_daemon.append(("stream_status", kw)) or {"ok": True, "daemon_running": True, "streams": {}},
    )
    monkeypatch.setattr(
        "ios_autopilot.cli.daemon_stream_stop",
        lambda **kw: seen_daemon.append(("stream_stop", kw)) or {"ok": True, "udid": "all", "stopped": True},
    )

    for argv in (
        ["-S", "s1", "daemon", "start"],
        ["-S", "s1", "daemon", "status"],
        ["-S", "s1", "daemon", "restart"],
        ["-S", "s1", "daemon", "stop"],
        ["-S", "s1", "daemon", "stream", "start"],
        ["-S", "s1", "daemon", "stream", "status"],
        ["-S", "s1", "daemon", "stream", "stop"],
    ):
        r = runner.invoke(cli, argv)
        assert r.exit_code == 0, f"{argv}: {r.output}"
    assert [name for name, _ in seen_daemon] == [
        "start",
        "status",
        "restart",
        "stop",
        "stream_start",
        "stream_status",
        "stream_stop",
    ]
    assert all(kw.get("session") == "s1" for _, kw in seen_daemon)


# ---------------------------------------------------------------------------
# 5. Dual-space contract hint in snap/observe & FrameSlot resolution gate
# ---------------------------------------------------------------------------


def test_snap_observe_dual_space_hint_and_frameslot_resolution_gate(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    dev = DeviceInfo(udid="GATE-402-DEV", name="iPhone 16 Pro", kind="physical", state="connected")
    be = _Fake402Backend(dev, screen_size=(402, 874), native_size=(1206, 2622))

    # Populate FrameSlot with a 50%-scaled 603x1311 stream frame
    slot = FrameSlot(udid=dev.udid)
    slot.set_alive(True)
    scaled_img = Image.new("RGB", (603, 1311), color=(30, 90, 150))
    slot.put(_make_jpeg_bytes(scaled_img), width=603, height=1311, screen_size=(402, 874))

    class _FakeStreamMgr:
        def get_slot(self, udid: str) -> FrameSlot | None:
            return slot if udid == dev.udid else None

    monkeypatch.setattr("ios_autopilot.cli.resolve_device", lambda *a, **kw: dev)
    monkeypatch.setattr("ios_autopilot.actions.get_backend", lambda *a, **kw: be)
    monkeypatch.setattr("ios_autopilot.actions.get_stream_manager", lambda: _FakeStreamMgr())

    runner = CliRunner()

    # 1. --preset agent (540px) uses FrameSlot (603 >= 540 * 0.85) -> 0 backend screenshots!
    agent_out = tmp_path / "agent.jpg"
    r_agent = runner.invoke(cli, ["--no-daemon", "snap", "--preset", "agent", "-o", str(agent_out)])
    assert r_agent.exit_code == 0, r_agent.output
    assert be.screenshot_calls == 0
    assert "(540x1174 capture px; device=402x874 pt — use --space capture for image pixel coords)" in r_agent.output

    # 2. --preset standard (1080px) bypasses 603px FrameSlot (603 < 1080 * 0.85) -> captures native via backend!
    std_out = tmp_path / "standard.jpg"
    r_std = runner.invoke(cli, ["--no-daemon", "snap", "--preset", "standard", "-o", str(std_out)])
    assert r_std.exit_code == 0, r_std.output
    assert be.screenshot_calls == 1
    assert "(1080x2348 capture px; device=402x874 pt — use --space capture for image pixel coords)" in r_std.output

    meta_std = load_ref_meta(str(std_out))
    assert meta_std is not None
    assert meta_std["output_size"] == [1080, 2348]
    assert meta_std["native_pixel_size"] == [1206, 2622]
    assert meta_std["screen_size"] == [402, 874]

    # Latest ref meta is also updated and session-scoped
    daemon_mod.set_current_session("sessA")
    sess_out = tmp_path / "sessA.jpg"
    action_snap(dev, out_path=str(sess_out), max_width=540, quality=60)
    latest_a = load_latest_ref_meta(dev.udid, "sessA")
    assert latest_a is not None
    assert latest_a["output_size"] == [540, 1174]
    assert latest_a["session"] == "sessA"
    daemon_mod.set_current_session("")

    # 3. observe (opaque surface triggers blind-spot screenshot) includes dual-space contract hint
    r_obs = runner.invoke(cli, ["--no-daemon", "observe", "--preset", "agent"])
    assert r_obs.exit_code == 0, r_obs.output
    assert "(540x1174 capture px; device=402x874 pt — use --space capture for image pixel coords)" in r_obs.output

    # 4. action_snap(som=True) also persists output_size & native_pixel_size
    be_som = _Fake402Backend(
        dev,
        elements=[UIElement(index=1, role="Button", label="Buy", bounds=Bounds(100, 400, 200, 50), interactive=True)],
    )
    monkeypatch.setattr("ios_autopilot.actions.get_backend", lambda *a, **kw: be_som)
    som_out = tmp_path / "som.jpg"
    res_som = action_snap(dev, som=True, out_path=str(som_out), max_width=1080, quality=72)
    assert res_som["som"] is True
    assert be_som.screenshot_calls == 1  # 1080px bypassed 603px FrameSlot
    som_meta = load_ref_meta(str(som_out))
    assert som_meta is not None
    assert som_meta["output_size"] == [1080, 2348]
    assert som_meta["native_pixel_size"] == [1206, 2622]
    assert som_meta["screen_size"] == [402, 874]
