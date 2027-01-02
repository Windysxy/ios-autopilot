"""Shared data models for iOS Autopilot."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass(frozen=True)
class Bounds:
    """Rectangle in iOS logical points (origin top-left)."""

    x: int
    y: int
    width: int
    height: int

    @property
    def center(self) -> tuple[int, int]:
        return (self.x + self.width // 2, self.y + self.height // 2)

    @property
    def right(self) -> int:
        return self.x + self.width

    @property
    def bottom(self) -> int:
        return self.y + self.height

    def to_dict(self) -> dict[str, int]:
        return {"x": self.x, "y": self.y, "width": self.width, "height": self.height}


@dataclass
class DeviceInfo:
    """Unified description of an iOS Simulator or physical iOS device."""

    udid: str
    name: str
    kind: str  # "simulator" | "physical"
    state: str  # "booted" | "shutdown" | "connected" | "available" | ...
    os_version: str = ""
    model: str = ""
    connection: str = ""  # "local" | "usb" | "network"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class UIElement:
    """A pruned, semantic UI element ready for LLM reasoning and indexing."""

    index: int
    role: str
    label: str = ""
    identifier: str = ""
    value: str = ""
    bounds: Bounds | None = None
    enabled: bool = True
    interactive: bool = False
    traits: str = ""
    window_index: int = 0
    visible: bool = True

    def display_label(self) -> str:
        return self.label or self.value or self.identifier

    def to_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "role": self.role,
            "label": self.label,
            "identifier": self.identifier,
            "value": self.value,
            "bounds": self.bounds.to_dict() if self.bounds else None,
            "enabled": self.enabled,
            "interactive": self.interactive,
            "traits": self.traits,
            "window_index": self.window_index,
            "visible": self.visible,
        }


@dataclass
class TreeSnapshot:
    """Result of capturing and pruning an iOS UI accessibility tree."""

    udid: str
    backend: str
    screen_width: int
    screen_height: int
    elements: list[UIElement] = field(default_factory=list)
    total_raw_nodes: int = 0
    total_visible_elements: int = 0
    truncated: bool = False
    ghost_nodes_filtered: int = 0
    window_count: int = 1
    visible_static_text_count: int = 0
    warnings: list[str] = field(default_factory=list)
    elapsed_ms: float = 0.0
    state_id: str | None = None
    fg_bundle_id: str | None = None
    stream_frame_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "udid": self.udid,
            "backend": self.backend,
            "screen": {"width": self.screen_width, "height": self.screen_height},
            "total_raw_nodes": self.total_raw_nodes,
            "total_visible_elements": self.total_visible_elements or len(self.elements),
            "truncated": self.truncated,
            "ghost_nodes_filtered": self.ghost_nodes_filtered,
            "window_count": self.window_count,
            "visible_static_text_count": self.visible_static_text_count,
            "element_count": len(self.elements),
            "warnings": list(self.warnings),
            "elapsed_ms": round(self.elapsed_ms, 1),
            "elements": [el.to_dict() for el in self.elements],
        }
        if self.state_id is not None:
            data["state_id"] = self.state_id
        if self.fg_bundle_id is not None:
            data["fg_bundle_id"] = self.fg_bundle_id
        if self.stream_frame_id is not None:
            data["stream_frame_id"] = self.stream_frame_id
        return data


@dataclass
class EvidenceReceipt:
    """Structured verification receipt combining UI, process, and visual health checks."""

    ok: bool
    bundle_id: str
    ui_verified: dict[str, Any]
    process_health: dict[str, Any]
    visual_health: dict[str, Any]
    verdict: str
    reasons: list[str] = field(default_factory=list)
    elapsed_ms: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "bundle_id": self.bundle_id,
            "ui_verified": dict(self.ui_verified),
            "process_health": dict(self.process_health),
            "visual_health": dict(self.visual_health),
            "verdict": self.verdict,
            "reasons": list(self.reasons),
            "elapsed_ms": round(self.elapsed_ms, 1),
        }


@dataclass
class DoctorCheck:
    """Single read-only environment/device diagnostic check."""

    name: str
    status: str  # "ok" | "warn" | "error" | "info"
    detail: str
    hint: str = ""

    def to_dict(self) -> dict[str, Any]:
        data = {"name": self.name, "status": self.status, "detail": self.detail}
        if self.hint:
            data["hint"] = self.hint
        return data
