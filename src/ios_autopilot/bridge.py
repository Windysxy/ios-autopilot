"""HTTP client for the optional in-app `#if DEBUG` AIDebugBridge.

On iOS Simulator, the app's NWListener on `127.0.0.1:<port>` shares the Mac's
localhost directly (zero port forwarding required, ~9ms per call).
On a physical iPhone, forward the port over USB with:
    pymobiledevice3 usbmux forward <port> <port>
"""

from __future__ import annotations

import http.client
import json
import os
import time
import urllib.parse
from typing import Any

DEFAULT_BRIDGE_PORT = 18282


class BridgeError(RuntimeError):
    """Raised when the in-app #if DEBUG bridge is unreachable or returns an error."""


class BridgeClient:
    """Lightweight stdlib HTTP client for `#if DEBUG` AIDebugBridge."""

    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int | None = None,
        timeout: float = 3.0,
    ) -> None:
        self.host = host
        if port is None:
            env_port = os.environ.get("IAP_BRIDGE_PORT")
            port = int(env_port) if env_port and env_port.isdigit() else DEFAULT_BRIDGE_PORT
        self.port = port
        self.timeout = timeout

    def call(
        self,
        path: str,
        method: str = "GET",
        params: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Send an HTTP request to the in-app debug bridge and return parsed JSON."""
        if not path.startswith("/"):
            path = "/" + path
        if params:
            query = urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})
            sep = "&" if "?" in path else "?"
            path = f"{path}{sep}{query}"

        headers: dict[str, str] = {"Accept": "application/json"}
        payload_bytes: bytes | None = None
        if body is not None:
            payload_bytes = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"

        t0 = time.perf_counter()
        conn = http.client.HTTPConnection(self.host, self.port, timeout=self.timeout)
        try:
            conn.request(method.upper(), path, body=payload_bytes, headers=headers)
            resp = conn.getresponse()
            raw = resp.read().decode("utf-8", errors="replace").strip()
            status = resp.status
        except (OSError, http.client.HTTPException) as exc:
            raise BridgeError(
                f"Cannot reach AIDebugBridge at http://{self.host}:{self.port}{path}: {exc}. "
                "Make sure your Debug build includes AIDebugBridge and is in the foreground "
                f"(on a physical iPhone, also run `pymobiledevice3 usbmux forward {self.port} {self.port}`)."
            ) from exc
        finally:
            conn.close()

        elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
        data: Any
        if raw:
            try:
                data = json.loads(raw)
            except json.JSONDecodeError:
                data = {"raw": raw}
        else:
            data = {}

        if status >= 400:
            raise BridgeError(f"Bridge returned HTTP {status} for {path}: {data}")

        if isinstance(data, dict):
            return {"ok": True, "status": status, "elapsed_ms": elapsed_ms, "data": data}
        return {"ok": True, "status": status, "elapsed_ms": elapsed_ms, "data": {"result": data}}

    def is_reachable(self) -> bool:
        try:
            self.ping()
            return True
        except BridgeError:
            return False

    def ping(self) -> dict[str, Any]:
        return self.call("/debug/ping")

    def state(self) -> dict[str, Any]:
        return self.call("/debug/state")

    def route(self, target: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        query = {"path": target}
        if params:
            query.update(params)
        return self.call("/debug/route", method="POST", params=query)

    def reset(self) -> dict[str, Any]:
        return self.call("/debug/reset", method="POST")
