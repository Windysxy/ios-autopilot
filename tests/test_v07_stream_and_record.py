"""Unit tests for v0.7.0 stream.py (FrameSlot, MJPEG parser, IOSStreamWorker, RecordManager) and daemon RPCs."""

from __future__ import annotations

import io
import json
import os
import signal
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from ios_autopilot import daemon as daemon_mod
from ios_autopilot import stream as stream_mod
from ios_autopilot.models import DeviceInfo
from ios_autopilot.stream import (
    FrameData,
    FrameSlot,
    IOSStreamWorker,
    RecordManager,
    StreamManager,
    parse_mjpeg_stream,
)


def _make_jpeg(color: tuple[int, int, int], size: tuple[int, int] = (120, 260)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color=color).save(buf, format="JPEG", quality=80)
    return buf.getvalue()


# ---------------------------------------------------------------------------
# FrameSlot: overwrite, 16-entry ring, wait_next, drop-oldest tee sink
# ---------------------------------------------------------------------------


def test_frame_slot_overwrite_ring_and_wait_next() -> None:
    slot = FrameSlot(udid="SLOT-DEV-1", ring_size=16)
    assert slot.get_latest() is None

    ids: list[str] = []
    for i in range(18):
        f = slot.put(_make_jpeg((i * 10, 50, 100)), width=120, height=260, screen_size=(393, 852))
        ids.append(f.frame_id)

    latest = slot.get_latest(max_age_ms=1500.0)
    assert latest is not None
    assert latest.seq == 18
    assert latest.frame_id == ids[-1]
    assert latest.screen_size == (393, 852)

    # First 2 evicted, last 16 retained
    assert slot.get_by_id(ids[0]) is None
    assert slot.get_by_id(ids[1]) is None
    assert slot.get_by_id(ids[2]) is not None
    assert slot.get_by_id(ids[-1]) is not None

    # wait_next wakes up promptly when another thread puts a frame
    got: list[FrameData | None] = []

    def waiter() -> None:
        got.append(slot.wait_next(after_seq=18, timeout_s=2.0))

    t = threading.Thread(target=waiter, daemon=True)
    t.start()
    time.sleep(0.03)
    f19 = slot.put(_make_jpeg((200, 200, 200)), width=120, height=260)
    t.join(timeout=2.0)
    assert got and got[0] is not None and got[0].frame_id == f19.frame_id


def test_frame_slot_tee_sink_drop_oldest_never_stalls_producer() -> None:
    slot = FrameSlot(udid="SLOT-TEE-1")
    seen_seqs: list[int] = []
    started = threading.Event()

    def slow_sink(frame: FrameData) -> None:
        started.set()
        time.sleep(0.12)
        seen_seqs.append(frame.seq)

    slot.attach_sink(slow_sink, maxsize=2)
    try:
        t0 = time.perf_counter()
        jpg = _make_jpeg((10, 20, 30))
        slot.put(jpg, width=120, height=260)
        started.wait(timeout=1.0)
        for _ in range(10):
            slot.put(jpg, width=120, height=260)
        put_elapsed = time.perf_counter() - t0
        # Producer pushed 11 frames without blocking on the 120ms/frame slow sink!
        assert put_elapsed < 0.08
    finally:
        slot.detach_sink(slow_sink)

    # Slow sink should have dropped intermediate frames rather than queuing all 11
    assert len(seen_seqs) < 11


# ---------------------------------------------------------------------------
# parse_mjpeg_stream: Content-Length multipart & raw SOI/EOI framing
# ---------------------------------------------------------------------------


def test_parse_mjpeg_stream_content_length_and_raw_modes() -> None:
    jpg1 = _make_jpeg((255, 0, 0))
    # Inject a fake embedded EOI marker inside a synthetic JPEG-like payload to test Content-Length immunity
    jpg_with_embedded_eoi = b"\xff\xd8\xff\xe1FAKE\xff\xd9PAYLOAD\xff\xd9"
    jpg2 = _make_jpeg((0, 255, 0))

    multipart = (
        b"--BoundaryString\r\n"
        b"Content-Type: image/jpeg\r\n"
        + f"Content-Length: {len(jpg1)}\r\n\r\n".encode("ascii")
        + jpg1
        + b"\r\n--BoundaryString\r\n"
        b"Content-Type: image/jpeg\r\n"
        + f"Content-Length: {len(jpg_with_embedded_eoi)}\r\n\r\n".encode("ascii")
        + jpg_with_embedded_eoi
        + b"\r\n--BoundaryString\r\n"
        b"Content-Type: image/jpeg\r\n"
        + f"Content-Length: {len(jpg2)}\r\n\r\n".encode("ascii")
        + jpg2
        + b"\r\n"
    )
    # Feed in tiny 13-byte chunks to verify header & payload boundary splitting
    chunks = [multipart[i : i + 13] for i in range(0, len(multipart), 13)]
    parsed = list(parse_mjpeg_stream(chunks))
    assert parsed == [jpg1, jpg_with_embedded_eoi, jpg2]

    # Raw SOI/EOI mode without Content-Length
    raw_stream = b"noise" + jpg1 + b"--sep\r\n" + jpg2
    raw_chunks = [raw_stream[i : i + 17] for i in range(0, len(raw_stream), 17)]
    assert list(parse_mjpeg_stream(raw_chunks)) == [jpg1, jpg2]


# ---------------------------------------------------------------------------
# Real local HTTP MJPEG multipart streaming test + IOSStreamWorker
# ---------------------------------------------------------------------------


def test_ios_stream_worker_real_local_mjpeg_http_server() -> None:
    frames_to_send = [
        _make_jpeg((20, 20, 20)),
        _make_jpeg((120, 120, 120)),
        _make_jpeg((240, 240, 240)),
    ]
    stop_srv = threading.Event()

    class MJPEGHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            self.send_response(200)
            self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=BoundaryString")
            self.end_headers()
            try:
                for jpg in frames_to_send:
                    if stop_srv.is_set():
                        break
                    part = (
                        b"--BoundaryString\r\n"
                        b"Content-Type: image/jpeg\r\n"
                        + f"Content-Length: {len(jpg)}\r\n\r\n".encode("ascii")
                        + jpg
                        + b"\r\n"
                    )
                    self.wfile.write(part)
                    self.wfile.flush()
                    time.sleep(0.02)
                stop_srv.wait(timeout=2.0)
            except OSError:
                pass

        def log_message(self, format: str, *args: Any) -> None:
            pass

    httpd = HTTPServer(("127.0.0.1", 0), MJPEGHandler)
    port = httpd.server_address[1]
    srv_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    srv_thread.start()

    dev = DeviceInfo(udid="PHYS-HTTP-MJPEG", name="iPhone", kind="physical", state="connected")
    mgr = StreamManager()
    try:
        st = mgr.start_stream(dev, mjpeg_url=f"http://127.0.0.1:{port}/", max_size=540, fps=15, screen_size=(393, 852))
        assert st["ok"] is True
        assert st["mode"] == "mjpeg"

        slot = mgr.get_slot(dev.udid)
        assert slot is not None

        # Wait until at least 3 frames have been received
        deadline = time.perf_counter() + 3.0
        while time.perf_counter() < deadline:
            latest = slot.get_latest(max_age_ms=2000.0)
            if latest is not None and latest.seq >= 3:
                break
            time.sleep(0.02)

        latest = slot.get_latest(max_age_ms=2000.0)
        assert latest is not None and latest.seq >= 3
        assert mgr.get_frame_by_id(latest.frame_id) is latest
        assert latest.width == 120 and latest.height == 260
        assert mgr.status(dev.udid)["frames_received"] >= 3
    finally:
        stop_srv.set()
        mgr.stop_all()
        httpd.shutdown()
        httpd.server_close()


def test_ios_stream_worker_simulator_poll_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = 0

    def fake_sim_shot(udid: str, out_path: str) -> str:
        nonlocal calls
        calls += 1
        Image.new("RGB", (600, 1300), color=(calls * 20 % 255, 80, 120)).save(out_path, format="PNG")
        return out_path

    monkeypatch.setattr(stream_mod, "sim_screenshot", fake_sim_shot)
    dev = DeviceInfo(udid="SIM-STREAM-1", name="iPhone Sim", kind="simulator", state="booted")
    worker = IOSStreamWorker(dev, max_size=540, fps=15)
    worker.start()
    try:
        frame = worker.slot.wait_next(after_seq=0, timeout_s=2.0)
        assert frame is not None
        assert frame.width == 540
        assert worker.mode == "simulator_poll"
    finally:
        worker.stop()


# ---------------------------------------------------------------------------
# RecordManager: Mode 1 (stream_tee) & Mode 2 (simctl / mjpeg_direct fallback)
# ---------------------------------------------------------------------------


def test_record_manager_stream_tee_live_analyzer(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    dev = DeviceInfo(udid="REC-TEE-1", name="iPhone", kind="physical", state="connected")
    slot = FrameSlot(udid=dev.udid)
    out_mp4 = tmp_path / "tee.mp4"

    written_chunks: list[bytes] = []

    written_event = threading.Event()

    class _FakeStdin:
        def __init__(self) -> None:
            self.closed = False

        def write(self, data: bytes) -> int:
            written_chunks.append(data)
            written_event.set()
            return len(data)

        def flush(self) -> None:
            pass

        def close(self) -> None:
            self.closed = True
            out_mp4.write_bytes(b"fake-mp4-bytes")

    class _FakeProc:
        def __init__(self) -> None:
            self.pid = 7777
            self.stdin = _FakeStdin()
            self.stderr = io.BytesIO(b"")
            self.returncode = None

        def poll(self) -> int | None:
            return self.returncode

        def wait(self, timeout: float | None = None) -> int:
            self.returncode = 0
            return 0

    spawned_cmds: list[list[str]] = []

    def fake_popen(cmd: list[str], **kw: Any) -> _FakeProc:
        spawned_cmds.append(list(cmd))
        return _FakeProc()

    class _FakeStreamMgr:
        def get_slot(self, udid: str) -> FrameSlot | None:
            return slot if udid == dev.udid else None

    monkeypatch.setattr(stream_mod, "get_stream_manager", lambda: _FakeStreamMgr())
    monkeypatch.setattr(stream_mod, "find_executable", lambda name: "/opt/homebrew/bin/ffmpeg" if name == "ffmpeg" else None)
    monkeypatch.setattr(stream_mod.subprocess, "Popen", fake_popen)

    mgr = RecordManager()
    start_res = mgr.start_recording(dev, out_path=str(out_mp4), max_size=540, fps=15, analyze=True)
    assert start_res["ok"] is True
    assert start_res["mode"] == "stream_tee"
    assert "image2pipe" in spawned_cmds[0]

    # Push normal -> pure black -> normal (wait for sink drain between frames so
    # the bounded maxsize=2 drop-oldest queue never drops frame 1 on slow CI CPUs)
    for idx, color in enumerate(((120, 120, 120), (0, 0, 0), (120, 120, 120)), start=1):
        slot.put(_make_jpeg(color))
        deadline = time.perf_counter() + 2.0
        while len(written_chunks) < idx and time.perf_counter() < deadline:
            written_event.wait(timeout=0.05)
            written_event.clear()

    st = mgr.status(dev.udid)
    assert st["recording"] is True
    assert st["mode"] == "stream_tee"

    stop_res = mgr.stop_recording(dev.udid)
    assert stop_res["ok"] is True
    assert stop_res["mode"] == "stream_tee"
    assert stop_res["bytes"] > 0
    assert len(written_chunks) >= 3
    analysis = stop_res["analysis"]
    assert analysis["frames_analyzed"] >= 3
    assert analysis["black_frame_count"] >= 1
    assert analysis["flash_count"] >= 1
    assert analysis["anomalies_detected"] is True


def test_record_manager_simctl_fallback_and_stop(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    dev = DeviceInfo(udid="REC-SIM-FB-1", name="Sim", kind="simulator", state="booted")
    out_mp4 = tmp_path / "sim.mp4"
    state_file = tmp_path / "rec-state.json"

    class _FakeProc:
        pid = 8888

    spawned: list[list[str]] = []

    def fake_popen(cmd: list[str], **kw: Any) -> _FakeProc:
        spawned.append(list(cmd))
        out_mp4.write_bytes(b"simctl-mp4-data")
        return _FakeProc()

    stopped_pids: list[int] = []

    monkeypatch.setattr(stream_mod, "_record_state_path", lambda u: state_file)
    monkeypatch.setattr(stream_mod, "get_stream_manager", lambda: StreamManager())
    monkeypatch.setattr(stream_mod, "find_executable", lambda name: "/usr/bin/xcrun" if name == "xcrun" else None)
    monkeypatch.setattr(stream_mod.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(stream_mod, "_pid_alive", lambda pid: pid == 8888 and not stopped_pids)
    monkeypatch.setattr(stream_mod, "_stop_detached_pid", lambda pid, timeout=8.0: stopped_pids.append(pid))
    monkeypatch.setattr(
        stream_mod,
        "analyze_video_file",
        lambda path: {"ok": True, "frames_analyzed": 10, "anomalies_detected": False},
    )

    mgr = RecordManager()
    start_res = mgr.start_recording(dev, out_path=str(out_mp4), analyze=True)
    assert start_res["mode"] == "simctl"
    assert "recordVideo" in spawned[0]
    assert state_file.exists()

    assert mgr.status(dev.udid)["recording"] is True

    stop_res = mgr.stop_recording(dev.udid)
    assert stop_res["ok"] is True
    assert stop_res["mode"] == "simctl"
    assert stopped_pids == [8888]
    assert not state_file.exists()
    assert stop_res["analysis"]["frames_analyzed"] == 10


# ---------------------------------------------------------------------------
# Daemon RPCs: stream_start, stream_status, stream_stop & shutdown teardown
# ---------------------------------------------------------------------------


def test_daemon_stream_rpcs_and_shutdown_teardown(monkeypatch: pytest.MonkeyPatch) -> None:
    sock_path = f"/tmp/iap-test-stream-{os.getpid()}.sock"
    sim_dev = DeviceInfo(udid="DAEMON-STREAM-SIM", name="Sim", kind="simulator", state="booted")

    monkeypatch.setattr("ios_autopilot.device.resolve_device", lambda *a, **kw: sim_dev)
    monkeypatch.setattr(
        stream_mod,
        "sim_screenshot",
        lambda udid, out_path: Image.new("RGB", (200, 400), color=(90, 90, 90)).save(out_path, format="PNG") or out_path,
    )

    thread = threading.Thread(
        target=daemon_mod.serve_daemon,
        kwargs={"socket_path": sock_path, "idle_timeout": 30},
        daemon=True,
    )
    thread.start()

    try:
        deadline = time.perf_counter() + 5.0
        while time.perf_counter() < deadline:
            if daemon_mod.daemon_status(sock_path).get("running"):
                break
            time.sleep(0.05)

        res_start = daemon_mod.daemon_stream_start(udid=sim_dev.udid, max_size=540, fps=10, socket_path=sock_path)
        assert res_start["ok"] is True
        assert res_start["udid"] == sim_dev.udid

        st = daemon_mod.daemon_status(sock_path)
        assert sim_dev.udid in st["streams"]
        assert "recordings" in st

        st_stream = daemon_mod.daemon_stream_status(udid=sim_dev.udid, socket_path=sock_path)
        assert st_stream["running"] is True

        res_stop = daemon_mod.daemon_stream_stop(udid=sim_dev.udid, socket_path=sock_path)
        assert res_stop["ok"] is True
        assert res_stop["stopped"] is True
    finally:
        daemon_mod.stop_daemon(sock_path)
        thread.join(timeout=3.0)
        assert stream_mod.get_stream_manager().status() == {}


# ---------------------------------------------------------------------------
# QA Regression Tests (P1 #1, #2, #4; P2 #7, #10, #11)
# ---------------------------------------------------------------------------


def test_parse_mjpeg_stream_strips_leading_crlf_before_content_length() -> None:
    jpg_embedded = b"\xff\xd8\xff\xe1EXIF\xff\xd9BODY\xff\xd9"
    stream_bytes = (
        b"\r\n\r\n--BoundaryString\r\n"
        b"Content-Type: image/jpeg\r\n"
        + f"Content-Length: {len(jpg_embedded)}\r\n\r\n".encode("ascii")
        + jpg_embedded
        + b"\r\n\r\n"
    )
    chunks = [stream_bytes[i : i + 9] for i in range(0, len(stream_bytes), 9)]
    assert list(parse_mjpeg_stream(chunks)) == [jpg_embedded]


def test_record_tee_uses_devnull_stderr_even_downscale_and_seeds_before_attach(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import subprocess as sp

    dev = DeviceInfo(udid="REC-ORDER-1", name="iPhone", kind="physical", state="connected")
    slot = FrameSlot(udid=dev.udid)
    seed_jpg = _make_jpeg((10, 10, 10))
    next_jpg = _make_jpeg((200, 200, 200))
    seed_frame = slot.put(seed_jpg)

    events: list[str] = []
    popen_calls: list[tuple[list[str], dict[str, Any]]] = []
    orig_attach = slot.attach_sink

    def tracked_attach(cb, maxsize: int = 2) -> None:
        events.append("attach_sink")
        orig_attach(cb, maxsize=maxsize)

    slot.attach_sink = tracked_attach  # type: ignore[method-assign]

    class _FakeStdin:
        def write(self, data: bytes) -> int:
            events.append("write_seed" if data == seed_jpg else "write_next")
            return len(data)

        def flush(self) -> None:
            pass

        def close(self) -> None:
            pass

    class _FakeProc:
        pid = 9001
        stdin = _FakeStdin()
        stderr = None
        returncode = None

        def poll(self) -> int | None:
            return self.returncode

        def wait(self, timeout: float | None = None) -> int:
            self.returncode = 0
            return 0

    def fake_popen(cmd: list[str], **kw: Any) -> _FakeProc:
        popen_calls.append((list(cmd), dict(kw)))
        return _FakeProc()

    class _FakeStreamMgr:
        def get_slot(self, udid: str) -> FrameSlot | None:
            return slot if udid == dev.udid else None

    monkeypatch.setattr(stream_mod, "get_stream_manager", lambda: _FakeStreamMgr())
    monkeypatch.setattr(stream_mod, "find_executable", lambda name: "/opt/homebrew/bin/ffmpeg" if name == "ffmpeg" else None)
    monkeypatch.setattr(stream_mod.subprocess, "Popen", fake_popen)

    mgr = RecordManager()
    out_mp4 = tmp_path / "order.mp4"
    res = mgr.start_recording(dev, out_path=str(out_mp4), max_size=541, fps=20, analyze=False)
    assert res["mode"] == "stream_tee"

    # P1 #1: stderr must be DEVNULL and quiet flags present
    cmd, kw = popen_calls[0]
    assert kw.get("stderr") == sp.DEVNULL
    assert "-hide_banner" in cmd and "-loglevel" in cmd and "error" in cmd

    # P2 #7: downscale-only + even dimensions filter
    vf = cmd[cmd.index("-vf") + 1]
    assert "min(iw,541)" in vf and "trunc(iw/2)*2:trunc(ih/2)*2" in vf

    # P1 #4: seed written strictly BEFORE attach_sink
    assert events[:2] == ["write_seed", "attach_sink"]

    # Duplicate/older seq ignored, newer seq written in order
    sess = mgr._tee_sessions[dev.udid]
    sess.on_frame(seed_frame)
    slot.put(next_jpg)
    deadline = time.perf_counter() + 2.0
    while len(events) < 3 and time.perf_counter() < deadline:
        time.sleep(0.01)
    mgr.stop_recording(dev.udid, analyze=False)
    assert events == ["write_seed", "attach_sink", "write_next"]


def test_simulator_record_falls_back_to_simctl_when_stream_active_and_ffmpeg_missing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    sim = DeviceInfo(udid="SIM-NO-FFMPEG", name="Sim", kind="simulator", state="booted")
    phys = DeviceInfo(udid="PHYS-NO-FFMPEG", name="iPhone", kind="physical", state="connected")
    slot = FrameSlot(udid=sim.udid)
    state_file = tmp_path / "sim-fallback.json"

    class _FakeProc:
        pid = 9191

    spawned: list[list[str]] = []

    class _FakeStreamMgr:
        def get_slot(self, udid: str) -> FrameSlot | None:
            return slot if udid == sim.udid else None

    monkeypatch.setattr(stream_mod, "_record_state_path", lambda u: state_file)
    monkeypatch.setattr(stream_mod, "get_stream_manager", lambda: _FakeStreamMgr())
    monkeypatch.setattr(stream_mod, "find_executable", lambda name: "/usr/bin/xcrun" if name == "xcrun" else None)
    monkeypatch.setattr(stream_mod.subprocess, "Popen", lambda cmd, **kw: spawned.append(list(cmd)) or _FakeProc())

    mgr = RecordManager()
    res = mgr.start_recording(sim, out_path=str(tmp_path / "sim_fb.mp4"), analyze=False)
    assert res["ok"] is True
    assert res["mode"] == "simctl"
    assert "recordVideo" in spawned[0]

    # Physical device without ffmpeg still raises clear error
    with pytest.raises(RuntimeError, match="ffmpeg"):
        mgr.start_recording(phys, out_path=str(tmp_path / "phys.mp4"), analyze=False)


def test_stop_recording_never_kills_daemon_pid_for_stream_tee_state(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    udid = "DAEMON-OWNED-1"
    state_file = tmp_path / "daemon-tee.json"
    state_file.write_text(
        json.dumps({"udid": udid, "mode": "stream_tee", "pid": 12345, "path": "/tmp/x.mp4"}),
        encoding="utf-8",
    )

    killed: list[int] = []
    monkeypatch.setattr(stream_mod, "_record_state_path", lambda u: state_file)
    monkeypatch.setattr(stream_mod, "_stop_detached_pid", lambda pid, timeout=8.0: killed.append(pid))

    mgr = RecordManager()
    with pytest.raises(stream_mod.RecordError) as exc_info:
        mgr.stop_recording(udid)
    assert exc_info.value.code == "daemon_owned_recording"
    assert killed == []

