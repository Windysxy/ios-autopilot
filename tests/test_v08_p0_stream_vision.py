"""Unit tests for v0.8-P0 stream.py & vision.py upgrades (Rev 4 spec)."""

from __future__ import annotations

import io
import json
import os
import struct
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from ios_autopilot import stream as stream_mod
from ios_autopilot import vision as vision_mod
from ios_autopilot.backends import IOSBackend
from ios_autopilot.models import Bounds, DeviceInfo, TreeSnapshot, UIElement
from ios_autopilot.stream import (
    FrameData,
    FrameSlot,
    IOSStreamWorker,
    RecordManager,
    _axe_supports_stream_video,
    _downsample_jpeg_bytes,
    parse_raw_length_prefixed_stream,
)
from ios_autopilot.vision import (
    annotate_som,
    load_latest_ref_meta,
    load_ref_meta,
    load_ref_meta_by_frame,
    save_ref_meta,
    slot_frame_meets_resolution,
    wait_until_stable,
)


def _make_jpeg(color: tuple[int, int, int], size: tuple[int, int] = (540, 1170), quality: int = 80) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color=color).save(buf, format="JPEG", quality=quality)
    return buf.getvalue()


class _CountingFakeBackend(IOSBackend):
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
        self._idx = 0
        self.screenshot_calls = 0
        self.fg_app = fg_app

    def get_foreground_app(self) -> str | None:
        return self.fg_app

    def get_screen_size(self) -> tuple[int, int]:
        return (393, 852)

    def get_tree(self, **kw: Any) -> TreeSnapshot:
        return TreeSnapshot(udid=self.device.udid, backend="wda", screen_width=393, screen_height=852)

    def tap(self, x: int, y: int) -> dict[str, Any]:
        return {"ok": True, "x": x, "y": y}

    def type_text(self, text: str, clear: bool = False, verify: bool = True) -> dict[str, Any]:
        return {"ok": True, "text": text}

    def swipe(self, x1: int, y1: int, x2: int, y2: int, duration_s: float = 0.35) -> dict[str, Any]:
        return {"ok": True}

    def press_key(self, key: str) -> dict[str, Any]:
        return {"ok": True, "key": key}

    def screenshot(self, out_path: str) -> str:
        self.screenshot_calls += 1
        img = self._frames[min(self._idx, len(self._frames) - 1)]
        self._idx += 1
        img.save(out_path, format="PNG")
        return out_path

    def open_app(self, target: str, **kw: Any) -> dict[str, Any]:
        return {"ok": True, "target": target}


# ---------------------------------------------------------------------------
# 1. FrameSlot.stream_alive + wait_until_stable static-frame & fallback
# ---------------------------------------------------------------------------


def test_frame_slot_stream_alive_and_get_latest_no_age_limit() -> None:
    slot = FrameSlot(udid="ALIVE-DEV-1")
    assert slot.stream_alive is False
    assert slot.last_io_monotonic == 0.0

    frame = slot.put(_make_jpeg((40, 80, 120)), width=540, height=1170, screen_size=(393, 852))
    assert slot.last_io_monotonic > 0.0

    # Simulate static frame aged > 3.5 seconds
    frame._monotonic = time.monotonic() - 3.5
    assert slot.get_latest(max_age_ms=1500.0) is None
    assert slot.get_latest(max_age_ms=None) is frame
    assert slot.get_latest(max_age_ms=0.0) is frame
    assert slot.get_latest(max_age_ms=-10.0) is frame

    slot.set_alive(True)
    assert slot.stream_alive is True
    slot.set_alive(False)
    assert slot.stream_alive is False


def test_wait_until_stable_static_live_stream_no_fallback_even_over_3s_old(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    dev = DeviceInfo(udid="STATIC-LIVE-1", name="iPhone", kind="physical", state="connected")
    be = _CountingFakeBackend(dev, fg_app="com.example.static")
    slot = FrameSlot(udid=dev.udid)
    slot.set_alive(True)
    frame = slot.put(_make_jpeg((90, 120, 150), size=(621, 1344)), width=621, height=1344, screen_size=(393, 852))
    # Age frame by > 3 seconds to emulate a completely static live MJPEG stream
    frame._monotonic = time.monotonic() - 3.6

    class _FakeStreamMgr:
        def get_slot(self, udid: str) -> FrameSlot | None:
            return slot if udid == dev.udid else None

    monkeypatch.setattr(stream_mod, "get_stream_manager", lambda: _FakeStreamMgr())

    out_jpg = tmp_path / "static_stable.jpg"
    res = wait_until_stable(dev, be, max_ms=850, mad_threshold=1.5, out_path=str(out_jpg), max_width=540, quality=60)

    assert res["ok"] is True
    assert res["stable"] is True
    assert res["timed_out"] is False
    assert res["final_mad"] == 0.0
    assert res["source"] == "stream_slot"
    assert res["frame_id"] == frame.frame_id
    assert be.screenshot_calls == 0
    assert out_jpg.exists()

    meta = load_ref_meta(str(out_jpg))
    assert meta is not None
    assert meta["output_size"] == [res["width"], res["height"]]
    assert meta["native_pixel_size"] == [621, 1344]
    assert meta["screen_size"] == [393, 852]


def test_wait_until_stable_disconnected_stream_falls_back_to_poll(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    dev = DeviceInfo(udid="DISC-FB-1", name="iPhone", kind="physical", state="connected")
    steady = Image.new("RGB", (540, 1170), color=(60, 60, 60))
    be = _CountingFakeBackend(dev, frames=[steady, steady], fg_app="com.example.disc")
    slot = FrameSlot(udid=dev.udid)
    slot.set_alive(False)
    stale_frame = slot.put(_make_jpeg((60, 60, 60)), width=540, height=1170, screen_size=(393, 852))
    stale_frame._monotonic = time.monotonic() - 4.0

    class _FakeStreamMgr:
        def get_slot(self, udid: str) -> FrameSlot | None:
            return slot if udid == dev.udid else None

    monkeypatch.setattr(stream_mod, "get_stream_manager", lambda: _FakeStreamMgr())

    out_jpg = tmp_path / "disc_fallback.jpg"
    res = wait_until_stable(dev, be, max_ms=850, mad_threshold=1.5, out_path=str(out_jpg))

    assert res["ok"] is True
    assert res["stable"] is True
    assert res["source"] == "poll_fallback"
    assert be.screenshot_calls >= 2
    assert out_jpg.exists()


# ---------------------------------------------------------------------------
# 2. slot_frame_meets_resolution
# ---------------------------------------------------------------------------


def test_slot_frame_meets_resolution_thresholds() -> None:
    f621 = FrameData(
        frame_id="f_1",
        seq=1,
        timestamp=time.time(),
        jpeg_bytes=b"",
        width=621,
        height=1344,
    )
    f540 = FrameData(
        frame_id="f_2",
        seq=2,
        timestamp=time.time(),
        jpeg_bytes=b"",
        width=540,
        height=1170,
    )
    f1080 = FrameData(
        frame_id="f_3",
        seq=3,
        timestamp=time.time(),
        jpeg_bytes=b"",
        width=1080,
        height=2340,
    )

    assert slot_frame_meets_resolution(None, 540) is False
    assert slot_frame_meets_resolution(f621, 0) is False
    assert slot_frame_meets_resolution(f621, -1) is False

    # 621px frame: allows 540px agent preset, rejects 1080px standard preset
    assert slot_frame_meets_resolution(f621, 540) is True
    assert slot_frame_meets_resolution(f621, 720) is True  # 621 >= 612 (720 * 0.85)
    assert slot_frame_meets_resolution(f621, 1080) is False  # 621 < 918 (1080 * 0.85)

    # 540px frame: allows 540px agent, rejects 720px & 1080px
    assert slot_frame_meets_resolution(f540, 540) is True
    assert slot_frame_meets_resolution(f540, 720) is False
    assert slot_frame_meets_resolution(f540, 1080) is False

    # 1080px frame: allows 1080px standard
    assert slot_frame_meets_resolution(f1080, 1080) is True


# ---------------------------------------------------------------------------
# 3. save_ref_meta / _REF_META_CACHE / load_latest_ref_meta / annotate_som
# ---------------------------------------------------------------------------


def test_save_ref_meta_persists_sizes_and_updates_cache(tmp_path: Path) -> None:
    img_a = tmp_path / "cap_a.jpg"
    img_b = tmp_path / "cap_b.jpg"
    img_a.write_bytes(_make_jpeg((10, 20, 30), size=(540, 1170)))
    img_b.write_bytes(_make_jpeg((40, 50, 60), size=(720, 1560)))

    udid = "META-DEV-01"
    saved_a = save_ref_meta(
        str(img_a),
        screen_size=(393, 852),
        output_size=(540, 1170),
        native_pixel_size=(1179, 2556),
        fg_app="com.example.one",
        frame_id="f_meta_a_1",
        udid=udid,
        session=None,
    )
    save_ref_meta(
        str(img_b),
        screen_size=(393, 852),
        output_size=(720, 1560),
        native_pixel_size=(1179, 2556),
        fg_app="com.example.two",
        frame_id="f_meta_b_2",
        udid=udid,
        session="worker-alpha",
    )

    # Check in-memory _REF_META_CACHE keys directly
    norm_a = os.path.realpath(os.path.abspath(str(img_a)))
    assert (udid, "") in vision_mod._REF_META_CACHE
    assert (udid, "worker-alpha") in vision_mod._REF_META_CACHE
    assert "f_meta_a_1" in vision_mod._REF_META_CACHE
    assert norm_a in vision_mod._REF_META_CACHE

    # Check lookup helpers and session isolation
    latest_default = load_latest_ref_meta(udid)
    latest_alpha = load_latest_ref_meta(udid, session="worker-alpha")
    by_frame = load_ref_meta_by_frame("f_meta_b_2")

    assert saved_a["output_size"] == [540, 1170]
    assert latest_default is not None and latest_default["frame_id"] == "f_meta_a_1"
    assert latest_default["output_size"] == [540, 1170]
    assert latest_default["native_pixel_size"] == [1179, 2556]
    assert latest_default["screen_size"] == [393, 852]

    assert latest_alpha is not None and latest_alpha["frame_id"] == "f_meta_b_2"
    assert latest_alpha["output_size"] == [720, 1560]
    assert by_frame is not None and by_frame["fg_app"] == "com.example.two"

    # Clear in-memory cache and confirm disk JSON persistence works across restarts
    with vision_mod._REF_META_LOCK:
        vision_mod._REF_META_CACHE.pop((udid, ""), None)
        vision_mod._REF_META_CACHE.pop(norm_a, None)

    reloaded_path = load_ref_meta(str(img_a))
    reloaded_latest = load_latest_ref_meta(udid)
    assert reloaded_path is not None
    assert reloaded_path["output_size"] == [540, 1170]
    assert reloaded_path["native_pixel_size"] == [1179, 2556]
    assert reloaded_path["screen_size"] == [393, 852]
    assert reloaded_latest is not None
    assert reloaded_latest["frame_id"] == "f_meta_a_1"


def test_annotate_som_returns_original_dimensions(tmp_path: Path) -> None:
    src = tmp_path / "native.png"
    out = tmp_path / "som.jpg"
    Image.new("RGB", (1179, 2556), color=(25, 25, 25)).save(src, format="PNG")
    elems = [UIElement(index=1, role="Button", label="OK", bounds=Bounds(100, 200, 120, 44))]

    res = annotate_som(str(src), elems, screen_width=393, screen_height=852, out_path=str(out), max_width=540, quality=70)
    assert res["width"] == 540
    assert res["original_width"] == 1179
    assert res["original_height"] == 2556
    assert res["marks"] == 1


# ---------------------------------------------------------------------------
# 4. Physical WDA MJPEG settings tuning & stream_alive lifecycle
# ---------------------------------------------------------------------------


def test_mjpeg_worker_tunes_wda_settings_and_tracks_stream_alive() -> None:
    received_settings: list[dict[str, Any]] = []
    stop_mjpeg = threading.Event()
    mjpeg_jpg = _make_jpeg((12, 34, 56), size=(589, 1278))

    class _WDAHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            if self.path == "/status":
                body = json.dumps({"sessionId": "SID-TEST-99", "value": {"ready": True}}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length).decode("utf-8")
            if self.path == "/session/SID-TEST-99/appium/settings":
                received_settings.append(json.loads(raw))
                body = json.dumps({"value": {}}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

        def log_message(self, format: str, *args: Any) -> None:
            pass

    class _MJPEGHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            self.send_response(200)
            self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=BoundaryString")
            self.end_headers()
            try:
                part = (
                    b"--BoundaryString\r\n"
                    b"Content-Type: image/jpeg\r\n"
                    + f"Content-Length: {len(mjpeg_jpg)}\r\n\r\n".encode("ascii")
                    + mjpeg_jpg
                    + b"\r\n"
                )
                self.wfile.write(part)
                self.wfile.flush()
                stop_mjpeg.wait(timeout=3.0)
            except OSError:
                pass

        def log_message(self, format: str, *args: Any) -> None:
            pass

    wda_srv = HTTPServer(("127.0.0.1", 0), _WDAHandler)
    mjpeg_srv = HTTPServer(("127.0.0.1", 0), _MJPEGHandler)
    wda_port = wda_srv.server_address[1]
    mjpeg_port = mjpeg_srv.server_address[1]
    threading.Thread(target=wda_srv.serve_forever, daemon=True).start()
    threading.Thread(target=mjpeg_srv.serve_forever, daemon=True).start()

    dev = DeviceInfo(udid="PHYS-TUNE-1", name="iPhone", kind="physical", state="connected")
    worker = IOSStreamWorker(
        dev,
        mjpeg_url=f"http://127.0.0.1:{mjpeg_port}/",
        wda_url=f"http://127.0.0.1:{wda_port}",
        max_size=540,
        fps=20,
    )
    try:
        worker.start()
        f = worker.slot.wait_next(after_seq=0, timeout_s=3.0)
        assert f is not None
        assert worker.slot.stream_alive is True
        assert worker.stats()["stream_alive"] is True
        assert received_settings
        cfg = received_settings[0]["settings"]
        assert cfg["mjpegScalingFactor"] == 50
        assert cfg["mjpegServerScreenshotQuality"] == 60
        assert cfg["mjpegServerFramerate"] == 15  # capped at min(fps=20, 15)
        assert cfg["mjpegFixOrientation"] is True
    finally:
        stop_mjpeg.set()
        worker.stop()
        wda_srv.shutdown()
        wda_srv.server_close()
        mjpeg_srv.shutdown()
        mjpeg_srv.server_close()

    assert worker.slot.stream_alive is False
    assert worker.stats()["stream_alive"] is False


# ---------------------------------------------------------------------------
# 5. Simulator raw stream parser, R3-4 Pillow draft() downsampling, simctl fallback
# ---------------------------------------------------------------------------


def test_parse_raw_length_prefixed_stream_and_r34_downsample() -> None:
    jpg1 = _make_jpeg((10, 100, 200), size=(1179, 2556), quality=85)
    jpg2 = _make_jpeg((200, 50, 80), size=(1290, 2796), quality=85)

    wire = struct.pack(">I", len(jpg1)) + jpg1 + struct.pack(">I", len(jpg2)) + jpg2

    class _ChunkedReader:
        def __init__(self, data: bytes) -> None:
            self._data = data
            self._pos = 0

        def read(self, n: int) -> bytes:
            # Deliberately return small chunks to exercise _read_exact across boundaries
            if self._pos >= len(self._data):
                return b""
            take = min(n, 37, len(self._data) - self._pos)
            out = self._data[self._pos : self._pos + take]
            self._pos += take
            return out

    frames = list(parse_raw_length_prefixed_stream(_ChunkedReader(wire)))
    assert frames == [jpg1, jpg2]

    # R3-4: Downsample 1179x2556 -> width <= 540 and verify tiny memory across 32 frames (< 1MB)
    ds_bytes, w, h = _downsample_jpeg_bytes(jpg1, max_size=540, quality=70)
    assert w == 540
    assert h == 1171
    assert len(ds_bytes) * 32 < 1024 * 1024


def test_simulator_loop_axe_raw_stream_capability_cache_and_downsample(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    help_calls: list[list[str]] = []
    spawned: list[tuple[list[str], dict[str, str]]] = []
    big_jpg = _make_jpeg((30, 150, 220), size=(1179, 2556), quality=80)
    wire = struct.pack(">I", len(big_jpg)) + big_jpg

    def fake_run(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[Any]:
        if "--help" in cmd:
            help_calls.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 0, stdout="SUBCOMMANDS:\n  stream-video  Stream screen frames", stderr="")
        return subprocess.CompletedProcess(cmd, 1, stdout=b"", stderr=b"unused")

    class _FakeAxeProc:
        def __init__(self) -> None:
            self.stdout = io.BytesIO(wire)
            self._rc: int | None = None

        def poll(self) -> int | None:
            return self._rc

        def terminate(self) -> None:
            self._rc = 0

        def kill(self) -> None:
            self._rc = -9

        def wait(self, timeout: float | None = None) -> int:
            self._rc = 0
            return 0

    def fake_popen(cmd: list[str], **kw: Any) -> _FakeAxeProc:
        spawned.append((list(cmd), dict(kw.get("env") or {})))
        return _FakeAxeProc()

    fake_axe_path = "/tmp/fake-axe-bin-v08-test"
    stream_mod._AXE_STREAM_VIDEO_CAP_CACHE.pop(fake_axe_path, None)

    monkeypatch.setattr(stream_mod, "find_executable", lambda name: fake_axe_path if name == "axe" else "/usr/bin/xcrun")
    monkeypatch.setattr(stream_mod.subprocess, "run", fake_run)
    monkeypatch.setattr(stream_mod.subprocess, "Popen", fake_popen)

    # Probe twice -> cached in-process after first call
    assert _axe_supports_stream_video(fake_axe_path) is True
    assert _axe_supports_stream_video(fake_axe_path) is True
    assert len(help_calls) == 1

    dev = DeviceInfo(udid="SIM-AXE-RAW-1", name="iPhone Sim", kind="simulator", state="booted")
    worker = IOSStreamWorker(dev, max_size=540, fps=15)
    worker.start()
    try:
        frame = worker.slot.wait_next(after_seq=0, timeout_s=2.0)
        assert frame is not None
        assert frame.width == 540
        assert frame.height <= 1172
    finally:
        worker.stop()

    assert spawned
    cmd, env = spawned[0]
    assert cmd[:4] == [fake_axe_path, "stream-video", "--udid", dev.udid]
    assert "--format" in cmd and cmd[cmd.index("--format") + 1] == "raw"
    assert "mjpeg" not in cmd
    assert cmd[cmd.index("--fps") + 1] == "10"  # min(15, 10)
    assert cmd[cmd.index("--quality") + 1] == "70"
    assert env.get("AXE_NO_TESTMANAGERD_RESTART") == "1"


def test_simulator_loop_simctl_stdout_jpeg_fallback_zero_disk_writes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    big_jpg = _make_jpeg((180, 90, 45), size=(1290, 2796), quality=80)
    run_cmds: list[list[str]] = []

    def fake_run(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[Any]:
        run_cmds.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, stdout=big_jpg, stderr=b"")

    # Fail if NamedTemporaryFile is ever used in the simctl fallback loop
    def fail_tempfile(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("simctl stdout JPEG fallback must not write temp files to disk")

    monkeypatch.setattr(stream_mod, "find_executable", lambda name: "/usr/bin/xcrun" if name == "xcrun" else None)
    monkeypatch.setattr(stream_mod.subprocess, "run", fake_run)
    monkeypatch.setattr(stream_mod.tempfile, "NamedTemporaryFile", fail_tempfile)

    dev = DeviceInfo(udid="SIM-STDOUT-JPG-1", name="iPhone Sim", kind="simulator", state="booted")
    worker = IOSStreamWorker(dev, max_size=540, fps=10)
    worker.start()
    try:
        frame = worker.slot.wait_next(after_seq=0, timeout_s=2.0)
        assert frame is not None
        assert frame.width == 540
        assert worker.slot.stream_alive is True
        assert worker.mode == "simulator_poll"
    finally:
        worker.stop()

    assert worker.slot.stream_alive is False
    assert run_cmds
    assert run_cmds[0] == ["/usr/bin/xcrun", "simctl", "io", dev.udid, "screenshot", "--type=jpeg", "-"]


# ---------------------------------------------------------------------------
# 6. RecordManager (udid, session) isolation & _TeeRecordingSession mapping
# ---------------------------------------------------------------------------


def test_record_manager_session_isolation_written_frame_mapping_and_last_analysis(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    dev = DeviceInfo(udid="REC-SESS-1", name="iPhone", kind="physical", state="connected")
    slot = FrameSlot(udid=dev.udid)
    slot.set_alive(True)

    class _FakeStdin:
        def __init__(self, out_file: Path) -> None:
            self.out_file = out_file
            self.writes = 0

        def write(self, data: bytes) -> int:
            self.writes += 1
            return len(data)

        def flush(self) -> None:
            pass

        def close(self) -> None:
            self.out_file.write_bytes(b"mp4-content")

    class _FakeProc:
        def __init__(self, pid: int, out_file: Path) -> None:
            self.pid = pid
            self.stdin = _FakeStdin(out_file)
            self.stderr = None
            self.returncode: int | None = None

        def poll(self) -> int | None:
            return self.returncode

        def wait(self, timeout: float | None = None) -> int:
            self.returncode = 0
            return 0

    pid_seq = [3001, 3002]

    def fake_popen(cmd: list[str], **kw: Any) -> _FakeProc:
        return _FakeProc(pid_seq.pop(0), Path(cmd[-1]))

    class _FakeStreamMgr:
        def get_slot(self, udid: str) -> FrameSlot | None:
            return slot if udid == dev.udid else None

    monkeypatch.setattr(stream_mod, "get_stream_manager", lambda: _FakeStreamMgr())
    monkeypatch.setattr(stream_mod, "find_executable", lambda name: "/opt/homebrew/bin/ffmpeg" if name == "ffmpeg" else None)
    monkeypatch.setattr(stream_mod.subprocess, "Popen", fake_popen)

    mgr = RecordManager()
    f0 = slot.put(_make_jpeg((100, 100, 100)), width=540, height=1170, screen_size=(393, 852))

    # Start two isolated sessions on the same UDID: default ("") and "sess_a"
    out_default = tmp_path / "default.mp4"
    out_sess_a = tmp_path / "sess_a.mp4"
    r_def = mgr.start_recording(dev, out_path=str(out_default), fps=15, analyze=True, annotate=False)
    r_sa = mgr.start_recording(dev, out_path=str(out_sess_a), fps=15, analyze=True, annotate=True, session="sess_a")

    assert r_def["ok"] is True and "session" not in r_def
    assert r_sa["ok"] is True and r_sa["session"] == "sess_a" and r_sa["annotate"] is True

    # Record action events scoped to sess_a
    assert mgr.record_action_event(dev.udid, {"action": "tap", "x": 196, "y": 420}, session="sess_a") is True

    # Push 2 more frames and wait for both tee sessions to ingest them
    f1 = slot.put(_make_jpeg((0, 0, 0)), width=540, height=1170, screen_size=(393, 852))
    f2 = slot.put(_make_jpeg((100, 100, 100)), width=540, height=1170, screen_size=(393, 852))
    deadline = time.perf_counter() + 2.0
    while time.perf_counter() < deadline:
        st_a = mgr.status(dev.udid, session="sess_a")
        st_d = mgr.status(dev.udid)
        if st_a.get("frames_written", 0) >= 3 and st_d.get("frames_written", 0) >= 3:
            break
        time.sleep(0.01)

    assert mgr.status(dev.udid)["recording"] is True
    assert mgr.status(dev.udid, session="sess_a")["recording"] is True
    all_status = mgr.status()
    assert dev.udid in all_status
    assert f"{dev.udid}:sess_a" in all_status

    # Stop sess_a with annotation payload
    stop_a, payload_a = mgr.stop_recording_with_payload(dev.udid, session="sess_a")
    assert stop_a["ok"] is True
    assert stop_a["session"] == "sess_a"
    assert payload_a is not None
    assert payload_a["annotate"] is True
    assert payload_a["screen_size"] == [393, 852]
    assert len(payload_a["action_events"]) == 1
    assert payload_a["action_events"][0]["action"] == "tap"
    assert payload_a["action_events"][0]["frame_id"] == f0.frame_id

    # Verify exact (mp4_frame_idx, frame_id, _monotonic) written-frame mapping
    written = payload_a["written_frames"]
    assert len(written) >= 3
    assert [row[0] for row in written] == list(range(len(written)))
    assert written[0] == (0, f0.frame_id, f0._monotonic)
    assert written[-1][1] == f2.frame_id
    assert written[-1][2] == f2._monotonic
    assert any(row[1] == f1.frame_id for row in written)

    # Default session is still active while sess_a is stopped
    assert mgr.status(dev.udid, session="sess_a")["recording"] is False
    assert mgr.status(dev.udid)["recording"] is True
    assert mgr.get_last_analysis(dev.udid, session="sess_a") is not None
    assert mgr.get_last_analysis(dev.udid) is None

    stop_def = mgr.stop_recording(dev.udid)
    assert stop_def["ok"] is True
    last_def = mgr.get_last_analysis(dev.udid)
    assert last_def is not None
    assert last_def["frames_analyzed"] >= 3
    assert last_def["session"] == ""

    # analyze_recording also caches last_analysis per (udid, session)
    monkeypatch.setattr(
        stream_mod,
        "analyze_video_file",
        lambda path, **kw: {"ok": True, "frames_analyzed": 42, "anomalies_detected": False},
    )
    analyzed = mgr.analyze_recording(str(out_sess_a), udid=dev.udid, session="sess_b")
    assert analyzed["frames_analyzed"] == 42
    cached_b = mgr.get_last_analysis(dev.udid, session="sess_b")
    assert cached_b is not None and cached_b["frames_analyzed"] == 42
