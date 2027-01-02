"""Local Unix-socket daemon (`iap daemon`) that keeps warm backends alive.

Keeping `iap daemon` running eliminates Python startup/import overhead AND
keeps both `axe serve` (Simulator) and persistent tuned WDA HTTP connections
(Physical Device) warm across separate CLI calls.
"""

from __future__ import annotations

import contextlib
import contextvars
import errno
import io
import json
import os
import select
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable

from .entrypoint import (
    SESSION_NAME_RE,
    _socket_path as _entrypoint_socket_path,
    is_policy_env_key,
)
from .policy import (
    DaemonPolicy,
    get_active_policy,
    load_policy,
    set_active_policy,
)

DEFAULT_IDLE_TIMEOUT = 1800  # 30 minutes

_IN_DAEMON_SERVER = False
_DAEMON_SERVER_THREAD_ID: int | None = None  # Deprecated; retained for backward test compatibility

_EXEC_LOCAL = threading.local()
_CURRENT_SESSION: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "iap_current_session",
    default=None,
)

_EXCLUDED_ENV_KEYS = frozenset({"IAP_DAEMON_SOCKET", "IAP_NO_DAEMON"})

_FORWARDED_ENV_VARS = (
    "IAP_UDID",
    "IOS_UDID",
    "IAP_BACKEND",
    "IAP_WDA_URL",
    "IAP_WDA_MJPEG_PORT",
    "IAP_WDA_MJPEG_URL",
    "IAP_WDA_FAST_INPUT",
    "IAP_WDA_TREE_TIMEOUT",
    "IAP_WDA_INPUT_TIMEOUT",
    "IAP_WDA_SCREENSHOT_TIMEOUT",
    "IAP_WDA_COOLDOWN_SEC",
    "IAP_BRIDGE_PORT",
    "IAP_TIMEOUT_SCALE",
    "IAP_PMD3_TUNNEL",
    "IAP_PREFER_SIMULATOR",
    "IAP_DEVICE_CACHE_TTL_SEC",
    "IAP_CACHE_STALE_SEC",
    "IAP_AXE_ROTATE_CALLS",
    "IAP_AXE_SLOW_MS",
    "IAP_SNAP_PRESET",
    "IAP_SNAP_MAX_WIDTH",
    "IAP_SNAP_QUALITY",
    "IAP_LOCK_TIMEOUT",
)


def is_in_daemon_exec() -> bool:
    """Return True when executing inside daemon `_execute_cli_argv` on the current thread."""
    return bool(getattr(_EXEC_LOCAL, "in_daemon_exec", False))


def is_in_batch_exec() -> bool:
    """Return True when executing inside `batch.run_batch` on the current thread."""
    return bool(getattr(_EXEC_LOCAL, "in_batch_exec", False))


@contextlib.contextmanager
def scoped_batch_exec():
    """Mark the current thread as executing inside `run_batch` (re-entrant safe)."""
    prev = getattr(_EXEC_LOCAL, "in_batch_exec", False)
    _EXEC_LOCAL.in_batch_exec = True
    try:
        yield
    finally:
        _EXEC_LOCAL.in_batch_exec = prev


def current_session() -> str:
    """Return the active session name for the current execution context (empty string if default)."""
    val = _CURRENT_SESSION.get()
    if val is not None:
        return val
    return os.environ.get("IAP_SESSION", "").strip()


def set_current_session(session: str | None) -> str:
    """Set the active session name for the current execution context and return the normalized value."""
    norm = (session or "").strip()
    if norm and not SESSION_NAME_RE.match(norm):
        raise ValueError(f"Invalid session name {norm!r}: must match {SESSION_NAME_RE.pattern}")
    _CURRENT_SESSION.set(norm)
    return norm


def schedule_post_exec_hook(fn: Callable[[], Any]) -> None:
    """Register a callback to run AFTER `exec_lock` is released before returning the daemon response.

    If `fn()` returns a `str`, it is appended to response `stdout`.
    If `fn()` returns a `dict`, optional `stdout`/`stderr` strings are appended and
    `ok`/`exit_code` are merged into the response.
    """
    hooks = getattr(_EXEC_LOCAL, "post_exec_hooks", None)
    if hooks is None:
        hooks = []
        _EXEC_LOCAL.post_exec_hooks = hooks
    hooks.append(fn)


def _apply_post_exec_hooks(hooks: list[Callable[[], Any]], resp: dict[str, Any]) -> dict[str, Any]:
    if not hooks:
        return resp
    merged = dict(resp)
    for fn in hooks:
        try:
            result = fn()
        except Exception as exc:
            merged["stderr"] = (merged.get("stderr") or "") + f"Error: {exc}\n"
            merged["ok"] = False
            if int(merged.get("exit_code", 0)) == 0:
                merged["exit_code"] = 1
            continue
        if isinstance(result, str):
            merged["stdout"] = (merged.get("stdout") or "") + result
        elif isinstance(result, dict):
            if result.get("stdout"):
                merged["stdout"] = (merged.get("stdout") or "") + str(result["stdout"])
            if result.get("stderr"):
                merged["stderr"] = (merged.get("stderr") or "") + str(result["stderr"])
            if "exit_code" in result and isinstance(result["exit_code"], int):
                merged["exit_code"] = result["exit_code"]
            if "ok" in result:
                merged["ok"] = bool(result["ok"]) and int(merged.get("exit_code", 0)) == 0
    return merged


def _resolve_session_arg(session: str | None) -> str | None:
    raw = session if session is not None else os.environ.get("IAP_SESSION", "")
    norm = raw.strip() if raw else ""
    if not norm:
        return None
    if not SESSION_NAME_RE.match(norm):
        raise ValueError(f"Invalid session name {norm!r}: must match {SESSION_NAME_RE.pattern}")
    return norm


def default_socket_path(session: str | None = None) -> str:
    env_path = os.environ.get("IAP_DAEMON_SOCKET")
    if env_path:
        return env_path
    eff_session = _resolve_session_arg(session)
    return _entrypoint_socket_path(eff_session)


def _pid_path(socket_path: str) -> str:
    return f"{socket_path}.pid"


def _recv_json_line(conn: socket.socket, buf: bytearray | None = None) -> dict[str, Any]:
    if buf is None:
        buf = bytearray()
    while True:
        nl = buf.find(b"\n")
        if nl != -1:
            raw = bytes(buf[:nl]).decode("utf-8", errors="replace").strip()
            del buf[: nl + 1]
            if not raw:
                continue
            return json.loads(raw)
        data = conn.recv(65536)
        if not data:
            raw = bytes(buf).decode("utf-8", errors="replace").strip()
            buf.clear()
            if not raw:
                return {}
            return json.loads(raw)
        buf.extend(data)


def send_daemon_request(
    payload: dict[str, Any],
    socket_path: str | None = None,
    timeout: float = 120.0,
    session: str | None = None,
) -> dict[str, Any]:
    if not hasattr(socket, "AF_UNIX"):
        raise RuntimeError("Unix domain sockets are not supported on this platform.")
    path = socket_path or default_socket_path(session=session)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout)
        sock.connect(path)
        sock.sendall((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
        buf = bytearray()
        while True:
            resp = _recv_json_line(sock, buf=buf)
            if not resp:
                return {}
            if resp.get("phase") == "dispatched":
                continue
            return resp


def is_daemon_running(socket_path: str | None = None, session: str | None = None) -> bool:
    path = socket_path or default_socket_path(session=session)
    if not os.path.exists(path):
        return False
    try:
        res = send_daemon_request({"action": "ping"}, socket_path=path, timeout=1.5)
        return bool(res.get("ok"))
    except Exception:
        return False


def notify_daemon_invalidate(
    udid: str | None = None,
    socket_path: str | None = None,
    session: str | None = None,
) -> bool:
    """Invalidate cached backends in-process and notify any running daemon process."""
    from .backends.base import invalidate_backend

    invalidate_backend(udid)
    if _IN_DAEMON_SERVER:
        return True

    path = socket_path or default_socket_path(session=session)
    if not os.path.exists(path):
        return False
    try:
        res = send_daemon_request(
            {"action": "invalidate", "udid": udid},
            socket_path=path,
            timeout=1.5,
        )
        return bool(res.get("ok"))
    except Exception:
        return False


def daemon_status(socket_path: str | None = None, session: str | None = None) -> dict[str, Any]:
    path = socket_path or default_socket_path(session=session)
    if not os.path.exists(path):
        return {"ok": True, "running": False, "socket": path}
    try:
        res = send_daemon_request({"action": "ping"}, socket_path=path, timeout=2.0)
        st: dict[str, Any] = {
            "ok": True,
            "running": bool(res.get("ok")),
            "socket": path,
            "pid": res.get("pid"),
            "uptime_sec": res.get("uptime_sec"),
            "idle_timeout_sec": res.get("idle_timeout_sec"),
            "requests_served": res.get("requests_served"),
            "cached_backends": res.get("cached_backends", []),
            "streams": res.get("streams", {}),
            "recordings": res.get("recordings", {}),
            "policy_active": bool(res.get("policy_active", False)),
            "policy_hash": res.get("policy_hash"),
        }
        if res.get("session"):
            st["session"] = res["session"]
        return st
    except Exception as exc:
        return {"ok": True, "running": False, "socket": path, "stale_error": str(exc)}


def daemon_stream_start(
    udid: str | None = None,
    mjpeg_url: str | None = None,
    max_size: int = 540,
    fps: int = 15,
    socket_path: str | None = None,
    session: str | None = None,
) -> dict[str, Any]:
    path = socket_path or default_socket_path(session=session)
    if not is_daemon_running(path):
        raise RuntimeError(f"Daemon is not running (socket={path}). Start it with `iap daemon start --stream`.")
    return send_daemon_request(
        {
            "action": "stream_start",
            "udid": udid,
            "mjpeg_url": mjpeg_url,
            "max_size": int(max_size),
            "fps": int(fps),
        },
        socket_path=path,
        timeout=15.0,
    )


def daemon_stream_stop(
    udid: str | None = None,
    socket_path: str | None = None,
    session: str | None = None,
) -> dict[str, Any]:
    path = socket_path or default_socket_path(session=session)
    if not is_daemon_running(path):
        raise RuntimeError(f"Daemon is not running (socket={path}).")
    return send_daemon_request(
        {"action": "stream_stop", "udid": udid},
        socket_path=path,
        timeout=10.0,
    )


def daemon_stream_status(
    udid: str | None = None,
    socket_path: str | None = None,
    session: str | None = None,
) -> dict[str, Any]:
    path = socket_path or default_socket_path(session=session)
    if not is_daemon_running(path):
        return {"ok": True, "daemon_running": False, "streams": {}}
    res = send_daemon_request(
        {"action": "stream_status", "udid": udid},
        socket_path=path,
        timeout=5.0,
    )
    res["daemon_running"] = True
    return res


def stop_daemon(socket_path: str | None = None, session: str | None = None) -> dict[str, Any]:
    path = socket_path or default_socket_path(session=session)
    pid_file = _pid_path(path)
    stopped = False

    if os.path.exists(path):
        try:
            res = send_daemon_request({"action": "shutdown"}, socket_path=path, timeout=3.0)
            stopped = bool(res.get("ok"))
        except Exception:
            pass

    if not stopped and os.path.exists(pid_file):
        try:
            pid = int(Path(pid_file).read_text(encoding="utf-8").strip())
            os.kill(pid, signal.SIGTERM)
            stopped = True
        except Exception:
            pass

    for _ in range(20):
        if not os.path.exists(path):
            break
        time.sleep(0.05)

    for p in (path, pid_file):
        if os.path.exists(p):
            try:
                os.unlink(p)
            except OSError:
                pass

    return {"ok": True, "stopped": stopped, "socket": path}


def start_daemon(
    socket_path: str | None = None,
    idle_timeout: int = DEFAULT_IDLE_TIMEOUT,
    foreground: bool = False,
    stream: bool = False,
    stream_max_size: int = 540,
    stream_fps: int = 15,
    udid: str | None = None,
    mjpeg_url: str | None = None,
    session: str | None = None,
    policy_path: str | None = None,
) -> dict[str, Any]:
    if not hasattr(socket, "AF_UNIX"):
        raise RuntimeError("`iap daemon` requires Unix domain sockets (macOS/Linux).")

    eff_session = _resolve_session_arg(session)
    path = socket_path or default_socket_path(session=session)
    requested_policy: DaemonPolicy | None = load_policy(policy_path) if policy_path else None
    requested_hash: str | None = requested_policy.policy_hash if requested_policy else None

    if is_daemon_running(path):
        st = daemon_status(path)
        running_hash: str | None = st.get("policy_hash") or None
        if requested_hash != running_hash:
            return {
                "ok": False,
                "blocked": True,
                "error_code": "daemon_policy_mismatch",
                "error": (
                    "Daemon is already running with a different policy "
                    f"(running={running_hash or 'none'}, requested={requested_hash or 'none'}). "
                    "Stop the running daemon (`iap daemon stop`) or start a separate `-S <session>`."
                ),
                "running_policy_hash": running_hash,
                "requested_policy_hash": requested_hash,
                "socket": path,
            }
        stream_res: dict[str, Any] | None = None
        if stream:
            try:
                stream_res = daemon_stream_start(
                    udid=udid,
                    mjpeg_url=mjpeg_url,
                    max_size=stream_max_size,
                    fps=stream_fps,
                    socket_path=path,
                )
            except Exception as exc:
                stream_res = {"ok": False, "error": str(exc)}
            st = daemon_status(path)
        st["already_running"] = True
        if stream_res is not None:
            st["stream"] = stream_res
            if not stream_res.get("ok"):
                st["ok"] = False
                st["error"] = stream_res.get("error") or "Failed to start background stream."
        return st

    if foreground:
        serve_daemon(
            socket_path=path,
            idle_timeout=idle_timeout,
            stream=stream,
            stream_udid=udid,
            stream_mjpeg_url=mjpeg_url,
            stream_max_size=stream_max_size,
            stream_fps=stream_fps,
            session=eff_session,
            policy_path=policy_path,
        )
        return {"ok": True, "running": False, "socket": path}

    if os.path.exists(path):
        try:
            os.unlink(path)
        except OSError:
            pass

    cmd = [
        sys.executable,
        "-m",
        "ios_autopilot.daemon",
        "--socket",
        path,
        "--idle-timeout",
        str(idle_timeout),
    ]
    if eff_session:
        cmd.extend(["--session", eff_session])
    if policy_path:
        cmd.extend(["--policy", os.path.abspath(os.path.expanduser(policy_path))])
    if stream:
        cmd.extend(["--stream", "--stream-max-size", str(stream_max_size), "--stream-fps", str(stream_fps)])
        if udid:
            cmd.extend(["--udid", udid])
        if mjpeg_url:
            cmd.extend(["--mjpeg-url", mjpeg_url])

    subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        close_fds=True,
    )

    deadline = time.perf_counter() + 5.0
    while time.perf_counter() < deadline:
        if is_daemon_running(path):
            st = daemon_status(path)
            st["already_running"] = False
            return st
        time.sleep(0.05)

    raise RuntimeError(f"Daemon failed to start within 5s (socket={path}).")


def restart_daemon(
    socket_path: str | None = None,
    idle_timeout: int = DEFAULT_IDLE_TIMEOUT,
    session: str | None = None,
    policy_path: str | None = None,
) -> dict[str, Any]:
    """Stop any running daemon (recycling cached `axe serve`/WDA sessions) and start a fresh one."""
    path = socket_path or default_socket_path(session=session)
    if is_daemon_running(path):
        st = daemon_status(path)
        running_hash: str | None = st.get("policy_hash") or None
        requested_hash: str | None = load_policy(policy_path).policy_hash if policy_path else None
        if running_hash and requested_hash != running_hash:
            return {
                "ok": False,
                "blocked": True,
                "error_code": "daemon_policy_mismatch",
                "error": "Cannot restart policy-enforced daemon without matching --policy.",
                "running_policy_hash": running_hash,
                "requested_policy_hash": requested_hash,
                "socket": path,
            }
    stop_daemon(socket_path=path, session=session)
    res = start_daemon(
        socket_path=path,
        idle_timeout=idle_timeout,
        foreground=False,
        session=session,
        policy_path=policy_path,
    )
    res["restarted"] = True
    return res


def _is_forwarded_env_key(key: str) -> bool:
    if key in _EXCLUDED_ENV_KEYS or is_policy_env_key(key):
        return False
    return key == "IOS_UDID" or key.startswith("IAP_")


def _execute_cli_argv(
    argv: list[str],
    env_overrides: dict[str, str | None],
    cwd: str | None,
    session: str | None = None,
) -> dict[str, Any]:
    import click

    from .backends import invalidate_backend
    from .cli import cli
    from .device import invalidate_device_cache

    managed_keys = {k for k in _FORWARDED_ENV_VARS if _is_forwarded_env_key(k)} | {
        k for k in env_overrides.keys() if _is_forwarded_env_key(k)
    }
    saved_env: dict[str, str | None] = {}
    for k in managed_keys:
        saved_env[k] = os.environ.get(k)
        val = env_overrides.get(k)
        if val is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = val

    # Resolve and apply session context without touching host policy env vars
    if session is not None:
        eff_session = session.strip()
        if "IAP_SESSION" not in saved_env:
            saved_env["IAP_SESSION"] = os.environ.get("IAP_SESSION")
        if eff_session:
            os.environ["IAP_SESSION"] = eff_session
        else:
            os.environ.pop("IAP_SESSION", None)
    elif "IAP_SESSION" in env_overrides:
        eff_session = (env_overrides.get("IAP_SESSION") or "").strip()
    else:
        eff_session = os.environ.get("IAP_SESSION", "").strip()

    try:
        prev_cwd: str | None = os.getcwd()
    except OSError:
        prev_cwd = None
    if cwd and os.path.isdir(cwd):
        try:
            os.chdir(cwd)
        except OSError:
            pass

    out_buf = io.StringIO()
    err_buf = io.StringIO()
    exit_code = 0
    run_argv = ["--no-daemon", *[a for a in argv if a != "--no-daemon"]]

    prev_in_exec = getattr(_EXEC_LOCAL, "in_daemon_exec", False)
    externally_managed_hooks = getattr(_EXEC_LOCAL, "post_exec_hooks", None) is not None
    local_hooks: list[Callable[[], Any]] | None = None
    if not externally_managed_hooks:
        local_hooks = []
        _EXEC_LOCAL.post_exec_hooks = local_hooks
    _EXEC_LOCAL.in_daemon_exec = True
    session_token = _CURRENT_SESSION.set(eff_session)

    try:
        with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
            ret = cli.main(args=run_argv, prog_name="iap", standalone_mode=False)
        if isinstance(ret, int) and not isinstance(ret, bool) and ret != 0:
            exit_code = ret
    except click.exceptions.Exit as exc:
        exit_code = exc.exit_code
    except click.ClickException as exc:
        err_buf.write(f"Error: {exc.format_message()}\n")
        exit_code = exc.exit_code
    except SystemExit as exc:
        exit_code = exc.code if isinstance(exc.code, int) else 1
    except Exception as exc:
        low = str(exc).lower()
        if any(k in low for k in ("connection", "broken pipe", "eof", "socket", "wda", "axe serve", "device")):
            invalidate_backend()
            invalidate_device_cache()
        err_buf.write(f"Error: {exc}\n")
        exit_code = 1
    finally:
        _CURRENT_SESSION.reset(session_token)
        _EXEC_LOCAL.in_daemon_exec = prev_in_exec
        if not externally_managed_hooks:
            _EXEC_LOCAL.post_exec_hooks = None
        for k, v in saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        if prev_cwd:
            try:
                os.chdir(prev_cwd)
            except OSError:
                pass

    resp: dict[str, Any] = {
        "ok": exit_code == 0,
        "exit_code": exit_code,
        "stdout": out_buf.getvalue(),
        "stderr": err_buf.getvalue(),
    }
    if local_hooks:
        resp = _apply_post_exec_hooks(local_hooks, resp)
    return resp


def _probe_peer_alive(conn: socket.socket) -> bool:
    """Non-blocking MSG_PEEK probe to detect if peer closed while queued on `exec_lock`."""
    peek_flag = getattr(socket, "MSG_PEEK", 0)
    dontwait_flag = getattr(socket, "MSG_DONTWAIT", 0)
    if not (peek_flag and dontwait_flag):
        return True
    prev_timeout = conn.gettimeout()
    try:
        conn.settimeout(0.0)
        peek = conn.recv(1, peek_flag | dontwait_flag)
        return peek != b""
    except BlockingIOError:
        return True
    except OSError as exc:
        if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
            return True
        return False
    finally:
        try:
            conn.settimeout(prev_timeout)
        except OSError:
            pass


def serve_daemon(
    socket_path: str | None = None,
    idle_timeout: int = DEFAULT_IDLE_TIMEOUT,
    stream: bool = False,
    stream_udid: str | None = None,
    stream_mjpeg_url: str | None = None,
    stream_max_size: int = 540,
    stream_fps: int = 15,
    session: str | None = None,
    policy_path: str | None = None,
) -> None:
    if not hasattr(socket, "AF_UNIX"):
        raise RuntimeError("Unix domain sockets are not supported on this platform.")

    active_policy: DaemonPolicy | None = load_policy(policy_path) if policy_path else None
    prev_policy = get_active_policy()

    eff_session = _resolve_session_arg(session)
    prev_session_env = os.environ.get("IAP_SESSION")
    if session is not None:
        if eff_session:
            os.environ["IAP_SESSION"] = eff_session
        else:
            os.environ.pop("IAP_SESSION", None)

    path = socket_path or default_socket_path(session=session)
    pid_file = _pid_path(path)
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    if os.path.exists(path):
        os.unlink(path)

    # Pre-import modules once so client invocations pay ~0ms import cost
    from . import actions, backends, cli, device, stream as stream_mod  # noqa: F401
    from .backends import base as backends_base

    stream_mgr = stream_mod.get_stream_manager()
    record_mgr = stream_mod.get_record_manager()

    if stream:
        try:
            dev = device.resolve_device(stream_udid)
            stream_mgr.start_stream(
                dev,
                mjpeg_url=stream_mjpeg_url,
                max_size=stream_max_size,
                fps=stream_fps,
            )
        except Exception:
            pass

    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(path)
    os.chmod(path, 0o600)
    server.listen(16)
    Path(pid_file).write_text(str(os.getpid()), encoding="utf-8")

    started_at = time.monotonic()
    state_lock = threading.Lock()
    state: dict[str, Any] = {
        "last_active": started_at,
        "requests_served": 0,
    }
    stop_event = threading.Event()
    exec_lock = threading.Lock()

    _pending_close_lock = threading.Lock()
    _pending_closes: list[Any] = []
    _exec_active = False

    def _drain_pending_closes() -> list[Any]:
        with _pending_close_lock:
            to_close = list(_pending_closes)
            _pending_closes.clear()
        return to_close

    def _close_backends_safely(items: list[Any]) -> None:
        for be in items:
            try:
                be.close()
            except Exception:
                pass

    def _send_json(conn: socket.socket, payload: dict[str, Any]) -> None:
        try:
            conn.sendall((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
        except OSError:
            pass

    def _handle_client(conn: socket.socket) -> None:
        nonlocal _exec_active
        with conn:
            conn.settimeout(30.0)
            try:
                req = _recv_json_line(conn)
            except Exception as exc:
                _send_json(
                    conn,
                    {"ok": False, "exit_code": 1, "stdout": "", "stderr": f"Daemon protocol error: {exc}\n"},
                )
                return

            with state_lock:
                state["last_active"] = time.monotonic()
            action = req.get("action")

            if action == "ping":
                with state_lock:
                    served = state["requests_served"]
                resp: dict[str, Any] = {
                    "ok": True,
                    "pid": os.getpid(),
                    "uptime_sec": round(time.monotonic() - started_at, 1),
                    "idle_timeout_sec": idle_timeout,
                    "requests_served": served,
                    "cached_backends": backends.cached_backend_keys(),
                    "streams": stream_mgr.status(),
                    "recordings": record_mgr.status(),
                    "policy_active": bool(active_policy),
                    "policy_hash": active_policy.policy_hash if active_policy else None,
                }
                if eff_session:
                    resp["session"] = eff_session
                _send_json(conn, resp)
            elif action == "invalidate":
                udid = req.get("udid")
                popped = backends_base.pop_cached_backends(udid)
                close_now: list[Any] = []
                with _pending_close_lock:
                    if _exec_active:
                        _pending_closes.extend(popped)
                    else:
                        close_now = popped
                _close_backends_safely(close_now)
                resp = {
                    "ok": True,
                    "invalidated": udid or "all",
                    "cached_backends": len(backends.cached_backend_keys()),
                }
                _send_json(conn, resp)
            elif action == "stream_start":
                try:
                    dev = device.resolve_device(req.get("udid"))
                    resp = stream_mgr.start_stream(
                        dev,
                        mjpeg_url=req.get("mjpeg_url"),
                        max_size=int(req.get("max_size") or 540),
                        fps=int(req.get("fps") or 15),
                    )
                except Exception as exc:
                    resp = {"ok": False, "error": str(exc)}
                _send_json(conn, resp)
            elif action == "stream_stop":
                req_udid = req.get("udid")
                if req_udid:
                    resp = stream_mgr.stop_stream(str(req_udid))
                else:
                    stream_mgr.stop_all()
                    resp = {"ok": True, "stopped": True, "udid": "all"}
                _send_json(conn, resp)
            elif action == "stream_status":
                req_udid = req.get("udid")
                if req_udid:
                    resp = stream_mgr.status(str(req_udid))
                else:
                    resp = {"ok": True, "streams": stream_mgr.status()}
                _send_json(conn, resp)
            elif action == "shutdown":
                _send_json(conn, {"ok": True, "pid": os.getpid()})
                stop_event.set()
            elif action == "exec":
                try:
                    protocol = int(req.get("protocol", 1))
                except (TypeError, ValueError):
                    protocol = 1

                req_session = req.get("session")
                exec_session = req_session if req_session is not None else eff_session
                post_hooks: list[Callable[[], Any]] = []
                resp_obj: dict[str, Any] | None = None

                with exec_lock:
                    with _pending_close_lock:
                        _exec_active = True
                    try:
                        if protocol >= 2:
                            if not _probe_peer_alive(conn):
                                return
                            try:
                                conn.sendall(b'{"phase":"dispatched"}\n')
                            except (BrokenPipeError, ConnectionResetError, OSError):
                                return

                        with state_lock:
                            state["requests_served"] += 1

                        _EXEC_LOCAL.post_exec_hooks = post_hooks
                        try:
                            resp_obj = _execute_cli_argv(
                                argv=list(req.get("argv") or []),
                                env_overrides=dict(req.get("env") or {}),
                                cwd=req.get("cwd"),
                                session=exec_session,
                            )
                        finally:
                            _EXEC_LOCAL.post_exec_hooks = None
                    finally:
                        with _pending_close_lock:
                            _exec_active = False
                            to_close = list(_pending_closes)
                            _pending_closes.clear()
                        _close_backends_safely(to_close)

                if resp_obj is None:
                    return

                if post_hooks:
                    resp_obj = _apply_post_exec_hooks(post_hooks, resp_obj)

                with state_lock:
                    state["last_active"] = time.monotonic()

                if protocol >= 2:
                    resp_obj = dict(resp_obj)
                    resp_obj["phase"] = "done"

                _send_json(conn, resp_obj)
            else:
                _send_json(
                    conn,
                    {"ok": False, "exit_code": 1, "stdout": "", "stderr": f"Unknown daemon action: {action}\n"},
                )

    def _handle_sigterm(signum: int, frame: Any) -> None:
        stop_event.set()

    if threading.current_thread() is threading.main_thread():
        signal.signal(signal.SIGTERM, _handle_sigterm)
        signal.signal(signal.SIGINT, _handle_sigterm)

    global _IN_DAEMON_SERVER, _DAEMON_SERVER_THREAD_ID
    prev_in_daemon = _IN_DAEMON_SERVER
    prev_thread_id = _DAEMON_SERVER_THREAD_ID
    _IN_DAEMON_SERVER = True
    _DAEMON_SERVER_THREAD_ID = threading.get_ident()
    set_active_policy(active_policy)

    try:
        while not stop_event.is_set():
            with state_lock:
                idle_elapsed = time.monotonic() - state["last_active"]
            with _pending_close_lock:
                busy = _exec_active
            if idle_timeout > 0 and not busy and idle_elapsed >= idle_timeout:
                break
            readable, _, _ = select.select([server], [], [], 0.5)
            if not readable:
                continue
            try:
                conn, _ = server.accept()
            except OSError:
                continue
            worker = threading.Thread(
                target=_handle_client,
                args=(conn,),
                name="iap-daemon-client",
                daemon=True,
            )
            worker.start()
    finally:
        set_active_policy(prev_policy)
        _IN_DAEMON_SERVER = prev_in_daemon
        _DAEMON_SERVER_THREAD_ID = prev_thread_id
        if session is not None:
            if prev_session_env is None:
                os.environ.pop("IAP_SESSION", None)
            else:
                os.environ["IAP_SESSION"] = prev_session_env
        _close_backends_safely(_drain_pending_closes())
        try:
            record_mgr.stop_all()
        except Exception:
            pass
        try:
            stream_mgr.stop_all()
        except Exception:
            pass
        try:
            backends.close_all_backends()
        except Exception:
            pass
        server.close()
        for p in (path, pid_file):
            if os.path.exists(p):
                try:
                    os.unlink(p)
                except OSError:
                    pass


def _cli_entry() -> None:
    import argparse

    parser = argparse.ArgumentParser(description="ios-autopilot Unix socket daemon")
    parser.add_argument("--socket", default=None)
    parser.add_argument("--session", default=None)
    parser.add_argument("--idle-timeout", type=int, default=DEFAULT_IDLE_TIMEOUT)
    parser.add_argument("--stream", action="store_true")
    parser.add_argument("--stream-max-size", type=int, default=540)
    parser.add_argument("--stream-fps", type=int, default=15)
    parser.add_argument("--udid", default=None)
    parser.add_argument("--mjpeg-url", default=None)
    parser.add_argument("--policy", default=None)
    args = parser.parse_args()
    sock_path = args.socket or default_socket_path(session=args.session)
    serve_daemon(
        socket_path=sock_path,
        idle_timeout=args.idle_timeout,
        stream=args.stream,
        stream_udid=args.udid,
        stream_mjpeg_url=args.mjpeg_url,
        stream_max_size=args.stream_max_size,
        stream_fps=args.stream_fps,
        session=args.session,
        policy_path=args.policy,
    )


if __name__ == "__main__":
    _cli_entry()
