"""Unit tests for v0.7.0 CLI, snap presets, wait_until_stable, TOCTOU guard, daemon/record CLI, and batch aliases."""

from __future__ import annotations

import io
import json
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner
from PIL import Image, ImageDraw

from ios_autopilot import daemon as daemon_mod
from ios_autopilot import stream as stream_mod
from ios_autopilot.actions import action_click, action_snap, action_swipe, action_wait
from ios_autopilot.backends import IOSBackend
from ios_autopilot.batch import parse_batch_steps
from ios_autopilot.cli import cli
from ios_autopilot.device_lock import DeviceLockTimeoutError, device_write_lock
from ios_autopilot.models import DeviceInfo, TreeSnapshot
from ios_autopilot.stream import FrameSlot, StreamManager
from ios_autopilot.vision import SNAP_PRESETS, _resolve_snap_options, load_ref_meta, wait_until_stable


def _make_jpeg_bytes(img: Image.Image) -> bytes:
    buf = io.BytesIO()
    img.convert("RGB").save(buf, format="JPEG", quality=85)
    return buf.getvalue()


class _VisualFakeBackend(IOSBackend):
    name = "wda"
    tier = "L2"

    def __init__(
        self,
        device: DeviceInfo,
        frames: list[Image.Image] | None = None,
        fg_app: str | None = "com.example.demo",
    ) -> None:
        super().__init__(device)
        self._frames = list(frames or [Image.new("RGB", (1179, 2556), color=(100, 100, 100))])
        self._frame_idx = 0
        self.screenshot_calls = 0
        self.taps: list[tuple[int, int]] = []
        self.swipes: list[tuple[int, int, int, int]] = []
        self.fg_app = fg_app

    def get_foreground_app(self) -> str | None:
        return self.fg_app

    def get_screen_size(self) -> tuple[int, int]:
        return (393, 852)

    def get_tree(self, **kw: Any) -> TreeSnapshot:
        return TreeSnapshot(udid=self.device.udid, backend="wda", screen_width=393, screen_height=852)

    def tap(self, x: int, y: int) -> dict[str, Any]:
        self.taps.append((x, y))
        return {"ok": True, "x": x, "y": y, "backend": self.name, "elapsed_ms": 10.0}

    def type_text(self, text: str, clear: bool = False, verify: bool = True) -> dict[str, Any]:
        return {"ok": True, "text": text, "backend": self.name, "elapsed_ms": 12.0}

    def swipe(self, x1: int, y1: int, x2: int, y2: int, duration_s: float = 0.35) -> dict[str, Any]:
        self.swipes.append((x1, y1, x2, y2))
        return {"ok": True, "from": [x1, y1], "to": [x2, y2], "backend": self.name, "elapsed_ms": 20.0}

    def press_key(self, key: str) -> dict[str, Any]:
        return {"ok": True, "key": key, "backend": self.name, "elapsed_ms": 8.0}

    def screenshot(self, out_path: str) -> str:
        self.screenshot_calls += 1
        img = self._frames[min(self._frame_idx, len(self._frames) - 1)]
        self._frame_idx += 1
        img.save(out_path, format="PNG")
        return out_path

    def open_app(self, target: str, **kw: Any) -> dict[str, Any]:
        return {"ok": True, "target": target, "backend": self.name}


# ---------------------------------------------------------------------------
# Snap presets & StreamSlot zero-roundtrip capture
# ---------------------------------------------------------------------------


def test_snap_presets_and_env_precedence(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("IAP_SNAP_PRESET", raising=False)
    monkeypatch.delenv("IAP_SNAP_MAX_WIDTH", raising=False)
    monkeypatch.delenv("IAP_SNAP_QUALITY", raising=False)

    assert SNAP_PRESETS == {"standard": (1080, 72), "fast": (720, 70), "agent": (540, 60)}
    assert _resolve_snap_options() == (1080, 72)
    assert _resolve_snap_options(preset="agent") == (540, 60)
    assert _resolve_snap_options(preset="fast") == (720, 70)
    assert _resolve_snap_options(preset="agent", quality=80) == (540, 80)

    monkeypatch.setenv("IAP_SNAP_PRESET", "agent")
    assert _resolve_snap_options() == (540, 60)
    monkeypatch.setenv("IAP_SNAP_MAX_WIDTH", "640")
    assert _resolve_snap_options() == (640, 60)
    assert _resolve_snap_options(preset="fast") == (720, 70)
    assert _resolve_snap_options(max_width=480, quality=55) == (480, 55)


def test_action_snap_uses_stream_slot_and_persists_ref_meta(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    dev = DeviceInfo(udid="SNAP-SLOT-1", name="iPhone", kind="physical", state="connected")
    be = _VisualFakeBackend(dev, fg_app="com.example.shop")
    slot = FrameSlot(udid=dev.udid)
    img = Image.new("RGB", (1080, 2340), color=(40, 120, 200))
    frame = slot.put(_make_jpeg_bytes(img), width=1080, height=2340, screen_size=(393, 852))

    class _FakeStreamMgr:
        def get_slot(self, udid: str) -> FrameSlot | None:
            return slot if udid == dev.udid else None

    monkeypatch.setattr("ios_autopilot.actions.get_backend", lambda *a, **kw: be)
    monkeypatch.setattr("ios_autopilot.actions.get_stream_manager", lambda: _FakeStreamMgr())

    out_jpg = str(tmp_path / "agent.jpg")
    res = action_snap(dev, out_path=out_jpg, max_width=540, quality=60)
    assert res["ok"] is True
    assert res["capture_backend"] == "stream_slot"
    assert res["via"] == "stream_slot"
    assert res["frame_id"] == frame.frame_id
    assert res["width"] == 540
    assert be.screenshot_calls == 0  # Bypassed WDA /screenshot completely!

    meta = load_ref_meta(out_jpg)
    assert meta is not None
    assert meta["screen_size"] == [393, 852]
    assert meta["fg_app"] == "com.example.shop"
    assert meta["frame_id"] == frame.frame_id


def test_cli_snap_and_observe_preset_agent(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    dev = DeviceInfo(udid="CLI-PRESET-1", name="iPhone", kind="physical", state="connected")
    seen_snap: list[tuple[int, int]] = []
    seen_obs: list[dict[str, Any]] = []

    monkeypatch.setattr("ios_autopilot.cli.resolve_device", lambda *a, **kw: dev)
    monkeypatch.setattr(
        "ios_autopilot.cli.action_snap",
        lambda d, backend_pref="auto", wda_url=None, som=False, out_path=None, max_width=1080, quality=72: (
            seen_snap.append((max_width, quality))
            or {"ok": True, "path": "/tmp/a.jpg", "width": max_width, "height": 1170, "bytes": 5000, "elapsed_ms": 12.0}
        ),
    )
    monkeypatch.setattr(
        "ios_autopilot.cli.action_observe",
        lambda d, **kw: (
            seen_obs.append(kw)
            or {"ok": True, "tree": {"text": "[1] Button 'Go'", "elements": []}}
        ),
    )

    runner = CliRunner()
    r1 = runner.invoke(cli, ["--no-daemon", "snap", "--preset", "agent"])
    assert r1.exit_code == 0, r1.output
    assert seen_snap == [(540, 60)]

    r2 = runner.invoke(cli, ["--no-daemon", "observe", "--force-snap", "--preset", "agent"])
    assert r2.exit_code == 0, r2.output
    assert seen_obs[-1]["max_width"] == 540
    assert seen_obs[-1]["quality"] == 60


# ---------------------------------------------------------------------------
# wait_until_stable: converges & saves --out with 0 extra captures; timeout exit 1
# ---------------------------------------------------------------------------


def test_wait_until_stable_converges_and_saves_out_with_zero_extra_captures(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    dev = DeviceInfo(udid="STAB-POLL-1", name="iPhone", kind="physical", state="connected")
    f1 = Image.new("RGB", (540, 1170), color=(20, 20, 20))
    f2 = Image.new("RGB", (540, 1170), color=(180, 180, 180))
    f3 = Image.new("RGB", (540, 1170), color=(180, 180, 180))
    be = _VisualFakeBackend(dev, frames=[f1, f2, f3])

    monkeypatch.setattr(stream_mod, "get_stream_manager", lambda: StreamManager())

    out_jpg = tmp_path / "stable.jpg"
    res = wait_until_stable(dev, be, max_ms=850, mad_threshold=1.5, out_path=str(out_jpg), max_width=540, quality=60)
    assert res["ok"] is True
    assert res["stable"] is True
    assert res["timed_out"] is False
    assert res["source"] == "poll_fallback"
    assert res["frames_checked"] == 3
    assert res["final_mad"] == 0.0
    assert be.screenshot_calls == 3  # Exact 3 frames checked, ZERO extra screenshot to save --out!
    assert out_jpg.exists()


def test_cli_wait_stable_timeout_returns_exit_1_structured_json(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dev = DeviceInfo(udid="STAB-TO-1", name="iPhone", kind="physical", state="connected")
    # Every frame alternates wildly so MAD never converges
    frames = [Image.new("RGB", (200, 400), color=(0, 0, 0) if i % 2 == 0 else (255, 255, 255)) for i in range(20)]
    be = _VisualFakeBackend(dev, frames=frames)

    monkeypatch.setattr("ios_autopilot.cli.resolve_device", lambda *a, **kw: dev)
    monkeypatch.setattr("ios_autopilot.actions.get_backend", lambda *a, **kw: be)
    monkeypatch.setattr(stream_mod, "get_stream_manager", lambda: StreamManager())

    runner = CliRunner()
    r = runner.invoke(cli, ["--no-daemon", "--json", "wait", "--wait-stable", "--max-ms", "120", "--mad-threshold", "1.5"])
    assert r.exit_code == 1
    payload = json.loads(r.output)
    assert payload["ok"] is False
    assert payload["stable"] is False
    assert payload["timed_out"] is True


# ---------------------------------------------------------------------------
# TOCTOU guard: pass (with moving video outside ROI), block on ROI change, block on fg_app change
# ---------------------------------------------------------------------------


def test_click_toctou_guard_pass_roi_block_and_fg_app_block(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    dev = DeviceInfo(udid="GUARD-DEV-1", name="iPhone", kind="physical", state="connected")

    # Build reference image (540x1170) with dark top video + white bottom button at logical (196, 750)
    ref_img = Image.new("RGB", (540, 1170), color=(30, 30, 30))
    d1 = ImageDraw.Draw(ref_img)
    d1.rectangle([0, 0, 540, 600], fill=(10, 10, 10))
    d1.rectangle([140, 960, 400, 1100], fill=(220, 220, 220))
    ref_path = tmp_path / "ref.jpg"
    ref_img.save(ref_path, format="JPEG", quality=90)

    # Save ref metadata via action_snap-compatible helper
    from ios_autopilot.vision import save_ref_meta

    save_ref_meta(str(ref_path), screen_size=(393, 852), fg_app="com.example.shop", udid=dev.udid)

    # 1. Background video changed in top half, button unchanged -> PASS!
    vid_img = Image.new("RGB", (1179, 2556), color=(30, 30, 30))
    d2 = ImageDraw.Draw(vid_img)
    d2.rectangle([0, 0, 1179, 1310], fill=(250, 250, 250))
    d2.rectangle([306, 2097, 873, 2403], fill=(220, 220, 220))

    be_pass = _VisualFakeBackend(dev, frames=[vid_img], fg_app="com.example.shop")
    monkeypatch.setattr("ios_autopilot.cli.resolve_device", lambda *a, **kw: dev)
    monkeypatch.setattr("ios_autopilot.actions.get_backend", lambda *a, **kw: be_pass)
    monkeypatch.setattr("ios_autopilot.actions.get_stream_manager", lambda: StreamManager())

    runner = CliRunner()
    r_pass = runner.invoke(
        cli,
        ["--no-daemon", "--json", "click", "--xy", "196,750", "--guard-ref", str(ref_path), "--guard-threshold", "8.0"],
    )
    assert r_pass.exit_code == 0, r_pass.output
    data_pass = json.loads(r_pass.output)
    assert data_pass["ok"] is True
    assert data_pass["guard"]["passed"] is True
    assert data_pass["guard"]["full_mad"] > 10.0
    assert data_pass["guard"]["roi_mad"] < 1.0
    assert be_pass.taps == [(196, 750)]

    # 2. Tap ROI changed (modal/page transition) -> BLOCK, exit 1, save --on-change-out with 0 extra captures!
    changed_img = Image.new("RGB", (1179, 2556), color=(10, 10, 10))
    be_block = _VisualFakeBackend(dev, frames=[changed_img], fg_app="com.example.shop")
    monkeypatch.setattr("ios_autopilot.actions.get_backend", lambda *a, **kw: be_block)

    on_change = tmp_path / "changed.jpg"
    r_block = runner.invoke(
        cli,
        [
            "--no-daemon",
            "--json",
            "click",
            "--xy",
            "196,750",
            "--guard-ref",
            str(ref_path),
            "--guard-threshold",
            "8.0",
            "--on-change-out",
            str(on_change),
        ],
    )
    assert r_block.exit_code == 1
    data_block = json.loads(r_block.output)
    assert data_block["ok"] is False
    assert data_block["blocked"] is True
    assert data_block["error_code"] == "guard_roi_changed"
    assert data_block["roi_mad"] > 8.0
    assert data_block["on_change_path"] == str(on_change.resolve())
    assert on_change.exists()
    assert be_block.taps == []  # Tap was ABORTED!
    assert be_block.screenshot_calls == 1  # Zero redundant capture!

    # 3. Foreground bundle ID mismatch -> BLOCK with guard_fg_app_changed!
    be_app = _VisualFakeBackend(dev, frames=[vid_img], fg_app="com.apple.springboard")
    monkeypatch.setattr("ios_autopilot.actions.get_backend", lambda *a, **kw: be_app)
    on_app_change = tmp_path / "app_changed.jpg"

    r_app = runner.invoke(
        cli,
        [
            "--no-daemon",
            "--json",
            "click",
            "--xy",
            "196,750",
            "--guard-ref",
            str(ref_path),
            "--on-change-out",
            str(on_app_change),
        ],
    )
    assert r_app.exit_code == 1
    data_app = json.loads(r_app.output)
    assert data_app["ok"] is False
    assert data_app["blocked"] is True
    assert data_app["error_code"] == "guard_fg_app_changed"
    assert data_app["expected_app"] == "com.example.shop"
    assert data_app["current_app"] == "com.apple.springboard"
    assert on_app_change.exists()
    assert be_app.taps == []


def test_click_device_busy_cli_error_code(monkeypatch: pytest.MonkeyPatch) -> None:
    dev = DeviceInfo(udid="BUSY-CLI-1", name="iPhone", kind="physical", state="connected")
    be = _VisualFakeBackend(dev)
    monkeypatch.setattr("ios_autopilot.cli.resolve_device", lambda *a, **kw: dev)
    monkeypatch.setattr("ios_autopilot.actions.get_backend", lambda *a, **kw: be)
    monkeypatch.setenv("IAP_LOCK_TIMEOUT", "0.05")

    entered = threading.Event()
    release = threading.Event()

    def hold() -> None:
        with device_write_lock(dev.udid, timeout=2.0):
            entered.set()
            release.wait(timeout=2.0)

    t = threading.Thread(target=hold, daemon=True)
    t.start()
    assert entered.wait(timeout=2.0)
    try:
        r = CliRunner().invoke(cli, ["--no-daemon", "--json", "click", "--xy", "100,200"])
        assert r.exit_code == 1
        payload = json.loads(r.output)
        assert payload["ok"] is False
        assert payload["error_code"] == "device_busy"
    finally:
        release.set()
        t.join(timeout=2.0)


# ---------------------------------------------------------------------------
# CLI wiring: daemon --stream, record group, batch aliases, daemon env forwarding
# ---------------------------------------------------------------------------


def test_cli_daemon_stream_record_and_batch_aliases(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    dev = DeviceInfo(udid="CLI-REC-1", name="iPhone", kind="physical", state="connected")
    monkeypatch.setattr("ios_autopilot.cli.resolve_device", lambda *a, **kw: dev)

    # 1. daemon start --stream
    daemon_calls: list[dict[str, Any]] = []
    monkeypatch.setattr(
        "ios_autopilot.cli.start_daemon",
        lambda **kw: daemon_calls.append(kw) or {"ok": True, "pid": 1234, "socket": "/tmp/s.sock", "streams": {"u": {}}},
    )
    runner = CliRunner()
    r_ds = runner.invoke(cli, ["--no-daemon", "-u", dev.udid, "daemon", "start", "--stream", "--stream-max-size", "480", "--stream-fps", "10"])
    assert r_ds.exit_code == 0, r_ds.output
    assert daemon_calls[-1]["stream"] is True
    assert daemon_calls[-1]["stream_max_size"] == 480
    assert daemon_calls[-1]["stream_fps"] == 10
    assert daemon_calls[-1]["udid"] == dev.udid

    # 2. record start/status/stop/analyze
    class _FakeRecMgr:
        def start_recording(self, d, **kw):
            return {"ok": True, "udid": d.udid, "mode": "stream_tee", "path": "/tmp/r.mp4", "fps": 15, "max_size": 540, "pid": 99}

        def status(self, u):
            return {"ok": True, "udid": u, "recording": True, "mode": "stream_tee", "path": "/tmp/r.mp4", "pid": 99, "duration_ms": 500.0}

        def stop_recording(self, u, analyze=None):
            return {
                "ok": True,
                "udid": u,
                "mode": "stream_tee",
                "path": "/tmp/r.mp4",
                "bytes": 4096,
                "duration_ms": 1200.0,
                "analysis": {
                    "frames_analyzed": 18,
                    "transitions_count": 1,
                    "flash_count": 0,
                    "black_frame_count": 0,
                    "white_frame_count": 0,
                    "anomalies_detected": False,
                },
            }

    monkeypatch.setattr("ios_autopilot.cli.get_record_manager", lambda: _FakeRecMgr())
    monkeypatch.setattr(
        "ios_autopilot.cli.analyze_video_file",
        lambda path, **kw: {
            "ok": True,
            "path": path,
            "frames_analyzed": 20,
            "duration_ms": 2000.0,
            "effective_fps": 10.0,
            "analyze_elapsed_ms": 12.3,
            "transitions_count": 2,
            "flash_count": 1,
            "black_frame_count": 0,
            "white_frame_count": 0,
            "anomalies_detected": True,
        },
    )

    assert runner.invoke(cli, ["--no-daemon", "record", "start"]).exit_code == 0
    assert runner.invoke(cli, ["--no-daemon", "record", "status"]).exit_code == 0
    r_stop = runner.invoke(cli, ["--no-daemon", "--json", "record", "stop"])
    assert r_stop.exit_code == 0
    assert json.loads(r_stop.output)["analysis"]["frames_analyzed"] == 18
    r_an = runner.invoke(cli, ["--no-daemon", "--json", "record", "analyze", "/tmp/r.mp4"])
    assert r_an.exit_code == 0
    assert json.loads(r_an.output)["flash_count"] == 1

    # 3. batch.py snake_case aliases
    steps = parse_batch_steps(
        commands_text=json.dumps(
            [
                {"cmd": "snap", "preset": "agent", "quality": 65},
                {
                    "cmd": "click",
                    "xy": "196,750",
                    "wait_stable": True,
                    "roi": "0,0,1,1",
                    "max_ms": 700,
                    "mad_threshold": 1.2,
                    "guard_ref": "/tmp/a.jpg",
                    "roi_radius": 0.1,
                    "guard_threshold": 7.5,
                    "on_change_out": "/tmp/chg.jpg",
                    "guard_app": "com.example.app",
                    "out": "/tmp/final.jpg",
                },
            ]
        )
    )
    assert steps[0] == ["snap", "--preset", "agent", "--quality", "65"]
    assert steps[1] == [
        "click",
        "--xy",
        "196,750",
        "--wait-stable",
        "--roi",
        "0,0,1,1",
        "--max-ms",
        "700",
        "--mad-threshold",
        "1.2",
        "--guard-ref",
        "/tmp/a.jpg",
        "--roi-radius",
        "0.1",
        "--guard-threshold",
        "7.5",
        "--on-change-out",
        "/tmp/chg.jpg",
        "--guard-app",
        "com.example.app",
        "--out",
        "/tmp/final.jpg",
    ]

    # 4. daemon._FORWARDED_ENV_VARS contains all 6 new Batch 2 env vars
    for key in (
        "IAP_SNAP_PRESET",
        "IAP_SNAP_MAX_WIDTH",
        "IAP_SNAP_QUALITY",
        "IAP_WDA_MJPEG_PORT",
        "IAP_WDA_MJPEG_URL",
        "IAP_LOCK_TIMEOUT",
    ):
        assert key in daemon_mod._FORWARDED_ENV_VARS


def test_stream_slot_wait_stable_with_roi_and_frame_id_guard(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    dev = DeviceInfo(udid="SLOT-STAB-GUARD", name="iPhone", kind="physical", state="connected")
    be = _VisualFakeBackend(dev, fg_app="com.example.video")
    slot = FrameSlot(udid=dev.udid)

    # Frame A & B have different top video halves, identical bottom half (ROI: 0,0.6,1.0,0.4)
    img_a = Image.new("RGB", (540, 1170), color=(40, 40, 40))
    ImageDraw.Draw(img_a).rectangle([0, 0, 540, 500], fill=(10, 10, 10))
    ImageDraw.Draw(img_a).rectangle([140, 960, 400, 1100], fill=(220, 220, 220))

    img_b = Image.new("RGB", (540, 1170), color=(40, 40, 40))
    ImageDraw.Draw(img_b).rectangle([0, 0, 540, 500], fill=(250, 250, 250))
    ImageDraw.Draw(img_b).rectangle([140, 960, 400, 1100], fill=(220, 220, 220))

    f1 = slot.put(_make_jpeg_bytes(img_a), width=540, height=1170, screen_size=(393, 852))

    class _FakeStreamMgr:
        def get_slot(self, udid: str) -> FrameSlot | None:
            return slot if udid == dev.udid else None

        def get_frame_by_id(self, fid: str):
            return slot.get_by_id(fid)

    fake_mgr = _FakeStreamMgr()
    monkeypatch.setattr(stream_mod, "get_stream_manager", lambda: fake_mgr)
    monkeypatch.setattr("ios_autopilot.actions.get_stream_manager", lambda: fake_mgr)
    monkeypatch.setattr("ios_autopilot.actions.get_backend", lambda *a, **kw: be)
    monkeypatch.setattr("ios_autopilot.cli.resolve_device", lambda *a, **kw: dev)

    def push_second() -> None:
        time.sleep(0.03)
        slot.put(_make_jpeg_bytes(img_b), width=540, height=1170, screen_size=(393, 852))

    t = threading.Thread(target=push_second, daemon=True)
    t.start()
    out_jpg = tmp_path / "slot_stable.jpg"
    ws = wait_until_stable(
        dev,
        be,
        roi="0,0.6,1.0,0.4",
        max_ms=850,
        mad_threshold=1.5,
        out_path=str(out_jpg),
    )
    t.join(timeout=1.0)
    assert ws["stable"] is True
    assert ws["source"] == "stream_slot"
    assert ws["frames_checked"] == 2
    assert out_jpg.exists()
    assert be.screenshot_calls == 0

    # Guard using stream frame_id directly (f1 vs latest img_b at bottom button -> PASS via stream_slot)
    runner = CliRunner()
    r = runner.invoke(
        cli,
        ["--no-daemon", "--json", "click", "--xy", "196,750", "--guard-ref", f1.frame_id],
    )
    assert r.exit_code == 0, r.output
    data = json.loads(r.output)
    assert data["ok"] is True
    assert data["guard"]["passed"] is True
    assert data["guard"]["guard_source"] == "stream_slot"
    assert data["guard"]["roi_mad"] < 1.0
    assert be.taps == [(196, 750)]

    # Swipe with --wait-stable --out
    def push_swipe_frames() -> None:
        time.sleep(0.03)
        slot.put(_make_jpeg_bytes(img_b), width=540, height=1170, screen_size=(393, 852))

    t2 = threading.Thread(target=push_swipe_frames, daemon=True)
    t2.start()
    sw_out = tmp_path / "swipe_out.jpg"
    r_sw = runner.invoke(
        cli,
        ["--no-daemon", "--json", "swipe", "up", "--wait-stable", "--out", str(sw_out)],
    )
    t2.join(timeout=1.0)
    assert r_sw.exit_code == 0, r_sw.output
    sw_data = json.loads(r_sw.output)
    assert sw_data["wait_stable"]["stable"] is True
    assert sw_data["screenshot"] == str(sw_out.resolve())
    assert sw_out.exists()


# ---------------------------------------------------------------------------
# QA Regression Tests (P2 #5, #6, #8, #9, #12)
# ---------------------------------------------------------------------------


def test_wait_semantic_plus_wait_stable_runs_both_stages(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from ios_autopilot.models import Bounds, UIElement

    dev = DeviceInfo(udid="WAIT-COMBO-1", name="iPhone", kind="physical", state="connected")
    snaps = [
        TreeSnapshot(udid=dev.udid, backend="wda", screen_width=393, screen_height=852, elements=[]),
        TreeSnapshot(
            udid=dev.udid,
            backend="wda",
            screen_width=393,
            screen_height=852,
            elements=[UIElement(index=1, role="StaticText", label="Loaded", bounds=Bounds(10, 100, 80, 24))],
        ),
    ]
    steady = Image.new("RGB", (540, 1170), color=(90, 90, 90))
    be = _VisualFakeBackend(dev, frames=[steady, steady], fg_app="com.example.combo")
    tree_calls = 0

    def fake_get_tree(**kw: Any) -> TreeSnapshot:
        nonlocal tree_calls
        s = snaps[min(tree_calls, len(snaps) - 1)]
        tree_calls += 1
        return s

    be.get_tree = fake_get_tree  # type: ignore[method-assign]
    monkeypatch.setattr("ios_autopilot.cli.resolve_device", lambda *a, **kw: dev)
    monkeypatch.setattr("ios_autopilot.actions.get_backend", lambda *a, **kw: be)
    monkeypatch.setattr(stream_mod, "get_stream_manager", lambda: StreamManager())

    out_jpg = tmp_path / "combo.jpg"
    runner = CliRunner()
    r = runner.invoke(
        cli,
        ["--no-daemon", "--json", "wait", "Loaded", "--timeout", "2", "--interval", "0.05", "--wait-stable", "-o", str(out_jpg)],
    )
    assert r.exit_code == 0, r.output
    data = json.loads(r.output)
    assert data["ok"] is True
    assert data["matched"] is True
    assert data["polls"] == 2
    assert data["stable"] is True
    assert data["wait_stable"]["stable"] is True
    assert data["screenshot"] == str(out_jpg.resolve())
    assert out_jpg.exists()
    # P2 #6: fg_app persisted in ref meta when wait_until_stable saves --out
    meta = load_ref_meta(str(out_jpg))
    assert meta is not None and meta["fg_app"] == "com.example.combo"


def test_wait_until_stable_falls_back_to_poll_when_stream_stalls(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    dev = DeviceInfo(udid="STAB-STALL-1", name="iPhone", kind="physical", state="connected")
    steady = Image.new("RGB", (540, 1170), color=(77, 77, 77))
    be = _VisualFakeBackend(dev, frames=[steady, steady], fg_app="com.example.stall")
    slot = FrameSlot(udid=dev.udid)
    # Only 1 frame ever enters the slot -> slot.wait_next stalls after 0.35s!
    slot.put(_make_jpeg_bytes(steady), width=540, height=1170, screen_size=(393, 852))

    class _StallStreamMgr:
        def get_slot(self, udid: str) -> FrameSlot | None:
            return slot if udid == dev.udid else None

    monkeypatch.setattr(stream_mod, "get_stream_manager", lambda: _StallStreamMgr())
    out_jpg = tmp_path / "stall_out.jpg"
    ws = wait_until_stable(dev, be, max_ms=850, mad_threshold=1.5, out_path=str(out_jpg))
    assert ws["stable"] is True
    assert ws["source"] == "poll_fallback"
    assert be.screenshot_calls >= 1
    meta = load_ref_meta(str(out_jpg))
    assert meta is not None and meta["fg_app"] == "com.example.stall"


def test_iap_snap_max_width_zero_and_daemon_stream_error_and_parity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # P2 #8: IAP_SNAP_MAX_WIDTH=0 honored
    monkeypatch.delenv("IAP_SNAP_PRESET", raising=False)
    monkeypatch.delenv("IAP_SNAP_QUALITY", raising=False)
    monkeypatch.setenv("IAP_SNAP_MAX_WIDTH", "0")
    assert _resolve_snap_options() == (0, 72)

    # P2 #9: start_daemon --stream when already running surfaces stream error and CLI exits 1
    monkeypatch.setattr(daemon_mod, "is_daemon_running", lambda p: True)
    monkeypatch.setattr(
        daemon_mod,
        "daemon_stream_start",
        lambda **kw: {"ok": False, "error": "no device connected"},
    )
    monkeypatch.setattr(
        daemon_mod,
        "daemon_status",
        lambda p: {"ok": True, "running": True, "pid": 42, "socket": p, "streams": {}},
    )
    st = daemon_mod.start_daemon(socket_path="/tmp/fake.sock", stream=True)
    assert st["ok"] is False
    assert st["stream"]["ok"] is False
    assert "no device connected" in st["error"]

    monkeypatch.setattr("ios_autopilot.cli.start_daemon", lambda **kw: st)
    runner = CliRunner()
    r_ds = runner.invoke(cli, ["--no-daemon", "--json", "daemon", "start", "--stream"])
    assert r_ds.exit_code == 1
    assert json.loads(r_ds.output)["ok"] is False

    # P2 #12: --guard-pkg alias, --lock-timeout forwarding, record start default fps=20
    dev = DeviceInfo(udid="PARITY-1", name="iPhone", kind="physical", state="connected")
    monkeypatch.setattr("ios_autopilot.cli.resolve_device", lambda *a, **kw: dev)

    seen_click: list[dict[str, Any]] = []
    monkeypatch.setattr(
        "ios_autopilot.cli.action_click",
        lambda d, **kw: seen_click.append(kw) or {"ok": True, "x": 10, "y": 20, "backend": "wda", "elapsed_ms": 5.0},
    )
    r_clk = runner.invoke(
        cli,
        ["--no-daemon", "click", "--xy", "10,20", "--guard-pkg", "com.example.pkg", "--lock-timeout", "2.5"],
    )
    assert r_clk.exit_code == 0, r_clk.output
    assert seen_click[-1]["guard_app"] == "com.example.pkg"
    assert seen_click[-1]["lock_timeout"] == 2.5

    seen_rec: list[dict[str, Any]] = []

    class _CapRecMgr:
        def start_recording(self, d, **kw):
            seen_rec.append(kw)
            return {"ok": True, "udid": d.udid, "mode": "simctl", "path": "/tmp/a.mp4", "fps": kw["fps"], "max_size": kw["max_size"], "pid": 1}

    monkeypatch.setattr("ios_autopilot.cli.get_record_manager", lambda: _CapRecMgr())
    r_rec = runner.invoke(cli, ["--no-daemon", "record", "start"])
    assert r_rec.exit_code == 0, r_rec.output
    assert seen_rec[-1]["max_size"] == 540
    assert seen_rec[-1]["fps"] == 20

    # batch.py ignores record/.mp4 in screenshots and supports lock_timeout & guard_pkg
    from ios_autopilot.batch import _extract_screenshot_path

    assert _extract_screenshot_path("record", {"ok": True, "path": "/tmp/out.mp4"}, "") is None
    assert _extract_screenshot_path("click", {"screenshot": "/tmp/out.mp4"}, "") is None
    steps = parse_batch_steps(
        commands_text=json.dumps([{"cmd": "click", "xy": "1,2", "guard_pkg": "com.a", "lock_timeout": 3.0}])
    )
    assert steps == [["click", "--xy", "1,2", "--guard-pkg", "com.a", "--lock-timeout", "3.0"]]

    # Plugin manifests bumped to 0.7.1
    root = Path(__file__).resolve().parent.parent
    p_json = json.loads((root / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))
    m_json = json.loads((root / ".claude-plugin" / "marketplace.json").read_text(encoding="utf-8"))
    assert p_json["version"] == "0.7.1"
    assert m_json["version"] == "0.7.1"
    assert m_json["plugins"][0]["version"] == "0.7.1"


