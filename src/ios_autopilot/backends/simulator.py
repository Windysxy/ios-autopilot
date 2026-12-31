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
    sim_terminate,
)
from ..models import DeviceInfo, TreeSnapshot
from ..ui_tree import parse_axe_json
from .base import BackendError, IOSBackend

_HID_COMMANDS = {"tap", "swipe", "drag", "draw", "type", "button", "key", "key-sequence", "key-combo", "touch", "gesture"}
_TRANSIENT_HID_PATTERNS = (
    "dtuhid",
    "initial guest barrier",
    "guest barrier timed out",
    "hid client",
)
_TEXT_FIELD_ROLES = {"TextField", "SecureTextField", "SearchField", "TextView"}


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if raw.isdigit():
        return int(raw)
    return default


def _is_transient_hid_error(message: str) -> bool:
    low = (message or "").lower()
    return any(pat in low for pat in _TRANSIENT_HID_PATTERNS)


class _AxeServeSession:
    """Maintains a single warm `axe serve --udid <UDID>` child process.

    Benchmarks show this reduces Simulator `describe-ui` latency from ~2.3s
    (cold CLI) down to ~150ms per call (5x faster end-to-end).

    Includes two production safeguards:
    1. Auto-retries once (recycling the child process) on transient HID errors
       such as `DTUHID initial guest barrier timed out`.
    2. Auto-rotates the `axe serve` process after sustained HID calls or
       repeated slow HID latency to prevent long-session tap latency drift.
    """

    def __init__(self, axe_bin: str, udid: str) -> None:
        self.axe_bin = axe_bin
        self.udid = udid
        self._proc: subprocess.Popen[str] | None = None
        self._lock = threading.Lock()
        self._hid_calls = 0
        self._slow_hid_streak = 0
        self._rotations = 0

    def _rotate_threshold_calls(self) -> int:
        return _env_int("IAP_AXE_ROTATE_CALLS", 15)

    def _slow_threshold_ms(self) -> int:
        return _env_int("IAP_AXE_SLOW_MS", 2200)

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
            pass

        self._proc = proc
        self._hid_calls = 0
        self._slow_hid_streak = 0
        return proc

    def execute(self, command_line: str) -> dict[str, Any]:
        cmd_head = (command_line.strip().split(None, 1) or [""])[0].lower()
        is_hid = cmd_head in _HID_COMMANDS

        with self._lock:
            # Proactively rotate long-lived axe serve sessions before HID latency drifts
            rotate_limit = self._rotate_threshold_calls()
            if is_hid and self._proc is not None and (
                (rotate_limit > 0 and self._hid_calls >= rotate_limit)
                or self._slow_hid_streak >= 2
            ):
                self._rotations += 1
                self.close()

            last_err: Exception | None = None
            for attempt in range(2):
                proc = self._ensure_started()
                assert proc.stdin is not None and proc.stdout is not None
                t0 = time.perf_counter()
                try:
                    proc.stdin.write(command_line.strip() + "\n")
                    proc.stdin.flush()
                    line = proc.stdout.readline()
                    if not line:
                        raise EOFError("axe serve closed stdout unexpectedly")
                    data = json.loads(line)
                    if isinstance(data, dict) and data.get("error"):
                        err_msg = str(data["error"])
                        if attempt == 0 and _is_transient_hid_error(err_msg):
                            self._rotations += 1
                            self.close()
                            time.sleep(0.2)
                            continue
                        raise BackendError(f"AXe command `{command_line}` failed: {err_msg}")

                    if is_hid:
                        dt_ms = (time.perf_counter() - t0) * 1000.0
                        self._hid_calls += 1
                        if dt_ms >= self._slow_threshold_ms():
                            self._slow_hid_streak += 1
                        else:
                            self._slow_hid_streak = 0
                    return data if isinstance(data, dict) else {"result": data}
                except (BrokenPipeError, EOFError, OSError, json.JSONDecodeError) as exc:
                    last_err = exc
                    self.close()
                    if attempt == 0:
                        time.sleep(0.15)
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
        return (393, 852)

    def get_tree(
        self,
        interactive_only: bool = False,
        include_offscreen: bool = False,
        include_containers: bool = False,
        top_window: bool = False,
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
            include_containers=include_containers,
            top_window=top_window,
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

    def _snapshot_text_fields(self) -> list[tuple[str, str, str]]:
        """Capture current values of visible text inputs for non-ASCII paste verification."""
        try:
            snap = self.get_tree(interactive_only=False, max_elements=0)
            return [
                (el.role, el.identifier or el.label, el.value or el.label)
                for el in snap.elements
                if el.role in _TEXT_FIELD_ROLES
            ]
        except Exception:
            return []

    @staticmethod
    def _paste_succeeded(
        text: str,
        before: list[tuple[str, str, str]],
        after: list[tuple[str, str, str]],
    ) -> bool:
        probe = text.strip()
        if not probe:
            return True
        if any(probe in val for (_, _, val) in after):
            return True
        # Also accept if a text field value changed compared to before (e.g. SecureTextField bullet mask)
        if after and before != after:
            return True
        return False

    def type_text(self, text: str, clear: bool = False, verify: bool = True) -> dict[str, Any]:
        sess = self._require_axe("type")
        t0 = time.perf_counter()
        if clear:
            sess.execute("key-combo --modifiers 227 --key 4")
            sess.execute("key 42")

        is_ascii = all(32 <= ord(ch) <= 126 for ch in text)
        method = "axe-type"
        verified: bool | None = None
        warning: str | None = None

        if is_ascii and text:
            sess.execute(f"type {shlex.quote(text)}")
        elif text:
            method = "simctl-pbcopy+paste"
            before_fields = self._snapshot_text_fields() if verify else []

            subprocess.run(
                ["xcrun", "simctl", "pbcopy", self.device.udid],
                input=text,
                text=True,
                timeout=10.0,
                check=True,
            )
            sess.execute("key-combo --modifiers 227 --key 25")

            if verify:
                time.sleep(0.15)
                after_fields = self._snapshot_text_fields()
                if self._paste_succeeded(text, before_fields, after_fields):
                    verified = True
                else:
                    # Fallback once via `axe clipboard` + Cmd+V before warning
                    if self._axe_bin:
                        try:
                            subprocess.run(
                                [self._axe_bin, "clipboard", text, "--udid", self.device.udid],
                                capture_output=True,
                                text=True,
                                timeout=10.0,
                                check=False,
                            )
                            sess.execute("key-combo --modifiers 227 --key 25")
                            time.sleep(0.15)
                            after_fields = self._snapshot_text_fields()
                        except Exception:
                            pass
                    if self._paste_succeeded(text, before_fields, after_fields):
                        method = "axe-clipboard+paste"
                        verified = True
                    else:
                        verified = False
                        warning = (
                            "Non-ASCII paste (pbcopy + Cmd+V) did not appear to update any visible text field. "
                            "Check Simulator menu 'I/O -> Keyboard -> Connect Hardware Keyboard', ensure the field "
                            "has focus, or use ASCII input / WDA."
                        )

        res: dict[str, Any] = {
            "ok": True,
            "text": text,
            "cleared": clear,
            "method": method,
            "backend": self.name,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
        }
        if verified is not None:
            res["verified"] = verified
        if warning:
            res["warning"] = warning
        return res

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
        return sim_screenshot(self.device.udid, out_path)

    def open_app(
        self,
        target: str,
        env: dict[str, str] | None = None,
        restart: bool = False,
        args: list[str] | None = None,
    ) -> dict[str, Any]:
        if "://" in target:
            if env:
                raise BackendError("--env is only supported when launching an app bundle ID, not a URL.")
            if args:
                raise BackendError("--arg is only supported when launching an app bundle ID, not a URL.")
            res = sim_open_url(self.device.udid, target)
            res["backend"] = self.name
            return res
        if restart:
            sim_terminate(self.device.udid, target)
            time.sleep(0.5)
        res = sim_launch(self.device.udid, target, args=args, env=env)
        res["backend"] = self.name
        if restart:
            res["restarted"] = True
        return res

    def terminate_app(self, bundle_id: str) -> dict[str, Any]:
        res = sim_terminate(self.device.udid, bundle_id)
        res["backend"] = self.name
        return res

    def close(self) -> None:
        if self._session is not None:
            self._session.close()
