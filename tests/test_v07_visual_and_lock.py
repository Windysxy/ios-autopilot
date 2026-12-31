"""Unit tests for v0.7.0 visual_ops, device_lock, and wda_manager MJPEG 9100 forwarding."""

from __future__ import annotations

import json
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from PIL import Image, ImageDraw

from ios_autopilot import wda_manager
from ios_autopilot.device import find_executable
from ios_autopilot.device_lock import DeviceLockTimeoutError, default_lock_timeout, device_write_lock
from ios_autopilot.models import DeviceInfo
from ios_autopilot.visual_ops import (
    FINGERPRINT_BYTES,
    TemporalAnalyzer,
    analyze_video_file,
    compute_luma_stats,
    compute_mad,
    crop_click_roi,
    crop_roi,
    frame_fingerprint,
    parse_roi,
)


# ---------------------------------------------------------------------------
# visual_ops: fingerprint, MAD, luma stats, ROI & click ROI
# ---------------------------------------------------------------------------


def test_fingerprint_mad_and_luma_stats() -> None:
    black = Image.new("RGB", (393, 852), color=(0, 0, 0))
    white = Image.new("RGB", (393, 852), color=(255, 255, 255))
    mid = Image.new("RGB", (200, 400), color=(100, 100, 100))

    fp_b = frame_fingerprint(black)
    fp_w = frame_fingerprint(white)
    fp_m = frame_fingerprint(mid)

    assert len(fp_b) == FINGERPRINT_BYTES == 2304
    assert compute_mad(fp_b, fp_b) == 0.0
    assert compute_mad(fp_b, fp_w) == 255.0
    assert abs(compute_mad(fp_b, fp_m) - 100.0) < 0.01

    mean_b, std_b = compute_luma_stats(fp_b)
    mean_w, std_w = compute_luma_stats(fp_w)
    assert mean_b == 0.0 and std_b == 0.0
    assert mean_w == 255.0 and std_w == 0.0

    with pytest.raises(ValueError):
        compute_mad(b"abc", b"ab")
    with pytest.raises(ValueError):
        compute_luma_stats(b"")


def test_parse_roi_and_crop_roi_normalized_and_logical_retina() -> None:
    assert parse_roi("0.1, 0.2, 0.5, 0.4") == (0.1, 0.2, 0.5, 0.4)
    assert parse_roi("20,100,200,300") == (20.0, 100.0, 200.0, 300.0)

    for bad in ("", "0.1,0.2,0.3", "0,0,0,10", "0,0,10,-1", "-1,0,10,10", "a,b,c,d"):
        with pytest.raises(ValueError):
            parse_roi(bad)

    # 3x Retina image (1179x2556) for 393x852 logical points
    img = Image.new("RGB", (1179, 2556), color=(10, 10, 10))
    draw = ImageDraw.Draw(img)
    # Paint a bright patch at logical (100, 200, 50, 40) -> pixel (300, 600, 450, 720)
    draw.rectangle([300, 600, 450, 720], fill=(240, 240, 240))

    # Logical-point ROI mapping -> exact white crop
    c_logical = crop_roi(img, (100.0, 200.0, 50.0, 40.0), screen_size=(393, 852))
    assert c_logical.size == (150, 120)
    mean_l, _ = compute_luma_stats(frame_fingerprint(c_logical))
    assert mean_l > 235.0

    # Normalized ROI mapping
    c_norm = crop_roi(img, (0.0, 0.0, 0.5, 0.5))
    assert c_norm.size == (590, 1278)

    # Clamping near out-of-bounds stays >= 1x1
    c_edge = crop_roi(img, (9999.0, 9999.0, 100.0, 100.0), screen_size=(393, 852))
    assert c_edge.size[0] >= 1 and c_edge.size[1] >= 1


def test_click_roi_immunity_to_background_video_and_blocks_page_change() -> None:
    """Moving video outside button: full_mad > 10, roi_mad < 0.1 -> PASS; page change -> roi_mad > 100 -> BLOCK."""
    screen_size = (393, 852)
    # Reference screenshot at 540px width (agent preset)
    ref_img = Image.new("RGB", (540, 1170), color=(30, 30, 30))
    d1 = ImageDraw.Draw(ref_img)
    # Top video region (dark)
    d1.rectangle([0, 0, 540, 600], fill=(15, 15, 15))
    # Bottom button around logical (196, 750) -> pixel (269, 1030)
    d1.rectangle([140, 960, 400, 1100], fill=(220, 220, 220))

    # Case 1: Fresh Retina 3x screenshot where ONLY top video changed dramatically to bright white
    vid_img = Image.new("RGB", (1179, 2556), color=(30, 30, 30))
    d2 = ImageDraw.Draw(vid_img)
    d2.rectangle([0, 0, 1179, 1310], fill=(250, 250, 250))  # Huge background video change
    d2.rectangle([306, 2097, 873, 2403], fill=(220, 220, 220))  # Same button!

    ref_crop, _ = crop_click_roi(ref_img, 196, 750, screen_size, roi_radius=0.08)
    vid_crop, box = crop_click_roi(vid_img, 196, 750, screen_size, roi_radius=0.08)
    assert box[2] > box[0] and box[3] > box[1]

    full_mad = compute_mad(frame_fingerprint(ref_img), frame_fingerprint(vid_img))
    roi_mad = compute_mad(frame_fingerprint(ref_crop), frame_fingerprint(vid_crop))
    assert full_mad > 10.0
    assert roi_mad < 0.1  # Completely immune to background video motion!

    # Case 2: Page changed / popup covered button
    changed_img = Image.new("RGB", (1179, 2556), color=(10, 10, 10))
    changed_crop, _ = crop_click_roi(changed_img, 196, 750, screen_size, roi_radius=0.08)
    roi_mad_changed = compute_mad(frame_fingerprint(ref_crop), frame_fingerprint(changed_crop))
    assert roi_mad_changed > 100.0


def test_temporal_analyzer_white_std_guard_black_flash_and_rising_edges() -> None:
    # 1. Bright UI with mean > 248 and std > 4 must NOT trigger white-screen false positive!
    bright_ui = Image.new("L", (48, 48), color=255)
    draw = ImageDraw.Draw(bright_ui)
    # Draw crisp dark text/bar (~2% of pixels at luma=20 -> mean ~ 250.3, std > 30)
    draw.rectangle([0, 0, 47, 0], fill=20)
    fp_bright_ui = frame_fingerprint(bright_ui)
    mean_u, std_u = compute_luma_stats(fp_bright_ui)
    assert mean_u > 248.0 and std_u > 4.0

    ta_clean = TemporalAnalyzer()
    for i in range(5):
        ta_clean.add_frame(fp_bright_ui, ts_ms=i * 100.0)
    s_clean = ta_clean.summary()
    assert s_clean["white_frame_count"] == 0
    assert s_clean["black_frame_count"] == 0
    assert s_clean["flash_count"] == 0
    assert s_clean["anomalies_detected"] is False

    # 2. Solid white, solid black, single-frame flash, and transition rising edges
    fp_scene_a = bytes([100] * FINGERPRINT_BYTES)
    fp_scene_b = bytes([180] * FINGERPRINT_BYTES)
    fp_scene_c = bytes([140] * FINGERPRINT_BYTES)
    fp_solid_black = bytes([2] * FINGERPRINT_BYTES)
    fp_solid_white = bytes([255] * FINGERPRINT_BYTES)

    ta = TemporalAnalyzer()
    # Frames:
    # 0: A (baseline)
    # 1: B (rising edge #1: A->B mad=80)
    # 2: C (continuous motion B->C mad=40 -> prev_mad was 80 > 8 so NOT a new rising edge)
    # 3: C (settled: mad=0)
    # 4: solid_white (rising edge #2 + white frame #1)
    # 5: C (return to C -> single-frame flash at frame 4! mad(3,5)=0 < 2 and mad(4,5)=115 > 12)
    # 6: C (settled)
    # 7: solid_black (rising edge #3 + black frame #1)
    # 8: solid_black (settled black -> black frame #2)
    seq = [
        fp_scene_a,
        fp_scene_b,
        fp_scene_c,
        fp_scene_c,
        fp_solid_white,
        fp_scene_c,
        fp_scene_c,
        fp_solid_black,
        fp_solid_black,
    ]
    for i, fp in enumerate(seq):
        ta.add_frame(fp, ts_ms=i * 100.0)

    res = ta.summary(analyze_elapsed_ms=1.2)
    assert res["frames_analyzed"] == 9
    assert res["duration_ms"] == 800.0
    assert res["effective_fps"] == 10.0
    assert res["analyze_elapsed_ms"] == 1.2
    assert res["transitions_count"] == 3
    assert [ev["frame"] for ev in res["transition_events"]] == [1, 4, 7]
    assert res["flash_count"] == 1
    assert res["flash_events"][0]["frame"] == 4
    assert res["white_frame_count"] == 1
    assert res["white_events"][0]["frame"] == 4
    assert res["black_frame_count"] == 2
    assert [ev["frame"] for ev in res["black_events"]] == [7, 8]
    assert res["anomalies_detected"] is True


def test_analyze_video_file_synthetic_mp4_and_missing_ffmpeg(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    ffmpeg = find_executable("ffmpeg")
    mp4_path = tmp_path / "synthetic.mp4"

    # Missing ffmpeg error handling
    dummy_file = tmp_path / "exists.mp4"
    dummy_file.write_bytes(b"not-a-video")
    monkeypatch.setattr("ios_autopilot.visual_ops.find_executable", lambda name: None)
    with pytest.raises(RuntimeError, match="ffmpeg"):
        analyze_video_file(str(dummy_file))
    monkeypatch.undo()

    if not ffmpeg:
        pytest.skip("ffmpeg not installed in test environment")

    # Build a real 10-fps synthetic MP4 with gray -> black -> gray (flash!) -> white -> gray
    frames_luma = [120, 120, 120, 0, 120, 120, 255, 255, 180, 180]
    raw_stream = b"".join(bytes([v] * (64 * 64)) for v in frames_luma)
    proc = subprocess.run(
        [
            ffmpeg,
            "-y",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "gray",
            "-s",
            "64x64",
            "-r",
            "10",
            "-i",
            "pipe:0",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            "-crf",
            "0",
            str(mp4_path),
        ],
        input=raw_stream,
        capture_output=True,
        timeout=15.0,
        check=True,
    )
    assert proc.returncode == 0
    assert mp4_path.exists()

    summary = analyze_video_file(str(mp4_path))
    assert summary["ok"] is True
    assert summary["frames_analyzed"] == len(frames_luma)
    assert summary["black_frame_count"] >= 1
    assert summary["white_frame_count"] >= 1
    assert summary["flash_count"] >= 1
    assert summary["transitions_count"] >= 2
    assert summary["anomalies_detected"] is True
    assert summary["analyze_elapsed_ms"] is not None


# ---------------------------------------------------------------------------
# device_lock: re-entrancy, timeout -> device_busy, exception release
# ---------------------------------------------------------------------------


def test_device_write_lock_reentrant_contention_and_exception_release(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    udid = "LOCK-TEST-UDID-001"

    # 1. Re-entrant within the same thread
    with device_write_lock(udid, timeout=1.0):
        with device_write_lock(udid, timeout=0.05):
            assert True

    # 2. Cross-thread contention raises DeviceLockTimeoutError with device_busy
    entered = threading.Event()
    release = threading.Event()

    def holder() -> None:
        with device_write_lock(udid, timeout=2.0):
            entered.set()
            release.wait(timeout=2.0)

    t = threading.Thread(target=holder, daemon=True)
    t.start()
    assert entered.wait(timeout=2.0)

    try:
        with pytest.raises(DeviceLockTimeoutError) as exc_info:
            with device_write_lock(udid, timeout=0.08):
                pass
        assert exc_info.value.code == "device_busy"
        assert exc_info.value.error_code == "device_busy"
    finally:
        release.set()
        t.join(timeout=2.0)

    # 3. Clean release on exception inside lock
    with pytest.raises(RuntimeError, match="boom"):
        with device_write_lock(udid, timeout=1.0):
            raise RuntimeError("boom")

    with device_write_lock(udid, timeout=0.2):
        assert True

    # 4. Env var default_lock_timeout
    monkeypatch.setenv("IAP_LOCK_TIMEOUT", "3.5")
    assert default_lock_timeout() == 3.5


# ---------------------------------------------------------------------------
# wda_manager: 9100 MJPEG forwarding start/status/stop & URL precedence
# ---------------------------------------------------------------------------


def test_wda_mjpeg_9100_start_status_stop_and_url_precedence(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    dev = DeviceInfo(udid="PHYS-MJPEG-9100", name="iPhone", kind="physical", state="connected")
    state_file = tmp_path / "wda-mjpeg-state.json"

    class _FakeProc:
        def __init__(self, pid: int) -> None:
            self.pid = pid
            self.returncode = None

        def poll(self) -> int | None:
            return None

    spawned: list[list[str]] = []

    def fake_popen(cmd: list[str], **kw: Any) -> _FakeProc:
        spawned.append(list(cmd))
        return _FakeProc(pid=5000 + len(spawned))

    monkeypatch.setattr(wda_manager, "_state_path", lambda udid: state_file)
    monkeypatch.setattr(wda_manager, "pymobiledevice3_cmd", lambda: ["pymobiledevice3"])
    monkeypatch.setattr(wda_manager, "pmd3_tunnel_args", lambda udid: ["--userspace", "--udid", udid])
    monkeypatch.setattr(wda_manager, "discover_wda_bundle_id", lambda d: "com.example.wda.xctrunner")
    monkeypatch.setattr(wda_manager, "notify_daemon_invalidate", lambda udid=None: True)
    monkeypatch.setattr(wda_manager, "_probe_wda_http", lambda port, timeout=1.2: True)
    monkeypatch.setattr(wda_manager.subprocess, "Popen", fake_popen)

    res = wda_manager.wda_start(dev, port=8100, mjpeg_port=9200, timeout=5.0, skip_stop=True)
    assert res["ok"] is True
    assert res["mjpeg_port"] == 9200
    assert res["mjpeg_forward_pid"] == 5003
    assert res["mjpeg_forward_alive"] is True
    assert res["mjpeg_url"] == "http://127.0.0.1:9200/"
    assert any("forward" in cmd and "9200" in cmd and "9100" in cmd for cmd in spawned)

    saved = json.loads(state_file.read_text(encoding="utf-8"))
    assert saved["mjpeg_port"] == 9200
    assert saved["mjpeg_forward_pid"] == 5003

    # get_wda_mjpeg_url precedence: IAP_WDA_MJPEG_URL > state JSON > IAP_WDA_MJPEG_PORT > 9100
    monkeypatch.delenv("IAP_WDA_MJPEG_URL", raising=False)
    monkeypatch.setenv("IAP_WDA_MJPEG_PORT", "9333")
    assert wda_manager.get_wda_mjpeg_url(dev.udid) == "http://127.0.0.1:9200/"
    monkeypatch.setenv("IAP_WDA_MJPEG_URL", "http://127.0.0.1:9999/stream")
    assert wda_manager.get_wda_mjpeg_url(dev.udid) == "http://127.0.0.1:9999/stream"
    monkeypatch.delenv("IAP_WDA_MJPEG_URL", raising=False)

    # wda_status includes mjpeg fields
    monkeypatch.setattr(wda_manager, "_pid_alive", lambda pid: pid in (5001, 5002, 5003))
    st = wda_manager.wda_status(dev, port=8100)
    assert st["mjpeg_port"] == 9200
    assert st["mjpeg_forward_pid"] == 5003
    assert st["mjpeg_forward_alive"] is True
    assert st["mjpeg_url"] == "http://127.0.0.1:9200/"

    # wda_stop kills mjpeg_forward_pid along with forward_pid & xcuitest_pid
    killed: list[int] = []
    monkeypatch.setattr(wda_manager, "_kill_pid", lambda pid: (killed.append(int(pid)) or True) if pid else False)
    monkeypatch.setattr(wda_manager, "_pid_alive", lambda pid: False)
    monkeypatch.setattr(
        wda_manager,
        "run_cmd",
        lambda cmd, timeout=30.0: subprocess.CompletedProcess(cmd, 0, "", ""),
    )
    stop_res = wda_manager.wda_stop(dev, port=8100)
    assert set(stop_res["killed_local_pids"]) == {5001, 5002, 5003}
    assert set(killed) == {5001, 5002, 5003}

    # State removed -> falls back to IAP_WDA_MJPEG_PORT then 9100
    assert wda_manager.get_wda_mjpeg_url(dev.udid) == "http://127.0.0.1:9333/"
    monkeypatch.delenv("IAP_WDA_MJPEG_PORT", raising=False)
    assert wda_manager.get_wda_mjpeg_url(dev.udid) == "http://127.0.0.1:9100/"


def test_wda_start_already_running_starts_missing_mjpeg_forwarder(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    dev = DeviceInfo(udid="PHYS-ALREADY-RUN", name="iPhone", kind="physical", state="connected")
    state_file = tmp_path / "wda-already.json"
    state_file.write_text(json.dumps({"udid": dev.udid, "port": 8100, "forward_pid": 4001}), encoding="utf-8")

    class _FakeProc:
        def __init__(self, pid: int) -> None:
            self.pid = pid
            self.returncode = None

        def poll(self) -> int | None:
            return None

    spawned: list[list[str]] = []

    def fake_popen(cmd: list[str], **kw: Any) -> _FakeProc:
        spawned.append(list(cmd))
        return _FakeProc(pid=6123)

    monkeypatch.setattr(wda_manager, "_state_path", lambda udid: state_file)
    monkeypatch.setattr(wda_manager, "pymobiledevice3_cmd", lambda: ["pymobiledevice3"])
    monkeypatch.setattr(wda_manager, "_probe_wda_http", lambda port, timeout=1.2: True)
    monkeypatch.setattr(wda_manager, "_probe_tcp_port", lambda port, timeout=0.4: False)
    monkeypatch.setattr(wda_manager, "_pid_alive", lambda pid: pid in (4001, 6123))
    monkeypatch.setattr(wda_manager, "notify_daemon_invalidate", lambda udid=None: True)
    monkeypatch.setattr(wda_manager.subprocess, "Popen", fake_popen)

    res = wda_manager.wda_start(dev, port=8100)
    assert res["ok"] is True
    assert res["already_running"] is True
    assert res["mjpeg_port"] == 9100
    assert res["mjpeg_forward_pid"] == 6123
    assert res["mjpeg_forward_alive"] is True
    assert len(spawned) == 1
    assert "forward" in spawned[0] and "9100" in spawned[0]

    saved = json.loads(state_file.read_text(encoding="utf-8"))
    assert saved["mjpeg_port"] == 9100
    assert saved["mjpeg_forward_pid"] == 6123

