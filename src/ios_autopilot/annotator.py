"""Offline MP4 action-event video annotator for iOS Autopilot (iap).

Uses only Python stdlib + Pillow + ffmpeg subprocess (zero extra Python dependencies).
Designed to run outside `daemon.exec_lock` via `schedule_post_exec_hook` or directly in
`--no-daemon` mode so video re-encoding never blocks live device commands.
"""

from __future__ import annotations

import bisect
import math
import os
import re
import subprocess
import time
import uuid
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFont

from .device import find_executable

# Palette (exact RGB tuples)
COLOR_PRIMARY: tuple[int, int, int] = (59, 130, 246)     # #3B82F6 (click / tap / default)
COLOR_SECONDARY: tuple[int, int, int] = (16, 185, 129)   # #10B981 (type / scroll-to / input)
COLOR_BLOCKED: tuple[int, int, int] = (239, 68, 68)      # #EF4444 (blocked / guard / policy / state)
COLOR_WHITE: tuple[int, int, int] = (255, 255, 255)      # #FFFFFF
COLOR_DARK: tuple[int, int, int] = (17, 24, 39)          # #111827

_SECONDARY_ACTIONS = frozenset({"type", "input", "enter", "scroll", "scroll-to", "scroll_to"})
_BLOCKED_STATUSES = frozenset(
    {"blocked", "denied", "rejected", "error", "failed", "guard_roi_changed", "guard_fg_app_changed"}
)

_FONT_CACHE: dict[int, ImageFont.ImageFont | ImageFont.FreeTypeFont] = {}


def _load_font(size: int) -> ImageFont.ImageFont | ImageFont.FreeTypeFont:
    eff_size = max(10, int(size))
    cached = _FONT_CACHE.get(eff_size)
    if cached is not None:
        return cached
    candidates = (
        "/System/Library/Fonts/Helvetica.ttc",
        "/System/Library/Fonts/SFNS.ttf",
        "/System/Library/Fonts/Supplemental/Arial.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    )
    font: ImageFont.ImageFont | ImageFont.FreeTypeFont | None = None
    for path in candidates:
        try:
            font = ImageFont.truetype(path, size=eff_size)
            break
        except Exception:
            continue
    if font is None:
        font = ImageFont.load_default()
    _FONT_CACHE[eff_size] = font
    return font


def _parse_size_pair(raw: Any) -> tuple[int, int] | None:
    if isinstance(raw, (list, tuple)) and len(raw) == 2:
        try:
            w, h = int(round(float(raw[0]))), int(round(float(raw[1])))
            if w > 0 and h > 0:
                return (w, h)
        except (TypeError, ValueError):
            return None
    return None


def _parse_point_pair(raw: Any) -> tuple[float, float] | None:
    if isinstance(raw, (list, tuple)) and len(raw) == 2:
        try:
            return (float(raw[0]), float(raw[1]))
        except (TypeError, ValueError):
            return None
    return None


def _is_blocked_event(event: dict[str, Any]) -> bool:
    if bool(event.get("blocked")):
        return True
    status = str(event.get("status") or "").strip().lower()
    if status in _BLOCKED_STATUSES:
        return True
    err = str(event.get("error_code") or "").strip().lower()
    if err and (
        err.startswith("guard_")
        or err.startswith("policy_")
        or err.startswith("state_")
        or "blocked" in err
    ):
        return True
    return False


def project_point_to_frame(
    pt_x: float,
    pt_y: float,
    screen_size: tuple[int, int] | list[int] | None,
    frame_size: tuple[int, int],
) -> tuple[int, int]:
    """Project iOS logical point coordinates `(pt_x, pt_y)` to MP4 frame pixel coordinates.

    Uses exact aspect-preserving scaling from `screen_size` (`pt_w, pt_h`) to `frame_size`
    (`frame_w, frame_h`) and clamps cleanly to `[0, frame_w - 1]` and `[0, frame_h - 1]`.
    """
    frame_w, frame_h = int(frame_size[0]), int(frame_size[1])
    if frame_w <= 0 or frame_h <= 0:
        return (0, 0)

    parsed_screen = _parse_size_pair(screen_size)
    if parsed_screen is not None:
        pt_w, pt_h = parsed_screen
    else:
        pt_w, pt_h = frame_w, frame_h

    fx = int(round(float(pt_x) * frame_w / float(max(1, pt_w))))
    fy = int(round(float(pt_y) * frame_h / float(max(1, pt_h))))
    fx = max(0, min(frame_w - 1, fx))
    fy = max(0, min(frame_h - 1, fy))
    return (fx, fy)


def _extract_event_monotonic(event: dict[str, Any]) -> float | None:
    for key in ("monotonic_ts", "monotonic", "ts"):
        val = event.get(key)
        if val is not None:
            try:
                return float(val)
            except (TypeError, ValueError):
                continue
    return None


def map_events_to_frames(
    written_frames: Sequence[tuple[int, str, float] | dict[str, Any]],
    events: Sequence[dict[str, Any]],
    *,
    fps: float = 15.0,
    persist_frames: int | None = None,
    max_frame_idx: int | None = None,
) -> dict[int, list[dict[str, Any]]]:
    """Map action events to exact written MP4 frame indices via `monotonic_ts`.

    Each `written_frames` entry is `(mp4_frame_idx, frame_id, monotonic_ts)` as produced
    by `_TeeRecordingSession` (dicts with `idx`/`mp4_frame_idx`, `frame_id`, `ts`/`monotonic_ts`
    are also accepted). Matching against actually written frame timestamps eliminates timeline
    drift caused by dropped frames in bounded tee queues.
    """
    if not events:
        return {}

    eff_fps = max(1.0, float(fps) if fps and fps > 0 else 15.0)
    eff_persist = (
        int(persist_frames)
        if (persist_frames is not None and int(persist_frames) >= 1)
        else max(3, int(round(eff_fps * 0.4)))
    )

    fid_to_idx: dict[str, int] = {}
    ts_entries: list[tuple[float, int]] = []
    for entry in written_frames or ():
        idx_val: int | None = None
        fid_val: str | None = None
        ts_val: float | None = None
        if isinstance(entry, (tuple, list)) and len(entry) >= 3:
            try:
                idx_val = int(entry[0])
                fid_val = str(entry[1]) if entry[1] is not None else None
                ts_val = float(entry[2])
            except (TypeError, ValueError):
                continue
        elif isinstance(entry, dict):
            raw_idx = entry.get("mp4_frame_idx")
            if raw_idx is None:
                raw_idx = entry.get("idx")
            raw_ts = entry.get("monotonic_ts")
            if raw_ts is None:
                raw_ts = entry.get("monotonic")
            if raw_ts is None:
                raw_ts = entry.get("ts")
            try:
                if raw_idx is not None:
                    idx_val = int(raw_idx)
                if raw_ts is not None:
                    ts_val = float(raw_ts)
            except (TypeError, ValueError):
                continue
            raw_fid = entry.get("frame_id")
            fid_val = str(raw_fid) if raw_fid else None
        else:
            continue

        if idx_val is None or idx_val < 0:
            continue
        if fid_val:
            fid_to_idx[fid_val] = idx_val
        if ts_val is not None:
            ts_entries.append((ts_val, idx_val))

    ts_entries.sort(key=lambda item: (item[0], item[1]))
    ts_keys = [item[0] for item in ts_entries]

    frame_map: dict[int, list[dict[str, Any]]] = {}

    for ev in events:
        if not isinstance(ev, dict):
            continue

        matched_idx: int | None = None
        ev_ts = _extract_event_monotonic(ev)

        if ev_ts is not None and ts_entries:
            pos = bisect.bisect_left(ts_keys, ev_ts)
            if pos == 0:
                matched_idx = ts_entries[0][1]
            elif pos >= len(ts_entries):
                matched_idx = ts_entries[-1][1]
            else:
                before_ts, before_idx = ts_entries[pos - 1]
                after_ts, after_idx = ts_entries[pos]
                if abs(ev_ts - before_ts) <= abs(after_ts - ev_ts):
                    matched_idx = before_idx
                else:
                    matched_idx = after_idx
        else:
            fid = ev.get("frame_id")
            if fid and str(fid) in fid_to_idx:
                matched_idx = fid_to_idx[str(fid)]
            else:
                raw_fidx = ev.get("frame_idx")
                if raw_fidx is None:
                    raw_fidx = ev.get("frame")
                if raw_fidx is not None:
                    try:
                        matched_idx = max(0, int(raw_fidx))
                    except (TypeError, ValueError):
                        matched_idx = None

        if matched_idx is None:
            continue

        for offset in range(eff_persist):
            f_idx = matched_idx + offset
            if max_frame_idx is not None and f_idx > max_frame_idx:
                break
            frame_map.setdefault(f_idx, []).append(ev)

    return frame_map


def _draw_badge(
    draw: ImageDraw.ImageDraw,
    x: int,
    y: int,
    text: str,
    bg_color: tuple[int, int, int],
    font: ImageFont.ImageFont | ImageFont.FreeTypeFont,
    frame_w: int,
    frame_h: int,
) -> tuple[int, int, int, int]:
    bbox = draw.textbbox((0, 0), text, font=font)
    tw = max(1, bbox[2] - bbox[0])
    th = max(1, bbox[3] - bbox[1])
    pad_x, pad_y = 6, 3
    pw = tw + pad_x * 2
    ph = th + pad_y * 2

    bx1 = max(2, min(max(2, frame_w - pw - 2), int(x)))
    by1 = max(2, min(max(2, frame_h - ph - 2), int(y)))
    bx2 = min(frame_w - 2, bx1 + pw)
    by2 = min(frame_h - 2, by1 + ph)

    draw.rectangle([bx1, by1, bx2, by2], fill=bg_color, outline=COLOR_WHITE, width=1)
    draw.text((bx1 + pad_x, by1 + pad_y - bbox[1]), text, fill=COLOR_WHITE, font=font)
    return (bx1, by1, bx2, by2)


def _extract_swipe_points(event: dict[str, Any]) -> tuple[tuple[float, float], tuple[float, float]] | None:
    p1 = _parse_point_pair(event.get("from_pt")) or _parse_point_pair(event.get("from_xy"))
    p2 = _parse_point_pair(event.get("to_pt")) or _parse_point_pair(event.get("to_xy"))
    if p1 is None and event.get("from_x") is not None and event.get("from_y") is not None:
        p1 = _parse_point_pair((event["from_x"], event["from_y"]))
    if p2 is None and event.get("to_x") is not None and event.get("to_y") is not None:
        p2 = _parse_point_pair((event["to_x"], event["to_y"]))
    if p1 is not None and p2 is not None:
        return (p1, p2)
    return None


def _extract_point(event: dict[str, Any]) -> tuple[float, float] | None:
    pt = _parse_point_pair(event.get("pt_xy")) or _parse_point_pair(event.get("xy"))
    if pt is not None:
        return pt
    if event.get("x") is not None and event.get("y") is not None:
        return _parse_point_pair((event["x"], event["y"]))
    return None


def _project_box(
    raw_box: Any,
    screen_size: tuple[int, int] | None,
    frame_size: tuple[int, int],
) -> tuple[int, int, int, int] | None:
    if not isinstance(raw_box, (list, tuple)) or len(raw_box) != 4:
        return None
    try:
        a, b, c, d = (float(v) for v in raw_box)
    except (TypeError, ValueError):
        return None
    fw, fh = frame_size
    if 0.0 <= a <= 1.0 and 0.0 <= b <= 1.0 and 0.0 < c <= 1.0 and 0.0 < d <= 1.0:
        if c > a and d > b and (a + c > 1.0 or b + d > 1.0):
            x1, y1 = int(round(a * fw)), int(round(b * fh))
            x2, y2 = int(round(c * fw)), int(round(d * fh))
        else:
            x1, y1 = int(round(a * fw)), int(round(b * fh))
            x2, y2 = int(round((a + c) * fw)), int(round((b + d) * fh))
    else:
        x1, y1 = project_point_to_frame(a, b, screen_size, frame_size)
        x2, y2 = project_point_to_frame(c, d, screen_size, frame_size)
    ix1, ix2 = max(0, min(x1, x2)), min(fw - 1, max(x1, x2))
    iy1, iy2 = max(0, min(y1, y2)), min(fh - 1, max(y1, y2))
    if ix2 <= ix1 or iy2 <= iy1:
        return None
    return (ix1, iy1, ix2, iy2)


def draw_event_overlay(
    image: Image.Image,
    event: dict[str, Any],
    *,
    screen_size: tuple[int, int] | list[int] | None = None,
    progress: float = 0.0,
    font: ImageFont.ImageFont | ImageFont.FreeTypeFont | None = None,
    badge_offset_y: int = 0,
) -> Image.Image:
    """Render an action event overlay onto `image` (PIL Image) and return it.

    - Normal point actions (`click`/`type`/`scroll-to`): concentric ring + crosshair
      (`#3B82F6` / `#10B981`) + compact action badge.
    - Swipe actions (`from_pt` -> `to_pt`): trajectory line + arrowhead + start/end markers.
    - Blocked actions (`blocked=True` or guard/policy/state errors): prominent `#EF4444`
      red ring/box + red badge `[BLOCKED] <error_code>`.
    """
    if image.mode != "RGB":
        image = image.convert("RGB")
    draw = ImageDraw.Draw(image)
    frame_w, frame_h = image.size
    min_dim = max(1, min(frame_w, frame_h))
    eff_progress = max(0.0, min(1.0, float(progress)))

    eff_screen = _parse_size_pair(event.get("screen_size")) or _parse_size_pair(screen_size)
    eff_font = font or _load_font(max(12, min(18, int(frame_w / 32))))

    blocked = _is_blocked_event(event)
    action_raw = str(event.get("action") or event.get("cmd") or "action").strip()
    action_lower = action_raw.lower()
    err_code = str(event.get("error_code") or "").strip()
    label = str(event.get("label") or "").strip()

    if blocked:
        accent = COLOR_BLOCKED
    elif action_lower in _SECONDARY_ACTIONS:
        accent = COLOR_SECONDARY
    else:
        accent = COLOR_PRIMARY

    if blocked:
        badge_text = f"[BLOCKED] {err_code}" if err_code else f"[BLOCKED] {action_raw}"
    else:
        badge_text = f"{action_raw} {label[:20]}" if label else action_raw

    # Optional guard ROI / bounds rectangle
    guard_box = _project_box(event.get("guard_roi"), eff_screen, (frame_w, frame_h))
    if guard_box is not None:
        gx1, gy1, gx2, gy2 = guard_box
        draw.rectangle([gx1, gy1, gx2, gy2], outline=COLOR_BLOCKED if blocked else accent, width=3)

    bounds_box = _project_box(event.get("bounds"), eff_screen, (frame_w, frame_h))
    if bounds_box is not None:
        bx1, by1, bx2, by2 = bounds_box
        draw.rectangle([bx1, by1, bx2, by2], outline=accent, width=3 if blocked else 2)

    swipe_pts = _extract_swipe_points(event)
    pt = _extract_point(event)

    badge_anchor_x = 8
    badge_anchor_y = 8 + badge_offset_y

    if swipe_pts is not None:
        (raw_x1, raw_y1), (raw_x2, raw_y2) = swipe_pts
        x1, y1 = project_point_to_frame(raw_x1, raw_y1, eff_screen, (frame_w, frame_h))
        x2, y2 = project_point_to_frame(raw_x2, raw_y2, eff_screen, (frame_w, frame_h))

        # Swipe shaft line
        line_w = max(3, int(round(min_dim * 0.008)))
        draw.line([(x1, y1), (x2, y2)], fill=accent, width=line_w)

        # Start marker (filled circle with white outline)
        r_start = max(5, int(round(min_dim * 0.015)))
        draw.ellipse(
            [x1 - r_start, y1 - r_start, x1 + r_start, y1 + r_start],
            fill=accent,
            outline=COLOR_WHITE,
            width=2,
        )

        # End marker (target ring)
        r_end = max(8, int(round(min_dim * 0.024)))
        draw.ellipse(
            [x2 - r_end, y2 - r_end, x2 + r_end, y2 + r_end],
            outline=accent,
            width=2,
        )

        # Arrowhead pointing from (x1, y1) -> (x2, y2)
        dx = float(x2 - x1)
        dy = float(y2 - y1)
        dist = math.hypot(dx, dy)
        if dist >= 1.0:
            ux, uy = dx / dist, dy / dist
            head_len = max(11.0, min_dim * 0.036)
            head_half_w = max(5.5, head_len * 0.52)
            base_x = x2 - ux * head_len
            base_y = y2 - uy * head_len
            left_x = base_x + uy * head_half_w
            left_y = base_y - ux * head_half_w
            right_x = base_x - uy * head_half_w
            right_y = base_y + ux * head_half_w
            draw.polygon([(x2, y2), (left_x, left_y), (right_x, right_y)], fill=accent)

            # Animated progress dot along swipe path
            if eff_progress > 0.0:
                px = int(round(x1 + dx * eff_progress))
                py = int(round(y1 + dy * eff_progress))
                r_prog = max(4, int(round(min_dim * 0.012)))
                draw.ellipse(
                    [px - r_prog, py - r_prog, px + r_prog, py + r_prog],
                    fill=COLOR_WHITE,
                    outline=accent,
                    width=2,
                )

        if blocked:
            pad = max(10, int(round(min_dim * 0.025)))
            rx1 = max(2, min(x1, x2) - pad)
            ry1 = max(2, min(y1, y2) - pad)
            rx2 = min(frame_w - 3, max(x1, x2) + pad)
            ry2 = min(frame_h - 3, max(y1, y2) + pad)
            draw.rectangle([rx1, ry1, rx2, ry2], outline=COLOR_BLOCKED, width=3)

        badge_anchor_x = min(x1, x2)
        badge_anchor_y = max(4, min(y1, y2) - 28)

    elif pt is not None:
        cx, cy = project_point_to_frame(pt[0], pt[1], eff_screen, (frame_w, frame_h))
        r_outer = max(14, int(round(min_dim * 0.044 * (1.0 + 0.35 * eff_progress))))
        r_inner = max(7, int(round(min_dim * 0.022)))
        r_dot = max(3, int(round(min_dim * 0.008)))
        cross_len = r_outer + max(5, int(round(min_dim * 0.015)))

        # Concentric rings
        draw.ellipse(
            [cx - r_outer, cy - r_outer, cx + r_outer, cy + r_outer],
            outline=accent,
            width=3,
        )
        draw.ellipse(
            [cx - r_inner, cy - r_inner, cx + r_inner, cy + r_inner],
            outline=accent,
            width=2,
        )

        # Crosshair lines + center dot
        draw.line([(cx - cross_len, cy), (cx + cross_len, cy)], fill=accent, width=2)
        draw.line([(cx, cy - cross_len), (cx, cy + cross_len)], fill=accent, width=2)
        draw.ellipse(
            [cx - r_dot, cy - r_dot, cx + r_dot, cy + r_dot],
            fill=accent,
            outline=COLOR_WHITE,
            width=1,
        )

        # Prominent red target box when blocked
        if blocked:
            box_r = r_outer + 6
            bx1 = max(2, cx - box_r)
            by1 = max(2, cy - box_r)
            bx2 = min(frame_w - 3, cx + box_r)
            by2 = min(frame_h - 3, cy + box_r)
            draw.rectangle([bx1, by1, bx2, by2], outline=COLOR_BLOCKED, width=3)

        badge_anchor_x = cx - r_outer
        badge_anchor_y = cy - r_outer - 28 if (cy - r_outer - 28) >= 4 else cy + r_outer + 6

    if blocked:
        # Prominent red border accent on blocked frames so failures pop out in replay
        draw.rectangle([1, 1, frame_w - 2, frame_h - 2], outline=COLOR_BLOCKED, width=3)

    _draw_badge(draw, badge_anchor_x, badge_anchor_y, badge_text, accent, eff_font, frame_w, frame_h)
    return image


def _probe_video_info(video_path: str, ffmpeg: str) -> tuple[int, int, float]:
    """Return `(width, height, fps)` for `video_path` using `ffprobe` or `ffmpeg -i` fallback."""
    ffprobe = find_executable("ffprobe")
    if ffprobe:
        try:
            res = subprocess.run(
                [
                    ffprobe,
                    "-v",
                    "error",
                    "-select_streams",
                    "v:0",
                    "-show_entries",
                    "stream=width,height,avg_frame_rate,r_frame_rate",
                    "-of",
                    "default=noprint_wrappers=1:nokey=1",
                    video_path,
                ],
                capture_output=True,
                text=True,
                timeout=5.0,
                check=False,
            )
            if res.returncode == 0 and res.stdout:
                lines = [ln.strip() for ln in res.stdout.splitlines() if ln.strip()]
                if len(lines) >= 2:
                    w = int(lines[0])
                    h = int(lines[1])
                    fps = 0.0
                    for raw in lines[2:]:
                        if raw in ("0/0", "N/A"):
                            continue
                        try:
                            if "/" in raw:
                                num_s, den_s = raw.split("/", 1)
                                num, den = float(num_s), float(den_s)
                                if den > 0 and num > 0:
                                    fps = num / den
                                    break
                            else:
                                val = float(raw)
                                if val > 0:
                                    fps = val
                                    break
                        except ValueError:
                            continue
                    if w > 0 and h > 0:
                        return (w, h, fps)
        except Exception:
            pass

    try:
        res = subprocess.run(
            [ffmpeg, "-hide_banner", "-i", video_path],
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
        )
        stderr = res.stderr or ""
        m_dim = re.search(r"Video:.*?,\s*(\d{2,5})x(\d{2,5})(?:\b|,|\s)", stderr)
        m_fps = re.search(r"(\d+(?:\.\d+)?)\s*fps", stderr)
        if m_dim:
            w, h = int(m_dim.group(1)), int(m_dim.group(2))
            fps = float(m_fps.group(1)) if m_fps else 0.0
            return (w, h, fps)
    except Exception:
        pass
    return (0, 0, 0.0)


def annotate_recording_mp4(
    payload: dict[str, Any],
    *,
    in_place: bool | None = None,
    out_path: str | None = None,
) -> dict[str, Any]:
    """Offline MP4 annotation pipeline burning action overlays onto recorded frames.

    Accepts the payload dict produced by `_TeeRecordingSession.take_annotation_payload()`
    (supporting both `video_path`/`path` and `events`/`action_events`). Runs safely outside
    `daemon.exec_lock` and returns gracefully (`{"ok": True, "annotated": False, "reason": ...}`)
    when there are no events, the video is missing, or `ffmpeg` is unavailable.
    """
    t0 = time.perf_counter()

    def _skipped(reason: str, path_str: str = "") -> dict[str, Any]:
        return {
            "ok": True,
            "annotated": False,
            "reason": reason,
            "path": path_str,
            "events_drawn": 0,
            "blocked_events": 0,
            "frames_total": 0,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1),
        }

    if not isinstance(payload, dict):
        return _skipped("invalid_payload")

    raw_video = payload.get("video_path") or payload.get("path")
    video_str = str(raw_video) if raw_video else ""

    raw_events = payload.get("events")
    if raw_events is None:
        raw_events = payload.get("action_events")
    events: list[dict[str, Any]] = [ev for ev in (raw_events or []) if isinstance(ev, dict)]

    if not events:
        return _skipped("no_events", video_str)

    if not video_str:
        return _skipped("video_missing", "")

    src_path = Path(video_str).expanduser().resolve()
    if not src_path.is_file() or src_path.stat().st_size == 0:
        return _skipped("video_missing", str(src_path))

    ffmpeg = find_executable("ffmpeg")
    if not ffmpeg:
        return _skipped("ffmpeg_missing", str(src_path))

    vid_w, vid_h, probed_fps = _probe_video_info(str(src_path), ffmpeg)
    if vid_w <= 0 or vid_h <= 0:
        return _skipped("probe_failed", str(src_path))

    payload_fps = payload.get("fps")
    try:
        eff_fps = float(payload_fps) if (payload_fps and float(payload_fps) > 0) else 0.0
    except (TypeError, ValueError):
        eff_fps = 0.0
    if eff_fps <= 0.0:
        eff_fps = probed_fps if probed_fps > 0 else 15.0

    written_frames = payload.get("written_frames") or []
    persist_opt = payload.get("persist_frames")
    eff_persist = (
        int(persist_opt)
        if (persist_opt is not None and int(persist_opt) >= 1)
        else max(3, int(round(eff_fps * 0.4)))
    )

    frame_events = map_events_to_frames(
        written_frames,
        events,
        fps=eff_fps,
        persist_frames=eff_persist,
    )

    # Fallback when caller provided events without `written_frames`
    if not frame_events and not written_frames:
        started_mono = payload.get("started_mono")
        if started_mono is not None:
            try:
                base_mono = float(started_mono)
            except (TypeError, ValueError):
                base_mono = None
        else:
            ts_vals = [t for t in (_extract_event_monotonic(ev) for ev in events) if t is not None]
            base_mono = min(ts_vals) if ts_vals else None
        for ev in events:
            ev_ts = _extract_event_monotonic(ev)
            if ev_ts is not None and base_mono is not None:
                base_idx = max(0, int(round((ev_ts - base_mono) * eff_fps)))
            else:
                base_idx = 0
            for offset in range(eff_persist):
                frame_events.setdefault(base_idx + offset, []).append(ev)

    if not frame_events:
        return _skipped("no_mapped_events", str(src_path))

    # Track each event's first active frame for smooth progress animation
    event_first_frame: dict[int, int] = {}
    for f_idx in sorted(frame_events.keys()):
        for ev in frame_events[f_idx]:
            ev_id = id(ev)
            if ev_id not in event_first_frame:
                event_first_frame[ev_id] = f_idx

    # Determine destination path (atomic move into place)
    eff_out = out_path or payload.get("out_path")
    eff_in_place = in_place if in_place is not None else payload.get("in_place")
    if eff_out:
        target_path = Path(str(eff_out)).expanduser().resolve()
    elif eff_in_place is False:
        target_path = src_path.with_name(f"{src_path.stem}.annotated{src_path.suffix or '.mp4'}")
    else:
        target_path = src_path

    target_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target_path.parent / f".{target_path.stem}.{os.getpid()}.{uuid.uuid4().hex[:6]}.tmp.mp4"

    screen_size = _parse_size_pair(payload.get("screen_size"))
    font = _load_font(max(12, min(18, int(vid_w / 32))))
    frame_bytes_len = vid_w * vid_h * 3
    fps_str = str(int(round(eff_fps))) if abs(eff_fps - round(eff_fps)) < 1e-3 else f"{eff_fps:.3f}"

    dec_cmd = [
        ffmpeg,
        "-hide_banner",
        "-loglevel",
        "error",
        "-i",
        str(src_path),
        "-f",
        "rawvideo",
        "-pix_fmt",
        "rgb24",
        "pipe:1",
    ]
    enc_cmd = [
        ffmpeg,
        "-hide_banner",
        "-loglevel",
        "error",
        "-f",
        "rawvideo",
        "-pix_fmt",
        "rgb24",
        "-s",
        f"{vid_w}x{vid_h}",
        "-r",
        fps_str,
        "-i",
        "pipe:0",
    ]
    if vid_w % 2 != 0 or vid_h % 2 != 0:
        enc_cmd.extend(["-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2"])
    enc_cmd.extend(
        [
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            "-movflags",
            "+faststart",
            "-y",
            str(tmp_path),
        ]
    )

    dec_proc: subprocess.Popen[bytes] | None = None
    enc_proc: subprocess.Popen[bytes] | None = None
    total_frames = 0
    annotated_frames = 0
    drawn_event_ids: set[int] = set()
    drawn_blocked_ids: set[int] = set()
    progress_denom = float(max(1, eff_persist - 1))

    try:
        dec_proc = subprocess.Popen(
            dec_cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        enc_proc = subprocess.Popen(
            enc_cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        assert dec_proc.stdout is not None
        assert enc_proc.stdin is not None

        buf = bytearray()
        read_size = max(65536, frame_bytes_len)
        while True:
            chunk = dec_proc.stdout.read(read_size)
            if not chunk:
                break
            buf.extend(chunk)
            while len(buf) >= frame_bytes_len:
                raw_frame = bytes(buf[:frame_bytes_len])
                del buf[:frame_bytes_len]

                active = frame_events.get(total_frames)
                if active:
                    im = Image.frombytes("RGB", (vid_w, vid_h), raw_frame)
                    for slot_i, ev in enumerate(active):
                        ev_id = id(ev)
                        first_f = event_first_frame.get(ev_id, total_frames)
                        prog = max(0.0, min(1.0, (total_frames - first_f) / progress_denom))
                        draw_event_overlay(
                            im,
                            ev,
                            screen_size=screen_size,
                            progress=prog,
                            font=font,
                            badge_offset_y=slot_i * 26,
                        )
                        drawn_event_ids.add(ev_id)
                        if _is_blocked_event(ev):
                            drawn_blocked_ids.add(ev_id)
                    enc_proc.stdin.write(im.tobytes())
                    annotated_frames += 1
                else:
                    enc_proc.stdin.write(raw_frame)
                total_frames += 1

        try:
            enc_proc.stdin.close()
        except OSError:
            pass

        dec_err = dec_proc.stderr.read().decode("utf-8", errors="replace").strip() if dec_proc.stderr else ""
        enc_err = enc_proc.stderr.read().decode("utf-8", errors="replace").strip() if enc_proc.stderr else ""
        dec_rc = dec_proc.wait(timeout=30.0)
        enc_rc = enc_proc.wait(timeout=60.0)

        if total_frames == 0:
            return _skipped("decoded_zero_frames", str(src_path))
        if dec_rc != 0 or enc_rc != 0 or not tmp_path.is_file() or tmp_path.stat().st_size == 0:
            detail = enc_err or dec_err or f"dec={dec_rc}, enc={enc_rc}"
            return _skipped(f"ffmpeg_failed: {detail}", str(src_path))

        os.replace(tmp_path, target_path)
        return {
            "ok": True,
            "annotated": True,
            "path": str(target_path),
            "events_drawn": len(drawn_event_ids),
            "blocked_events": len(drawn_blocked_ids),
            "frames_total": total_frames,
            "frames_annotated": annotated_frames,
            "bytes": target_path.stat().st_size,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1),
        }
    except Exception as exc:
        return _skipped(f"error: {exc}", str(src_path))
    finally:
        for proc in (dec_proc, enc_proc):
            if proc is not None and proc.poll() is None:
                try:
                    proc.kill()
                    proc.wait(timeout=2.0)
                except Exception:
                    pass
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
