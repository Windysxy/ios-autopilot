"""iOS UI accessibility tree parsing, ghost-node pruning, and element caching.

Supports both:
- WebDriverAgent (WDA) XML from `/source?excluded_attributes=visible`
- AXe JSON from `axe describe-ui --minimal-keys` (or `axe serve`)
"""

from __future__ import annotations

import json
import re
import tempfile
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

from .models import Bounds, TreeSnapshot, UIElement

INTERACTIVE_ROLES = {
    "Button",
    "TextField",
    "SecureTextField",
    "SearchField",
    "Switch",
    "Toggle",
    "Slider",
    "Cell",
    "Link",
    "SegmentedControl",
    "Tab",
    "MenuItem",
    "PopUpButton",
    "CheckBox",
    "RadioButton",
    "Stepper",
    "PickerWheel",
    "Key",
    "Icon",
    "DisclosureTriangle",
}

CONTAINER_ROLES = {
    "Group",
    "ScrollArea",
    "ScrollView",
    "Other",
    "Table",
    "CollectionView",
    "LayoutArea",
}

_ROLE_PREFIX = "XCUIElementType"


def _normalize_role(raw_role: str) -> str:
    role = (raw_role or "").strip()
    if role.startswith(_ROLE_PREFIX):
        role = role[len(_ROLE_PREFIX) :]
    if role.startswith("AX"):
        role = role[2:]
    return role or "Other"


def _to_int(val: Any, default: int = 0) -> int:
    try:
        return int(round(float(val)))
    except (TypeError, ValueError):
        return default


def _to_float(val: Any, default: float | None = None) -> float | None:
    if val is None or val == "":
        return default
    try:
        return float(val)
    except (TypeError, ValueError):
        return default


def _to_bool(val: Any, default: bool = True) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        low = val.strip().lower()
        if low in ("true", "1", "yes"):
            return True
        if low in ("false", "0", "no"):
            return False
    return default


def _is_offscreen_or_ghost(bounds: Bounds, screen_w: int, screen_h: int) -> tuple[bool, bool]:
    """Return (is_offscreen, is_swiftui_ghost).

    In SwiftUI NavigationStack transitions, the pushed-out list screen frequently
    stays in the accessibility tree with a negative X coordinate (e.g. x=-104).
    """
    if bounds.width <= 0 or bounds.height <= 0:
        return True, False
    if bounds.x < -2:
        return True, True
    if screen_w > 0 and bounds.x >= screen_w:
        return True, False
    if bounds.bottom <= 0:
        return True, False
    if screen_h > 0 and bounds.y >= screen_h:
        return True, False
    return False, False


def _is_pure_layout_container(
    role: str,
    label: str,
    value: str,
    interactive: bool,
    has_children: bool,
) -> bool:
    """Detect layout wrapper nodes (e.g. UIKit Group with auto-generated AXUniqueId only)."""
    if interactive:
        return False
    if label or value:
        return False
    return role in CONTAINER_ROLES and has_children


def _is_interesting(role: str, label: str, identifier: str, value: str, interactive: bool) -> bool:
    if interactive:
        return True
    if role in ("StaticText", "Image", "Heading", "NavigationBar", "Alert", "Sheet"):
        return bool(label or value or identifier)
    if label or value or identifier:
        return True
    return False


def _node_visible_flag(attrs: dict[str, Any]) -> bool:
    """Return False if a node explicitly advertises hidden/invisible/alpha=0 metadata."""
    if "visible" in attrs and not _to_bool(attrs.get("visible"), True):
        return False
    if "isHidden" in attrs and _to_bool(attrs.get("isHidden"), False):
        return False
    if "hidden" in attrs and _to_bool(attrs.get("hidden"), False):
        return False
    for key in ("alpha", "opacity"):
        if key in attrs:
            val = _to_float(attrs.get(key))
            if val is not None and val <= 0.01:
                return False
    return True


def _detect_blind_spots(
    elements: list[UIElement],
    raw_nodes: int,
    screen_w: int,
    screen_h: int,
    interactive_only: bool = False,
    visible_static_text_count: int = 0,
) -> list[str]:
    warnings: list[str] = []
    if len(elements) == 0:
        if interactive_only and visible_static_text_count > 0:
            warnings.append(
                f"no_interactive_roles: {visible_static_text_count} visible StaticText nodes found; "
                "retry without -i (common in custom UIKit cells/sheets without .button trait)."
            )
        else:
            warnings.append("opaque_ui_surface: accessibility tree returned 0 visible elements; use `iap snap --som`.")
        return warnings

    if len(elements) <= 2 and raw_nodes <= 6 and not (interactive_only and visible_static_text_count >= 3):
        warnings.append(
            "opaque_ui_surface: very few semantic elements found (possible game/WebView/canvas); "
            "consider `iap observe` or `iap snap --som`."
        )
        return warnings

    if screen_w > 0 and screen_h > 0:
        screen_area = screen_w * screen_h
        large_opaque = [
            el
            for el in elements
            if el.role in ("WebView", "Map")
            and el.bounds
            and (el.bounds.width * el.bounds.height) >= 0.55 * screen_area
        ]
        if large_opaque and len(elements) < 8:
            warnings.append("partial_opaque_ui: large WebView/Map surface detected with sparse semantic nodes.")
    return warnings


def _window_metrics(
    els: list[UIElement],
    win_frame: Bounds | None,
    screen_area: int,
) -> dict[str, Any]:
    vis = [el for el in els if el.visible] or els
    interactive_count = sum(1 for el in vis if el.interactive)
    has_modal_role = any(
        el.role in ("Alert", "Sheet", "Dialog", "PopUpButton", "Keyboard")
        for el in vis
    )
    elements_area = 0
    for el in vis:
        if el.bounds and el.bounds.width > 0 and el.bounds.height > 0:
            area = el.bounds.width * el.bounds.height
            if screen_area > 0:
                area = min(area, screen_area)
            elements_area += area
    win_area = (
        win_frame.width * win_frame.height
        if win_frame and win_frame.width > 0 and win_frame.height > 0
        else 0
    )
    return {
        "count": len(vis),
        "interactive": interactive_count,
        "has_modal_role": has_modal_role,
        "elements_area": elements_area,
        "win_area": win_area,
    }


def _select_top_window_id(
    candidates: list[UIElement],
    window_ids: list[int],
    screen_width: int = 0,
    screen_height: int = 0,
    window_frames: dict[int, Bounds] | None = None,
) -> int:
    """Pick the frontmost substantive Window, skipping thin floating debug/HUD overlays."""
    frames = window_frames or {}
    screen_area = screen_width * screen_height if screen_width > 0 and screen_height > 0 else 0
    if screen_area <= 0 and frames:
        screen_area = max((f.width * f.height for f in frames.values() if f.width > 0 and f.height > 0), default=0)

    by_win: dict[int, list[UIElement]] = {wid: [] for wid in window_ids}
    for el in candidates:
        if el.window_index in by_win:
            by_win[el.window_index].append(el)

    metrics = {
        wid: _window_metrics(by_win[wid], frames.get(wid), screen_area)
        for wid in window_ids
    }

    for wid in reversed(window_ids):
        lower = [w for w in window_ids if w < wid]
        if not lower:
            return wid
        m = metrics[wid]
        if m["has_modal_role"]:
            return wid

        max_lower_count = max(metrics[lw]["count"] for lw in lower)
        max_lower_interactive = max(metrics[lw]["interactive"] for lw in lower)
        max_lower_el_area = max(metrics[lw]["elements_area"] for lw in lower)
        max_lower_win_area = max(metrics[lw]["win_area"] for lw in lower)

        # 1. Small floating UIWindow frame (FPS pill, debug badge bar, status bar)
        is_small_frame_overlay = (
            screen_area > 0
            and 0 < m["win_area"] < 0.15 * screen_area
            and (
                max_lower_win_area >= 0.30 * screen_area
                or max_lower_interactive > m["interactive"]
                or max_lower_count > m["count"]
            )
        )
        # 2. Pure non-interactive HUD/badge overlay with <= 3 elements
        is_noninteractive_hud = (
            m["interactive"] == 0
            and m["count"] <= 3
            and (max_lower_interactive > 0 or max_lower_count > m["count"])
        )
        # 3. Transparent full-screen debug window holding only 1-2 tiny floating widgets (< 2.5% screen area)
        is_tiny_floating_widget = (
            m["count"] <= 2
            and screen_area > 0
            and m["elements_area"] < 0.025 * screen_area
            and (
                max_lower_count >= 4
                or (max_lower_interactive >= 2 and max_lower_el_area >= 0.04 * screen_area)
            )
        )

        if is_small_frame_overlay or is_noninteractive_hud or is_tiny_floating_widget:
            continue
        return wid

    return window_ids[-1]


def _finalize_elements(
    candidates: list[UIElement],
    top_window: bool,
    max_elements: int,
    screen_width: int = 0,
    screen_height: int = 0,
    window_frames: dict[int, Bounds] | None = None,
) -> tuple[list[UIElement], int, bool, int]:
    """Apply optional --top-window filtering, visibility sorting, truncation, and 1-based indexing."""
    window_ids = sorted({el.window_index for el in candidates})
    window_count = max(1, len(window_ids))

    filtered = candidates
    if top_window and len(window_ids) > 1:
        top_wid = _select_top_window_id(
            candidates,
            window_ids,
            screen_width=screen_width,
            screen_height=screen_height,
            window_frames=window_frames,
        )
        filtered = [el for el in candidates if el.window_index == top_wid]

    # Prefer explicitly visible elements ahead of hidden/alpha=0 ones while preserving relative order
    filtered.sort(key=lambda el: (0 if el.visible else 1))

    total_visible = len(filtered)
    truncated = False
    if max_elements > 0 and total_visible > max_elements:
        filtered = filtered[:max_elements]
        truncated = True

    for idx, el in enumerate(filtered, start=1):
        el.index = idx

    return filtered, total_visible, truncated, window_count


def parse_wda_xml(
    xml_text: str,
    udid: str,
    screen_width: int = 0,
    screen_height: int = 0,
    interactive_only: bool = False,
    include_offscreen: bool = False,
    include_containers: bool = False,
    top_window: bool = False,
    max_elements: int = 120,
    backend: str = "wda",
    elapsed_ms: float = 0.0,
) -> TreeSnapshot:
    """Parse WDA `/source?excluded_attributes=visible` XML into a pruned TreeSnapshot."""
    if not xml_text or not xml_text.strip():
        return TreeSnapshot(
            udid=udid,
            backend=backend,
            screen_width=screen_width,
            screen_height=screen_height,
            warnings=["empty_tree: WDA returned an empty XML document."],
            elapsed_ms=elapsed_ms,
        )

    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as exc:
        return TreeSnapshot(
            udid=udid,
            backend=backend,
            screen_width=screen_width,
            screen_height=screen_height,
            warnings=[f"xml_parse_error: {exc}"],
            elapsed_ms=elapsed_ms,
        )

    app_node = root if root.tag.endswith("Application") else root.find(".//XCUIElementTypeApplication")
    if app_node is not None:
        if screen_width <= 0:
            screen_width = _to_int(app_node.attrib.get("width"), 0)
        if screen_height <= 0:
            screen_height = _to_int(app_node.attrib.get("height"), 0)

    candidates: list[UIElement] = []
    seen_keys: set[tuple[int, str, str, int, int, int, int]] = set()
    total_raw = 0
    ghost_count = 0
    visible_static_text_count = 0
    next_window_idx = 0
    window_frames: dict[int, Bounds] = {}

    def _walk(node: ET.Element, current_window: int) -> None:
        nonlocal total_raw, ghost_count, visible_static_text_count, next_window_idx
        total_raw += 1
        role = _normalize_role(node.tag)

        win_idx = current_window
        if role == "Window":
            next_window_idx += 1
            win_idx = next_window_idx
            window_frames[win_idx] = Bounds(
                x=_to_int(node.attrib.get("x"), 0),
                y=_to_int(node.attrib.get("y"), 0),
                width=_to_int(node.attrib.get("width"), 0),
                height=_to_int(node.attrib.get("height"), 0),
            )
            for child in node:
                _walk(child, win_idx)
            return

        if role in ("AppiumAUT", "Application"):
            for child in node:
                _walk(child, win_idx)
            return

        x = _to_int(node.attrib.get("x"), 0)
        y = _to_int(node.attrib.get("y"), 0)
        w = _to_int(node.attrib.get("width"), 0)
        h = _to_int(node.attrib.get("height"), 0)
        bounds = Bounds(x=x, y=y, width=w, height=h)

        offscreen, is_ghost = _is_offscreen_or_ghost(bounds, screen_width, screen_height)
        if is_ghost:
            ghost_count += 1

        visible = _node_visible_flag(node.attrib)
        enabled = _to_bool(node.attrib.get("enabled"), True)
        accessible = _to_bool(node.attrib.get("accessible"), False)
        label = (node.attrib.get("label") or "").strip()
        name = (node.attrib.get("name") or "").strip()
        value = (node.attrib.get("value") or "").strip()

        identifier = name if name and name != label else ""
        if not label and name:
            label = name

        interactive = role in INTERACTIVE_ROLES or (accessible and role not in ("StaticText", "Other", "Group"))
        has_children = len(node) > 0

        if not offscreen and visible and role == "StaticText" and (label or value):
            visible_static_text_count += 1

        skip = False
        if offscreen and not include_offscreen:
            skip = True
        elif not visible and not include_offscreen:
            skip = True
        elif not include_containers and _is_pure_layout_container(role, label, value, interactive, has_children):
            skip = True
        elif role in ("ScrollView", "Table", "CollectionView", "LayoutArea") and not include_containers:
            skip = True
        elif interactive_only and not interactive:
            skip = True
        elif not _is_interesting(role, label, identifier, value, interactive):
            skip = True

        if not skip:
            dedup_key = (win_idx, role, label or value or identifier, x, y, w, h)
            if dedup_key not in seen_keys:
                seen_keys.add(dedup_key)
                candidates.append(
                    UIElement(
                        index=0,
                        role=role,
                        label=label,
                        identifier=identifier,
                        value=value if value != label else "",
                        bounds=bounds,
                        enabled=enabled,
                        interactive=interactive,
                        window_index=win_idx,
                        visible=visible,
                    )
                )

        for child in node:
            _walk(child, win_idx)

    _walk(root, 0)

    elements, total_visible, truncated, window_count = _finalize_elements(
        candidates,
        top_window=top_window,
        max_elements=max_elements,
        screen_width=screen_width,
        screen_height=screen_height,
        window_frames=window_frames,
    )
    warnings = _detect_blind_spots(
        elements,
        total_raw,
        screen_width,
        screen_height,
        interactive_only=interactive_only,
        visible_static_text_count=visible_static_text_count,
    )
    return TreeSnapshot(
        udid=udid,
        backend=backend,
        screen_width=screen_width,
        screen_height=screen_height,
        elements=elements,
        total_raw_nodes=total_raw,
        total_visible_elements=total_visible,
        truncated=truncated,
        ghost_nodes_filtered=ghost_count,
        window_count=max(window_count, next_window_idx or 1),
        visible_static_text_count=visible_static_text_count,
        warnings=warnings,
        elapsed_ms=elapsed_ms,
    )


def _extract_axe_nodes(raw_data: Any) -> list[dict[str, Any]]:
    """Unwrap various AXe JSON response shapes into a list of root node dicts."""
    if isinstance(raw_data, list):
        return [n for n in raw_data if isinstance(n, dict)]
    if isinstance(raw_data, dict):
        data = raw_data.get("data")
        if isinstance(data, dict):
            res = data.get("result")
            if isinstance(res, list):
                return [n for n in res if isinstance(n, dict)]
            if isinstance(res, dict):
                return [res]
        if isinstance(raw_data.get("result"), list):
            return [n for n in raw_data["result"] if isinstance(n, dict)]
        if "frame" in raw_data or "children" in raw_data or "type" in raw_data:
            return [raw_data]
    return []


def parse_axe_json(
    raw_data: Any,
    udid: str,
    screen_width: int = 0,
    screen_height: int = 0,
    interactive_only: bool = False,
    include_offscreen: bool = False,
    include_containers: bool = False,
    top_window: bool = False,
    max_elements: int = 120,
    backend: str = "simulator",
    elapsed_ms: float = 0.0,
) -> TreeSnapshot:
    """Parse AXe `describe-ui` JSON into a pruned TreeSnapshot."""
    if isinstance(raw_data, str):
        raw_data = json.loads(raw_data)

    roots = _extract_axe_nodes(raw_data)
    if not roots:
        return TreeSnapshot(
            udid=udid,
            backend=backend,
            screen_width=screen_width,
            screen_height=screen_height,
            warnings=["empty_tree: AXe returned no accessibility nodes."],
            elapsed_ms=elapsed_ms,
        )

    for r in roots:
        frame = r.get("frame") or {}
        if screen_width <= 0:
            screen_width = _to_int(frame.get("width"), 0)
        if screen_height <= 0:
            screen_height = _to_int(frame.get("height"), 0)
        if screen_width > 0 and screen_height > 0:
            break

    candidates: list[UIElement] = []
    seen_keys: set[tuple[int, str, str, int, int, int, int]] = set()
    total_raw = 0
    ghost_count = 0
    visible_static_text_count = 0
    next_window_idx = 0
    window_frames: dict[int, Bounds] = {}

    # Iterative DFS carrying (node, window_index)
    stack: list[tuple[dict[str, Any], int]] = [(r, 0) for r in reversed(roots)]
    while stack:
        node, cur_win = stack.pop()
        total_raw += 1

        role = _normalize_role(str(node.get("type") or node.get("role") or "Other"))
        children_raw = node.get("children")
        children = [c for c in children_raw if isinstance(c, dict)] if isinstance(children_raw, list) else []

        win_idx = cur_win
        if role == "Window":
            next_window_idx += 1
            win_idx = next_window_idx
            wframe = node.get("frame") or {}
            window_frames[win_idx] = Bounds(
                x=_to_int(wframe.get("x"), 0),
                y=_to_int(wframe.get("y"), 0),
                width=_to_int(wframe.get("width"), 0),
                height=_to_int(wframe.get("height"), 0),
            )

        if children:
            for child in reversed(children):
                stack.append((child, win_idx))

        if role in ("Application", "Window"):
            continue

        frame = node.get("frame") or {}
        bounds = Bounds(
            x=_to_int(frame.get("x"), 0),
            y=_to_int(frame.get("y"), 0),
            width=_to_int(frame.get("width"), 0),
            height=_to_int(frame.get("height"), 0),
        )

        offscreen, is_ghost = _is_offscreen_or_ghost(bounds, screen_width, screen_height)
        if is_ghost:
            ghost_count += 1

        visible = _node_visible_flag(node)
        label = str(node.get("AXLabel") or node.get("title") or node.get("label") or "").strip()
        identifier = str(node.get("AXUniqueId") or node.get("identifier") or "").strip()
        value = str(node.get("AXValue") or node.get("value") or "").strip()
        enabled = _to_bool(node.get("enabled"), True)
        traits = str(node.get("traits") or "").strip()

        interactive = role in INTERACTIVE_ROLES or "button" in traits.lower()

        if not offscreen and visible and role == "StaticText" and (label or value):
            visible_static_text_count += 1

        if offscreen and not include_offscreen:
            continue
        if not visible and not include_offscreen:
            continue
        if not include_containers and _is_pure_layout_container(role, label, value, interactive, bool(children)):
            continue
        if interactive_only and not interactive:
            continue
        if not _is_interesting(role, label, identifier, value, interactive):
            continue

        dedup_key = (win_idx, role, label or value or identifier, bounds.x, bounds.y, bounds.width, bounds.height)
        if dedup_key in seen_keys:
            continue
        seen_keys.add(dedup_key)

        candidates.append(
            UIElement(
                index=0,
                role=role,
                label=label,
                identifier=identifier,
                value=value if value != label else "",
                bounds=bounds,
                enabled=enabled,
                interactive=interactive,
                traits=traits,
                window_index=win_idx,
                visible=visible,
            )
        )

    elements, total_visible, truncated, window_count = _finalize_elements(
        candidates,
        top_window=top_window,
        max_elements=max_elements,
        screen_width=screen_width,
        screen_height=screen_height,
        window_frames=window_frames,
    )
    warnings = _detect_blind_spots(
        elements,
        total_raw,
        screen_width,
        screen_height,
        interactive_only=interactive_only,
        visible_static_text_count=visible_static_text_count,
    )
    return TreeSnapshot(
        udid=udid,
        backend=backend,
        screen_width=screen_width,
        screen_height=screen_height,
        elements=elements,
        total_raw_nodes=total_raw,
        total_visible_elements=total_visible,
        truncated=truncated,
        ghost_nodes_filtered=ghost_count,
        window_count=max(window_count, next_window_idx or 1),
        visible_static_text_count=visible_static_text_count,
        warnings=warnings,
        elapsed_ms=elapsed_ms,
    )


def format_tree_text(snapshot: TreeSnapshot) -> str:
    """Format a TreeSnapshot into compact, LLM-friendly numbered lines."""
    trunc_part = (
        f", truncated: showing {len(snapshot.elements)} of {snapshot.total_visible_elements}"
        if snapshot.truncated
        else ""
    )
    win_part = f", windows={snapshot.window_count}" if snapshot.window_count > 1 else ""
    lines: list[str] = [
        f"# UI Tree ({snapshot.backend}) {snapshot.screen_width}x{snapshot.screen_height}pt | "
        f"{len(snapshot.elements)} elements (raw={snapshot.total_raw_nodes}, ghosts_filtered={snapshot.ghost_nodes_filtered}"
        f"{win_part}{trunc_part}) in {snapshot.elapsed_ms:.0f}ms"
    ]
    for w in snapshot.warnings:
        lines.append(f"! {w}")

    show_win = snapshot.window_count > 1
    for el in snapshot.elements:
        parts = [f"[{el.index}]"]
        if show_win and el.window_index > 0:
            parts.append(f"[w{el.window_index}]")
        parts.append(el.role)
        if el.label:
            parts.append(f"'{el.label}'")
        if el.identifier:
            parts.append(f"id={el.identifier}")
        if el.value:
            parts.append(f"val='{el.value}'")
        if not el.enabled:
            parts.append("disabled")
        if not el.visible:
            parts.append("hidden")
        if el.bounds:
            cx, cy = el.bounds.center
            parts.append(f"@({cx},{cy}) [{el.bounds.x},{el.bounds.y},{el.bounds.width}x{el.bounds.height}]")
        lines.append(" ".join(parts))
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Per-UDID element index cache (written ONLY by explicit tree/observe/snap --som)
# ---------------------------------------------------------------------------

def _cache_path(udid: str) -> Path:
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", udid or "default")
    cache_dir = Path(tempfile.gettempdir()) / "ios-autopilot-cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    return cache_dir / f"{safe}.json"


def save_element_cache(snapshot: TreeSnapshot, mode: str = "full") -> None:
    try:
        payload = snapshot.to_dict()
        payload["cached_at"] = time.time()
        payload["mode"] = mode
        _cache_path(snapshot.udid).write_text(
            json.dumps(payload, ensure_ascii=False),
            encoding="utf-8",
        )
    except OSError:
        pass


def load_element_cache(udid: str) -> dict[str, Any] | None:
    path = _cache_path(udid)
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        cached_at = data.get("cached_at")
        if isinstance(cached_at, (int, float)):
            data["age_sec"] = round(max(0.0, time.time() - cached_at), 1)
        else:
            data["age_sec"] = None
        return data
    except (OSError, json.JSONDecodeError):
        return None
