"""High-level semantic UI actions, conditional waits, observe, apps, and syslog helpers."""

from __future__ import annotations

import os
import tempfile
import time
from typing import Any

from .backends import BackendError, get_backend
from .bridge import BridgeClient, BridgeError
from .device import (
    DeviceInfo,
    find_executable,
    list_apps,
    physical_install,
    pymobiledevice3_cmd,
    run_cmd,
    sim_install,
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


def _element_from_cache(udid: str, index: int) -> tuple[UIElement, float | None]:
    cached = load_element_cache(udid)
    if not cached:
        raise BackendError("No cached UI tree for this device. Run `iap tree` or `iap observe` first.")
    age_sec = cached.get("age_sec")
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
            return el, age_sec if isinstance(age_sec, (int, float)) else None
    raise BackendError(f"Element index [{index}] not found in cached UI tree. Re-run `iap tree`.")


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
) -> dict[str, Any]:
    be = get_backend(device, preference=backend_pref, wda_url=wda_url)
    snap = be.get_tree(
        interactive_only=interactive_only,
        include_offscreen=include_offscreen,
        include_containers=include_containers,
        top_window=top_window,
        max_elements=max_elements,
    )
    save_element_cache(snap)
    data = snap.to_dict()
    data["text"] = format_tree_text(snap)
    data["tier"] = be.tier
    if be.fallback_reason:
        data["fallback_reason"] = be.fallback_reason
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
    with tempfile.NamedTemporaryFile(prefix="iap-raw-", suffix=".png", delete=False) as tf:
        raw_png = tf.name
    try:
        be.screenshot(raw_png)
        if som:
            elements: list[UIElement] = []
            sw, sh = be.get_screen_size()
            try:
                snap = be.get_tree(interactive_only=True)
                save_element_cache(snap)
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

        save_element_cache(snap)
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
    wait_timeout: float = 0.0,
    timeout_scale: float = 1.0,
) -> dict[str, Any]:
    be = get_backend(device, preference=backend_pref, wda_url=wda_url)

    if xy is not None:
        x, y = _parse_xy(xy)
        res = be.tap(x, y)
        res["target"] = {"xy": [x, y]}
        return res

    if index is not None:
        el, age_sec = _element_from_cache(device.udid, index)
        if not el.bounds:
            raise BackendError(f"Cached element [{index}] has no screen coordinates.")
        cx, cy = el.bounds.center
        res = be.tap(cx, cy)
        res["target"] = el.to_dict()
        res["from_cache_index"] = index
        if age_sec is not None:
            res["cache_age_sec"] = age_sec
            if age_sec > _cache_stale_sec():
                res["cache_stale"] = True
                res["warning"] = (
                    f"Element cache is {age_sec:.0f}s old; if the screen changed, re-run `iap tree` before using --index."
                )
        return res

    if not label and not identifier:
        raise ValueError("Specify one of --index, --label/--text, --id, or --xy.")

    deadline = time.perf_counter() + max(0.0, wait_timeout) * max(0.1, timeout_scale)
    while True:
        # Full scan (`max_elements=0`) so bottom TabBars/Sheets are never truncated,
        # and DO NOT overwrite the user's `--index` cache from explicit `tree`/`observe`.
        snap = be.get_tree(interactive_only=False, top_window=top_window, max_elements=0)
        matches = _match_elements(
            snap.elements,
            label=label,
            identifier=identifier,
            exact=exact,
            clickable_only=clickable_only,
        )
        if matches:
            picked_idx = min(max(0, instance), len(matches) - 1)
            chosen = matches[picked_idx]
            if not chosen.bounds:
                raise BackendError(
                    f"Matched element '{chosen.display_label()}' has no tap coordinates (backend={be.name})."
                )
            cx, cy = chosen.bounds.center
            res = be.tap(cx, cy)
            res["target"] = chosen.to_dict()
            res["match_count"] = len(matches)
            res["picked_instance"] = picked_idx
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
        matches = _match_elements(snap.elements, label=label, identifier=identifier)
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
                cx, cy = chosen.bounds.center
                res["click"] = be.tap(cx, cy)
            return res

        fp = tuple(f"{e.role}:{e.label}:{e.identifier}" for e in snap.elements[:40])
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
            w, h = be.get_screen_size()
            x1, y1, x2, y2 = _direction_coords(direction, w, h)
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
) -> dict[str, Any]:
    be = get_backend(device, preference=backend_pref, wda_url=wda_url)
    return be.open_app(target)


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
    last: str = "30s",
    lines: int = 80,
) -> dict[str, Any]:
    """Read recent unified logs from a Simulator or physical iPhone."""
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
        return {"ok": True, "udid": device.udid, "predicate": eff_predicate, "count": len(tail), "lines": tail}

    pmd3 = pymobiledevice3_cmd()
    if not pmd3:
        raise BackendError("`pymobiledevice3` is required to read physical device syslog.")
    proc = run_cmd([*pmd3, "syslog", "collect", "--udid", device.udid], timeout=15.0)
    raw_lines = (proc.stdout or proc.stderr).splitlines()
    if process:
        raw_lines = [ln for ln in raw_lines if process.lower() in ln.lower()]
    tail = raw_lines[-lines:] if lines > 0 else raw_lines
    return {
        "ok": proc.returncode == 0,
        "udid": device.udid,
        "count": len(tail),
        "lines": tail,
    }
