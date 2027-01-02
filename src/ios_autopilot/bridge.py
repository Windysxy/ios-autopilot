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
import re
import socket
import subprocess
import tempfile
import time
import urllib.parse
from pathlib import Path
from typing import Any

from .device import pymobiledevice3_cmd

DEFAULT_BRIDGE_PORT = 18282
BRIDGE_AUTO_PORT_START = 18283
BRIDGE_AUTO_PORT_END = 18299


class BridgeError(RuntimeError):
    """Raised when the in-app #if DEBUG bridge is unreachable or returns an error."""


def _bridge_state_path(udid: str) -> Path:
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", udid or "default")
    d = Path(tempfile.gettempdir()) / "ios-autopilot-bridge"
    d.mkdir(parents=True, exist_ok=True)
    return d / f"{safe}.json"


def _load_bridge_state(udid: str) -> dict[str, Any]:
    path = _bridge_state_path(udid)
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _save_bridge_state(udid: str, state: dict[str, Any]) -> None:
    try:
        _bridge_state_path(udid).write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        pass


def _pid_alive(pid: int | None) -> bool:
    if not pid or pid <= 0:
        return False
    try:
        os.kill(int(pid), 0)
        return True
    except OSError:
        return False


def _probe_tcp_port(port: int, host: str = "127.0.0.1", timeout: float = 0.25) -> bool:
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            return True
    except OSError:
        return False


def ensure_physical_bridge_forward(
    udid: str,
    remote_port: int = DEFAULT_BRIDGE_PORT,
    preferred_local_port: int | None = None,
    ready_timeout: float = 1.5,
) -> int:
    """Ensure a background USB port forward exists for a physical device's AIDebugBridge.

    Reuses an existing live forward for `udid` when present. Otherwise prefers
    `preferred_local_port` (default 18282) when free, or scans `18283..18299` when
    occupied (e.g., by a Simulator app listening on localhost:18282).
    """
    eff_remote = int(remote_port)
    state = _load_bridge_state(udid)
    saved_local = state.get("local_port")
    saved_remote = state.get("remote_port")
    saved_pid = state.get("pid")
    if (
        saved_local is not None
        and int(saved_remote or eff_remote) == eff_remote
        and _pid_alive(saved_pid)
        and _probe_tcp_port(int(saved_local))
    ):
        return int(saved_local)

    # Collect ports actively used by other UDIDs
    state_dir = _bridge_state_path(udid).parent
    other_used_ports: set[int] = set()
    for p in state_dir.glob("*.json"):
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(data, dict) or data.get("udid") == udid:
            continue
        lp = data.get("local_port")
        if lp is None:
            continue
        try:
            lp_int = int(lp)
        except (TypeError, ValueError):
            continue
        if _pid_alive(data.get("pid")) or _probe_tcp_port(lp_int, timeout=0.15):
            other_used_ports.add(lp_int)

    pref = int(preferred_local_port) if preferred_local_port is not None else DEFAULT_BRIDGE_PORT
    candidates = [pref] + [p for p in range(BRIDGE_AUTO_PORT_START, BRIDGE_AUTO_PORT_END + 1) if p != pref]
    local_port: int | None = None
    for cand in candidates:
        if cand in other_used_ports:
            continue
        if not _probe_tcp_port(cand, timeout=0.2):
            local_port = cand
            break

    if local_port is None:
        raise BridgeError(
            f"No free local port available in {pref} / {BRIDGE_AUTO_PORT_START}..{BRIDGE_AUTO_PORT_END} "
            f"for AIDebugBridge USB forward (udid={udid})."
        )

    pmd3 = pymobiledevice3_cmd()
    if not pmd3:
        raise BridgeError(
            "`pymobiledevice3` is required to auto-forward AIDebugBridge over USB for physical devices. "
            "Install with `pip install 'ios-autopilot[device]'` or `uv tool install pymobiledevice3`."
        )

    safe = re.sub(r"[^A-Za-z0-9._-]", "_", udid or "default")
    log_path = state_dir / f"{safe}-forward.log"
    fwd_cmd = [*pmd3, "usbmux", "forward", "--udid", udid, str(local_port), str(eff_remote)]
    with open(log_path, "wb") as log_f:
        proc = subprocess.Popen(
            fwd_cmd,
            stdin=subprocess.DEVNULL,
            stdout=log_f,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            close_fds=True,
        )

    deadline = time.monotonic() + max(0.05, float(ready_timeout))
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise BridgeError(
                f"AIDebugBridge USB port forwarder (`usbmux forward {local_port} {eff_remote}`) "
                f"exited prematurely (code {proc.returncode})."
            )
        if _probe_tcp_port(local_port, timeout=0.15):
            break
        time.sleep(0.05)

    if proc.poll() is not None:
        raise BridgeError(
            f"AIDebugBridge USB port forwarder (`usbmux forward {local_port} {eff_remote}`) "
            f"exited prematurely (code {proc.returncode})."
        )

    _save_bridge_state(
        udid,
        {
            "udid": udid,
            "local_port": local_port,
            "remote_port": eff_remote,
            "pid": proc.pid,
            "log": str(log_path),
            "started_at": time.time(),
        },
    )
    return local_port


class BridgeClient:
    """Lightweight stdlib HTTP client for `#if DEBUG` AIDebugBridge."""

    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int | None = None,
        timeout: float = 3.0,
        udid: str | None = None,
        device_kind: str | None = None,
    ) -> None:
        self.host = host
        if port is None:
            env_port = os.environ.get("IAP_BRIDGE_PORT")
            port = int(env_port) if env_port and env_port.isdigit() else DEFAULT_BRIDGE_PORT
        self.port = port
        self.timeout = timeout
        self.udid = udid
        self.device_kind = device_kind
        self._forwarded_port: int | None = None

    def _send_once(
        self,
        path: str,
        method: str,
        payload_bytes: bytes | None,
        headers: dict[str, str],
    ) -> tuple[int, str]:
        conn = http.client.HTTPConnection(self.host, self.port, timeout=self.timeout)
        try:
            conn.request(method.upper(), path, body=payload_bytes, headers=headers)
            resp = conn.getresponse()
            raw = resp.read().decode("utf-8", errors="replace").strip()
            return resp.status, raw
        finally:
            conn.close()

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
        try:
            status, raw = self._send_once(path, method, payload_bytes, headers)
        except (OSError, http.client.HTTPException) as exc:
            if (
                self.device_kind == "physical"
                and self.udid
                and self.host in ("127.0.0.1", "localhost")
                and self._forwarded_port is None
            ):
                local_port = ensure_physical_bridge_forward(
                    self.udid,
                    remote_port=self.port,
                    preferred_local_port=self.port,
                )
                self._forwarded_port = local_port
                self.port = local_port
                try:
                    status, raw = self._send_once(path, method, payload_bytes, headers)
                except (OSError, http.client.HTTPException) as exc2:
                    raise BridgeError(
                        f"Cannot reach AIDebugBridge at http://{self.host}:{self.port}{path} "
                        f"after auto-forwarding USB port {local_port}: {exc2}. "
                        "Make sure your Debug build includes AIDebugBridge and is in the foreground."
                    ) from exc2
            else:
                raise BridgeError(
                    f"Cannot reach AIDebugBridge at http://{self.host}:{self.port}{path}: {exc}. "
                    "Make sure your Debug build includes AIDebugBridge and is in the foreground "
                    f"(on a physical iPhone, also run `pymobiledevice3 usbmux forward {self.port} {self.port}`)."
                ) from exc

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
