"""Unit tests for v0.6.0 Track C: CLI wiring (Items 1, 3, 4, 5), batch ergonomics (Item 6), and version bump."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

import ios_autopilot
from ios_autopilot.backends import BackendError
from ios_autopilot.batch import parse_batch_steps, run_batch
from ios_autopilot.cli import cli
from ios_autopilot.daemon import _execute_cli_argv
from ios_autopilot.models import DeviceInfo


def _phys_dev() -> DeviceInfo:
    return DeviceInfo(udid="00008110-001234567890001E", name="Test iPhone", kind="physical", state="connected")


def _sim_dev() -> DeviceInfo:
    return DeviceInfo(udid="11111111-2222-3333-4444-555555555555", name="iPhone Sim", kind="simulator", state="booted")


# ---------------------------------------------------------------------------
# Version bump
# ---------------------------------------------------------------------------


def test_version_is_0_7_0() -> None:
    assert ios_autopilot.__version__ == "0.7.1"
    res = CliRunner().invoke(cli, ["--version"])
    assert res.exit_code == 0
    assert "0.7.1" in res.output


# ---------------------------------------------------------------------------
# Item 3: cmd_open (--arg, --args-json, --env-file, merging & validation)
# ---------------------------------------------------------------------------


def test_cmd_open_repeatable_arg_args_json_and_merge_order(monkeypatch: pytest.MonkeyPatch) -> None:
    dev = _phys_dev()
    calls: list[dict[str, Any]] = []

    def fake_open(
        device,
        target,
        backend_pref="auto",
        wda_url=None,
        cold=False,
        restart=False,
        env_vars=None,
        launch_args=None,
    ):
        calls.append({"target": target, "env_vars": env_vars, "launch_args": launch_args, "restart": restart})
        return {
            "ok": True,
            "target": target,
            "backend": "wda",
            "via": "devicectl",
            "restarted": restart,
            "args": launch_args,
        }

    monkeypatch.setattr("ios_autopilot.cli.resolve_device", lambda *a, **kw: dev)
    monkeypatch.setattr("ios_autopilot.cli.action_open", fake_open)
    runner = CliRunner()

    # 1. Repeatable --arg
    r1 = runner.invoke(cli, ["--no-daemon", "open", "com.example.app", "--arg", "-AppleLanguages", "--arg", "(zh-Hans)"])
    assert r1.exit_code == 0, r1.output
    assert calls[-1]["launch_args"] == ["-AppleLanguages", "(zh-Hans)"]
    assert "args=2" in r1.output
    assert "-AppleLanguages" in r1.output

    # 2. --args-json alone (coerces scalars)
    r2 = runner.invoke(cli, ["--no-daemon", "open", "com.example.app", "--args-json", '["--port", 8080, true]'])
    assert r2.exit_code == 0, r2.output
    assert calls[-1]["launch_args"] == ["--port", "8080", "true"]

    # 3. Merged --args-json + --arg (json first, repeatable --arg appended after)
    r3 = runner.invoke(
        cli,
        [
            "--no-daemon",
            "open",
            "com.example.app",
            "--args-json",
            '["-AppleLanguages", "(en)"]',
            "--arg",
            "--reset-state",
            "--arg",
            "--verbose",
        ],
    )
    assert r3.exit_code == 0, r3.output
    assert calls[-1]["launch_args"] == ["-AppleLanguages", "(en)", "--reset-state", "--verbose"]


def test_cmd_open_env_file_and_inline_env_override(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    dev = _phys_dev()
    calls: list[dict[str, Any]] = []

    def fake_open(
        device,
        target,
        backend_pref="auto",
        wda_url=None,
        cold=False,
        restart=False,
        env_vars=None,
        launch_args=None,
    ):
        calls.append({"target": target, "env_vars": env_vars, "launch_args": launch_args})
        return {
            "ok": True,
            "target": target,
            "backend": "wda",
            "via": "devicectl",
            "env_keys": sorted((env_vars or {}).keys()),
        }

    monkeypatch.setattr("ios_autopilot.cli.resolve_device", lambda *a, **kw: dev)
    monkeypatch.setattr("ios_autopilot.cli.action_open", fake_open)

    env_path = tmp_path / "env.json"
    env_path.write_text(json.dumps({"API_ENV": "staging", "PORT": 8080, "MOCK": True}), encoding="utf-8")

    runner = CliRunner()
    # --env-file alone
    r1 = runner.invoke(cli, ["--no-daemon", "open", "com.example.app", "--env-file", str(env_path)])
    assert r1.exit_code == 0, r1.output
    assert calls[-1]["env_vars"] == {"API_ENV": "staging", "PORT": "8080", "MOCK": "true"}
    assert "env=3 vars" in r1.output

    # --env-file + --env inline override (--env takes precedence)
    r2 = runner.invoke(
        cli,
        [
            "--no-daemon",
            "open",
            "com.example.app",
            "--env-file",
            str(env_path),
            "--env",
            '{"API_ENV": "prod", "EXTRA": "yes"}',
        ],
    )
    assert r2.exit_code == 0, r2.output
    assert calls[-1]["env_vars"] == {
        "API_ENV": "prod",
        "PORT": "8080",
        "MOCK": "true",
        "EXTRA": "yes",
    }


def test_cmd_open_invalid_args_json_and_env_file_errors(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr("ios_autopilot.cli.resolve_device", lambda *a, **kw: _phys_dev())
    runner = CliRunner()

    # Invalid JSON for --args-json
    r1 = runner.invoke(cli, ["--no-daemon", "open", "com.example.app", "--args-json", "[bad"])
    assert r1.exit_code == 1
    assert "Invalid JSON for --args-json" in r1.output

    # Non-list JSON for --args-json
    r2 = runner.invoke(cli, ["--no-daemon", "open", "com.example.app", "--args-json", '{"a": 1}'])
    assert r2.exit_code == 1
    assert "--args-json must be a JSON array" in r2.output

    # Nested dict inside --args-json
    r3 = runner.invoke(cli, ["--no-daemon", "open", "com.example.app", "--args-json", '[{"nested": 1}]'])
    assert r3.exit_code == 1
    assert "must be a string or scalar" in r3.output

    # Missing --env-file
    r4 = runner.invoke(cli, ["--no-daemon", "open", "com.example.app", "--env-file", str(tmp_path / "missing.json")])
    assert r4.exit_code == 1
    assert "Could not read --env-file" in r4.output

    # Non-object JSON in --env-file
    bad_env = tmp_path / "bad_env.json"
    bad_env.write_text('["not", "an", "object"]', encoding="utf-8")
    r5 = runner.invoke(cli, ["--no-daemon", "open", "com.example.app", "--env-file", str(bad_env)])
    assert r5.exit_code == 1
    assert "--env-file must be a JSON object" in r5.output


# ---------------------------------------------------------------------------
# Item 4: cmd_tree --auto-recover, structured error_code, and cmd_snap hints
# ---------------------------------------------------------------------------


def test_cmd_tree_auto_recover_and_structured_wda_wedged_error(monkeypatch: pytest.MonkeyPatch) -> None:
    dev = _phys_dev()
    monkeypatch.setattr("ios_autopilot.cli.resolve_device", lambda *a, **kw: dev)
    runner = CliRunner()

    # 1. --auto-recover flag wiring + auto_recovered notice in human output
    seen: list[bool] = []

    def fake_tree_ok(*args, **kwargs):
        seen.append(bool(kwargs.get("auto_recover")))
        return {
            "ok": True,
            "udid": dev.udid,
            "backend": "wda",
            "tier": "L2",
            "auto_recovered": True,
            "text": "[1] Button 'OK'",
            "elements": [],
        }

    monkeypatch.setattr("ios_autopilot.cli.action_tree", fake_tree_ok)
    r_ok = runner.invoke(cli, ["--no-daemon", "tree", "--auto-recover"])
    assert r_ok.exit_code == 0, r_ok.output
    assert seen == [True]
    assert "[Auto-Recovered]" in r_ok.output
    assert "[1] Button 'OK'" in r_ok.output

    # 2. Structured JSON error_code and human [wda_wedged] prefix
    def fake_tree_wedged(*args, **kwargs):
        raise BackendError("WDA GET /source timed out after 12s", code="wda_wedged")

    monkeypatch.setattr("ios_autopilot.cli.action_tree", fake_tree_wedged)

    r_json = runner.invoke(cli, ["--no-daemon", "--json", "tree"])
    assert r_json.exit_code == 1
    payload = json.loads(r_json.output)
    assert payload["ok"] is False
    assert payload["error_code"] == "wda_wedged"
    assert "timed out" in payload["error"]

    r_human = runner.invoke(cli, ["--no-daemon", "tree"])
    assert r_human.exit_code == 1
    assert "Error [wda_wedged]:" in r_human.output


def test_cmd_snap_output_alias_and_cooldown_warning_display(monkeypatch: pytest.MonkeyPatch) -> None:
    dev = _phys_dev()
    seen_out: list[str | None] = []

    def fake_snap(device, backend_pref="auto", wda_url=None, som=False, out_path=None, max_width=1080, quality=72):
        seen_out.append(out_path)
        return {
            "ok": True,
            "path": out_path or "/tmp/snap.jpg",
            "width": 540,
            "height": 1170,
            "bytes": 12345,
            "som": False,
            "screenshot_via": "dvt_fallback",
            "screenshot_reason": "wda_cooldown",
            "warning": "WDA cooldown active; skipped SoM overlay",
            "elapsed_ms": 140.2,
        }

    monkeypatch.setattr("ios_autopilot.cli.resolve_device", lambda *a, **kw: dev)
    monkeypatch.setattr("ios_autopilot.cli.action_snap", fake_snap)

    runner = CliRunner()
    res = runner.invoke(cli, ["--no-daemon", "snap", "--som", "--output", "/tmp/out.jpg"])
    assert res.exit_code == 0, res.output
    assert seen_out == ["/tmp/out.jpg"]
    assert "/tmp/out.jpg" in res.output
    assert "via=dvt_fallback" in res.output
    assert "reason=wda_cooldown" in res.output
    assert "Warning: WDA cooldown active; skipped SoM overlay" in res.output


# ---------------------------------------------------------------------------
# Item 5: daemon status --check, wda status --check, wda stop/restart, syslog --bundle-id
# ---------------------------------------------------------------------------


def test_cmd_daemon_status_stopped_text_and_check_exit_codes(monkeypatch: pytest.MonkeyPatch) -> None:
    runner = CliRunner()

    # Stopped state
    monkeypatch.setattr(
        "ios_autopilot.cli.daemon_status",
        lambda: {"ok": True, "running": False, "socket": "/tmp/iap.sock"},
    )
    r_stop = runner.invoke(cli, ["--no-daemon", "daemon", "status"])
    assert r_stop.exit_code == 0
    assert "Daemon stopped" in r_stop.output
    assert "running" not in r_stop.output.lower()

    r_stop_check = runner.invoke(cli, ["--no-daemon", "daemon", "status", "--check"])
    assert r_stop_check.exit_code == 1
    assert "Daemon stopped" in r_stop_check.output
    assert "running" not in r_stop_check.output.lower()

    r_stop_json_check = runner.invoke(cli, ["--no-daemon", "--json", "daemon", "status", "--check"])
    assert r_stop_json_check.exit_code == 1
    payload = json.loads(r_stop_json_check.output)
    assert payload["running"] is False

    # Running state
    monkeypatch.setattr(
        "ios_autopilot.cli.daemon_status",
        lambda: {
            "ok": True,
            "running": True,
            "pid": 4321,
            "uptime_sec": 12.5,
            "requests_served": 7,
            "cached_backends": [],
            "socket": "/tmp/iap.sock",
        },
    )
    r_run_check = runner.invoke(cli, ["--no-daemon", "daemon", "status", "--check"])
    assert r_run_check.exit_code == 0
    assert "Daemon running" in r_run_check.output


def test_cmd_wda_status_check_stop_restart_and_daemon_exit_propagation(monkeypatch: pytest.MonkeyPatch) -> None:
    dev = _phys_dev()
    monkeypatch.setattr("ios_autopilot.cli.resolve_device", lambda *a, **kw: dev)
    runner = CliRunner()

    # Unreachable WDA
    monkeypatch.setattr(
        "ios_autopilot.cli.wda_status",
        lambda d, port=8100: {
            "ok": True,
            "udid": d.udid,
            "port": port,
            "reachable": False,
            "xcuitest_alive": False,
            "forward_alive": False,
        },
    )
    r_unreach = runner.invoke(cli, ["--no-daemon", "wda", "status"])
    assert r_unreach.exit_code == 0
    assert "running" not in r_unreach.output.lower()
    assert "unreachable" in r_unreach.output.lower()

    r_unreach_check = runner.invoke(cli, ["--no-daemon", "wda", "status", "--check"])
    assert r_unreach_check.exit_code == 1
    assert "running" not in r_unreach_check.output.lower()

    r_unreach_json = runner.invoke(cli, ["--no-daemon", "--json", "wda", "status", "--check"])
    assert r_unreach_json.exit_code == 1
    assert json.loads(r_unreach_json.output)["reachable"] is False

    # Daemon execution path also propagates exit_code=1 for `wda status --check`
    daemon_resp = _execute_cli_argv(["wda", "status", "--check"], env_overrides={}, cwd=None)
    assert daemon_resp["ok"] is False
    assert daemon_resp["exit_code"] == 1
    assert "unreachable" in daemon_resp["stdout"].lower()

    # Reachable WDA
    monkeypatch.setattr(
        "ios_autopilot.cli.wda_status",
        lambda d, port=8100: {
            "ok": True,
            "udid": d.udid,
            "port": port,
            "reachable": True,
            "xcuitest_alive": True,
            "forward_alive": True,
        },
    )
    r_ok = runner.invoke(cli, ["--no-daemon", "wda", "status", "--check"])
    assert r_ok.exit_code == 0
    assert "WDA reachable" in r_ok.output

    # wda stop / restart surface device_pkill_ok=False and devicectl_terminated_pids
    monkeypatch.setattr(
        "ios_autopilot.cli.wda_stop",
        lambda d, port=8100: {
            "ok": True,
            "killed_local_pids": [101],
            "device_pkill_ok": False,
            "device_pkill_error": "pkill timed out",
            "devicectl_terminated_pids": [777],
        },
    )
    r_stop = runner.invoke(cli, ["--no-daemon", "wda", "stop"])
    assert r_stop.exit_code == 0
    assert "device_pkill=False" in r_stop.output
    assert "devicectl_terminated=[777]" in r_stop.output

    monkeypatch.setattr(
        "ios_autopilot.cli.wda_restart",
        lambda d, bundle_id=None, port=8100, timeout=25.0: {
            "ok": True,
            "port": port,
            "bundle_id": "com.example.wda",
            "xcuitest_pid": 201,
            "forward_pid": 202,
            "device_pkill_ok": False,
            "devicectl_terminated_pids": [888],
        },
    )
    r_restart = runner.invoke(cli, ["--no-daemon", "wda", "restart"])
    assert r_restart.exit_code == 0
    assert "devicectl_terminated=[888]" in r_restart.output
    assert "device_pkill=False" in r_restart.output


def test_cmd_syslog_bundle_id_wiring_and_header(monkeypatch: pytest.MonkeyPatch) -> None:
    dev = _phys_dev()
    seen: list[dict[str, Any]] = []

    def fake_syslog(device, predicate=None, process=None, bundle_id=None, last="30s", lines=80, duration=3.0):
        seen.append({"process": process, "bundle_id": bundle_id, "duration": duration})
        return {
            "ok": True,
            "udid": device.udid,
            "bundle_id": bundle_id,
            "resolved_process": "DemoBinary",
            "count": 2,
            "lines": ["first log line", "second log line"],
        }

    monkeypatch.setattr("ios_autopilot.cli.resolve_device", lambda *a, **kw: dev)
    monkeypatch.setattr("ios_autopilot.cli.action_syslog", fake_syslog)

    runner = CliRunner()
    res = runner.invoke(cli, ["--no-daemon", "syslog", "--bundle-id", "com.example.demo", "--duration", "1.5"])
    assert res.exit_code == 0, res.output
    assert seen == [{"process": None, "bundle_id": "com.example.demo", "duration": 1.5}]
    assert "process=DemoBinary" in res.output
    assert "first log line" in res.output


# ---------------------------------------------------------------------------
# Item 6: Parameter aliases, positional wait, NoSuchOption friendly hints
# ---------------------------------------------------------------------------


def test_ergonomic_aliases_positional_wait_and_option_hints(monkeypatch: pytest.MonkeyPatch) -> None:
    dev = _sim_dev()
    monkeypatch.setattr("ios_autopilot.cli.resolve_device", lambda *a, **kw: dev)
    runner = CliRunner()

    # 1. swipe --duration 400
    swipe_calls: list[dict[str, Any]] = []

    def fake_swipe(device, backend_pref="auto", wda_url=None, direction=None, from_xy=None, to_xy=None, duration_ms=350):
        swipe_calls.append({"direction": direction, "duration_ms": duration_ms})
        return {"ok": True, "from": [196, 600], "to": [196, 200], "backend": "simulator", "elapsed_ms": 410.0}

    monkeypatch.setattr("ios_autopilot.cli.action_swipe", fake_swipe)
    r_sw = runner.invoke(cli, ["--no-daemon", "swipe", "up", "--duration", "400"])
    assert r_sw.exit_code == 0, r_sw.output
    assert swipe_calls == [{"direction": "up", "duration_ms": 400}]

    # 2. wait positional target: `iap wait "Done" --timeout 3`
    wait_calls: list[dict[str, Any]] = []

    def fake_wait(
        device,
        backend_pref="auto",
        wda_url=None,
        label=None,
        identifier=None,
        gone=False,
        timeout=10.0,
        interval=0.25,
        timeout_scale=1.0,
    ):
        wait_calls.append({"label": label, "identifier": identifier, "gone": gone, "timeout": timeout})
        return {"ok": True, "matched": not gone, "gone": gone, "polls": 2, "elapsed_ms": 55.0}

    monkeypatch.setattr("ios_autopilot.cli.action_wait", fake_wait)
    r_w = runner.invoke(cli, ["--no-daemon", "wait", "Done", "--timeout", "3"])
    assert r_w.exit_code == 0, r_w.output
    assert wait_calls == [{"label": "Done", "identifier": None, "gone": False, "timeout": 3.0}]

    # Positional target + --label together is rejected clearly
    r_w_dup = runner.invoke(cli, ["--no-daemon", "wait", "Done", "--label", "Other"])
    assert r_w_dup.exit_code == 1
    assert "not both" in r_w_dup.output

    # 3. NoSuchOption friendly hints
    r_h1 = runner.invoke(cli, ["--no-daemon", "syslog", "--bundle", "com.foo"])
    assert r_h1.exit_code != 0
    assert "--bundle-id" in r_h1.output

    r_h2 = runner.invoke(cli, ["--no-daemon", "open", "com.foo", "--args", '["-A"]'])
    assert r_h2.exit_code != 0
    assert "--arg" in r_h2.output
    assert "--args-json" in r_h2.output

    r_h3 = runner.invoke(cli, ["--no-daemon", "open", "com.foo", "--env-path", "/tmp/env.json"])
    assert r_h3.exit_code != 0
    assert "--env-file" in r_h3.output

    r_h4 = runner.invoke(cli, ["--no-daemon", "wait", "Done", "--timeout-ms", "3000"])
    assert r_h4.exit_code != 0
    assert "--timeout" in r_h4.output

    r_h5 = runner.invoke(cli, ["--no-daemon", "wda", "start", "--bundle", "com.facebook.wda"])
    assert r_h5.exit_code != 0
    assert "--bundle-id" in r_h5.output


# ---------------------------------------------------------------------------
# Item 6: Batch timings, screenshot collection, wait shorthands & JSON step dicts
# ---------------------------------------------------------------------------


def test_batch_json_step_dicts_for_open_args_env_file_and_wait() -> None:
    steps = parse_batch_steps(
        commands_text=json.dumps(
            [
                {
                    "cmd": "open",
                    "args": ["com.apple.Preferences"],
                },
                {
                    "cmd": "open",
                    "target": "com.example.app",
                    "restart": True,
                    "args": ["-AppleLanguages", "(zh-Hans)"],
                    "env_file": "/tmp/env.json",
                },
                {
                    "cmd": "open",
                    "target": "com.example.app2",
                    "args_json": ["--port", 9000],
                    "arg": "--debug",
                },
                {
                    "cmd": "wait",
                    "label": "Home",
                    "timeout": 5,
                    "interval": 0.2,
                },
                {
                    "cmd": "wait",
                    "id": "spinner",
                    "gone": True,
                    "timeout": 8,
                },
            ]
        )
    )
    assert steps == [
        ["open", "com.apple.Preferences"],
        [
            "open",
            "com.example.app",
            "--restart",
            "--arg",
            "-AppleLanguages",
            "--arg",
            "(zh-Hans)",
            "--env-file",
            "/tmp/env.json",
        ],
        [
            "open",
            "com.example.app2",
            "--args-json",
            '["--port", 9000]',
            "--arg",
            "--debug",
        ],
        ["wait", "--label", "Home", "--timeout", "5", "--interval", "0.2"],
        ["wait", "--id", "spinner", "--gone", "--timeout", "8"],
    ]


def test_cmd_app_info_displays_executable_in_human_output(monkeypatch: pytest.MonkeyPatch) -> None:
    dev = _phys_dev()
    monkeypatch.setattr("ios_autopilot.cli.resolve_device", lambda *a, **kw: dev)
    monkeypatch.setattr(
        "ios_autopilot.cli.action_app_info",
        lambda device, bundle_id, keys=None, app_type="User": {
            "ok": True,
            "bundle_id": bundle_id,
            "name": "DemoApp",
            "version": "1.2.3",
            "build": "42",
            "type": "User",
            "kind": "physical",
            "via": "pymobiledevice3",
            "elapsed_ms": 120.5,
            "executable": "DemoBinary",
            "signing": {},
            "entitlements": {},
            "keys": {},
        },
    )
    res = CliRunner().invoke(cli, ["--no-daemon", "app-info", "com.example.demo"])
    assert res.exit_code == 0, res.output
    assert "Executable : DemoBinary" in res.output


def test_batch_run_timings_screenshots_and_wait_shorthands(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    dev = _sim_dev()
    wait_calls: list[dict[str, Any]] = []
    open_calls: list[dict[str, Any]] = []

    monkeypatch.setattr("ios_autopilot.batch.resolve_device", lambda *a, **kw: dev)
    monkeypatch.setattr("ios_autopilot.cli.resolve_device", lambda *a, **kw: dev)

    def fake_open(device, target, backend_pref="auto", wda_url=None, cold=False, restart=False, env_vars=None, launch_args=None):
        open_calls.append({"target": target, "env_vars": env_vars, "launch_args": launch_args})
        return {"ok": True, "target": target, "backend": "simulator", "args": launch_args}

    def fake_wait(
        device,
        backend_pref="auto",
        wda_url=None,
        label=None,
        identifier=None,
        gone=False,
        timeout=10.0,
        interval=0.25,
        timeout_scale=1.0,
    ):
        wait_calls.append({"label": label, "identifier": identifier, "gone": gone, "timeout": timeout})
        return {"ok": True, "matched": not gone, "gone": gone, "polls": 1, "elapsed_ms": 12.3}

    def fake_snap(device, backend_pref="auto", wda_url=None, som=False, out_path=None, max_width=1080, quality=72):
        return {
            "ok": True,
            "path": out_path or "/tmp/step_snap.jpg",
            "width": 540,
            "height": 1170,
            "bytes": 11111,
            "som": som,
            "elapsed_ms": 25.0,
        }

    def fake_observe(device, **kwargs):
        return {
            "ok": True,
            "udid": device.udid,
            "backend": "simulator",
            "tier": "S2",
            "tree": {"text": "[1] Button 'Go'", "elements": []},
            "screenshot": {
                "path": "/tmp/step_obs.jpg",
                "width": 540,
                "height": 1170,
                "bytes": 22222,
                "som": True,
            },
        }

    monkeypatch.setattr("ios_autopilot.cli.action_open", fake_open)
    monkeypatch.setattr("ios_autopilot.cli.action_wait", fake_wait)
    monkeypatch.setattr("ios_autopilot.cli.action_snap", fake_snap)
    monkeypatch.setattr("ios_autopilot.cli.action_observe", fake_observe)

    env_file = tmp_path / "batch_env.json"
    env_file.write_text('{"MODE": "test"}', encoding="utf-8")

    # 1. Human mode batch with wait "Done", wait-gone "Loading", wait-for "Ready", snap, observe
    steps = parse_batch_steps(
        commands_text=(
            f'open com.example.app --arg -Demo --env-file "{env_file}"; '
            'wait "Done" --timeout 3; '
            'wait-gone "Loading" --timeout 4; '
            'wait-for "Ready" --timeout 2; '
            'snap --output /tmp/b_snap.jpg; '
            'observe --force-snap'
        )
    )
    res = run_batch(cli, steps=steps, udid=dev.udid)
    assert res["ok"] is True
    assert res["steps_total"] == 6
    assert res["steps_passed"] == 6
    assert isinstance(res["elapsed_ms"], float)
    assert all("elapsed_ms" in r for r in res["results"])
    assert res["screenshots"] == ["/tmp/b_snap.jpg", "/tmp/step_obs.jpg"]
    assert res["results"][4]["screenshot"] == "/tmp/b_snap.jpg"
    assert res["results"][5]["screenshot"] == "/tmp/step_obs.jpg"
    assert open_calls == [{"target": "com.example.app", "env_vars": {"MODE": "test"}, "launch_args": ["-Demo"]}]
    assert wait_calls == [
        {"label": "Done", "identifier": None, "gone": False, "timeout": 3.0},
        {"label": "Loading", "identifier": None, "gone": True, "timeout": 4.0},
        {"label": "Ready", "identifier": None, "gone": False, "timeout": 2.0},
    ]

    # 2. step_json=True also collects screenshots cleanly
    res_json = run_batch(cli, steps=[["snap", "-o", "/tmp/j_snap.jpg"], ["observe", "--force-snap"]], udid=dev.udid, step_json=True)
    assert res_json["ok"] is True
    assert res_json["screenshots"] == ["/tmp/j_snap.jpg", "/tmp/step_obs.jpg"]
    assert res_json["results"][0]["screenshot"] == "/tmp/j_snap.jpg"
    assert res_json["results"][1]["screenshot"] == "/tmp/step_obs.jpg"

    # 3. cmd_batch human output renders timings and Screenshots (N) summary
    runner = CliRunner()
    out = runner.invoke(
        cli,
        ["--no-daemon", "batch", "-c", 'wait "Done" --timeout 3; snap -o /tmp/cli_snap.jpg; observe --force-snap'],
    )
    assert out.exit_code == 0, out.output
    assert "ms)" in out.output
    assert "Screenshots (2): /tmp/cli_snap.jpg, /tmp/step_obs.jpg" in out.output

    # 4. Empty batch includes screenshots: []
    empty = run_batch(cli, steps=[])
    assert empty["screenshots"] == []
    assert empty["elapsed_ms"] == 0.0
