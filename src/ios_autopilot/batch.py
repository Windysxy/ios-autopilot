"""Single-process batch command runner (`iap batch`).

Accepts semicolon-separated inline strings (`-c`), multi-line script files (`-f`),
stdin (`-f -`), or JSON arrays of command strings / step objects.
"""

from __future__ import annotations

import contextlib
import io
import json
import re
import shlex
import sys
import time
from pathlib import Path
from typing import Any

import click

from .device import resolve_device, scoped_resolved_device

_IMAGE_EXTS = (".jpg", ".jpeg", ".png", ".webp")
_ATTACHED_SHOT_RE = re.compile(r"#\s*Attached Screenshot[^:]*:\s*(.+?)\s+\(\d+x\d+")
_SNAP_LINE_RE = re.compile(r"^(.+?)\s+\(\d+x\d+,")

_POSITIONAL_KEYS = {
    "open": ("target",),
    "launch": ("target",),
    "terminate": ("bundle_id",),
    "app-info": ("bundle_id",),
    "key": ("key", "key_name"),
    "swipe": ("direction",),
    "type": ("content", "text"),
    "install": ("app", "app_path"),
    "sleep": ("seconds", "duration"),
    "wait": ("target",),
    "wait-for": ("target",),
    "wait-gone": ("target",),
}

_FLAG_ALIASES = {
    "interactive_only": "--interactive-only",
    "interactive": "--interactive-only",
    "max_elements": "--max",
    "identifier": "--id",
    "wait_timeout": "--wait",
    "click_found": "--click",
    "clickable_only": "--clickable",
    "from_xy": "--from",
    "to_xy": "--to",
    "duration_ms": "--duration-ms",
    "include_offscreen": "--include-offscreen",
    "include_containers": "--include-containers",
    "top_window": "--top-window",
    "strict_top_window": "--strict-top-window",
    "force_snap": "--force-snap",
    "auto_recover": "--auto-recover",
    "max_swipes": "--max-swipes",
    "output_path": "--out",
    "out_path": "--out",
    "output": "--out",
    "out": "--out",
    "max_width": "--max-width",
    "no_verify": "--no-verify",
    "process": "--process",
    "bundle_id": "--bundle-id",
    "user_only": "--user-only",
    "cold": "--cold",
    "restart": "--restart",
    "env": "--env",
    "env_file": "--env-file",
    "arg": "--arg",
    "launch_args": "--arg",
    "args_json": "--args-json",
    "key": "--key",
    "check": "--check",
    "preset": "--preset",
    "quality": "--quality",
    "wait_stable": "--wait-stable",
    "roi": "--roi",
    "max_ms": "--max-ms",
    "mad_threshold": "--mad-threshold",
    "guard_ref": "--guard-ref",
    "roi_radius": "--roi-radius",
    "guard_threshold": "--guard-threshold",
    "on_change_out": "--on-change-out",
    "guard_app": "--guard-app",
    "guard_pkg": "--guard-pkg",
    "lock_timeout": "--lock-timeout",
    "mjpeg_port": "--mjpeg-port",
    "max_size": "--max-size",
    "fps": "--fps",
    "analyze": "--analyze",
    "no_analyze": "--no-analyze",
    "stream": "--stream",
    "stream_max_size": "--stream-max-size",
    "stream_fps": "--stream-fps",
}


def _split_inline_commands(text: str) -> list[str]:
    chunks: list[str] = []
    buf: list[str] = []
    in_quote: str | None = None
    escape = False

    for ch in text:
        if escape:
            buf.append(ch)
            escape = False
            continue
        if ch == "\\" and in_quote != "'":
            buf.append(ch)
            escape = True
            continue
        if in_quote:
            if ch == in_quote:
                in_quote = None
            buf.append(ch)
            continue
        if ch in ("'", '"'):
            in_quote = ch
            buf.append(ch)
            continue
        if ch in (";", "\n"):
            item = "".join(buf).strip()
            if item and not item.startswith("#"):
                chunks.append(item)
            buf = []
            continue
        buf.append(ch)

    tail = "".join(buf).strip()
    if tail and not tail.startswith("#"):
        chunks.append(tail)
    return chunks


def _dict_step_to_argv(step: dict[str, Any]) -> list[str]:
    cmd = str(step.get("cmd") or step.get("op") or "").strip()
    if not cmd:
        raise ValueError(f"Batch step object missing 'cmd'/'op': {step!r}")
    # Preserve raw-argv shorthand `{"cmd": "...", "args": [...]}` only when no other fields
    # are supplied AND it is not an `open`/`launch` step with launch args + target.
    is_open_cmd = cmd in ("open", "launch")
    if (
        "args" in step
        and isinstance(step["args"], list)
        and set(step.keys()) <= {"cmd", "op", "args"}
    ):
        return [cmd, *[str(a) for a in step["args"]]]

    argv = [cmd]
    consumed: set[str] = {"cmd", "op"}
    for pos_key in _POSITIONAL_KEYS.get(cmd, ()):
        if pos_key in step and step[pos_key] is not None:
            argv.append(str(step[pos_key]))
            consumed.add(pos_key)
            break

    for k, v in step.items():
        if k in consumed or v is None:
            continue
        if k == "args" and is_open_cmd:
            flag = "--arg"
        else:
            flag = _FLAG_ALIASES.get(k, f"--{k.replace('_', '-')}")
        if isinstance(v, bool):
            if v:
                argv.append(flag)
        elif k == "args_json" and isinstance(v, list):
            argv.extend([flag, json.dumps(v, ensure_ascii=False)])
        elif isinstance(v, list):
            for item in v:
                argv.extend([flag, str(item)])
        elif isinstance(v, dict):
            argv.extend([flag, json.dumps(v, ensure_ascii=False)])
        else:
            argv.extend([flag, str(v)])
    return argv


def _rewrite_batch_shorthand(tokens: list[str]) -> list[str]:
    """Expand batch-only wait shorthands (`wait-gone`, `wait-for`) into real CLI argv."""
    if not tokens:
        return tokens
    cmd = tokens[0]
    rest = tokens[1:]
    if cmd == "wait-for":
        return ["wait", *rest]
    if cmd == "wait-gone":
        if rest and not rest[0].startswith("-"):
            return ["wait", "--label", rest[0], "--gone", *rest[1:]]
        if "--gone" in rest:
            return ["wait", *rest]
        return ["wait", "--gone", *rest]
    return tokens


def _extract_screenshot_path(cmd_name: str, data: Any, stdout_text: str) -> str | None:
    """Detect a screenshot path produced by a batch step (from JSON data or human output)."""
    if cmd_name == "record":
        return None
    if isinstance(data, dict):
        sp = data.get("screenshot_path")
        if isinstance(sp, str) and sp.strip() and sp.strip().lower().endswith(_IMAGE_EXTS):
            return sp.strip()
        sc = data.get("screenshot")
        if isinstance(sc, dict) and isinstance(sc.get("path"), str) and sc["path"].strip():
            return sc["path"].strip()
        if isinstance(sc, str) and sc.strip() and sc.strip().lower().endswith(_IMAGE_EXTS):
            return sc.strip()
        p = data.get("path")
        if isinstance(p, str) and p.strip():
            if cmd_name == "snap" or p.lower().endswith(_IMAGE_EXTS):
                return p.strip()

    if stdout_text:
        m = _ATTACHED_SHOT_RE.search(stdout_text)
        if m:
            return m.group(1).strip()
        if cmd_name == "snap":
            first_line = stdout_text.splitlines()[0].strip()
            m_snap = _SNAP_LINE_RE.match(first_line)
            if m_snap:
                return m_snap.group(1).strip()
            if first_line.lower().endswith(_IMAGE_EXTS):
                return first_line
    return None


def _strip_leading_iap(tokens: list[str]) -> list[str]:
    if tokens and tokens[0] in ("iap", "ios-autopilot"):
        return tokens[1:]
    return tokens


def parse_batch_steps(
    commands_text: str | None = None,
    file_path: str | None = None,
    stdin_stream: Any = None,
) -> list[list[str]]:
    raw = ""
    is_inline = False
    if commands_text is not None:
        raw = commands_text
        is_inline = True
    elif file_path is not None:
        if file_path == "-":
            stream = stdin_stream if stdin_stream is not None else sys.stdin
            raw = stream.read()
        else:
            raw = Path(file_path).read_text(encoding="utf-8")
    else:
        raise ValueError("Provide batch steps via -c/--commands or -f/--file (use '-' for stdin).")

    stripped = raw.strip()
    if not stripped:
        return []

    if stripped.startswith("["):
        data = json.loads(stripped)
        if not isinstance(data, list):
            raise ValueError("JSON batch input must be an array of command strings or step objects.")
        steps: list[list[str]] = []
        for item in data:
            if isinstance(item, str):
                tokens = _strip_leading_iap(shlex.split(item))
                if tokens:
                    steps.append(tokens)
            elif isinstance(item, dict):
                steps.append(_dict_step_to_argv(item))
            else:
                raise ValueError(f"Unsupported batch item type: {type(item).__name__}")
        return steps

    lines = (
        _split_inline_commands(raw)
        if is_inline
        else [ln.strip() for ln in raw.splitlines() if ln.strip() and not ln.strip().startswith("#")]
    )
    steps = []
    for line in lines:
        tokens = _strip_leading_iap(shlex.split(line))
        if tokens:
            steps.append(tokens)
    return steps


def run_batch(
    cli_group: click.Group,
    steps: list[list[str]],
    udid: str | None = None,
    backend: str = "auto",
    wda_url: str | None = None,
    bridge_port: int | None = None,
    timeout_scale: float = 1.0,
    continue_on_error: bool = False,
    step_json: bool = False,
) -> dict[str, Any]:
    t_total = time.perf_counter()
    if not steps:
        return {
            "ok": True,
            "udid": udid,
            "steps_total": 0,
            "steps_passed": 0,
            "elapsed_ms": 0.0,
            "screenshots": [],
            "results": [],
        }

    resolved_dev = None
    resolved_udid = udid
    needs_device = [s for s in steps if s and s[0] not in ("sleep", "devices", "doctor", "bridge")]
    if needs_device:
        resolved_dev = resolve_device(udid)
        resolved_udid = resolved_dev.udid

    results: list[dict[str, Any]] = []
    screenshots: list[str] = []
    passed = 0
    overall_ok = True

    with scoped_resolved_device(resolved_dev):
        for idx, tokens in enumerate(steps, start=1):
            cmd_name = tokens[0]
            t_step = time.perf_counter()

            if cmd_name == "sleep":
                try:
                    sec = float(tokens[1]) if len(tokens) > 1 else 0.2
                    time.sleep(max(0.0, sec))
                    dt = round((time.perf_counter() - t_step) * 1000, 1)
                    results.append({"step": idx, "cmd": tokens, "ok": True, "output": f"Slept {sec}s", "elapsed_ms": dt})
                    passed += 1
                except Exception as exc:
                    dt = round((time.perf_counter() - t_step) * 1000, 1)
                    results.append({"step": idx, "cmd": tokens, "ok": False, "error": str(exc), "elapsed_ms": dt})
                    overall_ok = False
                    if not continue_on_error:
                        break
                continue

            if cmd_name in ("batch", "daemon"):
                dt = round((time.perf_counter() - t_step) * 1000, 1)
                results.append(
                    {
                        "step": idx,
                        "cmd": tokens,
                        "ok": False,
                        "error": f"Nested '{cmd_name}' command is not allowed inside batch.",
                        "elapsed_ms": dt,
                    }
                )
                overall_ok = False
                if not continue_on_error:
                    break
                continue

            exec_tokens = _rewrite_batch_shorthand(tokens)
            full_argv: list[str] = ["--no-daemon"]
            if resolved_udid:
                full_argv.extend(["-u", resolved_udid])
            if backend and backend != "auto":
                full_argv.extend(["--backend", backend])
            if wda_url:
                full_argv.extend(["--wda-url", wda_url])
            if bridge_port is not None:
                full_argv.extend(["--bridge-port", str(bridge_port)])
            if timeout_scale != 1.0:
                full_argv.extend(["--timeout-scale", str(timeout_scale)])
            if step_json:
                full_argv.append("--json")
            full_argv.extend(exec_tokens)

            out_buf = io.StringIO()
            err_buf = io.StringIO()
            step_ok = True
            error_msg: str | None = None

            def _extract_failure_msg(code: int) -> str:
                err_text = err_buf.getvalue().strip()
                if err_text:
                    return err_text
                out_text = out_buf.getvalue().strip()
                if out_text.startswith("{"):
                    try:
                        parsed = json.loads(out_text)
                        if isinstance(parsed, dict) and parsed.get("error"):
                            return str(parsed["error"])
                    except json.JSONDecodeError:
                        pass
                return f"Exited with code {code}"

            try:
                with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
                    ret = cli_group.main(args=full_argv, prog_name="iap", standalone_mode=False)
                if isinstance(ret, int) and not isinstance(ret, bool) and ret != 0:
                    step_ok = False
                    error_msg = _extract_failure_msg(ret)
            except click.exceptions.Exit as exc:
                if exc.exit_code != 0:
                    step_ok = False
                    error_msg = _extract_failure_msg(exc.exit_code)
            except click.ClickException as exc:
                step_ok = False
                error_msg = exc.format_message()
            except SystemExit as exc:
                code = exc.code if isinstance(exc.code, int) else 1
                if code != 0:
                    step_ok = False
                    error_msg = _extract_failure_msg(code)
            except Exception as exc:
                step_ok = False
                error_msg = str(exc)

            dt = round((time.perf_counter() - t_step) * 1000, 1)
            stdout_text = out_buf.getvalue().strip()
            entry: dict[str, Any] = {
                "step": idx,
                "cmd": tokens,
                "ok": step_ok,
                "elapsed_ms": dt,
            }
            if stdout_text:
                if step_json:
                    try:
                        entry["data"] = json.loads(stdout_text)
                    except json.JSONDecodeError:
                        entry["output"] = stdout_text
                else:
                    entry["output"] = stdout_text
            if step_ok:
                shot_path = _extract_screenshot_path(exec_tokens[0], entry.get("data"), stdout_text)
                if shot_path:
                    entry["screenshot"] = shot_path
                    screenshots.append(shot_path)
            if error_msg:
                entry["error"] = error_msg
            elif err_buf.getvalue().strip():
                entry["stderr"] = err_buf.getvalue().strip()

            results.append(entry)
            if step_ok:
                passed += 1
            else:
                overall_ok = False
                if not continue_on_error:
                    break

    return {
        "ok": overall_ok,
        "udid": resolved_udid,
        "steps_total": len(steps),
        "steps_passed": passed,
        "elapsed_ms": round((time.perf_counter() - t_total) * 1000, 1),
        "screenshots": screenshots,
        "results": results,
    }
