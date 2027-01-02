"""Tests for iap v0.8-P1 batch deterministic fallbacks and hard-abort tail cancellation (R4-2)."""

from __future__ import annotations

import json
from typing import Any

import pytest

from ios_autopilot import cli as cli_mod
from ios_autopilot.backends import BackendError
from ios_autopilot.batch import (
    _HARD_ABORT_ERROR_CODES,
    BatchStep,
    parse_batch_plan,
    parse_batch_steps,
    run_batch,
)
from ios_autopilot.models import DeviceInfo


def _sim_dev() -> DeviceInfo:
    return DeviceInfo(
        udid="11111111-2222-3333-4444-555555555555",
        name="iPhone 16 Pro Sim",
        kind="simulator",
        state="booted",
    )


# ---------------------------------------------------------------------------
# 1. Constants & Parsing / Fallback Token Substitution
# ---------------------------------------------------------------------------


def test_hard_abort_error_codes_contract() -> None:
    expected = {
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
    assert expected <= _HARD_ABORT_ERROR_CODES
    assert "element_not_found" not in _HARD_ABORT_ERROR_CODES


def test_parse_batch_steps_and_plan_selector_fallback_substitution() -> None:
    payload = [
        {
            "cmd": "click",
            "id": "login.old.btn",
            "guard_app": "com.example.app",
            "guard_ref": "frame_7",
            "state": "s_abc123",
            "space": "capture",
            "wait_timeout": 2.5,
            "wait_stable": True,
            "fallbacks": [
                {"id": "login.submit.btn"},
                {"label": "登录"},
                {"text": "Sign In"},
                {"xy": "100,200", "space": "points"},
                {"xy": [120, 240]},
                {"index": 3},
                "--label 'String Flag'",
                ["--id", "list.flag.btn"],
                "iap swipe up",
                {"cmd": "key", "key": "enter"},
            ],
        },
        "tree -i",
    ]
    raw = json.dumps(payload, ensure_ascii=False)

    steps = parse_batch_steps(commands_text=raw)
    assert len(steps) == 2
    assert isinstance(steps[0], BatchStep)
    assert isinstance(steps[0], list)
    assert steps[0][0] == "click"
    assert "--id" in steps[0] and "login.old.btn" in steps[0]
    assert json.loads(json.dumps(steps[0])) == list(steps[0])
    assert steps[1] == ["tree", "-i"]

    plan = parse_batch_plan(commands_text=raw)
    assert all(isinstance(s, BatchStep) for s in plan)
    assert plan[0].tokens == list(steps[0])
    assert plan[1].tokens == ["tree", "-i"]
    assert plan[1].fallbacks == []

    fbs = plan[0].fallbacks
    assert len(fbs) == 10

    # Fallback 0: {"id": "login.submit.btn"} strips old --id, preserves guard/state/space/wait
    assert fbs[0][0] == "click"
    assert "login.old.btn" not in fbs[0]
    assert fbs[0][-2:] == ["--id", "login.submit.btn"]
    for flag, val in [
        ("--guard-app", "com.example.app"),
        ("--guard-ref", "frame_7"),
        ("--state", "s_abc123"),
        ("--space", "capture"),
        ("--wait", "2.5"),
    ]:
        idx = fbs[0].index(flag)
        assert fbs[0][idx + 1] == val
    assert "--wait-stable" in fbs[0]

    # Fallback 1: {"label": "登录"} strips --id, preserves flags
    assert "--id" not in fbs[1]
    assert fbs[1][-2:] == ["--label", "登录"]
    assert "--guard-app" in fbs[1] and "--state" in fbs[1] and "--space" in fbs[1]

    # Fallback 2: {"text": "Sign In"}
    assert "--id" not in fbs[2]
    assert fbs[2][-2:] == ["--text", "Sign In"]
    assert "--guard-app" in fbs[2]

    # Fallback 3: {"xy": "100,200", "space": "points"} overrides --space cleanly without duplicating it
    assert "--id" not in fbs[3]
    assert fbs[3].count("--space") == 1
    assert fbs[3][fbs[3].index("--space") + 1] == "points"
    assert fbs[3][fbs[3].index("--xy") + 1] == "100,200"
    assert "--guard-app" in fbs[3] and "--state" in fbs[3]

    # Fallback 4: {"xy": [120, 240]} formats coordinate list and keeps primary --space capture
    assert fbs[4][fbs[4].index("--xy") + 1] == "120,240"
    assert fbs[4][fbs[4].index("--space") + 1] == "capture"

    # Fallback 5: {"index": 3}
    assert "--id" not in fbs[5]
    assert fbs[5][-2:] == ["--index", "3"]
    assert "--guard-app" in fbs[5]

    # Fallback 6 & 7: flag-only string / list inherit primary non-selector flags
    assert "--id" not in fbs[6]
    assert fbs[6][-2:] == ["--label", "String Flag"]
    assert "--guard-app" in fbs[6]

    assert "login.old.btn" not in fbs[7]
    assert fbs[7][-2:] == ["--id", "list.flag.btn"]
    assert "--guard-app" in fbs[7]

    # Fallback 8 & 9: standalone full commands
    assert fbs[8] == ["swipe", "up"]
    assert fbs[9] == ["key", "enter"]


def test_parse_fallback_strips_equals_selector_syntax() -> None:
    steps = parse_batch_steps(
        commands_text=json.dumps(
            [
                {
                    "cmd": "click",
                    "args": ["--id=old.btn", "--guard-app=com.demo", "--state", "s_1"],
                    "fallbacks": [{"label": "OK"}],
                }
            ]
        )
    )
    assert isinstance(steps[0], BatchStep)
    assert steps[0].fallbacks == [
        ["click", "--guard-app=com.demo", "--state", "s_1", "--label", "OK"]
    ]


# ---------------------------------------------------------------------------
# 2. Fallback Execution: Succeeding on Fallback #1 / #2
# ---------------------------------------------------------------------------


def test_batch_fallback_succeeds_on_first_and_second_attempt(monkeypatch: pytest.MonkeyPatch) -> None:
    dev = _sim_dev()
    monkeypatch.setattr("ios_autopilot.batch.resolve_device", lambda *a, **kw: dev)
    monkeypatch.setattr("ios_autopilot.cli.resolve_device", lambda *a, **kw: dev)

    calls: list[dict[str, Any]] = []

    def fake_click(device, **kwargs):
        calls.append(
            {
                "id": kwargs.get("identifier"),
                "label": kwargs.get("label"),
                "xy": kwargs.get("xy"),
                "guard_app": kwargs.get("guard_app"),
            }
        )
        if kwargs.get("identifier") == "missing.primary":
            return {
                "ok": False,
                "error_code": "element_not_found",
                "error": "Element id='missing.primary' not found",
            }
        if kwargs.get("label") == "Missing Label":
            return {
                "ok": False,
                "error_code": "element_not_found",
                "error": "Element label='Missing Label' not found",
            }
        return {
            "ok": True,
            "backend": "simulator",
            "x": 100,
            "y": 200,
            "elapsed_ms": 12.0,
            "target": {"role": "Button", "label": kwargs.get("label") or kwargs.get("identifier") or ""},
        }

    monkeypatch.setattr("ios_autopilot.cli.action_click", fake_click)

    steps = parse_batch_steps(
        commands_text=json.dumps(
            [
                {
                    "cmd": "click",
                    "id": "missing.primary",
                    "guard_app": "com.example.app",
                    "fallbacks": [
                        {"label": "登录"},
                    ],
                },
                {
                    "cmd": "click",
                    "id": "missing.primary",
                    "guard_app": "com.example.app",
                    "fallbacks": [
                        {"label": "Missing Label"},
                        {"xy": "100,200"},
                    ],
                },
            ]
        )
    )

    res = run_batch(cli_mod.cli, steps=steps, udid=dev.udid, step_json=False)
    assert res["ok"] is True
    assert res["steps_total"] == 2
    assert res["steps_passed"] == 2
    assert "aborted_speculative_tail" not in res

    r1, r2 = res["results"]
    assert r1["ok"] is True
    assert r1["fallback_used"] == 1
    assert r1["fallbacks_tried"] == 1
    assert "--label" in r1["executed_cmd"] and "登录" in r1["executed_cmd"]
    assert "--guard-app" in r1["executed_cmd"]

    assert r2["ok"] is True
    assert r2["fallback_used"] == 2
    assert r2["fallbacks_tried"] == 2
    assert "--xy" in r2["executed_cmd"] and "100,200" in r2["executed_cmd"]
    assert "--guard-app" in r2["executed_cmd"]

    assert calls == [
        {"id": "missing.primary", "label": None, "xy": None, "guard_app": "com.example.app"},
        {"id": None, "label": "登录", "xy": None, "guard_app": "com.example.app"},
        {"id": "missing.primary", "label": None, "xy": None, "guard_app": "com.example.app"},
        {"id": None, "label": "Missing Label", "xy": None, "guard_app": "com.example.app"},
        {"id": None, "label": None, "xy": "100,200", "guard_app": "com.example.app"},
    ]


# ---------------------------------------------------------------------------
# 3. Hard-Abort in Plain Text Mode AND JSON Mode (Overrides continue_on_error)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("step_json", [False, True])
def test_hard_abort_guard_fg_app_changed_skips_fallbacks_and_tail_both_modes(
    monkeypatch: pytest.MonkeyPatch,
    step_json: bool,
) -> None:
    dev = _sim_dev()
    monkeypatch.setattr("ios_autopilot.batch.resolve_device", lambda *a, **kw: dev)
    monkeypatch.setattr("ios_autopilot.cli.resolve_device", lambda *a, **kw: dev)

    click_calls: list[dict[str, Any]] = []

    def fake_click(device, **kwargs):
        click_calls.append(kwargs)
        return {
            "ok": False,
            "blocked": True,
            "error_code": "guard_fg_app_changed",
            "error": "Foreground app changed from com.example.app to com.apple.springboard",
        }

    monkeypatch.setattr("ios_autopilot.cli.action_click", fake_click)

    steps = parse_batch_steps(
        commands_text=json.dumps(
            [
                {
                    "cmd": "click",
                    "id": "pay.confirm",
                    "guard_app": "com.example.app",
                    "fallbacks": [
                        {"label": "Confirm"},
                        {"xy": "200,400"},
                    ],
                },
                {"cmd": "click", "label": "Tail Step 2"},
                {"cmd": "click", "label": "Tail Step 3"},
            ]
        )
    )

    res = run_batch(
        cli_mod.cli,
        steps=steps,
        udid=dev.udid,
        continue_on_error=True,  # MUST be overridden on hard-abort
        step_json=step_json,
    )

    assert res["ok"] is False
    assert res["steps_total"] == 3
    assert res["steps_passed"] == 0
    assert res["aborted_speculative_tail"] is True
    assert res["aborted_at_step"] == 1
    assert res["skipped_tail_count"] == 2
    assert res["abort_error_code"] == "guard_fg_app_changed"

    # Only the primary step ran — zero fallbacks and zero tail steps!
    assert len(click_calls) == 1
    assert len(res["results"]) == 1
    entry = res["results"][0]
    assert entry["ok"] is False
    assert entry["error_code"] == "guard_fg_app_changed"
    assert entry["fallbacks_tried"] == 0


@pytest.mark.parametrize("step_json", [False, True])
def test_hard_abort_wda_wedged_stderr_and_json_modes(
    monkeypatch: pytest.MonkeyPatch,
    step_json: bool,
) -> None:
    dev = _sim_dev()
    monkeypatch.setattr("ios_autopilot.batch.resolve_device", lambda *a, **kw: dev)
    monkeypatch.setattr("ios_autopilot.cli.resolve_device", lambda *a, **kw: dev)

    tree_calls = 0

    def fake_tree(*args, **kwargs):
        nonlocal tree_calls
        tree_calls += 1
        raise BackendError("WDA GET /source timed out after 12s", code="wda_wedged")

    monkeypatch.setattr("ios_autopilot.cli.action_tree", fake_tree)

    steps = [
        {"cmd": "tree", "fallbacks": [{"cmd": "tree", "interactive_only": True}]},
        ["tree", "-i"],
    ]

    res = run_batch(
        cli_mod.cli,
        steps=steps,
        udid=dev.udid,
        continue_on_error=True,
        step_json=step_json,
    )

    assert tree_calls == 1
    assert res["ok"] is False
    assert res["aborted_speculative_tail"] is True
    assert res["aborted_at_step"] == 1
    assert res["skipped_tail_count"] == 1
    assert res["abort_error_code"] == "wda_wedged"
    assert res["results"][0]["error_code"] == "wda_wedged"
    assert res["results"][0]["fallbacks_tried"] == 0


def test_hard_abort_via_thread_local_pop_last_cmd_outcome_and_pre_clear(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Thread-local `pop_last_cmd_outcome` works even when plain output lacks `[code]` AND stale slot is cleared."""
    dev = _sim_dev()
    monkeypatch.setattr("ios_autopilot.batch.resolve_device", lambda *a, **kw: dev)

    slot: dict[str, Any] = {"val": {"error_code": "guard_fg_app_changed", "blocked": True}}  # stale value!

    def fake_pop() -> dict[str, Any] | None:
        val = slot["val"]
        slot["val"] = None
        return val

    monkeypatch.setattr(cli_mod, "pop_last_cmd_outcome", fake_pop, raising=False)
    monkeypatch.delattr(cli_mod, "clear_last_cmd_outcome", raising=False)

    executed: list[list[str]] = []

    class FakeCLI:
        def main(self, args: list[str], prog_name: str = "iap", standalone_mode: bool = False) -> int:
            executed.append(list(args))
            if "ok-step" in args:
                # Must NOT inherit the stale slot from before the batch!
                print("Step 1 OK")
                return 0
            if "stale-step" in args:
                # Plain text output with NO `[error_code]` token; error_code comes solely from thread-local slot.
                slot["val"] = {"error_code": "stale_state_ref", "blocked": True}
                print("Action rejected due to outdated state")
                return 1
            print("Tail should never run")
            return 0

    steps = [
        ["ok-step"],
        BatchStep(["stale-step"], fallbacks=[["fallback-should-not-run"]]),
        ["tail-step"],
    ]

    res = run_batch(
        FakeCLI(),  # type: ignore[arg-type]
        steps=steps,
        udid=dev.udid,
        continue_on_error=True,
        step_json=False,
    )

    assert len(executed) == 2
    assert res["ok"] is False
    assert res["steps_total"] == 3
    assert res["steps_passed"] == 1
    assert res["aborted_speculative_tail"] is True
    assert res["aborted_at_step"] == 2
    assert res["skipped_tail_count"] == 1
    assert res["abort_error_code"] == "stale_state_ref"
    assert res["results"][0]["ok"] is True
    assert res["results"][1]["ok"] is False
    assert res["results"][1]["error_code"] == "stale_state_ref"
    assert res["results"][1]["blocked"] is True
    assert res["results"][1]["fallbacks_tried"] == 0


def test_nonzero_int_return_from_cli_main_extracts_text_error_code(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Preserves batch.py handling when cli_group.main(..., standalone_mode=False) returns non-zero int."""
    dev = _sim_dev()
    monkeypatch.setattr("ios_autopilot.batch.resolve_device", lambda *a, **kw: dev)

    executed: list[list[str]] = []

    class ReturnIntCLI:
        def main(self, args: list[str], prog_name: str = "iap", standalone_mode: bool = False) -> int:
            executed.append(list(args))
            if "guard-fail" in args:
                print("Blocked [guard_roi_changed]: ROI MAD 22.4 exceeded threshold 8.0")
                return 2
            return 0

    steps = [
        BatchStep(["guard-fail"], fallbacks=[["fb-never"]]),
        ["after-guard"],
    ]
    res = run_batch(ReturnIntCLI(), steps=steps, udid=dev.udid, continue_on_error=True)  # type: ignore[arg-type]

    assert len(executed) == 1
    assert res["ok"] is False
    assert res["aborted_speculative_tail"] is True
    assert res["aborted_at_step"] == 1
    assert res["skipped_tail_count"] == 1
    assert res["abort_error_code"] == "guard_roi_changed"
    assert res["results"][0]["error_code"] == "guard_roi_changed"
    assert res["results"][0]["fallbacks_tried"] == 0


# ---------------------------------------------------------------------------
# 4. Fallback Hitting Hard-Abort Stops Remaining Fallbacks & Tail Steps
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("fb_code", ["blocked_by_label_policy", "stale_state_ref"])
def test_fallback_hitting_hard_abort_stops_remaining_fallbacks_and_tail(
    monkeypatch: pytest.MonkeyPatch,
    fb_code: str,
) -> None:
    dev = _sim_dev()
    monkeypatch.setattr("ios_autopilot.batch.resolve_device", lambda *a, **kw: dev)
    monkeypatch.setattr("ios_autopilot.cli.resolve_device", lambda *a, **kw: dev)

    attempts: list[str] = []

    def fake_click(device, **kwargs):
        if kwargs.get("identifier") == "primary.missing":
            attempts.append("primary")
            return {"ok": False, "error_code": "element_not_found", "error": "Not found"}
        if kwargs.get("label") == "Delete Account":
            attempts.append("fb1")
            return {
                "ok": False,
                "blocked": True,
                "error_code": fb_code,
                "error": f"Blocked by {fb_code}",
            }
        attempts.append("unexpected")
        return {"ok": True, "backend": "simulator", "x": 10, "y": 10, "elapsed_ms": 5.0, "target": {}}

    monkeypatch.setattr("ios_autopilot.cli.action_click", fake_click)

    steps = parse_batch_steps(
        commands_text=json.dumps(
            [
                {
                    "cmd": "click",
                    "id": "primary.missing",
                    "fallbacks": [
                        {"label": "Delete Account"},
                        {"xy": "50,60"},
                    ],
                },
                {"cmd": "click", "label": "Tail Action"},
            ]
        )
    )

    res = run_batch(
        cli_mod.cli,
        steps=steps,
        udid=dev.udid,
        continue_on_error=True,
        step_json=False,
    )

    assert attempts == ["primary", "fb1"]
    assert res["ok"] is False
    assert res["steps_total"] == 2
    assert res["steps_passed"] == 0
    assert res["aborted_speculative_tail"] is True
    assert res["aborted_at_step"] == 1
    assert res["skipped_tail_count"] == 1
    assert res["abort_error_code"] == fb_code
    assert len(res["results"]) == 1
    assert res["results"][0]["error_code"] == fb_code
    assert res["results"][0]["fallbacks_tried"] == 1


# ---------------------------------------------------------------------------
# 5. Non-Hard-Abort Failure Respects continue_on_error=True + Session Forwarding
# ---------------------------------------------------------------------------


def test_non_hard_abort_failure_continues_when_continue_on_error_true(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dev = _sim_dev()
    monkeypatch.setattr("ios_autopilot.batch.resolve_device", lambda *a, **kw: dev)
    monkeypatch.setattr("ios_autopilot.cli.resolve_device", lambda *a, **kw: dev)

    seen_labels: list[str | None] = []

    def fake_click(device, **kwargs):
        seen_labels.append(kwargs.get("label"))
        if kwargs.get("label") in ("Missing1", "MissingFB"):
            return {"ok": False, "error_code": "element_not_found", "error": "Not found"}
        return {"ok": True, "backend": "simulator", "x": 10, "y": 20, "elapsed_ms": 4.0, "target": {}}

    monkeypatch.setattr("ios_autopilot.cli.action_click", fake_click)

    steps = parse_batch_steps(
        commands_text=json.dumps(
            [
                {
                    "cmd": "click",
                    "label": "Missing1",
                    "fallbacks": [{"label": "MissingFB"}],
                },
                {"cmd": "click", "label": "NextOK"},
            ]
        )
    )

    res = run_batch(cli_mod.cli, steps=steps, udid=dev.udid, continue_on_error=True)

    assert seen_labels == ["Missing1", "MissingFB", "NextOK"]
    assert res["ok"] is False
    assert res["steps_total"] == 2
    assert res["steps_passed"] == 1
    assert "aborted_speculative_tail" not in res
    assert res["results"][0]["ok"] is False
    assert res["results"][0]["error_code"] == "element_not_found"
    assert res["results"][0]["fallbacks_tried"] == 1
    assert res["results"][1]["ok"] is True


def test_run_batch_forwards_session_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    dev = _sim_dev()
    monkeypatch.setattr("ios_autopilot.batch.resolve_device", lambda *a, **kw: dev)

    recorded_argvs: list[list[str]] = []

    class CaptureCLI:
        def main(self, args: list[str], prog_name: str = "iap", standalone_mode: bool = False) -> int:
            recorded_argvs.append(list(args))
            return 0

    res = run_batch(
        CaptureCLI(),  # type: ignore[arg-type]
        steps=[["tree", "-i"]],
        udid=dev.udid,
        session="worker_alpha",
    )

    assert res["ok"] is True
    assert len(recorded_argvs) == 1
    argv = recorded_argvs[0]
    assert "-S" in argv
    assert argv[argv.index("-S") + 1] == "worker_alpha"
