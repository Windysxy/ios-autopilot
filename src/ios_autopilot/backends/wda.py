"""Tuned WebDriverAgent (WDA) HTTP backend for physical iPhones and simulators.

Automatically applies the verified speed tuning on session creation:
  1. `/session/{id}/appium/settings`:
       - waitForIdleTimeout = 0
       - animationCoolOffTimeout = 0
       - snapshotMaxDepth = 50
  2. Always fetches `/source?excluded_attributes=visible` (2x-4.3x faster on normal
     app pages, and >50x faster on iOS SpringBoard).
"""

from __future__ import annotations

import base64
import http.client
import json
import time
import urllib.parse
from pathlib import Path
from typing import Any

from ..models import DeviceInfo, TreeSnapshot
from ..ui_tree import parse_wda_xml
from .base import BackendError, IOSBackend


class WDABackend(IOSBackend):
    """Persistent HTTP keep-alive client for Appium WebDriverAgent."""

    name = "wda"
    tier = "L2"

    def __init__(self, device: DeviceInfo, base_url: str = "http://127.0.0.1:8100", timeout: float = 30.0) -> None:
        super().__init__(device)
        self.base_url = base_url.rstrip("/")
        parsed = urllib.parse.urlparse(self.base_url)
        self._host = parsed.hostname or "127.0.0.1"
        self._port = parsed.port or (443 if parsed.scheme == "https" else 8100)
        self._timeout = timeout
        self._conn: http.client.HTTPConnection | None = None
        self._session_id: str | None = None
        self._tuned = False
        self._screen_size: tuple[int, int] | None = None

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
    ) -> dict[str, Any]:
        payload = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        headers = {"Accept": "application/json"}
        if payload is not None:
            headers["Content-Type"] = "application/json"

        last_exc: Exception | None = None
        for attempt in range(2):
            conn = self._get_conn()
            if timeout is not None:
                conn.timeout = timeout
            try:
                conn.request(method.upper(), path, body=payload, headers=headers)
                resp = conn.getresponse()
                raw = resp.read().decode("utf-8", errors="replace")
                status = resp.status
                data = json.loads(raw) if raw.strip() else {}
                if status >= 400:
                    val = data.get("value") if isinstance(data, dict) else data
                    raise BackendError(f"WDA HTTP {status} on {method} {path}: {val}")
                return data if isinstance(data, dict) else {"value": data}
            except (http.client.HTTPException, OSError) as exc:
                last_exc = exc
                self._reset_conn()
                if attempt == 0:
                    continue
            except json.JSONDecodeError as exc:
                raise BackendError(f"WDA returned invalid JSON for {path}: {exc}") from exc

        raise BackendError(
            f"Cannot reach WebDriverAgent at {self.base_url}{path}: {last_exc}. "
            "Start WDA on the iPhone and forward port 8100 with `pymobiledevice3 usbmux forward 8100 8100`."
        )

    def is_reachable(self, timeout: float = 1.5) -> bool:
        try:
            self._request("GET", "/status", timeout=timeout)
            return True
        except Exception:
            return False

    def ensure_reachable(self) -> dict[str, Any]:
        return self._request("GET", "/status", timeout=3.0)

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
                    }
                },
            )
            self._tuned = True
        except Exception:
            # Older WDA builds may reject unknown keys; continue gracefully
            self._tuned = True

    def get_screen_size(self) -> tuple[int, int]:
        if self._screen_size is not None:
            return self._screen_size
        sid = self._ensure_session()
        res = self._request("GET", f"/session/{sid}/window/size")
        val = res.get("value") or {}
        w = int(val.get("width") or 390)
        h = int(val.get("height") or 844)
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
        t0 = time.perf_counter()
        # Critical optimization: skip expensive `visible` hit-testing on every node
        res = self._request("GET", "/source?excluded_attributes=visible")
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
        sid = self._ensure_session()
        t0 = time.perf_counter()
        self._request(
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
                            {"type": "pause", "duration": 40},
                            {"type": "pointerUp", "button": 0},
                        ],
                    }
                ]
            },
        )
        return {
            "ok": True,
            "x": x,
            "y": y,
            "backend": self.name,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
        }

    def type_text(self, text: str, clear: bool = False, verify: bool = True) -> dict[str, Any]:
        sid = self._ensure_session()
        t0 = time.perf_counter()
        if clear:
            # Send a batch of backspaces if clearing focused field via WDA keys
            self._request("POST", f"/session/{sid}/wda/keys", body={"value": ["\b"] * 40})
        if text:
            self._request("POST", f"/session/{sid}/wda/keys", body={"value": list(text)})
        return {
            "ok": True,
            "text": text,
            "cleared": clear,
            "backend": self.name,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
        }

    def swipe(self, x1: int, y1: int, x2: int, y2: int, duration_s: float = 0.35) -> dict[str, Any]:
        sid = self._ensure_session()
        t0 = time.perf_counter()
        dur_ms = max(50, int(round(duration_s * 1000)))
        self._request(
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
        )
        return {
            "ok": True,
            "from": [x1, y1],
            "to": [x2, y2],
            "duration_s": duration_s,
            "backend": self.name,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
        }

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

    def screenshot(self, out_path: str) -> str:
        res = self._request("GET", "/screenshot")
        b64 = str(res.get("value") or "")
        if not b64:
            raise BackendError("WDA `/screenshot` returned empty image data.")
        Path(out_path).parent.mkdir(parents=True, exist_ok=True)
        Path(out_path).write_bytes(base64.b64decode(b64))
        return out_path

    def open_app(self, target: str) -> dict[str, Any]:
        sid = self._ensure_session()
        t0 = time.perf_counter()
        if "://" in target:
            self._request("POST", f"/session/{sid}/url", body={"url": target})
            return {
                "ok": True,
                "url": target,
                "backend": self.name,
                "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
            }
        self._request("POST", f"/session/{sid}/wda/apps/activate", body={"bundleId": target})
        return {
            "ok": True,
            "bundle_id": target,
            "backend": self.name,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
        }

    def get_state(self) -> dict[str, Any]:
        base = super().get_state()
        try:
            sid = self._ensure_session()
            app = self._request("GET", f"/session/{sid}/wda/activeAppInfo").get("value") or {}
            locked = self._request("GET", f"/session/{sid}/wda/locked").get("value")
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
        self._reset_conn()
