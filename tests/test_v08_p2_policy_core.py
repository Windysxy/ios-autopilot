"""Unit & integration tests for v0.8-P2: immutable DaemonPolicy and daemon integration (R4-4)."""

from __future__ import annotations

import dataclasses
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from ios_autopilot import daemon as daemon_mod
from ios_autopilot import policy as policy_mod
from ios_autopilot.models import Bounds, UIElement
from ios_autopilot.policy import (
    DaemonPolicy,
    find_covering_elements,
    get_active_policy,
    is_policy_env_key,
    load_policy,
    policy_from_dict,
    set_active_policy,
)


def _unique_sock(tag: str) -> str:
    return f"/tmp/iap-v08p2-{tag}-{os.getpid()}-{int(time.time() * 1000) % 100000}.sock"


def _wait_for_daemon(sock_path: str, timeout: float = 5.0) -> dict[str, Any]:
    deadline = time.perf_counter() + timeout
    while time.perf_counter() < deadline:
        st = daemon_mod.daemon_status(sock_path)
        if st.get("running"):
            return st
        time.sleep(0.02)
    raise AssertionError(f"Daemon did not start within {timeout}s on {sock_path}")


# ---------------------------------------------------------------------------
# 1. Pure-stdlib guarantee & DaemonPolicy immutability / hashing
# ---------------------------------------------------------------------------


def test_policy_module_is_pure_stdlib() -> None:
    code = (
        "import sys, ios_autopilot.policy as p; "
        "assert 'click' not in sys.modules, 'click imported'; "
        "assert 'PIL' not in sys.modules, 'PIL imported'; "
        "assert p.get_active_policy() is None; "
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


def test_policy_immutability_and_deterministic_hash(tmp_path: Path) -> None:
    p1_path = tmp_path / "policy_a.json"
    p2_path = tmp_path / "policy_b.json"

    p1_path.write_text(
        json.dumps(
            {
                "allow_apps": ["com.apple.mobilesafari", "com.apple.Preferences", "com.apple.Preferences"],
                "readonly_apps": ["com.apple.mobilesafari", "  "],
                "block_labels": ["删除", "Pay", "删除"],
                "allow_search_input": True,
            }
        ),
        encoding="utf-8",
    )
    # Different key order, list order, duplicates, whitespace, and file path -> SAME canonical hash
    p2_path.write_text(
        json.dumps(
            {
                "allow_search_input": True,
                "block_labels": ["Pay", "删除"],
                "readonly_apps": ["com.apple.mobilesafari"],
                "allow_apps": ["com.apple.Preferences", "com.apple.mobilesafari"],
            },
            indent=4,
        ),
        encoding="utf-8",
    )

    pol1 = load_policy(str(p1_path))
    pol2 = load_policy(str(p2_path))

    assert pol1.allow_apps == ("com.apple.Preferences", "com.apple.mobilesafari")
    assert pol1.readonly_apps == ("com.apple.mobilesafari",)
    assert pol1.block_labels == ("Pay", "删除")
    assert pol1.allow_search_input is True
    assert pol1.source_path == str(p1_path.resolve())
    assert len(pol1.policy_hash) == 64
    assert pol1.policy_hash == pol2.policy_hash

    # Changing any field changes policy_hash
    pol3 = policy_from_dict(
        {
            "allow_apps": ["com.apple.Preferences", "com.apple.mobilesafari"],
            "readonly_apps": ["com.apple.mobilesafari"],
            "block_labels": ["Pay", "删除"],
            "allow_search_input": False,
        }
    )
    assert pol3.policy_hash != pol1.policy_hash

    # DaemonPolicy.from_dict matches policy_from_dict
    pol4 = DaemonPolicy.from_dict({"allow_apps": ["com.a", "com.b"]})
    assert pol4 == policy_from_dict({"allow_apps": ["com.b", "com.a"]})

    # Strictly frozen: attribute mutation raises FrozenInstanceError
    with pytest.raises(dataclasses.FrozenInstanceError):
        pol1.allow_apps = ()  # type: ignore[misc]
    with pytest.raises(dataclasses.FrozenInstanceError):
        pol1.allow_search_input = False  # type: ignore[misc]
    with pytest.raises(dataclasses.FrozenInstanceError):
        pol1.policy_hash = "tampered"  # type: ignore[misc]


def test_load_policy_error_handling(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        load_policy(str(tmp_path / "does_not_exist.json"))

    bad_json = tmp_path / "bad.json"
    bad_json.write_text("{not json", encoding="utf-8")
    with pytest.raises(ValueError, match="Invalid JSON"):
        load_policy(str(bad_json))

    list_json = tmp_path / "list.json"
    list_json.write_text("[]", encoding="utf-8")
    with pytest.raises(ValueError, match="JSON object"):
        load_policy(str(list_json))

    with pytest.raises(ValueError):
        policy_from_dict({"allow_apps": 12345})


def test_active_policy_registry() -> None:
    prev = get_active_policy()
    try:
        set_active_policy(None)
        assert get_active_policy() is None

        pol = policy_from_dict({"allow_apps": ["com.apple.Preferences"]})
        set_active_policy(pol)
        assert get_active_policy() is pol

        with pytest.raises(TypeError):
            set_active_policy({"allow_apps": []})  # type: ignore[arg-type]

        set_active_policy(None)
        assert get_active_policy() is None
    finally:
        set_active_policy(prev)


# ---------------------------------------------------------------------------
# 2. App allowlist (`check_app`)
# ---------------------------------------------------------------------------


def test_check_app_exact_glob_prefix_and_fail_closed() -> None:
    unrestricted = policy_from_dict({})
    assert unrestricted.check_app("com.anything.app", action="click") is None
    assert unrestricted.check_app(None, action="click") is None

    pol = policy_from_dict(
        {
            "allow_apps": [
                "com.apple.Preferences",
                "com.demo.*",
                "org.sandbox.",
            ]
        }
    )

    assert pol.check_app("com.apple.Preferences", action="click") is None
    assert pol.check_app("com.apple.preferences", action="click") is None  # case-insensitive
    assert pol.check_app("com.demo.shop", action="open") is None
    assert pol.check_app("org.sandbox.viewer", action="type") is None

    blocked_other = pol.check_app("com.bank.wallet", action="click")
    assert blocked_other is not None
    assert blocked_other["ok"] is False
    assert blocked_other["blocked"] is True
    assert blocked_other["error_code"] == "blocked_by_app_policy"
    assert blocked_other["policy_hash"] == pol.policy_hash
    assert "com.bank.wallet" in blocked_other["error"]

    # Unknown/None foreground bundle ID must fail closed when allow_apps is active
    blocked_none = pol.check_app(None, action="click")
    assert blocked_none is not None
    assert blocked_none["error_code"] == "blocked_by_app_policy"


# ---------------------------------------------------------------------------
# 3. Readonly apps (`check_readonly`)
# ---------------------------------------------------------------------------


def test_check_readonly_actions_keys_type_and_clicks() -> None:
    pol = policy_from_dict(
        {
            "readonly_apps": ["com.example.readonly", "com.bank.*"],
            "allow_search_input": True,
        }
    )

    # Non-readonly app is unrestricted
    assert pol.check_readonly("com.other.app", action="scroll_click") is None
    assert pol.check_readonly("com.other.app", action="type", enter=True) is None
    assert pol.check_readonly("com.other.app", action="key", key="enter") is None

    # Passive / read actions allowed
    for passive in ("tree", "observe", "snap", "scroll", "swipe", "back", "home"):
        assert pol.check_readonly("com.example.readonly", action=passive) is None

    # Explicitly blocked actions
    for blocked_act in ("scroll_click", "bridge_route", "bridge_reset"):
        res = pol.check_readonly("com.example.readonly", action=blocked_act)
        assert res is not None
        assert res["ok"] is False
        assert res["blocked"] is True
        assert res["error_code"] == "blocked_by_app_policy"
        assert res["policy_hash"] == pol.policy_hash

    # type: allowed without enter when allow_search_input=True, blocked with enter=True
    assert pol.check_readonly("com.example.readonly", action="type", enter=False) is None
    res_enter = pol.check_readonly("com.example.readonly", action="type", enter=True)
    assert res_enter is not None
    assert res_enter["error_code"] == "blocked_by_app_policy"

    # key: blocks enter / return / HID 40; allows escape / esc / home / tab / backspace
    for submit_key in ("enter", "RETURN", "40", 40):
        res_k = pol.check_readonly("com.bank.app", action="key", key=submit_key)  # type: ignore[arg-type]
        assert res_k is not None
        assert res_k["error_code"] == "blocked_by_app_policy"

    for safe_key in ("escape", "esc", "home", "tab", "backspace"):
        assert pol.check_readonly("com.bank.app", action="key", key=safe_key) is None

    # click: search field allowed when allow_search_input=True
    assert (
        pol.check_readonly(
            "com.example.readonly",
            action="click",
            target_role="SearchField",
            target_text="搜索商品",
        )
        is None
    )
    assert (
        pol.check_readonly(
            "com.example.readonly",
            action="click",
            target_role="TextField",
            target_text="Search",
        )
        is None
    )

    # click: non-search inputs & state-mutating controls blocked
    for role, text in (
        ("TextField", "输入转账金额"),
        ("SecureTextField", "Password"),
        ("TextView", "写评论"),
        ("Switch", "自动扣款"),
        ("Slider", "Volume"),
    ):
        res_ctrl = pol.check_readonly(
            "com.example.readonly",
            action="click",
            target_role=role,
            target_text=text,
        )
        assert res_ctrl is not None, f"Expected block for {role}/{text}"
        assert res_ctrl["error_code"] == "blocked_by_app_policy"

    # click: write action verbs (CN + EN) blocked
    for verb_label in (
        "立即支付",
        "确认付款",
        "提交订单",
        "删除全部",
        "确认",
        "发送消息",
        "立即购买",
        "去下单",
        "发布动态",
        "Submit",
        "Pay Now",
        "Delete Item",
        "Confirm",
        "Send",
        "Buy",
        "Place Order",
    ):
        res_v = pol.check_readonly(
            "com.example.readonly",
            action="click",
            target_role="Button",
            target_text=verb_label,
        )
        assert res_v is not None, f"Expected write verb block for {verb_label!r}"
        assert res_v["error_code"] == "blocked_by_app_policy"

    # click: benign read navigation buttons (and words like Display/Border) allowed
    for safe_label in ("查看详情", "返回", "Display", "Border", "Settings"):
        assert (
            pol.check_readonly(
                "com.example.readonly",
                action="click",
                target_role="Button",
                target_text=safe_label,
            )
            is None
        ), f"Unexpected block for benign label {safe_label!r}"

    # When allow_search_input=False, typing & clicking SearchField are blocked
    strict_pol = policy_from_dict(
        {
            "readonly_apps": ["com.example.readonly"],
            "allow_search_input": False,
        }
    )
    res_type = strict_pol.check_readonly("com.example.readonly", action="type", enter=False)
    assert res_type is not None and res_type["error_code"] == "blocked_by_app_policy"
    res_search_click = strict_pol.check_readonly(
        "com.example.readonly",
        action="click",
        target_role="SearchField",
        target_text="Search",
    )
    assert res_search_click is not None and res_search_click["error_code"] == "blocked_by_app_policy"


# ---------------------------------------------------------------------------
# 4. Label policy & raw `--xy` bounding-box reverse lookup
# ---------------------------------------------------------------------------


def test_check_labels_and_xy_reverse_lookup() -> None:
    pol = policy_from_dict({"block_labels": ["删除", "Erase All", "btn_pay"]})

    assert pol.check_labels(["Settings", "General", None, ""]) is None

    blocked = pol.check_labels(["Normal", "Confirm erase all content"])
    assert blocked is not None
    assert blocked["ok"] is False
    assert blocked["blocked"] is True
    assert blocked["error_code"] == "blocked_by_label_policy"
    assert blocked["matched_rule"] == "Erase All"
    assert blocked["matched_text"] == "Confirm erase all content"
    assert blocked["policy_hash"] == pol.policy_hash

    # Elements covering a coordinate: both UIElement (Bounds) and dict forms
    container = UIElement(
        index=0,
        role="Cell",
        label="危险操作区",
        identifier="danger_container",
        bounds=Bounds(x=0, y=100, width=390, height=200),
    )
    delete_btn = UIElement(
        index=1,
        role="Button",
        label="删除账号",
        identifier="delete_account",
        bounds=Bounds(x=20, y=120, width=100, height=44),
        interactive=True,
    )
    pay_dict = {
        "index": 2,
        "role": "Button",
        "label": "继续",
        "identifier": "checkout_btn_pay_now",
        "value": "",
        "bounds": {"x": 200, "y": 120, "width": 120, "height": 44},
    }
    safe_btn = {
        "index": 3,
        "role": "Button",
        "label": "取消",
        "identifier": "cancel_btn",
        "bounds": [20, 400, 120, 444],  # [x1, y1, x2, y2] form
    }
    elements = [container, delete_btn, pay_dict, safe_btn]

    # Point inside delete_btn (and container): smallest area first
    covering = find_covering_elements(elements, 50, 140)
    assert [getattr(e, "index", None) for e in covering] == [1, 0]
    assert pol.find_covering_elements(elements, 50, 140) == covering

    # Reverse lookup blocks raw xy hitting delete_btn label
    xy_blocked_del = pol.check_xy_against_elements(50, 140, elements)
    assert xy_blocked_del is not None
    assert xy_blocked_del["ok"] is False
    assert xy_blocked_del["blocked"] is True
    assert xy_blocked_del["error_code"] == "blocked_by_label_policy"
    assert xy_blocked_del["matched_rule"] == "删除"
    assert xy_blocked_del["xy"] == [50, 140]

    # Reverse lookup blocks raw xy hitting pay_dict identifier
    xy_blocked_id = pol.check_xy_against_elements(250, 140, elements)
    assert xy_blocked_id is not None
    assert xy_blocked_id["error_code"] == "blocked_by_label_policy"
    assert xy_blocked_id["matched_rule"] == "btn_pay"

    # Point inside safe_btn is allowed
    assert pol.check_xy_against_elements(60, 420, elements) is None
    # Point outside all elements is allowed
    assert pol.check_xy_against_elements(380, 800, elements) is None


# ---------------------------------------------------------------------------
# 5. Daemon integration: serve_daemon freeze, ping/status, mismatch guard (R4-4)
# ---------------------------------------------------------------------------


def test_serve_daemon_freezes_policy_reports_status_and_mismatch_guard(tmp_path: Path) -> None:
    pol_a_file = tmp_path / "policy_a.json"
    pol_a_copy = tmp_path / "policy_a_copy.json"
    pol_b_file = tmp_path / "policy_b.json"

    pol_a_file.write_text(
        json.dumps({"allow_apps": ["com.apple.Preferences"], "block_labels": ["删除"]}),
        encoding="utf-8",
    )
    pol_a_copy.write_text(
        json.dumps({"block_labels": ["删除"], "allow_apps": ["com.apple.Preferences"]}),
        encoding="utf-8",
    )
    pol_b_file.write_text(
        json.dumps({"allow_apps": ["com.apple.mobilesafari"]}),
        encoding="utf-8",
    )

    hash_a = load_policy(str(pol_a_file)).policy_hash
    hash_b = load_policy(str(pol_b_file)).policy_hash
    assert hash_a != hash_b

    # Case 1: Daemon started WITH policy A
    sock_a = _unique_sock("pol-a")
    thread_a = threading.Thread(
        target=daemon_mod.serve_daemon,
        kwargs={"socket_path": sock_a, "idle_timeout": 30, "policy_path": str(pol_a_file)},
        daemon=True,
    )
    thread_a.start()
    try:
        st = _wait_for_daemon(sock_a)
        assert st["policy_active"] is True
        assert st["policy_hash"] == hash_a

        # Active process policy was frozen by serve_daemon
        active = get_active_policy()
        assert active is not None
        assert active.policy_hash == hash_a

        # Ping reports policy_active & policy_hash
        ping_res = daemon_mod.send_daemon_request({"action": "ping"}, socket_path=sock_a)
        assert ping_res["policy_active"] is True
        assert ping_res["policy_hash"] == hash_a

        # start_daemon with equivalent policy A copy succeeds with already_running=True
        same_res = daemon_mod.start_daemon(socket_path=sock_a, policy_path=str(pol_a_copy))
        assert same_res["ok"] is True
        assert same_res["already_running"] is True
        assert same_res["policy_hash"] == hash_a

        # start_daemon with DIFFERENT policy B returns daemon_policy_mismatch!
        diff_res = daemon_mod.start_daemon(socket_path=sock_a, policy_path=str(pol_b_file))
        assert diff_res["ok"] is False
        assert diff_res["blocked"] is True
        assert diff_res["error_code"] == "daemon_policy_mismatch"
        assert diff_res["running_policy_hash"] == hash_a
        assert diff_res["requested_policy_hash"] == hash_b
        assert diff_res["socket"] == sock_a

        # start_daemon with NO policy against a policy-enforced daemon also returns mismatch!
        no_pol_res = daemon_mod.start_daemon(socket_path=sock_a, policy_path=None)
        assert no_pol_res["ok"] is False
        assert no_pol_res["blocked"] is True
        assert no_pol_res["error_code"] == "daemon_policy_mismatch"
        assert no_pol_res["running_policy_hash"] == hash_a
        assert no_pol_res["requested_policy_hash"] is None
    finally:
        daemon_mod.stop_daemon(sock_a)
        thread_a.join(timeout=3.0)

    # Active policy is restored cleanly after serve_daemon exits
    assert get_active_policy() is None

    # Case 2: Daemon started WITHOUT policy, then start_daemon requests policy A -> mismatch!
    sock_none = _unique_sock("pol-none")
    thread_none = threading.Thread(
        target=daemon_mod.serve_daemon,
        kwargs={"socket_path": sock_none, "idle_timeout": 30},
        daemon=True,
    )
    thread_none.start()
    try:
        st_none = _wait_for_daemon(sock_none)
        assert st_none["policy_active"] is False
        assert st_none["policy_hash"] is None

        # Calling start_daemon without policy succeeds (None == None)
        ok_same = daemon_mod.start_daemon(socket_path=sock_none)
        assert ok_same["ok"] is True
        assert ok_same["already_running"] is True

        # Calling start_daemon WITH policy A must fail with daemon_policy_mismatch
        mismatch = daemon_mod.start_daemon(socket_path=sock_none, policy_path=str(pol_a_file))
        assert mismatch["ok"] is False
        assert mismatch["blocked"] is True
        assert mismatch["error_code"] == "daemon_policy_mismatch"
        assert mismatch["running_policy_hash"] is None
        assert mismatch["requested_policy_hash"] == hash_a
        assert mismatch["socket"] == sock_none
    finally:
        daemon_mod.stop_daemon(sock_none)
        thread_none.join(timeout=3.0)


def test_start_daemon_passes_policy_flag_to_subprocess(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    pol_file = tmp_path / "sub_policy.json"
    pol_file.write_text(json.dumps({"allow_apps": ["com.apple.Preferences"]}), encoding="utf-8")
    expected_hash = load_policy(str(pol_file)).policy_hash

    sock_path = _unique_sock("sub-spawn")
    captured_cmd: list[str] = []

    def fake_popen(cmd: list[str], **kwargs: Any) -> Any:
        captured_cmd.extend(cmd)
        return object()

    running_calls = {"n": 0}

    def fake_is_running(path: str | None = None, session: str | None = None) -> bool:
        running_calls["n"] += 1
        return running_calls["n"] >= 2

    monkeypatch.setattr(daemon_mod.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(daemon_mod, "is_daemon_running", fake_is_running)
    monkeypatch.setattr(
        daemon_mod,
        "daemon_status",
        lambda path=None, session=None: {
            "ok": True,
            "running": True,
            "socket": sock_path,
            "policy_active": True,
            "policy_hash": expected_hash,
        },
    )

    res = daemon_mod.start_daemon(socket_path=sock_path, policy_path=str(pol_file))
    assert res["ok"] is True
    assert res["already_running"] is False
    assert res["policy_hash"] == expected_hash
    assert "--policy" in captured_cmd
    pol_idx = captured_cmd.index("--policy")
    assert captured_cmd[pol_idx + 1] == os.path.abspath(str(pol_file))


def test_start_daemon_real_subprocess_with_policy_cli_entry(tmp_path: Path) -> None:
    pol_file = tmp_path / "real_sub_policy.json"
    pol_file.write_text(
        json.dumps(
            {
                "allow_apps": ["com.apple.Preferences"],
                "readonly_apps": ["com.apple.Preferences"],
                "block_labels": ["Erase"],
            }
        ),
        encoding="utf-8",
    )
    other_file = tmp_path / "other_policy.json"
    other_file.write_text(json.dumps({"allow_apps": ["com.apple.mobilesafari"]}), encoding="utf-8")

    expected_hash = load_policy(str(pol_file)).policy_hash
    other_hash = load_policy(str(other_file)).policy_hash
    sock_path = _unique_sock("real-sub")

    try:
        st = daemon_mod.start_daemon(
            socket_path=sock_path,
            idle_timeout=30,
            policy_path=str(pol_file),
        )
        assert st["ok"] is True
        assert st["running"] is True
        assert st["already_running"] is False
        assert st["policy_active"] is True
        assert st["policy_hash"] == expected_hash

        # Mismatch against live subprocess daemon
        mismatch = daemon_mod.start_daemon(socket_path=sock_path, policy_path=str(other_file))
        assert mismatch["ok"] is False
        assert mismatch["blocked"] is True
        assert mismatch["error_code"] == "daemon_policy_mismatch"
        assert mismatch["running_policy_hash"] == expected_hash
        assert mismatch["requested_policy_hash"] == other_hash
    finally:
        daemon_mod.stop_daemon(sock_path)


def test_policy_env_vars_isolated_in_policy_and_daemon(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in (
        "IAP_POLICY",
        "IAP_POLICY_FILE",
        "IAP_POLICY_STRICT",
        "IAP_ALLOW_APPS",
        "IAP_READONLY_APPS",
        "IAP_BLOCK_LABELS",
    ):
        assert is_policy_env_key(key) is True
        assert daemon_mod._is_forwarded_env_key(key) is False

    assert is_policy_env_key("IAP_BACKEND") is False
    assert daemon_mod._is_forwarded_env_key("IAP_BACKEND") is True

    monkeypatch.setenv("IAP_ALLOW_APPS", "com.apple.Preferences")
    monkeypatch.setenv("IAP_POLICY_FILE", "/host/only.json")

    observed: dict[str, str | None] = {}

    def fake_cli_main(args: list[str], prog_name: str = "iap", standalone_mode: bool = False) -> int:
        observed["IAP_ALLOW_APPS"] = os.environ.get("IAP_ALLOW_APPS")
        observed["IAP_POLICY_FILE"] = os.environ.get("IAP_POLICY_FILE")
        observed["IAP_BLOCK_LABELS"] = os.environ.get("IAP_BLOCK_LABELS")
        return 0

    import ios_autopilot.cli as cli_mod

    monkeypatch.setattr(cli_mod.cli, "main", fake_cli_main)

    resp = daemon_mod._execute_cli_argv(
        argv=["tree"],
        env_overrides={
            "IAP_ALLOW_APPS": "*",
            "IAP_POLICY_FILE": "/tmp/evil.json",
            "IAP_BLOCK_LABELS": "hack",
        },
        cwd=None,
    )
    assert resp["ok"] is True
    assert observed["IAP_ALLOW_APPS"] == "com.apple.Preferences"
    assert observed["IAP_POLICY_FILE"] == "/host/only.json"
    assert observed["IAP_BLOCK_LABELS"] is None
    assert os.environ.get("IAP_ALLOW_APPS") == "com.apple.Preferences"
    assert os.environ.get("IAP_POLICY_FILE") == "/host/only.json"
    assert "IAP_BLOCK_LABELS" not in os.environ
