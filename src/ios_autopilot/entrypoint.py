"""Ultra-lightweight stdlib-only CLI entrypoint.

When a local `iap daemon` Unix socket is running, forwards commands over the
socket in ~20ms without importing Click or Pillow, and reuses warm `axe serve`
processes and persistent WDA HTTP connections inside the daemon.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import socket
import sys
import tempfile

SESSION_NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,32}$")

_GLOBAL_VALUE_FLAGS = frozenset(
    {
        "-u",
        "--udid",
        "--backend",
        "--wda-url",
        "--bridge-port",
        "--timeout-scale",
        "-S",
        "--session",
    }
)

_READONLY_CMDS = frozenset(
    {
        "tree",
        "observe",
        "snap",
        "doctor",
        "devices",
        "apps",
        "app-info",
        "crash",
        "syslog",
        "wait",
        "verify",
        "state",
        "status",
    }
)

_READONLY_SUBCMDS = frozenset(
    {
        ("wda", "status"),
        ("record", "status"),
        ("record", "analyze"),
        ("bridge", "ping"),
        ("bridge", "state"),
    }
)

_EXCLUDED_DAEMON_ENV = frozenset({"IAP_DAEMON_SOCKET", "IAP_NO_DAEMON"})
_POLICY_ENV_KEYS = frozenset({"IAP_ALLOW_APPS", "IAP_READONLY_APPS", "IAP_BLOCK_LABELS"})

_UNCERTAIN_ACTION_HINT = (
    "Daemon disconnected after dispatching mutating command. "
    "Run 'iap observe' or 'iap tree' to reconcile UI state before retrying."
)


def is_policy_env_key(key: str) -> bool:
    """Return True if `key` is a daemon-host policy env var that must never be overridden by clients."""
    return bool(key) and (key.startswith("IAP_POLICY") or key in _POLICY_ENV_KEYS)


def is_valid_session_name(name: str) -> bool:
    return bool(SESSION_NAME_RE.match(name))


def extract_session_from_argv(argv: list[str]) -> tuple[str | None, bool]:
    """Extract global `-S` / `--session` before the subcommand, falling back to `IAP_SESSION`.

    Returns `(session_or_none, is_valid)`. When `is_valid` is False, the entrypoint
    bypasses the daemon and falls through to `cli_main()` so Click prints a clean error.
    """
    found_in_argv = False
    raw_session = ""
    skip_next = False
    i = 0
    n = len(argv)
    while i < n:
        tok = argv[i]
        if skip_next:
            skip_next = False
            i += 1
            continue
        if tok in ("-S", "--session"):
            found_in_argv = True
            raw_session = argv[i + 1] if i + 1 < n else ""
            i += 2
            continue
        if tok.startswith("--session="):
            found_in_argv = True
            raw_session = tok.split("=", 1)[1]
            i += 1
            continue
        if tok.startswith("-S") and len(tok) > 2:
            found_in_argv = True
            raw_session = tok[2:]
            i += 1
            continue
        if tok in _GLOBAL_VALUE_FLAGS:
            skip_next = True
            i += 1
            continue
        if tok.startswith("-"):
            i += 1
            continue
        break

    if found_in_argv:
        if not raw_session or not SESSION_NAME_RE.match(raw_session):
            return None, False
        return raw_session, True

    env_val = os.environ.get("IAP_SESSION")
    if not env_val:
        return None, True
    if not SESSION_NAME_RE.match(env_val):
        return None, False
    return env_val, True


def _socket_path(session: str | None = None) -> str:
    env_path = os.environ.get("IAP_DAEMON_SOCKET")
    if env_path:
        return env_path
    uid = os.getuid() if hasattr(os, "getuid") else 0
    if not session:
        candidate = os.path.join(tempfile.gettempdir(), f"ios-autopilot-daemon-{uid}.sock")
        if len(candidate.encode("utf-8")) > 96:
            return f"/tmp/iap-daemon-{uid}.sock"
        return candidate

    candidate = os.path.join(tempfile.gettempdir(), f"ios-autopilot-daemon-{uid}-{session}.sock")
    if len(candidate.encode("utf-8")) > 96:
        short_sess = (
            f"{session[:14]}-{hashlib.sha1(session.encode('utf-8')).hexdigest()[:6]}"
            if len(session) > 20
            else session
        )
        return f"/tmp/iap-daemon-{uid}-{short_sess}.sock"
    return candidate


def _split_command_and_args(argv: list[str]) -> tuple[str, list[str]]:
    skip_next = False
    for idx, tok in enumerate(argv):
        if skip_next:
            skip_next = False
            continue
        if tok in _GLOBAL_VALUE_FLAGS:
            skip_next = True
            continue
        if tok.startswith("-"):
            continue
        return tok, argv[idx + 1 :]
    return "", []


def _first_command(argv: list[str]) -> str:
    return _split_command_and_args(argv)[0]


def _is_readonly_argv(argv: list[str]) -> bool:
    cmd, rest = _split_command_and_args(argv)
    if cmd in _READONLY_CMDS:
        return True
    for tok in rest:
        if tok.startswith("-"):
            continue
        return (cmd, tok) in _READONLY_SUBCMDS
    return False


def _should_use_daemon(argv: list[str]) -> bool:
    if not hasattr(socket, "AF_UNIX"):
        return False
    if not argv:
        return False
    if "--no-daemon" in argv or os.environ.get("IAP_NO_DAEMON") == "1":
        return False
    if any(flag in argv for flag in ("-h", "--help", "-v", "--version", "--agent-help")):
        return False
    session, valid = extract_session_from_argv(argv)
    if not valid:
        return False
    cmd, batch_args = _split_command_and_args(argv)
    if not cmd or cmd == "daemon":
        return False
    if cmd == "batch":
        has_inline_or_file = any(
            a in ("-c", "--commands", "-f", "--file")
            or a.startswith("--commands=")
            or a.startswith("--file=")
            for a in batch_args
        )
        reads_stdin = (
            "-" in batch_args
            or any(a in ("-f-", "--file=-") for a in batch_args)
            or (not has_inline_or_file and not sys.stdin.isatty())
        )
        if reads_stdin:
            return False
    return os.path.exists(_socket_path(session))


def _collect_forwarded_env(session: str | None = None) -> dict[str, str]:
    """Forward safe `IAP_*` runtime tuning vars and `IOS_UDID` to the daemon.

    Policy env vars (`IAP_ALLOW_APPS`, `IAP_READONLY_APPS`, `IAP_BLOCK_LABELS`,
    and any `IAP_POLICY*`) are strictly excluded so clients cannot weaken daemon policy.
    """
    env = {
        k: v
        for k, v in os.environ.items()
        if (
            k.startswith("IAP_")
            and k not in _EXCLUDED_DAEMON_ENV
            and not is_policy_env_key(k)
        )
        or k == "IOS_UDID"
    }
    if session is not None:
        if session:
            env["IAP_SESSION"] = session
        else:
            env.pop("IAP_SESSION", None)
    return env


def _emit_uncertain_outcome(argv: list[str], reason: str = "") -> int:
    if "--json" in argv:
        payload: dict[str, object] = {
            "ok": False,
            "blocked": True,
            "error_code": "uncertain_action_outcome",
            "hint": _UNCERTAIN_ACTION_HINT,
        }
        if reason:
            payload["reason"] = reason
        sys.stdout.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
        sys.stdout.flush()
    else:
        suffix = f" ({reason})" if reason else ""
        sys.stderr.write(f"Error [uncertain_action_outcome]{suffix}: {_UNCERTAIN_ACTION_HINT}\n")
        sys.stderr.flush()
    return 2


def _try_daemon_exec(argv: list[str], session: str | None = None) -> int | None:
    if session is None:
        session, valid = extract_session_from_argv(argv)
        if not valid:
            return None
    elif session == "":
        session = None
    elif not SESSION_NAME_RE.match(session):
        return None

    path = _socket_path(session)
    payload = {
        "action": "exec",
        "protocol": 2,
        "session": session,
        "argv": argv,
        "env": _collect_forwarded_env(session=session),
        "cwd": os.getcwd(),
    }
    dispatched = False
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(120.0)
            sock.connect(path)
            sock.sendall((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
            buf = bytearray()
            final_resp: dict[str, object] | None = None
            while True:
                while True:
                    nl = buf.find(b"\n")
                    if nl == -1:
                        break
                    line_bytes = bytes(buf[:nl])
                    del buf[: nl + 1]
                    raw_line = line_bytes.decode("utf-8", errors="replace").strip()
                    if not raw_line:
                        continue
                    msg = json.loads(raw_line)
                    if not isinstance(msg, dict):
                        continue
                    if msg.get("phase") == "dispatched":
                        dispatched = True
                        continue
                    final_resp = msg
                    break

                if final_resp is not None:
                    break

                data = sock.recv(65536)
                if not data:
                    if buf:
                        raw_tail = bytes(buf).decode("utf-8", errors="replace").strip()
                        if raw_tail:
                            msg = json.loads(raw_tail)
                            if isinstance(msg, dict):
                                if msg.get("phase") == "dispatched":
                                    dispatched = True
                                else:
                                    final_resp = msg
                    break
                buf.extend(data)

        if final_resp is None:
            if dispatched and not _is_readonly_argv(argv):
                return _emit_uncertain_outcome(argv, "socket EOF before completion")
            return None

        if final_resp.get("stdout"):
            sys.stdout.write(str(final_resp["stdout"]))
        if final_resp.get("stderr"):
            sys.stderr.write(str(final_resp["stderr"]))
        return int(final_resp.get("exit_code", 0))
    except (
        ConnectionRefusedError,
        FileNotFoundError,
        socket.timeout,
        TimeoutError,
        OSError,
        json.JSONDecodeError,
    ) as exc:
        if dispatched and not _is_readonly_argv(argv):
            return _emit_uncertain_outcome(argv, f"{type(exc).__name__}: {exc}")
        return None


def main() -> None:
    argv = sys.argv[1:]
    if _should_use_daemon(argv):
        session, valid = extract_session_from_argv(argv)
        if valid:
            code = _try_daemon_exec(argv, session=session)
            if code is not None:
                sys.exit(code)

    from .cli import main as cli_main

    cli_main()


if __name__ == "__main__":
    main()
