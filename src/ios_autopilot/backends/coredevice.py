"""CoreDevice fallback backend (L3) via `pymobiledevice3` without WDA signing.

Provides physical-device screenshots, coordinate tap/drag (IndigoHID), app
launch/terminate, and basic accessibility text inspection without building or
signing WebDriverAgent. Automatically selects `--tunnel` (when `tunneld` is
running) or rootless `--userspace --udid` (when `tunneld` is absent), and
infers real logical screen dimensions dynamically instead of hardcoding.
"""

from __future__ import annotations

import os
import re
import tempfile
import time
from pathlib import Path
from typing import Any

from PIL import Image

from ..device import (
    physical_launch,
    physical_terminate,
    pmd3_tunnel_args,
    pymobiledevice3_cmd,
    run_cmd,
)
from ..models import DeviceInfo, TreeSnapshot, UIElement
from .base import BackendError, IOSBackend

# Common iOS pixel -> logical point resolutions for Retina 2x/3x displays
_KNOWN_PIXEL_TO_POINTS: dict[tuple[int, int], tuple[int, int]] = {
    (1170, 2532): (390, 844),   # iPhone 12/13/14
    (1179, 2556): (393, 852),   # iPhone 14 Pro / 15 / 16
    (1206, 2622): (402, 874),   # iPhone 16 Pro / 17 Pro / 18 Pro
    (1284, 2778): (428, 926),   # iPhone 12/13 Pro Max / 14 Plus
    (1290, 2796): (430, 932),   # iPhone 14/15 Pro Max / 15/16 Plus
    (1320, 2868): (440, 956),   # iPhone 16/17/18 Pro Max
    (1242, 2688): (414, 896),   # iPhone XS Max / 11 Pro Max
    (1125, 2436): (375, 812),   # iPhone X / XS / 11 Pro
    (1080, 2340): (360, 780),   # iPhone 12/13 mini
    (828, 1792): (414, 896),    # iPhone XR / 11
    (750, 1334): (375, 667),    # iPhone SE (2nd/3rd) / 8
}


def infer_logical_points(px_w: int, px_h: int) -> tuple[int, int]:
    """Infer iOS logical point dimensions from raw screenshot pixel dimensions."""
    if (px_w, px_h) in _KNOWN_PIXEL_TO_POINTS:
        return _KNOWN_PIXEL_TO_POINTS[(px_w, px_h)]
    if (px_h, px_w) in _KNOWN_PIXEL_TO_POINTS:
        lw, lh = _KNOWN_PIXEL_TO_POINTS[(px_h, px_w)]
        return (lh, lw)

    short_side = min(px_w, px_h)
    # Standard iPads are 2x; modern OLED iPhones (short side 1080..1350) are 3x
    scale = 3 if 1080 <= short_side <= 1350 else 2
    return (max(1, int(round(px_w / scale))), max(1, int(round(px_h / scale))))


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
        return pmd3_tunnel_args(self.device.udid)

    def get_screen_size(self) -> tuple[int, int]:
        if self._screen_size is not None:
            return self._screen_size

        # Dynamically infer exact logical points from a fast DVT screenshot
        if self._cmd:
            with tempfile.NamedTemporaryFile(prefix="iap-dim-", suffix=".png", delete=False) as tf:
                tmp_png = tf.name
            try:
                self.screenshot(tmp_png)
                with Image.open(tmp_png) as img:
                    self._screen_size = infer_logical_points(*img.size)
                    return self._screen_size
            except Exception:
                pass
            finally:
                try:
                    os.unlink(tmp_png)
                except OSError:
                    pass

        self._screen_size = (390, 844)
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
                    "Use `iap snap` for visual inspection, or start Tuned WDA (`iap wda start`) for full accessibility trees."
                ],
                elapsed_ms=elapsed_ms,
            )

        elements: list[UIElement] = []
        raw_lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
        for ln in raw_lines:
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
            "Use `iap click --xy X,Y` after `iap snap`, or start WDA (`iap wda start`) for semantic clicking."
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
                "Try `sudo pymobiledevice3 remote tunneld` or switch to WDA (`iap wda start`)."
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
            "requires iOS 27.0+). Start WebDriverAgent (`iap wda start`) to type text reliably."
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
            f"Hardware key '{key}' is not supported in CoreDevice L3. Start WebDriverAgent (`iap wda start`) for hardware button control."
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

    def open_app(
        self,
        target: str,
        env: dict[str, str] | None = None,
        restart: bool = False,
        args: list[str] | None = None,
    ) -> dict[str, Any]:
        if "://" in target:
            raise BackendError(
                "Opening URLs directly is not supported in CoreDevice L3. "
                "Use WDA (`iap wda start`) or the in-app `#if DEBUG` bridge (`iap bridge route`)."
            )
        t0 = time.perf_counter()
        if restart:
            try:
                self.terminate_app(target)
            except Exception:
                pass
            # Avoid `devicectl --terminate-existing` (CoreDeviceError 10004) by waiting cleanly after terminate
            time.sleep(1.0)
        if args:
            res = physical_launch(self.device.udid, target, env=env, args=args)
        else:
            res = physical_launch(self.device.udid, target, env=env)
        res["backend"] = self.name
        res["elapsed_ms"] = round((time.perf_counter() - t0) * 1000, 1)
        if restart:
            res["restarted"] = True
        return res

    def terminate_app(self, bundle_id: str) -> dict[str, Any]:
        res = physical_terminate(self.device.udid, bundle_id)
        res["backend"] = self.name
        return res
