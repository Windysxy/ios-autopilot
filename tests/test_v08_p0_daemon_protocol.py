"""Unit tests for v0.8-P0: multithreaded daemon, protocol v2 two-phase handshake,
session sockets with 96B sun_path fallback, lock-free deferred invalidate,
execution context helpers, and policy env isolation.
"""

from __future__ import annotations

import hashlib
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from ios_autopilot import daemon as daemon_mod
from ios_autopilot import entrypoint as ep
from ios_autopilot.backends import IOSBackend
from ios_autopilot.backends import base as backends_base
from ios_autopilot.models import DeviceInfo, TreeSnapshot


class _FakeBackend(IOSBackend):
    name = "fake"
    tier = "S2"

    def __init__(self, device: DeviceInfo) -> None:
        super().__init__(device)
        self.closed = False
        self.close_time: float | None = None

    def get_screen_size(self) -> tuple[int, int]:
        return (393, 852)

    def get_tree(self, **kw: Any) -> TreeSnapshot:
        return TreeSnapshot(udid=self.device.udid, backend="fake", screen_width=393, screen_height=852)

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
        self.close_time = time.monotonic()


def _wait_for_daemon(sock_path: str, timeout: float = 5.0) -> None:
    deadline = time.perf_counter() + timeout
    while time.perf_counter() < deadline:
        if daemon_mod.daemon_status(sock_path).get("running"):
            return
        time.sleep(0.02)
    raise AssertionError(f"Daemon did not start within {timeout}s on {sock_path}")


def _unique_sock(tag: str) -> str:
    return f"/tmp/iap-v08-{tag}-{os.getpid()}-{int(time.time() * 1000) % 100000}.sock"


# ---------------------------------------------------------------------------
# 1. Entrypoint stdlib-only guarantee
# ---------------------------------------------------------------------------

def test_entrypoint_is_strictly_stdlib_only() -> None:
    code = (
        "import sys, ios_autopilot.entrypoint as ep; "
        "assert 'click' not in sys.modules, 'click imported'; "
        "assert 'PIL' not in sys.modules, 'PIL imported'; "
        "print('OK')"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "OK"


# ---------------------------------------------------------------------------
# 2. Session parsing, validation & 96B sun_path fallback (R3-5)
# ---------------------------------------------------------------------------

def test_session_extraction_and_validation(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("IAP_SESSION", raising=False)
    monkeypatch.delenv("IAP_NO_DAEMON", raising=False)

    assert ep.extract_session_from_argv(["tree", "-i"]) == (None, True)
    assert ep.extract_session_from_argv(["-S", "agent_1.2-a", "tree"]) == ("agent_1.2-a", True)
    assert ep.extract_session_from_argv(["--session", "work", "-u", "ABC", "click"]) == ("work", True)
    assert ep.extract_session_from_argv(["--session=qa-run", "observe"]) == ("qa-run", True)
    assert ep._first_command(["-S", "agent1", "--udid", "U1", "observe"]) == "observe"
    assert ep._first_command(["--session", "agent1", "click", "--label", "OK"]) == "click"

    # Env fallback
    monkeypatch.setenv("IAP_SESSION", "env_sess-1")
    assert ep.extract_session_from_argv(["tree"]) == ("env_sess-1", True)
    # CLI overrides env
    assert ep.extract_session_from_argv(["-S", "cli_sess", "tree"]) == ("cli_sess", True)

    # Invalid session names fail validation -> _should_use_daemon returns False (falls through to Click)
    fake_sock = tmp_path / "fake.sock"
    fake_sock.write_text("", encoding="utf-8")
    monkeypatch.setenv("IAP_DAEMON_SOCKET", str(fake_sock))

    for bad_argv in (
        ["-S", "bad/slash", "tree"],
        ["--session", "has space", "tree"],
        ["--session=a" + "b" * 32, "tree"],  # 33 chars > 32
        ["--session=", "tree"],
        ["-S"],
    ):
        sess, valid = ep.extract_session_from_argv(bad_argv)
        assert sess is None and valid is False
        assert ep._should_use_daemon(bad_argv) is False

    monkeypatch.setenv("IAP_SESSION", "bad!char")
    assert ep.extract_session_from_argv(["tree"]) == (None, False)
    assert ep._should_use_daemon(["tree"]) is False


def test_socket_path_v071_compat_and_96b_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("IAP_DAEMON_SOCKET", raising=False)
    monkeypatch.delenv("IAP_SESSION", raising=False)
    uid = os.getuid() if hasattr(os, "getuid") else 0

    # Short tmpdir: exact v0.7.1 path when session is None/empty
    monkeypatch.setattr(tempfile, "gettempdir", lambda: "/tmp")
    expected_default = f"/tmp/ios-autopilot-daemon-{uid}.sock"
    assert ep._socket_path(None) == expected_default
    assert ep._socket_path("") == expected_default
    assert daemon_mod.default_socket_path(None) == expected_default

    # Short tmpdir + valid session
    assert ep._socket_path("dev") == f"/tmp/ios-autopilot-daemon-{uid}-dev.sock"
    assert daemon_mod.default_socket_path("dev") == f"/tmp/ios-autopilot-daemon-{uid}-dev.sock"

    # Env IAP_SESSION picked up by daemon.default_socket_path(None)
    monkeypatch.setenv("IAP_SESSION", "from_env")
    assert daemon_mod.default_socket_path() == f"/tmp/ios-autopilot-daemon-{uid}-from_env.sock"
    monkeypatch.delenv("IAP_SESSION", raising=False)

    # Long tmpdir where even default path exceeds 96 bytes -> /tmp/iap-daemon-{uid}.sock
    very_long_tmpdir = "/var/folders/ab/0123456789abcdefghijklmnopqrstuvwxyz0123456789_extra_pad/T"
    monkeypatch.setattr(tempfile, "gettempdir", lambda: very_long_tmpdir)
    assert len(f"{very_long_tmpdir}/ios-autopilot-daemon-{uid}.sock".encode("utf-8")) > 96

    # Default (no session): exact v0.7.1 fallback
    assert ep._socket_path(None) == f"/tmp/iap-daemon-{uid}.sock"
    assert daemon_mod.default_socket_path(None) == f"/tmp/iap-daemon-{uid}.sock"

    # Realistic macOS tmpdir (~50 bytes): default fits (<=96B), but long session (>96B) falls back
    mac_tmpdir = "/var/folders/ab/0123456789abcdefghijklmnopqrstuvwx/T"
    monkeypatch.setattr(tempfile, "gettempdir", lambda: mac_tmpdir)
    assert ep._socket_path(None) == f"{mac_tmpdir}/ios-autopilot-daemon-{uid}.sock"
    assert daemon_mod.default_socket_path(None) == f"{mac_tmpdir}/ios-autopilot-daemon-{uid}.sock"

    # Short session (<=20 chars) on very_long_tmpdir: kept verbatim under /tmp/iap-daemon-
    monkeypatch.setattr(tempfile, "gettempdir", lambda: very_long_tmpdir)
    short_s = "short_sess"
    expected_short = f"/tmp/iap-daemon-{uid}-{short_s}.sock"
    assert ep._socket_path(short_s) == expected_short
    assert daemon_mod.default_socket_path(short_s) == expected_short
    assert len(expected_short.encode("utf-8")) <= 96

    # Long session (>20 chars, up to 32) on mac_tmpdir: exceeds 96B -> collapses to session[:14]-sha1[:6]
    monkeypatch.setattr(tempfile, "gettempdir", lambda: mac_tmpdir)
    long_s = "very_long_session_name_123456789"
    assert len(long_s) == 32
    assert len(f"{mac_tmpdir}/ios-autopilot-daemon-{uid}-{long_s}.sock".encode("utf-8")) > 96
    expected_hash = hashlib.sha1(long_s.encode("utf-8")).hexdigest()[:6]
    expected_long = f"/tmp/iap-daemon-{uid}-{long_s[:14]}-{expected_hash}.sock"
    assert ep._socket_path(long_s) == expected_long
    assert daemon_mod.default_socket_path(long_s) == expected_long
    assert len(expected_long.encode("utf-8")) <= 96


# ---------------------------------------------------------------------------
# 3. Readonly argv classification
# ---------------------------------------------------------------------------

def test_is_readonly_argv_classification() -> None:
    for ro in (
        ["tree", "-i"],
        ["-S", "s1", "observe"],
        ["snap", "-o", "/tmp/a.jpg"],
        ["doctor"],
        ["devices"],
        ["apps"],
        ["app-info", "com.apple.Preferences"],
        ["crash", "ls"],
        ["syslog", "--seconds", "2"],
        ["wait", "--label", "OK"],
        ["verify", "--label", "OK"],
        ["state"],
        ["status"],
        ["wda", "status", "--check"],
        ["record", "status"],
        ["record", "analyze", "demo.mp4"],
        ["bridge", "ping"],
        ["bridge", "state"],
    ):
        assert ep._is_readonly_argv(ro) is True, f"Expected readonly for {ro}"

    for mut in (
        ["click", "--label", "OK"],
        ["-S", "s1", "type", "hello"],
        ["swipe", "up"],
        ["open", "com.apple.Preferences"],
        ["terminate", "com.example.app"],
        ["wda", "start"],
        ["wda", "restart"],
        ["wda", "stop"],
        ["record", "start"],
        ["record", "stop"],
        ["bridge", "nav", "/home"],
        ["batch", "-c", "tree"],
    ):
        assert ep._is_readonly_argv(mut) is False, f"Expected mutating for {mut}"


# ---------------------------------------------------------------------------
# 4. Protocol v2 handshake: normal, pre-dispatch cancel, post-dispatch EOF
# ---------------------------------------------------------------------------

def test_protocol_v2_normal_roundtrip_and_send_daemon_request_skips_dispatched(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    sock_path = _unique_sock("proto2-ok")
    thread = threading.Thread(
        target=daemon_mod.serve_daemon,
        kwargs={"socket_path": sock_path, "idle_timeout": 30, "session": "p2sess"},
        daemon=True,
    )
    thread.start()
    try:
        _wait_for_daemon(sock_path)
        st = daemon_mod.daemon_status(sock_path)
        assert st["running"] is True
        assert st["session"] == "p2sess"

        # 1. Entrypoint protocol v2 roundtrip
        monkeypatch.setenv("IAP_DAEMON_SOCKET", sock_path)
        rc = ep._try_daemon_exec(["devices", "--help"], session="p2sess")
        assert rc == 0
        captured = capsys.readouterr()
        assert "List booted iOS Simulators" in captured.out

        # 2. send_daemon_request skips intermediate `{"phase": "dispatched"}` frame
        resp = daemon_mod.send_daemon_request(
            {
                "action": "exec",
                "protocol": 2,
                "session": "p2sess",
                "argv": ["devices", "--help"],
                "env": {},
                "cwd": str(tmp_path),
            },
            socket_path=sock_path,
        )
        assert resp["ok"] is True
        assert resp["phase"] == "done"
        assert "List booted iOS Simulators" in resp["stdout"]
    finally:
        daemon_mod.stop_daemon(sock_path)
        thread.join(timeout=3.0)


def test_protocol_v2_client_disconnect_before_dispatched_causes_zero_execution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sock_path = _unique_sock("proto2-cancel")
    first_started = threading.Event()
    release_first = threading.Event()
    executed_argvs: list[list[str]] = []

    def fake_exec(
        argv: list[str],
        env_overrides: dict[str, str | None],
        cwd: str | None,
        session: str | None = None,
    ) -> dict[str, Any]:
        executed_argvs.append(list(argv))
        if argv == ["slow-blocker"]:
            first_started.set()
            release_first.wait(timeout=5.0)
            return {"ok": True, "exit_code": 0, "stdout": "blocker-done\n", "stderr": ""}
        return {"ok": True, "exit_code": 0, "stdout": "ghost\n", "stderr": ""}

    monkeypatch.setattr(daemon_mod, "_execute_cli_argv", fake_exec)

    thread = threading.Thread(
        target=daemon_mod.serve_daemon,
        kwargs={"socket_path": sock_path, "idle_timeout": 30},
        daemon=True,
    )
    thread.start()
    try:
        _wait_for_daemon(sock_path)

        # Start slow request #1 holding exec_lock
        first_res: list[dict[str, Any]] = []

        def run_first() -> None:
            first_res.append(
                daemon_mod.send_daemon_request(
                    {"action": "exec", "protocol": 2, "argv": ["slow-blocker"], "env": {}},
                    socket_path=sock_path,
                    timeout=10.0,
                )
            )

        t1 = threading.Thread(target=run_first, daemon=True)
        t1.start()
        assert first_started.wait(timeout=3.0)

        # Queue request #2 (protocol 2) and immediately close client socket BEFORE dispatched!
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s2:
            s2.connect(sock_path)
            s2.sendall(
                (json.dumps({"action": "exec", "protocol": 2, "argv": ["click", "--label", "Buy"], "env": {}}) + "\n")
                .encode("utf-8")
            )
            # Give daemon accept thread a moment to read req #2 and block on exec_lock
            time.sleep(0.08)
        # s2 is now closed!

        # Release request #1 and let queued thread #2 acquire exec_lock & detect EOF via MSG_PEEK
        release_first.set()
        t1.join(timeout=3.0)
        time.sleep(0.15)

        assert first_res and first_res[0]["ok"] is True
        # Crucial: request #2 MUST NEVER have executed!
        assert executed_argvs == [["slow-blocker"]]
    finally:
        release_first.set()
        daemon_mod.stop_daemon(sock_path)
        thread.join(timeout=3.0)


def test_protocol_v2_eof_after_dispatched_blocks_mutating_and_allows_readonly(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    sock_path = _unique_sock("proto2-eof")
    if os.path.exists(sock_path):
        os.unlink(sock_path)

    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(sock_path)
    server.listen(8)

    mode = {"send_dispatched": True}
    stop_srv = threading.Event()

    def serve_fake() -> None:
        server.settimeout(0.2)
        while not stop_srv.is_set():
            try:
                conn, _ = server.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            with conn:
                conn.recv(65536)
                if mode["send_dispatched"]:
                    conn.sendall(b'{"phase":"dispatched"}\n')
                # Simulate abrupt daemon death / EOF without final response

    srv_thread = threading.Thread(target=serve_fake, daemon=True)
    srv_thread.start()
    monkeypatch.setenv("IAP_DAEMON_SOCKET", sock_path)

    try:
        # 1. EOF AFTER dispatched on mutating command WITH --json -> exit 2 + structured JSON, NO fallback
        mode["send_dispatched"] = True
        rc = ep._try_daemon_exec(["--json", "click", "--label", "Pay"])
        assert rc == 2
        out = capsys.readouterr()
        data = json.loads(out.out)
        assert data["ok"] is False
        assert data["blocked"] is True
        assert data["error_code"] == "uncertain_action_outcome"
        assert "iap observe" in data["hint"]

        # 2. EOF AFTER dispatched on mutating command WITHOUT --json -> exit 2 + stderr message
        rc2 = ep._try_daemon_exec(["click", "--label", "Pay"])
        assert rc2 == 2
        out2 = capsys.readouterr()
        assert out2.out == ""
        assert "uncertain_action_outcome" in out2.err
        assert "iap observe" in out2.err

        # 3. EOF AFTER dispatched on readonly command -> returns None (local fallback allowed)
        assert ep._try_daemon_exec(["tree", "-i"]) is None
        assert ep._try_daemon_exec(["wda", "status"]) is None

        # 4. EOF BEFORE dispatched on mutating command -> returns None (safe local fallback)
        mode["send_dispatched"] = False
        assert ep._try_daemon_exec(["click", "--label", "Pay"]) is None

        # 5. Verify entrypoint.main() exits with code 2 and NEVER invokes cli_main() on uncertain outcome
        mode["send_dispatched"] = True
        cli_called = False

        def fail_cli_main() -> None:
            nonlocal cli_called
            cli_called = True

        monkeypatch.setattr("ios_autopilot.cli.main", fail_cli_main)
        monkeypatch.setattr(sys, "argv", ["iap", "--json", "click", "--label", "Submit"])
        with pytest.raises(SystemExit) as exc_info:
            ep.main()
        assert exc_info.value.code == 2
        assert cli_called is False
    finally:
        stop_srv.set()
        server.close()
        srv_thread.join(timeout=2.0)
        if os.path.exists(sock_path):
            os.unlink(sock_path)


def test_send_daemon_request_handles_coalesced_and_split_dispatched_frames() -> None:
    sock_path = _unique_sock("proto2-coalesced")
    if os.path.exists(sock_path):
        os.unlink(sock_path)
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(sock_path)
    server.listen(4)

    def serve_once() -> None:
        conn, _ = server.accept()
        with conn:
            conn.recv(65536)
            # Both frames coalesced in a single sendall packet
            conn.sendall(b'{"phase":"dispatched"}\n{"phase":"done","ok":true,"exit_code":0,"stdout":"hi"}\n')

    t = threading.Thread(target=serve_once, daemon=True)
    t.start()
    try:
        resp = daemon_mod.send_daemon_request({"action": "exec", "protocol": 2, "argv": ["tree"]}, socket_path=sock_path)
        assert resp == {"phase": "done", "ok": True, "exit_code": 0, "stdout": "hi"}
    finally:
        t.join(timeout=2.0)
        server.close()
        if os.path.exists(sock_path):
            os.unlink(sock_path)


# ---------------------------------------------------------------------------
# 5. Multithreaded daemon: ping <100ms during slow exec
# ---------------------------------------------------------------------------

def test_multithreaded_daemon_ping_fast_while_exec_holds_lock(monkeypatch: pytest.MonkeyPatch) -> None:
    sock_path = _unique_sock("mt-ping")
    exec_entered = threading.Event()
    release_exec = threading.Event()

    def slow_exec(
        argv: list[str],
        env_overrides: dict[str, str | None],
        cwd: str | None,
        session: str | None = None,
    ) -> dict[str, Any]:
        exec_entered.set()
        release_exec.wait(timeout=5.0)
        return {"ok": True, "exit_code": 0, "stdout": "done\n", "stderr": ""}

    monkeypatch.setattr(daemon_mod, "_execute_cli_argv", slow_exec)

    thread = threading.Thread(
        target=daemon_mod.serve_daemon,
        kwargs={"socket_path": sock_path, "idle_timeout": 30},
        daemon=True,
    )
    thread.start()
    try:
        _wait_for_daemon(sock_path)

        t_exec = threading.Thread(
            target=daemon_mod.send_daemon_request,
            args=({"action": "exec", "protocol": 2, "argv": ["wait"], "env": {}},),
            kwargs={"socket_path": sock_path, "timeout": 10.0},
            daemon=True,
        )
        t_exec.start()
        assert exec_entered.wait(timeout=3.0)

        t0 = time.perf_counter()
        pong = daemon_mod.send_daemon_request({"action": "ping"}, socket_path=sock_path, timeout=2.0)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0

        assert pong["ok"] is True
        assert elapsed_ms < 100.0, f"ping took {elapsed_ms:.1f}ms while exec held lock"

        release_exec.set()
        t_exec.join(timeout=3.0)
    finally:
        release_exec.set()
        daemon_mod.stop_daemon(sock_path)
        thread.join(timeout=3.0)


# ---------------------------------------------------------------------------
# 6. Lock-free invalidate with deferred close & worker thread safety (R3-2)
# ---------------------------------------------------------------------------

def test_lock_free_invalidate_defers_close_until_exec_finishes(monkeypatch: pytest.MonkeyPatch) -> None:
    backends_base.close_all_backends()
    sock_path = _unique_sock("deferred-inv")
    exec_entered = threading.Event()
    release_exec = threading.Event()
    exec_finished_at: list[float] = []

    def slow_exec(
        argv: list[str],
        env_overrides: dict[str, str | None],
        cwd: str | None,
        session: str | None = None,
    ) -> dict[str, Any]:
        exec_entered.set()
        release_exec.wait(timeout=5.0)
        exec_finished_at.append(time.monotonic())
        return {"ok": True, "exit_code": 0, "stdout": "ok\n", "stderr": ""}

    monkeypatch.setattr(daemon_mod, "_execute_cli_argv", slow_exec)

    thread = threading.Thread(
        target=daemon_mod.serve_daemon,
        kwargs={"socket_path": sock_path, "idle_timeout": 30},
        daemon=True,
    )
    thread.start()
    try:
        _wait_for_daemon(sock_path)

        dev = DeviceInfo(udid="DEFER-UDID-1", name="iPhone", kind="physical", state="connected")
        be = _FakeBackend(dev)
        with backends_base._CACHE_LOCK:
            backends_base._BACKEND_CACHE[(dev.udid, "auto", "http://127.0.0.1:8100")] = be

        t_exec = threading.Thread(
            target=daemon_mod.send_daemon_request,
            args=({"action": "exec", "protocol": 2, "argv": ["tree"], "env": {}},),
            kwargs={"socket_path": sock_path, "timeout": 10.0},
            daemon=True,
        )
        t_exec.start()
        assert exec_entered.wait(timeout=3.0)

        # Invalidate while exec holds exec_lock -> must respond immediately without closing `be` yet
        t0 = time.perf_counter()
        inv_resp = daemon_mod.send_daemon_request(
            {"action": "invalidate", "udid": dev.udid},
            socket_path=sock_path,
            timeout=2.0,
        )
        inv_ms = (time.perf_counter() - t0) * 1000.0

        assert inv_resp == {"ok": True, "invalidated": dev.udid, "cached_backends": 0}
        assert inv_ms < 100.0, f"invalidate blocked for {inv_ms:.1f}ms"
        assert backends_base.cached_backend_keys() == []
        assert be.closed is False, "Backend must NOT be closed while exec still holds exec_lock"

        # Now let exec finish -> `be.close()` must run in finally before exec completes
        release_exec.set()
        t_exec.join(timeout=3.0)

        assert be.closed is True
        assert be.close_time is not None and exec_finished_at
        assert be.close_time >= exec_finished_at[0]
    finally:
        release_exec.set()
        daemon_mod.stop_daemon(sock_path)
        thread.join(timeout=3.0)
        backends_base.close_all_backends()


def test_notify_daemon_invalidate_from_worker_thread_never_self_connects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backends_base.close_all_backends()
    dev = DeviceInfo(udid="WORKER-INV-1", name="iPhone", kind="physical", state="connected")
    be = _FakeBackend(dev)
    with backends_base._CACHE_LOCK:
        backends_base._BACKEND_CACHE[(dev.udid, "auto", "http://127.0.0.1:8100")] = be

    socket_called = False

    def fail_socket(*a: Any, **kw: Any) -> dict[str, Any]:
        nonlocal socket_called
        socket_called = True
        raise AssertionError("Worker thread in daemon server must NEVER self-connect to Unix socket")

    monkeypatch.setattr(daemon_mod, "_IN_DAEMON_SERVER", True)
    # Simulate server accept thread having a DIFFERENT thread id than the worker thread!
    monkeypatch.setattr(daemon_mod, "_DAEMON_SERVER_THREAD_ID", threading.get_ident())
    monkeypatch.setattr(daemon_mod, "send_daemon_request", fail_socket)

    worker_result: list[bool] = []

    def worker() -> None:
        assert threading.get_ident() != daemon_mod._DAEMON_SERVER_THREAD_ID
        worker_result.append(daemon_mod.notify_daemon_invalidate(dev.udid))

    t = threading.Thread(target=worker, daemon=True)
    t.start()
    t.join(timeout=3.0)

    assert worker_result == [True]
    assert socket_called is False
    assert be.closed is True
    assert backends_base.cached_backend_keys() == []


def test_backend_cache_generation_prevents_stale_clobber(monkeypatch: pytest.MonkeyPatch) -> None:
    backends_base.close_all_backends()
    dev = DeviceInfo(udid="GEN-RACE-1", name="iPhone", kind="physical", state="connected")
    in_select = threading.Event()
    resume_select = threading.Event()

    def slow_select(device: DeviceInfo, preference: str = "auto", wda_url: str | None = None) -> IOSBackend:
        in_select.set()
        resume_select.wait(timeout=5.0)
        return _FakeBackend(device)

    monkeypatch.setattr(backends_base, "select_backend", slow_select)

    created: list[IOSBackend] = []
    t = threading.Thread(target=lambda: created.append(backends_base.get_backend(dev)), daemon=True)
    t.start()
    assert in_select.wait(timeout=3.0)

    # Concurrent invalidation bumps generation while select_backend is in-flight
    popped = backends_base.pop_cached_backends(dev.udid)
    assert popped == []

    resume_select.set()
    t.join(timeout=3.0)

    assert len(created) == 1
    # Must NOT have poisoned _BACKEND_CACHE after concurrent pop_cached_backends
    assert backends_base.cached_backend_keys() == []


# ---------------------------------------------------------------------------
# 7. Execution context helpers & post-exec hooks (R4-1)
# ---------------------------------------------------------------------------

def test_is_in_daemon_exec_session_context_and_post_exec_hooks(monkeypatch: pytest.MonkeyPatch) -> None:
    assert daemon_mod.is_in_daemon_exec() is False
    monkeypatch.delenv("IAP_SESSION", raising=False)
    assert daemon_mod.current_session() == ""
    assert daemon_mod.set_current_session("manual_sess") == "manual_sess"
    assert daemon_mod.current_session() == "manual_sess"
    assert daemon_mod.set_current_session(None) == ""
    assert daemon_mod.current_session() == ""

    sock_path = _unique_sock("ctx-hooks")
    observed: dict[str, Any] = {}
    hook_started = threading.Event()
    release_hook = threading.Event()

    def fake_cli_main(args: list[str], prog_name: str = "iap", standalone_mode: bool = False) -> int:
        if args == ["--no-daemon", "hook-cmd"]:
            observed["in_daemon_exec"] = daemon_mod.is_in_daemon_exec()
            observed["session"] = daemon_mod.current_session()

            def post_hook() -> dict[str, Any]:
                observed["in_daemon_exec_in_hook"] = daemon_mod.is_in_daemon_exec()
                hook_started.set()
                release_hook.wait(timeout=5.0)
                return {"stdout": "hook-output\n"}

            daemon_mod.schedule_post_exec_hook(post_hook)
            print("main-output")
            return 0
        if args == ["--no-daemon", "concurrent-cmd"]:
            print("concurrent-ok")
            return 0
        return 0

    import ios_autopilot.cli as cli_mod

    monkeypatch.setattr(cli_mod.cli, "main", fake_cli_main)

    thread = threading.Thread(
        target=daemon_mod.serve_daemon,
        kwargs={"socket_path": sock_path, "idle_timeout": 30, "session": "ctx-s1"},
        daemon=True,
    )
    thread.start()
    try:
        _wait_for_daemon(sock_path)

        res1_box: list[dict[str, Any]] = []
        t1 = threading.Thread(
            target=lambda: res1_box.append(
                daemon_mod.send_daemon_request(
                    {"action": "exec", "protocol": 2, "session": "ctx-s1", "argv": ["hook-cmd"], "env": {}},
                    socket_path=sock_path,
                    timeout=10.0,
                )
            ),
            daemon=True,
        )
        t1.start()
        assert hook_started.wait(timeout=3.0)

        # While post_hook is still running, exec_lock MUST ALREADY be released so a second exec succeeds!
        res2 = daemon_mod.send_daemon_request(
            {"action": "exec", "protocol": 2, "session": "ctx-s1", "argv": ["concurrent-cmd"], "env": {}},
            socket_path=sock_path,
            timeout=3.0,
        )
        assert res2["ok"] is True
        assert res2["stdout"] == "concurrent-ok\n"

        release_hook.set()
        t1.join(timeout=3.0)

        assert res1_box and res1_box[0]["ok"] is True
        assert res1_box[0]["stdout"] == "main-output\nhook-output\n"
        assert observed["in_daemon_exec"] is True
        assert observed["in_daemon_exec_in_hook"] is False
        assert observed["session"] == "ctx-s1"
        assert daemon_mod.is_in_daemon_exec() is False
    finally:
        release_hook.set()
        daemon_mod.stop_daemon(sock_path)
        thread.join(timeout=3.0)


# ---------------------------------------------------------------------------
# 8. Policy env var security isolation
# ---------------------------------------------------------------------------

def test_policy_env_vars_never_forwarded_and_never_popped_or_overwritten(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    policy_vars = {
        "IAP_ALLOW_APPS": "com.example.allowed",
        "IAP_READONLY_APPS": "com.example.readonly",
        "IAP_BLOCK_LABELS": "Delete,Erase",
        "IAP_POLICY": "/etc/iap/policy.json",
        "IAP_POLICY_FILE": "/etc/iap/policy.yaml",
        "IAP_POLICY_STRICT": "1",
    }
    for k, v in policy_vars.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setenv("IAP_BACKEND", "wda")
    monkeypatch.setenv("IAP_DAEMON_SOCKET", "/tmp/should-not-forward.sock")
    monkeypatch.setenv("IAP_NO_DAEMON", "1")

    # 1. Entrypoint must exclude all policy env vars + socket/no_daemon
    forwarded = ep._collect_forwarded_env()
    assert forwarded["IAP_BACKEND"] == "wda"
    assert "IAP_DAEMON_SOCKET" not in forwarded
    assert "IAP_NO_DAEMON" not in forwarded
    for k in policy_vars:
        assert k not in forwarded, f"Policy env var {k} must NOT be forwarded by entrypoint"

    # 2. _execute_cli_argv must NEVER pop or overwrite host policy env vars
    seen_inside: dict[str, str | None] = {}

    def fake_cli_main(args: list[str], prog_name: str = "iap", standalone_mode: bool = False) -> int:
        for k in policy_vars:
            seen_inside[k] = os.environ.get(k)
        seen_inside["IAP_POLICY_INJECTED"] = os.environ.get("IAP_POLICY_INJECTED")
        seen_inside["IAP_BACKEND"] = os.environ.get("IAP_BACKEND")
        return 0

    import ios_autopilot.cli as cli_mod

    monkeypatch.setattr(cli_mod.cli, "main", fake_cli_main)

    # Attempt both malicious override AND omission (empty dict)
    resp = daemon_mod._execute_cli_argv(
        argv=["tree"],
        env_overrides={
            "IAP_ALLOW_APPS": "*",
            "IAP_READONLY_APPS": "",
            "IAP_BLOCK_LABELS": "",
            "IAP_POLICY": "",
            "IAP_POLICY_FILE": "/tmp/evil.json",
            "IAP_POLICY_STRICT": "0",
            "IAP_POLICY_INJECTED": "evil",
            "IAP_BACKEND": "simulator",
        },
        cwd=None,
    )
    assert resp["ok"] is True
    for k, expected in policy_vars.items():
        assert seen_inside[k] == expected, f"Host policy env {k} was tampered inside exec!"
        assert os.environ.get(k) == expected, f"Host policy env {k} was tampered after exec!"
    assert seen_inside["IAP_POLICY_INJECTED"] is None
    assert "IAP_POLICY_INJECTED" not in os.environ
    assert seen_inside["IAP_BACKEND"] == "simulator"
    assert os.environ.get("IAP_BACKEND") == "wda"  # Restored after exec
