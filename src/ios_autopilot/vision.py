"""Lightweight screenshot compression, Set-of-Mark (SoM) overlay, ref metadata, and visual stability wait."""

from __future__ import annotations

import collections
import hashlib
import io
import json
import os
import re
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFont

from .models import UIElement
from .visual_ops import compute_mad, crop_roi, frame_fingerprint, parse_roi

SNAP_PRESETS: dict[str, tuple[int, int]] = {
    "standard": (1080, 72),
    "fast": (720, 70),
    "agent": (540, 60),
}

_REF_META_LOCK = threading.Lock()
_REF_META_CACHE: dict[Any, dict[str, Any]] = {}
_REF_META_PATH_KEYS: collections.deque[str] = collections.deque()
_REF_META_FRAME_KEYS: collections.deque[str] = collections.deque()
_REF_META_MAX_ENTRIES = 128


def _parse_int_env(name: str) -> int | None:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return None
    try:
        return int(raw)
    except ValueError:
        return None


def _resolve_snap_options(
    preset: str | None = None,
    max_width: int | None = None,
    quality: int | None = None,
    default_width: int = 1080,
    default_quality: int = 72,
) -> tuple[int, int]:
    """Resolve effective `(max_width, quality)` from CLI flags, presets, and `IAP_SNAP_*` env vars.

    Precedence (lowest -> highest):
      1. `default_width` / `default_quality`
      2. `IAP_SNAP_PRESET` env var
      3. `IAP_SNAP_MAX_WIDTH` / `IAP_SNAP_QUALITY` env vars
      4. Explicit CLI `--preset`
      5. Explicit CLI `--max-width` / `--quality`
    """
    eff_w = int(default_width)
    eff_q = int(default_quality)

    env_preset = os.environ.get("IAP_SNAP_PRESET", "").strip().lower()
    if env_preset:
        if env_preset not in SNAP_PRESETS:
            raise ValueError(
                f"Invalid IAP_SNAP_PRESET '{env_preset}'. Choose from: {', '.join(SNAP_PRESETS.keys())}."
            )
        eff_w, eff_q = SNAP_PRESETS[env_preset]

    env_w = _parse_int_env("IAP_SNAP_MAX_WIDTH")
    if env_w is not None and env_w >= 0:
        eff_w = env_w
    env_q = _parse_int_env("IAP_SNAP_QUALITY")
    if env_q is not None and 1 <= env_q <= 95:
        eff_q = env_q

    if preset is not None:
        key = preset.strip().lower()
        if key not in SNAP_PRESETS:
            raise ValueError(
                f"Unknown snap preset '{preset}'. Choose from: {', '.join(SNAP_PRESETS.keys())}."
            )
        eff_w, eff_q = SNAP_PRESETS[key]

    if max_width is not None:
        eff_w = int(max_width)
    if quality is not None:
        eff_q = max(1, min(95, int(quality)))

    return eff_w, eff_q


resolve_snap_options = _resolve_snap_options


def _default_snap_path(prefix: str = "iap-snap", suffix: str = ".jpg") -> str:
    snap_dir = Path(tempfile.gettempdir()) / "ios-autopilot-snaps"
    snap_dir.mkdir(parents=True, exist_ok=True)
    ts = int(time.time() * 1000)
    return str(snap_dir / f"{prefix}-{ts}{suffix}")


def _ref_meta_dir() -> Path:
    d = Path(tempfile.gettempdir()) / "ios-autopilot-refs"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _norm_session(session: str | None) -> str:
    raw = (session or "").strip()
    if not raw:
        return ""
    return re.sub(r"[^A-Za-z0-9._-]", "_", raw)


def _norm_image_path(image_path: str) -> str:
    return os.path.realpath(os.path.abspath(image_path))


def _ref_meta_path(image_path: str) -> Path:
    resolved = _norm_image_path(image_path)
    digest = hashlib.sha256(resolved.encode("utf-8")).hexdigest()[:24]
    return _ref_meta_dir() / f"{digest}.json"


def _latest_ref_meta_path(udid: str, session: str | None = None) -> Path:
    safe_u = re.sub(r"[^A-Za-z0-9._-]", "_", udid or "default")
    sess = _norm_session(session)
    if sess:
        return _ref_meta_dir() / f"latest-{safe_u}--{sess}.json"
    return _ref_meta_dir() / f"latest-{safe_u}.json"


def _cache_bounded_key(key: str, queue_ref: collections.deque[str], payload: dict[str, Any]) -> None:
    if key not in _REF_META_CACHE:
        queue_ref.append(key)
    _REF_META_CACHE[key] = payload
    while len(queue_ref) > _REF_META_MAX_ENTRIES:
        old = queue_ref.popleft()
        _REF_META_CACHE.pop(old, None)


def save_ref_meta(
    image_path: str,
    *,
    screen_size: tuple[int, int] | None = None,
    fg_app: str | None = None,
    frame_id: str | None = None,
    udid: str | None = None,
    output_size: tuple[int, int] | None = None,
    native_pixel_size: tuple[int, int] | None = None,
    session: str | None = None,
) -> dict[str, Any]:
    """Persist lightweight metadata for a saved screenshot and update `_REF_META_CACHE`."""
    norm_sess = _norm_session(session)
    payload: dict[str, Any] = {
        "path": os.path.abspath(image_path),
        "saved_at": time.time(),
    }
    if screen_size and screen_size[0] > 0 and screen_size[1] > 0:
        payload["screen_size"] = [int(screen_size[0]), int(screen_size[1])]
    if output_size and output_size[0] > 0 and output_size[1] > 0:
        payload["output_size"] = [int(output_size[0]), int(output_size[1])]
    eff_native_size = native_pixel_size
    if (
        (eff_native_size is None or eff_native_size[0] <= 0 or eff_native_size[1] <= 0)
        and udid
    ):
        prev = load_latest_ref_meta(str(udid), norm_sess)
        prev_native = prev.get("native_pixel_size") if isinstance(prev, dict) else None
        if isinstance(prev_native, (list, tuple)) and len(prev_native) == 2:
            try:
                pn_w, pn_h = int(prev_native[0]), int(prev_native[1])
            except (TypeError, ValueError):
                pn_w, pn_h = 0, 0
            if pn_w > 0 and pn_h > 0:
                ref_size = (
                    screen_size
                    if (screen_size and screen_size[0] > 0 and screen_size[1] > 0)
                    else (
                        output_size
                        if (output_size and output_size[0] > 0 and output_size[1] > 0)
                        else None
                    )
                )
                aspect_ok = True
                if ref_size is not None:
                    rw, rh = int(ref_size[0]), int(ref_size[1])
                    if pn_w != pn_h and rw != rh:
                        aspect_ok = (pn_w > pn_h) == (rw > rh)
                if aspect_ok:
                    eff_native_size = (pn_w, pn_h)

    if eff_native_size and eff_native_size[0] > 0 and eff_native_size[1] > 0:
        payload["native_pixel_size"] = [int(eff_native_size[0]), int(eff_native_size[1])]
    if fg_app:
        payload["fg_app"] = str(fg_app)
    if frame_id:
        payload["frame_id"] = str(frame_id)
    if udid:
        payload["udid"] = str(udid)
    if norm_sess:
        payload["session"] = norm_sess

    norm_path = _norm_image_path(image_path)
    with _REF_META_LOCK:
        _cache_bounded_key(norm_path, _REF_META_PATH_KEYS, payload)
        if frame_id:
            _cache_bounded_key(str(frame_id), _REF_META_FRAME_KEYS, payload)
        if udid:
            _REF_META_CACHE[(str(udid), norm_sess)] = payload

    try:
        serialized = json.dumps(payload, ensure_ascii=False)
        _ref_meta_path(image_path).write_text(serialized, encoding="utf-8")
        if udid:
            _latest_ref_meta_path(str(udid), norm_sess).write_text(serialized, encoding="utf-8")
    except OSError:
        pass
    return dict(payload)


def load_ref_meta(image_path: str) -> dict[str, Any] | None:
    """Load persisted reference screenshot metadata if present."""
    if not image_path:
        return None
    norm_path = _norm_image_path(image_path)
    with _REF_META_LOCK:
        cached = _REF_META_CACHE.get(norm_path)
        if cached is not None:
            return dict(cached)
    path = _ref_meta_path(image_path)
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            with _REF_META_LOCK:
                _cache_bounded_key(norm_path, _REF_META_PATH_KEYS, data)
            return dict(data)
        return None
    except (OSError, json.JSONDecodeError):
        return None


def load_latest_ref_meta(udid: str, session: str | None = None) -> dict[str, Any] | None:
    """Load the latest saved reference metadata for `(udid, session or '')`."""
    if not udid:
        return None
    norm_sess = _norm_session(session)
    scope_key = (str(udid), norm_sess)
    with _REF_META_LOCK:
        cached = _REF_META_CACHE.get(scope_key)
        if cached is not None:
            return dict(cached)
    path = _latest_ref_meta_path(str(udid), norm_sess)
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            with _REF_META_LOCK:
                _REF_META_CACHE[scope_key] = data
            return dict(data)
    except (OSError, json.JSONDecodeError):
        pass
    return None


def load_ref_meta_by_frame(frame_id: str) -> dict[str, Any] | None:
    """Load cached reference metadata indexed by `frame_id`."""
    if not frame_id:
        return None
    with _REF_META_LOCK:
        cached = _REF_META_CACHE.get(str(frame_id))
        return dict(cached) if cached is not None else None


def slot_frame_meets_resolution(frame: Any, requested_max_width: int) -> bool:
    """Return True when a FrameSlot frame satisfies `requested_max_width` within an 85% tolerance.

    Returns False if `frame` is None or `requested_max_width <= 0` (native full resolution requested).
    """
    if frame is None:
        return False
    if int(requested_max_width) <= 0:
        return False
    width = getattr(frame, "width", 0) or 0
    return float(width) >= float(requested_max_width) * 0.85


def _load_font(size: int = 18) -> ImageFont.ImageFont | ImageFont.FreeTypeFont:
    candidates = (
        "/System/Library/Fonts/SFNS.ttf",
        "/System/Library/Fonts/Helvetica.ttc",
        "/Library/Fonts/Arial.ttf",
    )
    for font_path in candidates:
        if os.path.exists(font_path):
            try:
                return ImageFont.truetype(font_path, size=size)
            except Exception:
                pass
    return ImageFont.load_default()


def _save_pil_jpeg(
    img: Image.Image,
    out_path: str | None = None,
    max_width: int = 1080,
    quality: int = 72,
) -> dict[str, Any]:
    dest = out_path or _default_snap_path("iap-snap", ".jpg")
    Path(dest).parent.mkdir(parents=True, exist_ok=True)

    rgb = img.convert("RGB")
    orig_w, orig_h = rgb.size
    if max_width > 0 and orig_w > max_width:
        ratio = max_width / float(orig_w)
        new_size = (max_width, max(1, int(round(orig_h * ratio))))
        rgb = rgb.resize(new_size, Image.Resampling.LANCZOS)
    rgb.save(dest, format="JPEG", quality=quality, optimize=True)
    final_w, final_h = rgb.size

    return {
        "path": os.path.abspath(dest),
        "width": final_w,
        "height": final_h,
        "original_width": orig_w,
        "original_height": orig_h,
        "bytes": os.path.getsize(dest),
    }


def compress_screenshot(
    src_path: str,
    out_path: str | None = None,
    max_width: int = 1080,
    quality: int = 72,
) -> dict[str, Any]:
    """Resize and convert a raw PNG/JPEG screenshot into a lightweight JPEG."""
    with Image.open(src_path) as img:
        return _save_pil_jpeg(img, out_path=out_path, max_width=max_width, quality=quality)


def compress_jpeg_bytes(
    jpeg_bytes: bytes,
    out_path: str | None = None,
    max_width: int = 540,
    quality: int = 60,
) -> dict[str, Any]:
    """Decode in-memory JPEG bytes (e.g. from FrameSlot), resize locally, and save as JPEG."""
    with Image.open(io.BytesIO(jpeg_bytes)) as img:
        return _save_pil_jpeg(img, out_path=out_path, max_width=max_width, quality=quality)


def annotate_som(
    image_path: str,
    elements: list[UIElement],
    screen_width: int,
    screen_height: int,
    out_path: str | None = None,
    max_width: int = 1080,
    quality: int = 75,
) -> dict[str, Any]:
    """Draw numbered `#N` Set-of-Mark boxes onto a screenshot.

    Properly scales iOS logical point coordinates (e.g. 393x852) to the
    resized pixel dimensions of the output JPEG.
    """
    dest = out_path or _default_snap_path("iap-som", ".jpg")
    Path(dest).parent.mkdir(parents=True, exist_ok=True)

    with Image.open(image_path) as raw:
        rgb = raw.convert("RGB")
        orig_w, orig_h = rgb.size
        if max_width > 0 and orig_w > max_width:
            ratio = max_width / float(orig_w)
            rgb = rgb.resize((max_width, max(1, int(round(orig_h * ratio)))), Image.Resampling.LANCZOS)

        img_w, img_h = rgb.size
        sw = screen_width if screen_width > 0 else img_w
        sh = screen_height if screen_height > 0 else img_h
        scale_x = img_w / float(sw)
        scale_y = img_h / float(sh)

        draw = ImageDraw.Draw(rgb)
        font = _load_font(size=max(14, int(img_w * 0.022)))
        palette = ("#E53935", "#1E88E5", "#43A047", "#FB8C00", "#8E24AA", "#00897B")
        legend: list[dict[str, Any]] = []

        for el in elements:
            if not el.bounds:
                continue
            color = palette[(el.index - 1) % len(palette)]
            x1 = max(0, int(round(el.bounds.x * scale_x)))
            y1 = max(0, int(round(el.bounds.y * scale_y)))
            x2 = min(img_w - 1, int(round(el.bounds.right * scale_x)))
            y2 = min(img_h - 1, int(round(el.bounds.bottom * scale_y)))
            if x2 <= x1 or y2 <= y1:
                continue

            draw.rectangle([x1, y1, x2, y2], outline=color, width=2)
            tag = f"#{el.index}"
            tb = draw.textbbox((0, 0), tag, font=font)
            tw, th = tb[2] - tb[0], tb[3] - tb[1]
            pad = 3
            bx1 = x1
            by1 = max(0, y1 - th - pad * 2)
            bx2 = min(img_w - 1, bx1 + tw + pad * 2)
            by2 = min(img_h - 1, by1 + th + pad * 2)
            draw.rectangle([bx1, by1, bx2, by2], fill=color)
            draw.text((bx1 + pad, by1 + pad), tag, fill="#FFFFFF", font=font)

            legend.append(
                {
                    "index": el.index,
                    "role": el.role,
                    "label": el.display_label(),
                    "center_pt": list(el.bounds.center),
                }
            )

        rgb.save(dest, format="JPEG", quality=quality, optimize=True)

    return {
        "path": os.path.abspath(dest),
        "width": img_w,
        "height": img_h,
        "original_width": orig_w,
        "original_height": orig_h,
        "bytes": os.path.getsize(dest),
        "marks": len(legend),
        "legend": legend,
    }


def _probe_backend_fg_app(backend: Any, timeout: float = 0.6) -> str | None:
    """Best-effort fast foreground bundle ID probe without waking a cold or wedged WDA session."""
    if backend is None:
        return None
    getter = getattr(backend, "get_foreground_app", None)
    if callable(getter):
        try:
            val = getter()
            return str(val).strip() or None if val else None
        except Exception:
            return None
    if getattr(backend, "name", "") != "wda":
        return None
    if getattr(backend, "is_wda_wedged", lambda: False)():
        return None
    if not getattr(backend, "_session_id", None):
        return None
    ensure_session = getattr(backend, "_ensure_session", None)
    req_fn = getattr(backend, "_request", None)
    if not callable(ensure_session) or not callable(req_fn):
        return None
    try:
        sid = ensure_session()
        resp = req_fn("GET", f"/session/{sid}/wda/activeAppInfo", timeout=timeout, retries=1)
        val = resp.get("value") if isinstance(resp, dict) else None
        if isinstance(val, dict):
            bid = str(val.get("bundleId") or "").strip()
            return bid or None
    except Exception:
        return None
    return None


def wait_until_stable(
    device: Any,
    backend: Any,
    *,
    roi: str | tuple[float, float, float, float] | None = None,
    max_ms: int = 850,
    mad_threshold: float = 1.5,
    out_path: str | None = None,
    max_width: int = 540,
    quality: int = 60,
) -> dict[str, Any]:
    """Wait until consecutive frames converge below `mad_threshold` (or `max_ms` expires).

    Prefers live daemon `FrameSlot.wait_next()` (`source="stream_slot"`), falling back to
    backend screenshot polling (`source="poll_fallback"`). If `out_path` is provided, writes
    the exact converged final frame with zero redundant capture.
    """
    from .stream import get_stream_manager

    roi_tuple: tuple[float, float, float, float] | None = None
    if isinstance(roi, str) and roi.strip():
        roi_tuple = parse_roi(roi)
    elif isinstance(roi, (tuple, list)) and len(roi) == 4:
        roi_tuple = (float(roi[0]), float(roi[1]), float(roi[2]), float(roi[3]))

    eff_max_ms = max(1, int(max_ms))
    eff_threshold = float(mad_threshold)

    screen_size: tuple[int, int] | None = None
    if backend is not None:
        try:
            sw, sh = backend.get_screen_size()
            if sw > 0 and sh > 0:
                screen_size = (int(sw), int(sh))
        except Exception:
            screen_size = None

    slot = get_stream_manager().get_slot(device.udid)
    t0 = time.perf_counter()
    deadline = t0 + (eff_max_ms / 1000.0)

    source = "poll_fallback"
    first_slot_frame = None
    if slot is not None:
        if slot.stream_alive:
            first_slot_frame = slot.get_latest(max_age_ms=None)
        else:
            first_slot_frame = slot.get_latest(max_age_ms=1500.0)
        if first_slot_frame is None:
            wait_s = min(0.25, max(0.01, deadline - time.perf_counter()))
            first_slot_frame = slot.wait_next(slot.seq, wait_s)
        if first_slot_frame is not None:
            source = "stream_slot"
            if screen_size is None and first_slot_frame.screen_size:
                screen_size = first_slot_frame.screen_size

    def _compute_fp(img: Image.Image) -> bytes:
        target_img = crop_roi(img, roi_tuple, screen_size=screen_size) if roi_tuple is not None else img
        return frame_fingerprint(target_img)

    prev_fp: bytes | None = None
    last_mad: float | None = None
    stable = False
    frames_checked = 0
    last_img: Image.Image | None = None
    last_jpeg: bytes | None = None
    last_frame_id: str | None = None

    if source == "stream_slot" and slot is not None and first_slot_frame is not None:
        cur_frame = first_slot_frame
        while cur_frame is not None:
            img = cur_frame.to_image()
            fp = _compute_fp(img)
            frames_checked += 1
            last_img = img
            last_jpeg = cur_frame.jpeg_bytes
            last_frame_id = cur_frame.frame_id

            if prev_fp is not None:
                last_mad = compute_mad(prev_fp, fp)
                if last_mad < eff_threshold:
                    stable = True
                    break
            prev_fp = fp

            remaining = deadline - time.perf_counter()
            if remaining <= 0.0:
                break
            next_frame = slot.wait_next(cur_frame.seq, min(remaining, 0.20))
            if next_frame is None:
                if slot.stream_alive:
                    # Live stream emitted no new frame for 200ms -> screen is static
                    stable = True
                    last_mad = 0.0
                elif backend is not None and (deadline - time.perf_counter()) > 0.0:
                    # Disconnected/stalled stream before deadline -> fall back to screenshot polling
                    source = "poll_fallback"
                break
            cur_frame = next_frame

    if not stable and source == "poll_fallback" and backend is not None:
        while True:
            with tempfile.NamedTemporaryFile(prefix="iap-stab-", suffix=".png", delete=False) as tf:
                tmp_png = tf.name
            try:
                backend.screenshot(tmp_png)
                with Image.open(tmp_png) as opened:
                    img = opened.convert("RGB")
            finally:
                try:
                    os.unlink(tmp_png)
                except OSError:
                    pass

            fp = _compute_fp(img)
            frames_checked += 1
            last_img = img
            last_jpeg = None
            last_frame_id = None

            if prev_fp is not None:
                last_mad = compute_mad(prev_fp, fp)
                if last_mad < eff_threshold:
                    stable = True
                    break
            prev_fp = fp

            remaining = deadline - time.perf_counter()
            if remaining <= 0.0:
                break
            time.sleep(min(0.05, remaining))

    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    saved_info: dict[str, Any] | None = None
    if out_path is not None and last_img is not None:
        if last_jpeg is not None:
            saved_info = compress_jpeg_bytes(last_jpeg, out_path=out_path, max_width=max_width, quality=quality)
        else:
            saved_info = _save_pil_jpeg(last_img, out_path=out_path, max_width=max_width, quality=quality)
        from .daemon import current_session

        fg_app = _probe_backend_fg_app(backend)
        save_ref_meta(
            saved_info["path"],
            screen_size=screen_size,
            fg_app=fg_app,
            frame_id=last_frame_id,
            udid=device.udid,
            output_size=(saved_info["width"], saved_info["height"]),
            native_pixel_size=(saved_info["original_width"], saved_info["original_height"]),
            session=current_session(),
        )

    res: dict[str, Any] = {
        "ok": stable,
        "stable": stable,
        "timed_out": not stable,
        "frames_checked": frames_checked,
        "final_mad": round(last_mad, 3) if last_mad is not None else None,
        "mad_threshold": eff_threshold,
        "max_ms": eff_max_ms,
        "elapsed_ms": round(elapsed_ms, 1),
        "source": source,
    }
    if roi_tuple is not None:
        res["roi"] = list(roi_tuple)
    if last_frame_id is not None:
        res["frame_id"] = last_frame_id
    if saved_info is not None:
        res["path"] = saved_info["path"]
        res["width"] = saved_info["width"]
        res["height"] = saved_info["height"]
        res["bytes"] = saved_info["bytes"]
    return res
