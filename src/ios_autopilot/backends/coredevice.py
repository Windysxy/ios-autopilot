"""CoreDevice fallback backend (L3) via `pymobiledevice3` without WDA signing.

Provides physical-device screenshots, coordinate tap/drag (IndigoHID), app
launch/terminate, and basic accessibility text inspection without building or
signing WebDriverAgent. Automatically selects `--tunnel` (when `tunneld` is
running) or rootless `--userspace --udid` (when `tunneld` is absent), and
infers real logical screen dimensions dynamically instead of hardcoding.
"""

from __future__ import annotations

import asyncio
import inspect
import os
import re
import socket
import tempfile
import threading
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

_TUNNELD_CACHE_LOCK = threading.Lock()
_TUNNELD_CACHE: dict[tuple[str, int], tuple[float, bool]] = {}
_TUNNELD_CACHE_TTL_SEC = 5.0


def _reset_tunneld_cache() -> None:
    """Clear the cached tunneld reachability probe results (primarily for tests)."""
    with _TUNNELD_CACHE_LOCK:
        _TUNNELD_CACHE.clear()


def transform_logical_to_digitizer(
    pt_x: float,
    pt_y: float,
    win_w: float,
    win_h: float,
    orientation: str = "PORTRAIT",
) -> tuple[float, float] | None:
    """Map logical screen points to normalized [0..1] portrait-physical digitizer coordinates.

    Returns ``None`` for ambiguous orientations (e.g. ``FACEUP``, ``FACEDOWN``, ``UNKNOWN``)
    so callers can safely fall back to WDA ``/actions`` instead of tapping the wrong spot.
    """
    nx = max(0.0, min(1.0, float(pt_x) / max(1.0, float(win_w))))
    ny = max(0.0, min(1.0, float(pt_y) / max(1.0, float(win_h))))

    norm = re.sub(r"[\s-]+", "_", (orientation or "").strip().upper())
    if norm in (
        "PORTRAIT",
        "UIA_DEVICE_ORIENTATION_PORTRAIT",
        "UIDEVICEORIENTATIONPORTRAIT",
        "UIINTERFACEORIENTATIONPORTRAIT",
    ):
        return (nx, ny)
    if norm in (
        "PORTRAIT_UPSIDE_DOWN",
        "PORTRAIT_UPSIDEDOWN",
        "UIA_DEVICE_ORIENTATION_PORTRAIT_UPSIDEDOWN",
        "UIA_DEVICE_ORIENTATION_PORTRAIT_UPSIDE_DOWN",
        "UIDEVICEORIENTATIONPORTRAITUPSIDEDOWN",
        "UIINTERFACEORIENTATIONPORTRAITUPSIDEDOWN",
    ):
        return (1.0 - nx, 1.0 - ny)
    # NOTE: Apple UIKit / WDA defines UIDeviceOrientation opposite to UIInterfaceOrientation!
    # Portrait physical digitizer axes: u=0..1 (left->right), v=0..1 (notch/top -> home/bottom).
    #
    # Notch-left / Home-right (device rotated 90 deg CCW from portrait):
    #   - UIInterfaceOrientationLandscapeRight / HOME_RIGHT / LANDSCAPE_RIGHT
    #   - UIDeviceOrientationLandscapeLeft / UIA_DEVICE_ORIENTATION_LANDSCAPELEFT
    #   Logical (0, 0) [top-left] sits at physical portrait top-right (u=1, v=0);
    #   logical +x moves down portrait (+v), logical +y moves left portrait (-u)
    #   => (u, v) = (1.0 - ny, nx).
    if norm in (
        "HOME_RIGHT",
        "LANDSCAPE_RIGHT",
        "LANDSCAPERIGHT",
        "UIINTERFACEORIENTATIONLANDSCAPERIGHT",
        "UIINTERFACE_ORIENTATION_LANDSCAPE_RIGHT",
        "UIA_DEVICE_ORIENTATION_LANDSCAPELEFT",
        "UIA_DEVICE_ORIENTATION_LANDSCAPE_LEFT",
        "UIDEVICEORIENTATIONLANDSCAPELEFT",
    ):
        return (1.0 - ny, nx)
    # Notch-right / Home-left (device rotated 90 deg CW from portrait):
    #   - UIInterfaceOrientationLandscapeLeft / HOME_LEFT / LANDSCAPE_LEFT
    #   - UIDeviceOrientationLandscapeRight / UIA_DEVICE_ORIENTATION_LANDSCAPERIGHT
    #   Logical (0, 0) [top-left] sits at physical portrait bottom-left (u=0, v=1);
    #   logical +x moves up portrait (-v), logical +y moves right portrait (+u)
    #   => (u, v) = (ny, 1.0 - nx).
    if norm in (
        "HOME_LEFT",
        "LANDSCAPE_LEFT",
        "LANDSCAPELEFT",
        "UIINTERFACEORIENTATIONLANDSCAPELEFT",
        "UIINTERFACE_ORIENTATION_LANDSCAPE_LEFT",
        "UIA_DEVICE_ORIENTATION_LANDSCAPERIGHT",
        "UIA_DEVICE_ORIENTATION_LANDSCAPE_RIGHT",
        "UIDEVICEORIENTATIONLANDSCAPERIGHT",
    ):
        return (ny, 1.0 - nx)
    return None


def is_tunneld_running(
    host: str = "127.0.0.1",
    port: int = 49151,
    timeout: float = 0.25,
) -> bool:
    """Fast TCP probe for `pymobiledevice3 remote tunneld`, cached briefly (~5s)."""
    key = (host, int(port))
    now = time.monotonic()
    with _TUNNELD_CACHE_LOCK:
        cached = _TUNNELD_CACHE.get(key)
        if cached is not None and (now - cached[0]) < _TUNNELD_CACHE_TTL_SEC:
            return cached[1]

    running = False
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            running = True
    except OSError:
        running = False

    with _TUNNELD_CACHE_LOCK:
        _TUNNELD_CACHE[key] = (time.monotonic(), running)
    return running


def has_inprocess_pymobiledevice3() -> bool:
    """Return True if `pymobiledevice3` is importable in the current Python environment."""
    try:
        import pymobiledevice3  # noqa: F401
        return True
    except Exception:
        return False


class CoreDeviceHidPool:
    """Persistent background asyncio event-loop pool for in-process IndigoHID touch injection.

    Runs on a dedicated daemon thread (`iap-coredevice-hid`) so synchronous callers in
    `WDABackend` (Mode B) and `CoreDeviceBackend` (L3) can dispatch low-latency touch
    events without spawning a subprocess per tap or conflicting with active event loops.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._services: dict[str, tuple[Any, Any]] = {}

    def can_use_fast_hid(self, udid: str, *, has_wda: bool) -> bool:
        """Enforce single-tunnel safety: never open a second userspace RSD tunnel alongside WDA."""
        if not udid:
            return False
        raw = os.environ.get("IAP_COREDEVICE_FAST_HID", "").strip().lower()
        if raw in ("0", "false", "no"):
            return False
        if not has_inprocess_pymobiledevice3():
            return False
        if has_wda:
            return is_tunneld_running()
        return True

    def _ensure_loop(self) -> asyncio.AbstractEventLoop:
        with self._lock:
            if self._loop is not None and not self._loop.is_closed() and self._thread is not None and self._thread.is_alive():
                return self._loop
            loop = asyncio.new_event_loop()
            started = threading.Event()

            def _runner() -> None:
                asyncio.set_event_loop(loop)
                started.set()
                loop.run_forever()

            thread = threading.Thread(target=_runner, name="iap-coredevice-hid", daemon=True)
            thread.start()
            started.wait(timeout=2.0)
            self._loop = loop
            self._thread = thread
            return loop

    @staticmethod
    async def _maybe_await(res: Any) -> Any:
        if inspect.isawaitable(res):
            return await res
        return res

    async def _open_hid_service(self, udid: str) -> tuple[Any, Any]:
        """Connect to the device's CoreDevice HID service via tunneld (or userspace RSD)."""
        import pymobiledevice3  # noqa: F401
        from pymobiledevice3.tunneld.api import async_get_tunneld_devices

        rsd: Any = None
        devices = await async_get_tunneld_devices()
        for cand in devices or []:
            cand_udid = getattr(cand, "udid", None)
            if cand_udid == udid:
                rsd = cand
            else:
                close_fn = getattr(cand, "close", None)
                if callable(close_fn):
                    try:
                        await self._maybe_await(close_fn())
                    except Exception:
                        pass
        if rsd is None:
            raise BackendError(f"No active tunneld RSD device found for UDID {udid}.")

        hid_cls: Any = None
        for mod_path, cls_names in (
            ("pymobiledevice3.services.core_device.hid", ("CoreDeviceHidService", "HidService")),
            ("pymobiledevice3.services.core_device.indigo_hid", ("IndigoHidService", "CoreDeviceHidService")),
        ):
            try:
                mod = __import__(mod_path, fromlist=list(cls_names))
                for name in cls_names:
                    cand_cls = getattr(mod, name, None)
                    if cand_cls is not None:
                        hid_cls = cand_cls
                        break
                if hid_cls is not None:
                    break
            except ImportError:
                continue

        if hid_cls is None:
            close_fn = getattr(rsd, "close", None)
            if callable(close_fn):
                try:
                    await self._maybe_await(close_fn())
                except Exception:
                    pass
            raise BackendError("Installed `pymobiledevice3` does not expose a CoreDevice HID service.")

        service = hid_cls(rsd)
        connect_fn = getattr(service, "connect", None)
        if callable(connect_fn):
            await self._maybe_await(connect_fn())
        return (rsd, service)

    async def _get_service(self, udid: str) -> Any:
        entry = self._services.get(udid)
        if entry is not None:
            return entry[1]
        rsd, service = await self._open_hid_service(udid)
        self._services[udid] = (rsd, service)
        return service

    async def _evict_service(self, udid: str) -> None:
        entry = self._services.pop(udid, None)
        if entry is None:
            return
        rsd, service = entry
        for obj in (service, rsd):
            close_fn = getattr(obj, "close", None)
            if callable(close_fn):
                try:
                    await self._maybe_await(close_fn())
                except Exception:
                    pass

    async def _dispatch_tap(self, service: Any, u: float, v: float) -> Any:
        for meth_name in ("tap", "send_tap"):
            fn = getattr(service, meth_name, None)
            if callable(fn):
                return await self._maybe_await(fn(u, v))
        raise BackendError("CoreDevice HID service has no tap method.")

    async def _dispatch_drag(
        self,
        service: Any,
        u1: float,
        v1: float,
        u2: float,
        v2: float,
        duration_s: float,
    ) -> Any:
        for meth_name in ("drag", "send_drag"):
            fn = getattr(service, meth_name, None)
            if callable(fn):
                try:
                    return await self._maybe_await(fn(u1, v1, u2, v2, duration=duration_s))
                except TypeError:
                    return await self._maybe_await(fn(u1, v1, u2, v2))
        raise BackendError("CoreDevice HID service has no drag method.")

    async def _async_tap(self, udid: str, u: float, v: float) -> dict[str, Any]:
        try:
            service = await self._get_service(udid)
            await self._dispatch_tap(service, u, v)
            return {"ok": True, "u": u, "v": v}
        except Exception:
            await self._evict_service(udid)
            raise

    async def _async_drag(
        self,
        udid: str,
        u1: float,
        v1: float,
        u2: float,
        v2: float,
        duration_s: float,
    ) -> dict[str, Any]:
        try:
            service = await self._get_service(udid)
            await self._dispatch_drag(service, u1, v1, u2, v2, duration_s)
            return {"ok": True, "from": [u1, v1], "to": [u2, v2], "duration_s": duration_s}
        except Exception:
            await self._evict_service(udid)
            raise

    def tap(self, udid: str, u: float, v: float, timeout: float = 5.0) -> dict[str, Any]:
        loop = self._ensure_loop()
        fut = asyncio.run_coroutine_threadsafe(self._async_tap(udid, float(u), float(v)), loop)
        return fut.result(timeout=timeout)

    def drag(
        self,
        udid: str,
        u1: float,
        v1: float,
        u2: float,
        v2: float,
        duration_s: float = 0.35,
        timeout: float = 8.0,
    ) -> dict[str, Any]:
        loop = self._ensure_loop()
        fut = asyncio.run_coroutine_threadsafe(
            self._async_drag(udid, float(u1), float(v1), float(u2), float(v2), float(duration_s)),
            loop,
        )
        return fut.result(timeout=timeout)

    def close(self, udid: str | None = None) -> None:
        loop = self._loop
        if loop is None or loop.is_closed():
            self._services.clear()
            return

        async def _cleanup() -> None:
            targets = [udid] if udid is not None else list(self._services.keys())
            for u in targets:
                await self._evict_service(u)

        try:
            asyncio.run_coroutine_threadsafe(_cleanup(), loop).result(timeout=2.0)
        except Exception:
            pass


_HID_POOL_LOCK = threading.Lock()
_HID_POOL: CoreDeviceHidPool | None = None


def get_hid_pool() -> CoreDeviceHidPool:
    """Return the process-wide singleton `CoreDeviceHidPool`."""
    global _HID_POOL
    with _HID_POOL_LOCK:
        if _HID_POOL is None:
            _HID_POOL = CoreDeviceHidPool()
        return _HID_POOL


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
        w, h = self.get_screen_size()
        uv = transform_logical_to_digitizer(x, y, w, h, orientation="PORTRAIT")
        nx, ny = (
            uv
            if uv is not None
            else (
                max(0.0, min(1.0, x / float(max(1, w)))),
                max(0.0, min(1.0, y / float(max(1, h)))),
            )
        )
        t0 = time.perf_counter()

        if uv is not None:
            pool = get_hid_pool()
            if pool.can_use_fast_hid(self.device.udid, has_wda=False):
                try:
                    pool.tap(self.device.udid, uv[0], uv[1])
                    return {
                        "ok": True,
                        "x": x,
                        "y": y,
                        "normalized": [round(uv[0], 4), round(uv[1], 4)],
                        "backend": self.name,
                        "touch_channel": "indigohid",
                        "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
                    }
                except Exception:
                    pass

        pmd3 = self._require_pmd3()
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
        w, h = self.get_screen_size()
        uv1 = transform_logical_to_digitizer(x1, y1, w, h, orientation="PORTRAIT")
        uv2 = transform_logical_to_digitizer(x2, y2, w, h, orientation="PORTRAIT")
        nx1, ny1 = (
            uv1
            if uv1 is not None
            else (
                max(0.0, min(1.0, x1 / float(max(1, w)))),
                max(0.0, min(1.0, y1 / float(max(1, h)))),
            )
        )
        nx2, ny2 = (
            uv2
            if uv2 is not None
            else (
                max(0.0, min(1.0, x2 / float(max(1, w)))),
                max(0.0, min(1.0, y2 / float(max(1, h)))),
            )
        )
        t0 = time.perf_counter()

        if uv1 is not None and uv2 is not None:
            pool = get_hid_pool()
            if pool.can_use_fast_hid(self.device.udid, has_wda=False):
                try:
                    pool.drag(self.device.udid, uv1[0], uv1[1], uv2[0], uv2[1], duration_s=duration_s)
                    return {
                        "ok": True,
                        "from": [x1, y1],
                        "to": [x2, y2],
                        "backend": self.name,
                        "touch_channel": "indigohid",
                        "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
                    }
                except Exception:
                    pass

        pmd3 = self._require_pmd3()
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
