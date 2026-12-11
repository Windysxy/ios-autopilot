"""iOS Simulator backend backed by persistent `axe serve` daemon + `xcrun simctl`."""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import threading
import time
from typing import Any

from ..device import (
    find_executable,
    sim_launch,
    sim_open_url,
    sim_screenshot,
)
from ..models import DeviceInfo, TreeSnapshot
from ..ui_tree import parse_axe_json
from .base import BackendError, IOSBackend


class _AxeServeSession:
    """Maintains a single warm `axe serve --udid <UDID>` child process.

    Benchmarks show this reduces Simulator `describe-ui` latency from ~2.3s
    (cold CLI) down to ~150ms per call (5x faster end-to-end).
    """

    def __init__(self, axe_bin: str, udid: str) -> None:
        self.axe_bin = axe_bin
        self.udid = udid
        self._proc: subprocess.Popen[str] | None = None
        self._lock = threading.Lock()

    def _ensure_started(self) -> subprocess.Popen[str]:
        if self._proc is not None and self._proc.poll() is None:
            return self._proc

        self.close()
        proc = subprocess.Popen(
            [self.axe_bin, "serve", "--udid", self.udid],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )
        # Wait for the initial ready JSON line
        if proc.stdout is None:
            proc.kill()
            raise BackendError("Failed to open stdout pipe for `axe serve`.")
        ready_line = proc.stdout.readline()
        if not ready_line:
            err = (proc.stderr.read() if proc.stderr else "").strip()
            proc.kill()
            raise BackendError(f"`axe serve --udid {self.udid}` exited during startup: {err}")
        try:
            ready_obj = json.loads(ready_line)
            if ready_obj.get("error"):
                raise BackendError(f"`axe serve` startup error: {ready_obj['error']}")
        except json.JSONDecodeError:
            # Tolerate non-JSON banner lines if a future AXe version emits one
            pass

        self._proc = proc
        return proc

    def execute(self, command_line: str) -> dict[str, Any]:
        with self._lock:
            last_err: Exception | None = None
            for attempt in range(2):
                proc = self._ensure_started()
                assert proc.stdin is not None and proc.stdout is not None
                try:
                    proc.stdin.write(command_line.strip() + "\n")
                    proc.stdin.flush()
                    line = proc.stdout.readline()
                    if not line:
                        raise EOFError("axe serve closed stdout unexpectedly")
                    data = json.loads(line)
                    if isinstance(data, dict) and data.get("error"):
                        raise BackendError(f"AXe command `{command_line}` failed: {data['error']}")
                    return data if isinstance(data, dict) else {"result": data}
                except (BrokenPipeError, EOFError, OSError, json.JSONDecodeError) as exc:
                    last_err = exc
                    self.close()
                    if attempt == 0:
                        continue
            raise BackendError(f"`axe serve` failed on `{command_line}`: {last_err}")

    def close(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        try:
            if proc.stdin:
                proc.stdin.close()
        except Exception:
            pass
        try:
            proc.terminate()
            proc.wait(timeout=2.0)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass


class SimulatorBackend(IOSBackend):
    """Simulator automation via `axe serve` (S2) with graceful `simctl` fallback (S3)."""

    name = "simulator"
    tier = "S2"

    def __init__(self, device: DeviceInfo) -> None:
        super().__init__(device)
        self._axe_bin = find_executable("axe")
        self._session: _AxeServeSession | None = (
            _AxeServeSession(self._axe_bin, device.udid) if self._axe_bin else None
        )
        self._screen_size: tuple[int, int] | None = None

    def _require_axe(self, action: str) -> _AxeServeSession:
        if self._session is None:
            raise BackendError(
                f"Cannot perform `{action}` in S3 simctl-only fallback because `axe` is not installed. "
                "Install AXe with: brew install cameroncooke/axe/axe"
            )
        return self._session

    def get_screen_size(self) -> tuple[int, int]:
        if self._screen_size is not None:
            return self._screen_size
        if self._session is not None:
            try:
                res = self._session.execute("displays")
                items = (res.get("data") or {}).get("result") or res.get("result") or []
                if isinstance(items, list) and items:
                    first = items[0]
                    w = int(round(float(first.get("width") or first.get("widthPoints") or 0)))
                    h = int(round(float(first.get("height") or first.get("heightPoints") or 0)))
                    if w > 0 and h > 0:
                        self._screen_size = (w, h)
                        return self._screen_size
            except Exception:
                pass
        # Default modern iPhone logical size if displays query unavailable
        return (393, 852)

    def get_tree(
        self,
        interactive_only: bool = False,
        include_offscreen: bool = False,
        max_elements: int = 120,
    ) -> TreeSnapshot:
        sess = self._require_axe("tree")
        t0 = time.perf_counter()
        raw = sess.execute("describe-ui --minimal-keys")
        elapsed_ms = (time.perf_counter() - t0) * 1000
        w, h = self._screen_size or (0, 0)
        snap = parse_axe_json(
            raw,
            udid=self.device.udid,
            screen_width=w,
            screen_height=h,
            interactive_only=interactive_only,
            include_offscreen=include_offscreen,
            max_elements=max_elements,
            backend="simulator(axe-serve)",
            elapsed_ms=elapsed_ms,
        )
        if snap.screen_width > 0 and snap.screen_height > 0:
            self._screen_size = (snap.screen_width, snap.screen_height)
        return snap

    def tap(self, x: int, y: int) -> dict[str, Any]:
        sess = self._require_axe("tap")
        t0 = time.perf_counter()
        sess.execute(f"tap -x {x} -y {y}")
        return {
            "ok": True,
            "x": x,
            "y": y,
            "backend": self.name,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
        }

    def type_text(self, text: str, clear: bool = False) -> dict[str, Any]:
        sess = self._require_axe("type")
        t0 = time.perf_counter()
        if clear:
            # Cmd+A then Delete (HID 4 = A, 42 = Delete/Backspace)
            sess.execute("key-combo --modifiers 227 --key 4")
            sess.execute("key 42")

        # Pure printable ASCII can use fast `axe type`; Unicode/Chinese uses simctl pbcopy + Cmd+V
        is_ascii = all(32 <= ord(ch) <= 126 for ch in text)
        method = "axe-type"
        if is_ascii and text:
            sess.execute(f"type {shlex.quote(text)}")
        elif text:
            method = "simctl-pbcopy+paste"
            subprocess.run(
                ["xcrun", "simctl", "pbcopy", self.device.udid],
                input=text,
                text=True,
                timeout=10.0,
                check=True,
            )
            # Cmd+V (HID 227 = Left Command, 25 = V)
            sess.execute("key-combo --modifiers 227 --key 25")

        return {
            "ok": True,
            "text": text,
            "cleared": clear,
            "method": method,
            "backend": self.name,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
        }

    def swipe(self, x1: int, y1: int, x2: int, y2: int, duration_s: float = 0.35) -> dict[str, Any]:
        sess = self._require_axe("swipe")
        t0 = time.perf_counter()
        dur = max(0.05, min(5.0, float(duration_s)))
        sess.execute(
            f"swipe --start-x {x1} --start-y {y1} --end-x {x2} --end-y {y2} --duration {dur:.2f}"
        )
        return {
            "ok": True,
            "from": [x1, y1],
            "to": [x2, y2],
            "duration_s": dur,
            "backend": self.name,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
        }

    def press_key(self, key: str) -> dict[str, Any]:
        sess = self._require_axe("key")
        norm = key.strip().lower()
        button_map = {
            "home": "home",
            "lock": "lock",
            "power": "lock",
            "siri": "siri",
            "side": "side-button",
            "apple-pay": "apple-pay",
        }
        hid_map = {
            "enter": 40,
            "return": 40,
            "escape": 41,
            "esc": 41,
            "backspace": 42,
            "delete": 42,
            "tab": 43,
            "space": 44,
        }
        t0 = time.perf_counter()
        if norm in button_map:
            sess.execute(f"button {button_map[norm]}")
        elif norm in hid_map:
            sess.execute(f"key {hid_map[norm]}")
        else:
            raise BackendError(
                f"Unsupported Simulator key '{key}'. "
                f"Supported: {', '.join(sorted([*button_map.keys(), *hid_map.keys()]))}."
            )
        return {
            "ok": True,
            "key": norm,
            "backend": self.name,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
        }

    def screenshot(self, out_path: str) -> str:
        # `xcrun simctl io screenshot` works in both S2 and S3 and writes crisp PNG in ~120ms
        return sim_screenshot(self.device.udid, out_path)

    def open_app(self, target: str) -> dict[str, Any]:
        if "://" in target:
            res = sim_open_url(self.device.udid, target)
            res["backend"] = self.name
            return res
        res = sim_launch(self.device.udid, target)
        res["backend"] = self.name
        return res

    def close(self) -> None:
        if self._session is not None:
            self._session.close()
