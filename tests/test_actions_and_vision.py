"""Tests for Retina-aware SoM screenshot overlay and high-level UI actions."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from ios_autopilot.actions import (
    action_click,
    action_observe,
    action_scroll_to,
    action_tree,
    action_wait,
)
from ios_autopilot.backends import BackendError, IOSBackend
from ios_autopilot.models import Bounds, DeviceInfo, TreeSnapshot, UIElement
from ios_autopilot.vision import annotate_som, compress_screenshot


class _FakeBackend(IOSBackend):
    name = "fake"
    tier = "S2"

    def __init__(self, device: DeviceInfo, snapshots: list[TreeSnapshot]) -> None:
        super().__init__(device)
        self._snapshots = list(snapshots)
        self._idx = 0
        self.taps: list[tuple[int, int]] = []
        self.swipes: list[tuple[int, int, int, int]] = []

    def get_screen_size(self) -> tuple[int, int]:
        return (393, 852)

    def get_tree(
        self,
        interactive_only: bool = False,
        include_offscreen: bool = False,
        include_containers: bool = False,
        top_window: bool = False,
        max_elements: int = 120,
    ) -> TreeSnapshot:
        snap = self._snapshots[min(self._idx, len(self._snapshots) - 1)]
        self._idx += 1
        return snap

    def tap(self, x: int, y: int) -> dict[str, Any]:
        self.taps.append((x, y))
        return {"ok": True, "x": x, "y": y, "backend": self.name, "elapsed_ms": 12.0}

    def type_text(self, text: str, clear: bool = False, verify: bool = True) -> dict[str, Any]:
        return {"ok": True, "text": text, "cleared": clear, "backend": self.name, "elapsed_ms": 15.0}

    def swipe(self, x1: int, y1: int, x2: int, y2: int, duration_s: float = 0.35) -> dict[str, Any]:
        self.swipes.append((x1, y1, x2, y2))
        return {"ok": True, "from": [x1, y1], "to": [x2, y2], "backend": self.name, "elapsed_ms": 40.0}

    def press_key(self, key: str) -> dict[str, Any]:
        return {"ok": True, "key": key, "backend": self.name, "elapsed_ms": 10.0}

    def screenshot(self, out_path: str) -> str:
        # 3x Retina PNG matching 393x852 logical points
        Image.new("RGB", (1179, 2556), color=(240, 240, 245)).save(out_path, format="PNG")
        return out_path

    def open_app(self, target: str) -> dict[str, Any]:
        return {"ok": True, "target": target, "backend": self.name}


def test_compress_and_retina_som_overlay(tmp_path: Path) -> None:
    raw_png = tmp_path / "retina.png"
    Image.new("RGB", (1179, 2556), color=(255, 255, 255)).save(raw_png, format="PNG")

    comp = compress_screenshot(str(raw_png), out_path=str(tmp_path / "comp.jpg"), max_width=720)
    assert comp["width"] == 720
    assert comp["bytes"] > 0

    els = [
        UIElement(index=1, role="Button", label="General", bounds=Bounds(16, 200, 360, 44), interactive=True),
        UIElement(index=2, role="Button", label="About", bounds=Bounds(16, 260, 360, 44), interactive=True),
    ]
    som = annotate_som(
        str(raw_png),
        elements=els,
        screen_width=393,
        screen_height=852,
        out_path=str(tmp_path / "som.jpg"),
        max_width=720,
    )
    assert som["marks"] == 2
    assert som["legend"][0]["center_pt"] == [196, 222]
    assert Path(som["path"]).exists()


def test_tree_click_cache_wait_scroll_and_observe(monkeypatch: pytest.MonkeyPatch) -> None:
    dev = DeviceInfo(udid="act-sim-1", name="Sim", kind="simulator", state="booted")
    el_gen = UIElement(index=1, role="Button", label="General", identifier="cell.general", bounds=Bounds(20, 300, 350, 44), interactive=True)
    el_tokyo = UIElement(index=1, role="StaticText", label="Tokyo", bounds=Bounds(20, 180, 120, 28), interactive=False)

    snap1 = TreeSnapshot(udid=dev.udid, backend="fake", screen_width=393, screen_height=852, elements=[el_gen], total_raw_nodes=10)
    snap2 = TreeSnapshot(udid=dev.udid, backend="fake", screen_width=393, screen_height=852, elements=[el_tokyo], total_raw_nodes=10)
    snap_blind = TreeSnapshot(
        udid=dev.udid,
        backend="fake",
        screen_width=393,
        screen_height=852,
        elements=[],
        total_raw_nodes=1,
        warnings=["opaque_ui_surface: 0 elements"],
    )

    fake = _FakeBackend(dev, [snap1, snap1, snap2, snap_blind])
    monkeypatch.setattr("ios_autopilot.actions.get_backend", lambda *a, **kw: fake)

    # 1. Tree populates cache, click --index 1 hits center (195, 322)
    t_res = action_tree(dev)
    assert t_res["element_count"] == 1
    c_res = action_click(dev, index=1)
    assert (c_res["x"], c_res["y"]) == (195, 322)

    # 2. Wait polls until snap2 shows "Tokyo"
    w_res = action_wait(dev, label="Tokyo", timeout=2.0, interval=0.05)
    assert w_res["ok"] is True
    assert w_res["polls"] == 2

    # 3. Observe detects opaque_ui_surface blind spot and auto-attaches screenshot
    obs = action_observe(dev)
    assert "screenshot" in obs
    assert Path(obs["screenshot"]["path"]).exists()
    Path(obs["screenshot"]["path"]).unlink(missing_ok=True)


def test_scroll_to_bottom_out_detection(monkeypatch: pytest.MonkeyPatch) -> None:
    dev = DeviceInfo(udid="act-sim-2", name="Sim", kind="simulator", state="booted")
    static_snap = TreeSnapshot(
        udid=dev.udid,
        backend="fake",
        screen_width=393,
        screen_height=852,
        elements=[UIElement(index=1, role="StaticText", label="Item A", bounds=Bounds(10, 100, 100, 30))],
    )
    fake = _FakeBackend(dev, [static_snap, static_snap, static_snap])
    monkeypatch.setattr("ios_autopilot.actions.get_backend", lambda *a, **kw: fake)

    res = action_scroll_to(dev, label="NonExistent", max_swipes=5)
    assert res["found"] is False
    assert res["reason"] == "reached_end_of_scroll"
    assert len(fake.swipes) == 1


def test_wait_timeout_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    dev = DeviceInfo(udid="act-sim-3", name="Sim", kind="simulator", state="booted")
    empty = TreeSnapshot(udid=dev.udid, backend="fake", screen_width=393, screen_height=852, elements=[])
    fake = _FakeBackend(dev, [empty])
    monkeypatch.setattr("ios_autopilot.actions.get_backend", lambda *a, **kw: fake)

    with pytest.raises(BackendError, match="Timed out"):
        action_wait(dev, label="NeverAppears", timeout=0.2, interval=0.05)
