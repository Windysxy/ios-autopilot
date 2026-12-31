"""High-level semantic UI actions, conditional waits, observe, apps, and syslog helpers."""

from __future__ import annotations

import io
import os
import select
import subprocess
import tempfile
import time
from typing import Any

from PIL import Image

from .backends import BackendError, get_backend
from .bridge import BridgeClient, BridgeError
from .device import (
    DeviceError,
    DeviceInfo,
    crash_latest,
    crash_list,
    find_executable,
    get_app_info,
    list_apps,
    physical_install,
    physical_terminate,
    pymobiledevice3_cmd,
    resolve_bundle_executable,
    run_cmd,
    sim_install,
    sim_terminate,
)
from .device_lock import device_write_lock
from .models import Bounds, UIElement
from .stream import get_stream_manager
from .ui_tree import format_tree_text, load_element_cache, save_element_cache
from .vision import (
    annotate_som,
    compress_jpeg_bytes,
    compress_screenshot,
    load_ref_meta,
    save_ref_meta,
    wait_until_stable,
)
from .visual_ops import compute_mad, crop_click_roi, frame_fingerprint


def _cache_stale_sec() -> float:
    raw = os.environ.get("IAP_CACHE_STALE_SEC", "").strip()
    try:
        return float(raw) if raw else 30.0
    except ValueError:
        return 30.0


def _match_elements(
    elements: list[UIElement],
    label: str | None = None,
    identifier: str | None = None,
    exact: bool = False,
    clickable_only: bool = False,
) -> list[UIElement]:
    matches: list[UIElement] = []
    q_label = (label or "").strip().lower()
    q_id = (identifier or "").strip().lower()

    for el in elements:
        if clickable_only and not el.interactive:
            continue
        if q_id:
            cand_id = (el.identifier or "").lower()
            if (exact and cand_id != q_id) or (not exact and q_id not in cand_id):
                continue
        if q_label:
            haystack = " ".join(p for p in (el.label, el.value, el.identifier) if p).lower()
            if exact:
                if el.label.lower() != q_label and el.value.lower() != q_label:
                    continue
            elif q_label not in haystack:
                continue
        matches.append(el)

    # Prefer frontmost window (modal/sheet), then explicitly visible, then interactive controls
    matches.sort(key=lambda el: (-el.window_index, 0 if el.visible else 1, 0 if el.interactive else 1))
    return matches


def _element_from_cache(udid: str, index: int) -> tuple[UIElement, float | None, str]:
    cached = load_element_cache(udid)
    if not cached:
        raise BackendError("No cached UI tree for this device. Run `iap tree` or `iap observe` first.")
    age_sec = cached.get("age_sec")
    mode = str(cached.get("mode") or "unknown")
    for item in cached.get("elements") or []:
        if int(item.get("index", -1)) == index:
            b = item.get("bounds")
            bounds = Bounds(**b) if isinstance(b, dict) else None
            el = UIElement(
                index=int(item["index"]),
                role=str(item.get("role", "Other")),
                label=str(item.get("label", "")),
                identifier=str(item.get("identifier", "")),
                value=str(item.get("value", "")),
                bounds=bounds,
                enabled=bool(item.get("enabled", True)),
                interactive=bool(item.get("interactive", False)),
                traits=str(item.get("traits", "")),
                window_index=int(item.get("window_index", 0)),
                visible=bool(item.get("visible", True)),
            )
            return el, (age_sec if isinstance(age_sec, (int, float)) else None), mode
    raise BackendError(f"Element index [{index}] not found in cached UI tree (mode={mode}). Re-run `iap tree`.")


def _parse_xy(xy: str) -> tuple[int, int]:
    parts = [p.strip() for p in xy.replace("x", ",").split(",") if p.strip()]
    if len(parts) != 2:
        raise ValueError(f"Invalid coordinates '{xy}'. Expected 'X,Y' (e.g. 200,420).")
    return int(round(float(parts[0]))), int(round(float(parts[1])))


def action_tree(
    device: DeviceInfo,
    backend_pref: str = "auto",
    wda_url: str | None = None,
    interactive_only: bool = False,
    include_offscreen: bool = False,
    include_containers: bool = False,
    top_window: bool = False,
    max_elements: int = 120,
    auto_recover: bool = False,
) -> dict[str, Any]:
    be = get_backend(device, preference=backend_pref, wda_url=wda_url)
    auto_recovered = False
    try:
        snap = be.get_tree(
            interactive_only=interactive_only,
            include_offscreen=include_offscreen,
            include_containers=include_containers,
            top_window=top_window,
            max_elements=max_elements,
        )
    except BackendError as exc:
        is_physical = getattr(device, "is_physical", device.kind == "physical")
        is_wedged = getattr(exc, "code", None) == "wda_wedged" or "timed out" in str(exc).lower()
        if auto_recover and is_physical and is_wedged:
            from urllib.parse import urlparse

            from .backends.base import invalidate_backend
            from .wda_manager import wda_restart

            raw_url = wda_url or os.environ.get("IAP_WDA_URL") or ""
            port = 8100
            if raw_url:
                try:
                    parsed_port = urlparse(raw_url).port
                    if parsed_port:
                        port = int(parsed_port)
                except ValueError:
                    port = 8100
            wda_restart(device, port=port)
            invalidate_backend(device.udid)
            be = get_backend(device, preference=backend_pref, wda_url=wda_url)
            snap = be.get_tree(
                interactive_only=interactive_only,
                include_offscreen=include_offscreen,
                include_containers=include_containers,
                top_window=top_window,
                max_elements=max_elements,
            )
            auto_recovered = True
        else:
            raise
    mode = "interactive" if interactive_only else ("top_window" if top_window else "full")
    save_element_cache(snap, mode=mode)
    data = snap.to_dict()
    data["text"] = format_tree_text(snap)
    data["tier"] = be.tier
    if be.fallback_reason:
        data["fallback_reason"] = be.fallback_reason
    if auto_recovered:
        data["auto_recovered"] = True
    return data


def _probe_fg_app(be: Any, timeout: float = 1.5, *, require_warm_session: bool = False) -> str | None:
    """Best-effort fast foreground bundle ID probe; degrades gracefully to None when unavailable."""
    if be is None:
        return None
    getter = getattr(be, "get_foreground_app", None)
    if callable(getter):
        try:
            val = getter()
            return str(val).strip() or None if val else None
        except Exception:
            return None
    if getattr(be, "name", "") != "wda":
        return None
    if getattr(be, "is_wda_wedged", lambda: False)():
        return None
    if require_warm_session and not getattr(be, "_session_id", None):
        return None
    ensure_session = getattr(be, "_ensure_session", None)
    req_fn = getattr(be, "_request", None)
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


def _capture_fresh_guard_frame(
    device: DeviceInfo,
    be: Any,
) -> tuple[Image.Image, bytes | None, str, str | None]:
    """Capture a fresh verification frame from FrameSlot (preferred) or backend screenshot fallback."""
    slot = get_stream_manager().get_slot(device.udid)
    if slot is not None:
        frame = slot.get_latest(max_age_ms=1500.0)
        if frame is not None:
            return frame.to_image(), frame.jpeg_bytes, "stream_slot", frame.frame_id

    with tempfile.NamedTemporaryFile(prefix="iap-guard-", suffix=".png", delete=False) as tf:
        tmp_png = tf.name
    try:
        be.screenshot(tmp_png)
        with Image.open(tmp_png) as opened:
            img = opened.convert("RGB")
        return img, None, "screenshot_fallback", None
    finally:
        try:
            os.unlink(tmp_png)
        except OSError:
            pass


def _save_guard_change_image(
    img: Image.Image,
    jpeg_bytes: bytes | None,
    out_path: str,
    *,
    max_width: int = 540,
    quality: int = 60,
    screen_size: tuple[int, int] | None = None,
    fg_app: str | None = None,
    frame_id: str | None = None,
    udid: str | None = None,
) -> str:
    if jpeg_bytes is not None:
        info = compress_jpeg_bytes(jpeg_bytes, out_path=out_path, max_width=max_width, quality=quality)
    else:
        from .vision import _save_pil_jpeg

        info = _save_pil_jpeg(img, out_path=out_path, max_width=max_width, quality=quality)
    save_ref_meta(info["path"], screen_size=screen_size, fg_app=fg_app, frame_id=frame_id, udid=udid)
    return info["path"]


def _verify_click_guard(
    device: DeviceInfo,
    be: Any,
    tap_x: int,
    tap_y: int,
    *,
    guard_ref: str | None = None,
    roi_radius: float = 0.08,
    guard_threshold: float = 8.0,
    on_change_out: str | None = None,
    guard_app: str | None = None,
    max_width: int = 540,
    quality: int = 60,
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """Run TOCTOU pre-click verification (foreground bundle ID + local tap-centered ROI MAD).

    Returns `(blocked_result, guard_summary)`. When `blocked_result` is not None, the caller
    MUST abort the tap and emit `blocked_result`.
    """
    t0 = time.perf_counter()
    ref_img: Image.Image | None = None
    ref_screen_size: tuple[int, int] | None = None
    ref_fg_app: str | None = None

    if guard_ref is not None:
        slot_frame = get_stream_manager().get_frame_by_id(guard_ref)
        if slot_frame is not None:
            ref_img = slot_frame.to_image()
            ref_screen_size = slot_frame.screen_size
        elif os.path.isfile(guard_ref):
            with Image.open(guard_ref) as opened:
                ref_img = opened.convert("RGB")
            meta = load_ref_meta(guard_ref) or {}
            ms = meta.get("screen_size")
            if isinstance(ms, (list, tuple)) and len(ms) == 2:
                try:
                    sw, sh = int(ms[0]), int(ms[1])
                    if sw > 0 and sh > 0:
                        ref_screen_size = (sw, sh)
                except (TypeError, ValueError):
                    pass
            if meta.get("fg_app"):
                ref_fg_app = str(meta["fg_app"])
        else:
            raise ValueError(
                f"Guard reference '{guard_ref}' not found as an active stream frame_id or existing file path."
            )

    screen_size = ref_screen_size
    if screen_size is None:
        try:
            sw, sh = be.get_screen_size()
            if sw > 0 and sh > 0:
                screen_size = (int(sw), int(sh))
        except Exception:
            screen_size = None

    # 1. Fast foreground bundle ID consistency check
    expected_app = (guard_app or "").strip() or ref_fg_app
    cur_app: str | None = None
    if expected_app:
        cur_app = _probe_fg_app(be, timeout=1.5)
        if cur_app and cur_app != expected_app:
            saved_path: str | None = None
            fresh_frame_id: str | None = None
            guard_source = "fg_app_probe"
            if on_change_out:
                try:
                    fresh_img, fresh_jpeg, guard_source, fresh_frame_id = _capture_fresh_guard_frame(device, be)
                    saved_path = _save_guard_change_image(
                        fresh_img,
                        fresh_jpeg,
                        on_change_out,
                        max_width=max_width,
                        quality=quality,
                        screen_size=screen_size,
                        fg_app=cur_app,
                        frame_id=fresh_frame_id,
                        udid=device.udid,
                    )
                except Exception:
                    saved_path = None
            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
            blocked: dict[str, Any] = {
                "ok": False,
                "blocked": True,
                "error_code": "guard_fg_app_changed",
                "error": f"Foreground app changed from '{expected_app}' to '{cur_app}'; click aborted.",
                "expected_app": expected_app,
                "current_app": cur_app,
                "guard_source": guard_source,
                "guard_elapsed_ms": elapsed_ms,
                "on_change_path": saved_path,
                "frame_id": fresh_frame_id,
                "x": tap_x,
                "y": tap_y,
                "backend": be.name,
            }
            return blocked, {}

    if ref_img is None:
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
        summary: dict[str, Any] = {
            "passed": True,
            "guard_source": "fg_app_probe",
            "guard_elapsed_ms": elapsed_ms,
        }
        if expected_app:
            summary["expected_app"] = expected_app
            summary["current_app"] = cur_app
        return None, summary

    # 2. Local tap-centered ROI MAD verification (immune to background video motion outside tap ROI)
    fresh_img, fresh_jpeg, guard_source, fresh_frame_id = _capture_fresh_guard_frame(device, be)
    ref_crop, _ref_box = crop_click_roi(ref_img, tap_x, tap_y, screen_size, roi_radius=roi_radius)
    cur_crop, cur_box = crop_click_roi(fresh_img, tap_x, tap_y, screen_size, roi_radius=roi_radius)

    roi_mad = compute_mad(frame_fingerprint(ref_crop), frame_fingerprint(cur_crop))
    full_mad = compute_mad(frame_fingerprint(ref_img), frame_fingerprint(fresh_img))
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)

    if roi_mad > float(guard_threshold):
        saved_path = None
        if on_change_out:
            saved_path = _save_guard_change_image(
                fresh_img,
                fresh_jpeg,
                on_change_out,
                max_width=max_width,
                quality=quality,
                screen_size=screen_size,
                fg_app=cur_app,
                frame_id=fresh_frame_id,
                udid=device.udid,
            )
        blocked = {
            "ok": False,
            "blocked": True,
            "error_code": "guard_roi_changed",
            "error": (
                f"Click ROI changed before tap (roi_mad={roi_mad:.2f} > threshold={float(guard_threshold):.2f}); "
                "click aborted."
            ),
            "roi_mad": round(roi_mad, 3),
            "full_mad": round(full_mad, 3),
            "guard_threshold": float(guard_threshold),
            "roi_box": list(cur_box),
            "guard_source": guard_source,
            "guard_elapsed_ms": elapsed_ms,
            "on_change_path": saved_path,
            "frame_id": fresh_frame_id,
            "x": tap_x,
            "y": tap_y,
            "backend": be.name,
        }
        return blocked, {}

    summary = {
        "passed": True,
        "roi_mad": round(roi_mad, 3),
        "full_mad": round(full_mad, 3),
        "guard_threshold": float(guard_threshold),
        "roi_box": list(cur_box),
        "guard_source": guard_source,
        "guard_elapsed_ms": elapsed_ms,
        "frame_id": fresh_frame_id,
    }
    if expected_app:
        summary["expected_app"] = expected_app
        summary["current_app"] = cur_app
    return None, summary


def action_snap(
    device: DeviceInfo,
    backend_pref: str = "auto",
    wda_url: str | None = None,
    som: bool = False,
    out_path: str | None = None,
    max_width: int = 1080,
    quality: int = 72,
) -> dict[str, Any]:
    t0 = time.perf_counter()
    slot = get_stream_manager().get_slot(device.udid)
    slot_frame = slot.get_latest(max_age_ms=1500.0) if slot is not None else None

    be: Any = None
    if slot_frame is not None and not som:
        try:
            be = get_backend(device, preference=backend_pref, wda_url=wda_url)
        except (BackendError, DeviceError):
            be = None

        result = compress_jpeg_bytes(
            slot_frame.jpeg_bytes,
            out_path=out_path,
            max_width=max_width,
            quality=quality,
        )
        result["som"] = False
        result["ok"] = True
        result["udid"] = device.udid
        result["backend"] = be.name if be is not None else "stream_slot"
        result["tier"] = be.tier if be is not None else "stream"
        result["capture_backend"] = "stream_slot"
        result["via"] = "stream_slot"
        result["screenshot_via"] = "stream_slot"
        result["frame_id"] = slot_frame.frame_id
        result["elapsed_ms"] = round((time.perf_counter() - t0) * 1000, 1)

        screen_size = slot_frame.screen_size
        if screen_size is None and be is not None:
            try:
                screen_size = be.get_screen_size()
            except Exception:
                screen_size = None
        fg_app = _probe_fg_app(be, timeout=0.6, require_warm_session=True)
        save_ref_meta(
            result["path"],
            screen_size=screen_size,
            fg_app=fg_app,
            frame_id=slot_frame.frame_id,
            udid=device.udid,
        )
        return result

    be = get_backend(device, preference=backend_pref, wda_url=wda_url)
    som_warning: str | None = None
    used_stream_slot = False
    frame_id: str | None = None
    raw_suffix = ".jpg" if slot_frame is not None else ".png"
    with tempfile.NamedTemporaryFile(prefix="iap-raw-", suffix=raw_suffix, delete=False) as tf:
        raw_path = tf.name
    try:
        if slot_frame is not None:
            with open(raw_path, "wb") as f:
                f.write(slot_frame.jpeg_bytes)
            used_stream_slot = True
            frame_id = slot_frame.frame_id
        else:
            be.screenshot(raw_path)

        screen_size: tuple[int, int] | None = slot_frame.screen_size if slot_frame is not None else None
        if som:
            if getattr(be, "is_wda_wedged", lambda: False)():
                result = compress_screenshot(raw_path, out_path=out_path, max_width=max_width, quality=quality)
                result["som"] = False
                som_warning = "WDA cooldown active; skipped SoM overlay"
            else:
                elements: list[UIElement] = []
                sw, sh = be.get_screen_size()
                screen_size = (sw, sh)
                try:
                    snap = be.get_tree(interactive_only=True)
                    save_element_cache(snap, mode="som")
                    elements = snap.elements
                    if snap.screen_width > 0 and snap.screen_height > 0:
                        sw, sh = snap.screen_width, snap.screen_height
                        screen_size = (sw, sh)
                except BackendError:
                    pass
                result = annotate_som(
                    raw_path,
                    elements=elements,
                    screen_width=sw,
                    screen_height=sh,
                    out_path=out_path,
                    max_width=max_width,
                    quality=quality,
                )
                result["som"] = True
        else:
            result = compress_screenshot(raw_path, out_path=out_path, max_width=max_width, quality=quality)
            result["som"] = False
    finally:
        try:
            os.unlink(raw_path)
        except OSError:
            pass

    if screen_size is None:
        try:
            screen_size = be.get_screen_size()
        except Exception:
            screen_size = None
    fg_app = _probe_fg_app(be, timeout=0.6, require_warm_session=True)
    save_ref_meta(
        result["path"],
        screen_size=screen_size,
        fg_app=fg_app,
        frame_id=frame_id,
        udid=device.udid,
    )

    result["ok"] = True
    result["udid"] = device.udid
    result["backend"] = be.name
    result["tier"] = be.tier
    result["elapsed_ms"] = round((time.perf_counter() - t0) * 1000, 1)
    if used_stream_slot:
        result["capture_backend"] = "stream_slot"
        result["via"] = "stream_slot"
        result["screenshot_via"] = "stream_slot"
        if frame_id:
            result["frame_id"] = frame_id
    if som_warning:
        result["warning"] = som_warning
    shot_via = getattr(be, "last_screenshot_via", None)
    if not used_stream_slot and shot_via and shot_via != "wda":
        result["screenshot_via"] = shot_via
    shot_reason = getattr(be, "last_screenshot_reason", None)
    if shot_reason:
        result["screenshot_reason"] = shot_reason
    if be.fallback_reason:
        result["fallback_reason"] = be.fallback_reason
    return result


def action_observe(
    device: DeviceInfo,
    backend_pref: str = "auto",
    wda_url: str | None = None,
    interactive_only: bool = False,
    include_containers: bool = False,
    top_window: bool = False,
    max_elements: int = 120,
    force_snap: bool = False,
    max_width: int = 1080,
    quality: int = 72,
) -> dict[str, Any]:
    """Capture UI tree and auto-fallback on non-standard UIKit lists or blind spots."""
    be = get_backend(device, preference=backend_pref, wda_url=wda_url)
    tree_data: dict[str, Any] | None = None
    need_snap = force_snap
    auto_fallback_note: str | None = None

    try:
        snap = be.get_tree(
            interactive_only=interactive_only,
            include_containers=include_containers,
            top_window=top_window,
            max_elements=max_elements,
        )
        # If `-i` returned 0 interactive roles but visible StaticText nodes exist (common in custom UIKit cells),
        # automatically fall back to the full compact text tree instead of taking an unnecessary screenshot.
        if interactive_only and len(snap.elements) == 0 and snap.visible_static_text_count > 0:
            fallback_snap = be.get_tree(
                interactive_only=False,
                include_containers=include_containers,
                top_window=top_window,
                max_elements=max_elements,
            )
            auto_fallback_note = (
                f"no_interactive_roles: 0 interactive roles found with -i ({snap.visible_static_text_count} "
                "visible StaticText nodes present); automatically fell back to full visible text tree."
            )
            snap = fallback_snap

        eff_mode = "full" if auto_fallback_note else ("interactive" if interactive_only else ("top_window" if top_window else "full"))
        save_element_cache(snap, mode=eff_mode)
        tree_data = snap.to_dict()
        tree_data["text"] = format_tree_text(snap)
        if any(
            any(tag in w for tag in ("opaque_ui", "coredevice_tree", "coredevice_readonly", "empty_tree"))
            for w in snap.warnings
        ):
            need_snap = True
    except BackendError as exc:
        tree_data = {
            "udid": device.udid,
            "backend": be.name,
            "elements": [],
            "warnings": [str(exc)],
            "text": f"# Tree unavailable ({be.name}): {exc}",
        }
        need_snap = True

    result: dict[str, Any] = {
        "ok": True,
        "udid": device.udid,
        "backend": be.name,
        "tier": be.tier,
        "tree": tree_data,
    }
    if be.fallback_reason:
        result["fallback_reason"] = be.fallback_reason
    if auto_fallback_note:
        result["auto_fallback_note"] = auto_fallback_note

    if need_snap:
        result["screenshot"] = action_snap(
            device,
            backend_pref=backend_pref,
            wda_url=wda_url,
            som=bool(tree_data.get("elements")),
            max_width=max_width,
            quality=quality,
        )
    return result


def _is_in_visible_viewport(el: UIElement, screen_w: int, screen_h: int) -> bool:
    """Return True if an element is visible and its center lies inside the active viewport."""
    if not el.visible:
        return False
    if el.bounds is None:
        return True
    b = el.bounds
    if b.width <= 0 or b.height <= 0:
        return False
    cx, cy = b.center
    if screen_w > 0 and (cx < 0 or cx >= screen_w):
        return False
    if screen_h > 0 and (cy < 0 or cy >= screen_h):
        return False
    return True


def _with_large_list_timeout_hint(exc: BackendError) -> BackendError:
    msg = str(exc)
    low = msg.lower()
    hint = "超大列表或视频流请先筛选或改用 --xy"
    if ("timed out" in low or "get /source" in low) and hint not in msg:
        code = getattr(exc, "code", None)
        return BackendError(f"{msg} ({hint})", code=code) if code is not None else BackendError(f"{msg} ({hint})")
    return exc


def action_click(
    device: DeviceInfo,
    backend_pref: str = "auto",
    wda_url: str | None = None,
    index: int | None = None,
    label: str | None = None,
    identifier: str | None = None,
    xy: str | None = None,
    exact: bool = False,
    instance: int = 0,
    clickable_only: bool = False,
    top_window: bool = False,
    strict_top_window: bool = False,
    wait_timeout: float = 0.0,
    timeout_scale: float = 1.0,
    wait_stable: bool = False,
    roi: str | None = None,
    max_ms: int = 850,
    mad_threshold: float = 1.5,
    out_path: str | None = None,
    guard_ref: str | None = None,
    roi_radius: float = 0.08,
    guard_threshold: float = 8.0,
    on_change_out: str | None = None,
    guard_app: str | None = None,
    max_width: int = 540,
    quality: int = 60,
    lock_timeout: float | None = None,
) -> dict[str, Any]:
    with device_write_lock(device.udid, timeout=lock_timeout):
        t_total = time.perf_counter()
        be = get_backend(device, preference=backend_pref, wda_url=wda_url)

        def _perform_guarded_tap(tap_x: int, tap_y: int) -> dict[str, Any]:
            guard_info: dict[str, Any] | None = None
            if guard_ref is not None or guard_app is not None:
                blocked, guard_info = _verify_click_guard(
                    device,
                    be,
                    tap_x,
                    tap_y,
                    guard_ref=guard_ref,
                    roi_radius=roi_radius,
                    guard_threshold=guard_threshold,
                    on_change_out=on_change_out,
                    guard_app=guard_app,
                    max_width=max_width,
                    quality=quality,
                )
                if blocked is not None:
                    blocked["elapsed_ms"] = round((time.perf_counter() - t_total) * 1000, 1)
                    return blocked

            tap_res = be.tap(tap_x, tap_y)
            tap_res["tap_elapsed_ms"] = tap_res.get("elapsed_ms")
            if guard_info is not None:
                tap_res["guard"] = guard_info
            if wait_stable:
                ws = wait_until_stable(
                    device,
                    be,
                    roi=roi,
                    max_ms=max_ms,
                    mad_threshold=mad_threshold,
                    out_path=out_path,
                    max_width=max_width,
                    quality=quality,
                )
                tap_res["wait_stable"] = ws
                if out_path and ws.get("path"):
                    tap_res["screenshot"] = ws["path"]
            tap_res["elapsed_ms"] = round((time.perf_counter() - t_total) * 1000, 1)
            return tap_res

        if xy is not None:
            x, y = _parse_xy(xy)
            res = _perform_guarded_tap(x, y)
            res["target"] = {"xy": [x, y]}
            return res

        if index is not None:
            el, age_sec, cache_mode = _element_from_cache(device.udid, index)
            if not el.bounds:
                raise BackendError(f"Cached element [{index}] has no screen coordinates.")
            cx, cy = el.bounds.center
            res = _perform_guarded_tap(cx, cy)
            res["target"] = el.to_dict()
            res["from_cache_index"] = index
            res["cache_mode"] = cache_mode
            if age_sec is not None:
                res["cache_age_sec"] = age_sec
                if age_sec > _cache_stale_sec():
                    res["cache_stale"] = True
                    res["warning"] = (
                        f"Element cache ({cache_mode}) is {age_sec:.0f}s old; if the screen changed, re-run `iap tree` before using --index."
                    )
            return res

        if not label and not identifier:
            raise ValueError("Specify one of --index, --label/--text, --id, or --xy.")

        use_top_window = bool(top_window or strict_top_window)

        def _fetch_tree(use_top: bool):
            try:
                return be.get_tree(interactive_only=False, top_window=use_top, max_elements=0)
            except BackendError as exc:
                raise _with_large_list_timeout_hint(exc) from exc

        deadline = time.perf_counter() + max(0.0, wait_timeout) * max(0.1, timeout_scale)
        tree_elapsed_ms = 0.0
        while True:
            # Full scan (`max_elements=0`) so bottom TabBars/Sheets are never truncated,
            # and DO NOT overwrite the user's `--index` cache from explicit `tree`/`observe`.
            t_tree = time.perf_counter()
            snap = _fetch_tree(use_top_window)
            tree_elapsed_ms += (time.perf_counter() - t_tree) * 1000.0
            matches = _match_elements(
                snap.elements,
                label=label,
                identifier=identifier,
                exact=exact,
                clickable_only=clickable_only,
            )
            used_top_window_fallback = False
            if not matches and use_top_window and not strict_top_window and snap.window_count > 1:
                t_fb = time.perf_counter()
                fb_snap = _fetch_tree(False)
                tree_elapsed_ms += (time.perf_counter() - t_fb) * 1000.0
                matches = _match_elements(
                    fb_snap.elements,
                    label=label,
                    identifier=identifier,
                    exact=exact,
                    clickable_only=clickable_only,
                )
                if matches:
                    used_top_window_fallback = True

            if matches:
                picked_idx = min(max(0, instance), len(matches) - 1)
                chosen = matches[picked_idx]
                if not chosen.bounds:
                    raise BackendError(
                        f"Matched element '{chosen.display_label()}' has no tap coordinates (backend={be.name})."
                    )
                cx, cy = chosen.bounds.center
                res = _perform_guarded_tap(cx, cy)
                res["tree_elapsed_ms"] = round(tree_elapsed_ms, 1)
                res["target"] = chosen.to_dict()
                res["match_count"] = len(matches)
                res["picked_instance"] = picked_idx
                if used_top_window_fallback:
                    res["top_window_fallback"] = True
                return res

            if time.perf_counter() >= deadline:
                raise BackendError(
                    f"Element not found (label={label!r}, id={identifier!r}) on {device.name} ({be.name})."
                )
            time.sleep(0.25)


def action_type(
    device: DeviceInfo,
    content: str,
    backend_pref: str = "auto",
    wda_url: str | None = None,
    index: int | None = None,
    label: str | None = None,
    identifier: str | None = None,
    clear: bool = False,
    verify: bool = True,
    lock_timeout: float | None = None,
) -> dict[str, Any]:
    with device_write_lock(device.udid, timeout=lock_timeout):
        if index is not None or label or identifier:
            action_click(
                device,
                backend_pref=backend_pref,
                wda_url=wda_url,
                index=index,
                label=label,
                identifier=identifier,
                lock_timeout=lock_timeout,
            )
            time.sleep(0.15)
        be = get_backend(device, preference=backend_pref, wda_url=wda_url)
        return be.type_text(content, clear=clear, verify=verify)


def _direction_coords(direction: str, width: int, height: int) -> tuple[int, int, int, int]:
    cx, cy = width // 2, height // 2
    d = direction.strip().lower()
    if d == "up":
        return (cx, int(height * 0.75), cx, int(height * 0.25))
    if d == "down":
        return (cx, int(height * 0.25), cx, int(height * 0.75))
    if d == "left":
        return (int(width * 0.80), cy, int(width * 0.20), cy)
    if d == "right":
        return (int(width * 0.20), cy, int(width * 0.80), cy)
    raise ValueError(f"Unknown swipe direction '{direction}'. Use up, down, left, or right.")


def action_swipe(
    device: DeviceInfo,
    backend_pref: str = "auto",
    wda_url: str | None = None,
    direction: str | None = None,
    from_xy: str | None = None,
    to_xy: str | None = None,
    duration_ms: int = 350,
    wait_stable: bool = False,
    roi: str | None = None,
    max_ms: int = 850,
    mad_threshold: float = 1.5,
    out_path: str | None = None,
    max_width: int = 540,
    quality: int = 60,
    lock_timeout: float | None = None,
) -> dict[str, Any]:
    with device_write_lock(device.udid, timeout=lock_timeout):
        t0 = time.perf_counter()
        be = get_backend(device, preference=backend_pref, wda_url=wda_url)
        if from_xy and to_xy:
            x1, y1 = _parse_xy(from_xy)
            x2, y2 = _parse_xy(to_xy)
        elif direction:
            w, h = be.get_screen_size()
            x1, y1, x2, y2 = _direction_coords(direction, w, h)
        else:
            raise ValueError("Provide either a direction (up/down/left/right) or --from X,Y --to X,Y.")
        res = be.swipe(x1, y1, x2, y2, duration_s=max(0.05, duration_ms / 1000.0))
        if wait_stable:
            ws = wait_until_stable(
                device,
                be,
                roi=roi,
                max_ms=max_ms,
                mad_threshold=mad_threshold,
                out_path=out_path,
                max_width=max_width,
                quality=quality,
            )
            res["wait_stable"] = ws
            if out_path and ws.get("path"):
                res["screenshot"] = ws["path"]
            res["elapsed_ms"] = round((time.perf_counter() - t0) * 1000, 1)
        return res


def action_scroll_to(
    device: DeviceInfo,
    backend_pref: str = "auto",
    wda_url: str | None = None,
    label: str | None = None,
    identifier: str | None = None,
    direction: str = "up",
    max_swipes: int = 8,
    click_found: bool = False,
    lock_timeout: float | None = None,
) -> dict[str, Any]:
    if not label and not identifier:
        raise ValueError("Specify --label/--text or --id for scroll-to.")

    with device_write_lock(device.udid, timeout=lock_timeout):
        be = get_backend(device, preference=backend_pref, wda_url=wda_url)
        prev_fp: tuple[str, ...] | None = None

        for step in range(max_swipes + 1):
            # Full scan (`max_elements=0`) without clobbering user's `--index` cache
            snap = be.get_tree(interactive_only=False, max_elements=0)
            screen_w = snap.screen_width
            screen_h = snap.screen_height
            if screen_w <= 0 or screen_h <= 0:
                screen_w, screen_h = be.get_screen_size()

            # Filter out preloaded/cached off-screen cells whose center lies outside the visible viewport
            visible_elements = [el for el in snap.elements if _is_in_visible_viewport(el, screen_w, screen_h)]
            matches = _match_elements(visible_elements, label=label, identifier=identifier)
            if matches:
                chosen = matches[0]
                res: dict[str, Any] = {
                    "ok": True,
                    "found": True,
                    "swipes": step,
                    "element": chosen.to_dict(),
                    "backend": be.name,
                }
                if click_found and chosen.bounds:
                    old_cx, old_cy = chosen.bounds.center
                    cx, cy = old_cx, old_cy
                    safe_margin = min(90, screen_h // 4) if screen_h > 0 else 0
                    if screen_h > 0 and (cy < safe_margin or cy > screen_h - safe_margin):
                        swipe_x = max(1, screen_w // 2) if screen_w > 0 else cx
                        delta = min(int(screen_h * 0.28), max(120, abs(cy - (screen_h // 2))))
                        if cy < safe_margin:
                            # Too close to status bar / notch: pull content down toward center
                            start_y = int(screen_h * 0.35)
                            end_y = min(int(screen_h * 0.80), start_y + delta)
                        else:
                            # Too close to bottom safe area / tab bar: push content up toward center
                            start_y = int(screen_h * 0.65)
                            end_y = max(int(screen_h * 0.20), start_y - delta)
                        be.swipe(swipe_x, start_y, swipe_x, end_y, duration_s=0.30)
                        time.sleep(0.25)
                        nudge_snap = be.get_tree(interactive_only=False, max_elements=0)
                        nw = nudge_snap.screen_width or screen_w
                        nh = nudge_snap.screen_height or screen_h
                        nudge_visible = [el for el in nudge_snap.elements if _is_in_visible_viewport(el, nw, nh)]
                        nudge_matches = _match_elements(nudge_visible, label=label, identifier=identifier)
                        if nudge_matches and nudge_matches[0].bounds:
                            chosen = nudge_matches[0]
                            res["element"] = chosen.to_dict()
                            cx, cy = chosen.bounds.center
                        res["safe_area_nudge"] = True
                        res["nudged_from"] = [old_cx, old_cy]
                        res["nudged_to"] = [cx, cy]
                    res["click"] = be.tap(cx, cy)
                return res

            fp = tuple(
                f"{e.role}:{e.label}:{e.identifier}:{e.bounds.y if e.bounds else ''}"
                for e in visible_elements[:40]
            )
            if prev_fp is not None and fp == prev_fp:
                return {
                    "ok": False,
                    "found": False,
                    "swipes": step,
                    "reason": "reached_end_of_scroll",
                    "backend": be.name,
                }
            prev_fp = fp

            if step < max_swipes:
                x1, y1, x2, y2 = _direction_coords(direction, screen_w, screen_h)
                be.swipe(x1, y1, x2, y2, duration_s=0.35)
                time.sleep(0.25)

        return {
            "ok": False,
            "found": False,
            "swipes": max_swipes,
            "reason": "max_swipes_exceeded",
            "backend": be.name,
        }


def action_wait(
    device: DeviceInfo,
    backend_pref: str = "auto",
    wda_url: str | None = None,
    label: str | None = None,
    identifier: str | None = None,
    gone: bool = False,
    timeout: float = 10.0,
    interval: float = 0.25,
    timeout_scale: float = 1.0,
    wait_stable: bool = False,
    roi: str | None = None,
    max_ms: int = 850,
    mad_threshold: float = 1.5,
    out_path: str | None = None,
    max_width: int = 540,
    quality: int = 60,
) -> dict[str, Any]:
    has_semantic = bool(label or identifier)
    if not has_semantic and not wait_stable:
        raise ValueError("Specify --label/--text, --id, or --wait-stable for wait.")

    be = get_backend(device, preference=backend_pref, wda_url=wda_url)
    if wait_stable and not has_semantic:
        ws = wait_until_stable(
            device,
            be,
            roi=roi,
            max_ms=max_ms,
            mad_threshold=mad_threshold,
            out_path=out_path,
            max_width=max_width,
            quality=quality,
        )
        ws["udid"] = device.udid
        ws["backend"] = be.name
        return ws

    effective_timeout = max(0.2, timeout * max(0.1, timeout_scale))
    t0 = time.perf_counter()
    deadline = t0 + effective_timeout
    polls = 0

    while True:
        polls += 1
        # Full scan (`max_elements=0`) without clobbering user's `--index` cache
        snap = be.get_tree(interactive_only=False, max_elements=0)
        matches = _match_elements(snap.elements, label=label, identifier=identifier)
        satisfied = (len(matches) == 0) if gone else (len(matches) > 0)
        if satisfied:
            res: dict[str, Any] = {
                "ok": True,
                "matched": not gone,
                "gone": gone,
                "polls": polls,
                "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
                "element": matches[0].to_dict() if matches else None,
                "backend": be.name,
            }
            if wait_stable:
                ws = wait_until_stable(
                    device,
                    be,
                    roi=roi,
                    max_ms=max_ms,
                    mad_threshold=mad_threshold,
                    out_path=out_path,
                    max_width=max_width,
                    quality=quality,
                )
                res["wait_stable"] = ws
                res["stable"] = bool(ws.get("stable"))
                res["timed_out"] = bool(ws.get("timed_out"))
                res["ok"] = bool(ws.get("stable"))
                if out_path and ws.get("path"):
                    res["screenshot"] = ws["path"]
                res["elapsed_ms"] = round((time.perf_counter() - t0) * 1000, 1)
            return res
        if time.perf_counter() >= deadline:
            raise BackendError(
                f"Timed out after {effective_timeout:.1f}s waiting for "
                f"(label={label!r}, id={identifier!r}, gone={gone})."
            )
        time.sleep(max(0.05, interval))


def action_key(
    device: DeviceInfo,
    key: str,
    backend_pref: str = "auto",
    wda_url: str | None = None,
    lock_timeout: float | None = None,
) -> dict[str, Any]:
    with device_write_lock(device.udid, timeout=lock_timeout):
        be = get_backend(device, preference=backend_pref, wda_url=wda_url)
        return be.press_key(key)


def action_open(
    device: DeviceInfo,
    target: str,
    backend_pref: str = "auto",
    wda_url: str | None = None,
    cold: bool = False,
    restart: bool = False,
    env_vars: dict[str, str] | None = None,
    launch_args: list[str] | None = None,
    lock_timeout: float | None = None,
) -> dict[str, Any]:
    norm_args = [str(a) for a in launch_args] if launch_args else None
    if env_vars and "://" in target:
        raise ValueError("--env cannot be used with a URL/deep link; pass a bundle ID instead.")
    if norm_args and "://" in target:
        raise DeviceError("Launch arguments (--arg / --args-json) cannot be used with URL targets.")
    with device_write_lock(device.udid, timeout=lock_timeout):
        be = get_backend(device, preference=backend_pref, wda_url=wda_url)
        if restart or env_vars or norm_args:
            effective_restart = bool(restart or cold)
            if norm_args is not None:
                res = be.open_app(target, env=env_vars, restart=effective_restart, args=norm_args)
            else:
                res = be.open_app(target, env=env_vars, restart=effective_restart)
            if cold and "://" not in target:
                res["cold_launch"] = True
            if effective_restart and "://" not in target:
                res["restarted"] = True
            if norm_args:
                res["args"] = norm_args
            return res
        if cold and "://" not in target:
            try:
                be.terminate_app(target)
            except Exception:
                if device.kind == "simulator":
                    sim_terminate(device.udid, target)
                else:
                    try:
                        physical_terminate(device.udid, target)
                    except Exception:
                        pass
            time.sleep(0.3)
        res = be.open_app(target)
        if cold and "://" not in target:
            res["cold_launch"] = True
        return res


def action_app_info(
    device: DeviceInfo,
    bundle_id: str,
    keys: list[str] | None = None,
    app_type: str = "User",
) -> dict[str, Any]:
    return get_app_info(device, bundle_id=bundle_id, keys=keys, app_type=app_type)


def action_terminate(
    device: DeviceInfo,
    bundle_id: str,
    backend_pref: str = "auto",
    wda_url: str | None = None,
    lock_timeout: float | None = None,
) -> dict[str, Any]:
    with device_write_lock(device.udid, timeout=lock_timeout):
        if device.kind == "simulator":
            res = sim_terminate(device.udid, bundle_id)
            res["backend"] = "simulator"
            return res
        try:
            be = get_backend(device, preference=backend_pref, wda_url=wda_url)
            return be.terminate_app(bundle_id)
        except Exception:
            return physical_terminate(device.udid, bundle_id)


def action_crash_list(
    device: DeviceInfo,
    limit: int = 20,
    process: str | None = None,
) -> dict[str, Any]:
    if device.kind != "physical":
        raise BackendError("`iap crash` inspects physical device crash reports via pymobiledevice3.")
    entries = crash_list(device.udid, limit=limit, process=process)
    return {
        "ok": True,
        "udid": device.udid,
        "count": len(entries),
        "crashes": entries,
    }


def action_crash_latest(
    device: DeviceInfo,
    process: str | None = None,
    max_lines: int = 45,
) -> dict[str, Any]:
    if device.kind != "physical":
        raise BackendError("`iap crash` inspects physical device crash reports via pymobiledevice3.")
    return crash_latest(device.udid, process=process, max_lines=max_lines)


def action_install(device: DeviceInfo, app_path: str) -> dict[str, Any]:
    if device.kind == "simulator":
        return sim_install(device.udid, app_path)
    return physical_install(device.udid, app_path)


def action_apps(
    device: DeviceInfo,
    filter_text: str | None = None,
    user_only: bool = False,
) -> dict[str, Any]:
    apps = list_apps(device, filter_text=filter_text, user_only=user_only)
    return {
        "ok": True,
        "udid": device.udid,
        "device": device.name,
        "kind": device.kind,
        "count": len(apps),
        "apps": apps,
    }


def action_state(
    device: DeviceInfo,
    backend_pref: str = "auto",
    wda_url: str | None = None,
    bridge_port: int | None = None,
) -> dict[str, Any]:
    be = get_backend(device, preference=backend_pref, wda_url=wda_url)
    info = be.get_state()
    bridge = BridgeClient(port=bridge_port)
    try:
        st = bridge.state()
        info["bridge"] = {"reachable": True, "port": bridge.port, "state": st.get("data")}
    except BridgeError:
        info["bridge"] = {"reachable": False, "port": bridge.port}
    info["ok"] = True
    return info


def action_syslog(
    device: DeviceInfo,
    predicate: str | None = None,
    process: str | None = None,
    bundle_id: str | None = None,
    last: str = "30s",
    lines: int = 80,
    duration: float = 3.0,
) -> dict[str, Any]:
    """Read recent unified logs from a Simulator or live-stream bounded logs from a physical iPhone."""
    if process and bundle_id:
        raise DeviceError("Cannot specify both --process and --bundle-id; use one or the other.")
    resolved_bundle_id: str | None = None
    if bundle_id is not None:
        resolved_bundle_id = bundle_id.strip()
        process = resolve_bundle_executable(device, resolved_bundle_id)

    eff_predicate = predicate
    if process:
        safe_proc = process.replace('"', '\\"')
        proc_pred = f'process == "{safe_proc}"'
        eff_predicate = f"({proc_pred}) AND ({predicate})" if predicate else proc_pred

    if device.kind == "simulator":
        xcrun = find_executable("xcrun")
        if not xcrun:
            raise BackendError("`xcrun` not found; cannot read simulator logs.")
        cmd = [xcrun, "simctl", "spawn", device.udid, "log", "show", "--last", last, "--style", "compact"]
        if eff_predicate:
            cmd.extend(["--predicate", eff_predicate])
        proc = run_cmd(cmd, timeout=25.0)
        if proc.returncode != 0:
            raise BackendError(f"Simulator log query failed: {(proc.stderr or proc.stdout).strip()}")
        raw_lines = proc.stdout.splitlines()
        tail = raw_lines[-lines:] if lines > 0 else raw_lines
        res: dict[str, Any] = {
            "ok": True,
            "udid": device.udid,
            "predicate": eff_predicate,
            "count": len(tail),
            "lines": tail,
        }
        if resolved_bundle_id:
            res["bundle_id"] = resolved_bundle_id
            res["resolved_process"] = process
        return res

    pmd3 = pymobiledevice3_cmd()
    if not pmd3:
        raise BackendError("`pymobiledevice3` is required to read physical device syslog.")

    cmd = [*pmd3, "syslog", "live", "--no-color", "--udid", device.udid]
    if process:
        cmd.extend(["--process-name", process])
    if predicate:
        cmd.extend(["--match", predicate])

    captured: list[str] = []
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        bufsize=1,
    )
    deadline = time.monotonic() + max(0.5, duration)
    try:
        assert proc.stdout is not None
        while time.monotonic() < deadline:
            remaining = max(0.05, deadline - time.monotonic())
            ready, _, _ = select.select([proc.stdout], [], [], min(0.25, remaining))
            if ready:
                ln = proc.stdout.readline()
                if not ln:
                    break
                captured.append(ln.rstrip("\r\n"))
                if lines > 0 and len(captured) >= lines:
                    break
            elif proc.poll() is not None:
                break
    finally:
        try:
            proc.terminate()
            proc.wait(timeout=2.0)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass

    tail = captured[-lines:] if lines > 0 else captured
    res = {
        "ok": True,
        "udid": device.udid,
        "streamed_sec": round(duration, 1),
        "process": process,
        "count": len(tail),
        "lines": tail,
    }
    if resolved_bundle_id:
        res["bundle_id"] = resolved_bundle_id
        res["resolved_process"] = process
    return res
