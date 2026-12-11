"""Execution backends for iOS Autopilot (Simulator, Tuned WDA, Zero-Signing CoreDevice)."""

from .base import (
    BackendError,
    IOSBackend,
    cached_backend_keys,
    close_all_backends,
    get_backend,
    invalidate_backend,
    select_backend,
)
from .coredevice import CoreDeviceBackend
from .simulator import SimulatorBackend
from .wda import WDABackend

__all__ = [
    "BackendError",
    "CoreDeviceBackend",
    "IOSBackend",
    "SimulatorBackend",
    "WDABackend",
    "cached_backend_keys",
    "close_all_backends",
    "get_backend",
    "invalidate_backend",
    "select_backend",
]
