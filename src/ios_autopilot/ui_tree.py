"""iOS UI accessibility tree parsing, ghost-node pruning, and element caching.

Supports both:
- WebDriverAgent (WDA) XML from `/source?excluded_attributes=visible`
- AXe JSON from `axe describe-ui --minimal-keys` (or `axe serve`)
"""

from __future__ import annotations

import json
import os
import re
import tempfile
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

OPAQUE_CONTAINER_ROLES = {
    "WebView",
    "Map",
    "Other",
    "Canvas",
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
    # Negative X is the classic SwiftUI NavigationStack pushed-back view artifact
    if bounds.x < -2:
        return True, True
    if screen_w > 0 and bounds.x >= screen_w:
        return True, False
    if bounds.bottom <= 0:
        return True, False
    if screen_h > 0 and bounds.y >= screen_h:
        return True, False
    return False, False


def _is_interesting(role: str, label: str, identifier: str, value: str, interactive: bool) -> bool:
    if interactive:
        return True
    if role in ("StaticText", "Image", "Heading", "NavigationBar", "Alert", "Sheet"):
        return bool(label or value or identifier)
    if label or value or identifier:
        return True
    return False


def _detect_blind_spots(elements: list[UIElement], raw_nodes: int, screen_w: int, screen_h: int) -> list[str]:
    warnings: list[str] = []
    if len(elements) == 0:
        warnings.append("opaque_ui_surface: accessibility tree returned 0 visible elements; use `iap snap --som`.")
        return warnings
    if len(elements) <= 2 and raw_nodes <= 6:
        warnings.append("opaque_ui_surface: very few semantic elements found (possible game/WebView/canvas); consider `iap observe` or `iap snap --som`.")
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


def parse_wda_xml(
    xml_text: str,
    udid: str,
    screen_width: int = 0,
    screen_height: int = 0,
    interactive_only: bool = False,
    include_offscreen: bool = False,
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

    # Infer logical viewport from Application node if not supplied
    app_node = root if root.tag.endswith("Application") else root.find(".//XCUIElementTypeApplication")
    if app_node is not None:
        if screen_width <= 0:
            screen_width = _to_int(app_node.attrib.get("width"), 0)
        if screen_height <= 0:
            screen_height = _to_int(app_node.attrib.get("height"), 0)

    elements: list[UIElement] = []
    seen_keys: set[tuple[str, str, int, int, int, int]] = set()
    total_raw = 0
    ghost_count = 0

    for node in root.iter():
        total_raw += 1
        role = _normalize_role(node.tag)
        if role in ("AppiumAUT", "Application", "Window", "ScrollView", "Table", "CollectionView", "LayoutArea"):
            continue

        x = _to_int(node.attrib.get("x"), 0)
        y = _to_int(node.attrib.get("y"), 0)
        w = _to_int(node.attrib.get("width"), 0)
        h = _to_int(node.attrib.get("height"), 0)
        bounds = Bounds(x=x, y=y, width=w, height=h)

        offscreen, is_ghost = _is_offscreen_or_ghost(bounds, screen_width, screen_height)
        if is_ghost:
            ghost_count += 1
        if offscreen and not include_offscreen:
            continue

        enabled = _to_bool(node.attrib.get("enabled"), True)
        accessible = _to_bool(node.attrib.get("accessible"), False)
        label = (node.attrib.get("label") or "").strip()
        name = (node.attrib.get("name") or "").strip()
        value = (node.attrib.get("value") or "").strip()

        # In WDA XML, `name` holds accessibilityIdentifier when set, otherwise mirrors label
        identifier = name if name and name != label else ""
        if not label and name:
            label = name

        interactive = role in INTERACTIVE_ROLES or (accessible and role not in ("StaticText", "Other"))
        if interactive_only and not interactive:
            continue
        if not _is_interesting(role, label, identifier, value, interactive):
            continue

        dedup_key = (role, label or value or identifier, x, y, w, h)
        if dedup_key in seen_keys:
            continue
        seen_keys.add(dedup_key)

        elements.append(
            UIElement(
                index=len(elements) + 1,
                role=role,
                label=label,
                identifier=identifier,
                value=value if value != label else "",
                bounds=bounds,
                enabled=enabled,
                interactive=interactive,
            )
        )
        if max_elements > 0 and len(elements) >= max_elements:
            break

    warnings = _detect_blind_spots(elements, total_raw, screen_width, screen_height)
    return TreeSnapshot(
        udid=udid,
        backend=backend,
        screen_width=screen_width,
        screen_height=screen_height,
        elements=elements,
        total_raw_nodes=total_raw,
        ghost_nodes_filtered=ghost_count,
        warnings=warnings,
        elapsed_ms=elapsed_ms,
    )


def _extract_axe_nodes(raw_data: Any) -> list[dict[str, Any]]:
    """Unwrap various AXe JSON response shapes into a list of root node dicts."""
    if isinstance(raw_data, list):
        return [n for n in raw_data if isinstance(n, dict)]
    if isinstance(raw_data, dict):
        # `axe serve` response envelope: {"command": "describe-ui", "data": {"result": [...]}}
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

    # Infer logical screen dimensions from root Application frame
    for r in roots:
        frame = r.get("frame") or {}
        if screen_width <= 0:
            screen_width = _to_int(frame.get("width"), 0)
        if screen_height <= 0:
            screen_height = _to_int(frame.get("height"), 0)
        if screen_width > 0 and screen_height > 0:
            break

    elements: list[UIElement] = []
    seen_keys: set[tuple[str, str, int, int, int, int]] = set()
    total_raw = 0
    ghost_count = 0

    stack: list[dict[str, Any]] = list(reversed(roots))
    while stack:
        node = stack.pop()
        total_raw += 1

        children = node.get("children")
        if isinstance(children, list) and children:
            for child in reversed(children):
                if isinstance(child, dict):
                    stack.append(child)

        role = _normalize_role(str(node.get("type") or node.get("role") or "Other"))
        if role in ("Application", "Window"):
            continue
        if role in ("Group", "ScrollArea", "ScrollView"):
            # Skip pure layout wrappers unless they carry an explicit identifier/label
            if not (node.get("AXUniqueId") or node.get("AXLabel") or node.get("title")):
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
        if offscreen and not include_offscreen:
            continue

        label = str(node.get("AXLabel") or node.get("title") or node.get("label") or "").strip()
        identifier = str(node.get("AXUniqueId") or node.get("identifier") or "").strip()
        value = str(node.get("AXValue") or node.get("value") or "").strip()
        enabled = _to_bool(node.get("enabled"), True)
        traits = str(node.get("traits") or "").strip()

        interactive = role in INTERACTIVE_ROLES or "button" in traits.lower()
        if interactive_only and not interactive:
            continue
        if not _is_interesting(role, label, identifier, value, interactive):
            continue

        dedup_key = (role, label or value or identifier, bounds.x, bounds.y, bounds.width, bounds.height)
        if dedup_key in seen_keys:
            continue
        seen_keys.add(dedup_key)

        elements.append(
            UIElement(
                index=len(elements) + 1,
                role=role,
                label=label,
                identifier=identifier,
                value=value if value != label else "",
                bounds=bounds,
                enabled=enabled,
                interactive=interactive,
                traits=traits,
            )
        )
        if max_elements > 0 and len(elements) >= max_elements:
            break

    warnings = _detect_blind_spots(elements, total_raw, screen_width, screen_height)
    return TreeSnapshot(
        udid=udid,
        backend=backend,
        screen_width=screen_width,
        screen_height=screen_height,
        elements=elements,
        total_raw_nodes=total_raw,
        ghost_nodes_filtered=ghost_count,
        warnings=warnings,
        elapsed_ms=elapsed_ms,
    )


def format_tree_text(snapshot: TreeSnapshot) -> str:
    """Format a TreeSnapshot into compact, LLM-friendly numbered lines."""
    lines: list[str] = [
        f"# UI Tree ({snapshot.backend}) {snapshot.screen_width}x{snapshot.screen_height}pt | "
        f"{len(snapshot.elements)} elements (raw={snapshot.total_raw_nodes}, ghosts_filtered={snapshot.ghost_nodes_filtered}) "
        f"in {snapshot.elapsed_ms:.0f}ms"
    ]
    for w in snapshot.warnings:
        lines.append(f"! {w}")

    for el in snapshot.elements:
        parts = [f"[{el.index}]", el.role]
        if el.label:
            parts.append(f"'{el.label}'")
        if el.identifier:
            parts.append(f"id={el.identifier}")
        if el.value:
            parts.append(f"val='{el.value}'")
        if not el.enabled:
            parts.append("disabled")
        if el.bounds:
            cx, cy = el.bounds.center
            parts.append(f"@({cx},{cy}) [{el.bounds.x},{el.bounds.y},{el.bounds.width}x{el.bounds.height}]")
        lines.append(" ".join(parts))
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Per-UDID element index cache (enables `iap click --index 3` across calls)
# ---------------------------------------------------------------------------

def _cache_path(udid: str) -> Path:
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", udid or "default")
    cache_dir = Path(tempfile.gettempdir()) / "ios-autopilot-cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    return cache_dir / f"{safe}.json"


def save_element_cache(snapshot: TreeSnapshot) -> None:
    try:
        _cache_path(snapshot.udid).write_text(
            json.dumps(snapshot.to_dict(), ensure_ascii=False),
            encoding="utf-8",
        )
    except OSError:
        pass


def load_element_cache(udid: str) -> dict[str, Any] | None:
    path = _cache_path(udid)
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
