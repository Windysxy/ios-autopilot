"""Click CLI definition for `iap` / `ios-autopilot`."""

from __future__ import annotations

import difflib
import json
import os
import threading
from pathlib import Path
from typing import Any

import click

from . import __version__
from .actions import (
    action_app_info,
    action_apps,
    action_click,
    action_crash_latest,
    action_crash_list,
    action_install,
    action_key,
    action_observe,
    action_open,
    action_record_start,
    action_record_stop,
    action_scroll_to,
    action_snap,
    action_state,
    action_swipe,
    action_syslog,
    action_terminate,
    action_tree,
    action_type,
    action_verify,
    action_wait,
    check_bridge_policy,
    check_terminate_policy,
    format_record_stop_text,
)
from .backends import BackendError
from .batch import parse_batch_steps, run_batch
from .bridge import BridgeClient, BridgeError
from .daemon import (
    DEFAULT_IDLE_TIMEOUT,
    current_session,
    daemon_status,
    daemon_stream_start,
    daemon_stream_status,
    daemon_stream_stop,
    restart_daemon,
    set_current_session,
    start_daemon,
    stop_daemon,
)
from .device import (
    DeviceError,
    list_devices,
    mount_ddi,
    resolve_device,
    reveal_developer_mode,
    sim_boot,
    sim_get_app_container,
    sim_privacy,
    sim_shutdown,
    sim_terminate,
)
from .device_lock import DeviceLockTimeoutError
from .diagnostics import run_doctor
from .entrypoint import is_valid_session_name
from .stream import get_record_manager
from .vision import SNAP_PRESETS, resolve_snap_options
from .visual_ops import analyze_video_file
from .wda_manager import wda_restart, wda_start, wda_status, wda_stop


_CMD_OUTCOME_LOCAL = threading.local()


def set_last_cmd_outcome(res: dict[str, Any] | None) -> None:
    """Store the structured outcome dict on the current thread (used by `batch.py` in text mode)."""
    _CMD_OUTCOME_LOCAL.outcome = dict(res) if isinstance(res, dict) else None


def clear_last_cmd_outcome() -> None:
    """Clear any stored structured outcome dict on the current thread."""
    _CMD_OUTCOME_LOCAL.outcome = None


def pop_last_cmd_outcome() -> dict[str, Any] | None:
    """Pop and return the last structured outcome dict stored on the current thread."""
    val = getattr(_CMD_OUTCOME_LOCAL, "outcome", None)
    _CMD_OUTCOME_LOCAL.outcome = None
    return val if isinstance(val, dict) else None


def _emit(ctx: click.Context, data: Any, text: str | None = None) -> None:
    as_json = bool(ctx.obj.get("json_output"))
    if as_json:
        click.echo(json.dumps(data, ensure_ascii=False, indent=2))
    elif text is not None:
        click.echo(text)
    else:
        click.echo(json.dumps(data, ensure_ascii=False, indent=2))


def _fail(
    ctx: click.Context,
    msg: Exception | str,
    exit_code: int = 1,
    code: str | None = None,
) -> None:
    err_code = code if code is not None else (getattr(msg, "code", None) if isinstance(msg, Exception) else None)
    text = str(msg)
    payload: dict[str, Any] = {"ok": False, "error": text}
    if err_code:
        payload["error_code"] = err_code
    set_last_cmd_outcome(payload)
    if ctx.obj and ctx.obj.get("json_output"):
        click.echo(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        prefix = f"Error [{err_code}]" if err_code else "Error"
        click.echo(f"{prefix}: {text}", err=True)
    raise click.exceptions.Exit(exit_code)


def _handle_blocked_or_failed(ctx: click.Context, res: dict[str, Any]) -> None:
    """Handle blocked or failed action results uniformly without KeyError or silent exit 0."""
    if not isinstance(res, dict):
        return
    if not (res.get("blocked") or not res.get("ok", True)):
        return
    set_last_cmd_outcome(res)
    if ctx.obj and ctx.obj.get("json_output"):
        click.echo(json.dumps(res, ensure_ascii=False, indent=2))
        ctx.exit(1)
    code = res.get("error_code") or ("guard_blocked" if res.get("blocked") else "action_failed")
    detail = res.get("error") or res.get("reason") or ("Action blocked." if res.get("blocked") else "Action failed.")
    msg = f"Blocked [{code}]: {detail}"
    if res.get("on_change_path"):
        msg += f" (saved: {res['on_change_path']})"
    if res.get("hint"):
        msg += f"\nHint: {res['hint']}"
    click.echo(msg)
    ctx.exit(1)


def _explicit_space_flag() -> bool:
    ctx = click.get_current_context(silent=True)
    if ctx is None:
        return False
    return ctx.get_parameter_source("space") == click.core.ParameterSource.COMMANDLINE


def _device(ctx: click.Context):
    return resolve_device(ctx.obj.get("udid"))


def _bridge_client(ctx: click.Context) -> BridgeClient:
    """Build a `BridgeClient` wired with resolved `udid`/`device_kind` for physical USB auto-forward."""
    udid: str | None = None
    device_kind: str | None = None
    try:
        dev = _device(ctx)
        udid = dev.udid
        device_kind = dev.kind
    except DeviceError:
        pass
    return BridgeClient(port=ctx.obj["bridge_port"], udid=udid, device_kind=device_kind)


def _parse_wda_port(port: str) -> int | str:
    raw = (port or "8100").strip()
    if raw.lower() == "auto":
        return "auto"
    try:
        val = int(raw)
        if val <= 0:
            raise ValueError("port must be positive")
        return val
    except ValueError as exc:
        raise click.BadParameter(
            f"Invalid --port '{port}': pass a positive integer port or 'auto'.",
            param_hint="'--port'",
        ) from exc


def _validate_env_object(parsed: Any, flag_name: str) -> dict[str, str]:
    if not isinstance(parsed, dict):
        raise ValueError(
            f"{flag_name} must be a JSON object mapping variable names to string values, e.g. '{{\"MOCK\": \"1\"}}'."
        )
    out: dict[str, str] = {}
    for k, v in parsed.items():
        if not isinstance(k, str) or not k:
            raise ValueError(f"{flag_name} keys must be non-empty strings.")
        if isinstance(v, str):
            out[k] = v
        elif isinstance(v, bool):
            out[k] = "true" if v else "false"
        elif isinstance(v, (int, float)):
            out[k] = str(v)
        else:
            raise ValueError(f"{flag_name} value for '{k}' must be a string (or scalar), got {type(v).__name__}.")
    return out


def _parse_env_json(raw: str | None) -> dict[str, str] | None:
    if raw is None:
        return None
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid JSON for --env: {exc}") from exc
    return _validate_env_object(parsed, "--env")


def _parse_env_file(path: str | None) -> dict[str, str] | None:
    if path is None:
        return None
    try:
        raw = Path(path).read_text(encoding="utf-8")
    except OSError as exc:
        raise ValueError(f"Could not read --env-file '{path}': {exc}") from exc
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid JSON in --env-file '{path}': {exc}") from exc
    return _validate_env_object(parsed, "--env-file")


def _parse_args_json(raw: str | None) -> list[str]:
    if raw is None:
        return []
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid JSON for --args-json: {exc}") from exc
    if not isinstance(parsed, list):
        raise ValueError(
            "--args-json must be a JSON array of launch arguments, e.g. '[\"-AppleLanguages\", \"(zh-Hans)\"]'."
        )
    out: list[str] = []
    for idx, item in enumerate(parsed):
        if isinstance(item, str):
            out.append(item)
        elif isinstance(item, bool):
            out.append("true" if item else "false")
        elif isinstance(item, (int, float)):
            out.append(str(item))
        else:
            raise ValueError(
                f"--args-json item at index {idx} must be a string or scalar, got {type(item).__name__}."
            )
    return out


class _HintedCommand(click.Command):
    """Click Command that appends concise suggestions for common option name mistakes."""

    _OPTION_HINTS: dict[str, tuple[str, ...]] = {
        "--bundle": ("--bundle-id",),
        "--bundleid": ("--bundle-id",),
        "--args": ("--arg", "--args-json"),
        "--env-path": ("--env-file",),
        "--output": ("-o", "--out"),
        "--out": ("-o", "--output"),
        "--text": ("--label",),
        "--timeout-ms": ("--timeout",),
        "--duration": ("--duration-ms",),
        "--proc": ("--process",),
        "--pid": ("--process",),
    }

    def parse_args(self, ctx: click.Context, args: list[str]) -> list[str]:
        try:
            return super().parse_args(ctx, args)
        except click.NoSuchOption as exc:
            available = {
                opt
                for param in self.params
                if isinstance(param, click.Option)
                for opt in (*param.opts, *param.secondary_opts)
            }
            candidates = [
                opt for opt in self._OPTION_HINTS.get(exc.option_name, ()) if opt in available
            ]
            if candidates:
                hint = " / ".join(candidates)
                raise click.UsageError(
                    f"No such option: {exc.option_name}. Did you mean {hint}?",
                    ctx=ctx,
                ) from exc
            raise


class _HintedGroup(click.Group):
    """Click Group whose subcommands use `_HintedCommand` for friendly option hints."""

    command_class = _HintedCommand


_HintedGroup.group_class = _HintedGroup


class _AliasedGroup(_HintedGroup):
    """Click Group supporting convenient command aliases (e.g. `launch` -> `open`) and typo hints."""

    command_class = _HintedCommand
    group_class = _HintedGroup

    _ALIASES: dict[str, str] = {
        "launch": "open",
    }

    _TYPO_HINTS: dict[str, str] = {
        "start": "open",
        "run": "open",
        "tap": "click",
        "press": "click",
        "kill": "terminate",
        "stop": "terminate",
        "screenshot": "snap",
        "info": "app-info",
        "appinfo": "app-info",
        "logs": "syslog",
    }

    def get_command(self, ctx: click.Context, cmd_name: str) -> click.Command | None:
        rv = super().get_command(ctx, cmd_name)
        if rv is not None:
            return rv
        alias = self._ALIASES.get(cmd_name)
        if alias:
            return super().get_command(ctx, alias)
        return None

    def resolve_command(
        self, ctx: click.Context, args: list[str]
    ) -> tuple[str | None, click.Command | None, list[str]]:
        try:
            return super().resolve_command(ctx, args)
        except click.UsageError as exc:
            if args and "No such command" in exc.format_message():
                bad = args[0]
                known = sorted({*self.list_commands(ctx), *self._ALIASES.keys()})
                suggestion = self._TYPO_HINTS.get(bad.lower())
                if not suggestion:
                    matches = difflib.get_close_matches(bad, known, n=1, cutoff=0.6)
                    suggestion = matches[0] if matches else None
                if suggestion:
                    raise click.UsageError(
                        f"No such command '{bad}'. Did you mean '{suggestion}'?",
                        ctx=ctx,
                    ) from exc
            raise


@click.group(cls=_AliasedGroup, context_settings={"help_option_names": ["-h", "--help"]})
@click.version_option(__version__, "-v", "--version", prog_name="ios-autopilot")
@click.option("-u", "--udid", default=None, help="Target Simulator or physical iPhone UDID (or name).")
@click.option(
    "--backend",
    type=click.Choice(["auto", "simulator", "wda", "coredevice"], case_sensitive=False),
    default="auto",
    help="Force a specific execution backend (default: auto).",
)
@click.option("--wda-url", default=None, help="WebDriverAgent URL (default: http://127.0.0.1:8100).")
@click.option("--bridge-port", type=int, default=None, help="In-app #if DEBUG AIDebugBridge port (default: 18282).")
@click.option("--slow", is_flag=True, help="Multiply wait timeouts by 2.0x for slow hardware.")
@click.option("--timeout-scale", type=float, default=None, help="Custom timeout multiplier.")
@click.option("--json", "json_output", is_flag=True, help="Emit structured JSON output.")
@click.option("--no-daemon", is_flag=True, help="Bypass local `iap daemon` even if running.")
@click.option(
    "-S",
    "--session",
    default=None,
    envvar="IAP_SESSION",
    help="Optional session namespace isolating daemon socket, cache, ref meta, and recordings.",
)
@click.pass_context
def cli(
    ctx: click.Context,
    udid: str | None,
    backend: str,
    wda_url: str | None,
    bridge_port: int | None,
    slow: bool,
    timeout_scale: float | None,
    json_output: bool,
    no_daemon: bool,
    session: str | None,
) -> None:
    """iOS Autopilot (`iap`): fast, semantic-first iOS automation for AI agents."""
    set_last_cmd_outcome(None)
    eff_session = ""
    if session is not None:
        eff_session = session.strip()
        src = ctx.get_parameter_source("session")
        if not eff_session and src == click.core.ParameterSource.COMMANDLINE:
            raise click.BadParameter(
                "Session name cannot be empty (must be 1-32 chars matching [A-Za-z0-9._-]).",
                param_hint="'-S' / '--session'",
            )
        if eff_session and not is_valid_session_name(eff_session):
            raise click.BadParameter(
                f"Invalid session name {eff_session!r}: must be 1-32 chars matching [A-Za-z0-9._-].",
                param_hint="'-S' / '--session'",
            )
    set_current_session(eff_session)

    scale = timeout_scale
    if scale is None:
        env_scale = os.environ.get("IAP_TIMEOUT_SCALE")
        if env_scale:
            try:
                scale = float(env_scale)
            except ValueError:
                scale = 1.0
        else:
            scale = 2.0 if slow else 1.0
    elif slow:
        scale *= 2.0

    ctx.obj = {
        "udid": udid,
        "backend": backend.lower(),
        "wda_url": wda_url,
        "bridge_port": bridge_port,
        "timeout_scale": scale,
        "json_output": json_output,
        "no_daemon": no_daemon,
        "session": eff_session or None,
    }


# ---------------------------------------------------------------------------
# Discovery & Environment Diagnostics
# ---------------------------------------------------------------------------

@cli.command("doctor")
@click.pass_context
def cmd_doctor(ctx: click.Context) -> None:
    """Inspect Xcode, AXe, pymobiledevice3, simulators, physical iPhones, WDA, and Bridge."""
    res = run_doctor(wda_url=ctx.obj["wda_url"], bridge_port=ctx.obj["bridge_port"])
    lines = ["iOS Autopilot Doctor", "-" * 40]
    for chk in res["checks"]:
        badge = {"ok": "[OK]  ", "warn": "[WARN]", "error": "[ERR] ", "info": "[INFO]"}.get(chk["status"], "[INFO]")
        lines.append(f"{badge} {chk['name']}: {chk['detail']}")
        if chk.get("hint"):
            lines.append(f"       -> {chk['hint']}")
    lines.append("-" * 40)
    lines.append(f"Simulator track : {res['recommended_tiers']['simulator']}")
    lines.append(f"Physical track  : {res['recommended_tiers']['physical']}")
    _emit(ctx, res, "\n".join(lines))
    if not res["ok"]:
        raise click.exceptions.Exit(1)


@cli.command("devices")
@click.option("--all", "include_shutdown", is_flag=True, help="Include shut-down simulators.")
@click.pass_context
def cmd_devices(ctx: click.Context, include_shutdown: bool) -> None:
    """List booted iOS Simulators and connected physical iPhones."""
    devs = list_devices(include_shutdown=include_shutdown)
    default_udid: str | None = None
    try:
        default_udid = resolve_device(ctx.obj.get("udid"), use_cache=False).udid
    except DeviceError:
        pass

    dev_dicts: list[dict[str, Any]] = []
    for d in devs:
        item = d.to_dict()
        item["default"] = bool(default_udid and d.udid == default_udid)
        dev_dicts.append(item)

    payload = {"ok": True, "count": len(devs), "default_udid": default_udid, "devices": dev_dicts}
    if not devs:
        text = "No active iOS simulators or physical devices found. Try `iap devices --all` or `iap sim boot`."
    else:
        lines = []
        for d in devs:
            tag = "  (default)" if default_udid and d.udid == default_udid else ""
            lines.append(
                f"{d.udid}  [{d.kind:9s} | {d.state:9s}]  {d.name} ({d.os_version or d.model}){tag}"
            )
        text = "\n".join(lines)
    _emit(ctx, payload, text)


@cli.command("apps")
@click.option("--filter", "filter_text", default=None, help="Filter apps by bundle ID or display name.")
@click.option("--user-only", is_flag=True, help="Exclude built-in Apple system apps.")
@click.pass_context
def cmd_apps(ctx: click.Context, filter_text: str | None, user_only: bool) -> None:
    """List installed apps (bundle ID, display name, version) on the target device."""
    try:
        res = action_apps(_device(ctx), filter_text=filter_text, user_only=user_only)
        apps = res["apps"]
        if not apps:
            text = f"No matching apps found on {res['device']}."
        else:
            lines = [f"# {len(apps)} apps on {res['device']} ({res['kind']})"]
            for a in apps:
                ver = f" v{a['version']}" if a["version"] else ""
                name = f"  {a['name']}" if a["name"] else ""
                lines.append(f"[{a['type']:6s}] {a['bundle_id']}{name}{ver}")
            text = "\n".join(lines)
        _emit(ctx, res, text)
    except (DeviceError, BackendError) as exc:
        _fail(ctx, exc, code=getattr(exc, "code", None))


@cli.command("app-info")
@click.argument("bundle_id")
@click.option(
    "-k",
    "--key",
    "keys",
    multiple=True,
    help="Extract specific Info.plist / Entitlements key(s), e.g. LSApplicationQueriesSchemes.",
)
@click.option(
    "-t",
    "--type",
    "app_type",
    type=click.Choice(["User", "System", "Any"], case_sensitive=False),
    default="User",
    help="Physical app scope to query first (default: User, <1s; auto-falls back to Any on miss).",
)
@click.pass_context
def cmd_app_info(ctx: click.Context, bundle_id: str, keys: tuple[str, ...], app_type: str) -> None:
    """Read installed app version, Entitlements, and Info.plist keys (<1s on physical iOS)."""
    try:
        norm_type = {"user": "User", "system": "System", "any": "Any"}[app_type.lower()]
        res = action_app_info(
            _device(ctx),
            bundle_id=bundle_id,
            keys=list(keys) if keys else None,
            app_type=norm_type,
        )
        ver_str = res["version"] or "(unknown)"
        if res.get("build"):
            ver_str = f"{ver_str} ({res['build']})"
        signing = res.get("signing") or {}
        lines = [
            f"Bundle ID  : {res['bundle_id']}",
            f"Name       : {res['name'] or '(none)'}",
            f"Version    : {ver_str}",
            f"Type       : {res['type']} ({res['kind']}, via={res['via']}, {res['elapsed_ms']}ms)",
        ]
        if res.get("executable"):
            lines.append(f"Executable : {res['executable']}")
        if res.get("minimum_os_version"):
            lines.append(f"Min iOS    : {res['minimum_os_version']}")
        if signing.get("app_identifier_prefix"):
            lines.append(f"AppPrefix  : {signing['app_identifier_prefix']}")
        if signing.get("application_identifier"):
            lines.append(f"AppID      : {signing['application_identifier']}")
        if signing.get("get_task_allow") is not None:
            lines.append(f"Debuggable : get-task-allow={signing['get_task_allow']}")

        ent = res.get("entitlements") or {}
        if ent and not keys:
            lines.append(f"Entitlements ({len(ent)}):")
            for ek, ev in sorted(ent.items()):
                lines.append(f"  - {ek}: {json.dumps(ev, ensure_ascii=False)}")

        for k, info in (res.get("keys") or {}).items():
            if not info.get("found"):
                lines.append(f"Key {k}: (not found)")
            elif info.get("type") == "list":
                items = info.get("items") or []
                lines.append(f"Key {k} ({len(items)} items):")
                for item in items:
                    val_txt = (
                        item["value"]
                        if isinstance(item["value"], str)
                        else json.dumps(item["value"], ensure_ascii=False)
                    )
                    lines.append(f"  [{item['index']}] {val_txt}")
            else:
                val_txt = (
                    info["value"]
                    if isinstance(info["value"], str)
                    else json.dumps(info["value"], ensure_ascii=False)
                )
                lines.append(f"Key {k}: {val_txt}")

        _emit(ctx, res, "\n".join(lines))
    except (DeviceError, BackendError) as exc:
        _fail(ctx, exc, code=getattr(exc, "code", None))


@cli.command("prep")
@click.option("--reveal-dev-mode", is_flag=True, help="Reveal the Developer Mode toggle on a physical iPhone.")
@click.option("--mount-ddi", "mount_ddi_flag", is_flag=True, help="Auto-mount Developer Disk Image (DDI) on a physical iPhone.")
@click.pass_context
def cmd_prep(ctx: click.Context, reveal_dev_mode: bool, mount_ddi_flag: bool) -> None:
    """Prepare a physical iPhone (Developer Mode + DDI) or boot a Simulator."""
    try:
        dev = _device(ctx)
        if dev.kind == "simulator":
            booted = sim_boot(dev.udid)
            res = {"ok": True, "kind": "simulator", "device": booted.to_dict()}
            _emit(ctx, res, f"Simulator ready: {booted.name} ({booted.udid})")
            return

        results: dict[str, Any] = {"ok": True, "kind": "physical", "udid": dev.udid, "steps": []}
        do_both = not reveal_dev_mode and not mount_ddi_flag
        if reveal_dev_mode or do_both:
            r = reveal_developer_mode(dev.udid)
            results["steps"].append({"step": "reveal_developer_mode", **r})
        if mount_ddi_flag or do_both:
            m = mount_ddi(dev.udid)
            results["steps"].append({"step": "mount_ddi", **m})
        lines = [f"Prepared physical device {dev.name} ({dev.udid}):"]
        for s in results["steps"]:
            lines.append(f"  - {s['step']}: {'OK' if s['ok'] else 'WARN'} {s.get('output', '')}".rstrip())
        _emit(ctx, results, "\n".join(lines))
    except (DeviceError, BackendError) as exc:
        _fail(ctx, exc, code=getattr(exc, "code", None))


# ---------------------------------------------------------------------------
# Core UI Observation & Interaction
# ---------------------------------------------------------------------------

@cli.command("tree")
@click.option("-i", "--interactive-only", is_flag=True, help="Only list interactive elements.")
@click.option("--include-offscreen", is_flag=True, help="Do not filter off-screen, hidden, or SwiftUI ghost nodes.")
@click.option("--include-containers", is_flag=True, help="Keep pure layout container Group/Other nodes with IDs.")
@click.option("--top-window", is_flag=True, help="Focus only on the topmost non-empty Window (Modal/Sheet/Alert).")
@click.option("--max", "max_elements", type=int, default=120, help="Maximum elements to display (0 = unlimited).")
@click.option(
    "--auto-recover",
    is_flag=True,
    default=False,
    help="Restart WDA and retry once if WDA is wedged on a physical device.",
)
@click.pass_context
def cmd_tree(
    ctx: click.Context,
    interactive_only: bool,
    include_offscreen: bool,
    include_containers: bool,
    top_window: bool,
    max_elements: int,
    auto_recover: bool,
) -> None:
    """Dump the pruned, indexed iOS accessibility UI tree."""
    try:
        res = action_tree(
            _device(ctx),
            backend_pref=ctx.obj["backend"],
            wda_url=ctx.obj["wda_url"],
            interactive_only=interactive_only,
            include_offscreen=include_offscreen,
            include_containers=include_containers,
            top_window=top_window,
            max_elements=max_elements,
            auto_recover=auto_recover,
        )
        prefix_lines: list[str] = []
        if res.get("auto_recovered"):
            prefix_lines.append("[Auto-Recovered] WDA was wedged; restarted WDA and retried.")
        if res.get("fallback_reason"):
            prefix_lines.append(f"[Fallback {res.get('tier', '')}] {res['fallback_reason']}")
        text = "\n".join([*prefix_lines, res["text"]]) if prefix_lines else res["text"]
        _emit(ctx, res, text)
    except (DeviceError, BackendError) as exc:
        _fail(ctx, exc, code=getattr(exc, "code", None))


@cli.command("observe")
@click.option("-i", "--interactive-only", is_flag=True, help="Only list interactive elements (auto-falls back if 0 roles).")
@click.option("--include-containers", is_flag=True, help="Keep pure layout container Group/Other nodes with IDs.")
@click.option("--top-window", is_flag=True, help="Focus only on the topmost non-empty Window (Modal/Sheet/Alert).")
@click.option("--max", "max_elements", type=int, default=120, help="Maximum elements to display (0 = unlimited).")
@click.option("--force-snap", is_flag=True, help="Always attach a lightweight SoM screenshot.")
@click.option(
    "--preset",
    type=click.Choice(list(SNAP_PRESETS.keys()), case_sensitive=False),
    default=None,
    help="Screenshot compression preset when a screenshot is attached (standard=1080/72, fast=720/70, agent=540/60).",
)
@click.option("--max-width", type=int, default=None, help="Maximum output screenshot width in pixels.")
@click.option("--quality", type=int, default=None, help="JPEG compression quality (1-95).")
@click.pass_context
def cmd_observe(
    ctx: click.Context,
    interactive_only: bool,
    include_containers: bool,
    top_window: bool,
    max_elements: int,
    force_snap: bool,
    preset: str | None,
    max_width: int | None,
    quality: int | None,
) -> None:
    """Capture UI tree and auto-attach a SoM screenshot when blind spots are detected."""
    try:
        eff_w, eff_q = resolve_snap_options(preset=preset, max_width=max_width, quality=quality)
        obs_kwargs: dict[str, Any] = {
            "backend_pref": ctx.obj["backend"],
            "wda_url": ctx.obj["wda_url"],
            "interactive_only": interactive_only,
            "include_containers": include_containers,
            "top_window": top_window,
            "max_elements": max_elements,
            "force_snap": force_snap,
        }
        if preset is not None or max_width is not None or quality is not None or (eff_w, eff_q) != (1080, 72):
            obs_kwargs["max_width"] = eff_w
            obs_kwargs["quality"] = eff_q
        res = action_observe(_device(ctx), **obs_kwargs)
        lines = []
        if res.get("fallback_reason"):
            lines.append(f"[Fallback {res.get('tier', '')}] {res['fallback_reason']}")
        if res.get("auto_fallback_note"):
            lines.append(f"[Note] {res['auto_fallback_note']}")
        lines.append(res["tree"]["text"])
        if res.get("screenshot"):
            sc = res["screenshot"]
            ss = sc.get("screen_size")
            if not (isinstance(ss, (list, tuple)) and len(ss) == 2 and ss[0] and ss[1]):
                tw = (res.get("tree") or {}).get("screen_width")
                th = (res.get("tree") or {}).get("screen_height")
                if tw and th:
                    ss = [tw, th]
            if (
                isinstance(ss, (list, tuple))
                and len(ss) == 2
                and ss[0]
                and ss[1]
                and sc.get("width")
                and sc.get("height")
            ):
                lines.append(
                    f"\n# Attached Screenshot ({'SoM' if sc.get('som') else 'JPEG'}): "
                    f"{sc['path']} ({sc['width']}x{sc['height']} capture px; "
                    f"device={int(ss[0])}x{int(ss[1])} pt — use --space capture for image pixel coords) "
                    f"[{sc['bytes']} bytes]"
                )
            else:
                lines.append(
                    f"\n# Attached Screenshot ({'SoM' if sc.get('som') else 'JPEG'}): "
                    f"{sc['path']} ({sc['width']}x{sc['height']}, {sc['bytes']} bytes)"
                )
        _emit(ctx, res, "\n".join(lines))
    except (DeviceError, BackendError, ValueError) as exc:
        _fail(ctx, exc, code=getattr(exc, "code", None))


@cli.command("click")
@click.option("--index", type=int, default=None, help="Tap cached element [N] from the last `tree`/`observe`.")
@click.option("--label", "--text", "label", default=None, help="Match element by label/text.")
@click.option("--id", "identifier", default=None, help="Match element by accessibilityIdentifier.")
@click.option("--xy", default=None, help="Tap raw logical point coordinates 'X,Y'.")
@click.option("--exact", is_flag=True, help="Require exact match for --label/--id.")
@click.option("--instance", type=int, default=0, help="Pick the Nth match (0-indexed).")
@click.option("--clickable", is_flag=True, help="Only match interactive elements.")
@click.option("--top-window", is_flag=True, help="Prefer the topmost substantive Window (auto-falls back if 0 matches).")
@click.option("--strict-top-window", is_flag=True, help="Strictly restrict matching to the topmost Window without all-window fallback.")
@click.option("--wait", "wait_timeout", type=float, default=0.0, help="Wait up to N seconds for the element to appear.")
@click.option("--wait-stable", is_flag=True, help="Wait after tap until consecutive frames stabilize below --mad-threshold.")
@click.option("--roi", default=None, help="Optional ROI 'x,y,w,h' (normalized [0..1] or logical pts) for --wait-stable.")
@click.option("--max-ms", type=int, default=850, help="Maximum wait time in milliseconds for --wait-stable (default: 850).")
@click.option("--mad-threshold", type=float, default=1.5, help="MAD convergence threshold for --wait-stable (default: 1.5).")
@click.option("-o", "--out", "--output", "out_path", default=None, help="Save the converged final frame from --wait-stable to this JPEG path.")
@click.option("--guard-ref", default=None, help="TOCTOU guard reference (`frame_id` from stream or image path) checked before tap.")
@click.option("--roi-radius", type=float, default=0.08, help="Tap-centered ROI radius (<=1.0 fraction of min side, >1.0 logical pts; default: 0.08).")
@click.option("--guard-threshold", type=float, default=8.0, help="Local ROI MAD threshold above which guarded tap aborts (default: 8.0).")
@click.option("--on-change-out", default=None, help="Save the fresh verification frame to this JPEG path when TOCTOU guard blocks.")
@click.option("--guard-app", "--guard-pkg", "guard_app", default=None, help="Optional expected foreground bundle ID verified before tap.")
@click.option("--state", default=None, help="Optimistic state lock token (`st_...` from `tree`/`observe`) verified before tap.")
@click.option(
    "--space",
    type=click.Choice(["points", "capture", "pixels"], case_sensitive=False),
    default="points",
    help="Coordinate space for --xy: points (default), capture (compressed screenshot px), or pixels (native px).",
)
@click.option("--lock-timeout", type=float, default=None, help="Per-device write lock timeout in seconds (overrides IAP_LOCK_TIMEOUT).")
@click.pass_context
def cmd_click(
    ctx: click.Context,
    index: int | None,
    label: str | None,
    identifier: str | None,
    xy: str | None,
    exact: bool,
    instance: int,
    clickable: bool,
    top_window: bool,
    strict_top_window: bool,
    wait_timeout: float,
    wait_stable: bool,
    roi: str | None,
    max_ms: int,
    mad_threshold: float,
    out_path: str | None,
    guard_ref: str | None,
    roi_radius: float,
    guard_threshold: float,
    on_change_out: str | None,
    guard_app: str | None,
    state: str | None,
    space: str,
    lock_timeout: float | None,
) -> None:
    """Tap a UI element by cached index, semantic label/id, or logical coordinates."""
    try:
        explicit_space = _explicit_space_flag()
        click_kwargs: dict[str, Any] = {
            "backend_pref": ctx.obj["backend"],
            "wda_url": ctx.obj["wda_url"],
            "index": index,
            "label": label,
            "identifier": identifier,
            "xy": xy,
            "exact": exact,
            "instance": instance,
            "clickable_only": clickable,
            "top_window": top_window,
            "strict_top_window": strict_top_window,
            "wait_timeout": wait_timeout,
            "timeout_scale": ctx.obj["timeout_scale"],
        }
        if explicit_space or space.lower() != "points":
            click_kwargs["space"] = space.lower()
            click_kwargs["explicit_space"] = explicit_space
        if wait_stable:
            click_kwargs["wait_stable"] = True
            click_kwargs["roi"] = roi
            click_kwargs["max_ms"] = max_ms
            click_kwargs["mad_threshold"] = mad_threshold
            click_kwargs["out_path"] = out_path
        if guard_ref is not None or guard_app is not None:
            click_kwargs["guard_ref"] = guard_ref
            click_kwargs["roi_radius"] = roi_radius
            click_kwargs["guard_threshold"] = guard_threshold
            click_kwargs["on_change_out"] = on_change_out
            click_kwargs["guard_app"] = guard_app
        if state is not None:
            click_kwargs["state"] = state
            if on_change_out is not None:
                click_kwargs["on_change_out"] = on_change_out
        if lock_timeout is not None:
            click_kwargs["lock_timeout"] = lock_timeout

        res = action_click(_device(ctx), **click_kwargs)
        _handle_blocked_or_failed(ctx, res)

        tgt = res.get("target") or {}
        if res.get("from_cache_index") is not None:
            role = tgt.get("role") or "Element"
            lbl = tgt.get("label") or tgt.get("identifier") or ""
            desc = f"[{res['from_cache_index']}] {role}" + (f" '{lbl}'" if lbl else "")
        else:
            role = tgt.get("role") or ""
            lbl = tgt.get("label") or tgt.get("identifier") or f"({res['x']},{res['y']})"
            desc = f"{role} '{lbl}'".strip() if role else lbl

        extras = [res["backend"], f"{res['elapsed_ms']}ms"]
        if res.get("quiescence_bypass"):
            extras.append("quiescence_bypass")
        if res.get("top_window_fallback"):
            extras.append("top_window_fallback")
        if isinstance(res.get("state_check"), dict) and res["state_check"].get("passed"):
            extras.append(f"state={res['state_check'].get('tier', 'ok')}")
        if isinstance(res.get("guard"), dict) and res["guard"].get("passed"):
            g = res["guard"]
            if "roi_mad" in g:
                extras.append(f"guard=ok(roi_mad={g['roi_mad']})")
            else:
                extras.append("guard=ok")
        if isinstance(res.get("wait_stable"), dict):
            ws = res["wait_stable"]
            extras.append(f"stable={ws.get('stable')}({ws.get('elapsed_ms')}ms)")
        match_count = res.get("match_count", 1)
        if match_count and match_count > 1:
            extras.append(f"matched {match_count} (picked #{res.get('picked_instance', 0)})")
        msg = f"Clicked {desc} @({res['x']},{res['y']}) [{', '.join(extras)}]"
        if res.get("screenshot"):
            msg += f"\nScreenshot: {res['screenshot']}"
        if res.get("coord_space_warning"):
            msg += f"\nWarning: {res['coord_space_warning']}"
        if res.get("warning"):
            msg += f"\nWarning: {res['warning']}"
        _emit(ctx, res, msg)
    except (DeviceError, BackendError, DeviceLockTimeoutError, ValueError) as exc:
        _fail(ctx, exc, code=getattr(exc, "code", None))


@cli.command("type")
@click.argument("content")
@click.option("--index", type=int, default=None, help="Focus cached element [N] before typing.")
@click.option("--label", "--text", "label", default=None, help="Focus element matching label before typing.")
@click.option("--id", "identifier", default=None, help="Focus element matching accessibilityIdentifier before typing.")
@click.option("--xy", default=None, help="Tap coordinates 'X,Y' to focus before typing.")
@click.option("--enter", is_flag=True, help="Press Enter/Return key after typing.")
@click.option("--clear", is_flag=True, help="Clear existing text before typing.")
@click.option("--no-verify", is_flag=True, help="Skip post-paste verification for non-ASCII Simulator input.")
@click.option(
    "--space",
    type=click.Choice(["points", "capture", "pixels"], case_sensitive=False),
    default="points",
    help="Coordinate space for --xy: points (default), capture (compressed screenshot px), or pixels (native px).",
)
@click.option("--guard-ref", default=None, help="TOCTOU guard reference (`frame_id` or image path) checked before focusing/typing.")
@click.option("--guard-app", "--guard-pkg", "guard_app", default=None, help="Expected foreground bundle ID verified before focusing/typing.")
@click.option("--guard-threshold", type=float, default=8.0, help="Local ROI MAD threshold above which guarded focus aborts (default: 8.0).")
@click.option("--on-change-out", default=None, help="Save fresh verification frame to this JPEG path when TOCTOU guard blocks.")
@click.option("--state", default=None, help="Optimistic state lock token (`st_...` from `tree`/`observe`) verified before focusing/typing.")
@click.option("--lock-timeout", type=float, default=None, help="Per-device write lock timeout in seconds (overrides IAP_LOCK_TIMEOUT).")
@click.pass_context
def cmd_type(
    ctx: click.Context,
    content: str,
    index: int | None,
    label: str | None,
    identifier: str | None,
    xy: str | None,
    enter: bool,
    clear: bool,
    no_verify: bool,
    space: str,
    guard_ref: str | None,
    guard_app: str | None,
    guard_threshold: float,
    on_change_out: str | None,
    state: str | None,
    lock_timeout: float | None,
) -> None:
    """Type ASCII or Unicode/Chinese text into a text field."""
    try:
        explicit_space = _explicit_space_flag()
        type_kwargs: dict[str, Any] = {
            "content": content,
            "backend_pref": ctx.obj["backend"],
            "wda_url": ctx.obj["wda_url"],
            "index": index,
            "label": label,
            "identifier": identifier,
            "clear": clear,
            "verify": not no_verify,
        }
        if xy is not None:
            type_kwargs["xy"] = xy
        if enter:
            type_kwargs["enter"] = True
        if explicit_space or space.lower() != "points":
            type_kwargs["space"] = space.lower()
            type_kwargs["explicit_space"] = explicit_space
        if guard_ref is not None or guard_app is not None:
            type_kwargs["guard_ref"] = guard_ref
            type_kwargs["guard_app"] = guard_app
            type_kwargs["guard_threshold"] = guard_threshold
            type_kwargs["on_change_out"] = on_change_out
        if state is not None:
            type_kwargs["state"] = state
            if on_change_out is not None:
                type_kwargs["on_change_out"] = on_change_out
        if lock_timeout is not None:
            type_kwargs["lock_timeout"] = lock_timeout
        res = action_type(_device(ctx), **type_kwargs)
        _handle_blocked_or_failed(ctx, res)
        method = f", {res['method']}" if res.get("method") else ""
        ver = ""
        if res.get("verified") is True:
            ver = ", verified"
        elif res.get("verified") is False:
            ver = ", UNVERIFIED"
        enter_tag = ", +enter" if res.get("enter") else ""
        msg = f"Typed {len(content)} chars [{res['backend']}{method}{ver}{enter_tag}, {res['elapsed_ms']}ms]"
        if res.get("coord_space_warning"):
            msg += f"\nWarning: {res['coord_space_warning']}"
        if res.get("warning"):
            msg += f"\nWarning: {res['warning']}"
        _emit(ctx, res, msg)
    except (DeviceError, BackendError, DeviceLockTimeoutError, ValueError) as exc:
        _fail(ctx, exc, code=getattr(exc, "code", None))


@cli.command("swipe")
@click.argument("direction", required=False, default=None)
@click.option("--from", "from_xy", default=None, help="Start point 'X,Y' in logical points (or --space units).")
@click.option("--to", "to_xy", default=None, help="End point 'X,Y' in logical points (or --space units).")
@click.option("--duration-ms", "--duration", "duration_ms", type=int, default=350, help="Swipe duration in milliseconds.")
@click.option(
    "--space",
    type=click.Choice(["points", "capture", "pixels"], case_sensitive=False),
    default="points",
    help="Coordinate space for --from / --to: points (default), capture (compressed screenshot px), or pixels (native px).",
)
@click.option("--wait-stable", is_flag=True, help="Wait after swipe until consecutive frames stabilize below --mad-threshold.")
@click.option("--roi", default=None, help="Optional ROI 'x,y,w,h' (normalized [0..1] or logical pts) for --wait-stable.")
@click.option("--max-ms", type=int, default=850, help="Maximum wait time in milliseconds for --wait-stable (default: 850).")
@click.option("--mad-threshold", type=float, default=1.5, help="MAD convergence threshold for --wait-stable (default: 1.5).")
@click.option("-o", "--out", "--output", "out_path", default=None, help="Save the converged final frame from --wait-stable to this JPEG path.")
@click.option("--state", default=None, help="Optimistic state lock token (`st_...` from `tree`/`observe`) verified before swipe.")
@click.option("--lock-timeout", type=float, default=None, help="Per-device write lock timeout in seconds (overrides IAP_LOCK_TIMEOUT).")
@click.pass_context
def cmd_swipe(
    ctx: click.Context,
    direction: str | None,
    from_xy: str | None,
    to_xy: str | None,
    duration_ms: int,
    space: str,
    wait_stable: bool,
    roi: str | None,
    max_ms: int,
    mad_threshold: float,
    out_path: str | None,
    state: str | None,
    lock_timeout: float | None,
) -> None:
    """Swipe up/down/left/right or between two logical points."""
    try:
        explicit_space = _explicit_space_flag()
        swipe_kwargs: dict[str, Any] = {
            "backend_pref": ctx.obj["backend"],
            "wda_url": ctx.obj["wda_url"],
            "direction": direction,
            "from_xy": from_xy,
            "to_xy": to_xy,
            "duration_ms": duration_ms,
        }
        if explicit_space or space.lower() != "points":
            swipe_kwargs["space"] = space.lower()
            swipe_kwargs["explicit_space"] = explicit_space
        if wait_stable:
            swipe_kwargs["wait_stable"] = True
            swipe_kwargs["roi"] = roi
            swipe_kwargs["max_ms"] = max_ms
            swipe_kwargs["mad_threshold"] = mad_threshold
            swipe_kwargs["out_path"] = out_path
        if state is not None:
            swipe_kwargs["state"] = state
        if lock_timeout is not None:
            swipe_kwargs["lock_timeout"] = lock_timeout
        res = action_swipe(_device(ctx), **swipe_kwargs)
        _handle_blocked_or_failed(ctx, res)
        extra = ""
        if isinstance(res.get("wait_stable"), dict):
            ws = res["wait_stable"]
            extra = f", stable={ws.get('stable')}({ws.get('elapsed_ms')}ms)"
        msg = f"Swiped {res['from']} -> {res['to']} [{res['backend']}, {res['elapsed_ms']}ms{extra}]"
        if res.get("screenshot"):
            msg += f"\nScreenshot: {res['screenshot']}"
        _emit(ctx, res, msg)
    except (DeviceError, BackendError, DeviceLockTimeoutError, ValueError) as exc:
        _fail(ctx, exc, code=getattr(exc, "code", None))


@cli.command("scroll-to")
@click.option("--label", "--text", "label", default=None, help="Scroll until an element with this label/text appears.")
@click.option("--id", "identifier", default=None, help="Scroll until an element with this accessibilityIdentifier appears.")
@click.option("--direction", default="up", help="Swipe direction (default: up = scroll down).")
@click.option("--max-swipes", type=int, default=8, help="Maximum scroll attempts.")
@click.option("--click", "click_found", is_flag=True, help="Tap the element once found.")
@click.option("--lock-timeout", type=float, default=None, help="Per-device write lock timeout in seconds (overrides IAP_LOCK_TIMEOUT).")
@click.pass_context
def cmd_scroll_to(
    ctx: click.Context,
    label: str | None,
    identifier: str | None,
    direction: str,
    max_swipes: int,
    click_found: bool,
    lock_timeout: float | None,
) -> None:
    """Scroll a list until a matching element appears (with bottom-out detection)."""
    try:
        scroll_kwargs: dict[str, Any] = {
            "backend_pref": ctx.obj["backend"],
            "wda_url": ctx.obj["wda_url"],
            "label": label,
            "identifier": identifier,
            "direction": direction,
            "max_swipes": max_swipes,
            "click_found": click_found,
        }
        if lock_timeout is not None:
            scroll_kwargs["lock_timeout"] = lock_timeout
        res = action_scroll_to(_device(ctx), **scroll_kwargs)
        if res.get("blocked") or (not res.get("ok", True) and "found" not in res):
            _handle_blocked_or_failed(ctx, res)
        if res.get("found"):
            el = res["element"]
            msg = f"Found '{el['label'] or el['identifier']}' after {res['swipes']} swipes"
            if click_found:
                msg += " and clicked it"
                if res.get("safe_area_nudge"):
                    msg += " (centered from edge)"
            _emit(ctx, res, msg)
        else:
            _emit(ctx, res, f"Not found after {res['swipes']} swipes ({res.get('reason')})")
            raise click.exceptions.Exit(1)
    except (DeviceError, BackendError, DeviceLockTimeoutError, ValueError) as exc:
        _fail(ctx, exc, code=getattr(exc, "code", None))


@cli.command("key")
@click.argument("key_name")
@click.option("--lock-timeout", type=float, default=None, help="Per-device write lock timeout in seconds (overrides IAP_LOCK_TIMEOUT).")
@click.pass_context
def cmd_key(ctx: click.Context, key_name: str, lock_timeout: float | None) -> None:
    """Press a hardware/system key (home, lock, siri, volume-up, volume-down, enter, etc.)."""
    try:
        key_kwargs: dict[str, Any] = {
            "key": key_name,
            "backend_pref": ctx.obj["backend"],
            "wda_url": ctx.obj["wda_url"],
        }
        if lock_timeout is not None:
            key_kwargs["lock_timeout"] = lock_timeout
        res = action_key(_device(ctx), **key_kwargs)
        _handle_blocked_or_failed(ctx, res)
        _emit(ctx, res, f"Pressed '{res['key']}' [{res['backend']}, {res['elapsed_ms']}ms]")
    except (DeviceError, BackendError, DeviceLockTimeoutError) as exc:
        _fail(ctx, exc, code=getattr(exc, "code", None))


@cli.command("open")
@click.argument("target")
@click.option("--cold", is_flag=True, help="Terminate the app first for a clean cold launch.")
@click.option(
    "--restart",
    is_flag=True,
    help="Cleanly terminate, wait 1s, and relaunch (avoids devicectl --terminate-existing errors).",
)
@click.option(
    "--env",
    "env_json",
    default=None,
    help="JSON object of launch environment variables, e.g. '{\"API_ENV\": \"staging\"}'.",
)
@click.option(
    "--env-file",
    default=None,
    help="Path to a UTF-8 JSON file containing launch environment variables (key/value object).",
)
@click.option(
    "--arg",
    "launch_args",
    multiple=True,
    help="Launch argument passed to the app process (repeatable).",
)
@click.option(
    "--args-json",
    default=None,
    help='JSON array of launch arguments, e.g. \'["-AppleLanguages","(zh-Hans)"]\'.',
)
@click.option("--lock-timeout", type=float, default=None, help="Per-device write lock timeout in seconds (overrides IAP_LOCK_TIMEOUT).")
@click.pass_context
def cmd_open(
    ctx: click.Context,
    target: str,
    cold: bool,
    restart: bool,
    env_json: str | None,
    env_file: str | None,
    launch_args: tuple[str, ...],
    args_json: str | None,
    lock_timeout: float | None,
) -> None:
    """Launch an app by bundle ID or open a URL/deep link (alias: `launch`)."""
    try:
        file_env = _parse_env_file(env_file)
        inline_env = _parse_env_json(env_json)
        if file_env is not None or inline_env is not None:
            merged_env: dict[str, str] | None = {**(file_env or {}), **(inline_env or {})}
        else:
            merged_env = None
        merged_args = [*_parse_args_json(args_json), *list(launch_args)]

        open_kwargs: dict[str, Any] = {
            "backend_pref": ctx.obj["backend"],
            "wda_url": ctx.obj["wda_url"],
            "cold": cold,
            "restart": restart,
            "env_vars": merged_env,
        }
        if merged_args:
            open_kwargs["launch_args"] = merged_args
        if lock_timeout is not None:
            open_kwargs["lock_timeout"] = lock_timeout
        res = action_open(_device(ctx), target=target, **open_kwargs)
        _handle_blocked_or_failed(ctx, res)

        tags = [t for t in (res.get("backend"), f"via={res['via']}" if res.get("via") else None) if t]
        if res.get("restarted"):
            tags.append("restart")
        elif res.get("cold_launch"):
            tags.append("cold")
        env_keys = res.get("env_keys") or []
        if env_keys:
            tags.append(f"env={len(env_keys)} vars")
        res_args = res.get("args") or merged_args
        if res_args:
            preview = " ".join(str(a) for a in res_args)
            if len(preview) > 60:
                preview = preview[:57] + "..."
            tags.append(f"args={len(res_args)} ({preview})")
        _emit(ctx, res, f"Opened {target} [{', '.join(tags)}]")
    except (DeviceError, BackendError, DeviceLockTimeoutError, ValueError) as exc:
        _fail(ctx, exc, code=getattr(exc, "code", None))


@cli.command("terminate")
@click.argument("bundle_id")
@click.option("--lock-timeout", type=float, default=None, help="Per-device write lock timeout in seconds (overrides IAP_LOCK_TIMEOUT).")
@click.pass_context
def cmd_terminate(ctx: click.Context, bundle_id: str, lock_timeout: float | None) -> None:
    """Force-stop an app by bundle ID on either a Simulator or a physical iPhone."""
    try:
        term_kwargs: dict[str, Any] = {
            "bundle_id": bundle_id,
            "backend_pref": ctx.obj["backend"],
            "wda_url": ctx.obj["wda_url"],
        }
        if lock_timeout is not None:
            term_kwargs["lock_timeout"] = lock_timeout
        res = action_terminate(_device(ctx), **term_kwargs)
        _handle_blocked_or_failed(ctx, res)
        _emit(ctx, res, f"Terminated {bundle_id} [{res.get('backend') or res.get('via', '')}]")
    except (DeviceError, BackendError, DeviceLockTimeoutError) as exc:
        _fail(ctx, exc, code=getattr(exc, "code", None))


@cli.command("install")
@click.argument("app_path")
@click.pass_context
def cmd_install(ctx: click.Context, app_path: str) -> None:
    """Install a `.app` (Simulator) or `.ipa`/`.app` (physical device)."""
    try:
        res = action_install(_device(ctx), app_path)
        _emit(ctx, res, f"Installed {res['installed']} on {res['udid']}")
    except (DeviceError, BackendError) as exc:
        _fail(ctx, exc, code=getattr(exc, "code", None))


@cli.command("wait")
@click.argument("target", required=False, default=None)
@click.option("--label", "--text", "label", default=None, help="Wait for element with this label/text.")
@click.option("--id", "identifier", default=None, help="Wait for element with this accessibilityIdentifier.")
@click.option("--gone", is_flag=True, help="Wait until the element disappears instead of appearing.")
@click.option("--timeout", type=float, default=10.0, help="Maximum seconds to wait.")
@click.option("--interval", type=float, default=0.25, help="Polling interval in seconds.")
@click.option("--wait-stable", is_flag=True, help="Wait until consecutive visual frames stabilize below --mad-threshold.")
@click.option("--roi", default=None, help="Optional ROI 'x,y,w,h' (normalized [0..1] or logical pts) for --wait-stable.")
@click.option("--max-ms", type=int, default=850, help="Maximum wait time in milliseconds for --wait-stable (default: 850).")
@click.option("--mad-threshold", type=float, default=1.5, help="MAD convergence threshold for --wait-stable (default: 1.5).")
@click.option("-o", "--out", "--output", "out_path", default=None, help="Save the converged final frame from --wait-stable to this JPEG path.")
@click.pass_context
def cmd_wait(
    ctx: click.Context,
    target: str | None,
    label: str | None,
    identifier: str | None,
    gone: bool,
    timeout: float,
    interval: float,
    wait_stable: bool,
    roi: str | None,
    max_ms: int,
    mad_threshold: float,
    out_path: str | None,
) -> None:
    """Conditionally poll the UI tree or wait for visual stability (--wait-stable)."""
    try:
        eff_label = label
        if target is not None:
            if eff_label or identifier:
                raise ValueError("Pass either a positional target or --label/--id, not both.")
            eff_label = target

        if wait_stable:
            res = action_wait(
                _device(ctx),
                backend_pref=ctx.obj["backend"],
                wda_url=ctx.obj["wda_url"],
                label=eff_label,
                identifier=identifier,
                gone=gone,
                timeout=timeout,
                interval=interval,
                timeout_scale=ctx.obj["timeout_scale"],
                wait_stable=True,
                roi=roi,
                max_ms=max_ms,
                mad_threshold=mad_threshold,
                out_path=out_path,
            )
            ws = res.get("wait_stable") if isinstance(res.get("wait_stable"), dict) else res
            shot = res.get("screenshot") or ws.get("path")
            if res.get("stable"):
                if "polls" in res:
                    msg = (
                        f"Condition met after {res['polls']} polls and stabilized after {ws.get('frames_checked')} frames "
                        f"(mad={ws.get('final_mad')}, source={ws.get('source')}, {res['elapsed_ms']}ms)"
                    )
                else:
                    msg = (
                        f"Screen stabilized after {ws.get('frames_checked')} frames "
                        f"(mad={ws.get('final_mad')}, source={ws.get('source')}, {res['elapsed_ms']}ms)"
                    )
                if shot:
                    msg += f"\nScreenshot: {shot}"
                _emit(ctx, res, msg)
                return
            msg = (
                f"Timed out waiting for stability after {ws.get('elapsed_ms', res.get('elapsed_ms'))}ms "
                f"(frames={ws.get('frames_checked')}, final_mad={ws.get('final_mad')}, source={ws.get('source')})"
            )
            _emit(ctx, res, msg)
            raise click.exceptions.Exit(1)

        res = action_wait(
            _device(ctx),
            backend_pref=ctx.obj["backend"],
            wda_url=ctx.obj["wda_url"],
            label=eff_label,
            identifier=identifier,
            gone=gone,
            timeout=timeout,
            interval=interval,
            timeout_scale=ctx.obj["timeout_scale"],
        )
        _emit(ctx, res, f"Condition met after {res['polls']} polls ({res['elapsed_ms']}ms)")
    except (DeviceError, BackendError, ValueError) as exc:
        _fail(ctx, exc, code=getattr(exc, "code", None))


@cli.command("snap")
@click.option("--som", is_flag=True, help="Overlay numbered #N Set-of-Mark bounding boxes.")
@click.option("-o", "--out", "--output", "out_path", default=None, help="Destination JPEG path.")
@click.option(
    "--preset",
    type=click.Choice(list(SNAP_PRESETS.keys()), case_sensitive=False),
    default=None,
    help="Compression preset: standard (1080/72), fast (720/70), agent (540/60).",
)
@click.option("--max-width", type=int, default=None, help="Maximum output image width in pixels (default: 1080).")
@click.option("--quality", type=int, default=None, help="JPEG compression quality (1-95, default: 72).")
@click.pass_context
def cmd_snap(
    ctx: click.Context,
    som: bool,
    out_path: str | None,
    preset: str | None,
    max_width: int | None,
    quality: int | None,
) -> None:
    """Capture a lightweight JPEG screenshot (optionally with Set-of-Mark overlays)."""
    try:
        eff_max_width, eff_quality = resolve_snap_options(
            preset=preset,
            max_width=max_width,
            quality=quality,
            default_width=1080,
            default_quality=72,
        )
        res = action_snap(
            _device(ctx),
            backend_pref=ctx.obj["backend"],
            wda_url=ctx.obj["wda_url"],
            som=som,
            out_path=out_path,
            max_width=eff_max_width,
            quality=eff_quality,
        )
        extra = f", {res['marks']} marks" if res.get("som") and "marks" in res else ""
        via_parts: list[str] = []
        if res.get("screenshot_via"):
            via_parts.append(f"via={res['screenshot_via']}")
        if res.get("screenshot_reason"):
            via_parts.append(f"reason={res['screenshot_reason']}")
        if res.get("frame_id"):
            via_parts.append(f"frame_id={res['frame_id']}")
        via = f", {', '.join(via_parts)}" if via_parts else ""
        ss = res.get("screen_size")
        if (
            isinstance(ss, (list, tuple))
            and len(ss) == 2
            and ss[0]
            and ss[1]
            and res.get("width")
            and res.get("height")
        ):
            space_hint = (
                f" ({res['width']}x{res['height']} capture px; "
                f"device={int(ss[0])}x{int(ss[1])} pt — use --space capture for image pixel coords)"
            )
            msg = f"{res['path']} ({res['width']}x{res['height']}, {res['bytes']} bytes{extra}{via}, {res['elapsed_ms']}ms){space_hint}"
        else:
            msg = f"{res['path']} ({res['width']}x{res['height']}, {res['bytes']} bytes{extra}{via}, {res['elapsed_ms']}ms)"
        if res.get("warning"):
            msg += f"\nWarning: {res['warning']}"
        _emit(ctx, res, msg)
    except (DeviceError, BackendError, ValueError) as exc:
        _fail(ctx, exc, code=getattr(exc, "code", None))


@cli.command("state")
@click.pass_context
def cmd_state(ctx: click.Context) -> None:
    """Inspect active backend, screen dimensions, foreground app, and debug bridge status."""
    try:
        res = action_state(
            _device(ctx),
            backend_pref=ctx.obj["backend"],
            wda_url=ctx.obj["wda_url"],
            bridge_port=ctx.obj["bridge_port"],
        )
        lines = [
            f"Device : {res['name']} ({res['udid']}, {res['kind']})",
            f"Backend: {res['backend']} ({res.get('tier', '')})",
            f"Screen : {res['screen']['width']}x{res['screen']['height']} pt",
        ]
        if res.get("active_app"):
            app = res["active_app"]
            lines.append(f"App    : {app.get('name') or app.get('bundle_id')} ({app.get('bundle_id')})")
        if "locked" in res:
            lines.append(f"Locked : {res['locked']}")
        br = res.get("bridge") or {}
        lines.append(f"Bridge : {'reachable' if br.get('reachable') else 'not running'} (127.0.0.1:{br.get('port')})")
        _emit(ctx, res, "\n".join(lines))
    except (DeviceError, BackendError) as exc:
        _fail(ctx, exc, code=getattr(exc, "code", None))


@cli.command("verify")
@click.option("--bundle-id", required=True, help="Target app bundle ID to verify.")
@click.option("--since-state", default=None, help="Optional state token (`st_...`) from earlier `tree`/`observe` as crash/PID baseline.")
@click.option("--label", "--text", "label", default=None, help="Optional UI element label/text that must be present.")
@click.option("--id", "identifier", default=None, help="Optional UI element accessibilityIdentifier that must be present.")
@click.pass_context
def cmd_verify(
    ctx: click.Context,
    bundle_id: str,
    since_state: str | None,
    label: str | None,
    identifier: str | None,
) -> None:
    """Run four-dimensional Evidence Gate verification (UI, Process/Crash, Visual, Verdict)."""
    try:
        res = action_verify(
            _device(ctx),
            bundle_id=bundle_id,
            since_state=since_state,
            label=label,
            identifier=identifier,
            backend_pref=ctx.obj["backend"],
            wda_url=ctx.obj["wda_url"],
        )
        set_last_cmd_outcome(res)
        ui = res.get("ui_verified") or {}
        proc = res.get("process_health") or {}
        vis = res.get("visual_health") or {}
        verdict_tag = "PASS" if res.get("ok") else "FAIL"
        lines = [
            f"VERDICT: {verdict_tag} ({res['bundle_id']}, {res.get('elapsed_ms', 0)}ms)",
            (
                f"UI     : {'OK' if ui.get('ok') else 'FAIL'} "
                f"(fg={ui.get('fg_bundle_id')}, elements={ui.get('element_count', 0)}"
                + (
                    f", found={ui.get('element_found')}"
                    if "element_found" in ui
                    else ""
                )
                + ")"
            ),
            (
                f"Process: {'OK' if proc.get('ok') else 'FAIL'} "
                f"(exec={proc.get('executable')}, pid={proc.get('init_pid')}->{proc.get('final_pid')}, "
                f"cold_started={proc.get('cold_started')}, pid_restarted={proc.get('pid_restarted')}, "
                f"new_crashes={proc.get('new_crash_count', 0)})"
            ),
            (
                f"Visual : {'OK' if vis.get('ok') else 'FAIL'} "
                f"(has_analysis={vis.get('has_analysis')}, black={vis.get('black_frame_count', 0)}, "
                f"white={vis.get('white_frame_count', 0)}, flashes={vis.get('flash_count', 0)})"
            ),
        ]
        reasons = res.get("reasons") or []
        if reasons:
            lines.append("Reasons:")
            for r in reasons:
                lines.append(f"  - {r}")
        _emit(ctx, res, "\n".join(lines))
        if not res.get("ok"):
            raise click.exceptions.Exit(1)
    except click.exceptions.Exit:
        raise
    except (DeviceError, BackendError, ValueError) as exc:
        _fail(ctx, exc, code=getattr(exc, "code", None))


@cli.command("syslog")
@click.option("--process", default=None, help="Filter logs by process name (shorthand for process == \"...\").")
@click.option("--bundle-id", default=None, help="Filter logs by app bundle ID (resolves executable name automatically).")
@click.option("--predicate", default=None, help="Unified log predicate (Simulator) or substring match (physical).")
@click.option("--last", default="30s", help="Simulator lookback window (e.g. 30s, 2m).")
@click.option("--duration", type=float, default=3.0, help="Physical live-stream capture duration in seconds.")
@click.option("--lines", type=int, default=80, help="Maximum trailing lines to print.")
@click.pass_context
def cmd_syslog(
    ctx: click.Context,
    process: str | None,
    bundle_id: str | None,
    predicate: str | None,
    last: str,
    duration: float,
    lines: int,
) -> None:
    """Show recent iOS unified logs (Simulator lookback or physical bounded live stream)."""
    try:
        res = action_syslog(
            _device(ctx),
            predicate=predicate,
            process=process,
            bundle_id=bundle_id,
            last=last,
            lines=lines,
            duration=duration,
        )
        log_lines = res.get("lines") or []
        if res.get("resolved_process"):
            header = (
                f"# syslog bundle_id={res.get('bundle_id') or bundle_id} "
                f"-> process={res['resolved_process']} ({len(log_lines)} lines)"
            )
            text = "\n".join([header, *log_lines])
        else:
            text = "\n".join(log_lines)
        _emit(ctx, res, text)
    except (DeviceError, BackendError) as exc:
        _fail(ctx, exc, code=getattr(exc, "code", None))


# ---------------------------------------------------------------------------
# Physical Device Crash Logs & WDA Lifecycle (`iap crash`, `iap wda`)
# ---------------------------------------------------------------------------

@cli.group("crash")
def grp_crash() -> None:
    """Inspect Simulator and physical iOS crash reports and distinguish real crashes from Jetsam OOM."""


@grp_crash.command("ls")
@click.option("--limit", type=int, default=20, help="Maximum reports to list.")
@click.option("--process", default=None, help="Filter crash filenames by process/app name.")
@click.pass_context
def cmd_crash_ls(ctx: click.Context, limit: int, process: str | None) -> None:
    """List recent crash / Jetsam reports on a Simulator or physical iPhone."""
    try:
        res = action_crash_list(_device(ctx), limit=limit, process=process)
        items = res["crashes"]
        if not items:
            text = "No matching crash reports found."
        else:
            lines = [f"# {len(items)} recent crash/Jetsam reports"]
            for c in items:
                lines.append(f"[{c['kind']:10s}] {c['path']}")
            text = "\n".join(lines)
        _emit(ctx, res, text)
    except (DeviceError, BackendError) as exc:
        _fail(ctx, exc)


@grp_crash.command("latest")
@click.option("--process", default=None, help="Filter by process/app name.")
@click.option("--lines", type=int, default=45, help="Maximum excerpt lines to show.")
@click.pass_context
def cmd_crash_latest(ctx: click.Context, process: str | None, lines: int) -> None:
    """Pull and summarize the newest crash or Jetsam OOM report."""
    try:
        res = action_crash_latest(_device(ctx), process=process, max_lines=lines)
        if not res.get("found"):
            _emit(ctx, res, res.get("message", "No crash reports found."))
            return
        header = [
            f"File     : {res['file']['path']}",
            f"Kind     : {res['kind']} ({'Jetsam OOM' if res.get('is_jetsam_oom') else 'App Crash'})",
        ]
        if res.get("process"):
            header.append(f"Process  : {res['process']}")
        if res.get("exception"):
            header.append(f"Exception: {res['exception']}")
        header.append("-" * 40)
        header.append(res.get("excerpt", ""))
        _emit(ctx, res, "\n".join(header))
    except (DeviceError, BackendError) as exc:
        _fail(ctx, exc)


@cli.group("wda")
def grp_wda() -> None:
    """Manage physical-device WebDriverAgent lifecycle (`start`, `restart`, `stop`, `status`)."""


@grp_wda.command("start")
@click.option("--bundle-id", default=None, help="WDA runner bundle ID (auto-discovered if omitted).")
@click.option("--port", type=str, default="8100", help="Local forwarded port or 'auto' for non-colliding allocation (default: 8100).")
@click.option("--mjpeg-port", type=int, default=None, help="Local forwarded port for WDA MJPEG stream 9100 (default: 9100).")
@click.option("--timeout", type=float, default=25.0, help="Seconds to wait for WDA `/status`.")
@click.pass_context
def cmd_wda_start(
    ctx: click.Context,
    bundle_id: str | None,
    port: str,
    mjpeg_port: int | None,
    timeout: float,
) -> None:
    """Clean stale WDA processes, launch installed WDA, and start USB port forwarding (8100 + 9100)."""
    try:
        parsed_port = _parse_wda_port(port)
        kwargs: dict[str, Any] = {"bundle_id": bundle_id, "port": parsed_port, "timeout": timeout}
        if mjpeg_port is not None:
            kwargs["mjpeg_port"] = mjpeg_port
        res = wda_start(_device(ctx), **kwargs)
        mjpeg_str = f", mjpeg=127.0.0.1:{res['mjpeg_port']}" if res.get("mjpeg_port") else ""
        if res.get("already_running"):
            msg = f"WDA already running on http://127.0.0.1:{res['port']}{mjpeg_str}"
        else:
            msg = (
                f"WDA started on http://127.0.0.1:{res['port']} ({res['bundle_id']}, "
                f"xcuitest_pid={res['xcuitest_pid']}, forward_pid={res['forward_pid']}{mjpeg_str}, {res['elapsed_ms']}ms)"
            )
        _emit(ctx, res, msg)
    except (DeviceError, BackendError) as exc:
        _fail(ctx, exc)


@grp_wda.command("restart")
@click.option("--bundle-id", default=None, help="WDA runner bundle ID (auto-discovered if omitted).")
@click.option("--port", type=str, default="8100", help="Local forwarded port or 'auto' for non-colliding allocation (default: 8100).")
@click.option("--mjpeg-port", type=int, default=None, help="Local forwarded port for WDA MJPEG stream 9100 (default: 9100).")
@click.option("--timeout", type=float, default=25.0, help="Seconds to wait for WDA `/status`.")
@click.pass_context
def cmd_wda_restart(
    ctx: click.Context,
    bundle_id: str | None,
    port: str,
    mjpeg_port: int | None,
    timeout: float,
) -> None:
    """Stop stale WDA + forwarders and launch a fresh WDA session."""
    try:
        parsed_port = _parse_wda_port(port)
        kwargs: dict[str, Any] = {"bundle_id": bundle_id, "port": parsed_port, "timeout": timeout}
        if mjpeg_port is not None:
            kwargs["mjpeg_port"] = mjpeg_port
        res = wda_restart(_device(ctx), **kwargs)
        extras: list[str] = []
        if res.get("mjpeg_port"):
            extras.append(f"mjpeg=127.0.0.1:{res['mjpeg_port']}")
        if res.get("devicectl_terminated_pids"):
            extras.append(f"devicectl_terminated={res['devicectl_terminated_pids']}")
        if res.get("device_pkill_ok") is False:
            extras.append("device_pkill=False")
        extra_str = f", {', '.join(extras)}" if extras else ""
        msg = (
            f"WDA restarted on http://127.0.0.1:{res['port']} ({res.get('bundle_id')}, "
            f"xcuitest_pid={res.get('xcuitest_pid')}, forward_pid={res.get('forward_pid')}{extra_str})"
        )
        _emit(ctx, res, msg)
    except (DeviceError, BackendError) as exc:
        _fail(ctx, exc, code=getattr(exc, "code", None))


@grp_wda.command("stop")
@click.option("--port", type=int, default=8100, help="Local forwarded port (default: 8100).")
@click.pass_context
def cmd_wda_stop(ctx: click.Context, port: int) -> None:
    """Stop managed WDA runner, USB forwarder, and lingering on-device WDA processes."""
    try:
        res = wda_stop(_device(ctx), port=port)
        parts = [f"killed_local={res['killed_local_pids']}", f"device_pkill={res['device_pkill_ok']}"]
        if res.get("devicectl_terminated_pids"):
            parts.append(f"devicectl_terminated={res['devicectl_terminated_pids']}")
        elif res.get("device_pkill_ok") is False:
            err = res.get("device_pkill_error")
            parts.append(f"pkill_warn={err}" if err else "pkill_warn=unverified")
        _emit(ctx, res, f"WDA stopped ({', '.join(parts)})")
    except (DeviceError, BackendError) as exc:
        _fail(ctx, exc, code=getattr(exc, "code", None))


@grp_wda.command("status")
@click.option("--port", type=int, default=8100, help="Local forwarded port (default: 8100).")
@click.option("--mjpeg-port", type=int, default=None, help="Local forwarded MJPEG port to report.")
@click.option("--check", is_flag=True, default=False, help="Exit with code 1 if WDA is not reachable.")
@click.pass_context
def cmd_wda_status(ctx: click.Context, port: int, mjpeg_port: int | None, check: bool) -> None:
    """Check managed WDA PIDs and `/status` reachability."""
    try:
        kwargs: dict[str, Any] = {"port": port}
        if mjpeg_port is not None:
            kwargs["mjpeg_port"] = mjpeg_port
        res = wda_status(_device(ctx), **kwargs)
        mjpeg_info = ""
        if res.get("mjpeg_port") is not None:
            mjpeg_info = f", mjpeg_port={res['mjpeg_port']}, mjpeg_forward_alive={res.get('mjpeg_forward_alive')}"
        if res.get("reachable"):
            msg = (
                f"WDA reachable on http://127.0.0.1:{res['port']} "
                f"(xcuitest_alive={res['xcuitest_alive']}, forward_alive={res['forward_alive']}{mjpeg_info})"
            )
        else:
            msg = (
                f"WDA stopped / unreachable on http://127.0.0.1:{res['port']} "
                f"(xcuitest_alive={res['xcuitest_alive']}, forward_alive={res['forward_alive']}{mjpeg_info})"
            )
        _emit(ctx, res, msg)
        if check and not res.get("reachable"):
            raise click.exceptions.Exit(1)
    except (DeviceError, BackendError) as exc:
        _fail(ctx, exc, code=getattr(exc, "code", None))


# ---------------------------------------------------------------------------
# White-box `#if DEBUG` AIDebugBridge subcommands
# ---------------------------------------------------------------------------

@cli.group("bridge")
def grp_bridge() -> None:
    """Interact with an app's optional `#if DEBUG` AIDebugBridge (localhost:18282)."""


@grp_bridge.command("ping")
@click.pass_context
def cmd_bridge_ping(ctx: click.Context) -> None:
    """Check whether the in-app `#if DEBUG` bridge is reachable."""
    try:
        res = _bridge_client(ctx).ping()
        _handle_blocked_or_failed(ctx, res)
        _emit(ctx, res, f"Bridge OK ({res['elapsed_ms']}ms): {json.dumps(res['data'], ensure_ascii=False)}")
    except BridgeError as exc:
        _fail(ctx, exc)


@grp_bridge.command("state")
@click.pass_context
def cmd_bridge_state(ctx: click.Context) -> None:
    """Fetch structured JSON app state from `/debug/state` (~10ms)."""
    try:
        res = _bridge_client(ctx).state()
        _handle_blocked_or_failed(ctx, res)
        _emit(ctx, res, json.dumps(res["data"], ensure_ascii=False, indent=2))
    except BridgeError as exc:
        _fail(ctx, exc)


@grp_bridge.command("route")
@click.argument("path")
@click.option("-p", "--param", "params", multiple=True, help="Extra query param in key=value format.")
@click.pass_context
def cmd_bridge_route(ctx: click.Context, path: str, params: tuple[str, ...]) -> None:
    """Jump directly to an in-app screen/route via `/debug/route`."""
    try:
        dev: Any = None
        try:
            dev = _device(ctx)
        except DeviceError:
            dev = None
        blocked = check_bridge_policy(
            dev,
            "bridge_route",
            backend_pref=ctx.obj["backend"],
            wda_url=ctx.obj["wda_url"],
        )
        if blocked is not None:
            _handle_blocked_or_failed(ctx, blocked)
        parsed: dict[str, str] = {}
        for item in params:
            if "=" not in item:
                raise ValueError(f"Invalid --param '{item}'. Expected key=value.")
            k, v = item.split("=", 1)
            parsed[k] = v
        res = _bridge_client(ctx).route(path, params=parsed or None)
        _handle_blocked_or_failed(ctx, res)
        _emit(ctx, res, f"Routed to '{path}' ({res['elapsed_ms']}ms): {json.dumps(res['data'], ensure_ascii=False)}")
    except (BridgeError, ValueError) as exc:
        _fail(ctx, exc)


@grp_bridge.command("reset")
@click.pass_context
def cmd_bridge_reset(ctx: click.Context) -> None:
    """Reset app state via `/debug/reset`."""
    try:
        dev: Any = None
        try:
            dev = _device(ctx)
        except DeviceError:
            dev = None
        blocked = check_bridge_policy(
            dev,
            "bridge_reset",
            backend_pref=ctx.obj["backend"],
            wda_url=ctx.obj["wda_url"],
        )
        if blocked is not None:
            _handle_blocked_or_failed(ctx, blocked)
        res = _bridge_client(ctx).reset()
        _handle_blocked_or_failed(ctx, res)
        _emit(ctx, res, f"Reset OK ({res['elapsed_ms']}ms): {json.dumps(res['data'], ensure_ascii=False)}")
    except BridgeError as exc:
        _fail(ctx, exc)


@grp_bridge.command("call")
@click.argument("path")
@click.option("-X", "--method", default="GET", help="HTTP method (GET or POST).")
@click.option("--body", default=None, help="Optional JSON request body.")
@click.pass_context
def cmd_bridge_call(ctx: click.Context, path: str, method: str, body: str | None) -> None:
    """Call a custom debug bridge endpoint (e.g. `/debug/countries?search=Japan`)."""
    try:
        dev: Any = None
        try:
            dev = _device(ctx)
        except DeviceError:
            dev = None
        blocked = check_bridge_policy(
            dev,
            "bridge_call",
            method=method,
            path=path,
            backend_pref=ctx.obj["backend"],
            wda_url=ctx.obj["wda_url"],
        )
        if blocked is not None:
            _handle_blocked_or_failed(ctx, blocked)
        body_obj = json.loads(body) if body else None
        res = _bridge_client(ctx).call(path, method=method, body=body_obj)
        _handle_blocked_or_failed(ctx, res)
        _emit(ctx, res, json.dumps(res["data"], ensure_ascii=False, indent=2))
    except (BridgeError, json.JSONDecodeError) as exc:
        _fail(ctx, exc)


# ---------------------------------------------------------------------------
# Simulator lifecycle & sandbox utilities (`iap sim ...`)
# ---------------------------------------------------------------------------

@cli.group("sim")
def grp_sim() -> None:
    """Manage iOS Simulators (`boot`, `shutdown`, `terminate`, `privacy`, `container`)."""


@grp_sim.command("boot")
@click.argument("target", required=False, default=None)
@click.pass_context
def cmd_sim_boot(ctx: click.Context, target: str | None) -> None:
    """Boot a simulator by UDID/name (or the first available iPhone simulator)."""
    try:
        dev = sim_boot(target or ctx.obj["udid"])
        _emit(ctx, {"ok": True, "device": dev.to_dict()}, f"Booted {dev.name} ({dev.udid}, {dev.os_version})")
    except DeviceError as exc:
        _fail(ctx, exc)


@grp_sim.command("shutdown")
@click.argument("target", required=False, default=None)
@click.pass_context
def cmd_sim_shutdown(ctx: click.Context, target: str | None) -> None:
    """Shut down a running simulator."""
    try:
        udid = target or ctx.obj["udid"] or resolve_device(None).udid
        res = sim_shutdown(udid)
        _emit(ctx, res, f"Shut down simulator {udid}")
    except DeviceError as exc:
        _fail(ctx, exc)


@grp_sim.command("terminate")
@click.argument("bundle_id")
@click.pass_context
def cmd_sim_terminate(ctx: click.Context, bundle_id: str) -> None:
    """Force-stop an app running in a Simulator."""
    try:
        dev = _device(ctx)
        blocked = check_terminate_policy(dev, bundle_id, action_name="terminate")
        if blocked is not None:
            _handle_blocked_or_failed(ctx, blocked)
        res = sim_terminate(dev.udid, bundle_id)
        _handle_blocked_or_failed(ctx, res)
        _emit(ctx, res, f"Terminated {bundle_id} on {dev.name}")
    except DeviceError as exc:
        _fail(ctx, exc)


@grp_sim.command("privacy")
@click.argument("action", type=click.Choice(["grant", "revoke", "reset"]))
@click.argument("service")
@click.argument("bundle_id")
@click.pass_context
def cmd_sim_privacy(ctx: click.Context, action: str, service: str, bundle_id: str) -> None:
    """Grant, revoke, or reset Simulator privacy permissions (e.g. photos, location, all)."""
    try:
        dev = _device(ctx)
        res = sim_privacy(dev.udid, action, service, bundle_id)
        _emit(ctx, res, f"Privacy {action} '{service}' for {bundle_id} on {dev.name}")
    except DeviceError as exc:
        _fail(ctx, exc)


@grp_sim.command("container")
@click.argument("bundle_id")
@click.option("--type", "container_type", default="data", help="Container type: data, app, groups (default: data).")
@click.pass_context
def cmd_sim_container(ctx: click.Context, bundle_id: str, container_type: str) -> None:
    """Print the local macOS filesystem path of a Simulator app's sandbox container."""
    try:
        dev = _device(ctx)
        path = sim_get_app_container(dev.udid, bundle_id, container=container_type)
        _emit(ctx, {"ok": True, "udid": dev.udid, "bundle_id": bundle_id, "path": path}, path)
    except DeviceError as exc:
        _fail(ctx, exc)


# ---------------------------------------------------------------------------
# Batch & Daemon
# ---------------------------------------------------------------------------

@cli.command("batch")
@click.option("-c", "--commands", "commands_text", default=None, help="Semicolon-separated commands to run.")
@click.option("-f", "--file", "file_path", default=None, help="Script/JSON file path (or '-' for stdin).")
@click.option("--continue-on-error", is_flag=True, help="Keep executing subsequent steps after an error.")
@click.option("--step-json", is_flag=True, help="Capture each step's structured JSON output.")
@click.option("--verify-app", default=None, help="Run post-batch 4-dimensional verification (`iap verify`) for this bundle ID.")
@click.option("--verify-label", default=None, help="Optional UI element label/text required by `--verify-app`.")
@click.option("--verify-id", default=None, help="Optional accessibilityIdentifier required by `--verify-app`.")
@click.pass_context
def cmd_batch(
    ctx: click.Context,
    commands_text: str | None,
    file_path: str | None,
    continue_on_error: bool,
    step_json: bool,
    verify_app: str | None,
    verify_label: str | None,
    verify_id: str | None,
) -> None:
    """Run multiple `iap` commands in a single process sharing warm backend sessions."""
    try:
        steps = parse_batch_steps(commands_text=commands_text, file_path=file_path)
        batch_kwargs: dict[str, Any] = {
            "steps": steps,
            "udid": ctx.obj["udid"],
            "backend": ctx.obj["backend"],
            "wda_url": ctx.obj["wda_url"],
            "bridge_port": ctx.obj["bridge_port"],
            "timeout_scale": ctx.obj["timeout_scale"],
            "continue_on_error": continue_on_error,
            "step_json": step_json,
            "session": ctx.obj.get("session"),
        }
        if verify_app is not None:
            batch_kwargs["verify_app"] = verify_app
            batch_kwargs["verify_label"] = verify_label
            batch_kwargs["verify_id"] = verify_id
        res = run_batch(cli, **batch_kwargs)
        lines = [
            f"Batch: {res['steps_passed']}/{res['steps_total']} passed in {res['elapsed_ms']}ms"
        ]
        for r in res["results"]:
            badge = "OK  " if r["ok"] else "FAIL"
            detail = r.get("output") or r.get("error") or ""
            first = detail.splitlines()[0] if detail else ""
            shot = r.get("screenshot")
            if shot and shot not in first:
                first = f"{first} [screenshot: {shot}]".strip()
            lines.append(f"  [{r['step']}] {badge} {' '.join(r['cmd'])} ({r['elapsed_ms']}ms) {first}".rstrip())
        shots = res.get("screenshots") or []
        if shots:
            lines.append(f"Screenshots ({len(shots)}): {', '.join(shots)}")
        ver = res.get("verification")
        if isinstance(ver, dict):
            ver_tag = "PASS" if ver.get("ok") else "FAIL"
            v_proc = ver.get("process_health") or {}
            lines.append(
                f"Verification: {ver_tag} ({ver.get('bundle_id')}, "
                f"pid={v_proc.get('init_pid')}->{v_proc.get('final_pid')}, "
                f"new_crashes={v_proc.get('new_crash_count', 0)})"
            )
            for reason in ver.get("reasons") or []:
                lines.append(f"  - {reason}")
        _emit(ctx, res, "\n".join(lines))
        if not res["ok"]:
            raise click.exceptions.Exit(1)
    except click.exceptions.Exit:
        raise
    except (DeviceError, BackendError, ValueError, json.JSONDecodeError) as exc:
        _fail(ctx, exc, code=getattr(exc, "code", None))


@cli.group("record")
def grp_record() -> None:
    """Record screen video (`start`, `stop`, `status`) and run 0-Token temporal anomaly analysis (`analyze`)."""


@grp_record.command("start")
@click.option("-o", "--out", "--output", "out_path", default=None, help="Destination MP4 file path.")
@click.option("--max-size", type=int, default=540, help="Maximum video width in pixels (default: 540).")
@click.option("--fps", type=int, default=20, help="Target recording framerate (default: 20).")
@click.option("--analyze/--no-analyze", default=True, help="Run live/post 0-Token temporal anomaly analysis (default: on).")
@click.option("--annotate/--no-annotate", default=False, help="Capture action overlays and burn annotations into MP4 on stop.")
@click.option("--mjpeg-url", default=None, help="Override WDA MJPEG URL for fallback recording.")
@click.pass_context
def cmd_record_start(
    ctx: click.Context,
    out_path: str | None,
    max_size: int,
    fps: int,
    analyze: bool,
    annotate: bool,
    mjpeg_url: str | None,
) -> None:
    """Start recording the target device (uses daemon stream tee when active, else mjpeg_direct / simctl)."""
    try:
        dev = _device(ctx)
        eff_session = ctx.obj.get("session") or current_session()
        res = action_record_start(
            dev,
            out_path=out_path,
            max_size=max_size,
            fps=fps,
            analyze=analyze,
            annotate=annotate,
            mjpeg_url=mjpeg_url,
            session=eff_session or None,
            record_manager=get_record_manager(),
        )
        ann_str = ", annotate=True" if res.get("annotate") else ""
        msg = (
            f"Recording started on {dev.udid} -> {res['path']} "
            f"(mode={res['mode']}, fps={res['fps']}, max_size={res['max_size']}, pid={res.get('pid')}{ann_str})"
        )
        _emit(ctx, res, msg)
    except (DeviceError, BackendError, RuntimeError, ValueError) as exc:
        _fail(ctx, exc, code=getattr(exc, "code", None))


@grp_record.command("stop")
@click.option("--analyze/--no-analyze", default=None, help="Override whether to run temporal anomaly analysis on stop.")
@click.pass_context
def cmd_record_stop(ctx: click.Context, analyze: bool | None) -> None:
    """Stop active recording, finalize MP4 moov atom, and return optional temporal anomaly/annotation summary."""
    try:
        dev = _device(ctx)
        eff_session = ctx.obj.get("session") or current_session()
        as_json = bool(ctx.obj.get("json_output"))

        def _fmt_stop(result: dict[str, Any]) -> str:
            if as_json:
                return json.dumps(result, ensure_ascii=False, indent=2) + "\n"
            return format_record_stop_text(result) + "\n"

        res = action_record_stop(
            dev,
            analyze=analyze,
            session=eff_session or None,
            record_manager=get_record_manager(),
            json_output=as_json,
            format_result=_fmt_stop,
        )
        if not res.get("_annotation_deferred"):
            _emit(ctx, res, format_record_stop_text(res))
    except (DeviceError, BackendError, RuntimeError, ValueError) as exc:
        _fail(ctx, exc, code=getattr(exc, "code", None))


@grp_record.command("status")
@click.pass_context
def cmd_record_status(ctx: click.Context) -> None:
    """Check whether a recording is currently active for the target device."""
    try:
        dev = _device(ctx)
        eff_session = ctx.obj.get("session") or current_session()
        if eff_session:
            res = get_record_manager().status(dev.udid, session=eff_session)
        else:
            res = get_record_manager().status(dev.udid)
        if res.get("recording"):
            msg = (
                f"Recording active on {dev.udid}: {res.get('path')} "
                f"(mode={res.get('mode')}, pid={res.get('pid')}, {res.get('duration_ms')}ms)"
            )
        else:
            msg = f"No active recording on {dev.udid}"
        _emit(ctx, res, msg)
    except (DeviceError, BackendError, RuntimeError) as exc:
        _fail(ctx, exc, code=getattr(exc, "code", None))


@grp_record.command("analyze")
@click.argument("video_path")
@click.option("--transition-threshold", type=float, default=8.0, help="MAD threshold for scene transition rising edges (default: 8.0).")
@click.option("--flash-return-threshold", type=float, default=2.0, help="Max MAD(i-2, i) for single-frame flash return (default: 2.0).")
@click.option("--flash-jump-threshold", type=float, default=12.0, help="Min MAD(i-1, i) for single-frame flash jump (default: 12.0).")
@click.pass_context
def cmd_record_analyze(
    ctx: click.Context,
    video_path: str,
    transition_threshold: float,
    flash_return_threshold: float,
    flash_jump_threshold: float,
) -> None:
    """Run 0-Token 48x48 grayscale temporal anomaly analysis on an existing MP4 recording."""
    try:
        resolved_udid = ""
        try:
            resolved_udid = _device(ctx).udid
        except DeviceError:
            resolved_udid = (ctx.obj.get("udid") or "").strip()
        eff_session = ctx.obj.get("session") or current_session() or ""
        mgr = get_record_manager()
        analyze_fn = getattr(mgr, "analyze_recording", None)
        if callable(analyze_fn):
            res = analyze_fn(
                video_path,
                udid=resolved_udid,
                session=eff_session,
                transition_threshold=transition_threshold,
                flash_return_threshold=flash_return_threshold,
                flash_jump_threshold=flash_jump_threshold,
            )
        else:
            res = analyze_video_file(
                video_path,
                transition_threshold=transition_threshold,
                flash_return_threshold=flash_return_threshold,
                flash_jump_threshold=flash_jump_threshold,
            )
        msg = (
            f"Analyzed {res['path']} ({res['frames_analyzed']} frames, {res['duration_ms']}ms, "
            f"fps={res['effective_fps']}, elapsed={res['analyze_elapsed_ms']}ms): "
            f"transitions={res['transitions_count']}, flashes={res['flash_count']}, "
            f"black={res['black_frame_count']}, white={res['white_frame_count']}, "
            f"anomalies={res['anomalies_detected']}"
        )
        _emit(ctx, res, msg)
    except (FileNotFoundError, RuntimeError, ValueError) as exc:
        _fail(ctx, exc, code=getattr(exc, "code", None))


@cli.group("daemon")
def grp_daemon() -> None:
    """Manage the local Unix-socket daemon (keeps `axe serve`, WDA sessions, and live MJPEG streams warm)."""


@grp_daemon.command("start")
@click.option("--idle-timeout", type=int, default=DEFAULT_IDLE_TIMEOUT, help="Idle auto-exit timeout in seconds.")
@click.option("--foreground", is_flag=True, help="Run in foreground instead of detaching.")
@click.option("--stream", is_flag=True, help="Also start the background low-overhead MJPEG/Simulator frame stream.")
@click.option("--stream-max-size", type=int, default=540, help="Maximum stream frame width in pixels (default: 540).")
@click.option("--stream-fps", type=int, default=15, help="Target stream FPS (default: 15).")
@click.option("--mjpeg-url", default=None, help="Optional explicit WDA MJPEG URL (default: auto from WDA state / port 9100).")
@click.option(
    "--policy",
    type=click.Path(exists=True, dir_okay=False),
    default=None,
    help="Path to immutable host-side safety policy JSON file.",
)
@click.pass_context
def cmd_daemon_start(
    ctx: click.Context,
    idle_timeout: int,
    foreground: bool,
    stream: bool,
    stream_max_size: int,
    stream_fps: int,
    mjpeg_url: str | None,
    policy: str | None,
) -> None:
    """Start the local Unix-socket daemon."""
    try:
        start_kwargs: dict[str, Any] = {"idle_timeout": idle_timeout, "foreground": foreground}
        if ctx.obj.get("session"):
            start_kwargs["session"] = ctx.obj["session"]
        if policy is not None:
            start_kwargs["policy_path"] = policy
        if stream:
            start_kwargs["stream"] = True
            start_kwargs["stream_max_size"] = stream_max_size
            start_kwargs["stream_fps"] = stream_fps
            if ctx.obj.get("udid"):
                start_kwargs["udid"] = ctx.obj["udid"]
            if mjpeg_url:
                start_kwargs["mjpeg_url"] = mjpeg_url
        res = start_daemon(**start_kwargs)
        _handle_blocked_or_failed(ctx, res)
        status = "already running" if res.get("already_running") else "started"
        extras: list[str] = []
        if res.get("streams"):
            extras.append(f"streams={len(res.get('streams') or {})}")
        if res.get("policy_active") and res.get("policy_hash"):
            extras.append(f"policy={str(res['policy_hash'])[:8]}")
        extra = f", {', '.join(extras)}" if extras else ""
        msg = f"Daemon {status} (pid={res.get('pid')}, socket={res['socket']}{extra})"
        _emit(ctx, res, msg)
    except click.exceptions.Exit:
        raise
    except Exception as exc:
        _fail(ctx, exc)


@grp_daemon.group("stream")
def grp_daemon_stream() -> None:
    """Manage background frame streams inside the running `iap daemon`."""


@grp_daemon_stream.command("start")
@click.option("--mjpeg-url", default=None, help="Override WDA MJPEG URL (default: http://127.0.0.1:9100/).")
@click.option("--max-size", type=int, default=540, help="Maximum frame width in pixels (default: 540).")
@click.option("--fps", type=int, default=15, help="Target stream FPS (default: 15).")
@click.pass_context
def cmd_daemon_stream_start(ctx: click.Context, mjpeg_url: str | None, max_size: int, fps: int) -> None:
    """Start a background frame stream for the target device inside the running daemon."""
    try:
        stream_start_kwargs: dict[str, Any] = {
            "udid": ctx.obj.get("udid"),
            "mjpeg_url": mjpeg_url,
            "max_size": max_size,
            "fps": fps,
        }
        if ctx.obj.get("session"):
            stream_start_kwargs["session"] = ctx.obj["session"]
        res = daemon_stream_start(**stream_start_kwargs)
        if not res.get("ok"):
            _fail(ctx, res.get("error", "Failed to start daemon stream"))
        msg = (
            f"Stream {'already running' if res.get('already_running') else 'started'} "
            f"for {res.get('udid')} (mode={res.get('mode')}, fps={res.get('fps')}, max_size={res.get('max_size')})"
        )
        _emit(ctx, res, msg)
    except click.exceptions.Exit:
        raise
    except Exception as exc:
        _fail(ctx, exc)


@grp_daemon_stream.command("stop")
@click.pass_context
def cmd_daemon_stream_stop(ctx: click.Context) -> None:
    """Stop a background frame stream inside the running daemon (or all streams if no -u specified)."""
    try:
        sess = ctx.obj.get("session")
        res = daemon_stream_stop(udid=ctx.obj.get("udid"), session=sess) if sess else daemon_stream_stop(udid=ctx.obj.get("udid"))
        _emit(ctx, res, f"Stream stopped (udid={res.get('udid')}, stopped={res.get('stopped')})")
    except Exception as exc:
        _fail(ctx, exc)


@grp_daemon_stream.command("status")
@click.pass_context
def cmd_daemon_stream_status(ctx: click.Context) -> None:
    """Inspect active background frame streams inside the running daemon."""
    try:
        sess = ctx.obj.get("session")
        res = daemon_stream_status(udid=ctx.obj.get("udid"), session=sess) if sess else daemon_stream_status(udid=ctx.obj.get("udid"))
        if not res.get("daemon_running"):
            msg = "Daemon is not running (no active streams)."
        elif ctx.obj.get("udid"):
            if res.get("running"):
                msg = (
                    f"Stream running for {res.get('udid')} (mode={res.get('mode')}, "
                    f"frames={res.get('frames_received')}, latest_age_ms={res.get('latest_age_ms')})"
                )
            else:
                msg = f"No active stream for {ctx.obj.get('udid')}."
        else:
            streams = res.get("streams") or {}
            if not streams:
                msg = "No active streams in daemon."
            else:
                lines = [f"# {len(streams)} active daemon stream(s)"]
                for u, st in streams.items():
                    lines.append(
                        f"  {u}: mode={st.get('mode')}, frames={st.get('frames_received')}, "
                        f"latest_age_ms={st.get('latest_age_ms')}, reconnects={st.get('reconnects')}"
                    )
                msg = "\n".join(lines)
        _emit(ctx, res, msg)
    except click.exceptions.Exit:
        raise
    except Exception as exc:
        _fail(ctx, exc)


@grp_daemon.command("status")
@click.option("--check", is_flag=True, default=False, help="Exit with code 1 if the daemon is not running.")
@click.pass_context
def cmd_daemon_status(ctx: click.Context, check: bool) -> None:
    """Check whether the local daemon is running."""
    sess = ctx.obj.get("session")
    res = daemon_status(session=sess) if sess else daemon_status()
    if res.get("running"):
        extras: list[str] = []
        streams = res.get("streams") or {}
        recordings = res.get("recordings") or {}
        if streams:
            extras.append(f"streams={len(streams)}")
        if recordings:
            extras.append(f"recordings={len(recordings)}")
        extra_str = f", {', '.join(extras)}" if extras else ""
        msg = (
            f"Daemon running (pid={res.get('pid')}, uptime={res.get('uptime_sec')}s, "
            f"requests={res.get('requests_served')}, cached={res.get('cached_backends')}{extra_str})"
        )
    else:
        msg = f"Daemon stopped (socket={res['socket']})"
    _emit(ctx, res, msg)
    if check and not res.get("running"):
        raise click.exceptions.Exit(1)


@grp_daemon.command("restart")
@click.option("--idle-timeout", type=int, default=DEFAULT_IDLE_TIMEOUT, help="Idle auto-exit timeout in seconds.")
@click.option(
    "--policy",
    type=click.Path(exists=True, dir_okay=False),
    default=None,
    help="Path to immutable host-side safety policy JSON file.",
)
@click.pass_context
def cmd_daemon_restart(ctx: click.Context, idle_timeout: int, policy: str | None) -> None:
    """Restart the local daemon to reset cached `axe serve` / WDA sessions."""
    try:
        restart_kwargs: dict[str, Any] = {"idle_timeout": idle_timeout}
        if ctx.obj.get("session"):
            restart_kwargs["session"] = ctx.obj["session"]
        if policy is not None:
            restart_kwargs["policy_path"] = policy
        res = restart_daemon(**restart_kwargs)
        _handle_blocked_or_failed(ctx, res)
        _emit(ctx, res, f"Daemon restarted (pid={res.get('pid')}, socket={res['socket']})")
    except click.exceptions.Exit:
        raise
    except Exception as exc:
        _fail(ctx, exc)


@grp_daemon.command("reset")
@click.option("--idle-timeout", type=int, default=DEFAULT_IDLE_TIMEOUT, help="Idle auto-exit timeout in seconds.")
@click.option(
    "--policy",
    type=click.Path(exists=True, dir_okay=False),
    default=None,
    help="Path to immutable host-side safety policy JSON file.",
)
@click.pass_context
def cmd_daemon_reset(ctx: click.Context, idle_timeout: int, policy: str | None) -> None:
    """Alias for `iap daemon restart` (recycles cached `axe serve` / WDA sessions)."""
    try:
        restart_kwargs: dict[str, Any] = {"idle_timeout": idle_timeout}
        if ctx.obj.get("session"):
            restart_kwargs["session"] = ctx.obj["session"]
        if policy is not None:
            restart_kwargs["policy_path"] = policy
        res = restart_daemon(**restart_kwargs)
        _handle_blocked_or_failed(ctx, res)
        _emit(ctx, res, f"Daemon reset (pid={res.get('pid')}, socket={res['socket']})")
    except click.exceptions.Exit:
        raise
    except Exception as exc:
        _fail(ctx, exc)


@grp_daemon.command("stop")
@click.pass_context
def cmd_daemon_stop(ctx: click.Context) -> None:
    """Stop the local daemon and cleanly close cached `axe serve` / WDA sessions."""
    sess = ctx.obj.get("session")
    res = stop_daemon(session=sess) if sess else stop_daemon()
    _emit(ctx, res, f"Daemon stopped (socket={res['socket']})")


def main() -> None:
    cli(prog_name="iap")


if __name__ == "__main__":
    main()
