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

from .daemon import scoped_batch_exec
from .device import resolve_device, scoped_resolved_device

_IMAGE_EXTS = (".jpg", ".jpeg", ".png", ".webp")
_ATTACHED_SHOT_RE = re.compile(r"#\s*Attached Screenshot[^:]*:\s*(.+?)\s+\(\d+x\d+")
_SNAP_LINE_RE = re.compile(r"^(.+?)\s+\(\d+x\d+,")

_HARD_ABORT_ERROR_CODES = frozenset(
    {
        "guard_fg_app_changed",
        "guard_roi_changed",
        "stale_state_ref",
        "blocked_by_new_window",
        "blocked_by_app_policy",
        "blocked_by_label_policy",
        "uncertain_action_outcome",
        "device_busy",
        "wda_wedged",
        "coordinate_out_of_bounds",
    }
)
_TEXT_ERROR_CODE_RE = re.compile(r"^(?:Blocked|Error)\s+\[([a-z0-9_]+)\]:", re.MULTILINE)
_SELECTOR_FLAGS = frozenset({"--id", "--label", "--text", "--index", "--xy"})
_COORD_KEYS = frozenset({"xy", "from_xy", "to_xy", "from", "to"})
_REPEATABLE_FLAGS = frozenset({"--arg", "--env"})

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
    "annotate": "--annotate",
    "no_annotate": "--no-annotate",
    "stream": "--stream",
    "stream_max_size": "--stream-max-size",
    "stream_fps": "--stream-fps",
    "state": "--state",
    "state_id": "--state",
    "space": "--space",
    "since_state": "--since-state",
    "verify_app": "--verify-app",
    "verify_label": "--verify-label",
    "verify_id": "--verify-id",
}

_FALSE_FLAG_ALIASES = {
    "analyze": "--no-analyze",
    "annotate": "--no-annotate",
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


class BatchStep(list):
    """A `list[str]` argv that optionally carries deterministic fallback argvs.

    Subclasses `list` so existing callers inspecting `step[0]`, `isinstance(step, list)`,
    `step == [...]`, or serializing with `json.dumps` remain 100% backward compatible.
    """

    def __init__(self, tokens: list[str], fallbacks: list[list[str]] | None = None) -> None:
        super().__init__(tokens)
        self.fallbacks: list[list[str]] = [list(fb) for fb in (fallbacks or [])]

    @property
    def tokens(self) -> list[str]:
        return list(self)


def _dict_step_to_argv(step: dict[str, Any]) -> list[str]:
    cmd = str(step.get("cmd") or step.get("op") or "").strip()
    if not cmd:
        raise ValueError(f"Batch step object missing 'cmd'/'op': {step!r}")
    # Preserve raw-argv shorthand `{"cmd": "...", "args": [...]}` only when no other fields
    # (other than optional `fallbacks`) are supplied AND it is not an `open`/`launch` step
    # with launch args + target.
    is_open_cmd = cmd in ("open", "launch")
    if (
        "args" in step
        and isinstance(step["args"], list)
        and (set(step.keys()) - {"fallbacks"}) <= {"cmd", "op", "args"}
    ):
        return [cmd, *[str(a) for a in step["args"]]]

    argv = [cmd]
    consumed: set[str] = {"cmd", "op", "fallbacks"}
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
            elif k in _FALSE_FLAG_ALIASES:
                argv.append(_FALSE_FLAG_ALIASES[k])
        elif isinstance(v, (list, tuple)) and k in _COORD_KEYS and len(v) == 2:
            argv.extend([flag, f"{v[0]},{v[1]}"])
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


def _strip_flags(
    tokens: list[str],
    value_flags: set[str],
    bool_flags: set[str] | None = None,
) -> list[str]:
    """Remove specified option flags (and their values for value_flags) from argv tokens."""
    bflags = bool_flags or set()
    out: list[str] = []
    i = 0
    n = len(tokens)
    while i < n:
        tok = tokens[i]
        if "=" in tok and tok.startswith("-"):
            name = tok.split("=", 1)[0]
            if name in value_flags or name in bflags:
                i += 1
                continue
        if tok in value_flags:
            i += 2
            continue
        if tok in bflags:
            i += 1
            continue
        out.append(tok)
        i += 1
    return out


def _collect_flag_kinds_from_tokens(tokens: list[str]) -> tuple[set[str], set[str]]:
    """Infer value-taking and boolean flags present in raw fallback flag tokens."""
    val_flags: set[str] = set()
    bool_flags: set[str] = set()
    i = 0
    n = len(tokens)
    while i < n:
        tok = tokens[i]
        if tok.startswith("-"):
            if "=" in tok:
                name = tok.split("=", 1)[0]
                if name not in _REPEATABLE_FLAGS:
                    val_flags.add(name)
                i += 1
                continue
            if i + 1 < n and not tokens[i + 1].startswith("-"):
                if tok not in _REPEATABLE_FLAGS:
                    val_flags.add(tok)
                i += 2
                continue
            bool_flags.add(tok)
        i += 1
    return val_flags, bool_flags


def _build_fallback_tokens(primary: list[str], base_cmd: str, fb: Any) -> list[str] | None:
    """Build executable argv tokens for a single fallback item.

    For selector dicts (without explicit `cmd`/`op`) or flag-only strings/lists,
    strips the primary step's selector flags (`--id`, `--label`, `--text`, `--index`, `--xy`)
    and any overridden option flags while preserving all guard/state/space/wait flags.
    """
    primary_rest = primary[1:] if len(primary) > 1 else []

    if isinstance(fb, dict):
        if "cmd" in fb or "op" in fb:
            return _dict_step_to_argv(fb)
        if not base_cmd:
            raise ValueError(f"Fallback selector dict requires primary command: {fb!r}")
        fb_full = _dict_step_to_argv({"cmd": base_cmd, **fb})
        fb_args = fb_full[1:]

        val_flags: set[str] = set(_SELECTOR_FLAGS)
        bool_flags: set[str] = set()
        pos_keys = set(_POSITIONAL_KEYS.get(base_cmd, ()))
        for k, v in fb.items():
            if k in ("cmd", "op", "fallbacks") or v is None or k in pos_keys:
                continue
            flag = _FLAG_ALIASES.get(k, f"--{k.replace('_', '-')}")
            if isinstance(v, bool):
                bool_flags.add(flag)
                if k in _FALSE_FLAG_ALIASES:
                    bool_flags.add(_FALSE_FLAG_ALIASES[k])
            elif flag not in _REPEATABLE_FLAGS:
                val_flags.add(flag)

        rest = list(primary_rest)
        if (
            base_cmd in ("wait", "wait-for", "wait-gone")
            and rest
            and not rest[0].startswith("-")
            and any(k in fb for k in ("label", "text", "id", "identifier"))
        ):
            rest = rest[1:]
        preserved = _strip_flags(rest, value_flags=val_flags, bool_flags=bool_flags)
        return [base_cmd, *preserved, *fb_args]

    if isinstance(fb, str):
        tokens = _strip_leading_iap(shlex.split(fb))
        if not tokens:
            return None
        if tokens[0].startswith("-") and base_cmd:
            val_flags, bool_flags = _collect_flag_kinds_from_tokens(tokens)
            val_flags |= _SELECTOR_FLAGS
            preserved = _strip_flags(primary_rest, value_flags=val_flags, bool_flags=bool_flags)
            return [base_cmd, *preserved, *tokens]
        return tokens

    if isinstance(fb, list):
        tokens = _strip_leading_iap([str(t) for t in fb])
        if not tokens:
            return None
        if tokens[0].startswith("-") and base_cmd:
            val_flags, bool_flags = _collect_flag_kinds_from_tokens(tokens)
            val_flags |= _SELECTOR_FLAGS
            preserved = _strip_flags(primary_rest, value_flags=val_flags, bool_flags=bool_flags)
            return [base_cmd, *preserved, *tokens]
        return tokens

    raise ValueError(f"Unsupported fallback item type: {type(fb).__name__}")


def _dict_step_to_batch_step(step: dict[str, Any]) -> list[str]:
    primary = _dict_step_to_argv(step)
    raw_fallbacks = step.get("fallbacks")
    if not raw_fallbacks:
        return primary
    if not isinstance(raw_fallbacks, list):
        raise ValueError(f"Batch step 'fallbacks' must be a list, got {type(raw_fallbacks).__name__}")

    base_cmd = str(step.get("cmd") or step.get("op") or "").strip()
    parsed_fallbacks: list[list[str]] = []
    for fb in raw_fallbacks:
        fb_tokens = _build_fallback_tokens(primary, base_cmd, fb)
        if fb_tokens:
            parsed_fallbacks.append(fb_tokens)

    if not parsed_fallbacks:
        return primary
    return BatchStep(primary, fallbacks=parsed_fallbacks)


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
                steps.append(_dict_step_to_batch_step(item))
            elif isinstance(item, list):
                tokens = _strip_leading_iap([str(t) for t in item])
                if tokens:
                    steps.append(tokens)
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


def parse_batch_plan(
    commands_text: str | None = None,
    file_path: str | None = None,
    stdin_stream: Any = None,
) -> list[BatchStep]:
    """Parse batch input into uniform `BatchStep` objects carrying `.tokens` and `.fallbacks`."""
    raw_steps = parse_batch_steps(commands_text=commands_text, file_path=file_path, stdin_stream=stdin_stream)
    return [
        step if isinstance(step, BatchStep) else BatchStep(step, fallbacks=[])
        for step in raw_steps
    ]


def run_batch(
    cli_group: click.Group,
    steps: list[Any],
    udid: str | None = None,
    backend: str = "auto",
    wda_url: str | None = None,
    bridge_port: int | None = None,
    timeout_scale: float = 1.0,
    continue_on_error: bool = False,
    step_json: bool = False,
    session: str | None = None,
    verify_app: str | None = None,
    verify_label: str | None = None,
    verify_id: str | None = None,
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

    normalized_steps: list[tuple[list[str], list[list[str]]]] = []
    for raw_step in steps:
        if isinstance(raw_step, dict):
            parsed = _dict_step_to_batch_step(raw_step)
            fallbacks = list(parsed.fallbacks) if isinstance(parsed, BatchStep) else []
            normalized_steps.append((list(parsed), fallbacks))
        elif isinstance(raw_step, BatchStep):
            normalized_steps.append((list(raw_step), list(raw_step.fallbacks)))
        elif isinstance(raw_step, str):
            tokens = _strip_leading_iap(shlex.split(raw_step))
            if tokens:
                normalized_steps.append((tokens, []))
        else:
            normalized_steps.append((list(raw_step), []))

    if not normalized_steps:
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
    needs_device = [
        cmd
        for toks, fbs in normalized_steps
        for cmd in ([toks] + fbs)
        if cmd and cmd[0] not in ("sleep", "devices", "doctor", "bridge")
    ]
    if needs_device or verify_app:
        resolved_dev = resolve_device(udid)
        resolved_udid = resolved_dev.udid

    verify_baseline: dict[str, Any] | None = None
    if verify_app and resolved_dev is not None:
        from .actions import capture_verify_baseline

        verify_baseline = capture_verify_baseline(resolved_dev, verify_app)

    results: list[dict[str, Any]] = []
    screenshots: list[str] = []
    passed = 0
    overall_ok = True
    aborted_speculative_tail = False
    aborted_at_step: int | None = None
    skipped_tail_count = 0
    abort_error_code: str | None = None

    def _exec_single_argv(idx: int, argv_tokens: list[str]) -> dict[str, Any]:
        cmd_name = argv_tokens[0]
        t_attempt = time.perf_counter()

        if cmd_name == "sleep":
            try:
                sec = float(argv_tokens[1]) if len(argv_tokens) > 1 else 0.2
                time.sleep(max(0.0, sec))
                dt = round((time.perf_counter() - t_attempt) * 1000, 1)
                return {
                    "step": idx,
                    "cmd": argv_tokens,
                    "ok": True,
                    "output": f"Slept {sec}s",
                    "elapsed_ms": dt,
                }
            except Exception as exc:
                dt = round((time.perf_counter() - t_attempt) * 1000, 1)
                return {
                    "step": idx,
                    "cmd": argv_tokens,
                    "ok": False,
                    "error": str(exc),
                    "elapsed_ms": dt,
                }

        if cmd_name in ("batch", "daemon"):
            dt = round((time.perf_counter() - t_attempt) * 1000, 1)
            return {
                "step": idx,
                "cmd": argv_tokens,
                "ok": False,
                "error": f"Nested '{cmd_name}' command is not allowed inside batch.",
                "elapsed_ms": dt,
            }

        exec_tokens = _rewrite_batch_shorthand(argv_tokens)
        full_argv: list[str] = ["--no-daemon"]
        if resolved_udid:
            full_argv.extend(["-u", resolved_udid])
        if session:
            full_argv.extend(["-S", session])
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

        from . import cli as cli_mod

        clear_outcome_fn = getattr(cli_mod, "clear_last_cmd_outcome", None)
        pop_outcome_fn = getattr(cli_mod, "pop_last_cmd_outcome", None) or getattr(
            cli_mod, "consume_last_cmd_outcome", None
        )
        if callable(clear_outcome_fn):
            clear_outcome_fn()
        elif callable(pop_outcome_fn):
            pop_outcome_fn()

        out_buf = io.StringIO()
        err_buf = io.StringIO()
        step_ok = True
        error_msg: str | None = None
        exc_code: str | None = None
        outcome: Any = None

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
            raw_exc_code = getattr(exc, "error_code", None) or getattr(exc, "code", None)
            if raw_exc_code:
                exc_code = str(raw_exc_code)
        finally:
            if callable(pop_outcome_fn):
                outcome = pop_outcome_fn()

        dt = round((time.perf_counter() - t_attempt) * 1000, 1)
        stdout_text = out_buf.getvalue().strip()
        stderr_text = err_buf.getvalue().strip()
        attempt_entry: dict[str, Any] = {
            "step": idx,
            "cmd": argv_tokens,
            "ok": step_ok,
            "elapsed_ms": dt,
        }
        parsed_stdout_json: dict[str, Any] | None = None
        if stdout_text:
            if step_json:
                try:
                    loaded = json.loads(stdout_text)
                    attempt_entry["data"] = loaded
                    if isinstance(loaded, dict):
                        parsed_stdout_json = loaded
                except json.JSONDecodeError:
                    attempt_entry["output"] = stdout_text
            else:
                attempt_entry["output"] = stdout_text
                if stdout_text.startswith("{"):
                    try:
                        loaded = json.loads(stdout_text)
                        if isinstance(loaded, dict):
                            parsed_stdout_json = loaded
                    except json.JSONDecodeError:
                        pass

        if step_ok and isinstance(parsed_stdout_json, dict) and parsed_stdout_json.get("ok") is False:
            step_ok = False
            attempt_entry["ok"] = False
            if not error_msg:
                error_msg = str(
                    parsed_stdout_json.get("error")
                    or parsed_stdout_json.get("message")
                    or "Step returned ok=False"
                )

        # Dual-mode structured error_code extraction (R4-2):
        # (1) thread-local CLI outcome slot (`pop_last_cmd_outcome`),
        # (2) parsed JSON `data`/`stdout` dict,
        # (3) real text-mode regex on stderr and stdout (`Blocked [code]:` / `Error [code]:`).
        extracted_code: str | None = None
        extracted_blocked = False

        if isinstance(outcome, dict):
            if outcome.get("error_code"):
                extracted_code = str(outcome["error_code"])
            if outcome.get("blocked"):
                extracted_blocked = True

        if isinstance(parsed_stdout_json, dict):
            if not extracted_code and parsed_stdout_json.get("error_code"):
                extracted_code = str(parsed_stdout_json["error_code"])
            if parsed_stdout_json.get("blocked"):
                extracted_blocked = True

        if not extracted_code:
            for text_blob in (stderr_text, stdout_text, error_msg or ""):
                if not text_blob:
                    continue
                m_code = _TEXT_ERROR_CODE_RE.search(text_blob)
                if m_code:
                    extracted_code = m_code.group(1)
                    if m_code.group(0).startswith("Blocked") or extracted_code in _HARD_ABORT_ERROR_CODES:
                        extracted_blocked = True
                    break

        if not extracted_code and exc_code:
            extracted_code = exc_code

        if step_ok:
            shot_path = _extract_screenshot_path(exec_tokens[0], attempt_entry.get("data"), stdout_text)
            if shot_path:
                attempt_entry["screenshot"] = shot_path
        else:
            if extracted_code:
                attempt_entry["error_code"] = extracted_code
            if extracted_blocked:
                attempt_entry["blocked"] = True
            if error_msg is None or error_msg.startswith("Exited with code"):
                if isinstance(parsed_stdout_json, dict) and (
                    parsed_stdout_json.get("error") or parsed_stdout_json.get("message")
                ):
                    error_msg = str(
                        parsed_stdout_json.get("error") or parsed_stdout_json.get("message")
                    )
                elif stdout_text and _TEXT_ERROR_CODE_RE.search(stdout_text):
                    first_ln = stdout_text.splitlines()[0].strip()
                    if first_ln:
                        error_msg = first_ln

        if error_msg:
            attempt_entry["error"] = error_msg
        elif stderr_text:
            attempt_entry["stderr"] = stderr_text
        return attempt_entry

    with scoped_resolved_device(resolved_dev), scoped_batch_exec():
        for idx, (tokens, fallbacks) in enumerate(normalized_steps, start=1):
            t_step = time.perf_counter()
            entry = _exec_single_argv(idx, tokens)

            primary_err_code = entry.get("error_code") if not entry["ok"] else None
            hard_abort = (not entry["ok"]) and (primary_err_code in _HARD_ABORT_ERROR_CODES)

            if hard_abort:
                entry["fallbacks_tried"] = 0
                abort_error_code = str(primary_err_code)
            elif not entry["ok"] and fallbacks:
                primary_error = entry.get("error")
                last_entry = entry
                last_fb_tokens: list[str] = list(tokens)
                fb_succeeded = False
                tried_count = 0
                for fb_idx, fb_tokens in enumerate(fallbacks, start=1):
                    tried_count = fb_idx
                    last_fb_tokens = list(fb_tokens)
                    fb_entry = _exec_single_argv(idx, fb_tokens)
                    last_entry = fb_entry
                    if fb_entry["ok"]:
                        fb_entry["cmd"] = list(tokens)
                        fb_entry["executed_cmd"] = list(fb_tokens)
                        fb_entry["fallback_used"] = fb_idx
                        fb_entry["fallbacks_tried"] = fb_idx
                        if primary_error:
                            fb_entry["primary_error"] = primary_error
                        fb_entry["elapsed_ms"] = round((time.perf_counter() - t_step) * 1000, 1)
                        entry = fb_entry
                        fb_succeeded = True
                        break
                    fb_err_code = fb_entry.get("error_code")
                    if fb_err_code in _HARD_ABORT_ERROR_CODES:
                        hard_abort = True
                        abort_error_code = str(fb_err_code)
                        break
                if not fb_succeeded:
                    last_entry["cmd"] = list(tokens)
                    last_entry["executed_cmd"] = last_fb_tokens
                    last_entry["fallbacks_tried"] = tried_count
                    if primary_error and not last_entry.get("error"):
                        last_entry["error"] = primary_error
                    last_entry["elapsed_ms"] = round((time.perf_counter() - t_step) * 1000, 1)
                    entry = last_entry

            if entry["ok"] and entry.get("screenshot"):
                screenshots.append(entry["screenshot"])

            results.append(entry)
            if entry["ok"]:
                passed += 1
            else:
                overall_ok = False
                if hard_abort:
                    aborted_speculative_tail = True
                    aborted_at_step = idx
                    skipped_tail_count = len(normalized_steps) - idx
                    break
                if not continue_on_error:
                    break

        verification_receipt: dict[str, Any] | None = None
        if verify_app and resolved_dev is not None and not aborted_speculative_tail:
            from .actions import action_verify

            verification_receipt = action_verify(
                resolved_dev,
                verify_app,
                label=verify_label,
                identifier=verify_id,
                baseline=verify_baseline,
                backend_pref=backend,
                wda_url=wda_url,
            )
            if not verification_receipt.get("ok"):
                overall_ok = False

    payload: dict[str, Any] = {
        "ok": overall_ok,
        "udid": resolved_udid,
        "steps_total": len(normalized_steps),
        "steps_passed": passed,
        "elapsed_ms": round((time.perf_counter() - t_total) * 1000, 1),
        "screenshots": screenshots,
        "results": results,
    }
    if verification_receipt is not None:
        payload["verification"] = verification_receipt
    if aborted_speculative_tail:
        payload["aborted_speculative_tail"] = True
        payload["aborted_at_step"] = aborted_at_step
        payload["skipped_tail_count"] = skipped_tail_count
        payload["abort_error_code"] = abort_error_code
    return payload
