"""Ultra-lightweight stdlib-only CLI entrypoint.

When a local `iap daemon` Unix socket is running, forwards commands over the
socket in ~20ms without importing Click or Pillow, and reuses warm `axe serve`
processes and persistent WDA HTTP connections inside the daemon.
"""

from __future__ import annotations

import json
import os
import socket
import sys
import tempfile


def _socket_path() -> str:
    env_path = os.environ.get("IAP_DAEMON_SOCKET")
    if env_path:
        return env_path
    uid = os.getuid() if hasattr(os, "getuid") else 0
    candidate = os.path.join(tempfile.gettempdir(), f"ios-autopilot-daemon-{uid}.sock")
    if len(candidate.encode("utf-8")) > 96:
        return f"/tmp/iap-daemon-{uid}.sock"
    return candidate


def _first_command(argv: list[str]) -> str:
    skip_next = False
    value_flags = {
        "-u",
        "--udid",
        "--backend",
        "--wda-url",
        "--bridge-port",
        "--timeout-scale",
    }
    for tok in argv:
        if skip_next:
            skip_next = False
            continue
        if tok in value_flags:
            skip_next = True
            continue
        if tok.startswith("-"):
            continue
        return tok
    return ""


def _should_use_daemon(argv: list[str]) -> bool:
    if not hasattr(socket, "AF_UNIX"):
        return False
    if not argv:
        return False
    if "--no-daemon" in argv or os.environ.get("IAP_NO_DAEMON") == "1":
        return False
    if any(flag in argv for flag in ("-h", "--help", "-v", "--version")):
        return False
    cmd = _first_command(argv)
    if not cmd or cmd == "daemon":
        return False
    if cmd == "batch":
        has_inline_or_file = any(
            a in ("-c", "--commands", "-f", "--file")
            or a.startswith("--commands=")
            or a.startswith("--file=")
            for a in argv
        )
        reads_stdin = "-" in argv or (not has_inline_or_file and not sys.stdin.isatty())
        if reads_stdin:
            return False
    return os.path.exists(_socket_path())


def _collect_forwarded_env() -> dict[str, str]:
    """Forward all `IAP_*` runtime tuning vars and `IOS_UDID` to the daemon."""
    skip = {"IAP_DAEMON_SOCKET", "IAP_NO_DAEMON"}
    return {
        k: v
        for k, v in os.environ.items()
        if (k.startswith("IAP_") and k not in skip) or k == "IOS_UDID"
    }


def _try_daemon_exec(argv: list[str]) -> int | None:
    path = _socket_path()
    payload = {
        "action": "exec",
        "argv": argv,
        "env": _collect_forwarded_env(),
        "cwd": os.getcwd(),
    }
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(120.0)
            sock.connect(path)
            sock.sendall((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
            chunks: list[bytes] = []
            while True:
                data = sock.recv(65536)
                if not data:
                    break
                nl = data.find(b"\n")
                if nl != -1:
                    chunks.append(data[:nl])
                    break
                chunks.append(data)
        raw = b"".join(chunks).decode("utf-8", errors="replace").strip()
        if not raw:
            return None
        resp = json.loads(raw)
        if resp.get("stdout"):
            sys.stdout.write(resp["stdout"])
        if resp.get("stderr"):
            sys.stderr.write(resp["stderr"])
        return int(resp.get("exit_code", 0))
    except (ConnectionRefusedError, FileNotFoundError, OSError):
        return None


def main() -> None:
    argv = sys.argv[1:]
    if _should_use_daemon(argv):
        code = _try_daemon_exec(argv)
        if code is not None:
            sys.exit(code)

    from .cli import main as cli_main

    cli_main()


if __name__ == "__main__":
    main()
