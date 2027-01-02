"""High-level semantic UI actions, conditional waits, observe, apps, and syslog helpers."""

from __future__ import annotations

import collections
import hashlib
import io
import json
import os
import select
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from PIL import Image

from .annotator import annotate_recording_mp4
from .backends import BackendError, get_backend
from .bridge import BridgeClient, BridgeError
from .daemon import current_session, is_in_batch_exec, is_in_daemon_exec, schedule_post_exec_hook
from .device import (
    DeviceError,
    DeviceInfo,
    _parse_ips_timestamp_epoch,
    crash_latest,
    crash_list,
    find_executable,
    get_app_info,
    get_app_pid,
    list_apps,
    list_crash_ids,
    new_crashes_since,
    physical_install,
    physical_terminate,
    pymobiledevice3_cmd,
    resolve_bundle_executable,
    run_cmd,
    sim_crash_latest,
    sim_crash_list,
    sim_fault_logs,
    sim_install,
    sim_terminate,
)
from .device_lock import device_write_lock
from .models import Bounds, EvidenceReceipt, TreeSnapshot, UIElement
from .policy import (
    DaemonPolicy,
    extract_element_texts,
    find_covering_elements,
    get_active_policy,
)
from .stream import FrameData, get_record_manager, get_stream_manager
from .ui_tree import format_tree_text, load_element_cache, save_element_cache
from .vision import (
    annotate_som,
    compress_jpeg_bytes,
    compress_screenshot,
    load_latest_ref_meta,
    load_ref_meta,
    load_ref_meta_by_frame,
    save_ref_meta,
    slot_frame_meets_resolution,
    wait_until_stable,
)
from .visual_ops import compute_mad, crop_click_roi, frame_fingerprint


def _cache_stale_sec() -> float:
    raw = os.environ.get("IAP_CACHE_STALE_SEC", "").strip()
    try:
        return float(raw) if raw else 30.0
    except ValueError:
        return 30.0


# ---------------------------------------------------------------------------
# Dual-Layer Optimistic Concurrency Control (`--state <state_id>`)
# ---------------------------------------------------------------------------

_STATE_RING_MAX = 16
_STATE_RING_LOCK = threading.Lock()
_STATE_SEQ = 0
_MODAL_ROLES = frozenset({"Alert", "Sheet", "Dialog"})


@dataclass
class _StateEntry:
    """Pinned observation state for dual-layer OCC (`--state`)."""

    state_id: str
    udid: str
    session: str
    created_at: float
    fg_bundle_id: str | None
    window_count: int
    screen_size: tuple[int, int]
    elements: list[UIElement]
    stream_frame_id: str | None
    frame_data: FrameData | None
    baseline_crash_ids: list[str] | None = None
    init_pid: int | None = None


_STATE_RING: dict[tuple[str, str], collections.OrderedDict[str, _StateEntry]] = {}


def get_state_entry(udid: str, state_id: str, session: str | None = None) -> _StateEntry | None:
    """Look up a pinned `_StateEntry` from the in-memory state ring."""
    eff_session = current_session() if session is None else (session or "").strip()
    with _STATE_RING_LOCK:
        ring = _STATE_RING.get((udid, eff_session))
        if not ring:
            return None
        return ring.get(state_id)


def clear_state_ring() -> None:
    """Clear the in-memory OCC state ring (intended for tests)."""
    global _STATE_SEQ
    with _STATE_RING_LOCK:
        _STATE_RING.clear()
        _STATE_SEQ = 0


def _compute_state_id(snap: TreeSnapshot, seq: int) -> str:
    parts = [
        snap.udid,
        str(seq),
        f"{snap.screen_width}x{snap.screen_height}",
        str(snap.fg_bundle_id or ""),
        str(snap.window_count),
    ]
    for el in snap.elements[:80]:
        b = el.bounds
        b_str = f"{b.x},{b.y},{b.width},{b.height}" if b else ""
        parts.append(f"{el.role}|{el.identifier}|{el.label}|{b_str}")
    digest = hashlib.sha1("\n".join(parts).encode("utf-8", errors="replace")).hexdigest()
    return f"st_{digest[:8]}"


def _register_state_snapshot(device: DeviceInfo, snap: TreeSnapshot, mode: str) -> str:
    """Assign a compact `state_id`, pin live `FrameData`, store in `_STATE_RING`, and save disk cache."""
    global _STATE_SEQ
    eff_session = current_session()
    slot = get_stream_manager().get_slot(device.udid)
    ref_frame: FrameData | None = None
    if slot is not None and slot.stream_alive:
        ref_frame = slot.get_latest(max_age_ms=None)

    snap.stream_frame_id = ref_frame.frame_id if ref_frame is not None else None
    sw, sh = int(snap.screen_width or 0), int(snap.screen_height or 0)
    if (sw <= 0 or sh <= 0) and ref_frame is not None and ref_frame.screen_size:
        sw, sh = int(ref_frame.screen_size[0]), int(ref_frame.screen_size[1])

    baseline_crash_ids: list[str] | None = None
    if device.kind == "simulator":
        try:
            baseline_crash_ids = list_crash_ids(device)
        except Exception:
            baseline_crash_ids = None

    with _STATE_RING_LOCK:
        _STATE_SEQ += 1
        state_id = _compute_state_id(snap, _STATE_SEQ)
        snap.state_id = state_id
        entry = _StateEntry(
            state_id=state_id,
            udid=device.udid,
            session=eff_session,
            created_at=time.time(),
            fg_bundle_id=snap.fg_bundle_id,
            window_count=max(1, int(snap.window_count or 1)),
            screen_size=(sw, sh),
            elements=list(snap.elements),
            stream_frame_id=snap.stream_frame_id,
            frame_data=ref_frame,
            baseline_crash_ids=baseline_crash_ids,
            init_pid=None,
        )
        key = (device.udid, eff_session)
        ring = _STATE_RING.get(key)
        if ring is None:
            ring = collections.OrderedDict()
            _STATE_RING[key] = ring
        ring[state_id] = entry
        ring.move_to_end(state_id)
        while len(ring) > _STATE_RING_MAX:
            ring.popitem(last=False)

    save_element_cache(snap, mode=mode)
    return state_id


def _element_from_dict(item: dict[str, Any]) -> UIElement:
    b = item.get("bounds")
    bounds = Bounds(**b) if isinstance(b, dict) else None
    return UIElement(
        index=int(item.get("index", 0)),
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


def _lookup_tier0_state(
    udid: str,
    state: str,
    *,
    backend_name: str,
    session: str | None = None,
) -> tuple[_StateEntry | None, dict[str, Any] | None]:
    """Tier-0 (~0.1ms) OCC check: require `state` to match the LATEST observation for `(udid, session)`."""
    t0 = time.perf_counter()
    eff_session = current_session() if session is None else (session or "").strip()
    state_norm = (state or "").strip()

    with _STATE_RING_LOCK:
        ring = _STATE_RING.get((udid, eff_session))
        if ring:
            latest_id = next(reversed(ring))
            if state_norm == latest_id:
                return ring[state_norm], None
            was_known = state_norm in ring
            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            detail = (
                f"State token '{state_norm}' was superseded by newer observation '{latest_id}'."
                if was_known
                else f"State token '{state_norm}' does not match latest observation '{latest_id}'."
            )
            return None, {
                "ok": False,
                "blocked": True,
                "error_code": "stale_state_ref",
                "error": detail,
                "expected_state": state_norm,
                "latest_state": latest_id,
                "state_tier": "tier_0",
                "state_elapsed_ms": elapsed_ms,
                "backend": backend_name,
                "hint": "Re-run `iap tree` or `iap observe` to obtain a fresh state token.",
            }

    # Fallback to disk cache (e.g. `--no-daemon` cross-process invocation)
    cached = load_element_cache(udid, session=eff_session)
    latest_disk = str(cached.get("state_id") or "") if isinstance(cached, dict) else None
    if not cached or not state_norm or latest_disk != state_norm:
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        return None, {
            "ok": False,
            "blocked": True,
            "error_code": "stale_state_ref",
            "error": (
                f"State token '{state_norm}' is stale or unknown "
                f"(latest cached state: {latest_disk!r})."
            ),
            "expected_state": state_norm,
            "latest_state": latest_disk,
            "state_tier": "tier_0",
            "state_elapsed_ms": elapsed_ms,
            "backend": backend_name,
            "hint": "Re-run `iap tree` or `iap observe` to obtain a fresh state token.",
        }

    screen_pair = _valid_size_pair(cached.get("screen_size"))
    if screen_pair is None and isinstance(cached.get("screen"), dict):
        scr = cached["screen"]
        screen_pair = _valid_size_pair((scr.get("width"), scr.get("height")))
    raw_fid = cached.get("stream_frame_id")
    fid = str(raw_fid) if raw_fid else None
    slot = get_stream_manager().get_slot(udid)
    frame_data = slot.get_by_id(fid) if (slot is not None and fid) else None
    elements = [_element_from_dict(it) for it in (cached.get("elements") or []) if isinstance(it, dict)]
    entry = _StateEntry(
        state_id=state_norm,
        udid=udid,
        session=eff_session,
        created_at=float(cached.get("cached_at") or time.time()),
        fg_bundle_id=(str(cached["fg_bundle_id"]) if cached.get("fg_bundle_id") else None),
        window_count=max(1, int(cached.get("window_count") or 1)),
        screen_size=screen_pair or (0, 0),
        elements=elements,
        stream_frame_id=fid,
        frame_data=frame_data,
    )
    return entry, None


def _is_aspect_flipped(sz_a: tuple[int, int] | None, sz_b: tuple[int, int] | None) -> bool:
    if not sz_a or not sz_b:
        return False
    aw, ah = int(sz_a[0]), int(sz_a[1])
    bw, bh = int(sz_b[0]), int(sz_b[1])
    if aw <= 0 or ah <= 0 or bw <= 0 or bh <= 0:
        return False
    if aw == ah or bw == bh:
        return False
    return (aw > ah) != (bw > bh)


def _record_action_event(udid: str, event: dict[str, Any]) -> None:
    """Best-effort append of a structured action event onto any active recording session."""
    try:
        ev = dict(event)
        ev.setdefault("monotonic_ts", time.monotonic())
        get_record_manager().record_action_event(udid, ev, session=current_session())
    except Exception:
        pass


def _resolve_event_screen_size(
    device: DeviceInfo,
    be: Any,
    known: tuple[int, int] | None = None,
) -> list[int] | None:
    if known and known[0] > 0 and known[1] > 0:
        return [int(known[0]), int(known[1])]
    slot = get_stream_manager().get_slot(device.udid)
    if slot is not None:
        latest = slot.get_latest(max_age_ms=None)
        if latest is not None and latest.screen_size and latest.screen_size[0] > 0 and latest.screen_size[1] > 0:
            return [int(latest.screen_size[0]), int(latest.screen_size[1])]
    # Only query backend for screen size when a recording is actually active
    mgr = get_record_manager()
    sess = current_session()
    has_rec = (device.udid, sess) in mgr._tee_sessions or (bool(sess) and (device.udid, "") in mgr._tee_sessions)
    if has_rec:
        sw, sh = _safe_screen_size(be)
        if sw > 0 and sh > 0:
            return [sw, sh]
    return None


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


def _parse_xy_numbers(xy: str) -> tuple[int | float, int | float]:
    parts = [p.strip() for p in xy.replace("x", ",").split(",") if p.strip()]
    if len(parts) != 2:
        raise ValueError(f"Invalid coordinates '{xy}'. Expected 'X,Y' (e.g. 200,420).")
    vals: list[int | float] = []
    for raw in parts:
        fv = float(raw)
        iv = int(fv)
        vals.append(iv if fv == float(iv) else fv)
    return vals[0], vals[1]


def _parse_xy(xy: str) -> tuple[int, int]:
    x, y = _parse_xy_numbers(xy)
    return int(round(x)), int(round(y))


def _valid_size_pair(val: Any) -> tuple[int, int] | None:
    if isinstance(val, (list, tuple)) and len(val) == 2:
        try:
            w, h = int(val[0]), int(val[1])
            if w > 0 and h > 0:
                return (w, h)
        except (TypeError, ValueError):
            return None
    return None


def _safe_screen_size(be: Any) -> tuple[int, int]:
    try:
        sw, sh = be.get_screen_size()
        if sw > 0 and sh > 0:
            return (int(sw), int(sh))
    except Exception:
        pass
    return (0, 0)


def _load_coord_ref_meta(
    udid: str,
    guard_ref: str | None = None,
    session: str | None = None,
) -> dict[str, Any] | None:
    if guard_ref:
        meta = load_ref_meta(guard_ref)
        if meta is not None:
            return meta
        meta = load_ref_meta_by_frame(guard_ref)
        if meta is not None:
            return meta
        slot_frame = get_stream_manager().get_frame_by_id(guard_ref)
        if slot_frame is not None and slot_frame.width > 0 and slot_frame.height > 0:
            out: dict[str, Any] = {
                "frame_id": slot_frame.frame_id,
                "output_size": [int(slot_frame.width), int(slot_frame.height)],
                "native_pixel_size": [int(slot_frame.width), int(slot_frame.height)],
            }
            if slot_frame.screen_size:
                out["screen_size"] = [int(slot_frame.screen_size[0]), int(slot_frame.screen_size[1])]
            return out
        return None
    eff_session = current_session() if session is None else session
    return load_latest_ref_meta(udid, eff_session)


def resolve_input_coords(
    x: int | float,
    y: int | float,
    *,
    space: str = "points",
    explicit_space: bool = False,
    screen_size: tuple[int, int],
    udid: str,
    guard_ref: str | None = None,
    session: str | None = None,
) -> tuple[tuple[int, int] | None, dict[str, Any]]:
    """Step-0 three-space coordinate conversion (`points`, `capture`, `pixels`) with strict bounds check.

    Returns `((pt_x, pt_y), meta_dict)` on success, or `(None, blocked_dict)` when required
    metadata is absent or the resulting logical point lies outside device bounds `[0, pt_w) x [0, pt_h)`.
    """
    norm_space = (space or "points").strip().lower()
    if norm_space not in ("points", "capture", "pixels"):
        raise ValueError(f"Invalid coordinate space '{space}'. Choose from: points, capture, pixels.")

    pt_w, pt_h = int(screen_size[0]), int(screen_size[1])
    eff_session = current_session() if session is None else session
    warning: str | None = None
    source_size: tuple[int, int] | None = None

    if norm_space == "capture":
        meta = _load_coord_ref_meta(udid, guard_ref=guard_ref, session=eff_session)
        out_sz = _valid_size_pair(meta.get("output_size")) if isinstance(meta, dict) else None
        if out_sz is None:
            return (
                None,
                {
                    "ok": False,
                    "blocked": True,
                    "error_code": "missing_capture_metadata",
                    "error": (
                        f"Cannot convert --space capture coordinate ({x},{y}): "
                        "no saved capture output_size metadata found."
                    ),
                    "hint": "Run `iap snap` or `iap observe` first (or pass --guard-ref <screenshot_path>).",
                },
            )
        out_w, out_h = out_sz
        source_size = out_sz
        pt_x = int(round(float(x) * pt_w / float(out_w)))
        pt_y = int(round(float(y) * pt_h / float(out_h)))
    elif norm_space == "pixels":
        meta = _load_coord_ref_meta(udid, guard_ref=guard_ref, session=eff_session)
        native_sz = _valid_size_pair(meta.get("native_pixel_size")) if isinstance(meta, dict) else None
        if native_sz is None:
            return (
                None,
                {
                    "ok": False,
                    "blocked": True,
                    "error_code": "missing_pixel_metadata",
                    "error": (
                        f"Cannot convert --space pixels coordinate ({x},{y}): "
                        "no saved native_pixel_size metadata found."
                    ),
                    "hint": "Run `iap snap` or `iap observe` first (or pass --guard-ref <screenshot_path>).",
                },
            )
        orig_w, orig_h = native_sz
        source_size = native_sz
        pt_x = int(round(float(x) * pt_w / float(orig_w)))
        pt_y = int(round(float(y) * pt_h / float(orig_h)))
    else:
        pt_x = int(round(float(x)))
        pt_y = int(round(float(y)))
        if guard_ref and not explicit_space:
            meta = _load_coord_ref_meta(udid, guard_ref=guard_ref, session=eff_session)
            out_sz = _valid_size_pair(meta.get("output_size")) if isinstance(meta, dict) else None
            if out_sz is not None and (out_sz[0] != pt_w or out_sz[1] != pt_h):
                warning = (
                    f"--guard-ref image size ({out_sz[0]}x{out_sz[1]} px) differs from device screen "
                    f"({pt_w}x{pt_h} pt); coordinates ({pt_x},{pt_y}) were interpreted as logical points. "
                    "Pass --space capture if coordinates were read from the screenshot, or --space points to silence."
                )

    out_of_bounds = (
        not (0 <= pt_x < pt_w and 0 <= pt_y < pt_h)
        if (pt_w > 0 and pt_h > 0)
        else (pt_x < 0 or pt_y < 0)
    )
    if out_of_bounds:
        return (
            None,
            {
                "ok": False,
                "blocked": True,
                "error_code": "coordinate_out_of_bounds",
                "error": (
                    f"Coordinate ({pt_x},{pt_y}) out of device bounds {pt_w}x{pt_h} pt "
                    f"(input=({x},{y}), space={norm_space})."
                ),
                "hint": "If coordinates were read from a compressed screenshot, pass --space capture.",
            },
        )

    coord_info: dict[str, Any] = {
        "space": norm_space,
        "input": [x, y],
        "resolved_pt": [pt_x, pt_y],
        "screen_size": [pt_w, pt_h],
    }
    if source_size is not None:
        coord_info["source_size"] = [source_size[0], source_size[1]]
    meta_out: dict[str, Any] = {"coord_space": coord_info}
    if warning:
        meta_out["coord_space_warning"] = warning
    return (pt_x, pt_y), meta_out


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
    state_id = _register_state_snapshot(device, snap, mode=mode)
    data = snap.to_dict()
    data["state_id"] = state_id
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


def _probe_backend_fg_app(backend: Any, timeout: float = 1.5) -> str | None:
    """Best-effort foreground bundle ID probe for policy enforcement and verification."""
    if backend is None:
        return None
    val = _probe_fg_app(backend, timeout=timeout)
    if val:
        return val
    attr = getattr(backend, "fg_bundle_id", None)
    if isinstance(attr, str) and attr.strip():
        return attr.strip()
    return None


def _resolve_policy_fg_bundle(
    device: DeviceInfo,
    backend: Any = None,
    session: str | None = None,
) -> str | None:
    """Resolve foreground bundle ID for policy checks (live backend probe -> `_STATE_RING` -> element cache)."""
    live_fg = _probe_backend_fg_app(backend)
    if live_fg:
        return live_fg

    eff_session = current_session() if session is None else (session or "").strip()
    with _STATE_RING_LOCK:
        ring = _STATE_RING.get((device.udid, eff_session))
        if ring:
            latest_entry = ring[next(reversed(ring))]
            if latest_entry.fg_bundle_id:
                return latest_entry.fg_bundle_id

    cached = load_element_cache(device.udid, session=eff_session)
    if isinstance(cached, dict):
        cached_fg = cached.get("fg_bundle_id")
        if isinstance(cached_fg, str) and cached_fg.strip():
            return cached_fg.strip()

    return None


def _get_trusted_elements_for_xy_policy(
    device: DeviceInfo,
    backend: Any,
    pt_x: int,
    pt_y: int,
    screen_size: tuple[int, int] | None,
    session: str | None = None,
) -> list[UIElement]:
    """Return trusted UI elements for `--xy` policy bounding-box reverse lookup.

    Reuses `_STATE_RING` / disk element cache when:
    - Live `FrameSlot` is active and cache age <= 15.0s AND (same `frame_id`,
      `full_mad <= 1.0`, or local 8% ROI around `(pt_x, pt_y)` has `roi_mad <= 2.0`), OR
    - No live stream is active and cache age <= 2.0s.

    Otherwise lazily calls `backend.get_tree(interactive_only=False, max_elements=0)` once.
    """
    eff_session = current_session() if session is None else (session or "").strip()
    now = time.time()
    slot = get_stream_manager().get_slot(device.udid)
    latest_frame = slot.get_latest(max_age_ms=None) if (slot is not None and slot.stream_alive) else None

    cand_elements: list[UIElement] | None = None
    cand_age: float | None = None
    cand_frame_data: FrameData | None = None
    cand_frame_id: str | None = None
    cand_screen_size: tuple[int, int] | None = screen_size

    with _STATE_RING_LOCK:
        ring = _STATE_RING.get((device.udid, eff_session))
        if ring:
            latest_entry = ring[next(reversed(ring))]
            cand_elements = list(latest_entry.elements)
            cand_age = max(0.0, now - float(latest_entry.created_at))
            cand_frame_data = latest_entry.frame_data
            cand_frame_id = latest_entry.stream_frame_id
            if latest_entry.screen_size[0] > 0 and latest_entry.screen_size[1] > 0:
                cand_screen_size = latest_entry.screen_size

    if cand_elements is None:
        cached = load_element_cache(device.udid, session=eff_session)
        if isinstance(cached, dict) and isinstance(cached.get("elements"), list):
            cand_elements = [_element_from_dict(it) for it in cached["elements"] if isinstance(it, dict)]
            if isinstance(cached.get("age_sec"), (int, float)):
                cand_age = max(0.0, float(cached["age_sec"]))
            else:
                cand_age = max(0.0, now - float(cached.get("cached_at") or 0.0))
            raw_fid = cached.get("stream_frame_id")
            cand_frame_id = str(raw_fid) if raw_fid else None
            if slot is not None and cand_frame_id:
                cand_frame_data = slot.get_by_id(cand_frame_id)
            disk_sz = _valid_size_pair(cached.get("screen_size"))
            if disk_sz is None and isinstance(cached.get("screen"), dict):
                scr = cached["screen"]
                disk_sz = _valid_size_pair((scr.get("width"), scr.get("height")))
            if disk_sz is not None:
                cand_screen_size = disk_sz

    if cand_elements is not None and cand_age is not None:
        if latest_frame is not None:
            if cand_age <= 15.0:
                if cand_frame_data is not None:
                    flipped = _is_aspect_flipped(cand_screen_size, latest_frame.screen_size) or _is_aspect_flipped(
                        (cand_frame_data.width, cand_frame_data.height),
                        (latest_frame.width, latest_frame.height),
                    )
                    if not flipped:
                        if latest_frame.frame_id == cand_frame_data.frame_id:
                            return cand_elements
                        full_mad = compute_mad(
                            cand_frame_data.get_fingerprint_48(),
                            latest_frame.get_fingerprint_48(),
                        )
                        if full_mad <= 1.0:
                            return cand_elements
                        eff_scr = (
                            cand_screen_size
                            if (cand_screen_size and cand_screen_size[0] > 0 and cand_screen_size[1] > 0)
                            else (latest_frame.screen_size or screen_size)
                        )
                        ref_crop, _ = crop_click_roi(
                            cand_frame_data.to_image(),
                            pt_x,
                            pt_y,
                            eff_scr,
                            roi_radius=0.08,
                        )
                        cur_crop, _ = crop_click_roi(
                            latest_frame.to_image(),
                            pt_x,
                            pt_y,
                            eff_scr,
                            roi_radius=0.08,
                        )
                        roi_mad = compute_mad(frame_fingerprint(ref_crop), frame_fingerprint(cur_crop))
                        if roi_mad <= 2.0:
                            return cand_elements
                elif cand_frame_id and latest_frame.frame_id == cand_frame_id:
                    return cand_elements
        else:
            if cand_age <= 2.0:
                return cand_elements

    if backend is None:
        return list(cand_elements) if cand_elements is not None else []
    try:
        fresh_snap = backend.get_tree(interactive_only=False, max_elements=0)
        return list(fresh_snap.elements)
    except Exception:
        return list(cand_elements) if cand_elements is not None else []


def _policy_blocked_response(
    device: DeviceInfo | None,
    be: Any,
    blocked: dict[str, Any],
    *,
    action_name: str,
    pt_xy: list[int] | None = None,
    from_pt: list[int] | None = None,
    to_pt: list[int] | None = None,
    event_label: str = "",
    known_screen_size: tuple[int, int] | None = None,
    t_start: float | None = None,
    record_event: bool = True,
) -> dict[str, Any]:
    """Finalize a policy-blocked dict and emit a red blocked action event to `RecordManager`."""
    out = dict(blocked)
    if be is not None and getattr(be, "name", None):
        out.setdefault("backend", be.name)
    if t_start is not None:
        out["elapsed_ms"] = round((time.perf_counter() - t_start) * 1000, 1)
    if pt_xy is not None:
        out.setdefault("x", pt_xy[0])
        out.setdefault("y", pt_xy[1])
    if record_event and device is not None:
        ev: dict[str, Any] = {
            "action": action_name,
            "monotonic_ts": time.monotonic(),
            "screen_size": _resolve_event_screen_size(device, be, known_screen_size) if be is not None else None,
            "blocked": True,
            "error_code": out.get("error_code"),
            "label": event_label or str(out.get("matched_text") or out.get("bundle_id") or ""),
        }
        if pt_xy is not None:
            ev["pt_xy"] = list(pt_xy)
        if from_pt is not None:
            ev["from_pt"] = list(from_pt)
        if to_pt is not None:
            ev["to_pt"] = list(to_pt)
        _record_action_event(device.udid, ev)
    return out


def check_bridge_policy(
    device: DeviceInfo | None,
    action_name: str,
    *,
    method: str = "GET",
    path: str = "",
    backend_pref: str = "auto",
    wda_url: str | None = None,
) -> dict[str, Any] | None:
    """Enforce `DaemonPolicy` on bridge commands (`bridge_route`, `bridge_reset`, `bridge_call`)."""
    pol = get_active_policy()
    if pol is None:
        return None
    t0 = time.perf_counter()
    fg_bundle: str | None = None
    be: Any = None
    if device is not None:
        fg_bundle = _resolve_policy_fg_bundle(device, backend=None)
        if fg_bundle is None:
            try:
                be = get_backend(device, preference=backend_pref, wda_url=wda_url)
                fg_bundle = _probe_backend_fg_app(be)
            except Exception:
                be = None
    blocked = pol.check_app(fg_bundle, action=action_name)
    if blocked is None:
        act_low = (action_name or "").strip().lower()
        norm_method = (method or "GET").strip().upper()
        norm_path = (path or "").strip()
        path_low = norm_path.lower()
        if act_low in ("bridge_call", "bridge-call"):
            is_mutating = (
                norm_method != "GET"
                or "/route" in path_low
                or "/reset" in path_low
            )
            if is_mutating:
                blocked = pol.check_readonly(fg_bundle, action=action_name)
                if blocked is None:
                    probe = pol.check_readonly(fg_bundle, action="bridge_route")
                    if probe is not None:
                        blocked = dict(probe)
                        blocked["action"] = action_name
                        blocked["method"] = norm_method
                        blocked["path"] = norm_path
                        blocked["error"] = (
                            f"Action '{action_name}' ({norm_method} {norm_path}) "
                            f"is blocked in readonly app '{fg_bundle}'."
                        )
        else:
            blocked = pol.check_readonly(fg_bundle, action=action_name)
    if blocked is not None:
        return _policy_blocked_response(
            device,
            be,
            blocked,
            action_name=action_name,
            event_label=action_name,
            t_start=t0,
        )
    return None


def check_terminate_policy(
    device: DeviceInfo | None,
    bundle_id: str,
    *,
    action_name: str = "terminate",
) -> dict[str, Any] | None:
    """Enforce `DaemonPolicy` (`allow_apps` and `readonly_apps`) on app termination."""
    pol = get_active_policy()
    if pol is None:
        return None
    t0 = time.perf_counter()
    target_bid = (bundle_id or "").strip()
    blocked = pol.check_app(target_bid, action=action_name)
    if blocked is None:
        blocked = pol.check_readonly(target_bid, action=action_name)
    if blocked is None:
        probe = pol.check_readonly(target_bid, action="bridge_reset")
        if probe is not None:
            blocked = dict(probe)
            blocked["action"] = action_name
            blocked["error"] = f"Action '{action_name}' is blocked in readonly app '{target_bid}'."
    if blocked is not None:
        return _policy_blocked_response(
            device,
            None,
            blocked,
            action_name=action_name,
            event_label=f"{action_name} {target_bid}".strip(),
            t_start=t0,
        )
    return None


def _capture_fresh_guard_frame(
    device: DeviceInfo,
    be: Any,
) -> tuple[Image.Image, bytes | None, str, str | None]:
    """Capture a fresh verification frame from FrameSlot (preferred) or backend screenshot fallback."""
    slot = get_stream_manager().get_slot(device.udid)
    if slot is not None:
        frame = slot.get_latest(max_age_ms=None if getattr(slot, "stream_alive", False) else 1500.0)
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
    save_ref_meta(
        info["path"],
        screen_size=screen_size,
        fg_app=fg_app,
        frame_id=frame_id,
        udid=udid,
        output_size=(info["width"], info["height"]),
        native_pixel_size=None if jpeg_bytes is not None else (info["original_width"], info["original_height"]),
        session=current_session(),
    )
    return info["path"]


def _verify_state_lock(
    device: DeviceInfo,
    be: Any,
    state: str,
    target_pt: tuple[int, int] | None = None,
    *,
    target_element: UIElement | None = None,
    entry_override: _StateEntry | None = None,
    on_change_out: str | None = None,
    max_width: int = 540,
    quality: int = 60,
) -> tuple[dict[str, Any] | None, dict[str, Any], tuple[int, int] | None]:
    """Dual-layer optimistic concurrency check (`--state <state_id>`).

    - Tier-0 (~0.1ms): verify `state` matches the latest observation for `(udid, session)`.
    - Tier-A (<1ms, 0 `get_tree()` calls): orientation flip, same `frame_id`, full-screen
      48x48 MAD <= 1.0, or local 8% ROI MAD <= 8.0 using the pinned `FrameData`.
    - Tier-B (lazy `get_tree()`): fg app change, new modal window, element match + auto-follow
      within `tol_pt = max(12, round(0.03 * min(pt_w, pt_h)))`, or raw-xy structure overlap.
    """
    t0 = time.perf_counter()
    state_norm = (state or "").strip()

    if entry_override is not None:
        entry = entry_override
    else:
        entry, t0_blocked = _lookup_tier0_state(device.udid, state_norm, backend_name=be.name)
        if t0_blocked is not None:
            if target_pt is not None:
                t0_blocked["x"], t0_blocked["y"] = target_pt[0], target_pt[1]
            return t0_blocked, {}, target_pt
        assert entry is not None

    def _save_change(
        latest_frame: FrameData | None = None,
        screen_sz: tuple[int, int] | None = None,
        fg_app: str | None = None,
    ) -> str | None:
        if not on_change_out:
            return None
        try:
            if latest_frame is not None:
                return _save_guard_change_image(
                    latest_frame.to_image(),
                    latest_frame.jpeg_bytes,
                    on_change_out,
                    max_width=max_width,
                    quality=quality,
                    screen_size=screen_sz or latest_frame.screen_size or entry.screen_size,
                    fg_app=fg_app,
                    frame_id=latest_frame.frame_id,
                    udid=device.udid,
                )
            fresh_img, fresh_jpeg, _src, fresh_fid = _capture_fresh_guard_frame(device, be)
            return _save_guard_change_image(
                fresh_img,
                fresh_jpeg,
                on_change_out,
                max_width=max_width,
                quality=quality,
                screen_size=screen_sz or entry.screen_size,
                fg_app=fg_app,
                frame_id=fresh_fid,
                udid=device.udid,
            )
        except Exception:
            return None

    # Tier-A (<1ms, 0 get_tree() calls) when live stream & pinned reference frame exist
    slot = get_stream_manager().get_slot(device.udid)
    latest_frame: FrameData | None = None
    if slot is not None and slot.stream_alive and entry.frame_data is not None:
        latest_frame = slot.get_latest(max_age_ms=None)
        if latest_frame is not None:
            # Step 1: Orientation aspect flip (portrait <-> landscape)
            if _is_aspect_flipped(entry.screen_size, latest_frame.screen_size) or _is_aspect_flipped(
                (entry.frame_data.width, entry.frame_data.height),
                (latest_frame.width, latest_frame.height),
            ):
                saved_path = _save_change(latest_frame=latest_frame)
                elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                blocked: dict[str, Any] = {
                    "ok": False,
                    "blocked": True,
                    "error_code": "stale_state_ref",
                    "reason": "orientation_changed",
                    "error": (
                        f"Screen orientation flipped since state '{state_norm}' "
                        f"({entry.screen_size} -> {latest_frame.screen_size or (latest_frame.width, latest_frame.height)})."
                    ),
                    "state_id": state_norm,
                    "state_tier": "tier_a_orientation",
                    "state_elapsed_ms": elapsed_ms,
                    "on_change_path": saved_path,
                    "frame_id": latest_frame.frame_id,
                    "backend": be.name,
                    "hint": "Re-run `iap tree` or `iap observe` after rotation.",
                }
                if target_pt is not None:
                    blocked["x"], blocked["y"] = target_pt[0], target_pt[1]
                return blocked, {}, target_pt

            # Step 2: Same frame_id -> 0ms PASS
            if latest_frame.frame_id == entry.frame_data.frame_id:
                elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                return (
                    None,
                    {
                        "passed": True,
                        "tier": "tier_a_same_frame",
                        "state_id": state_norm,
                        "frame_id": latest_frame.frame_id,
                        "state_elapsed_ms": elapsed_ms,
                    },
                    target_pt,
                )

            # Step 3: Full-screen 48x48 grayscale MAD <= 1.0 -> ~0.1ms PASS
            ref_fp = entry.frame_data.get_fingerprint_48()
            latest_fp = latest_frame.get_fingerprint_48()
            full_mad = compute_mad(ref_fp, latest_fp)
            if full_mad <= 1.0:
                elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                return (
                    None,
                    {
                        "passed": True,
                        "tier": "tier_a_full_mad",
                        "mad": round(full_mad, 3),
                        "state_id": state_norm,
                        "frame_id": latest_frame.frame_id,
                        "state_elapsed_ms": elapsed_ms,
                    },
                    target_pt,
                )

            # Step 4: Local 8% ROI around target (pt_x/pt_w, pt_y/pt_h) MAD <= 8.0 -> PASS
            if target_pt is not None:
                eff_screen = (
                    entry.screen_size
                    if (entry.screen_size[0] > 0 and entry.screen_size[1] > 0)
                    else (latest_frame.screen_size or _safe_screen_size(be))
                )
                ref_crop, _ = crop_click_roi(
                    entry.frame_data.to_image(),
                    target_pt[0],
                    target_pt[1],
                    eff_screen,
                    roi_radius=0.08,
                )
                cur_crop, cur_box = crop_click_roi(
                    latest_frame.to_image(),
                    target_pt[0],
                    target_pt[1],
                    eff_screen,
                    roi_radius=0.08,
                )
                roi_mad = compute_mad(frame_fingerprint(ref_crop), frame_fingerprint(cur_crop))
                if roi_mad <= 8.0:
                    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                    return (
                        None,
                        {
                            "passed": True,
                            "tier": "tier_a_roi_mad",
                            "roi_mad": round(roi_mad, 3),
                            "full_mad": round(full_mad, 3),
                            "roi_box": list(cur_box),
                            "state_id": state_norm,
                            "frame_id": latest_frame.frame_id,
                            "state_elapsed_ms": elapsed_ms,
                        },
                        target_pt,
                    )

    # Tier-B: Lazy structural re-check (`--stream` off or Tier-A `roi_mad > 8.0`)
    fresh_snap = be.get_tree(interactive_only=False, max_elements=0)
    fresh_size = (int(fresh_snap.screen_width or 0), int(fresh_snap.screen_height or 0))
    pt_w, pt_h = (
        fresh_size
        if (fresh_size[0] > 0 and fresh_size[1] > 0)
        else (entry.screen_size if (entry.screen_size[0] > 0 and entry.screen_size[1] > 0) else _safe_screen_size(be))
    )

    if _is_aspect_flipped(entry.screen_size, fresh_size):
        saved_path = _save_change(latest_frame=latest_frame, screen_sz=(pt_w, pt_h), fg_app=fresh_snap.fg_bundle_id)
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        blocked = {
            "ok": False,
            "blocked": True,
            "error_code": "stale_state_ref",
            "reason": "orientation_changed",
            "error": f"Screen orientation flipped since state '{state_norm}' ({entry.screen_size} -> {fresh_size}).",
            "state_id": state_norm,
            "state_tier": "tier_b",
            "state_elapsed_ms": elapsed_ms,
            "on_change_path": saved_path,
            "backend": be.name,
        }
        if target_pt is not None:
            blocked["x"], blocked["y"] = target_pt[0], target_pt[1]
        return blocked, {}, target_pt

    # 1. Foreground bundle ID check
    if entry.fg_bundle_id and fresh_snap.fg_bundle_id and entry.fg_bundle_id != fresh_snap.fg_bundle_id:
        saved_path = _save_change(latest_frame=latest_frame, screen_sz=(pt_w, pt_h), fg_app=fresh_snap.fg_bundle_id)
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        blocked = {
            "ok": False,
            "blocked": True,
            "error_code": "guard_fg_app_changed",
            "error": (
                f"Foreground app changed from '{entry.fg_bundle_id}' to '{fresh_snap.fg_bundle_id}' "
                f"since state '{state_norm}'; action aborted."
            ),
            "expected_app": entry.fg_bundle_id,
            "current_app": fresh_snap.fg_bundle_id,
            "state_id": state_norm,
            "state_tier": "tier_b",
            "state_elapsed_ms": elapsed_ms,
            "on_change_path": saved_path,
            "backend": be.name,
        }
        if target_pt is not None:
            blocked["x"], blocked["y"] = target_pt[0], target_pt[1]
        return blocked, {}, target_pt

    # 2. New top modal window covering target point
    new_window_appeared = int(fresh_snap.window_count or 1) > int(entry.window_count or 1)
    covering_modal: UIElement | None = None
    if not new_window_appeared:
        entry_modals = {
            (e.role, e.label, e.identifier)
            for e in entry.elements
            if e.role in _MODAL_ROLES
        }
        for el in fresh_snap.elements:
            if el.role not in _MODAL_ROLES:
                continue
            if (el.role, el.label, el.identifier) in entry_modals:
                continue
            if target_pt is None or el.bounds is None:
                covering_modal = el
                break
            if (
                el.bounds.x <= target_pt[0] <= el.bounds.right
                and el.bounds.y <= target_pt[1] <= el.bounds.bottom
            ):
                covering_modal = el
                break

    if new_window_appeared or covering_modal is not None:
        saved_path = _save_change(latest_frame=latest_frame, screen_sz=(pt_w, pt_h), fg_app=fresh_snap.fg_bundle_id)
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        if new_window_appeared:
            detail = (
                f"New window appeared since state '{state_norm}' "
                f"(windows {entry.window_count} -> {fresh_snap.window_count}); action aborted."
            )
        else:
            assert covering_modal is not None
            detail = (
                f"New modal {covering_modal.role} ('{covering_modal.display_label()}') covers target "
                f"since state '{state_norm}'; action aborted."
            )
        blocked = {
            "ok": False,
            "blocked": True,
            "error_code": "blocked_by_new_window",
            "error": detail,
            "previous_window_count": entry.window_count,
            "current_window_count": fresh_snap.window_count,
            "state_id": state_norm,
            "state_tier": "tier_b",
            "state_elapsed_ms": elapsed_ms,
            "on_change_path": saved_path,
            "backend": be.name,
        }
        if covering_modal is not None:
            blocked["modal"] = covering_modal.to_dict()
        if target_pt is not None:
            blocked["x"], blocked["y"] = target_pt[0], target_pt[1]
        return blocked, {}, target_pt

    # 3. Element target matching & auto-follow within logical-point tolerance
    if target_element is not None:
        orig_cx, orig_cy = (
            target_element.bounds.center
            if target_element.bounds is not None
            else (target_pt if target_pt is not None else (0, 0))
        )
        tol_pt = max(12, round(0.03 * min(pt_w, pt_h))) if (pt_w > 0 and pt_h > 0) else 12
        candidates = [
            el
            for el in fresh_snap.elements
            if el.bounds is not None
            and el.identifier == target_element.identifier
            and el.role == target_element.role
            and el.label == target_element.label
        ]
        if not candidates:
            saved_path = _save_change(latest_frame=latest_frame, screen_sz=(pt_w, pt_h), fg_app=fresh_snap.fg_bundle_id)
            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            blocked = {
                "ok": False,
                "blocked": True,
                "error_code": "stale_state_ref",
                "reason": "target_element_missing",
                "error": (
                    f"Target element {target_element.role} '{target_element.display_label()}' "
                    f"disappeared since state '{state_norm}'; action aborted."
                ),
                "state_id": state_norm,
                "state_tier": "tier_b",
                "tol_pt": tol_pt,
                "state_elapsed_ms": elapsed_ms,
                "on_change_path": saved_path,
                "backend": be.name,
            }
            if target_pt is not None:
                blocked["x"], blocked["y"] = target_pt[0], target_pt[1]
            return blocked, {}, target_pt

        best = min(
            candidates,
            key=lambda el: (
                max(abs(el.bounds.center[0] - orig_cx), abs(el.bounds.center[1] - orig_cy)),  # type: ignore[union-attr]
                (el.bounds.center[0] - orig_cx) ** 2 + (el.bounds.center[1] - orig_cy) ** 2,  # type: ignore[union-attr]
            ),
        )
        assert best.bounds is not None
        new_cx, new_cy = best.bounds.center
        dx, dy = new_cx - orig_cx, new_cy - orig_cy
        if max(abs(dx), abs(dy)) <= tol_pt:
            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            return (
                None,
                {
                    "passed": True,
                    "tier": "tier_b_followed",
                    "state_id": state_norm,
                    "shifted_pt": [dx, dy],
                    "tol_pt": tol_pt,
                    "state_elapsed_ms": elapsed_ms,
                },
                (new_cx, new_cy),
            )

        saved_path = _save_change(latest_frame=latest_frame, screen_sz=(pt_w, pt_h), fg_app=fresh_snap.fg_bundle_id)
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        blocked = {
            "ok": False,
            "blocked": True,
            "error_code": "stale_state_ref",
            "reason": "target_shifted",
            "error": (
                f"Target element {target_element.role} '{target_element.display_label()}' shifted by "
                f"({dx},{dy}) pt (> tol={tol_pt} pt) since state '{state_norm}'; action aborted."
            ),
            "shifted_pt": [dx, dy],
            "tol_pt": tol_pt,
            "state_id": state_norm,
            "state_tier": "tier_b",
            "state_elapsed_ms": elapsed_ms,
            "on_change_path": saved_path,
            "backend": be.name,
        }
        if target_pt is not None:
            blocked["x"], blocked["y"] = target_pt[0], target_pt[1]
        return blocked, {}, target_pt

    # 4. Raw --xy / swipe / targetless Tier-B check: verify page structure wasn't replaced
    entry_sigs = {(e.role, e.label, e.identifier) for e in entry.elements}
    fresh_sigs = {(e.role, e.label, e.identifier) for e in fresh_snap.elements}
    if entry_sigs:
        overlap = len(entry_sigs & fresh_sigs) / float(len(entry_sigs))
        structure_ok = overlap >= 0.5
    else:
        overlap = 1.0 if not fresh_sigs else 0.0
        structure_ok = not fresh_sigs

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    if not structure_ok:
        saved_path = _save_change(latest_frame=latest_frame, screen_sz=(pt_w, pt_h), fg_app=fresh_snap.fg_bundle_id)
        blocked = {
            "ok": False,
            "blocked": True,
            "error_code": "stale_state_ref",
            "reason": "structure_changed",
            "error": (
                f"UI tree structure changed significantly since state '{state_norm}' "
                f"(overlap={overlap:.2f} < 0.50); action aborted."
            ),
            "overlap": round(overlap, 3),
            "state_id": state_norm,
            "state_tier": "tier_b",
            "state_elapsed_ms": elapsed_ms,
            "on_change_path": saved_path,
            "backend": be.name,
        }
        if target_pt is not None:
            blocked["x"], blocked["y"] = target_pt[0], target_pt[1]
        return blocked, {}, target_pt

    return (
        None,
        {
            "passed": True,
            "tier": "tier_b_structure_ok",
            "overlap": round(overlap, 3),
            "state_id": state_norm,
            "state_elapsed_ms": elapsed_ms,
        },
        target_pt,
    )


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
    update_cache: bool = True,
    elements_override: list[UIElement] | None = None,
    snap_override: TreeSnapshot | None = None,
) -> dict[str, Any]:
    t0 = time.perf_counter()
    slot = get_stream_manager().get_slot(device.udid)
    raw_slot_frame = (
        slot.get_latest(max_age_ms=None if getattr(slot, "stream_alive", False) else 1500.0)
        if slot is not None
        else None
    )
    slot_frame = raw_slot_frame if slot_frame_meets_resolution(raw_slot_frame, max_width) else None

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
        if screen_size and screen_size[0] > 0 and screen_size[1] > 0:
            result["screen_size"] = [int(screen_size[0]), int(screen_size[1])]
        fg_app = _probe_fg_app(be, timeout=0.6, require_warm_session=True)
        save_ref_meta(
            result["path"],
            screen_size=screen_size,
            fg_app=fg_app,
            frame_id=slot_frame.frame_id,
            udid=device.udid,
            output_size=(result["width"], result["height"]),
            native_pixel_size=None,
            session=current_session(),
        )
        return result

    be = get_backend(device, preference=backend_pref, wda_url=wda_url)
    som_warning: str | None = None
    som_state_id: str | None = None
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
            if snap_override is None and elements_override is None and getattr(be, "is_wda_wedged", lambda: False)():
                result = compress_screenshot(raw_path, out_path=out_path, max_width=max_width, quality=quality)
                result["som"] = False
                som_warning = "WDA cooldown active; skipped SoM overlay"
            else:
                elements: list[UIElement] = []
                sw, sh = (0, 0)
                if snap_override is not None:
                    elements = list(snap_override.elements)
                    if snap_override.screen_width > 0 and snap_override.screen_height > 0:
                        sw, sh = int(snap_override.screen_width), int(snap_override.screen_height)
                        screen_size = (sw, sh)
                    som_state_id = snap_override.state_id
                    if update_cache:
                        som_state_id = _register_state_snapshot(device, snap_override, mode="som")
                elif elements_override is not None:
                    elements = list(elements_override)
                else:
                    try:
                        snap = be.get_tree(interactive_only=True)
                        if update_cache:
                            som_state_id = _register_state_snapshot(device, snap, mode="som")
                        elements = snap.elements
                        if snap.screen_width > 0 and snap.screen_height > 0:
                            sw, sh = int(snap.screen_width), int(snap.screen_height)
                            screen_size = (sw, sh)
                    except BackendError:
                        pass
                if sw <= 0 or sh <= 0:
                    if screen_size and screen_size[0] > 0 and screen_size[1] > 0:
                        sw, sh = int(screen_size[0]), int(screen_size[1])
                    else:
                        sw, sh = be.get_screen_size()
                        screen_size = (sw, sh)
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
                if som_state_id:
                    result["state_id"] = som_state_id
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
    if screen_size and screen_size[0] > 0 and screen_size[1] > 0:
        result["screen_size"] = [int(screen_size[0]), int(screen_size[1])]
    fg_app = _probe_fg_app(be, timeout=0.6, require_warm_session=True)
    save_ref_meta(
        result["path"],
        screen_size=screen_size,
        fg_app=fg_app,
        frame_id=frame_id,
        udid=device.udid,
        output_size=(result["width"], result["height"]),
        native_pixel_size=None if used_stream_slot else (result["original_width"], result["original_height"]),
        session=current_session(),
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
    captured_snap: TreeSnapshot | None = None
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
        state_id = _register_state_snapshot(device, snap, mode=eff_mode)
        captured_snap = snap
        tree_data = snap.to_dict()
        tree_data["state_id"] = state_id
        tree_data["text"] = format_tree_text(snap)
        if any(
            any(tag in w for tag in ("opaque_ui", "coredevice_tree", "coredevice_readonly", "empty_tree"))
            for w in snap.warnings
        ):
            need_snap = True
    except BackendError as exc:
        state_id = None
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
    if state_id is not None:
        result["state_id"] = state_id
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
            update_cache=False,
            snap_override=captured_snap,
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
    space: str = "points",
    explicit_space: bool = False,
    lock_timeout: float | None = None,
    state: str | None = None,
    _record_event: bool = True,
) -> dict[str, Any]:
    with device_write_lock(device.udid, timeout=lock_timeout):
        t_total = time.perf_counter()
        be = get_backend(device, preference=backend_pref, wda_url=wda_url)
        tier0_entry: _StateEntry | None = None

        if state is not None:
            tier0_entry, t0_blocked = _lookup_tier0_state(device.udid, state, backend_name=be.name)
            if t0_blocked is not None:
                t0_blocked["elapsed_ms"] = round((time.perf_counter() - t_total) * 1000, 1)
                if _record_event:
                    _record_action_event(
                        device.udid,
                        {
                            "action": "click",
                            "monotonic_ts": time.monotonic(),
                            "pt_xy": None,
                            "screen_size": _resolve_event_screen_size(device, be),
                            "blocked": True,
                            "error_code": t0_blocked.get("error_code"),
                            "label": label or identifier or (f"#{index}" if index is not None else ""),
                        },
                    )
                return t0_blocked

        def _perform_guarded_tap(
            tap_x: int,
            tap_y: int,
            *,
            target_element: UIElement | None = None,
            event_label: str = "",
            known_screen_size: tuple[int, int] | None = None,
        ) -> dict[str, Any]:
            eff_x, eff_y = tap_x, tap_y
            state_info: dict[str, Any] | None = None
            if state is not None:
                blocked_st, state_info, updated_pt = _verify_state_lock(
                    device,
                    be,
                    state,
                    (eff_x, eff_y),
                    target_element=target_element,
                    entry_override=tier0_entry,
                    on_change_out=on_change_out,
                    max_width=max_width,
                    quality=quality,
                )
                if blocked_st is not None:
                    blocked_st["elapsed_ms"] = round((time.perf_counter() - t_total) * 1000, 1)
                    if _record_event:
                        _record_action_event(
                            device.udid,
                            {
                                "action": "click",
                                "monotonic_ts": time.monotonic(),
                                "pt_xy": [eff_x, eff_y],
                                "screen_size": _resolve_event_screen_size(device, be, known_screen_size),
                                "blocked": True,
                                "error_code": blocked_st.get("error_code"),
                                "label": event_label,
                            },
                        )
                    return blocked_st
                if updated_pt is not None:
                    eff_x, eff_y = updated_pt

            guard_info: dict[str, Any] | None = None
            if guard_ref is not None or guard_app is not None:
                blocked, guard_info = _verify_click_guard(
                    device,
                    be,
                    eff_x,
                    eff_y,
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
                    if _record_event:
                        _record_action_event(
                            device.udid,
                            {
                                "action": "click",
                                "monotonic_ts": time.monotonic(),
                                "pt_xy": [eff_x, eff_y],
                                "screen_size": _resolve_event_screen_size(device, be, known_screen_size),
                                "blocked": True,
                                "error_code": blocked.get("error_code"),
                                "label": event_label,
                            },
                        )
                    return blocked

            tap_res = be.tap(eff_x, eff_y)
            if _record_event:
                _record_action_event(
                    device.udid,
                    {
                        "action": "click",
                        "monotonic_ts": time.monotonic(),
                        "pt_xy": [eff_x, eff_y],
                        "screen_size": _resolve_event_screen_size(device, be, known_screen_size),
                        "blocked": bool(tap_res.get("blocked") or not tap_res.get("ok", True)),
                        "error_code": tap_res.get("error_code"),
                        "label": event_label,
                    },
                )
            tap_res["tap_elapsed_ms"] = tap_res.get("elapsed_ms")
            if state_info is not None:
                tap_res["state_check"] = state_info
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
            raw_x, raw_y = _parse_xy_numbers(xy)
            screen_size = _safe_screen_size(be)
            pt, coord_meta = resolve_input_coords(
                raw_x,
                raw_y,
                space=space,
                explicit_space=explicit_space,
                screen_size=screen_size,
                udid=device.udid,
                guard_ref=guard_ref,
            )
            if pt is None:
                blocked = dict(coord_meta)
                blocked["backend"] = be.name
                blocked["elapsed_ms"] = round((time.perf_counter() - t_total) * 1000, 1)
                if _record_event:
                    _record_action_event(
                        device.udid,
                        {
                            "action": "click",
                            "monotonic_ts": time.monotonic(),
                            "pt_xy": [int(round(raw_x)), int(round(raw_y))],
                            "screen_size": list(screen_size) if screen_size[0] > 0 else None,
                            "blocked": True,
                            "error_code": blocked.get("error_code"),
                            "label": f"xy({xy})",
                        },
                    )
                return blocked
            x, y = pt
            pol = get_active_policy()
            if pol is not None:
                fg_bundle = _resolve_policy_fg_bundle(device, be)
                blocked_pol = pol.check_app(fg_bundle, action="click")
                is_readonly_fg = bool(pol.readonly_apps) and (
                    pol.check_readonly(fg_bundle, action="bridge_route") is not None
                )
                if blocked_pol is None and (pol.block_labels or is_readonly_fg):
                    trusted_els = _get_trusted_elements_for_xy_policy(
                        device,
                        be,
                        x,
                        y,
                        screen_size,
                    )
                    if pol.block_labels:
                        blocked_pol = pol.check_xy_against_elements(x, y, trusted_els)
                    if blocked_pol is None and is_readonly_fg:
                        covering = find_covering_elements(trusted_els, x, y)
                        for cov in covering:
                            cov_role = getattr(cov, "role", None)
                            cov_text = " ".join(extract_element_texts(cov))
                            blocked_pol = pol.check_readonly(
                                fg_bundle,
                                action="click",
                                target_role=cov_role,
                                target_text=cov_text,
                            )
                            if blocked_pol is not None:
                                break
                if blocked_pol is not None:
                    res = _policy_blocked_response(
                        device,
                        be,
                        blocked_pol,
                        action_name="click",
                        pt_xy=[x, y],
                        event_label=str(blocked_pol.get("matched_text") or f"({x},{y})"),
                        known_screen_size=screen_size,
                        t_start=t_total,
                        record_event=_record_event,
                    )
                    res["target"] = {"xy": [x, y]}
                    if coord_meta.get("coord_space"):
                        res["coord_space"] = coord_meta["coord_space"]
                    if coord_meta.get("coord_space_warning"):
                        res["coord_space_warning"] = coord_meta["coord_space_warning"]
                    return res
            res = _perform_guarded_tap(
                x,
                y,
                target_element=None,
                event_label=f"({x},{y})",
                known_screen_size=screen_size,
            )
            res["target"] = {"xy": [x, y]}
            if coord_meta.get("coord_space"):
                res["coord_space"] = coord_meta["coord_space"]
            if coord_meta.get("coord_space_warning"):
                res["coord_space_warning"] = coord_meta["coord_space_warning"]
            return res

        if index is not None:
            el: UIElement | None = None
            age_sec: float | None = None
            cache_mode = "state"
            known_sz = tier0_entry.screen_size if tier0_entry is not None else None
            if tier0_entry is not None:
                for cand in tier0_entry.elements:
                    if cand.index == index:
                        el = cand
                        age_sec = round(max(0.0, time.time() - tier0_entry.created_at), 1)
                        break
            if el is None:
                el, age_sec, cache_mode = _element_from_cache(device.udid, index)
            if not el.bounds:
                raise BackendError(f"Cached element [{index}] has no screen coordinates.")
            cx, cy = el.bounds.center
            pol = get_active_policy()
            if pol is not None:
                eff_fg = (
                    tier0_entry.fg_bundle_id
                    if (tier0_entry is not None and tier0_entry.fg_bundle_id)
                    else _resolve_policy_fg_bundle(device, be)
                )
                el_texts = extract_element_texts(el)
                blocked_pol = pol.check_app(eff_fg, action="click")
                if blocked_pol is None:
                    blocked_pol = pol.check_readonly(
                        eff_fg,
                        action="click",
                        target_role=el.role,
                        target_text=" ".join(el_texts),
                    )
                if blocked_pol is None:
                    blocked_pol = pol.check_labels(el_texts, target_desc=f"index={index}")
                if blocked_pol is None and pol.block_labels:
                    cover_els = list(tier0_entry.elements) if tier0_entry is not None else None
                    if cover_els is None:
                        eff_sess = current_session()
                        with _STATE_RING_LOCK:
                            ring = _STATE_RING.get((device.udid, eff_sess))
                            if ring:
                                cover_els = list(ring[next(reversed(ring))].elements)
                    if cover_els:
                        blocked_pol = pol.check_xy_against_elements(cx, cy, cover_els)
                if blocked_pol is not None:
                    res = _policy_blocked_response(
                        device,
                        be,
                        blocked_pol,
                        action_name="click",
                        pt_xy=[cx, cy],
                        event_label=el.display_label() or f"#{index}",
                        known_screen_size=known_sz,
                        t_start=t_total,
                        record_event=_record_event,
                    )
                    res["target"] = el.to_dict()
                    res["from_cache_index"] = index
                    res["cache_mode"] = cache_mode
                    return res
            res = _perform_guarded_tap(
                cx,
                cy,
                target_element=el,
                event_label=el.display_label() or f"#{index}",
                known_screen_size=known_sz,
            )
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

        pol = get_active_policy()
        pre_fg_bundle: str | None = None
        if pol is not None:
            blocked_sel = pol.check_labels([label, identifier], target_desc="selector")
            if blocked_sel is not None:
                return _policy_blocked_response(
                    device,
                    be,
                    blocked_sel,
                    action_name="click",
                    event_label=label or identifier or "",
                    t_start=t_total,
                    record_event=_record_event,
                )
            pre_fg_bundle = _resolve_policy_fg_bundle(device, be)
            if pre_fg_bundle is not None:
                blocked_app = pol.check_app(pre_fg_bundle, action="click")
                if blocked_app is not None:
                    return _policy_blocked_response(
                        device,
                        be,
                        blocked_app,
                        action_name="click",
                        event_label=label or identifier or "",
                        t_start=t_total,
                        record_event=_record_event,
                    )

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
            active_snap = snap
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
                    active_snap = fb_snap

            if matches:
                picked_idx = min(max(0, instance), len(matches) - 1)
                chosen = matches[picked_idx]
                if not chosen.bounds:
                    raise BackendError(
                        f"Matched element '{chosen.display_label()}' has no tap coordinates (backend={be.name})."
                    )
                cx, cy = chosen.bounds.center
                if pol is not None:
                    eff_fg = active_snap.fg_bundle_id or pre_fg_bundle or _probe_backend_fg_app(be)
                    chosen_texts = extract_element_texts(chosen)
                    blocked_pol = pol.check_app(eff_fg, action="click")
                    if blocked_pol is None:
                        blocked_pol = pol.check_readonly(
                            eff_fg,
                            action="click",
                            target_role=chosen.role,
                            target_text=" ".join(chosen_texts),
                        )
                    if blocked_pol is None:
                        blocked_pol = pol.check_labels(
                            [label, identifier, *chosen_texts],
                            target_desc=f"element={chosen.display_label()}",
                        )
                    if blocked_pol is None and pol.block_labels:
                        blocked_pol = pol.check_xy_against_elements(cx, cy, active_snap.elements)
                    if blocked_pol is not None:
                        res = _policy_blocked_response(
                            device,
                            be,
                            blocked_pol,
                            action_name="click",
                            pt_xy=[cx, cy],
                            event_label=chosen.display_label() or label or identifier or "",
                            known_screen_size=(active_snap.screen_width, active_snap.screen_height),
                            t_start=t_total,
                            record_event=_record_event,
                        )
                        res["tree_elapsed_ms"] = round(tree_elapsed_ms, 1)
                        res["target"] = chosen.to_dict()
                        return res
                res = _perform_guarded_tap(
                    cx,
                    cy,
                    target_element=chosen,
                    event_label=chosen.display_label() or label or identifier or "",
                    known_screen_size=(active_snap.screen_width, active_snap.screen_height),
                )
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
    xy: str | None = None,
    enter: bool = False,
    clear: bool = False,
    verify: bool = True,
    space: str = "points",
    explicit_space: bool = False,
    guard_ref: str | None = None,
    guard_app: str | None = None,
    guard_threshold: float = 8.0,
    on_change_out: str | None = None,
    lock_timeout: float | None = None,
    state: str | None = None,
) -> dict[str, Any]:
    with device_write_lock(device.udid, timeout=lock_timeout):
        t0 = time.perf_counter()
        be = get_backend(device, preference=backend_pref, wda_url=wda_url)
        pol = get_active_policy()
        if pol is not None:
            fg_bundle = _resolve_policy_fg_bundle(device, be)
            blocked_pol = pol.check_app(fg_bundle, action="type")
            if blocked_pol is None:
                blocked_pol = pol.check_readonly(fg_bundle, action="type", enter=enter)
            if blocked_pol is not None:
                return _policy_blocked_response(
                    device,
                    be,
                    blocked_pol,
                    action_name="type",
                    event_label=label or identifier or content[:20],
                    t_start=t0,
                )
        coord_meta: dict[str, Any] | None = None
        resolved_xy: str | None = None
        focus_pt: list[int] | None = None
        known_screen_size: tuple[int, int] | None = None
        state_info: dict[str, Any] | None = None

        if xy is not None:
            raw_x, raw_y = _parse_xy_numbers(xy)
            screen_size = _safe_screen_size(be)
            known_screen_size = screen_size
            pt, coord_meta = resolve_input_coords(
                raw_x,
                raw_y,
                space=space,
                explicit_space=explicit_space,
                screen_size=screen_size,
                udid=device.udid,
                guard_ref=guard_ref,
            )
            if pt is None:
                blocked = dict(coord_meta)
                blocked["backend"] = be.name
                blocked["elapsed_ms"] = round((time.perf_counter() - t0) * 1000, 1)
                _record_action_event(
                    device.udid,
                    {
                        "action": "type",
                        "monotonic_ts": time.monotonic(),
                        "pt_xy": [int(round(raw_x)), int(round(raw_y))],
                        "screen_size": list(screen_size) if screen_size[0] > 0 else None,
                        "blocked": True,
                        "error_code": blocked.get("error_code"),
                        "label": content[:20],
                    },
                )
                return blocked
            resolved_xy = f"{pt[0]},{pt[1]}"
            focus_pt = [pt[0], pt[1]]

        if resolved_xy is not None or index is not None or label or identifier:
            click_res = action_click(
                device,
                backend_pref=backend_pref,
                wda_url=wda_url,
                index=index,
                label=label,
                identifier=identifier,
                xy=resolved_xy,
                space="points",
                explicit_space=True,
                guard_ref=guard_ref,
                guard_app=guard_app,
                guard_threshold=guard_threshold,
                on_change_out=on_change_out,
                lock_timeout=lock_timeout,
                state=state,
                _record_event=False,
            )
            if click_res.get("x") is not None and click_res.get("y") is not None:
                focus_pt = [int(click_res["x"]), int(click_res["y"])]
            if isinstance(click_res.get("state_check"), dict):
                state_info = click_res["state_check"]
            if not click_res.get("ok", True) or click_res.get("blocked"):
                if coord_meta:
                    click_res.setdefault("coord_space", coord_meta.get("coord_space"))
                    if coord_meta.get("coord_space_warning"):
                        click_res.setdefault("coord_space_warning", coord_meta["coord_space_warning"])
                _record_action_event(
                    device.udid,
                    {
                        "action": "type",
                        "monotonic_ts": time.monotonic(),
                        "pt_xy": focus_pt,
                        "screen_size": _resolve_event_screen_size(device, be, known_screen_size),
                        "blocked": True,
                        "error_code": click_res.get("error_code"),
                        "label": label or identifier or content[:20],
                    },
                )
                return click_res
            time.sleep(0.15)
        else:
            if state is not None:
                sw, sh = _safe_screen_size(be)
                known_screen_size = (sw, sh)
                center_pt = (sw // 2, sh // 2) if (sw > 0 and sh > 0) else None
                blocked_st, state_info, _ = _verify_state_lock(
                    device,
                    be,
                    state,
                    target_pt=center_pt,
                    on_change_out=on_change_out,
                )
                if blocked_st is not None:
                    blocked_st["elapsed_ms"] = round((time.perf_counter() - t0) * 1000, 1)
                    _record_action_event(
                        device.udid,
                        {
                            "action": "type",
                            "monotonic_ts": time.monotonic(),
                            "pt_xy": list(center_pt) if center_pt else None,
                            "screen_size": _resolve_event_screen_size(device, be, known_screen_size),
                            "blocked": True,
                            "error_code": blocked_st.get("error_code"),
                            "label": content[:20],
                        },
                    )
                    return blocked_st

            if guard_ref is not None or guard_app is not None:
                sw, sh = known_screen_size or _safe_screen_size(be)
                known_screen_size = (sw, sh)
                blocked, _guard_info = _verify_click_guard(
                    device,
                    be,
                    sw // 2 if sw > 0 else 0,
                    sh // 2 if sh > 0 else 0,
                    guard_ref=guard_ref,
                    guard_threshold=guard_threshold,
                    on_change_out=on_change_out,
                    guard_app=guard_app,
                )
                if blocked is not None:
                    blocked["elapsed_ms"] = round((time.perf_counter() - t0) * 1000, 1)
                    _record_action_event(
                        device.udid,
                        {
                            "action": "type",
                            "monotonic_ts": time.monotonic(),
                            "pt_xy": [sw // 2, sh // 2] if (sw > 0 and sh > 0) else None,
                            "screen_size": _resolve_event_screen_size(device, be, known_screen_size),
                            "blocked": True,
                            "error_code": blocked.get("error_code"),
                            "label": content[:20],
                        },
                    )
                    return blocked

        res = be.type_text(content, clear=clear, verify=verify)
        if state_info is not None:
            res["state_check"] = state_info
        if coord_meta:
            res["coord_space"] = coord_meta["coord_space"]
            if coord_meta.get("coord_space_warning"):
                res["coord_space_warning"] = coord_meta["coord_space_warning"]
        _record_action_event(
            device.udid,
            {
                "action": "type",
                "monotonic_ts": time.monotonic(),
                "pt_xy": focus_pt,
                "screen_size": _resolve_event_screen_size(device, be, known_screen_size),
                "blocked": bool(res.get("blocked") or not res.get("ok", True)),
                "error_code": res.get("error_code"),
                "label": label or identifier or content[:20],
            },
        )
        if enter and res.get("ok", True) and not res.get("blocked"):
            enter_res = be.press_key("enter")
            res["enter"] = True
            res["enter_result"] = enter_res
        return res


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
    space: str = "points",
    explicit_space: bool = False,
    lock_timeout: float | None = None,
    state: str | None = None,
) -> dict[str, Any]:
    with device_write_lock(device.udid, timeout=lock_timeout):
        t0 = time.perf_counter()
        be = get_backend(device, preference=backend_pref, wda_url=wda_url)
        pol = get_active_policy()
        if pol is not None:
            fg_bundle = _resolve_policy_fg_bundle(device, be)
            blocked_pol = pol.check_app(fg_bundle, action="swipe")
            if blocked_pol is None:
                blocked_pol = pol.check_readonly(fg_bundle, action="swipe")
            if blocked_pol is not None:
                return _policy_blocked_response(
                    device,
                    be,
                    blocked_pol,
                    action_name="swipe",
                    event_label=direction or "swipe",
                    t_start=t0,
                )
        tier0_entry: _StateEntry | None = None
        if state is not None:
            tier0_entry, t0_blocked = _lookup_tier0_state(device.udid, state, backend_name=be.name)
            if t0_blocked is not None:
                t0_blocked["elapsed_ms"] = round((time.perf_counter() - t0) * 1000, 1)
                _record_action_event(
                    device.udid,
                    {
                        "action": "swipe",
                        "monotonic_ts": time.monotonic(),
                        "from_pt": None,
                        "to_pt": None,
                        "screen_size": _resolve_event_screen_size(device, be),
                        "blocked": True,
                        "error_code": t0_blocked.get("error_code"),
                        "label": direction or "",
                    },
                )
                return t0_blocked

        swipe_coord_meta: dict[str, Any] | None = None
        known_screen_size: tuple[int, int] | None = None
        if from_xy and to_xy:
            raw_x1, raw_y1 = _parse_xy_numbers(from_xy)
            raw_x2, raw_y2 = _parse_xy_numbers(to_xy)
            screen_size = _safe_screen_size(be)
            known_screen_size = screen_size
            pt1, meta1 = resolve_input_coords(
                raw_x1,
                raw_y1,
                space=space,
                explicit_space=explicit_space,
                screen_size=screen_size,
                udid=device.udid,
            )
            if pt1 is None:
                blocked = dict(meta1)
                blocked["backend"] = be.name
                blocked["elapsed_ms"] = round((time.perf_counter() - t0) * 1000, 1)
                _record_action_event(
                    device.udid,
                    {
                        "action": "swipe",
                        "monotonic_ts": time.monotonic(),
                        "from_pt": [int(round(raw_x1)), int(round(raw_y1))],
                        "to_pt": [int(round(raw_x2)), int(round(raw_y2))],
                        "screen_size": list(screen_size) if screen_size[0] > 0 else None,
                        "blocked": True,
                        "error_code": blocked.get("error_code"),
                        "label": "swipe",
                    },
                )
                return blocked
            pt2, meta2 = resolve_input_coords(
                raw_x2,
                raw_y2,
                space=space,
                explicit_space=explicit_space,
                screen_size=screen_size,
                udid=device.udid,
            )
            if pt2 is None:
                blocked = dict(meta2)
                blocked["backend"] = be.name
                blocked["elapsed_ms"] = round((time.perf_counter() - t0) * 1000, 1)
                _record_action_event(
                    device.udid,
                    {
                        "action": "swipe",
                        "monotonic_ts": time.monotonic(),
                        "from_pt": [pt1[0], pt1[1]],
                        "to_pt": [int(round(raw_x2)), int(round(raw_y2))],
                        "screen_size": list(screen_size) if screen_size[0] > 0 else None,
                        "blocked": True,
                        "error_code": blocked.get("error_code"),
                        "label": "swipe",
                    },
                )
                return blocked
            x1, y1 = pt1
            x2, y2 = pt2
            swipe_coord_meta = {
                "space": meta1["coord_space"]["space"],
                "from": meta1["coord_space"],
                "to": meta2["coord_space"],
            }
        elif direction:
            w, h = be.get_screen_size()
            known_screen_size = (w, h)
            x1, y1, x2, y2 = _direction_coords(direction, w, h)
        else:
            raise ValueError("Provide either a direction (up/down/left/right) or --from X,Y --to X,Y.")

        state_info: dict[str, Any] | None = None
        if state is not None:
            blocked_st, state_info, _ = _verify_state_lock(
                device,
                be,
                state,
                target_pt=(x1, y1),
                entry_override=tier0_entry,
                max_width=max_width,
                quality=quality,
            )
            if blocked_st is not None:
                blocked_st["elapsed_ms"] = round((time.perf_counter() - t0) * 1000, 1)
                _record_action_event(
                    device.udid,
                    {
                        "action": "swipe",
                        "monotonic_ts": time.monotonic(),
                        "from_pt": [x1, y1],
                        "to_pt": [x2, y2],
                        "screen_size": _resolve_event_screen_size(device, be, known_screen_size),
                        "blocked": True,
                        "error_code": blocked_st.get("error_code"),
                        "label": direction or "",
                    },
                )
                return blocked_st

        res = be.swipe(x1, y1, x2, y2, duration_s=max(0.05, duration_ms / 1000.0))
        _record_action_event(
            device.udid,
            {
                "action": "swipe",
                "monotonic_ts": time.monotonic(),
                "from_pt": [x1, y1],
                "to_pt": [x2, y2],
                "screen_size": _resolve_event_screen_size(device, be, known_screen_size),
                "blocked": bool(res.get("blocked") or not res.get("ok", True)),
                "error_code": res.get("error_code"),
                "label": direction or "",
            },
        )
        if state_info is not None:
            res["state_check"] = state_info
        if swipe_coord_meta is not None:
            res["coord_space"] = swipe_coord_meta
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
        t0 = time.perf_counter()
        be = get_backend(device, preference=backend_pref, wda_url=wda_url)
        pol = get_active_policy()
        pre_fg_bundle: str | None = None
        if pol is not None:
            pre_fg_bundle = _resolve_policy_fg_bundle(device, be)
            if pre_fg_bundle is not None:
                blocked_pol = pol.check_app(pre_fg_bundle, action="scroll_to")
                if blocked_pol is None and click_found:
                    blocked_pol = pol.check_readonly(pre_fg_bundle, action="scroll_click")
                if blocked_pol is not None:
                    return _policy_blocked_response(
                        device,
                        be,
                        blocked_pol,
                        action_name="scroll-to",
                        event_label=label or identifier or direction,
                        t_start=t0,
                    )
            if click_found:
                blocked_lbl = pol.check_labels([label, identifier], target_desc="scroll-to")
                if blocked_lbl is not None:
                    return _policy_blocked_response(
                        device,
                        be,
                        blocked_lbl,
                        action_name="scroll-to",
                        event_label=label or identifier or direction,
                        t_start=t0,
                    )
        prev_fp: tuple[str, ...] | None = None

        for step in range(max_swipes + 1):
            # Full scan (`max_elements=0`) without clobbering user's `--index` cache
            snap = be.get_tree(interactive_only=False, max_elements=0)
            screen_w = snap.screen_width
            screen_h = snap.screen_height
            if screen_w <= 0 or screen_h <= 0:
                screen_w, screen_h = be.get_screen_size()

            if pol is not None:
                eff_fg = snap.fg_bundle_id or pre_fg_bundle or _probe_backend_fg_app(be)
                blocked_pol = pol.check_app(eff_fg, action="scroll_to")
                if blocked_pol is None and click_found:
                    blocked_pol = pol.check_readonly(eff_fg, action="scroll_click")
                if blocked_pol is not None:
                    return _policy_blocked_response(
                        device,
                        be,
                        blocked_pol,
                        action_name="scroll-to",
                        event_label=label or identifier or direction,
                        known_screen_size=(screen_w, screen_h),
                        t_start=t0,
                    )

            # Filter out preloaded/cached off-screen cells whose center lies outside the visible viewport
            visible_elements = [el for el in snap.elements if _is_in_visible_viewport(el, screen_w, screen_h)]
            matches = _match_elements(visible_elements, label=label, identifier=identifier)
            if matches:
                chosen = matches[0]
                if click_found and pol is not None:
                    eff_fg = snap.fg_bundle_id or pre_fg_bundle or _probe_backend_fg_app(be)
                    chosen_texts = extract_element_texts(chosen)
                    blocked_pol = pol.check_readonly(
                        eff_fg,
                        action="scroll_click",
                        target_role=chosen.role,
                        target_text=" ".join(chosen_texts),
                    )
                    if blocked_pol is None:
                        blocked_pol = pol.check_labels(
                            [label, identifier, *chosen_texts],
                            target_desc="scroll-to",
                        )
                    if blocked_pol is None and pol.block_labels and chosen.bounds is not None:
                        cx0, cy0 = chosen.bounds.center
                        blocked_pol = pol.check_xy_against_elements(cx0, cy0, snap.elements)
                    if blocked_pol is not None:
                        pt_xy = list(chosen.bounds.center) if chosen.bounds is not None else None
                        return _policy_blocked_response(
                            device,
                            be,
                            blocked_pol,
                            action_name="scroll-to",
                            pt_xy=pt_xy,
                            event_label=chosen.display_label() or label or identifier or "",
                            known_screen_size=(screen_w, screen_h),
                            t_start=t0,
                        )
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
                    _record_action_event(
                        device.udid,
                        {
                            "action": "scroll-to",
                            "monotonic_ts": time.monotonic(),
                            "pt_xy": [cx, cy],
                            "screen_size": [screen_w, screen_h] if (screen_w > 0 and screen_h > 0) else None,
                            "blocked": bool(res["click"].get("blocked") or not res["click"].get("ok", True)),
                            "error_code": res["click"].get("error_code"),
                            "label": chosen.display_label() or label or identifier or "",
                        },
                    )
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
                swipe_res = be.swipe(x1, y1, x2, y2, duration_s=0.35)
                _record_action_event(
                    device.udid,
                    {
                        "action": "scroll-to",
                        "monotonic_ts": time.monotonic(),
                        "from_pt": [x1, y1],
                        "to_pt": [x2, y2],
                        "screen_size": [screen_w, screen_h] if (screen_w > 0 and screen_h > 0) else None,
                        "blocked": bool(
                            isinstance(swipe_res, dict)
                            and (swipe_res.get("blocked") or not swipe_res.get("ok", True))
                        ),
                        "error_code": swipe_res.get("error_code") if isinstance(swipe_res, dict) else None,
                        "label": label or identifier or direction,
                    },
                )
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
        t0 = time.perf_counter()
        be = get_backend(device, preference=backend_pref, wda_url=wda_url)
        pol = get_active_policy()
        if pol is not None:
            fg_bundle = _resolve_policy_fg_bundle(device, be)
            blocked_pol = pol.check_app(fg_bundle, action="key")
            if blocked_pol is None:
                blocked_pol = pol.check_readonly(fg_bundle, action="key", key=key)
            if blocked_pol is not None:
                return _policy_blocked_response(
                    device,
                    be,
                    blocked_pol,
                    action_name="key",
                    event_label=key,
                    t_start=t0,
                )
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
        t0 = time.perf_counter()
        be = get_backend(device, preference=backend_pref, wda_url=wda_url)
        pol = get_active_policy()
        if pol is not None:
            fg_bundle = _resolve_policy_fg_bundle(device, be)
            target_norm = (target or "").strip()
            blocked_pol: dict[str, Any] | None = None
            if target_norm:
                if "://" in target_norm:
                    blocked_pol = pol.check_app(target_norm, action="open")
                    if blocked_pol is None and fg_bundle is not None:
                        blocked_pol = pol.check_app(fg_bundle, action="open")
                else:
                    blocked_pol = pol.check_app(target_norm, action="open")
            else:
                blocked_pol = pol.check_app(fg_bundle, action="open")
            if blocked_pol is not None:
                return _policy_blocked_response(
                    device,
                    be,
                    blocked_pol,
                    action_name="open",
                    event_label=target_norm,
                    t_start=t0,
                )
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
    blocked = check_terminate_policy(device, bundle_id, action_name="terminate")
    if blocked is not None:
        return blocked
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
    *,
    reports_dir: Path | str | None = None,
) -> dict[str, Any]:
    if device.kind == "simulator":
        entries = sim_crash_list(device.udid, limit=limit, process=process, reports_dir=reports_dir)
    else:
        entries = crash_list(device.udid, limit=limit, process=process)
    return {
        "ok": True,
        "udid": device.udid,
        "kind": device.kind,
        "count": len(entries),
        "crashes": entries,
    }


def action_crash_latest(
    device: DeviceInfo,
    process: str | None = None,
    max_lines: int = 45,
    *,
    reports_dir: Path | str | None = None,
) -> dict[str, Any]:
    if device.kind == "simulator":
        res = sim_crash_latest(
            device.udid,
            process=process,
            max_lines=max_lines,
            reports_dir=reports_dir,
        )
        res.setdefault("kind", device.kind)
        return res
    res = crash_latest(device.udid, process=process, max_lines=max_lines)
    res.setdefault("kind", device.kind)
    return res


def _crash_entry_epoch(entry: dict[str, Any]) -> float:
    """Resolve a crash report's UTC epoch timestamp from its parsed timestamp or file mtime."""
    mtime = 0.0
    raw_path = entry.get("path")
    if raw_path:
        try:
            if os.path.isfile(str(raw_path)):
                mtime = os.path.getmtime(str(raw_path))
        except OSError:
            mtime = 0.0
    raw_ts = str(entry.get("timestamp") or "").strip()
    if raw_ts:
        parsed = _parse_ips_timestamp_epoch(raw_ts, fallback_mtime=mtime)
        if parsed > 0.0:
            return parsed
    return mtime


def _resolve_verify_executable(device: DeviceInfo, bundle_id: str) -> str:
    bid = (bundle_id or "").strip()
    if not bid:
        return ""
    try:
        exe = resolve_bundle_executable(device, bid)
        if exe and exe.strip():
            return exe.strip()
    except Exception:
        pass
    return bid.rsplit(".", 1)[-1]


def capture_verify_baseline(
    device: DeviceInfo,
    bundle_id: str,
    *,
    reports_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Capture pre-execution PID and crash-ID baseline for 4-dimensional verification."""
    bid = (bundle_id or "").strip()
    exec_name = _resolve_verify_executable(device, bid)
    init_pid = get_app_pid(device, bid, executable=exec_name)
    baseline_ids = list_crash_ids(device, process=exec_name or None, reports_dir=reports_dir)
    if bid and exec_name and bid.lower() != exec_name.lower():
        extra_ids = list_crash_ids(device, process=bid, reports_dir=reports_dir)
        seen = set(baseline_ids)
        for cid in extra_ids:
            if cid not in seen:
                seen.add(cid)
                baseline_ids.append(cid)
    return {
        "bundle_id": bid,
        "executable": exec_name,
        "init_pid": init_pid,
        "baseline_crash_ids": baseline_ids,
        "captured_at": time.time(),
    }


def action_verify(
    device: DeviceInfo,
    bundle_id: str,
    *,
    since_state: str | None = None,
    label: str | None = None,
    identifier: str | None = None,
    baseline: dict[str, Any] | None = None,
    backend_pref: str = "auto",
    wda_url: str | None = None,
    reports_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Run four-dimensional Evidence Gate verification (UI, Process/Crash, Visual, Verdict)."""
    t0 = time.perf_counter()
    bid = (bundle_id or "").strip()
    reasons: list[str] = []

    # 1. UI Verification
    ui_verified: dict[str, Any]
    ui_ok = True
    try:
        be = get_backend(device, preference=backend_pref, wda_url=wda_url)
        snap = be.get_tree(interactive_only=False, max_elements=0)
        fg_bundle = snap.fg_bundle_id or _probe_backend_fg_app(be)
        fg_matches: bool | None
        if fg_bundle is not None:
            fg_matches = fg_bundle.strip().lower() == bid.lower()
            if not fg_matches:
                ui_ok = False
                reasons.append(f"Foreground app '{fg_bundle}' does not match expected '{bid}'.")
        else:
            fg_matches = None

        ui_verified = {
            "ok": ui_ok,
            "backend": be.name,
            "fg_bundle_id": fg_bundle,
            "fg_matches": fg_matches,
            "element_count": len(snap.elements),
        }
        if label is not None or identifier is not None:
            matches = _match_elements(snap.elements, label=label, identifier=identifier)
            el_found = len(matches) > 0
            ui_verified["expected_label"] = label
            ui_verified["expected_id"] = identifier
            ui_verified["element_found"] = el_found
            ui_verified["match_count"] = len(matches)
            if matches:
                ui_verified["matched_element"] = matches[0].to_dict()
            if not el_found:
                ui_ok = False
                reasons.append(f"Expected UI element not found (label={label!r}, id={identifier!r}).")
        ui_verified["ok"] = ui_ok
    except (BackendError, DeviceError) as exc:
        ui_ok = False
        reasons.append(f"UI tree verification failed: {exc}")
        ui_verified = {
            "ok": False,
            "fg_bundle_id": None,
            "fg_matches": None,
            "element_count": 0,
            "error": str(exc),
        }

    # 2. Process & Crash Health
    state_entry = get_state_entry(device.udid, since_state) if since_state else None
    exec_name = ""
    if isinstance(baseline, dict) and baseline.get("executable"):
        exec_name = str(baseline["executable"]).strip()
    if not exec_name:
        exec_name = _resolve_verify_executable(device, bid)

    init_pid: int | None = None
    if isinstance(baseline, dict) and "init_pid" in baseline:
        raw_pid = baseline.get("init_pid")
        init_pid = int(raw_pid) if (raw_pid is not None and not isinstance(raw_pid, bool)) else None
    elif state_entry is not None:
        init_pid = state_entry.init_pid

    has_baseline = (
        (isinstance(baseline, dict) and baseline.get("baseline_crash_ids") is not None)
        or (state_entry is not None and state_entry.baseline_crash_ids is not None)
    )
    if isinstance(baseline, dict) and baseline.get("baseline_crash_ids") is not None:
        baseline_crash_ids = [str(c) for c in baseline["baseline_crash_ids"] if c]
    elif state_entry is not None and state_entry.baseline_crash_ids is not None:
        baseline_crash_ids = [str(c) for c in state_entry.baseline_crash_ids if c]
    else:
        baseline_crash_ids = []

    final_pid = get_app_pid(device, bid, executable=exec_name)

    # Cold-start rule (R4-4):
    # - init_pid is None and final_pid is not None -> cold_started=True, pid_restarted=False
    # - init_pid is not None and (final_pid is None or final_pid != init_pid) -> pid_restarted=True
    cold_started = False
    pid_restarted = False
    if init_pid is None and final_pid is not None:
        cold_started = True
    elif init_pid is not None and (final_pid is None or final_pid != init_pid):
        pid_restarted = True
        if final_pid is None:
            reasons.append(f"Process '{exec_name}' (init_pid={init_pid}) is no longer running.")
        else:
            reasons.append(f"Process '{exec_name}' restarted mid-run (pid {init_pid} -> {final_pid}).")

    new_crashes = new_crashes_since(
        device,
        baseline_crash_ids,
        process=exec_name or None,
        pid=init_pid,
        reports_dir=reports_dir,
    )
    if bid and exec_name and bid.lower() != exec_name.lower():
        extra_crashes = new_crashes_since(
            device,
            baseline_crash_ids,
            process=bid,
            pid=init_pid,
            reports_dir=reports_dir,
        )
        seen_crashes = {c.get("name") or c.get("path") for c in new_crashes}
        for item in extra_crashes:
            ckey = item.get("name") or item.get("path")
            if ckey not in seen_crashes:
                seen_crashes.add(ckey)
                new_crashes.append(item)

    if not has_baseline and new_crashes:
        cutoff_ts = (state_entry.created_at - 2.0) if state_entry is not None else (time.time() - 60.0)
        new_crashes = [c for c in new_crashes if _crash_entry_epoch(c) > cutoff_ts]

    if new_crashes:
        names_preview = ", ".join(str(c.get("name") or c.get("path") or "unknown") for c in new_crashes[:3])
        reasons.append(f"Detected {len(new_crashes)} new crash report(s): {names_preview}.")

    fault_logs: list[str] = []
    if device.kind == "simulator" and exec_name:
        try:
            fault_logs = sim_fault_logs(device.udid, exec_name)
        except Exception:
            fault_logs = []

    process_ok = (not pid_restarted) and (len(new_crashes) == 0)
    process_health: dict[str, Any] = {
        "ok": process_ok,
        "executable": exec_name,
        "init_pid": init_pid,
        "final_pid": final_pid,
        "cold_started": cold_started,
        "pid_restarted": pid_restarted,
        "baseline_crash_count": len(baseline_crash_ids),
        "new_crash_count": len(new_crashes),
        "new_crashes": new_crashes,
        "fault_logs": fault_logs,
    }
    if not has_baseline:
        process_health["baseline_mode"] = "recency_window"
    if since_state:
        process_health["since_state"] = since_state

    # 3. Visual Health (from RecordManager last temporal analysis)
    last_analysis = get_record_manager().get_last_analysis(device.udid, session=current_session())
    if isinstance(last_analysis, dict):
        black_count = int(last_analysis.get("black_frame_count") or 0)
        white_count = int(last_analysis.get("white_frame_count") or 0)
        flash_count = int(last_analysis.get("flash_count") or 0)
        visual_ok = not (black_count >= 3 or white_count >= 3)
        if not visual_ok:
            reasons.append(
                f"Sustained black/white frames detected in recording "
                f"(black={black_count}, white={white_count}, flashes={flash_count})."
            )
        visual_health: dict[str, Any] = {
            "ok": visual_ok,
            "has_analysis": True,
            "black_frame_count": black_count,
            "white_frame_count": white_count,
            "flash_count": flash_count,
            "frames_analyzed": int(last_analysis.get("frames_analyzed") or 0),
            "anomalies_detected": bool(last_analysis.get("anomalies_detected", False)),
            "path": last_analysis.get("path"),
        }
    else:
        visual_ok = True
        visual_health = {
            "ok": True,
            "has_analysis": False,
            "black_frame_count": 0,
            "white_frame_count": 0,
            "flash_count": 0,
        }

    # 4. Overall Verdict
    overall_ok = bool(ui_ok and process_ok and visual_ok)
    verdict = "pass" if overall_ok else "fail"
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    receipt = EvidenceReceipt(
        ok=overall_ok,
        bundle_id=bid,
        ui_verified=ui_verified,
        process_health=process_health,
        visual_health=visual_health,
        verdict=verdict,
        reasons=reasons,
        elapsed_ms=elapsed_ms,
    )
    return receipt.to_dict()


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
    bridge = BridgeClient(port=bridge_port, udid=device.udid, device_kind=device.kind)
    try:
        st = bridge.state()
        info["bridge"] = {"reachable": True, "port": bridge.port, "state": st.get("data")}
    except BridgeError:
        info["bridge"] = {"reachable": False, "port": bridge.port}
    info["ok"] = True
    return info


def format_record_stop_text(res: dict[str, Any]) -> str:
    """Format human-readable output for `iap record stop` (including optional analysis & annotation)."""
    msg = (
        f"Recording stopped: {res['path']} ({res['bytes']} bytes, "
        f"{res['duration_ms']}ms, mode={res['mode']})"
    )
    analysis = res.get("analysis")
    if isinstance(analysis, dict):
        msg += (
            f"\nAnalysis: frames={analysis['frames_analyzed']}, "
            f"transitions={analysis['transitions_count']}, "
            f"flashes={analysis['flash_count']}, "
            f"black={analysis['black_frame_count']}, "
            f"white={analysis['white_frame_count']}, "
            f"anomalies={analysis['anomalies_detected']}"
        )
    ann = res.get("annotation")
    if isinstance(ann, dict):
        if ann.get("annotated"):
            msg += (
                f"\nAnnotation: events={ann.get('events_drawn', 0)}, "
                f"blocked={ann.get('blocked_events', 0)}, "
                f"frames={ann.get('frames_annotated', 0)}/{ann.get('frames_total', 0)} "
                f"({ann.get('elapsed_ms', 0)}ms)"
            )
        elif ann.get("reason"):
            msg += f"\nAnnotation: skipped ({ann['reason']})"
    return msg


def action_record_start(
    device: DeviceInfo,
    *,
    out_path: str | None = None,
    max_size: int = 540,
    fps: int = 20,
    analyze: bool = True,
    annotate: bool = False,
    mjpeg_url: str | None = None,
    session: str | None = None,
    record_manager: Any | None = None,
) -> dict[str, Any]:
    """Start screen recording via `RecordManager` (supporting `--annotate` action overlays)."""
    mgr = record_manager if record_manager is not None else get_record_manager()
    eff_session = current_session() if session is None else (session or "").strip()
    rec_kwargs: dict[str, Any] = {
        "out_path": out_path,
        "max_size": max_size,
        "fps": fps,
        "analyze": analyze,
        "annotate": bool(annotate),
        "mjpeg_url": mjpeg_url,
    }
    if eff_session:
        rec_kwargs["session"] = eff_session
    return mgr.start_recording(device, **rec_kwargs)


def action_record_stop(
    device: DeviceInfo,
    *,
    analyze: bool | None = None,
    session: str | None = None,
    record_manager: Any | None = None,
    json_output: bool = False,
    format_result: Callable[[dict[str, Any]], str] | None = None,
) -> dict[str, Any]:
    """Stop active recording and schedule lock-free offline MP4 annotation when enabled.

    When executing inside `iap daemon` (`is_in_daemon_exec()` is True) and an annotation payload
    is present, registers `annotate_recording_mp4(payload)` via `schedule_post_exec_hook(...)` so
    re-encoding runs OUTSIDE `exec_lock` while still delivering the completed metadata to stdout.
    In `--no-daemon` mode, annotates inline and returns `res["annotation"]`.
    """
    mgr = record_manager if record_manager is not None else get_record_manager()
    eff_session = current_session() if session is None else (session or "").strip()
    stop_with_payload = getattr(mgr, "stop_recording_with_payload", None)
    if callable(stop_with_payload):
        if eff_session:
            res, ann_payload = stop_with_payload(device.udid, analyze=analyze, session=eff_session)
        else:
            res, ann_payload = stop_with_payload(device.udid, analyze=analyze)
    else:
        if eff_session:
            res = mgr.stop_recording(device.udid, analyze=analyze, session=eff_session)
        else:
            res = mgr.stop_recording(device.udid, analyze=analyze)
        ann_payload = None

    if ann_payload is not None:
        if is_in_daemon_exec() and not is_in_batch_exec():
            res["_annotation_deferred"] = True

            def _post_annotate() -> str:
                ann = annotate_recording_mp4(ann_payload)
                res.pop("_annotation_deferred", None)
                res["annotation"] = ann
                if ann.get("annotated") and ann.get("bytes"):
                    res["bytes"] = ann["bytes"]
                if format_result is not None:
                    return format_result(res)
                if json_output:
                    return json.dumps(res, ensure_ascii=False, indent=2) + "\n"
                return format_record_stop_text(res) + "\n"

            schedule_post_exec_hook(_post_annotate)
        else:
            ann = annotate_recording_mp4(ann_payload)
            res["annotation"] = ann
            if ann.get("annotated") and ann.get("bytes"):
                res["bytes"] = ann["bytes"]

    return res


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
