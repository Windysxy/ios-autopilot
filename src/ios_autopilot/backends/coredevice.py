"""CoreDevice fallback backend (L3) via `pymobiledevice3` without WDA signing.

Provides physical-device screenshots, coordinate tap/drag (IndigoHID), app
launch, and basic accessibility text inspection without building or signing
WebDriverAgent. Automatically emits clear guidance when an operation requires
WDA (such as keyboard typing on iOS < 27 or rich interactive UI tree queries).
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any

from ..device import physical_launch, pymobiledevice3_cmd, run_cmd
from ..models import Bounds, DeviceInfo, TreeSnapshot, UIElement
from .base import BackendError, IOSBackend


class CoreDeviceBackend(IOSBackend):
    """Physical device fallback via Apple CoreDevice / `pymobiledevice3` (no WDA signing)."""

    name = "coredevice"
    tier = "L3"

    def __init__(self, device: DeviceInfo) -> None:
        super().__init__(device)
        self._cmd = pymobiledevice3_cmd()
        self._screen_size: tuple[int, int] | None = None

    def _require_pmd3(self) -> list[str]:
        if not self._cmd:
            raise BackendError(
                "`pymobiledevice3` is required for the CoreDevice backend. "
                "Install with `pip install 'ios-autopilot[device]'` or `uv tool install pymobiledevice3`."
            )
        return self._cmd

    def _tunnel_args(self) -> list[str]:
        return ["--tunnel", self.device.udid]

    def get_screen_size(self) -> tuple[int, int]:
        if self._screen_size is not None:
            return self._screen_size
        # Fallback logical screen size if display info isn't queried yet
        self._screen_size = (414, 896)
        return self._screen_size

    def get_tree(
        self,
        interactive_only: bool = False,
        include_offscreen: bool = False,
        include_containers: bool = False,
        top_window: bool = False,
        max_elements: int = 120,
    ) -> TreeSnapshot:
        """Read basic accessibility labels via axAuditDaemon (read-only fallback)."""
        pmd3 = self._require_pmd3()
        t0 = time.perf_counter()
        proc = run_cmd(
            [*pmd3, "developer", "accessibility", "list-items", *self._tunnel_args()],
            timeout=20.0,
        )
        elapsed_ms = (time.perf_counter() - t0) * 1000
        w, h = self.get_screen_size()

        if proc.returncode != 0:
            return TreeSnapshot(
                udid=self.device.udid,
                backend="coredevice(L3)",
                screen_width=w,
                screen_height=h,
                warnings=[
                    "coredevice_tree_limited: CoreDevice L3 cannot read the full interactive UI tree cleanly. "
                    "Use `iap snap` for visual inspection, or start Tuned WDA (L2) for full accessibility trees."
                ],
                elapsed_ms=elapsed_ms,
            )

        elements: list[UIElement] = []
        raw_lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
        for ln in raw_lines:
            # Parse simple "Caption: ..." or plain label output lines
            text = re.sub(r"^[-*\s]+", "", ln).strip()
            if not text:
                continue
            elements.append(
                UIElement(
                    index=len(elements) + 1,
                    role="StaticText",
                    label=text,
                    bounds=None,
                    enabled=True,
                    interactive=False,
                )
            )
            if max_elements > 0 and len(elements) >= max_elements:
                break

        warnings = [
            "coredevice_readonly_tree: CoreDevice L3 returns read-only accessibility labels without tap coordinates. "
            "Use `iap click --xy X,Y` after `iap snap`, or start WDA (L2) for semantic clicking."
        ]
        return TreeSnapshot(
            udid=self.device.udid,
            backend="coredevice(L3)",
            screen_width=w,
            screen_height=h,
            elements=elements,
            total_raw_nodes=len(raw_lines),
            warnings=warnings,
            elapsed_ms=elapsed_ms,
        )

    def tap(self, x: int, y: int) -> dict[str, Any]:
        pmd3 = self._require_pmd3()
        w, h = self.get_screen_size()
        nx = max(0.0, min(1.0, x / float(max(1, w))))
        ny = max(0.0, min(1.0, y / float(max(1, h))))
        t0 = time.perf_counter()
        proc = run_cmd(
            [*pmd3, "developer", "core-device", "hid", "tap", *self._tunnel_args(), f"{nx:.4f}", f"{ny:.4f}"],
            timeout=15.0,
        )
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout).strip()
            raise BackendError(
                f"CoreDevice HID tap failed: {err}. "
                "Ensure a RemoteXPC tunnel is active (`sudo pymobiledevice3 remote start-tunnel`) or switch to WDA (L2)."
            )
        return {
            "ok": True,
            "x": x,
            "y": y,
            "normalized": [round(nx, 4), round(ny, 4)],
            "backend": self.name,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
        }

    def type_text(self, text: str, clear: bool = False, verify: bool = True) -> dict[str, Any]:
        raise BackendError(
            "Text input is not supported in CoreDevice L3 on iOS < 27 (Apple's Universal HID keyboard service "
            "requires iOS 27.0+). Start WebDriverAgent (L2) on the device to type text reliably."
        )

    def swipe(self, x1: int, y1: int, x2: int, y2: int, duration_s: float = 0.35) -> dict[str, Any]:
        pmd3 = self._require_pmd3()
        w, h = self.get_screen_size()
        nx1 = max(0.0, min(1.0, x1 / float(max(1, w))))
        ny1 = max(0.0, min(1.0, y1 / float(max(1, h))))
        nx2 = max(0.0, min(1.0, x2 / float(max(1, w))))
        ny2 = max(0.0, min(1.0, y2 / float(max(1, h))))
        t0 = time.perf_counter()
        proc = run_cmd(
            [
                *pmd3,
                "developer",
                "core-device",
                "hid",
                "drag",
                *self._tunnel_args(),
                f"{nx1:.4f}",
                f"{ny1:.4f}",
                f"{nx2:.4f}",
                f"{ny2:.4f}",
            ],
            timeout=15.0,
        )
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout).strip()
            raise BackendError(f"CoreDevice HID drag failed: {err}")
        return {
            "ok": True,
            "from": [x1, y1],
            "to": [x2, y2],
            "backend": self.name,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
        }

    def press_key(self, key: str) -> dict[str, Any]:
        raise BackendError(
            f"Hardware key '{key}' is not supported in CoreDevice L3. Start WebDriverAgent (L2) for hardware button control."
        )

    def screenshot(self, out_path: str) -> str:
        pmd3 = self._require_pmd3()
        Path(out_path).parent.mkdir(parents=True, exist_ok=True)
        proc = run_cmd(
            [*pmd3, "developer", "dvt", "screenshot", *self._tunnel_args(), out_path],
            timeout=20.0,
        )
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout).strip()
            raise BackendError(
                f"CoreDevice screenshot failed: {err}. "
                "Ensure Developer Mode is on and the DDI is mounted (`iap prep`)."
            )
        return out_path

    def open_app(self, target: str) -> dict[str, Any]:
        if "://" in target:
            raise BackendError(
                "Opening URLs directly is not supported in CoreDevice L3. "
                "Use WDA (L2) or the in-app `#if DEBUG` bridge (`iap bridge route`)."
            )
        res = physical_launch(self.device.udid, target)
        res["backend"] = self.name
        return res
