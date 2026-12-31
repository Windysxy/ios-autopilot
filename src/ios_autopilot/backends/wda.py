"""Tuned WebDriverAgent (WDA) HTTP backend for physical iPhones and simulators.

Automatically applies verified speed and stability safeguards:
  1. `/session/{id}/appium/settings`:
       - waitForIdleTimeout = 0
       - animationCoolOffTimeout = 0
       - snapshotMaxDepth = 50
  2. Always fetches `/source?excluded_attributes=visible` with a shorter
     single-attempt timeout (default 12s, no blind 60s retry on animated pages).
  3. Quiescence anti-hang mode management: tracks `defaultActiveApplication`
     (`"auto"` vs `"com.apple.springboard"`). On coordinate tap/swipe/type
     timeouts (e.g. video playback or looping animations), automatically switches
     to `"com.apple.springboard"` to bypass quiescence, and restores `"auto"`
     before `get_tree()` or `open_app(url)`.
  4. DVT screenshot fallback: if WDA `/screenshot` times out because WDA's main
     thread is blocked by an animation page, automatically falls back to
     `pymobiledevice3 developer dvt screenshot`.
"""

from __future__ import annotations

import base64
import http.client
import json
import os
import re
import socket
import time
import urllib.parse
from pathlib import Path
from typing import Any

from ..device import (
    DeviceError,
    physical_launch,
    physical_terminate,
    pmd3_tunnel_args,
    pymobiledevice3_cmd,
    run_cmd,
    sim_launch,
    sim_terminate,
)
from ..models import DeviceInfo, TreeSnapshot
from ..ui_tree import parse_wda_xml
from .base import BackendError, IOSBackend


_SESSION_PATH_RE = re.compile(r"^/session/([^/]+)(/.*)?$")
_STALE_SESSION_PHRASES = (
    "invalid session",
    "session does not exist",
    "no such session",
)
_NON_SESSION_404_ERRORS = (
    "no such element",
    "no such window",
    "no such alert",
    "no such frame",
    "unknown command",
    "stale element reference",
)
_DEAD_KEEPALIVE_EXCS = (
    http.client.RemoteDisconnected,
    http.client.BadStatusLine,
    ConnectionResetError,
    BrokenPipeError,
)


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    try:
        return float(raw) if raw else default
    except ValueError:
        return default


class WDABackend(IOSBackend):
    """Persistent HTTP keep-alive client for Appium WebDriverAgent."""

    name = "wda"
    tier = "L2"

    def __init__(self, device: DeviceInfo, base_url: str = "http://127.0.0.1:8100", timeout: float = 20.0) -> None:
        super().__init__(device)
        self.base_url = base_url.rstrip("/")
        parsed = urllib.parse.urlparse(self.base_url)
        self._host = parsed.hostname or "127.0.0.1"
        self._port = parsed.port or (443 if parsed.scheme == "https" else 8100)
        self._timeout = timeout
        self._conn: http.client.HTTPConnection | None = None
        self._session_id: str | None = None
        self._tuned = False
        self._active_app_mode: str = "auto"
        self._screen_size: tuple[int, int] | None = None
        self._in_session_recovery: bool = False
        self._wedged_until: float = 0.0
        self.last_screenshot_via: str = "wda"
        self.last_screenshot_reason: str | None = None

    def is_wda_wedged(self) -> bool:
        return time.monotonic() < self._wedged_until

    def wda_cooldown_remaining(self) -> float:
        return max(0.0, self._wedged_until - time.monotonic())

    def mark_wda_wedged(self, duration: float | None = None) -> None:
        sec = _env_float("IAP_WDA_COOLDOWN_SEC", 15.0) if duration is None else float(duration)
        if sec <= 0:
            self._wedged_until = 0.0
            return
        self._wedged_until = time.monotonic() + sec

    def _invalidate_session(self) -> None:
        self._session_id = None
        self._tuned = False
        self._active_app_mode = "auto"
        self._wedged_until = 0.0
        self._reset_conn()

    def _get_conn(self) -> http.client.HTTPConnection:
        if self._conn is None:
            self._conn = http.client.HTTPConnection(self._host, self._port, timeout=self._timeout)
        return self._conn

    def _reset_conn(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:
                pass
            self._conn = None

    def _request(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
        timeout: float | None = None,
        retries: int = 2,
    ) -> dict[str, Any]:
        payload = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        headers = {"Accept": "application/json"}
        if payload is not None:
            headers["Content-Type"] = "application/json"

        attempts = max(1, retries)
        attempt = 0
        session_recovered = False
        conn_recovered = False
        cur_path = path
        eff_timeout = timeout if timeout is not None else self._timeout
        last_exc: Exception | None = None
        while attempt < attempts:
            session_match = _SESSION_PATH_RE.match(cur_path)
            conn = self._get_conn()
            conn.timeout = eff_timeout
            try:
                conn.request(method.upper(), cur_path, body=payload, headers=headers)
                resp = conn.getresponse()
                raw = resp.read().decode("utf-8", errors="replace")
                status = resp.status
                try:
                    data = json.loads(raw) if raw.strip() else {}
                except json.JSONDecodeError as exc:
                    if status >= 400:
                        data = {"value": raw.strip()}
                    else:
                        raise BackendError(f"WDA returned invalid JSON for {cur_path}: {exc}") from exc
                if status >= 400:
                    val = data.get("value") if isinstance(data, dict) else data
                    low_val = str(val).lower()
                    has_stale_phrase = any(phrase in low_val for phrase in _STALE_SESSION_PHRASES)
                    err_name = str(val.get("error") or "").lower() if isinstance(val, dict) else ""
                    is_non_session_404 = (
                        status == 404
                        and not has_stale_phrase
                        and any(e in err_name for e in _NON_SESSION_404_ERRORS)
                    )
                    is_stale_session = bool(
                        session_match
                        and (
                            has_stale_phrase
                            or (status == 404 and not is_non_session_404)
                        )
                    )
                    if is_stale_session and not session_recovered and not self._in_session_recovery:
                        session_recovered = True
                        suffix = session_match.group(2) or ""
                        self._in_session_recovery = True
                        try:
                            self._invalidate_session()
                            new_sid = self._ensure_session()
                        finally:
                            self._in_session_recovery = False
                        cur_path = f"/session/{new_sid}{suffix}"
                        continue
                    raise BackendError(f"WDA HTTP {status} on {method} {cur_path}: {val}")
                return data if isinstance(data, dict) else {"value": data}
            except (TimeoutError, socket.timeout) as exc:
                last_exc = exc
                self._reset_conn()
                attempt += 1
                if attempt < attempts:
                    continue
                raise TimeoutError(f"WDA timed out after {eff_timeout:.1f}s on {method} {cur_path}") from exc
            except (http.client.HTTPException, OSError) as exc:
                last_exc = exc
                self._reset_conn()
                if session_match and not session_recovered and not self._in_session_recovery:
                    session_recovered = True
                    suffix = session_match.group(2) or ""
                    self._in_session_recovery = True
                    try:
                        self._invalidate_session()
                        new_sid = self._ensure_session()
                    finally:
                        self._in_session_recovery = False
                    cur_path = f"/session/{new_sid}{suffix}"
                    continue
                if not session_match and isinstance(exc, _DEAD_KEEPALIVE_EXCS) and not conn_recovered:
                    conn_recovered = True
                    continue
                attempt += 1
                if attempt < attempts:
                    continue

        raise BackendError(
            f"Cannot reach WebDriverAgent at {self.base_url}{cur_path}: {last_exc}. "
            "Start WDA with `iap wda start` (or forward port 8100 via `pymobiledevice3 usbmux forward 8100 8100`)."
        )

    def is_reachable(self, timeout: float = 1.5) -> bool:
        try:
            self._request("GET", "/status", timeout=timeout, retries=1)
            return True
        except Exception:
            return False

    def ensure_reachable(self) -> dict[str, Any]:
        return self._request("GET", "/status", timeout=3.0, retries=1)

    def _ensure_session(self) -> str:
        if self._session_id:
            return self._session_id

        status = self._request("GET", "/status")
        sid = status.get("sessionId")
        if not sid:
            created = self._request("POST", "/session", body={"capabilities": {}})
            sid = created.get("sessionId") or (created.get("value") or {}).get("sessionId")
        if not sid:
            raise BackendError(f"WDA did not return a sessionId: {status}")

        self._session_id = str(sid)
        self._apply_speed_settings()
        return self._session_id

    def _apply_speed_settings(self) -> None:
        if self._tuned or not self._session_id:
            return
        try:
            self._request(
                "POST",
                f"/session/{self._session_id}/appium/settings",
                body={
                    "settings": {
                        "waitForIdleTimeout": 0,
                        "animationCoolOffTimeout": 0,
                        "snapshotMaxDepth": 50,
                        "defaultActiveApplication": "auto",
                    }
                },
                retries=1,
            )
            self._active_app_mode = "auto"
            self._tuned = True
        except Exception:
            self._tuned = True

    def _use_proactive_fast_touch(self) -> bool:
        """Default to proactive SpringBoard mode for physical tap/swipe (opt-out via IAP_WDA_FAST_INPUT=0)."""
        raw = os.environ.get("IAP_WDA_FAST_INPUT", "").strip().lower()
        if raw in ("0", "false", "no"):
            return False
        if raw in ("1", "true", "yes"):
            return True
        return self.device.kind == "physical"

    def _set_active_app_mode(self, mode: str) -> None:
        """Toggle WDA `defaultActiveApplication` (`auto` vs `com.apple.springboard`)."""
        if mode == self._active_app_mode:
            return
        sid = self._ensure_session()
        try:
            self._request(
                "POST",
                f"/session/{sid}/appium/settings",
                body={"settings": {"defaultActiveApplication": mode}},
                timeout=4.0,
                retries=1,
            )
            self._active_app_mode = mode
        except Exception:
            pass

    def _run_with_quiescence_fallback(
        self,
        action_name: str,
        fn,
        proactive_springboard: bool = False,
    ) -> tuple[Any, bool]:
        """Run a coordinate/keyboard WDA action; bypass quiescence via SpringBoard proactively or on hang."""
        if proactive_springboard:
            self._set_active_app_mode("com.apple.springboard")

        try:
            return fn(), self._active_app_mode == "com.apple.springboard"
        except (TimeoutError, BackendError) as exc:
            msg = str(exc).lower()
            is_hang = isinstance(exc, TimeoutError) or "timed out" in msg or "quiesc" in msg
            if is_hang and self._active_app_mode != "com.apple.springboard":
                self._set_active_app_mode("com.apple.springboard")
                return fn(), True
            raise BackendError(f"WDA `{action_name}` failed: {exc}") from exc

    def get_screen_size(self) -> tuple[int, int]:
        if self._screen_size is not None:
            return self._screen_size
        self._ensure_session()
        if self.device.kind == "physical":
            # SpringBoard mode returns exact logical dimensions (~147ms, -40%) and never hangs on video pages
            self._set_active_app_mode("com.apple.springboard")
        try:
            sid = self._ensure_session()
            res = self._request("GET", f"/session/{sid}/window/size", timeout=5.0, retries=1)
            val = res.get("value") or {}
            w = int(val.get("width") or 390)
            h = int(val.get("height") or 844)
        except Exception:
            w, h = 390, 844
        self._screen_size = (w, h)
        return self._screen_size

    def get_tree(
        self,
        interactive_only: bool = False,
        include_offscreen: bool = False,
        include_containers: bool = False,
        top_window: bool = False,
        max_elements: int = 120,
    ) -> TreeSnapshot:
        self._ensure_session()
        # Always restore `auto` before fetching UI tree so we never capture SpringBoard by mistake
        self._set_active_app_mode("auto")
        tree_timeout = _env_float("IAP_WDA_TREE_TIMEOUT", 12.0)
        t0 = time.perf_counter()
        try:
            # Single-attempt shorter timeout: never waste 60s retrying on an animated/video screen
            res = self._request(
                "GET",
                "/source?excluded_attributes=visible",
                timeout=tree_timeout,
                retries=1,
            )
        except TimeoutError as exc:
            self.mark_wda_wedged()
            raise BackendError(
                f"WDA `GET /source` timed out after {tree_timeout:.0f}s — a video player, live feed, "
                "large unfiltered list, or continuous animation may be blocking WDA's main thread. "
                "超大列表或视频流请先筛选或改用 --xy "
                "(use `iap snap` which auto-falls back to DVT + `iap click --xy`, or run `iap wda restart`).",
                code="wda_wedged",
            ) from exc

        self._wedged_until = 0.0
        elapsed_ms = (time.perf_counter() - t0) * 1000
        xml_text = str(res.get("value") or "")
        w, h = self._screen_size or (0, 0)
        snap = parse_wda_xml(
            xml_text,
            udid=self.device.udid,
            screen_width=w,
            screen_height=h,
            interactive_only=interactive_only,
            include_offscreen=include_offscreen,
            include_containers=include_containers,
            top_window=top_window,
            max_elements=max_elements,
            backend="wda(tuned)",
            elapsed_ms=elapsed_ms,
        )
        if snap.screen_width > 0 and snap.screen_height > 0:
            self._screen_size = (snap.screen_width, snap.screen_height)
        return snap

    def tap(self, x: int, y: int) -> dict[str, Any]:
        self._ensure_session()
        input_timeout = _env_float("IAP_WDA_INPUT_TIMEOUT", 8.0)
        t0 = time.perf_counter()

        def _do() -> Any:
            sid = self._ensure_session()
            return self._request(
                "POST",
                f"/session/{sid}/actions",
                body={
                    "actions": [
                        {
                            "type": "pointer",
                            "id": "finger1",
                            "parameters": {"pointerType": "touch"},
                            "actions": [
                                {"type": "pointerMove", "duration": 0, "x": x, "y": y},
                                {"type": "pointerDown", "button": 0},
                                {"type": "pause", "duration": 60},
                                {"type": "pointerUp", "button": 0},
                            ],
                        }
                    ]
                },
                timeout=input_timeout,
                retries=1,
            )

        _, bypassed = self._run_with_quiescence_fallback(
            "tap",
            _do,
            proactive_springboard=self._use_proactive_fast_touch(),
        )
        res: dict[str, Any] = {
            "ok": True,
            "x": x,
            "y": y,
            "backend": self.name,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
        }
        if bypassed:
            res["quiescence_bypass"] = True
        return res

    def _try_native_clear(self, sid: str, timeout: float) -> bool:
        """Clear the focused field natively via `/element/active` + `/clear` (~600-900ms faster than 40 backspaces)."""
        try:
            active = self._request(
                "GET",
                f"/session/{sid}/element/active",
                timeout=min(4.0, timeout),
                retries=1,
            )
            val = active.get("value") or {}
            eid = (
                val.get("ELEMENT")
                or val.get("element-6066-11e4-a52e-4f735466cecf")
                if isinstance(val, dict)
                else None
            )
            if not eid:
                return False
            sid = self._ensure_session()
            self._request(
                "POST",
                f"/session/{sid}/element/{eid}/clear",
                body={},
                timeout=min(5.0, timeout),
                retries=1,
            )
            return True
        except Exception:
            return False

    def type_text(self, text: str, clear: bool = False, verify: bool = True) -> dict[str, Any]:
        self._ensure_session()
        input_timeout = _env_float("IAP_WDA_INPUT_TIMEOUT", 8.0)
        force_fast = os.environ.get("IAP_WDA_FAST_INPUT", "").strip().lower() in ("1", "true", "yes")
        if not force_fast:
            # Typing & active-element clear target the foreground app cleanly in `auto` mode
            self._set_active_app_mode("auto")
        t0 = time.perf_counter()
        clear_method: str | None = None

        def _do() -> Any:
            nonlocal clear_method
            sid = self._ensure_session()
            if clear:
                if self._try_native_clear(sid, input_timeout):
                    clear_method = "native"
                else:
                    clear_method = "backspaces"
                    sid = self._ensure_session()
                    self._request(
                        "POST",
                        f"/session/{sid}/wda/keys",
                        body={"value": ["\b"] * 40},
                        timeout=input_timeout,
                        retries=1,
                    )
            if text:
                sid = self._ensure_session()
                self._request(
                    "POST",
                    f"/session/{sid}/wda/keys",
                    body={"value": list(text)},
                    timeout=input_timeout,
                    retries=1,
                )

        _, bypassed = self._run_with_quiescence_fallback("type", _do, proactive_springboard=force_fast)
        res: dict[str, Any] = {
            "ok": True,
            "text": text,
            "cleared": clear,
            "backend": self.name,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
        }
        if clear_method:
            res["clear_method"] = clear_method
        if bypassed:
            res["quiescence_bypass"] = True
        return res

    def swipe(self, x1: int, y1: int, x2: int, y2: int, duration_s: float = 0.35) -> dict[str, Any]:
        self._ensure_session()
        input_timeout = _env_float("IAP_WDA_INPUT_TIMEOUT", 8.0)
        t0 = time.perf_counter()
        dur_ms = max(50, int(round(duration_s * 1000)))

        def _do() -> Any:
            sid = self._ensure_session()
            return self._request(
                "POST",
                f"/session/{sid}/actions",
                body={
                    "actions": [
                        {
                            "type": "pointer",
                            "id": "finger1",
                            "parameters": {"pointerType": "touch"},
                            "actions": [
                                {"type": "pointerMove", "duration": 0, "x": x1, "y": y1},
                                {"type": "pointerDown", "button": 0},
                                {"type": "pointerMove", "duration": dur_ms, "x": x2, "y": y2},
                                {"type": "pointerUp", "button": 0},
                            ],
                        }
                    ]
                },
                timeout=input_timeout,
                retries=1,
            )

        _, bypassed = self._run_with_quiescence_fallback(
            "swipe",
            _do,
            proactive_springboard=self._use_proactive_fast_touch(),
        )
        res: dict[str, Any] = {
            "ok": True,
            "from": [x1, y1],
            "to": [x2, y2],
            "duration_s": duration_s,
            "backend": self.name,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
        }
        if bypassed:
            res["quiescence_bypass"] = True
        return res

    def press_key(self, key: str) -> dict[str, Any]:
        sid = self._ensure_session()
        norm = key.strip().lower()
        t0 = time.perf_counter()
        if norm == "home":
            self._request("POST", "/wda/homescreen", body={})
        elif norm in ("lock", "power"):
            self._request("POST", f"/session/{sid}/wda/lock", body={})
        elif norm == "unlock":
            self._request("POST", f"/session/{sid}/wda/unlock", body={})
        elif norm in ("volume-up", "volumeup"):
            self._request("POST", f"/session/{sid}/wda/pressButton", body={"name": "volumeUp"})
        elif norm in ("volume-down", "volumedown"):
            self._request("POST", f"/session/{sid}/wda/pressButton", body={"name": "volumeDown"})
        else:
            raise BackendError(
                f"Unsupported WDA key '{key}'. Supported: home, lock, unlock, volume-up, volume-down."
            )
        return {
            "ok": True,
            "key": norm,
            "backend": self.name,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
        }

    def _dvt_screenshot_fallback(self, out_path: str) -> str | None:
        if self.device.kind != "physical":
            return None
        pmd3 = pymobiledevice3_cmd()
        if not pmd3:
            return None
        Path(out_path).parent.mkdir(parents=True, exist_ok=True)
        proc = run_cmd(
            [*pmd3, "developer", "dvt", "screenshot", *pmd3_tunnel_args(self.device.udid), out_path],
            timeout=15.0,
        )
        if proc.returncode == 0 and os.path.exists(out_path) and os.path.getsize(out_path) > 0:
            self.last_screenshot_via = "dvt_fallback"
            return out_path
        return None

    def screenshot(self, out_path: str) -> str:
        self.last_screenshot_reason = None
        if self.is_wda_wedged() and self.device.kind == "physical":
            self.last_screenshot_reason = "wda_cooldown"
            fallback = self._dvt_screenshot_fallback(out_path)
            if fallback:
                return fallback
            raise BackendError(
                "WDA is in wedge cooldown after a recent timeout and DVT screenshot fallback was unavailable.",
                code="wda_wedged",
            )

        shot_timeout = _env_float("IAP_WDA_SCREENSHOT_TIMEOUT", 8.0)
        try:
            res = self._request("GET", "/screenshot", timeout=shot_timeout, retries=1)
            b64 = str(res.get("value") or "")
            if not b64:
                raise BackendError("WDA `/screenshot` returned empty image data.")
            Path(out_path).parent.mkdir(parents=True, exist_ok=True)
            Path(out_path).write_bytes(base64.b64decode(b64))
            self.last_screenshot_via = "wda"
            return out_path
        except (TimeoutError, BackendError) as exc:
            if isinstance(exc, TimeoutError):
                self.mark_wda_wedged()
                self.last_screenshot_reason = "wda_timeout"
            # WDA main thread may be blocked by an animation page — bypass via DVT screenshot!
            fallback = self._dvt_screenshot_fallback(out_path)
            if fallback:
                return fallback
            raise BackendError(
                f"WDA `/screenshot` failed ({exc}) and DVT fallback was unavailable.",
                code="wda_wedged" if isinstance(exc, TimeoutError) else None,
            ) from exc

    def open_app(
        self,
        target: str,
        env: dict[str, str] | None = None,
        restart: bool = False,
        args: list[str] | None = None,
    ) -> dict[str, Any]:
        t0 = time.perf_counter()
        if "://" in target:
            if env:
                raise BackendError("--env is only supported when launching an app bundle ID, not a URL.")
            if args:
                raise BackendError("--arg is only supported when launching an app bundle ID, not a URL.")
            self._ensure_session()
            # Restore `auto` so URL Schemes route cleanly instead of conflicting with SpringBoard mode
            self._set_active_app_mode("auto")
            sid = self._ensure_session()
            self._request("POST", f"/session/{sid}/url", body={"url": target})
            return {
                "ok": True,
                "url": target,
                "backend": self.name,
                "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
            }

        if restart:
            try:
                self.terminate_app(target)
            except Exception:
                try:
                    if self.device.kind == "simulator":
                        sim_terminate(self.device.udid, target)
                    else:
                        physical_terminate(self.device.udid, target)
                except Exception:
                    pass
            # Avoid `devicectl --terminate-existing` (CoreDeviceError 10004) by waiting cleanly after terminate
            time.sleep(1.0)

        if env or args:
            try:
                if self.device.kind == "simulator":
                    res = sim_launch(self.device.udid, target, args=args, env=env)
                else:
                    if args:
                        res = physical_launch(self.device.udid, target, env=env, args=args)
                    else:
                        res = physical_launch(self.device.udid, target, env=env)
            except DeviceError as exc:
                raise BackendError(str(exc)) from exc
            res["backend"] = self.name
            res["elapsed_ms"] = round((time.perf_counter() - t0) * 1000, 1)
            if restart:
                res["restarted"] = True
            return res

        if restart and self.device.kind == "physical":
            try:
                res = physical_launch(self.device.udid, target)
                res["backend"] = self.name
                res["restarted"] = True
                res["elapsed_ms"] = round((time.perf_counter() - t0) * 1000, 1)
                return res
            except DeviceError:
                pass

        sid = self._ensure_session()
        self._request("POST", f"/session/{sid}/wda/apps/activate", body={"bundleId": target})
        res = {
            "ok": True,
            "bundle_id": target,
            "backend": self.name,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
        }
        if restart:
            res["restarted"] = True
        return res

    def terminate_app(self, bundle_id: str) -> dict[str, Any]:
        sid = self._ensure_session()
        t0 = time.perf_counter()
        res = self._request("POST", f"/session/{sid}/wda/apps/terminate", body={"bundleId": bundle_id})
        return {
            "ok": True,
            "bundle_id": bundle_id,
            "terminated": bool(res.get("value", True)),
            "backend": self.name,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
        }

    def get_state(self) -> dict[str, Any]:
        base = super().get_state()
        base["wda_active_app_mode"] = self._active_app_mode
        try:
            sid = self._ensure_session()
            app = self._request("GET", f"/session/{sid}/wda/activeAppInfo", timeout=4.0, retries=1).get("value") or {}
            sid = self._ensure_session()
            locked = self._request("GET", f"/session/{sid}/wda/locked", timeout=4.0, retries=1).get("value")
            base["active_app"] = {
                "bundle_id": app.get("bundleId", ""),
                "name": app.get("name", ""),
                "pid": app.get("pid"),
            }
            base["locked"] = bool(locked)
        except Exception as exc:
            base["state_warning"] = str(exc)
        return base

    def close(self) -> None:
        self._invalidate_session()
