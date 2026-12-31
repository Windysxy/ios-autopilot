"""Local Unix-socket daemon (`iap daemon`) that keeps warm backends alive.

Keeping `iap daemon` running eliminates Python startup/import overhead AND
keeps both `axe serve` (Simulator) and persistent tuned WDA HTTP connections
(Physical Device) warm across separate CLI calls.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import select
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

DEFAULT_IDLE_TIMEOUT = 1800  # 30 minutes

_IN_DAEMON_SERVER = False
_DAEMON_SERVER_THREAD_ID: int | None = None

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


def default_socket_path() -> str:
    env_path = os.environ.get("IAP_DAEMON_SOCKET")
    if env_path:
        return env_path
    uid = os.getuid() if hasattr(os, "getuid") else 0
    candidate = str(Path(tempfile.gettempdir()) / f"ios-autopilot-daemon-{uid}.sock")
    if len(candidate.encode("utf-8")) > 96:
        return f"/tmp/iap-daemon-{uid}.sock"
    return candidate


def _pid_path(socket_path: str) -> str:
    return f"{socket_path}.pid"


def _recv_json_line(conn: socket.socket) -> dict[str, Any]:
    chunks: list[bytes] = []
    while True:
        data = conn.recv(65536)
        if not data:
            break
        nl = data.find(b"\n")
        if nl != -1:
            chunks.append(data[:nl])
            break
        chunks.append(data)
    raw = b"".join(chunks).decode("utf-8", errors="replace").strip()
    if not raw:
        return {}
    return json.loads(raw)


def send_daemon_request(
    payload: dict[str, Any],
    socket_path: str | None = None,
    timeout: float = 120.0,
) -> dict[str, Any]:
    if not hasattr(socket, "AF_UNIX"):
        raise RuntimeError("Unix domain sockets are not supported on this platform.")
    path = socket_path or default_socket_path()
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout)
        sock.connect(path)
        sock.sendall((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
        return _recv_json_line(sock)


def is_daemon_running(socket_path: str | None = None) -> bool:
    path = socket_path or default_socket_path()
    if not os.path.exists(path):
        return False
    try:
        res = send_daemon_request({"action": "ping"}, socket_path=path, timeout=1.5)
        return bool(res.get("ok"))
    except Exception:
        return False


def notify_daemon_invalidate(udid: str | None = None, socket_path: str | None = None) -> bool:
    """Invalidate cached backends in-process and notify any running daemon process."""
    from .backends.base import invalidate_backend

    invalidate_backend(udid)
    if _IN_DAEMON_SERVER and (
        _DAEMON_SERVER_THREAD_ID is None or _DAEMON_SERVER_THREAD_ID == threading.get_ident()
    ):
        return True

    path = socket_path or default_socket_path()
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


def daemon_status(socket_path: str | None = None) -> dict[str, Any]:
    path = socket_path or default_socket_path()
    if not os.path.exists(path):
        return {"ok": True, "running": False, "socket": path}
    try:
        res = send_daemon_request({"action": "ping"}, socket_path=path, timeout=2.0)
        return {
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
        }
    except Exception as exc:
        return {"ok": True, "running": False, "socket": path, "stale_error": str(exc)}


def daemon_stream_start(
    udid: str | None = None,
    mjpeg_url: str | None = None,
    max_size: int = 540,
    fps: int = 15,
    socket_path: str | None = None,
) -> dict[str, Any]:
    path = socket_path or default_socket_path()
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
) -> dict[str, Any]:
    path = socket_path or default_socket_path()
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
) -> dict[str, Any]:
    path = socket_path or default_socket_path()
    if not is_daemon_running(path):
        return {"ok": True, "daemon_running": False, "streams": {}}
    res = send_daemon_request(
        {"action": "stream_status", "udid": udid},
        socket_path=path,
        timeout=5.0,
    )
    res["daemon_running"] = True
    return res


def stop_daemon(socket_path: str | None = None) -> dict[str, Any]:
    path = socket_path or default_socket_path()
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
) -> dict[str, Any]:
    if not hasattr(socket, "AF_UNIX"):
        raise RuntimeError("`iap daemon` requires Unix domain sockets (macOS/Linux).")

    path = socket_path or default_socket_path()
    if is_daemon_running(path):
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
) -> dict[str, Any]:
    """Stop any running daemon (recycling cached `axe serve`/WDA sessions) and start a fresh one."""
    stop_daemon(socket_path=socket_path)
    res = start_daemon(socket_path=socket_path, idle_timeout=idle_timeout, foreground=False)
    res["restarted"] = True
    return res


def _execute_cli_argv(
    argv: list[str],
    env_overrides: dict[str, str | None],
    cwd: str | None,
) -> dict[str, Any]:
    import click

    from .backends import invalidate_backend
    from .cli import cli
    from .device import invalidate_device_cache

    skip_env = {"IAP_DAEMON_SOCKET", "IAP_NO_DAEMON"}
    managed_keys = set(_FORWARDED_ENV_VARS) | {
        k for k in env_overrides.keys() if (k.startswith("IAP_") and k not in skip_env) or k == "IOS_UDID"
    }
    saved_env: dict[str, str | None] = {}
    for k in managed_keys:
        saved_env[k] = os.environ.get(k)
        val = env_overrides.get(k)
        if val is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = val

    prev_cwd = os.getcwd()
    if cwd and os.path.isdir(cwd):
        try:
            os.chdir(cwd)
        except OSError:
            pass

    out_buf = io.StringIO()
    err_buf = io.StringIO()
    exit_code = 0
    run_argv = ["--no-daemon", *[a for a in argv if a != "--no-daemon"]]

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
        for k, v in saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        try:
            os.chdir(prev_cwd)
        except OSError:
            pass

    return {
        "ok": exit_code == 0,
        "exit_code": exit_code,
        "stdout": out_buf.getvalue(),
        "stderr": err_buf.getvalue(),
    }


def serve_daemon(
    socket_path: str | None = None,
    idle_timeout: int = DEFAULT_IDLE_TIMEOUT,
    stream: bool = False,
    stream_udid: str | None = None,
    stream_mjpeg_url: str | None = None,
    stream_max_size: int = 540,
    stream_fps: int = 15,
) -> None:
    if not hasattr(socket, "AF_UNIX"):
        raise RuntimeError("Unix domain sockets are not supported on this platform.")

    path = socket_path or default_socket_path()
    pid_file = _pid_path(path)
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    if os.path.exists(path):
        os.unlink(path)

    # Pre-import modules once so client invocations pay ~0ms import cost
    from . import actions, backends, cli, device, stream as stream_mod  # noqa: F401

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
    last_active = started_at
    requests_served = 0
    stop_event = threading.Event()
    exec_lock = threading.Lock()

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

    try:
        while not stop_event.is_set():
            if idle_timeout > 0 and (time.monotonic() - last_active) >= idle_timeout:
                break
            readable, _, _ = select.select([server], [], [], 0.5)
            if not readable:
                continue
            conn, _ = server.accept()
            with conn:
                conn.settimeout(30.0)
                try:
                    req = _recv_json_line(conn)
                except Exception as exc:
                    resp = {"ok": False, "exit_code": 1, "stdout": "", "stderr": f"Daemon protocol error: {exc}\n"}
                    conn.sendall((json.dumps(resp) + "\n").encode("utf-8"))
                    continue

                last_active = time.monotonic()
                action = req.get("action")

                if action == "ping":
                    resp = {
                        "ok": True,
                        "pid": os.getpid(),
                        "uptime_sec": round(time.monotonic() - started_at, 1),
                        "idle_timeout_sec": idle_timeout,
                        "requests_served": requests_served,
                        "cached_backends": backends.cached_backend_keys(),
                        "streams": stream_mgr.status(),
                        "recordings": record_mgr.status(),
                    }
                    conn.sendall((json.dumps(resp) + "\n").encode("utf-8"))
                elif action == "invalidate":
                    udid = req.get("udid")
                    backends.invalidate_backend(udid)
                    resp = {
                        "ok": True,
                        "invalidated": udid or "all",
                        "cached_backends": len(backends.cached_backend_keys()),
                    }
                    conn.sendall((json.dumps(resp) + "\n").encode("utf-8"))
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
                    conn.sendall((json.dumps(resp, ensure_ascii=False) + "\n").encode("utf-8"))
                elif action == "stream_stop":
                    req_udid = req.get("udid")
                    if req_udid:
                        resp = stream_mgr.stop_stream(str(req_udid))
                    else:
                        stream_mgr.stop_all()
                        resp = {"ok": True, "stopped": True, "udid": "all"}
                    conn.sendall((json.dumps(resp, ensure_ascii=False) + "\n").encode("utf-8"))
                elif action == "stream_status":
                    req_udid = req.get("udid")
                    if req_udid:
                        resp = stream_mgr.status(str(req_udid))
                    else:
                        resp = {"ok": True, "streams": stream_mgr.status()}
                    conn.sendall((json.dumps(resp, ensure_ascii=False) + "\n").encode("utf-8"))
                elif action == "shutdown":
                    resp = {"ok": True, "pid": os.getpid()}
                    conn.sendall((json.dumps(resp) + "\n").encode("utf-8"))
                    stop_event.set()
                elif action == "exec":
                    requests_served += 1
                    with exec_lock:
                        resp = _execute_cli_argv(
                            argv=list(req.get("argv") or []),
                            env_overrides=dict(req.get("env") or {}),
                            cwd=req.get("cwd"),
                        )
                    conn.sendall((json.dumps(resp, ensure_ascii=False) + "\n").encode("utf-8"))
                else:
                    resp = {"ok": False, "exit_code": 1, "stdout": "", "stderr": f"Unknown daemon action: {action}\n"}
                    conn.sendall((json.dumps(resp) + "\n").encode("utf-8"))
    finally:
        _IN_DAEMON_SERVER = prev_in_daemon
        _DAEMON_SERVER_THREAD_ID = prev_thread_id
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
    parser.add_argument("--socket", default=default_socket_path())
    parser.add_argument("--idle-timeout", type=int, default=DEFAULT_IDLE_TIMEOUT)
    parser.add_argument("--stream", action="store_true")
    parser.add_argument("--stream-max-size", type=int, default=540)
    parser.add_argument("--stream-fps", type=int, default=15)
    parser.add_argument("--udid", default=None)
    parser.add_argument("--mjpeg-url", default=None)
    args = parser.parse_args()
    serve_daemon(
        socket_path=args.socket,
        idle_timeout=args.idle_timeout,
        stream=args.stream,
        stream_udid=args.udid,
        stream_mjpeg_url=args.mjpeg_url,
        stream_max_size=args.stream_max_size,
        stream_fps=args.stream_fps,
    )


if __name__ == "__main__":
    _cli_entry()
