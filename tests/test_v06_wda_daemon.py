"""Unit tests for v0.6 Track A: WDA session auto-recovery, robust wda_stop/restart,
daemon cache invalidation, WDA wedge cooldown, and backend open_app(args=...).
"""

from __future__ import annotations

import http.client
import json
import os
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from ios_autopilot import daemon as daemon_mod
from ios_autopilot import wda_manager
from ios_autopilot.backends import (
    BackendError,
    CoreDeviceBackend,
    IOSBackend,
    SimulatorBackend,
    WDABackend,
)
from ios_autopilot.backends import base as backends_base
from ios_autopilot.device import DeviceError
from ios_autopilot.models import DeviceInfo, TreeSnapshot


class _ScriptedHTTPServer:
    """Tiny local HTTP server for testing real HTTPConnection calls in WDABackend."""

    def __init__(self, handler_fn) -> None:
        self.recorded: list[tuple[str, str, Any]] = []
        recorded = self.recorded

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                self._handle("GET")

            def do_POST(self) -> None:  # noqa: N802
                self._handle("POST")

            def _handle(self, method: str) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length).decode("utf-8") if length > 0 else ""
                body = json.loads(raw) if raw else None
                recorded.append((method, self.path, body))
                status, resp = handler_fn(method, self.path, body)
                encoded = json.dumps(resp).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

            def log_message(self, format: str, *args: Any) -> None:
                pass

        self._httpd = HTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._httpd.server_address[1]
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()


class _DummyCachedBackend(IOSBackend):
    name = "dummy"
    tier = "L2"

    def __init__(self, device: DeviceInfo) -> None:
        super().__init__(device)
        self.closed = False

    def get_screen_size(self) -> tuple[int, int]:
        return (393, 852)

    def get_tree(self, **kw: Any) -> TreeSnapshot:
        return TreeSnapshot(udid=self.device.udid, backend="dummy", screen_width=393, screen_height=852)

    def tap(self, x: int, y: int) -> dict[str, Any]:
        return {"ok": True}

    def type_text(self, text: str, clear: bool = False, verify: bool = True) -> dict[str, Any]:
        return {"ok": True}

    def swipe(self, x1: int, y1: int, x2: int, y2: int, duration_s: float = 0.35) -> dict[str, Any]:
        return {"ok": True}

    def press_key(self, key: str) -> dict[str, Any]:
        return {"ok": True}

    def screenshot(self, out_path: str) -> str:
        return out_path

    def open_app(
        self,
        target: str,
        env: dict[str, str] | None = None,
        restart: bool = False,
        args: list[str] | None = None,
    ) -> dict[str, Any]:
        return {"ok": True}

    def close(self) -> None:
        self.closed = True


# ---------------------------------------------------------------------------
# Item 1: WDA Session Auto-Recovery (404 invalid session & dead keep-alive)
# ---------------------------------------------------------------------------

def test_wda_404_stale_session_auto_recovers_with_retries_1() -> None:
    def handle(method: str, path: str, body: Any):
        if path == "/session/old-sid/actions":
            return 404, {"value": {"error": "invalid session id", "message": "Session does not exist"}}
        if path == "/status":
            return 200, {"sessionId": None, "value": {"ready": True}}
        if method == "POST" and path == "/session":
            return 200, {"sessionId": "new-sid", "value": {"sessionId": "new-sid"}}
        if path == "/session/new-sid/appium/settings":
            return 200, {"value": body.get("settings", {})}
        if path == "/session/new-sid/actions":
            return 200, {"value": "tapped"}
        return 404, {"value": {"error": "unexpected"}}

    srv = _ScriptedHTTPServer(handle)
    try:
        dev = DeviceInfo(udid="PHYS-RECOVER-1", name="iPhone", kind="physical", state="connected")
        wda = WDABackend(dev, base_url=f"http://127.0.0.1:{srv.port}")
        wda._session_id = "old-sid"
        wda._tuned = True
        wda._active_app_mode = "com.apple.springboard"

        # Single retry budget (retries=1): must rebuild session & succeed without consuming retry budget
        res = wda._request("POST", "/session/old-sid/actions", body={"actions": []}, retries=1)
        assert res["value"] == "tapped"
        assert wda._session_id == "new-sid"
        assert wda._tuned is True
        assert wda._active_app_mode == "auto"

        paths = [(m, p) for (m, p, _) in srv.recorded]
        assert paths == [
            ("POST", "/session/old-sid/actions"),
            ("GET", "/status"),
            ("POST", "/session"),
            ("POST", "/session/new-sid/appium/settings"),
            ("POST", "/session/new-sid/actions"),
        ]
        wda.close()
        assert wda._session_id is None
        assert wda._tuned is False
        assert wda._active_app_mode == "auto"
    finally:
        srv.close()


def test_wda_404_recovery_runs_at_most_once_no_infinite_loop() -> None:
    def handle(method: str, path: str, body: Any):
        if path == "/status":
            return 200, {"sessionId": "still-bad", "value": {"ready": True}}
        if path.endswith("/appium/settings"):
            return 404, {"value": {"error": "invalid session id"}}
        return 404, {"value": {"error": "no such session"}}

    srv = _ScriptedHTTPServer(handle)
    wda = WDABackend(
        DeviceInfo(udid="PHYS-RECOVER-LOOP", name="iPhone", kind="physical", state="connected"),
        base_url=f"http://127.0.0.1:{srv.port}",
    )
    try:
        wda._session_id = "old-sid"
        wda._tuned = True

        with pytest.raises(BackendError, match="WDA HTTP 404 on POST /session/still-bad/actions"):
            wda._request("POST", "/session/old-sid/actions", body={}, retries=1)
        assert wda._in_session_recovery is False
    finally:
        wda.close()
        srv.close()


def test_wda_500_session_does_not_exist_phrase_auto_recovers() -> None:
    def handle(method: str, path: str, body: Any):
        if path == "/session/old-500/actions":
            return 500, {"value": {"error": "unknown error", "message": "Session does not exist"}}
        if path == "/status":
            return 200, {"sessionId": "rebuilt-500", "value": {"ready": True}}
        if path == "/session/rebuilt-500/appium/settings":
            return 200, {"value": {}}
        if path == "/session/rebuilt-500/actions":
            return 200, {"value": "recovered"}
        return 404, {"value": {"error": "unexpected"}}

    srv = _ScriptedHTTPServer(handle)
    wda = WDABackend(
        DeviceInfo(udid="PHYS-RECOVER-500", name="iPhone", kind="physical", state="connected"),
        base_url=f"http://127.0.0.1:{srv.port}",
    )
    try:
        wda._session_id = "old-500"
        wda._tuned = True
        res = wda._request("POST", "/session/old-500/actions", body={"actions": []}, retries=1)
        assert res["value"] == "recovered"
        assert wda._session_id == "rebuilt-500"
    finally:
        wda.close()
        srv.close()


def test_wda_404_no_such_element_does_not_invalidate_or_rebuild_session() -> None:
    def handle(method: str, path: str, body: Any):
        if path == "/session/healthy-sid/element/active":
            return 404, {
                "value": {
                    "error": "no such element",
                    "message": "Unable to find an active element",
                }
            }
        raise AssertionError(f"Unexpected recovery/request path: {method} {path}")

    srv = _ScriptedHTTPServer(handle)
    wda = WDABackend(
        DeviceInfo(udid="PHYS-NO-SUCH-EL", name="iPhone", kind="physical", state="connected"),
        base_url=f"http://127.0.0.1:{srv.port}",
    )
    try:
        wda._session_id = "healthy-sid"
        wda._tuned = True
        wda._active_app_mode = "auto"

        with pytest.raises(BackendError, match="WDA HTTP 404 on GET /session/healthy-sid/element/active"):
            wda._request("GET", "/session/healthy-sid/element/active", retries=1)

        # Session must remain intact and no /status or POST /session call made
        assert wda._session_id == "healthy-sid"
        assert wda._tuned is True
        assert [(m, p) for (m, p, _) in srv.recorded] == [("GET", "/session/healthy-sid/element/active")]
    finally:
        wda.close()
        srv.close()


def test_wda_native_clear_and_get_state_refresh_sid_after_session_recovery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dev = DeviceInfo(udid="PHYS-REFRESH-SID", name="iPhone", kind="physical", state="connected")
    wda = WDABackend(dev, base_url="http://127.0.0.1:8100")
    wda._session_id = "old-sid"
    wda._tuned = True
    wda._screen_size = (390, 844)

    paths: list[str] = []

    def fake_request(method: str, path: str, body: Any = None, timeout: float | None = None, retries: int = 2):
        paths.append(path)
        if path == "/session/old-sid/element/active":
            wda._session_id = "new-sid-1"
            return {"value": {"ELEMENT": "el-42"}}
        if path == "/session/new-sid-1/element/el-42/clear":
            return {"value": None}
        if path == "/session/new-sid-1/wda/activeAppInfo":
            wda._session_id = "new-sid-2"
            return {"value": {"bundleId": "com.example.app", "name": "Demo", "pid": 123}}
        if path == "/session/new-sid-2/wda/locked":
            return {"value": False}
        raise AssertionError(f"Stale or unexpected path used: {method} {path}")

    monkeypatch.setattr(wda, "_request", fake_request)

    assert wda._try_native_clear("old-sid", timeout=5.0) is True
    assert paths == [
        "/session/old-sid/element/active",
        "/session/new-sid-1/element/el-42/clear",
    ]

    paths.clear()
    st = wda.get_state()
    assert st["active_app"]["bundle_id"] == "com.example.app"
    assert st["locked"] is False
    assert paths == [
        "/session/new-sid-1/wda/activeAppInfo",
        "/session/new-sid-2/wda/locked",
    ]


def test_wda_remote_disconnected_on_session_path_rebuilds_session_with_retries_1(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dev = DeviceInfo(udid="PHYS-RECOVER-2", name="iPhone", kind="physical", state="connected")
    wda = WDABackend(dev, base_url="http://127.0.0.1:8100")
    wda._session_id = "stale-sid"
    wda._tuned = True
    wda._active_app_mode = "com.apple.springboard"

    calls: list[tuple[str, str]] = []

    class _FakeResp:
        def __init__(self, status: int, payload: dict[str, Any]) -> None:
            self.status = status
            self._raw = json.dumps(payload).encode("utf-8")

        def read(self) -> bytes:
            return self._raw

    class _FakeConn:
        def __init__(self) -> None:
            self.timeout = 20.0
            self.last_req: tuple[str, str] | None = None

        def request(self, method: str, path: str, body: Any = None, headers: Any = None) -> None:
            self.last_req = (method, path)
            calls.append((method, path))

        def getresponse(self) -> _FakeResp:
            assert self.last_req is not None
            method, path = self.last_req
            if path == "/session/stale-sid/actions":
                raise http.client.RemoteDisconnected("Remote end closed connection without response")
            if path == "/status":
                return _FakeResp(200, {"sessionId": "fresh-sid", "value": {"ready": True}})
            if path == "/session/fresh-sid/appium/settings":
                return _FakeResp(200, {"value": {}})
            if path == "/session/fresh-sid/actions":
                return _FakeResp(200, {"value": "ok"})
            raise AssertionError(f"Unexpected path: {method} {path}")

        def close(self) -> None:
            pass

    monkeypatch.setattr(wda, "_get_conn", lambda: _FakeConn())

    res = wda._request("POST", "/session/stale-sid/actions", body={"actions": []}, retries=1)
    assert res == {"value": "ok"}
    assert wda._session_id == "fresh-sid"
    assert calls == [
        ("POST", "/session/stale-sid/actions"),
        ("GET", "/status"),
        ("POST", "/session/fresh-sid/appium/settings"),
        ("POST", "/session/fresh-sid/actions"),
    ]


def test_wda_non_session_dead_keepalive_gets_one_free_reconnect_with_retries_1(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dev = DeviceInfo(udid="PHYS-RECOVER-3", name="iPhone", kind="physical", state="connected")
    wda = WDABackend(dev, base_url="http://127.0.0.1:8100")

    attempts = 0
    reset_count = 0
    orig_reset = wda._reset_conn

    def counting_reset() -> None:
        nonlocal reset_count
        reset_count += 1
        orig_reset()

    class _FakeResp:
        status = 200

        def read(self) -> bytes:
            return json.dumps({"value": "<App/>"}).encode("utf-8")

    class _FakeConn:
        timeout = 12.0

        def request(self, method: str, path: str, body: Any = None, headers: Any = None) -> None:
            pass

        def getresponse(self) -> _FakeResp:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise http.client.RemoteDisconnected("stale keepalive")
            return _FakeResp()

        def close(self) -> None:
            pass

    monkeypatch.setattr(wda, "_reset_conn", counting_reset)
    monkeypatch.setattr(wda, "_get_conn", lambda: _FakeConn())

    res = wda._request("GET", "/source?excluded_attributes=visible", retries=1)
    assert res == {"value": "<App/>"}
    assert attempts == 2
    assert reset_count == 1


# ---------------------------------------------------------------------------
# Item 2: Robust wda_stop (pkill timeout -> devicectl fallback) & wda_restart
# ---------------------------------------------------------------------------

def test_wda_stop_catches_pkill_timeout_falls_back_to_devicectl_and_invalidates_daemon(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    dev = DeviceInfo(udid="00008110-001234567890001E", name="iPhone", kind="physical", state="connected")
    state_file = tmp_path / "wda-state.json"
    state_file.write_text(json.dumps({"port": 8100}), encoding="utf-8")

    terminated_cmds: list[list[str]] = []
    invalidated_udids: list[str | None] = []

    def fake_run_cmd(cmd: list[str], timeout: float = 30.0, check: bool = False, env: Any = None):
        if "pkill" in cmd:
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=12.0)
        if "info" in cmd and "processes" in cmd:
            out_path = cmd[cmd.index("--json-output") + 1]
            payload = {
                "result": {
                    "runningProcesses": [
                        {"processIdentifier": 101, "executable": "/System/SpringBoard"},
                        {
                            "processIdentifier": 777,
                            "executable": "/var/containers/Bundle/WebDriverAgentRunner-Runner.app/WebDriverAgentRunner-Runner",
                        },
                        {
                            "processIdentifier": 888,
                            "name": "WebDriverAgentRunner",
                            "executable": "/private/var/WDA",
                        },
                    ]
                }
            }
            Path(out_path).write_text(json.dumps(payload), encoding="utf-8")
            return subprocess.CompletedProcess(cmd, 0, "", "")
        if "terminate" in cmd:
            terminated_cmds.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 0, "", "")
        raise AssertionError(f"Unexpected cmd: {cmd}")

    monkeypatch.setattr(wda_manager, "_state_path", lambda udid: state_file)
    monkeypatch.setattr(wda_manager, "pymobiledevice3_cmd", lambda: ["pymobiledevice3"])
    monkeypatch.setattr(wda_manager, "pmd3_tunnel_args", lambda udid: ["--userspace", "--udid", udid])
    monkeypatch.setattr(wda_manager, "find_executable", lambda name: "/usr/bin/xcrun" if name == "xcrun" else None)
    monkeypatch.setattr(wda_manager, "run_cmd", fake_run_cmd)
    monkeypatch.setattr(
        wda_manager,
        "notify_daemon_invalidate",
        lambda udid=None: invalidated_udids.append(udid) or True,
    )

    res = wda_manager.wda_stop(dev, port=8100)
    assert res["ok"] is True
    assert res["device_pkill_ok"] is False
    assert res["device_pkill_error"] is not None
    assert "timed out" in res["device_pkill_error"].lower()
    assert res["devicectl_terminated_pids"] == [777, 888]
    assert res["daemon_cache_invalidated"] is True
    assert not state_file.exists()
    assert invalidated_udids == [dev.udid]
    assert [cmd[cmd.index("--pid") + 1] for cmd in terminated_cmds] == ["777", "888"]


def test_wda_restart_calls_wda_stop_only_once_via_skip_stop(monkeypatch: pytest.MonkeyPatch) -> None:
    dev = DeviceInfo(udid="00008110-001234567890001E", name="iPhone", kind="physical", state="connected")
    stop_calls: list[tuple[str, int]] = []
    start_kwargs: list[dict[str, Any]] = []

    def fake_stop(device: DeviceInfo, port: int = 8100) -> dict[str, Any]:
        stop_calls.append((device.udid, port))
        return {
            "ok": True,
            "udid": device.udid,
            "port": port,
            "killed_local_pids": [111, 222],
            "device_pkill_ok": False,
            "device_pkill_error": "pkill timed out",
            "devicectl_terminated_pids": [999],
            "daemon_cache_invalidated": True,
        }

    def fake_start(
        device: DeviceInfo,
        bundle_id: str | None = None,
        port: int = 8100,
        timeout: float = 25.0,
        skip_stop: bool = False,
    ) -> dict[str, Any]:
        start_kwargs.append({"bundle_id": bundle_id, "port": port, "timeout": timeout, "skip_stop": skip_stop})
        if not skip_stop:
            fake_stop(device, port=port)
        return {"ok": True, "udid": device.udid, "port": port, "daemon_cache_invalidated": True}

    monkeypatch.setattr(wda_manager, "wda_stop", fake_stop)
    monkeypatch.setattr(wda_manager, "wda_start", fake_start)
    monkeypatch.setattr(wda_manager, "notify_daemon_invalidate", lambda udid=None: True)

    res = wda_manager.wda_restart(dev, bundle_id="com.example.wda.xctrunner", port=8100, timeout=15.0)
    assert res["ok"] is True
    assert res["restarted"] is True
    assert res["daemon_cache_invalidated"] is True
    assert res["killed_local_pids"] == [111, 222]
    assert res["device_pkill_ok"] is False
    assert res["device_pkill_error"] == "pkill timed out"
    assert res["devicectl_terminated_pids"] == [999]
    assert len(stop_calls) == 1
    assert start_kwargs == [
        {"bundle_id": "com.example.wda.xctrunner", "port": 8100, "timeout": 15.0, "skip_stop": True}
    ]


def test_wda_restart_spawns_fresh_wda_even_when_probe_initially_returns_true(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dev = DeviceInfo(udid="PHYS-RESTART-FRESH", name="iPhone", kind="physical", state="connected")
    spawned: list[list[str]] = []

    class _FakeProc:
        def __init__(self, pid: int) -> None:
            self.pid = pid
            self.returncode = None

        def poll(self) -> int | None:
            return None

    def fake_popen(cmd: list[str], **kw: Any) -> _FakeProc:
        spawned.append(list(cmd))
        return _FakeProc(pid=3000 + len(spawned))

    monkeypatch.setattr(
        wda_manager,
        "wda_stop",
        lambda device, port=8100: {
            "ok": True,
            "udid": device.udid,
            "port": port,
            "killed_local_pids": [501],
            "device_pkill_ok": True,
            "device_pkill_error": None,
            "devicectl_terminated_pids": [],
            "daemon_cache_invalidated": True,
        },
    )
    monkeypatch.setattr(wda_manager, "pymobiledevice3_cmd", lambda: ["pymobiledevice3"])
    monkeypatch.setattr(wda_manager, "pmd3_tunnel_args", lambda udid: ["--userspace", "--udid", udid])
    monkeypatch.setattr(wda_manager, "discover_wda_bundle_id", lambda d: "com.example.wda.xctrunner")
    monkeypatch.setattr(wda_manager, "_save_state", lambda u, s: None)
    monkeypatch.setattr(wda_manager, "notify_daemon_invalidate", lambda udid=None: True)
    # Probe returns True even initially (simulating lingering old forwarder before exit)
    monkeypatch.setattr(wda_manager, "_probe_wda_http", lambda port, timeout=1.2: True)
    monkeypatch.setattr(wda_manager.subprocess, "Popen", fake_popen)

    res = wda_manager.wda_restart(dev, port=8100, timeout=10.0)
    assert res["ok"] is True
    assert res["restarted"] is True
    assert res["already_running"] is False
    assert res["killed_local_pids"] == [501]
    assert len(spawned) == 3
    assert any("xcuitest" in cmd for cmd in spawned)
    assert any("forward" in cmd and "8100" in cmd for cmd in spawned)
    assert any("forward" in cmd and "9100" in cmd for cmd in spawned)


def test_wda_stop_waits_for_local_pids_and_sigkills_stubborn_process(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    dev = DeviceInfo(udid="PHYS-SIGKILL", name="iPhone", kind="physical", state="connected")
    state_file = tmp_path / "wda-state-sigkill.json"
    state_file.write_text(json.dumps({"port": 8100, "forward_pid": 4242}), encoding="utf-8")

    sigkill_targets: list[tuple[int, int]] = []
    now = [0.0]

    def fake_monotonic() -> float:
        return now[0]

    def fake_sleep(sec: float) -> None:
        now[0] += sec

    monkeypatch.setattr(wda_manager, "_state_path", lambda udid: state_file)
    monkeypatch.setattr(wda_manager, "_kill_pid", lambda pid: pid == 4242)
    monkeypatch.setattr(wda_manager, "_pid_alive", lambda pid: pid == 4242)
    monkeypatch.setattr(wda_manager.time, "monotonic", fake_monotonic)
    monkeypatch.setattr(wda_manager.time, "sleep", fake_sleep)
    monkeypatch.setattr(wda_manager.os, "getpgid", lambda pid: (_ for _ in ()).throw(ProcessLookupError()))
    monkeypatch.setattr(wda_manager.os, "kill", lambda pid, sig: sigkill_targets.append((pid, sig)))
    monkeypatch.setattr(wda_manager, "pymobiledevice3_cmd", lambda: None)
    monkeypatch.setattr(wda_manager, "_devicectl_terminate_wda", lambda udid: [])
    monkeypatch.setattr(wda_manager, "notify_daemon_invalidate", lambda udid=None: True)

    res = wda_manager.wda_stop(dev, port=8100)
    assert res["ok"] is True
    assert res["killed_local_pids"] == [4242]
    assert sigkill_targets == [(4242, wda_manager.signal.SIGKILL)]


def test_wda_start_fails_fast_when_port_forwarder_exits(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    dev = DeviceInfo(udid="PHYS-FWD-FAIL", name="iPhone", kind="physical", state="connected")
    stop_calls = 0

    class _FakeProc:
        def __init__(self, pid: int, rc: int | None) -> None:
            self.pid = pid
            self.returncode = rc

        def poll(self) -> int | None:
            return self.returncode

    spawned: list[list[str]] = []

    def fake_popen(cmd: list[str], **kw: Any) -> _FakeProc:
        spawned.append(list(cmd))
        if "forward" in cmd:
            return _FakeProc(pid=2002, rc=1)
        return _FakeProc(pid=2001, rc=None)

    def fake_stop(device: DeviceInfo, port: int = 8100) -> dict[str, Any]:
        nonlocal stop_calls
        stop_calls += 1
        return {"ok": True}

    monkeypatch.setattr(wda_manager, "pymobiledevice3_cmd", lambda: ["pymobiledevice3"])
    monkeypatch.setattr(wda_manager, "pmd3_tunnel_args", lambda udid: ["--userspace", "--udid", udid])
    monkeypatch.setattr(wda_manager, "_probe_wda_http", lambda port, timeout=1.2: False)
    monkeypatch.setattr(wda_manager, "discover_wda_bundle_id", lambda d: "com.example.wda.xctrunner")
    monkeypatch.setattr(wda_manager, "wda_stop", fake_stop)
    monkeypatch.setattr(wda_manager, "_save_state", lambda u, s: None)
    monkeypatch.setattr(wda_manager.subprocess, "Popen", fake_popen)

    with pytest.raises(DeviceError, match="port forwarder.*exited prematurely"):
        wda_manager.wda_start(dev, port=8100, timeout=10.0, skip_stop=True)
    # Called once on cleanup after forwarder exit (and NOT on startup because skip_stop=True)
    assert stop_calls == 1


# ---------------------------------------------------------------------------
# Item 1: Daemon "invalidate" RPC & notify_daemon_invalidate (in-process & socket)
# ---------------------------------------------------------------------------

def test_notify_daemon_invalidate_in_process_does_not_open_socket(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backends_base.close_all_backends()
    dev = DeviceInfo(udid="DAEMON-INPROC-1", name="iPhone", kind="physical", state="connected")
    be = _DummyCachedBackend(dev)
    with backends_base._CACHE_LOCK:
        backends_base._BACKEND_CACHE[(dev.udid, "auto", "http://127.0.0.1:8100")] = be

    socket_called = False

    def fail_if_called(*a: Any, **kw: Any) -> dict[str, Any]:
        nonlocal socket_called
        socket_called = True
        raise AssertionError("Must not open Unix socket when _IN_DAEMON_SERVER is True")

    monkeypatch.setattr(daemon_mod, "_IN_DAEMON_SERVER", True)
    monkeypatch.setattr(daemon_mod, "_DAEMON_SERVER_THREAD_ID", None)
    monkeypatch.setattr(daemon_mod, "send_daemon_request", fail_if_called)

    assert daemon_mod.notify_daemon_invalidate(dev.udid) is True
    assert be.closed is True
    assert socket_called is False
    assert backends_base.cached_backend_keys() == []


def test_daemon_invalidate_rpc_over_real_unix_socket() -> None:
    backends_base.close_all_backends()
    sock_path = f"/tmp/iap-test-inv-{os.getpid()}.sock"
    thread = threading.Thread(
        target=daemon_mod.serve_daemon,
        kwargs={"socket_path": sock_path, "idle_timeout": 30},
        daemon=True,
    )
    thread.start()

    try:
        deadline = time.perf_counter() + 5.0
        while time.perf_counter() < deadline:
            if daemon_mod.daemon_status(sock_path).get("running"):
                break
            time.sleep(0.05)

        dev_a = DeviceInfo(udid="DEV-A", name="iPhone A", kind="physical", state="connected")
        dev_b = DeviceInfo(udid="DEV-B", name="iPhone B", kind="physical", state="connected")
        be_a = _DummyCachedBackend(dev_a)
        be_b = _DummyCachedBackend(dev_b)
        with backends_base._CACHE_LOCK:
            backends_base._BACKEND_CACHE[(dev_a.udid, "auto", "http://127.0.0.1:8100")] = be_a
            backends_base._BACKEND_CACHE[(dev_b.udid, "auto", "http://127.0.0.1:8100")] = be_b

        # Direct RPC invalidate for DEV-A leaves DEV-B intact
        resp = daemon_mod.send_daemon_request(
            {"action": "invalidate", "udid": "DEV-A"},
            socket_path=sock_path,
            timeout=2.0,
        )
        assert resp == {"ok": True, "invalidated": "DEV-A", "cached_backends": 1}
        assert be_a.closed is True
        assert be_b.closed is False

        # Re-populate DEV-B check via notify_daemon_invalidate over real socket
        ok = daemon_mod.notify_daemon_invalidate("DEV-B", socket_path=sock_path)
        assert ok is True
        assert be_b.closed is True
        assert backends_base.cached_backend_keys() == []
    finally:
        daemon_mod.stop_daemon(sock_path)
        thread.join(timeout=3.0)
        backends_base.close_all_backends()


# ---------------------------------------------------------------------------
# Item 4: WDA Wedge Cooldown & Structured `wda_wedged` BackendError
# ---------------------------------------------------------------------------

def test_wda_wedge_cooldown_on_tree_timeout_short_circuits_screenshot_and_clears(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("IAP_WDA_COOLDOWN_SEC", "15")
    dev = DeviceInfo(udid="PHYS-WEDGE-1", name="iPhone", kind="physical", state="connected")
    wda = WDABackend(dev, base_url="http://127.0.0.1:8100")
    wda._session_id = "sid-w"
    wda._tuned = True

    request_paths: list[str] = []
    dvt_calls: list[str] = []

    def fake_request(method: str, path: str, body: Any = None, timeout: float | None = None, retries: int = 2):
        request_paths.append(path)
        if path.startswith("/source"):
            raise TimeoutError("WDA main thread blocked")
        if path == "/screenshot":
            raise AssertionError("GET /screenshot must be skipped during WDA wedge cooldown")
        return {"value": None}

    def fake_dvt_fallback(out_path: str) -> str:
        dvt_calls.append(out_path)
        Image.new("RGB", (390, 844), color=(1, 2, 3)).save(out_path, format="PNG")
        wda.last_screenshot_via = "dvt_fallback"
        return out_path

    monkeypatch.setattr(wda, "_request", fake_request)
    monkeypatch.setattr(wda, "_dvt_screenshot_fallback", fake_dvt_fallback)

    # 1. get_tree timeout raises BackendError(code="wda_wedged") and enters cooldown
    with pytest.raises(BackendError) as exc_info:
        wda.get_tree()
    assert exc_info.value.code == "wda_wedged"
    assert wda.is_wda_wedged() is True
    assert wda.wda_cooldown_remaining() > 0.0

    # 2. Immediate screenshot() skips GET /screenshot completely and calls DVT fallback
    out_png = str(tmp_path / "cooldown.png")
    got = wda.screenshot(out_png)
    assert got == out_png
    assert wda.last_screenshot_via == "dvt_fallback"
    assert wda.last_screenshot_reason == "wda_cooldown"
    assert dvt_calls == [out_png]
    assert "/screenshot" not in request_paths

    # 3. _invalidate_session() clears cooldown
    wda._invalidate_session()
    assert wda.is_wda_wedged() is False
    assert wda.wda_cooldown_remaining() == 0.0

    # 4. Expiration clears cooldown naturally
    wda.mark_wda_wedged(duration=0.03)
    assert wda.is_wda_wedged() is True
    time.sleep(0.05)
    assert wda.is_wda_wedged() is False
    assert wda.wda_cooldown_remaining() == 0.0

    # 5. Successful get_tree() clears active cooldown
    wda.mark_wda_wedged(duration=15.0)
    wda._session_id = "sid-ok"
    wda._tuned = True
    monkeypatch.setattr(
        wda,
        "_request",
        lambda m, p, body=None, timeout=None, retries=2: {
            "value": '<XCUIElementTypeApplication width="390" height="844" x="0" y="0"/>'
        },
    )
    wda.get_tree()
    assert wda.is_wda_wedged() is False


def test_wda_screenshot_timeout_activates_cooldown(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    dev = DeviceInfo(udid="PHYS-WEDGE-2", name="iPhone", kind="physical", state="connected")
    wda = WDABackend(dev, base_url="http://127.0.0.1:8100")

    monkeypatch.setattr(wda, "_request", lambda *a, **kw: (_ for _ in ()).throw(TimeoutError("shot timeout")))

    def fake_dvt(out_path: str) -> str:
        Image.new("RGB", (390, 844), color=(5, 6, 7)).save(out_path, format="PNG")
        wda.last_screenshot_via = "dvt_fallback"
        return out_path

    monkeypatch.setattr(wda, "_dvt_screenshot_fallback", fake_dvt)

    out_png = str(tmp_path / "shot.png")
    assert wda.screenshot(out_png) == out_png
    assert wda.is_wda_wedged() is True
    assert wda.last_screenshot_via == "dvt_fallback"
    assert wda.last_screenshot_reason == "wda_timeout"


# ---------------------------------------------------------------------------
# Item 3 (Backend): open_app(..., args=...) signature forwarding
# ---------------------------------------------------------------------------

def test_backends_open_app_forwards_args(monkeypatch: pytest.MonkeyPatch) -> None:
    sim_dev = DeviceInfo(udid="SIM-ARGS-1", name="Sim", kind="simulator", state="booted")
    phys_dev = DeviceInfo(udid="PHYS-ARGS-1", name="iPhone", kind="physical", state="connected")

    sim_calls: list[dict[str, Any]] = []
    phys_calls: list[dict[str, Any]] = []

    def fake_sim_launch(udid: str, target: str, args: list[str] | None = None, env: dict[str, str] | None = None):
        sim_calls.append({"udid": udid, "target": target, "args": args, "env": env})
        return {"ok": True, "udid": udid, "bundle_id": target}

    def fake_phys_launch(udid: str, target: str, env: dict[str, str] | None = None, args: list[str] | None = None):
        phys_calls.append({"udid": udid, "target": target, "args": args, "env": env})
        return {"ok": True, "udid": udid, "bundle_id": target, "via": "devicectl"}

    monkeypatch.setattr("ios_autopilot.backends.simulator.find_executable", lambda name: None)
    monkeypatch.setattr("ios_autopilot.backends.simulator.sim_launch", fake_sim_launch)
    monkeypatch.setattr("ios_autopilot.backends.coredevice.physical_launch", fake_phys_launch)
    monkeypatch.setattr("ios_autopilot.backends.wda.physical_launch", fake_phys_launch)
    monkeypatch.setattr("ios_autopilot.backends.wda.sim_launch", fake_sim_launch)

    sim = SimulatorBackend(sim_dev)
    sim.open_app("com.example.app", env={"K": "V"}, args=["-AppleLanguages", "(en)"])
    assert sim_calls[-1]["args"] == ["-AppleLanguages", "(en)"]
    assert sim_calls[-1]["env"] == {"K": "V"}

    cd = CoreDeviceBackend(phys_dev)
    cd.open_app("com.example.app", args=["--debug"])
    assert phys_calls[-1]["args"] == ["--debug"]

    wda = WDABackend(phys_dev, base_url="http://127.0.0.1:8100")
    wda.open_app("com.example.app", args=["--route", "/home"])
    assert phys_calls[-1]["args"] == ["--route", "/home"]
