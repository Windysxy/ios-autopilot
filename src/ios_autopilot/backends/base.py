"""Abstract backend contract and automatic scenario-based backend selection."""

from __future__ import annotations

import os
import threading
from abc import ABC, abstractmethod
from typing import Any

from ..device import DeviceError, find_executable, pymobiledevice3_cmd
from ..models import DeviceInfo, TreeSnapshot


class BackendError(RuntimeError):
    """Raised when an automation backend cannot perform a requested operation."""

    def __init__(self, message: str, code: str | None = None) -> None:
        super().__init__(message)
        self.code = code


class IOSBackend(ABC):
    """Unified interface implemented by Simulator, WDA, and CoreDevice backends."""

    name: str = "base"
    tier: str = ""
    fallback_reason: str = ""

    def __init__(self, device: DeviceInfo) -> None:
        self.device = device

    @abstractmethod
    def get_screen_size(self) -> tuple[int, int]:
        """Return (width_pt, height_pt) in logical points."""

    @abstractmethod
    def get_tree(
        self,
        interactive_only: bool = False,
        include_offscreen: bool = False,
        include_containers: bool = False,
        top_window: bool = False,
        max_elements: int = 120,
    ) -> TreeSnapshot:
        """Capture and prune the UI accessibility tree."""

    @abstractmethod
    def tap(self, x: int, y: int) -> dict[str, Any]:
        """Tap a coordinate in logical points."""

    @abstractmethod
    def type_text(self, text: str, clear: bool = False, verify: bool = True) -> dict[str, Any]:
        """Type text into the currently focused field."""

    @abstractmethod
    def swipe(self, x1: int, y1: int, x2: int, y2: int, duration_s: float = 0.35) -> dict[str, Any]:
        """Swipe from (x1, y1) to (x2, y2) in logical points."""

    @abstractmethod
    def press_key(self, key: str) -> dict[str, Any]:
        """Press a hardware/system key (home, lock, volume-up, volume-down, siri)."""

    @abstractmethod
    def screenshot(self, out_path: str) -> str:
        """Capture a raw PNG screenshot to `out_path` and return the path."""

    @abstractmethod
    def open_app(
        self,
        target: str,
        env: dict[str, str] | None = None,
        restart: bool = False,
        args: list[str] | None = None,
    ) -> dict[str, Any]:
        """Launch a bundle ID (optionally with restart, env vars, & launch args) or open a URL/deep link."""

    def terminate_app(self, bundle_id: str) -> dict[str, Any]:
        """Terminate a running app by bundle ID."""
        raise BackendError(f"`terminate_app` is not implemented for backend '{self.name}'.")

    def get_state(self) -> dict[str, Any]:
        """Return device/backend runtime state."""
        w, h = self.get_screen_size()
        return {
            "udid": self.device.udid,
            "name": self.device.name,
            "kind": self.device.kind,
            "backend": self.name,
            "tier": self.tier,
            "fallback_reason": self.fallback_reason,
            "screen": {"width": w, "height": h},
        }

    def close(self) -> None:
        """Release any persistent child processes or network connections."""


# ---------------------------------------------------------------------------
# Backend selection & process-wide warm cache (reused inside `iap daemon`)
# ---------------------------------------------------------------------------

_CACHE_LOCK = threading.Lock()
_CACHE_GENERATION = 0
_BACKEND_CACHE: dict[tuple[str, str, str], IOSBackend] = {}


def cached_backend_keys() -> list[str]:
    with _CACHE_LOCK:
        return [f"{udid}:{name}" for (udid, name, _url) in _BACKEND_CACHE.keys()]


def pop_cached_backends(udid: str | None = None) -> list[IOSBackend]:
    """Remove matching backends from the warm cache without closing them yet.

    Callers may close returned backends immediately when idle, or defer closing
    until an in-flight daemon execution finishes holding `exec_lock`.
    """
    global _CACHE_GENERATION
    popped: list[IOSBackend] = []
    with _CACHE_LOCK:
        _CACHE_GENERATION += 1
        keys = [k for k in _BACKEND_CACHE if udid is None or k[0] == udid]
        for k in keys:
            be = _BACKEND_CACHE.pop(k, None)
            if be is not None:
                popped.append(be)
    return popped


def invalidate_backend(udid: str | None = None) -> None:
    for be in pop_cached_backends(udid):
        try:
            be.close()
        except Exception:
            pass


def close_all_backends() -> None:
    invalidate_backend(None)


def select_backend(
    device: DeviceInfo,
    preference: str = "auto",
    wda_url: str | None = None,
) -> IOSBackend:
    """Instantiate the best backend for `device` following the documented fallback ladder.

    Simulator ladder:
      S2: `SimulatorBackend` with persistent `axe serve` daemon (+ `simctl`)
      S3: `SimulatorBackend` in `simctl`-only mode when `axe` is not installed

    Physical device ladder:
      L2: `WDABackend` (tuned WebDriverAgent) when WDA is reachable on `wda_url`
      L3: `CoreDeviceBackend` (zero-signing `pymobiledevice3`) when WDA is unavailable
    """
    from .coredevice import CoreDeviceBackend
    from .simulator import SimulatorBackend
    from .wda import WDABackend

    pref = (preference or os.environ.get("IAP_BACKEND") or "auto").strip().lower()
    url = wda_url or os.environ.get("IAP_WDA_URL") or "http://127.0.0.1:8100"

    if pref == "simulator":
        if device.kind != "simulator":
            raise BackendError(f"Backend 'simulator' requires an iOS Simulator, but {device.udid} is physical.")
        return SimulatorBackend(device)

    if pref == "wda":
        be = WDABackend(device, base_url=url)
        be.ensure_reachable()
        return be

    if pref == "coredevice":
        if device.kind == "simulator":
            raise BackendError("Backend 'coredevice' only applies to physical iOS devices.")
        return CoreDeviceBackend(device)

    if pref != "auto":
        raise BackendError(f"Unknown backend '{pref}'. Use auto, simulator, wda, or coredevice.")

    # Auto-selection
    if device.kind == "simulator":
        be = SimulatorBackend(device)
        if not find_executable("axe"):
            be.tier = "S3"
            be.fallback_reason = (
                "AXe CLI not found on PATH; running in S3 simctl-only fallback "
                "(install with `brew install cameroncooke/axe/axe` for fast accessibility trees and gestures)."
            )
        return be

    # Physical device: prefer Tuned WDA (L2) if reachable, else degrade to CoreDevice (L3)
    wda = WDABackend(device, base_url=url)
    if wda.is_reachable(timeout=1.2):
        return wda

    if pymobiledevice3_cmd():
        cd = CoreDeviceBackend(device)
        cd.tier = "L3"
        cd.fallback_reason = (
            f"WDA not reachable at {url}; degraded to L3 CoreDevice (pymobiledevice3, no Apple Developer signing needed). "
            "Screenshots and coordinate tap/drag work; start WDA + `pymobiledevice3 usbmux forward 8100 8100` for full UI tree and text input."
        )
        return cd

    raise DeviceError(
        f"Physical device {device.name} ({device.udid}) has no reachable backend: "
        f"WDA is not responding at {url} and `pymobiledevice3` is not installed. "
        "Run `iap doctor` for step-by-step setup instructions."
    )


def get_backend(
    device: DeviceInfo,
    preference: str = "auto",
    wda_url: str | None = None,
) -> IOSBackend:
    """Return a cached (warm) backend instance for `(device.udid, preference, wda_url)`."""
    pref = (preference or os.environ.get("IAP_BACKEND") or "auto").strip().lower()
    url = wda_url or os.environ.get("IAP_WDA_URL") or "http://127.0.0.1:8100"
    key = (device.udid, pref, url)

    with _CACHE_LOCK:
        cached = _BACKEND_CACHE.get(key)
        if cached is not None:
            return cached
        gen = _CACHE_GENERATION

    be = select_backend(device, preference=pref, wda_url=url)
    to_close: IOSBackend | None = None
    with _CACHE_LOCK:
        if _CACHE_GENERATION == gen:
            existing = _BACKEND_CACHE.get(key)
            if existing is not None:
                to_close = be
                be = existing
            else:
                _BACKEND_CACHE[key] = be
        # If _CACHE_GENERATION changed while select_backend() was running, a concurrent
        # pop_cached_backends()/invalidate_backend() occurred; do not clobber it.
    if to_close is not None:
        try:
            to_close.close()
        except Exception:
            pass
    return be
