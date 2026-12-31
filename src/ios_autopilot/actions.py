"""High-level semantic UI actions, conditional waits, observe, apps, and syslog helpers."""

from __future__ import annotations

import os
import select
import subprocess
import tempfile
import time
from typing import Any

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
from .models import Bounds, UIElement
from .ui_tree import format_tree_text, load_element_cache, save_element_cache
from .vision import annotate_som, compress_screenshot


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


def action_snap(
    device: DeviceInfo,
    backend_pref: str = "auto",
    wda_url: str | None = None,
    som: bool = False,
    out_path: str | None = None,
    max_width: int = 1080,
    quality: int = 72,
) -> dict[str, Any]:
    be = get_backend(device, preference=backend_pref, wda_url=wda_url)
    t0 = time.perf_counter()
    som_warning: str | None = None
    with tempfile.NamedTemporaryFile(prefix="iap-raw-", suffix=".png", delete=False) as tf:
        raw_png = tf.name
    try:
        be.screenshot(raw_png)
        if som:
            if getattr(be, "is_wda_wedged", lambda: False)():
                result = compress_screenshot(raw_png, out_path=out_path, max_width=max_width, quality=quality)
                result["som"] = False
                som_warning = "WDA cooldown active; skipped SoM overlay"
            else:
                elements: list[UIElement] = []
                sw, sh = be.get_screen_size()
                try:
                    snap = be.get_tree(interactive_only=True)
                    save_element_cache(snap, mode="som")
                    elements = snap.elements
                    if snap.screen_width > 0 and snap.screen_height > 0:
                        sw, sh = snap.screen_width, snap.screen_height
                except BackendError:
                    pass
                result = annotate_som(
                    raw_png,
                    elements=elements,
                    screen_width=sw,
                    screen_height=sh,
                    out_path=out_path,
                    max_width=max_width,
                    quality=quality,
                )
                result["som"] = True
        else:
            result = compress_screenshot(raw_png, out_path=out_path, max_width=max_width, quality=quality)
            result["som"] = False
    finally:
        try:
            os.unlink(raw_png)
        except OSError:
            pass

    result["ok"] = True
    result["udid"] = device.udid
    result["backend"] = be.name
    result["tier"] = be.tier
    result["elapsed_ms"] = round((time.perf_counter() - t0) * 1000, 1)
    if som_warning:
        result["warning"] = som_warning
    shot_via = getattr(be, "last_screenshot_via", None)
    if shot_via and shot_via != "wda":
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
) -> dict[str, Any]:
    t_total = time.perf_counter()
    be = get_backend(device, preference=backend_pref, wda_url=wda_url)

    if xy is not None:
        x, y = _parse_xy(xy)
        res = be.tap(x, y)
        res["tap_elapsed_ms"] = res.get("elapsed_ms")
        res["elapsed_ms"] = round((time.perf_counter() - t_total) * 1000, 1)
        res["target"] = {"xy": [x, y]}
        return res

    if index is not None:
        el, age_sec, cache_mode = _element_from_cache(device.udid, index)
        if not el.bounds:
            raise BackendError(f"Cached element [{index}] has no screen coordinates.")
        cx, cy = el.bounds.center
        res = be.tap(cx, cy)
        res["tap_elapsed_ms"] = res.get("elapsed_ms")
        res["elapsed_ms"] = round((time.perf_counter() - t_total) * 1000, 1)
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
            res = be.tap(cx, cy)
            res["tap_elapsed_ms"] = res.get("elapsed_ms")
            res["tree_elapsed_ms"] = round(tree_elapsed_ms, 1)
            res["elapsed_ms"] = round((time.perf_counter() - t_total) * 1000, 1)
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
) -> dict[str, Any]:
    if index is not None or label or identifier:
        action_click(
            device,
            backend_pref=backend_pref,
            wda_url=wda_url,
            index=index,
            label=label,
            identifier=identifier,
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
) -> dict[str, Any]:
    be = get_backend(device, preference=backend_pref, wda_url=wda_url)
    if from_xy and to_xy:
        x1, y1 = _parse_xy(from_xy)
        x2, y2 = _parse_xy(to_xy)
    elif direction:
        w, h = be.get_screen_size()
        x1, y1, x2, y2 = _direction_coords(direction, w, h)
    else:
        raise ValueError("Provide either a direction (up/down/left/right) or --from X,Y --to X,Y.")
    return be.swipe(x1, y1, x2, y2, duration_s=max(0.05, duration_ms / 1000.0))


def action_scroll_to(
    device: DeviceInfo,
    backend_pref: str = "auto",
    wda_url: str | None = None,
    label: str | None = None,
    identifier: str | None = None,
    direction: str = "up",
    max_swipes: int = 8,
    click_found: bool = False,
) -> dict[str, Any]:
    if not label and not identifier:
        raise ValueError("Specify --label/--text or --id for scroll-to.")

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
) -> dict[str, Any]:
    if not label and not identifier:
        raise ValueError("Specify --label/--text or --id for wait.")

    be = get_backend(device, preference=backend_pref, wda_url=wda_url)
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
            return {
                "ok": True,
                "matched": not gone,
                "gone": gone,
                "polls": polls,
                "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
                "element": matches[0].to_dict() if matches else None,
                "backend": be.name,
            }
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
) -> dict[str, Any]:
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
) -> dict[str, Any]:
    norm_args = [str(a) for a in launch_args] if launch_args else None
    if env_vars and "://" in target:
        raise ValueError("--env cannot be used with a URL/deep link; pass a bundle ID instead.")
    if norm_args and "://" in target:
        raise DeviceError("Launch arguments (--arg / --args-json) cannot be used with URL targets.")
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
) -> dict[str, Any]:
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
