"""Unit and end-to-end tests for iOS Autopilot v0.8-P1 offline video annotator."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from ios_autopilot import annotator as ann_mod
from ios_autopilot.annotator import (
    COLOR_BLOCKED,
    COLOR_PRIMARY,
    COLOR_SECONDARY,
    annotate_recording_mp4,
    draw_event_overlay,
    map_events_to_frames,
    project_point_to_frame,
)
from ios_autopilot.device import find_executable


def _count_matching_pixels(img: Image.Image, target_rgb: tuple[int, int, int], tol: int = 0) -> int:
    tr, tg, tb = target_rgb
    raw = img.convert("RGB").tobytes()
    count = 0
    for i in range(0, len(raw), 3):
        if abs(raw[i] - tr) <= tol and abs(raw[i + 1] - tg) <= tol and abs(raw[i + 2] - tb) <= tol:
            count += 1
    return count


def _make_synthetic_mp4(
    out_path: Path,
    ffmpeg: str,
    *,
    width: int = 240,
    height: int = 480,
    fps: int = 10,
    num_frames: int = 12,
) -> None:
    """Create a small valid H.264 MP4 with solid gray frames via ffmpeg."""
    cmd = [
        ffmpeg,
        "-hide_banner",
        "-loglevel",
        "error",
        "-f",
        "rawvideo",
        "-pix_fmt",
        "rgb24",
        "-s",
        f"{width}x{height}",
        "-r",
        str(fps),
        "-i",
        "pipe:0",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-pix_fmt",
        "yuv420p",
        "-movflags",
        "+faststart",
        "-y",
        str(out_path),
    ]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    assert proc.stdin is not None
    frame = bytes([40, 44, 52]) * (width * height)
    for _ in range(num_frames):
        proc.stdin.write(frame)
    proc.stdin.close()
    err = proc.stderr.read().decode("utf-8", errors="replace") if proc.stderr else ""
    rc = proc.wait(timeout=15.0)
    assert rc == 0, f"Failed to create synthetic MP4: {err}"
    assert out_path.is_file() and out_path.stat().st_size > 0


# ---------------------------------------------------------------------------
# 1. Coordinate Projection (iOS Logical Points -> MP4 Frame Pixels)
# ---------------------------------------------------------------------------


def test_project_point_to_frame_iphone_scaling_and_clamping() -> None:
    screen_pt = (402, 874)
    frame_px = (540, 1174)

    # Exact center maps cleanly
    assert project_point_to_frame(201.0, 437.0, screen_pt, frame_px) == (270, 587)
    # Arbitrary point matches exact formula: round(100 * 540 / 402) = 134, round(250 * 1174 / 874) = 336
    assert project_point_to_frame(100.0, 250.0, screen_pt, frame_px) == (134, 336)
    # Origin
    assert project_point_to_frame(0.0, 0.0, screen_pt, frame_px) == (0, 0)
    # Exact bottom-right boundary clamps to frame_w - 1, frame_h - 1
    assert project_point_to_frame(402.0, 874.0, screen_pt, frame_px) == (539, 1173)
    # Out-of-bounds negative and excessive coordinates clamp cleanly
    assert project_point_to_frame(-50.0, -10.0, screen_pt, frame_px) == (0, 0)
    assert project_point_to_frame(999.0, 5000.0, screen_pt, frame_px) == (539, 1173)
    # None screen_size falls back to 1:1 frame pixel space
    assert project_point_to_frame(120.4, 300.6, None, frame_px) == (120, 301)


# ---------------------------------------------------------------------------
# 2. Exact Written-Frame Mapping (Zero Drift with Dropped Frames)
# ---------------------------------------------------------------------------


def test_map_events_to_frames_non_contiguous_dropped_frames_zero_drift() -> None:
    # Simulate a recording where bounded tee queues dropped many source frames:
    # Only 5 frames were actually written to the MP4 (indices 0..4), with irregular monotonic timestamps.
    written_frames = [
        (0, "f_dev_1_0001", 100.00),
        (1, "f_dev_4_0004", 100.35),  # frames 2, 3 dropped
        (2, "f_dev_9_0009", 100.90),  # frames 5..8 dropped
        (3, "f_dev_10_000a", 100.97),
        (4, "f_dev_18_0012", 101.80),  # frames 11..17 dropped
    ]

    # Event A occurs at t=100.38 (closest to mp4_frame_idx=1 at 100.35; naive fps*dt would drift to frame 5!)
    ev_a: dict[str, Any] = {
        "action": "click",
        "monotonic_ts": 100.38,
        "pt_xy": (200, 400),
        "screen_size": (402, 874),
        "blocked": False,
        "error_code": None,
        "label": "Submit",
    }
    # Event B occurs at t=101.72 (closest to mp4_frame_idx=4 at 101.80; naive fps*dt would drift to frame 26!)
    ev_b: dict[str, Any] = {
        "action": "click",
        "monotonic_ts": 101.72,
        "pt_xy": (100, 200),
        "screen_size": (402, 874),
        "blocked": True,
        "error_code": "guard_roi_changed",
        "label": "Pay",
    }

    # At fps=15, default persist_frames = max(3, round(15 * 0.4)) = 6
    mapped = map_events_to_frames(written_frames, [ev_a, ev_b], fps=15.0)

    # Event A starts at exact mp4_frame_idx=1 and persists for 6 frames (1..6)
    assert 0 not in mapped
    for idx in range(1, 7):
        assert ev_a in mapped[idx]
    assert ev_a not in mapped.get(7, [])

    # Event B starts at exact mp4_frame_idx=4 and persists for 6 frames (4..9)
    assert ev_b not in mapped.get(3, [])
    for idx in range(4, 10):
        assert ev_b in mapped[idx]
    assert ev_b not in mapped.get(10, [])

    # Frame-id fallback when monotonic_ts is omitted (e.g. legacy event format)
    ev_fid_only = {"action": "tap", "frame_id": "f_dev_9_0009", "pt_xy": (50, 50)}
    mapped_fid = map_events_to_frames(written_frames, [ev_fid_only], fps=5.0)
    # At fps=5, persist_frames = max(3, round(5 * 0.4)) = 3 -> frames 2, 3, 4
    assert sorted(mapped_fid.keys()) == [2, 3, 4]


# ---------------------------------------------------------------------------
# 3. Pillow Frame Drawing (Normal Click/Type/Swipe + Red Blocked Badge)
# ---------------------------------------------------------------------------


def test_draw_event_overlay_click_type_swipe_and_blocked_pixels() -> None:
    screen_pt = (402, 874)
    frame_px = (270, 587)

    # 3a. Normal click -> renders #3B82F6 (COLOR_PRIMARY) concentric ring + crosshair + badge
    img_click = Image.new("RGB", frame_px, (20, 20, 20))
    draw_event_overlay(
        img_click,
        {
            "action": "click",
            "pt_xy": (201, 437),
            "screen_size": screen_pt,
            "blocked": False,
            "error_code": None,
            "label": "Login",
        },
    )
    blue_px = _count_matching_pixels(img_click, COLOR_PRIMARY)
    assert blue_px > 150, f"Expected prominent #3B82F6 click pixels, got {blue_px}"
    assert _count_matching_pixels(img_click, COLOR_BLOCKED) == 0

    # 3b. Normal type / scroll-to -> renders #10B981 (COLOR_SECONDARY)
    img_type = Image.new("RGB", frame_px, (20, 20, 20))
    draw_event_overlay(
        img_type,
        {
            "action": "type",
            "pt_xy": (180, 300),
            "screen_size": screen_pt,
            "blocked": False,
            "error_code": None,
            "label": "Email",
        },
    )
    green_px = _count_matching_pixels(img_type, COLOR_SECONDARY)
    assert green_px > 150, f"Expected prominent #10B981 type pixels, got {green_px}"

    # 3c. Swipe action (from_pt -> to_pt) -> renders shaft line + arrowhead + markers
    img_swipe = Image.new("RGB", frame_px, (20, 20, 20))
    draw_event_overlay(
        img_swipe,
        {
            "action": "swipe",
            "from_pt": (201, 700),
            "to_pt": (201, 200),
            "screen_size": screen_pt,
            "blocked": False,
            "error_code": None,
            "label": "up",
        },
        progress=0.5,
    )
    swipe_blue_px = _count_matching_pixels(img_swipe, COLOR_PRIMARY)
    assert swipe_blue_px > 250, f"Expected swipe line + arrowhead pixels, got {swipe_blue_px}"
    # Midpoint along the vertical swipe line at x=135 should be colored (line or progress dot)
    mid_px = img_swipe.getpixel((135, 300))
    assert mid_px != (20, 20, 20)

    # 3d. Blocked action -> renders prominent #EF4444 red ring/box + [BLOCKED] badge
    img_blocked = Image.new("RGB", frame_px, (20, 20, 20))
    draw_event_overlay(
        img_blocked,
        {
            "action": "click",
            "pt_xy": (201, 437),
            "screen_size": screen_pt,
            "blocked": True,
            "error_code": "guard_roi_changed",
            "label": "Confirm",
        },
    )
    red_px = _count_matching_pixels(img_blocked, COLOR_BLOCKED)
    assert red_px > 500, f"Expected prominent #EF4444 blocked ring/box/badge pixels, got {red_px}"
    assert _count_matching_pixels(img_blocked, COLOR_PRIMARY) == 0


# ---------------------------------------------------------------------------
# 4. Graceful Degradation (No Events / Missing Video / Missing ffmpeg)
# ---------------------------------------------------------------------------


def test_annotate_recording_mp4_graceful_skip_paths(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    dummy_mp4 = tmp_path / "dummy.mp4"
    dummy_mp4.write_bytes(b"fake-mp4")

    # 1. No events -> ok=True, annotated=False
    res_no_ev = annotate_recording_mp4({"video_path": str(dummy_mp4), "events": [], "written_frames": []})
    assert res_no_ev["ok"] is True
    assert res_no_ev["annotated"] is False
    assert res_no_ev["reason"] == "no_events"

    # 2. Video missing -> ok=True, annotated=False
    res_missing = annotate_recording_mp4(
        {
            "video_path": str(tmp_path / "does-not-exist.mp4"),
            "events": [{"action": "click", "monotonic_ts": 1.0, "pt_xy": (10, 20)}],
            "written_frames": [(0, "f0", 1.0)],
        }
    )
    assert res_missing["ok"] is True
    assert res_missing["annotated"] is False
    assert res_missing["reason"] == "video_missing"

    # 3. Missing ffmpeg -> ok=True, annotated=False (never crashes record stop)
    monkeypatch.setattr(ann_mod, "find_executable", lambda _name: None)
    res_no_ff = annotate_recording_mp4(
        {
            "video_path": str(dummy_mp4),
            "events": [{"action": "click", "monotonic_ts": 1.0, "pt_xy": (10, 20)}],
            "written_frames": [(0, "f0", 1.0)],
        }
    )
    assert res_no_ff["ok"] is True
    assert res_no_ff["annotated"] is False
    assert res_no_ff["reason"] == "ffmpeg_missing"
    # Original file remains untouched
    assert dummy_mp4.read_bytes() == b"fake-mp4"


# ---------------------------------------------------------------------------
# 5. End-to-End Synthetic MP4 Re-encoding Pipeline (<500ms)
# ---------------------------------------------------------------------------


def test_annotate_recording_mp4_end_to_end_synthetic_mp4(tmp_path: Path) -> None:
    ffmpeg = find_executable("ffmpeg")
    if not ffmpeg:
        pytest.skip("ffmpeg not installed in local environment")

    src_mp4 = tmp_path / "raw_session.mp4"
    out_mp4 = tmp_path / "annotated_session.mp4"
    fps = 10
    num_frames = 12
    _make_synthetic_mp4(src_mp4, ffmpeg, width=240, height=480, fps=fps, num_frames=num_frames)

    written_frames = [(i, f"f_syn_{i}", 50.0 + i * 0.1) for i in range(num_frames)]
    events = [
        {
            "action": "click",
            "monotonic_ts": 50.21,  # nearest frame 2
            "pt_xy": (201, 437),
            "screen_size": (402, 874),
            "blocked": False,
            "error_code": None,
            "label": "Start",
        },
        {
            "action": "swipe",
            "monotonic_ts": 50.52,  # nearest frame 5
            "from_pt": (201, 700),
            "to_pt": (201, 200),
            "screen_size": (402, 874),
            "blocked": False,
            "error_code": None,
            "label": "Scroll",
        },
        {
            "action": "click",
            "monotonic_ts": 50.80,  # nearest frame 8
            "pt_xy": (201, 500),
            "screen_size": (402, 874),
            "blocked": True,
            "error_code": "policy_denied",
            "label": "Delete",
        },
    ]

    payload = {
        "video_path": str(src_mp4),
        "out_path": str(out_mp4),
        "written_frames": written_frames,
        "events": events,
        "fps": fps,
        "screen_size": (402, 874),
    }
    res = annotate_recording_mp4(payload)

    assert res["ok"] is True
    assert res["annotated"] is True
    assert res["path"] == str(out_mp4.resolve())
    assert res["events_drawn"] == 3
    assert res["blocked_events"] == 1
    assert res["frames_total"] == num_frames
    assert res["elapsed_ms"] < 500.0, f"Expected fast annotation (<500ms), took {res['elapsed_ms']}ms"
    assert out_mp4.is_file() and out_mp4.stat().st_size > 0

    # Verify the output MP4 is decodable, has expected dimensions, and contains burned overlays on active frames only
    w, h, _ = ann_mod._probe_video_info(str(out_mp4), ffmpeg)
    assert (w, h) == (240, 480)

    dec = subprocess.run(
        [ffmpeg, "-hide_banner", "-loglevel", "error", "-i", str(out_mp4), "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1"],
        capture_output=True,
        timeout=10.0,
        check=True,
    )
    frame_len = w * h * 3
    assert len(dec.stdout) == num_frames * frame_len
    frame0 = Image.frombytes("RGB", (w, h), dec.stdout[0:frame_len])
    frame2 = Image.frombytes("RGB", (w, h), dec.stdout[2 * frame_len : 3 * frame_len])
    frame8 = Image.frombytes("RGB", (w, h), dec.stdout[8 * frame_len : 9 * frame_len])
    # Untouched frame 0 has no blue/red overlay pixels; frame 2 has blue click; frame 8 has red blocked overlay
    assert _count_matching_pixels(frame0, COLOR_PRIMARY, tol=35) == 0
    assert _count_matching_pixels(frame0, COLOR_BLOCKED, tol=35) == 0
    assert _count_matching_pixels(frame2, COLOR_PRIMARY, tol=45) > 50
    assert _count_matching_pixels(frame8, COLOR_BLOCKED, tol=45) > 150

    # Also verify in-place replacement works cleanly with _TeeRecordingSession payload keys (`path`, `action_events`, `monotonic`)
    tee_payload = {
        "path": str(src_mp4),
        "written_frames": written_frames,
        "action_events": [
            {
                "action": "tap",
                "monotonic": 50.30,
                "x": 201,
                "y": 437,
                "blocked": False,
                "error_code": None,
                "label": None,
            }
        ],
        "fps": fps,
        "screen_size": [402, 874],
    }
    res_in_place = annotate_recording_mp4(tee_payload, in_place=True)
    assert res_in_place["ok"] is True
    assert res_in_place["annotated"] is True
    assert res_in_place["path"] == str(src_mp4.resolve())
    assert res_in_place["events_drawn"] == 1
    assert res_in_place["blocked_events"] == 0
    assert res_in_place["frames_total"] == num_frames
    assert src_mp4.is_file() and src_mp4.stat().st_size > 0
