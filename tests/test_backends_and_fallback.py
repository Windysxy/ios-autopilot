"""Tests for backend fallback ladder, tuned WDA HTTP calls, and #if DEBUG BridgeClient."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any

import pytest

from ios_autopilot.backends import CoreDeviceBackend, SimulatorBackend, WDABackend, select_backend
from ios_autopilot.bridge import BridgeClient, BridgeError
from ios_autopilot.models import DeviceInfo


class _MockServer:
    """Tiny stdlib HTTP server recording requests for WDA / Bridge integration tests."""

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


def test_wda_backend_applies_speed_tuning_and_excluded_attributes() -> None:
    sample_xml = (
        '<XCUIElementTypeApplication width="414" height="896" x="0" y="0">'
        '<XCUIElementTypeButton name="ok_btn" label="OK" x="100" y="200" width="80" height="44" enabled="true" accessible="true"/>'
        "</XCUIElementTypeApplication>"
    )

    def handle(method: str, path: str, body: Any):
        if path == "/status":
            return 200, {"sessionId": "sid-1", "value": {"ready": True}}
        if path == "/session/sid-1/appium/settings":
            return 200, {"value": body.get("settings", {})}
        if path == "/source?excluded_attributes=visible":
            return 200, {"value": sample_xml}
        if path == "/session/sid-1/actions":
            return 200, {"value": None}
        if path == "/session/sid-1/wda/keys":
            return 200, {"value": None}
        return 404, {"value": {"error": "not found"}}

    srv = _MockServer(handle)
    try:
        dev = DeviceInfo(udid="phys-1", name="Test iPhone", kind="physical", state="connected")
        wda = WDABackend(dev, base_url=f"http://127.0.0.1:{srv.port}")
        snap = wda.get_tree()
        assert len(snap.elements) == 1
        assert snap.elements[0].label == "OK"

        wda.tap(140, 222)
        wda.type_text("蓝牙")
        wda.close()

        # Verify speed tuning settings + proactive SpringBoard tap + auto restore before typing
        settings_calls = [b for (m, p, b) in srv.recorded if p == "/session/sid-1/appium/settings"]
        assert len(settings_calls) == 3
        assert settings_calls[0]["settings"]["waitForIdleTimeout"] == 0
        assert settings_calls[0]["settings"]["animationCoolOffTimeout"] == 0
        assert settings_calls[0]["settings"]["snapshotMaxDepth"] == 50
        assert settings_calls[0]["settings"]["defaultActiveApplication"] == "auto"
        assert settings_calls[1]["settings"]["defaultActiveApplication"] == "com.apple.springboard"
        assert settings_calls[2]["settings"]["defaultActiveApplication"] == "auto"

        # Verify `/source?excluded_attributes=visible` was used
        assert any(p == "/source?excluded_attributes=visible" for (_, p, _) in srv.recorded)

        # Verify Chinese characters were forwarded cleanly to /wda/keys
        key_calls = [b for (_, p, b) in srv.recorded if p == "/session/sid-1/wda/keys"]
        assert key_calls[0]["value"] == ["蓝", "牙"]
    finally:
        srv.close()


def test_select_backend_fallback_ladder(monkeypatch: pytest.MonkeyPatch) -> None:
    sim_dev = DeviceInfo(udid="SIM-1", name="iPhone 18 Pro", kind="simulator", state="booted")
    phys_dev = DeviceInfo(udid="PHYS-1", name="iPhone", kind="physical", state="connected")

    # 1. Simulator with AXe -> S2
    monkeypatch.setattr("ios_autopilot.backends.base.find_executable", lambda name: "/opt/homebrew/bin/axe" if name == "axe" else None)
    monkeypatch.setattr("ios_autopilot.backends.simulator.find_executable", lambda name: "/opt/homebrew/bin/axe" if name == "axe" else None)
    be_s2 = select_backend(sim_dev, preference="auto")
    assert isinstance(be_s2, SimulatorBackend)
    assert be_s2.tier == "S2"
    assert be_s2.fallback_reason == ""

    # 2. Simulator without AXe -> S3 simctl fallback
    monkeypatch.setattr("ios_autopilot.backends.base.find_executable", lambda name: None)
    monkeypatch.setattr("ios_autopilot.backends.simulator.find_executable", lambda name: None)
    be_s3 = select_backend(sim_dev, preference="auto")
    assert isinstance(be_s3, SimulatorBackend)
    assert be_s3.tier == "S3"
    assert "brew install cameroncooke/axe/axe" in be_s3.fallback_reason

    # 3. Physical without WDA + pymobiledevice3 available -> L3 CoreDevice fallback
    monkeypatch.setattr(WDABackend, "is_reachable", lambda self, timeout=1.5: False)
    monkeypatch.setattr("ios_autopilot.backends.base.pymobiledevice3_cmd", lambda: ["pymobiledevice3"])
    monkeypatch.setattr("ios_autopilot.backends.coredevice.pymobiledevice3_cmd", lambda: ["pymobiledevice3"])
    be_l3 = select_backend(phys_dev, preference="auto")
    assert isinstance(be_l3, CoreDeviceBackend)
    assert be_l3.tier == "L3"
    assert "WDA not reachable" in be_l3.fallback_reason


def test_bridge_client_roundtrip_and_unreachable_error() -> None:
    def handle(method: str, path: str, body: Any):
        if path == "/debug/ping":
            return 200, {"ok": True, "app": "Countries"}
        if path == "/debug/state":
            return 200, {"route": "detail", "capital": "Tokyo"}
        if path.startswith("/debug/route"):
            return 200, {"routed": path}
        if path == "/debug/reset":
            return 200, {"reset": True}
        return 404, {"error": "not_found"}

    srv = _MockServer(handle)
    try:
        client = BridgeClient(port=srv.port)
        assert client.is_reachable() is True
        assert client.state()["data"]["capital"] == "Tokyo"
        assert "code=JPN" in client.route("/detail", params={"code": "JPN"})["data"]["routed"]
        assert client.reset()["data"]["reset"] is True
    finally:
        srv.close()

    dead = BridgeClient(port=1, timeout=0.5)
    assert dead.is_reachable() is False
    with pytest.raises(BridgeError, match="usbmux forward"):
        dead.ping()


def test_devicectl_filters_out_simulated_devices(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    import subprocess
    from pathlib import Path
    from ios_autopilot.device import _list_physical_via_devicectl

    sample = {
        "result": {
            "devices": [
                {
                    "hardwareProperties": {"platform": "iOS", "reality": "simulated", "udid": "SIM-UUID"},
                    "deviceProperties": {"name": "iPhone 18 Pro", "osVersionNumber": "27.2"},
                    "connectionProperties": {"transportType": "sameMachine", "tunnelState": "connected"},
                },
                {
                    "hardwareProperties": {"platform": "iOS", "reality": "physical", "udid": "REAL-UDID", "marketingName": "iPhone XS Max"},
                    "deviceProperties": {"name": "Test Phone", "osVersionNumber": "17.4.1"},
                    "connectionProperties": {"transportType": "wired", "tunnelState": "connected"},
                },
            ]
        }
    }

    def fake_run_cmd(cmd, timeout=15.0, check=False):
        out_idx = cmd.index("--json-output") + 1
        Path(cmd[out_idx]).write_text(json.dumps(sample), encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr("ios_autopilot.device.find_executable", lambda name: "/usr/bin/xcrun")
    monkeypatch.setattr("ios_autopilot.device.run_cmd", fake_run_cmd)
    phys = _list_physical_via_devicectl()
    assert len(phys) == 1
    assert phys[0].udid == "REAL-UDID"
    assert phys[0].kind == "physical"
