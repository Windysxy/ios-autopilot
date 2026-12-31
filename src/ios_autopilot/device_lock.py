"""Cross-process re-entrant single-device write mutex."""

from __future__ import annotations

import contextlib
import os
import re
import tempfile
import threading
import time
from collections.abc import Iterator
from pathlib import Path

try:
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None  # type: ignore[assignment]


DEFAULT_LOCK_TIMEOUT = 10.0
_POLL_INTERVAL_SEC = 0.02

_LOCAL = threading.local()
_FALLBACK_LOCKS_GUARD = threading.Lock()
_FALLBACK_LOCKS: dict[str, threading.RLock] = {}


class DeviceLockTimeoutError(RuntimeError):
    """Raised when a device write lock cannot be acquired within the timeout."""

    code: str = "device_busy"
    error_code: str = "device_busy"

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.code = "device_busy"
        self.error_code = "device_busy"


def _safe_udid(udid: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "_", udid or "default")


def _lock_path(udid: str) -> Path:
    lock_dir = Path(tempfile.gettempdir()) / "ios-autopilot-locks"
    lock_dir.mkdir(parents=True, exist_ok=True)
    return lock_dir / f"{_safe_udid(udid)}.lock"


def default_lock_timeout() -> float:
    raw = os.environ.get("IAP_LOCK_TIMEOUT", "").strip()
    if not raw:
        return DEFAULT_LOCK_TIMEOUT
    try:
        val = float(raw)
        return max(0.0, val)
    except ValueError:
        return DEFAULT_LOCK_TIMEOUT


def _thread_counts() -> dict[str, int]:
    counts = getattr(_LOCAL, "counts", None)
    if counts is None:
        counts = {}
        _LOCAL.counts = counts
    return counts


def _get_fallback_lock(key: str) -> threading.RLock:
    with _FALLBACK_LOCKS_GUARD:
        lk = _FALLBACK_LOCKS.get(key)
        if lk is None:
            lk = threading.RLock()
            _FALLBACK_LOCKS[key] = lk
        return lk


@contextlib.contextmanager
def device_write_lock(udid: str, timeout: float | None = None) -> Iterator[None]:
    """Acquire an exclusive, re-entrant cross-process write lock for `udid`.

    Re-entrant within the same thread (so nested helpers such as `action_type` -> `action_click`
    or `batch` steps never deadlock), while blocking concurrent threads and processes.
    """
    eff_timeout = default_lock_timeout() if timeout is None else max(0.0, float(timeout))
    key = _safe_udid(udid)
    counts = _thread_counts()

    if counts.get(key, 0) > 0:
        counts[key] += 1
        try:
            yield
        finally:
            counts[key] -= 1
            if counts[key] <= 0:
                counts.pop(key, None)
        return

    deadline = time.monotonic() + eff_timeout

    if fcntl is not None:
        path = _lock_path(udid)
        fd = os.open(str(path), os.O_CREAT | os.O_RDWR, 0o600)
        acquired = False
        try:
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    acquired = True
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise DeviceLockTimeoutError(
                            f"Device '{udid}' is busy (could not acquire write lock within {eff_timeout:.2f}s)."
                        ) from None
                    time.sleep(_POLL_INTERVAL_SEC)

            counts[key] = 1
            try:
                yield
            finally:
                counts[key] -= 1
                if counts[key] <= 0:
                    counts.pop(key, None)
        finally:
            if acquired:
                try:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                except OSError:
                    pass
            try:
                os.close(fd)
            except OSError:
                pass
        return

    # Fallback when fcntl is unavailable (e.g. non-POSIX platforms)
    rlock = _get_fallback_lock(key)
    acquired = False
    while True:
        if rlock.acquire(blocking=False):
            acquired = True
            break
        if time.monotonic() >= deadline:
            raise DeviceLockTimeoutError(
                f"Device '{udid}' is busy (could not acquire write lock within {eff_timeout:.2f}s)."
            )
        time.sleep(_POLL_INTERVAL_SEC)

    counts[key] = 1
    try:
        yield
    finally:
        counts[key] -= 1
        if counts[key] <= 0:
            counts.pop(key, None)
        if acquired:
            rlock.release()
