"""Tests for batch parsing, local Unix-socket daemon, and doctor diagnostics."""

from __future__ import annotations

import threading
import time
from pathlib import Path

from ios_autopilot.batch import parse_batch_steps
from ios_autopilot.daemon import daemon_status, send_daemon_request, serve_daemon, stop_daemon
from ios_autopilot.diagnostics import run_doctor


def test_parse_batch_steps_inline_and_json() -> None:
    steps = parse_batch_steps(commands_text='iap open com.apple.Preferences; click --label "Wi-Fi;5G"; sleep 0.1')
    assert steps == [
        ["open", "com.apple.Preferences"],
        ["click", "--label", "Wi-Fi;5G"],
        ["sleep", "0.1"],
    ]

    json_steps = parse_batch_steps(
        commands_text='["iap tree -i", {"cmd": "click", "label": "General", "wait_timeout": 5}]'
    )
    assert json_steps == [
        ["tree", "-i"],
        ["click", "--label", "General", "--wait", "5"],
    ]


def test_daemon_socket_roundtrip(tmp_path: Path) -> None:
    import os

    sock_path = f"/tmp/iap-test-{os.getpid()}.sock"
    thread = threading.Thread(
        target=serve_daemon,
        kwargs={"socket_path": sock_path, "idle_timeout": 30},
        daemon=True,
    )
    thread.start()

    try:
        deadline = time.perf_counter() + 5.0
        while time.perf_counter() < deadline:
            st = daemon_status(sock_path)
            if st.get("running"):
                break
            time.sleep(0.05)

        st = daemon_status(sock_path)
        assert st["running"] is True
        assert st["requests_served"] == 0

        resp = send_daemon_request(
            {"action": "exec", "argv": ["devices", "--help"], "env": {}, "cwd": str(tmp_path)},
            socket_path=sock_path,
        )
        assert resp["ok"] is True
        assert "List booted iOS Simulators" in resp["stdout"]
    finally:
        stop_res = stop_daemon(sock_path)
        assert stop_res["ok"] is True
        thread.join(timeout=3.0)
        assert daemon_status(sock_path)["running"] is False


def test_doctor_returns_structured_report() -> None:
    report = run_doctor(wda_url="http://127.0.0.1:1", bridge_port=1)
    assert "checks" in report
    assert "recommended_tiers" in report
    names = {c["name"] for c in report["checks"]}
    assert {"macos", "axe", "pymobiledevice3", "simulators", "physical_devices", "wda", "debug_bridge"} <= names
