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
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import device as _device_mod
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

SYSTEM_OPAQUE_ROLES = {
    "Alert",
    "Sheet",
    "Dialog",
    "Popover",
    "Keyboard",
    "NavigationBar",
    "TabBar",
    "Toolbar",
}

SUBSTANTIVE_CONTENT_ROLES = {
    "ScrollView",
    "ScrollArea",
    "CollectionView",
    "Table",
    "List",
    "WebView",
    "Map",
}

_ROLE_PREFIX = "XCUIElementType"
_BUNDLE_ID_RE = re.compile(r"^[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)+$")
_OPAQUE_SURFACE_RE = re.compile(
    r"(mtkview|skview|scnview|cametallayer|flutterview|semanticsobjectcontainer|canvas)",
    re.IGNORECASE,
)


@dataclass
class _TreeNode:
    """Internal hierarchical node for intra-window Z-order occlusion & surface analysis."""

    node_id: int
    role: str
    bounds: Bounds
    label: str = ""
    identifier: str = ""
    value: str = ""
    enabled: bool = True
    interactive: bool = False
    traits: str = ""
    window_index: int = 0
    visible: bool = True
    offscreen: bool = False
    is_ghost: bool = False
    is_modal: bool = False
    is_window: bool = False
    is_app_wrapper: bool = False
    occluded: bool = False
    children: list[_TreeNode] = field(default_factory=list)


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


def _node_modal_flag(attrs: dict[str, Any]) -> bool:
    """Return True if a node explicitly advertises modal semantics."""
    for key in ("isModal", "accessibilityViewIsModal", "AXModal"):
        if key in attrs and _to_bool(attrs.get(key), False):
            return True
    return False


def _is_bundle_id_like(val: str) -> bool:
    s = (val or "").strip()
    return bool(s and _BUNDLE_ID_RE.match(s))


def _extract_wda_bundle_id(app_node: ET.Element | None) -> str | None:
    """Extract foreground bundle ID from WDA root/active Application element (0 extra calls)."""
    if app_node is None:
        return None
    for key in ("bundleId", "bundle_id", "bundleIdentifier"):
        val = (app_node.attrib.get(key) or "").strip()
        if val:
            return val
    for key in ("name", "identifier"):
        val = (app_node.attrib.get(key) or "").strip()
        if _is_bundle_id_like(val):
            return val
    return None


def _extract_axe_bundle_id(roots: list[dict[str, Any]], udid: str | None = None) -> str | None:
    """Extract foreground bundle ID from AXe root Application node if present."""
    ordered = sorted(
        roots,
        key=lambda r: 0 if _normalize_role(str(r.get("type") or r.get("role") or "")) == "Application" else 1,
    )
    for node in ordered:
        role = _normalize_role(str(node.get("type") or node.get("role") or ""))
        for key in ("bundleId", "bundle_id", "bundleIdentifier"):
            val = str(node.get(key) or "").strip()
            if val:
                return val
        if role == "Application":
            uid = str(node.get("AXUniqueId") or "").strip()
            if uid:
                return uid

    if udid:
        for node in ordered:
            role = _normalize_role(str(node.get("type") or node.get("role") or ""))
            if role != "Application":
                continue
            raw_pid = node.get("pid")
            if isinstance(raw_pid, int) and not isinstance(raw_pid, bool) and raw_pid > 0:
                resolved = _device_mod.sim_pid_to_bundle_id(udid, raw_pid)
                if resolved:
                    return resolved
    return None


def _effective_opaque_rect(
    bounds: Bounds,
    inset: float = 2.0,
) -> tuple[float, float, float, float] | None:
    """Inset an opaque rect by 2pt on all 4 sides to avoid edge-touching false culls."""
    x1 = bounds.x + inset
    y1 = bounds.y + inset
    x2 = bounds.right - inset
    y2 = bounds.bottom - inset
    if x2 <= x1 or y2 <= y1:
        return None
    return (x1, y1, x2, y2)


def _bounds_iou(a: Bounds, b: Bounds) -> float:
    """Compute Intersection-over-Union of two Bounds rectangles."""
    ix1 = max(a.x, b.x)
    iy1 = max(a.y, b.y)
    ix2 = min(a.right, b.right)
    iy2 = min(a.bottom, b.bottom)
    if ix2 <= ix1 or iy2 <= iy1:
        return 0.0
    inter = (ix2 - ix1) * (iy2 - iy1)
    area_a = max(0, a.width) * max(0, a.height)
    area_b = max(0, b.width) * max(0, b.height)
    union = area_a + area_b - inter
    return (inter / union) if union > 0 else 0.0


def _has_substantive_content(node: _TreeNode, screen_area: float) -> bool:
    """Layer 2 content density check to distinguish real full-screen pages from transparent overlays."""
    # (a) Substantive content container with area >= 40% screen_area, OR
    # (b) Independent NavigationBar descendant.
    stack: list[tuple[_TreeNode, bool]] = [(node, True)]
    while stack:
        cur, is_self = stack.pop()
        if not cur.visible or cur.offscreen:
            continue
        if not is_self and cur.role == "NavigationBar" and cur.bounds.width > 0 and cur.bounds.height > 0:
            return True
        if cur.role in SUBSTANTIVE_CONTENT_ROLES and cur.bounds.width > 0 and cur.bounds.height > 0:
            if (cur.bounds.width * cur.bounds.height) >= 0.40 * screen_area:
                return True
        for ch in cur.children:
            stack.append((ch, False))

    # (c) Direct meaningful child elements whose summed bounded area >= 35% screen_area.
    direct_area = 0.0
    for ch in node.children:
        if not ch.visible or ch.offscreen or ch.bounds.width <= 0 or ch.bounds.height <= 0:
            continue
        if _is_pure_layout_container(ch.role, ch.label, ch.value, ch.interactive, bool(ch.children)):
            continue
        # Exclude unlabeled empty layout wrappers / Spacers in transparent SwiftUI overlays
        if ch.role in CONTAINER_ROLES and not ch.interactive and not (ch.label or ch.value or ch.identifier):
            continue
        ix1 = max(node.bounds.x, ch.bounds.x)
        iy1 = max(node.bounds.y, ch.bounds.y)
        ix2 = min(node.bounds.right, ch.bounds.right)
        iy2 = min(node.bounds.bottom, ch.bounds.bottom)
        if ix2 > ix1 and iy2 > iy1:
            direct_area += (ix2 - ix1) * (iy2 - iy1)
    return direct_area >= 0.35 * screen_area


def _is_opaque_occluder(
    node: _TreeNode,
    siblings: list[_TreeNode],
    my_idx: int,
    screen_area: float,
) -> bool:
    """Two-layer zero-false-positive occluder classification (R1-4 & R2-1)."""
    if not node.visible or node.offscreen or node.bounds.width <= 0 or node.bounds.height <= 0:
        return False

    # Layer 1: Deterministic system opaque roles or explicit modal attribute
    if node.role in SYSTEM_OPAQUE_ROLES or node.is_modal:
        return True

    # Layer 2: Strict full-screen pushed/cover page
    if screen_area <= 0:
        return False
    node_area = node.bounds.width * node.bounds.height
    if node_area < 0.80 * screen_area:
        return False

    # Must have a lower-Z sibling container under the same parent with IoU >= 0.75
    has_stacked_lower_sibling = False
    for sib in siblings[:my_idx]:
        if not sib.visible or sib.offscreen or sib.bounds.width <= 0 or sib.bounds.height <= 0:
            continue
        if not (sib.children or sib.role in CONTAINER_ROLES or sib.role in SUBSTANTIVE_CONTENT_ROLES):
            continue
        if _bounds_iou(node.bounds, sib.bounds) >= 0.75:
            has_stacked_lower_sibling = True
            break
    if not has_stacked_lower_sibling:
        return False

    return _has_substantive_content(node, screen_area)


def _prune_intra_window_occluded(
    roots: list[_TreeNode],
    screen_width: int,
    screen_height: int,
    window_frames: dict[int, Bounds] | None = None,
) -> int:
    """Reverse post-order Z-order occlusion pruning per window.

    Invariant:
    - Siblings are ordered back-to-front; we traverse in reverse (highest Z first).
    - Each node's entire subtree is visited BEFORE registering the node's own
      opaque rect into `occluders`, so containers never occlude their own children.
    - Marks occluded lower-Z nodes with `node.occluded = True` and returns the count.
    """
    screen_area = float(screen_width * screen_height) if screen_width > 0 and screen_height > 0 else 0.0
    if screen_area <= 0 and window_frames:
        screen_area = float(
            max((f.width * f.height for f in window_frames.values() if f.width > 0 and f.height > 0), default=0)
        )

    pruned_count = 0

    def _visit(
        node: _TreeNode,
        siblings: list[_TreeNode],
        my_idx: int,
        occluders: list[tuple[float, float, float, float]],
    ) -> None:
        nonlocal pruned_count

        if node.is_window:
            win_occluders: list[tuple[float, float, float, float]] = []
            for idx in range(len(node.children) - 1, -1, -1):
                _visit(node.children[idx], node.children, idx, win_occluders)
            return

        if node.is_app_wrapper:
            for idx in range(len(node.children) - 1, -1, -1):
                _visit(node.children[idx], node.children, idx, occluders)
            return

        # 1. Test this node's center against higher-Z registered occluders
        if occluders and node.bounds.width > 0 and node.bounds.height > 0:
            cx, cy = node.bounds.center
            for ox1, oy1, ox2, oy2 in occluders:
                if ox1 <= cx <= ox2 and oy1 <= cy <= oy2:
                    node.occluded = True
                    pruned_count += 1
                    break

        # 2. Visit entire subtree FIRST (highest-Z child to lowest-Z child)
        for idx in range(len(node.children) - 1, -1, -1):
            _visit(node.children[idx], node.children, idx, occluders)

        # 3. ONLY AFTER subtree: register this node's opaque rect if it qualifies
        if _is_opaque_occluder(node, siblings, my_idx, screen_area):
            rect = _effective_opaque_rect(node.bounds)
            if rect is not None:
                occluders.append(rect)

    root_occluders: list[tuple[float, float, float, float]] = []
    for idx in range(len(roots) - 1, -1, -1):
        _visit(roots[idx], roots, idx, root_occluders)

    return pruned_count


def _is_opaque_surface_candidate(role: str, identifier: str, label: str) -> bool:
    """Detect self-drawn or hybrid surface nodes (WebView, Map, Metal/SpriteKit/Flutter/Canvas)."""
    if role in ("WebView", "Map"):
        return True
    for text in (role, identifier, label):
        if text and _OPAQUE_SURFACE_RE.search(text):
            return True
    return False


def _surface_uncovered_ratio(
    surface_bounds: Bounds,
    cover_bounds: list[Bounds],
    screen_w: int,
    screen_h: int,
) -> float:
    """Compute uncovered ratio of a surface on a 16x16 spatial coverage grid (256 cells)."""
    sx1 = float(max(0, surface_bounds.x)) if screen_w > 0 else float(surface_bounds.x)
    sy1 = float(max(0, surface_bounds.y)) if screen_h > 0 else float(surface_bounds.y)
    sx2 = float(min(screen_w, surface_bounds.right)) if screen_w > 0 else float(surface_bounds.right)
    sy2 = float(min(screen_h, surface_bounds.bottom)) if screen_h > 0 else float(surface_bounds.bottom)
    if sx2 <= sx1 or sy2 <= sy1:
        return 0.0

    gw = (sx2 - sx1) / 16.0
    gh = (sy2 - sy1) / 16.0
    covered = [False] * 256

    for b in cover_bounds:
        ix1 = max(sx1, float(b.x))
        iy1 = max(sy1, float(b.y))
        ix2 = min(sx2, float(b.right))
        iy2 = min(sy2, float(b.bottom))
        if ix2 <= ix1 or iy2 <= iy1:
            continue
        c0 = max(0, min(15, int((ix1 - sx1) / gw)))
        c1 = max(0, min(15, int((ix2 - sx1 - 1e-9) / gw)))
        r0 = max(0, min(15, int((iy1 - sy1) / gh)))
        r1 = max(0, min(15, int((iy2 - sy1 - 1e-9) / gh)))
        for r in range(r0, r1 + 1):
            base = r * 16
            for c in range(c0, c1 + 1):
                covered[base + c] = True

    covered_cells = sum(covered)
    return (256 - covered_cells) / 256.0


def _detect_blind_spots(
    elements: list[UIElement],
    raw_nodes: int,
    screen_w: int,
    screen_h: int,
    interactive_only: bool = False,
    visible_static_text_count: int = 0,
    surface_nodes: list[tuple[int, str, str, str, Bounds]] | None = None,
    coverage_nodes: list[tuple[int, str, bool, str, str, str, Bounds]] | None = None,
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

    # 16x16 spatial coverage blind-spot grid for large self-drawn/hybrid surfaces
    evaluated_large_surface = False
    if screen_w > 0 and screen_h > 0:
        screen_area = screen_w * screen_h
        surfaces: list[tuple[int, str, str, str, Bounds]] = []
        if surface_nodes is not None:
            surfaces = list(surface_nodes)
        else:
            for idx, el in enumerate(elements):
                if (
                    el.visible
                    and el.bounds
                    and (el.bounds.width * el.bounds.height) >= 0.35 * screen_area
                    and _is_opaque_surface_candidate(el.role, el.identifier, el.label)
                ):
                    surfaces.append((idx, el.role, el.identifier, el.label, el.bounds))

        cov_pool: list[tuple[int, str, bool, str, str, str, Bounds]]
        if coverage_nodes is not None:
            cov_pool = coverage_nodes
        else:
            cov_pool = [
                (idx, el.role, el.interactive, el.label, el.identifier, el.value, el.bounds)
                for idx, el in enumerate(elements)
                if el.visible and el.bounds and el.bounds.width > 0 and el.bounds.height > 0
            ]

        seen_surface_rects: set[tuple[int, int, int, int]] = set()
        for surf_id, s_role, s_ident, s_label, s_bounds in surfaces:
            if (s_bounds.width * s_bounds.height) < 0.35 * screen_area:
                continue
            rect_key = (s_bounds.x, s_bounds.y, s_bounds.width, s_bounds.height)
            if rect_key in seen_surface_rects:
                continue
            seen_surface_rects.add(rect_key)
            evaluated_large_surface = True

            cover_bounds: list[Bounds] = []
            for cid, c_role, c_inter, c_label, c_ident, c_val, c_bounds in cov_pool:
                if cid == surf_id:
                    continue
                if not (c_inter or c_label or c_val):
                    continue
                # Exclude enclosing/duplicate surface wrappers from counting as coverage
                if (
                    not c_inter
                    and _bounds_iou(c_bounds, s_bounds) >= 0.95
                    and (c_role in CONTAINER_ROLES or _is_opaque_surface_candidate(c_role, c_ident, c_label))
                ):
                    continue
                cover_bounds.append(c_bounds)

            uncovered_ratio = _surface_uncovered_ratio(s_bounds, cover_bounds, screen_w, screen_h)
            if uncovered_ratio >= 0.45:
                surf_name = s_ident or s_label or s_role
                if s_role not in surf_name:
                    surf_desc = f"{s_role}({surf_name})" if surf_name != s_role else s_role
                else:
                    surf_desc = surf_name
                warnings.append(
                    f"opaque_ui_surface: {surf_desc} has {uncovered_ratio * 100:.0f}% uncovered area "
                    "(16x16 grid); consider `iap observe` or `iap snap --som`."
                )

    if (
        not evaluated_large_surface
        and len(elements) <= 2
        and raw_nodes <= 6
        and not (interactive_only and visible_static_text_count >= 3)
    ):
        warnings.append(
            "opaque_ui_surface: very few semantic elements found (possible game/WebView/canvas); "
            "consider `iap observe` or `iap snap --som`."
        )

    # Detect screens with >= 3 interactive unlabeled icon buttons
    unlabeled_buttons = [
        el
        for el in elements
        if el.interactive
        and el.role == "Button"
        and not el.label
        and not el.identifier
        and not el.value
    ]
    if len(unlabeled_buttons) >= 3:
        warnings.append(
            f"unlabeled_icons_only: {len(unlabeled_buttons)} interactive Button elements have empty "
            "label/identifier/value; consider `iap snap --som`."
        )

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


def _collect_tree_outputs(
    tree_roots: list[_TreeNode],
    *,
    interactive_only: bool,
    include_offscreen: bool,
    include_containers: bool,
    skip_scroll_containers: bool,
) -> tuple[
    list[UIElement],
    int,
    list[tuple[int, int, str, str, str, Bounds]],
    list[tuple[int, int, str, bool, str, str, str, Bounds]],
]:
    """Forward DFS over occlusion-pruned _TreeNode hierarchy to emit UIElements and surface metadata."""
    candidates: list[UIElement] = []
    seen_keys: set[tuple[int, str, str, int, int, int, int]] = set()
    visible_static_text_count = 0
    raw_surfaces: list[tuple[int, int, str, str, str, Bounds]] = []
    raw_coverage: list[tuple[int, int, str, bool, str, str, str, Bounds]] = []

    stack: list[_TreeNode] = list(reversed(tree_roots))
    while stack:
        node = stack.pop()
        if node.children:
            for ch in reversed(node.children):
                stack.append(ch)

        if node.is_app_wrapper or node.is_window:
            continue

        if node.occluded:
            continue

        if not node.offscreen and node.visible:
            if node.role == "StaticText" and (node.label or node.value):
                visible_static_text_count += 1
            if node.bounds.width > 0 and node.bounds.height > 0:
                if _is_opaque_surface_candidate(node.role, node.identifier, node.label):
                    raw_surfaces.append(
                        (node.node_id, node.window_index, node.role, node.identifier, node.label, node.bounds)
                    )
                if node.interactive or node.label or node.value:
                    raw_coverage.append(
                        (
                            node.node_id,
                            node.window_index,
                            node.role,
                            node.interactive,
                            node.label,
                            node.identifier,
                            node.value,
                            node.bounds,
                        )
                    )

        skip = False
        if node.offscreen and not include_offscreen:
            skip = True
        elif not node.visible and not include_offscreen:
            skip = True
        elif not include_containers and _is_pure_layout_container(
            node.role, node.label, node.value, node.interactive, bool(node.children)
        ):
            skip = True
        elif (
            skip_scroll_containers
            and node.role in ("ScrollView", "Table", "CollectionView", "LayoutArea")
            and not include_containers
        ):
            skip = True
        elif interactive_only and not node.interactive:
            skip = True
        elif not _is_interesting(node.role, node.label, node.identifier, node.value, node.interactive):
            skip = True

        if not skip:
            b = node.bounds
            dedup_key = (
                node.window_index,
                node.role,
                node.label or node.value or node.identifier,
                b.x,
                b.y,
                b.width,
                b.height,
            )
            if dedup_key not in seen_keys:
                seen_keys.add(dedup_key)
                candidates.append(
                    UIElement(
                        index=0,
                        role=node.role,
                        label=node.label,
                        identifier=node.identifier,
                        value=node.value if node.value != node.label else "",
                        bounds=b,
                        enabled=node.enabled,
                        interactive=node.interactive,
                        traits=node.traits,
                        window_index=node.window_index,
                        visible=node.visible,
                    )
                )

    return candidates, visible_static_text_count, raw_surfaces, raw_coverage


def _filter_surface_inputs_by_window(
    raw_surfaces: list[tuple[int, int, str, str, str, Bounds]],
    raw_coverage: list[tuple[int, int, str, bool, str, str, str, Bounds]],
    active_window: int | None,
) -> tuple[
    list[tuple[int, str, str, str, Bounds]],
    list[tuple[int, str, bool, str, str, str, Bounds]],
]:
    surfaces = [
        (nid, role, ident, label, b)
        for nid, wid, role, ident, label, b in raw_surfaces
        if active_window is None or wid == active_window
    ]
    coverage = [
        (nid, role, inter, label, ident, val, b)
        for nid, wid, role, inter, label, ident, val, b in raw_coverage
        if active_window is None or wid == active_window
    ]
    return surfaces, coverage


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
    fg_bundle_id = _extract_wda_bundle_id(app_node)
    if app_node is not None:
        if screen_width <= 0:
            screen_width = _to_int(app_node.attrib.get("width"), 0)
        if screen_height <= 0:
            screen_height = _to_int(app_node.attrib.get("height"), 0)

    total_raw = 0
    ghost_count = 0
    next_window_idx = 0
    next_node_id = 0
    window_frames: dict[int, Bounds] = {}

    def _build(node: ET.Element, current_window: int) -> _TreeNode:
        nonlocal total_raw, ghost_count, next_window_idx, next_node_id
        total_raw += 1
        next_node_id += 1
        nid = next_node_id
        role = _normalize_role(node.tag)

        win_idx = current_window
        if role == "Window":
            next_window_idx += 1
            win_idx = next_window_idx
            wbounds = Bounds(
                x=_to_int(node.attrib.get("x"), 0),
                y=_to_int(node.attrib.get("y"), 0),
                width=_to_int(node.attrib.get("width"), 0),
                height=_to_int(node.attrib.get("height"), 0),
            )
            window_frames[win_idx] = wbounds
            tnode = _TreeNode(
                node_id=nid,
                role=role,
                bounds=wbounds,
                window_index=win_idx,
                is_window=True,
            )
            tnode.children = [_build(child, win_idx) for child in node]
            return tnode

        if role in ("AppiumAUT", "Application"):
            tnode = _TreeNode(
                node_id=nid,
                role=role,
                bounds=Bounds(0, 0, 0, 0),
                window_index=win_idx,
                is_app_wrapper=True,
            )
            tnode.children = [_build(child, win_idx) for child in node]
            return tnode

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
        is_modal = _node_modal_flag(node.attrib)
        label = (node.attrib.get("label") or "").strip()
        name = (node.attrib.get("name") or "").strip()
        value = (node.attrib.get("value") or "").strip()

        identifier = name if name and name != label else ""
        if not label and name:
            label = name

        interactive = role in INTERACTIVE_ROLES or (accessible and role not in ("StaticText", "Other", "Group"))

        tnode = _TreeNode(
            node_id=nid,
            role=role,
            bounds=bounds,
            label=label,
            identifier=identifier,
            value=value,
            enabled=enabled,
            interactive=interactive,
            window_index=win_idx,
            visible=visible,
            offscreen=offscreen,
            is_ghost=is_ghost,
            is_modal=is_modal,
        )
        tnode.children = [_build(child, win_idx) for child in node]
        return tnode

    tree_root = _build(root, 0)
    _prune_intra_window_occluded([tree_root], screen_width, screen_height, window_frames=window_frames)

    candidates, visible_static_text_count, raw_surfaces, raw_coverage = _collect_tree_outputs(
        [tree_root],
        interactive_only=interactive_only,
        include_offscreen=include_offscreen,
        include_containers=include_containers,
        skip_scroll_containers=True,
    )

    cand_window_ids = sorted({el.window_index for el in candidates})
    active_window = (
        _select_top_window_id(
            candidates,
            cand_window_ids,
            screen_width=screen_width,
            screen_height=screen_height,
            window_frames=window_frames,
        )
        if top_window and len(cand_window_ids) > 1
        else None
    )

    elements, total_visible, truncated, window_count = _finalize_elements(
        candidates,
        top_window=top_window,
        max_elements=max_elements,
        screen_width=screen_width,
        screen_height=screen_height,
        window_frames=window_frames,
    )
    surfaces, coverage = _filter_surface_inputs_by_window(raw_surfaces, raw_coverage, active_window)
    warnings = _detect_blind_spots(
        elements,
        total_raw,
        screen_width,
        screen_height,
        interactive_only=interactive_only,
        visible_static_text_count=visible_static_text_count,
        surface_nodes=surfaces,
        coverage_nodes=coverage,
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
        fg_bundle_id=fg_bundle_id,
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

    fg_bundle_id = _extract_axe_bundle_id(roots, udid=udid)
    for r in roots:
        frame = r.get("frame") or {}
        if screen_width <= 0:
            screen_width = _to_int(frame.get("width"), 0)
        if screen_height <= 0:
            screen_height = _to_int(frame.get("height"), 0)
        if screen_width > 0 and screen_height > 0:
            break

    total_raw = 0
    ghost_count = 0
    next_window_idx = 0
    next_node_id = 0
    window_frames: dict[int, Bounds] = {}

    def _build_axe(node: dict[str, Any], current_window: int) -> _TreeNode:
        nonlocal total_raw, ghost_count, next_window_idx, next_node_id
        total_raw += 1
        next_node_id += 1
        nid = next_node_id

        role = _normalize_role(str(node.get("type") or node.get("role") or "Other"))
        children_raw = node.get("children")
        raw_children = [c for c in children_raw if isinstance(c, dict)] if isinstance(children_raw, list) else []

        win_idx = current_window
        if role == "Window":
            next_window_idx += 1
            win_idx = next_window_idx
            wframe = node.get("frame") or {}
            wbounds = Bounds(
                x=_to_int(wframe.get("x"), 0),
                y=_to_int(wframe.get("y"), 0),
                width=_to_int(wframe.get("width"), 0),
                height=_to_int(wframe.get("height"), 0),
            )
            window_frames[win_idx] = wbounds
            tnode = _TreeNode(
                node_id=nid,
                role=role,
                bounds=wbounds,
                window_index=win_idx,
                is_window=True,
            )
            tnode.children = [_build_axe(ch, win_idx) for ch in raw_children]
            return tnode

        if role == "Application":
            tnode = _TreeNode(
                node_id=nid,
                role=role,
                bounds=Bounds(0, 0, 0, 0),
                window_index=win_idx,
                is_app_wrapper=True,
            )
            tnode.children = [_build_axe(ch, win_idx) for ch in raw_children]
            return tnode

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
        is_modal = _node_modal_flag(node)
        label = str(node.get("AXLabel") or node.get("title") or node.get("label") or "").strip()
        identifier = str(node.get("AXUniqueId") or node.get("identifier") or "").strip()
        value = str(node.get("AXValue") or node.get("value") or "").strip()
        enabled = _to_bool(node.get("enabled"), True)
        traits = str(node.get("traits") or "").strip()
        interactive = role in INTERACTIVE_ROLES or "button" in traits.lower()

        tnode = _TreeNode(
            node_id=nid,
            role=role,
            bounds=bounds,
            label=label,
            identifier=identifier,
            value=value,
            enabled=enabled,
            interactive=interactive,
            traits=traits,
            window_index=win_idx,
            visible=visible,
            offscreen=offscreen,
            is_ghost=is_ghost,
            is_modal=is_modal,
        )
        tnode.children = [_build_axe(ch, win_idx) for ch in raw_children]
        return tnode

    tree_roots = [_build_axe(r, 0) for r in roots]
    _prune_intra_window_occluded(tree_roots, screen_width, screen_height, window_frames=window_frames)

    candidates, visible_static_text_count, raw_surfaces, raw_coverage = _collect_tree_outputs(
        tree_roots,
        interactive_only=interactive_only,
        include_offscreen=include_offscreen,
        include_containers=include_containers,
        skip_scroll_containers=False,
    )

    cand_window_ids = sorted({el.window_index for el in candidates})
    active_window = (
        _select_top_window_id(
            candidates,
            cand_window_ids,
            screen_width=screen_width,
            screen_height=screen_height,
            window_frames=window_frames,
        )
        if top_window and len(cand_window_ids) > 1
        else None
    )

    elements, total_visible, truncated, window_count = _finalize_elements(
        candidates,
        top_window=top_window,
        max_elements=max_elements,
        screen_width=screen_width,
        screen_height=screen_height,
        window_frames=window_frames,
    )
    surfaces, coverage = _filter_surface_inputs_by_window(raw_surfaces, raw_coverage, active_window)
    warnings = _detect_blind_spots(
        elements,
        total_raw,
        screen_width,
        screen_height,
        interactive_only=interactive_only,
        visible_static_text_count=visible_static_text_count,
        surface_nodes=surfaces,
        coverage_nodes=coverage,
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
        fg_bundle_id=fg_bundle_id,
    )


def format_tree_text(snapshot: TreeSnapshot) -> str:
    """Format a TreeSnapshot into compact, LLM-friendly numbered lines."""
    trunc_part = (
        f", truncated: showing {len(snapshot.elements)} of {snapshot.total_visible_elements}"
        if snapshot.truncated
        else ""
    )
    win_part = f", windows={snapshot.window_count}" if snapshot.window_count > 1 else ""
    state_part = f" [state={snapshot.state_id}]" if snapshot.state_id else ""
    lines: list[str] = [
        f"# UI Tree ({snapshot.backend}) {snapshot.screen_width}x{snapshot.screen_height}pt | "
        f"{len(snapshot.elements)} elements (raw={snapshot.total_raw_nodes}, ghosts_filtered={snapshot.ghost_nodes_filtered}"
        f"{win_part}{trunc_part}) in {snapshot.elapsed_ms:.0f}ms{state_part}"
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

def _resolve_cache_session(session: str | None) -> str:
    if session is None:
        from .daemon import current_session

        session = current_session()
    raw = (session or "").strip()
    if not raw:
        return ""
    return re.sub(r"[^A-Za-z0-9._-]", "_", raw)


def _cache_path(udid: str, session: str | None = None) -> Path:
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", udid or "default")
    safe_session = _resolve_cache_session(session)
    cache_dir = Path(tempfile.gettempdir()) / "ios-autopilot-cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    if safe_session:
        return cache_dir / f"{safe}-{safe_session}.json"
    return cache_dir / f"{safe}.json"


def save_element_cache(snapshot: TreeSnapshot, mode: str = "full", session: str | None = None) -> None:
    try:
        payload = snapshot.to_dict()
        payload["cached_at"] = time.time()
        payload["mode"] = mode
        payload["state_id"] = snapshot.state_id
        payload["fg_bundle_id"] = snapshot.fg_bundle_id
        payload["window_count"] = snapshot.window_count
        payload["screen_size"] = [snapshot.screen_width, snapshot.screen_height]
        payload["stream_frame_id"] = snapshot.stream_frame_id
        eff_session = _resolve_cache_session(session)
        if eff_session:
            payload["session"] = eff_session
        _cache_path(snapshot.udid, session=eff_session).write_text(
            json.dumps(payload, ensure_ascii=False),
            encoding="utf-8",
        )
    except OSError:
        pass


def load_element_cache(udid: str, session: str | None = None) -> dict[str, Any] | None:
    path = _cache_path(udid, session=session)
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
