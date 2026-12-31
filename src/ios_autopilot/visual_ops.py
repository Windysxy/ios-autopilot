"""Pure stdlib + Pillow visual math, ROI cropping, and 0-Token temporal anomaly analysis."""

from __future__ import annotations

import math
import os
import subprocess
import time
from typing import Any

from PIL import Image

from .device import find_executable

FINGERPRINT_SIZE: tuple[int, int] = (48, 48)
FINGERPRINT_BYTES: int = 48 * 48


def frame_fingerprint(img: Image.Image) -> bytes:
    """Convert an image to a 48x48 grayscale raw 2304-byte fingerprint."""
    gray = img.convert("L")
    if gray.size != FINGERPRINT_SIZE:
        gray = gray.resize(FINGERPRINT_SIZE, Image.Resampling.BILINEAR)
    return gray.tobytes()


def compute_mad(fp_a: bytes, fp_b: bytes) -> float:
    """Compute exact Mean Absolute Difference (0.0..255.0) between two equal-length byte buffers."""
    if not fp_a or len(fp_a) != len(fp_b):
        raise ValueError(f"Fingerprints must be non-empty and equal length (got {len(fp_a)} vs {len(fp_b)}).")
    total = sum(abs(a - b) for a, b in zip(fp_a, fp_b))
    return total / float(len(fp_a))


def compute_luma_stats(fp: bytes) -> tuple[float, float]:
    """Return `(mean_luma, std_luma)` for a grayscale fingerprint buffer."""
    if not fp:
        raise ValueError("Fingerprint buffer must be non-empty.")
    n = float(len(fp))
    mean = sum(fp) / n
    var = sum((v - mean) ** 2 for v in fp) / n
    return (mean, math.sqrt(var))


def parse_roi(roi_str: str) -> tuple[float, float, float, float]:
    """Parse an ROI string `'x,y,w,h'` and validate positive width and height."""
    parts = [p.strip() for p in (roi_str or "").split(",") if p.strip()]
    if len(parts) != 4:
        raise ValueError(f"Invalid ROI '{roi_str}'. Expected 'x,y,w,h' (e.g. '0.1,0.2,0.8,0.6' or '20,100,350,400').")
    try:
        x, y, w, h = (float(p) for p in parts)
    except ValueError as exc:
        raise ValueError(f"Invalid numeric ROI '{roi_str}': {exc}") from exc
    if not all(math.isfinite(v) for v in (x, y, w, h)):
        raise ValueError(f"ROI values must be finite numbers, got '{roi_str}'.")
    if x < 0.0 or y < 0.0 or w <= 0.0 or h <= 0.0:
        raise ValueError(f"ROI requires x>=0, y>=0, w>0, h>0, got '{roi_str}'.")
    return (x, y, w, h)


def crop_roi(
    img: Image.Image,
    roi: tuple[float, float, float, float],
    screen_size: tuple[int, int] | None = None,
) -> Image.Image:
    """Crop an ROI from `img` supporting normalized [0..1] or logical-point coordinates.

    - If all 4 values are in [0.0, 1.0] (with w <= 1.0, h <= 1.0), treats as normalized fractions of `img`.
    - Otherwise treats as iOS action-space logical point coordinates and maps to `img` pixels using
      `(img.width / screen_w, img.height / screen_h)` when `screen_size` is provided, else 1:1.
    - Always clamps cleanly inside image bounds (>= 1x1).
    """
    rx, ry, rw, rh = roi
    if rw <= 0.0 or rh <= 0.0:
        raise ValueError(f"ROI width and height must be positive, got {roi!r}.")
    img_w, img_h = img.size
    if img_w <= 0 or img_h <= 0:
        raise ValueError(f"Invalid image dimensions: {img.size!r}.")

    is_normalized = 0.0 <= rx <= 1.0 and 0.0 <= ry <= 1.0 and 0.0 < rw <= 1.0 and 0.0 < rh <= 1.0
    if is_normalized:
        x1 = int(round(rx * img_w))
        y1 = int(round(ry * img_h))
        x2 = int(round((rx + rw) * img_w))
        y2 = int(round((ry + rh) * img_h))
    else:
        if screen_size and screen_size[0] > 0 and screen_size[1] > 0:
            scale_x = img_w / float(screen_size[0])
            scale_y = img_h / float(screen_size[1])
        else:
            scale_x = 1.0
            scale_y = 1.0
        x1 = int(round(rx * scale_x))
        y1 = int(round(ry * scale_y))
        x2 = int(round((rx + rw) * scale_x))
        y2 = int(round((ry + rh) * scale_y))

    x1 = max(0, min(img_w - 1, x1))
    y1 = max(0, min(img_h - 1, y1))
    x2 = max(x1 + 1, min(img_w, x2))
    y2 = max(y1 + 1, min(img_h, y2))
    return img.crop((x1, y1, x2, y2))


def crop_click_roi(
    img: Image.Image,
    x: float,
    y: float,
    screen_size: tuple[int, int] | None,
    roi_radius: float = 0.08,
) -> tuple[Image.Image, tuple[int, int, int, int]]:
    """Crop a local ROI centered on logical-point tap `(x, y)` in `img` pixel space.

    Returns `(cropped_img, (x1, y1, x2, y2))` where the box is in `img` pixel coordinates.
    """
    if roi_radius <= 0.0:
        raise ValueError(f"roi_radius must be positive, got {roi_radius}.")
    img_w, img_h = img.size
    if img_w <= 0 or img_h <= 0:
        raise ValueError(f"Invalid image dimensions: {img.size!r}.")

    if screen_size and screen_size[0] > 0 and screen_size[1] > 0:
        scale_x = img_w / float(screen_size[0])
        scale_y = img_h / float(screen_size[1])
    else:
        scale_x = 1.0
        scale_y = 1.0

    cx = int(round(x * scale_x))
    cy = int(round(y * scale_y))

    if roi_radius <= 1.0:
        half = max(16, int(round(min(img_w, img_h) * roi_radius)))
        half_x = half
        half_y = half
    else:
        half_x = max(16, int(round(roi_radius * scale_x)))
        half_y = max(16, int(round(roi_radius * scale_y)))

    x1 = max(0, min(img_w - 1, cx - half_x))
    y1 = max(0, min(img_h - 1, cy - half_y))
    x2 = max(x1 + 1, min(img_w, cx + half_x))
    y2 = max(y1 + 1, min(img_h, cy + half_y))
    return img.crop((x1, y1, x2, y2)), (x1, y1, x2, y2)


class TemporalAnalyzer:
    """Streaming and batch 48x48 grayscale 0-Token temporal anomaly detector."""

    def __init__(
        self,
        *,
        transition_threshold: float = 8.0,
        flash_return_threshold: float = 2.0,
        flash_jump_threshold: float = 12.0,
        black_luma_threshold: float = 12.0,
        white_luma_threshold: float = 248.0,
        flat_std_threshold: float = 4.0,
    ) -> None:
        self.transition_threshold = float(transition_threshold)
        self.flash_return_threshold = float(flash_return_threshold)
        self.flash_jump_threshold = float(flash_jump_threshold)
        self.black_luma_threshold = float(black_luma_threshold)
        self.white_luma_threshold = float(white_luma_threshold)
        self.flat_std_threshold = float(flat_std_threshold)

        self.frames_analyzed: int = 0
        self._first_ts_ms: float | None = None
        self._last_ts_ms: float | None = None
        self._prev2_fp: bytes | None = None
        self._prev1_fp: bytes | None = None
        self._prev1_ts_ms: float | None = None
        self._prev_adj_mad: float = 0.0

        self.transition_events: list[dict[str, Any]] = []
        self.flash_events: list[dict[str, Any]] = []
        self.black_events: list[dict[str, Any]] = []
        self.white_events: list[dict[str, Any]] = []

    def add_frame(self, fp: bytes, ts_ms: float) -> None:
        """Ingest one 48x48 grayscale fingerprint with timestamp in milliseconds."""
        idx = self.frames_analyzed
        self.frames_analyzed += 1

        if self._first_ts_ms is None:
            self._first_ts_ms = float(ts_ms)
        self._last_ts_ms = float(ts_ms)

        mean_luma, std_luma = compute_luma_stats(fp)
        if mean_luma < self.black_luma_threshold and std_luma < self.flat_std_threshold:
            self.black_events.append(
                {
                    "frame": idx,
                    "ts_ms": round(float(ts_ms), 1),
                    "mean_luma": round(mean_luma, 2),
                    "std_luma": round(std_luma, 2),
                }
            )
        if mean_luma > self.white_luma_threshold and std_luma < self.flat_std_threshold:
            self.white_events.append(
                {
                    "frame": idx,
                    "ts_ms": round(float(ts_ms), 1),
                    "mean_luma": round(mean_luma, 2),
                    "std_luma": round(std_luma, 2),
                }
            )

        if self._prev1_fp is not None:
            cur_mad = compute_mad(self._prev1_fp, fp)
            if self._prev_adj_mad <= self.transition_threshold and cur_mad > self.transition_threshold:
                self.transition_events.append(
                    {
                        "frame": idx,
                        "ts_ms": round(float(ts_ms), 1),
                        "mad": round(cur_mad, 2),
                    }
                )
            self._prev_adj_mad = cur_mad

            if self._prev2_fp is not None:
                return_mad = compute_mad(self._prev2_fp, fp)
                if return_mad < self.flash_return_threshold and cur_mad > self.flash_jump_threshold:
                    flash_ts = self._prev1_ts_ms if self._prev1_ts_ms is not None else float(ts_ms)
                    self.flash_events.append(
                        {
                            "frame": idx - 1,
                            "ts_ms": round(flash_ts, 1),
                            "jump_mad": round(cur_mad, 2),
                            "return_mad": round(return_mad, 2),
                        }
                    )

        self._prev2_fp = self._prev1_fp
        self._prev1_fp = fp
        self._prev1_ts_ms = float(ts_ms)

    def summary(self, analyze_elapsed_ms: float | None = None) -> dict[str, Any]:
        """Return structured temporal anomaly summary."""
        if self._first_ts_ms is not None and self._last_ts_ms is not None:
            duration_ms = max(0.0, self._last_ts_ms - self._first_ts_ms)
        else:
            duration_ms = 0.0

        if self.frames_analyzed > 1 and duration_ms > 0.0:
            effective_fps = round((self.frames_analyzed - 1) / (duration_ms / 1000.0), 2)
        else:
            effective_fps = 0.0

        flash_count = len(self.flash_events)
        black_count = len(self.black_events)
        white_count = len(self.white_events)

        return {
            "frames_analyzed": self.frames_analyzed,
            "duration_ms": round(duration_ms, 1),
            "effective_fps": effective_fps,
            "analyze_elapsed_ms": round(analyze_elapsed_ms, 1) if analyze_elapsed_ms is not None else None,
            "transitions_count": len(self.transition_events),
            "transition_events": list(self.transition_events),
            "flash_count": flash_count,
            "flash_events": list(self.flash_events),
            "black_frame_count": black_count,
            "black_events": list(self.black_events),
            "white_frame_count": white_count,
            "white_events": list(self.white_events),
            "anomalies_detected": bool(flash_count or black_count or white_count),
        }


def _probe_video_fps(video_path: str) -> float | None:
    ffprobe = find_executable("ffprobe")
    if not ffprobe:
        return None
    try:
        proc = subprocess.run(
            [
                ffprobe,
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-show_entries",
                "stream=avg_frame_rate,r_frame_rate",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                video_path,
            ],
            capture_output=True,
            text=True,
            timeout=3.0,
            check=False,
        )
        if proc.returncode != 0:
            return None
        for line in proc.stdout.splitlines():
            raw = line.strip()
            if not raw or raw in ("0/0", "N/A"):
                continue
            if "/" in raw:
                num_s, den_s = raw.split("/", 1)
                num, den = float(num_s), float(den_s)
                if den > 0 and num > 0:
                    fps = num / den
                    if 0.1 <= fps <= 240.0:
                        return fps
            else:
                fps = float(raw)
                if 0.1 <= fps <= 240.0:
                    return fps
    except Exception:
        return None
    return None


def analyze_video_file(
    video_path: str,
    *,
    transition_threshold: float = 8.0,
    flash_return_threshold: float = 2.0,
    flash_jump_threshold: float = 12.0,
    fps_hint: float | None = None,
) -> dict[str, Any]:
    """Decode a video file via ffmpeg into 48x48 raw grayscale frames and run TemporalAnalyzer."""
    abs_path = os.path.abspath(video_path)
    if not os.path.isfile(abs_path):
        raise FileNotFoundError(f"Video file not found: {abs_path}")

    ffmpeg = find_executable("ffmpeg")
    if not ffmpeg:
        raise RuntimeError(
            "`ffmpeg` is required to analyze video files (`iap record analyze`). "
            "Install with `brew install ffmpeg`."
        )

    eff_fps = float(fps_hint) if (fps_hint and fps_hint > 0) else (_probe_video_fps(abs_path) or 30.0)
    frame_step_ms = 1000.0 / eff_fps

    t0 = time.perf_counter()
    cmd = [
        ffmpeg,
        "-v",
        "error",
        "-i",
        abs_path,
        "-vf",
        "scale=48:48,format=gray",
        "-f",
        "rawvideo",
        "-pix_fmt",
        "gray",
        "pipe:1",
    ]
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    analyzer = TemporalAnalyzer(
        transition_threshold=transition_threshold,
        flash_return_threshold=flash_return_threshold,
        flash_jump_threshold=flash_jump_threshold,
    )

    assert proc.stdout is not None
    idx = 0
    buf = bytearray()
    try:
        while True:
            chunk = proc.stdout.read(FINGERPRINT_BYTES * 8)
            if not chunk:
                break
            buf.extend(chunk)
            while len(buf) >= FINGERPRINT_BYTES:
                fp = bytes(buf[:FINGERPRINT_BYTES])
                del buf[:FINGERPRINT_BYTES]
                analyzer.add_frame(fp, ts_ms=idx * frame_step_ms)
                idx += 1
    finally:
        proc.stdout.close()
        stderr_raw = proc.stderr.read().decode("utf-8", errors="replace").strip() if proc.stderr else ""
        if proc.stderr:
            proc.stderr.close()
        rc = proc.wait(timeout=15.0)

    if rc != 0:
        raise RuntimeError(f"ffmpeg failed decoding '{abs_path}' (exit {rc}): {stderr_raw}")

    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    summary = analyzer.summary(analyze_elapsed_ms=elapsed_ms)
    summary["ok"] = True
    summary["path"] = abs_path
    return summary
