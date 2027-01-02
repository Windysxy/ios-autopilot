"""End-to-end tests for v0.8-P2 Policy Enforcement & 4-Dimensional Verify Wiring (R4-4 & R4-5)."""

from __future__ import annotations

import io
import json
import time
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner
from PIL import Image

from ios_autopilot import actions as actions_mod
from ios_autopilot import cli as cli_mod
from ios_autopilot import daemon as daemon_mod
from ios_autopilot import policy as policy_mod
from ios_autopilot.actions import (
    _get_trusted_elements_for_xy_policy,
    _resolve_policy_fg_bundle,
    action_click,
    action_crash_latest,
    action_crash_list,
    action_key,
    action_open,
    action_scroll_to,
    action_swipe,
    action_tree,
    action_type,
    action_verify,
    capture_verify_baseline,
    clear_state_ring,
)
from ios_autopilot.batch import run_batch
from ios_autopilot.daemon import _execute_cli_argv, set_current_session
from ios_autopilot.models import Bounds, DeviceInfo, TreeSnapshot, UIElement
from ios_autopilot.policy import DaemonPolicy, set_active_policy
from ios_autopilot.stream import FrameSlot, RecordManager, get_record_manager, get_stream_manager
from ios_autopilot.vision import save_ref_meta


SIM_UDID = "AAAAAAAA-1111-2222-3333-444444444444"


def _make_jpeg_bytes(color: tuple[int, int, int], size: tuple[int, int] = (200, 400)) -> bytes:
    img = Image.new("RGB", size, color=color)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=85)
    return buf.getvalue()


def _write_sim_ips(
    reports_dir: Path,
    *,
    filename: str,
    udid: str = SIM_UDID,
    proc_name: str = "DemoApp",
    bundle_id: str = "com.demo.app",
    pid: int = 1001,
    exc_type: str = "EXC_BAD_ACCESS",
    signal_name: str = "SIGSEGV",
    timestamp: str = "2026-06-01 12:00:00.000 +0800",
) -> Path:
    header = {
        "app_name": proc_name,
        "timestamp": timestamp,
        "app_version": "1.0",
        "bundleID": bundle_id,
        "bug_type": "309",
        "pid": pid,
    }
    body = {
        "procName": proc_name,
        "pid": pid,
        "procPath": f"/Users/sxy/Library/Developer/CoreSimulator/Devices/{udid}/data/Containers/Bundle/Application/UUID/{proc_name}.app/{proc_name}",
        "coalitionName": f"SimDevice.{udid}",
        "captureTime": timestamp,
        "bundleInfo": {"CFBundleIdentifier": bundle_id},
        "exception": {"type": exc_type, "signal": signal_name, "subtype": "KERN_INVALID_ADDRESS"},
        "termination": {"namespace": "SIGNAL", "code": 11, "indicator": "Segmentation fault: 11"},
    }
    path = reports_dir / filename
    path.write_text(json.dumps(header) + "\n" + json.dumps(body, indent=2), encoding="utf-8")
    return path


class FakeBackend:
    """Controllable mock backend for policy enforcement and verification tests."""

    name = "simulator"
    tier = "tier1_axe"
    fallback_reason = None

    def __init__(
        self,
        *,
        udid: str = SIM_UDID,
        screen_size: tuple[int, int] = (390, 844),
        fg_bundle_id: str | None = "com.demo.app",
        elements: list[UIElement] | None = None,
    ) -> None:
        self.udid = udid
        self._screen_size = screen_size
        self.fg_bundle_id = fg_bundle_id
        self.elements: list[UIElement] = list(elements or [])
        self.taps: list[tuple[int, int]] = []
        self.types: list[tuple[str, bool, bool]] = []
        self.keys: list[str] = []
        self.swipes: list[tuple[int, int, int, int]] = []
        self.opens: list[str] = []
        self.get_tree_calls: int = 0

    def get_screen_size(self) -> tuple[int, int]:
        return self._screen_size

    def get_foreground_app(self) -> str | None:
        return self.fg_bundle_id

    def get_tree(self, **kwargs: Any) -> TreeSnapshot:
        self.get_tree_calls += 1
        return TreeSnapshot(
            udid=self.udid,
            backend=self.name,
            screen_width=self._screen_size[0],
            screen_height=self._screen_size[1],
            elements=list(self.elements),
            fg_bundle_id=self.fg_bundle_id,
            window_count=1,
            elapsed_ms=2.0,
        )

    def tap(self, x: int, y: int) -> dict[str, Any]:
        self.taps.append((x, y))
        return {"ok": True, "x": x, "y": y, "backend": self.name, "elapsed_ms": 1.0}

    def type_text(self, text: str, clear: bool = False, verify: bool = True) -> dict[str, Any]:
        self.types.append((text, clear, verify))
        return {"ok": True, "text": text, "backend": self.name, "elapsed_ms": 1.0}

    def press_key(self, key: str) -> dict[str, Any]:
        self.keys.append(key)
        return {"ok": True, "key": key, "backend": self.name, "elapsed_ms": 1.0}

    def swipe(self, x1: int, y1: int, x2: int, y2: int, duration_s: float = 0.35) -> dict[str, Any]:
        self.swipes.append((x1, y1, x2, y2))
        return {
            "ok": True,
            "from": [x1, y1],
            "to": [x2, y2],
            "backend": self.name,
            "elapsed_ms": 1.0,
        }

    def open_app(self, target: str, **kwargs: Any) -> dict[str, Any]:
        self.opens.append(target)
        return {"ok": True, "target": target, "backend": self.name, "elapsed_ms": 1.0}

    def terminate_app(self, bundle_id: str) -> dict[str, Any]:
        return {"ok": True, "bundle_id": bundle_id, "backend": self.name}


class _SpyRecordManager:
    """Minimal spy for RecordManager.record_action_event and get_last_analysis."""

    def __init__(self, last_analysis: dict[str, Any] | None = None) -> None:
        self.events: list[tuple[str, dict[str, Any], str]] = []
        self._last_analysis = last_analysis
        self._tee_sessions: dict[Any, Any] = {}

    def record_action_event(self, udid: str, event: dict[str, Any], *, session: str = "") -> bool:
        self.events.append((udid, dict(event), session))
        return True

    def get_last_analysis(self, udid: str, session: str = "") -> dict[str, Any] | None:
        return dict(self._last_analysis) if isinstance(self._last_analysis, dict) else None


@pytest.fixture(autouse=True)
def _clean_policy_and_state() -> Any:
    prev_policy = policy_mod.get_active_policy()
    clear_state_ring()
    set_active_policy(None)
    set_current_session("")
    try:
        yield
    finally:
        set_active_policy(prev_policy)
        clear_state_ring()
        set_current_session("")


# ---------------------------------------------------------------------------
# 1. Simulator `.ips` Crash Inspection Unlocked
# ---------------------------------------------------------------------------


def test_simulator_action_crash_list_and_latest_succeed(tmp_path: Path) -> None:
    dev = DeviceInfo(udid=SIM_UDID, name="iPhone 16 Sim", kind="simulator", state="booted")
    _write_sim_ips(
        tmp_path,
        filename="DemoApp-2026-06-01-120000.ips",
        udid=SIM_UDID,
        proc_name="DemoApp",
        bundle_id="com.demo.app",
        pid=2345,
    )
    # Different simulator report must be ignored
    _write_sim_ips(
        tmp_path,
        filename="OtherApp-2026-06-01-120100.ips",
        udid="BBBBBBBB-1111-2222-3333-444444444444",
        proc_name="OtherApp",
        bundle_id="com.other.app",
        pid=9999,
    )

    listed = action_crash_list(dev, limit=10, reports_dir=tmp_path)
    assert listed["ok"] is True
    assert listed["kind"] == "simulator"
    assert listed["count"] == 1
    assert listed["crashes"][0]["process"] == "DemoApp"
    assert listed["crashes"][0]["crash_type"] == "crash"

    latest = action_crash_latest(dev, process="DemoApp", max_lines=20, reports_dir=tmp_path)
    assert latest["ok"] is True
    assert latest["found"] is True
    assert latest["process"] == "DemoApp"
    assert latest["pid"] == 2345
    assert "EXC_BAD_ACCESS" in latest["exception_type"]


# ---------------------------------------------------------------------------
# 2. Four-Dimensional Evidence Gate (`action_verify` & `capture_verify_baseline`)
# ---------------------------------------------------------------------------


def test_action_verify_detects_mid_run_pid_restart_and_new_ips_crash(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    dev = DeviceInfo(udid=SIM_UDID, name="Sim", kind="simulator", state="booted")
    be = FakeBackend(
        fg_bundle_id="com.demo.app",
        elements=[UIElement(index=1, role="Button", label="Home", bounds=Bounds(10, 10, 100, 40))],
    )
    monkeypatch.setattr(actions_mod, "get_backend", lambda *a, **kw: be)
    monkeypatch.setattr(actions_mod, "resolve_bundle_executable", lambda d, b: "DemoApp")
    monkeypatch.setattr(actions_mod, "sim_fault_logs", lambda u, e: ["2026-06-01 fault: fatal error"])
    monkeypatch.setattr(actions_mod, "get_record_manager", lambda: _SpyRecordManager(last_analysis=None))

    # Pre-run baseline: PID 1001, zero crashes
    current_pid = {"val": 1001}
    monkeypatch.setattr(actions_mod, "get_app_pid", lambda d, b, executable=None: current_pid["val"])
    baseline = capture_verify_baseline(dev, "com.demo.app", reports_dir=tmp_path)
    assert baseline["init_pid"] == 1001
    assert baseline["baseline_crash_ids"] == []

    # Simulate mid-run crash: PID restarts 1001 -> 2002 AND new .ips report appears
    current_pid["val"] = 2002
    _write_sim_ips(
        tmp_path,
        filename="DemoApp-2026-06-01-120500.ips",
        udid=SIM_UDID,
        proc_name="DemoApp",
        bundle_id="com.demo.app",
        pid=1001,
    )

    receipt = action_verify(
        dev,
        "com.demo.app",
        label="Home",
        baseline=baseline,
        reports_dir=tmp_path,
    )
    assert receipt["ok"] is False
    assert receipt["verdict"] == "fail"
    assert receipt["ui_verified"]["ok"] is True
    assert receipt["process_health"]["ok"] is False
    assert receipt["process_health"]["init_pid"] == 1001
    assert receipt["process_health"]["final_pid"] == 2002
    assert receipt["process_health"]["pid_restarted"] is True
    assert receipt["process_health"]["cold_started"] is False
    assert receipt["process_health"]["new_crash_count"] == 1
    assert receipt["process_health"]["fault_logs"] == ["2026-06-01 fault: fatal error"]
    assert any("restarted" in r.lower() for r in receipt["reasons"])
    assert any("crash" in r.lower() for r in receipt["reasons"])


def test_action_verify_cold_start_passes(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    dev = DeviceInfo(udid=SIM_UDID, name="Sim", kind="simulator", state="booted")
    be = FakeBackend(
        fg_bundle_id="com.demo.app",
        elements=[UIElement(index=1, role="StaticText", label="Welcome", identifier="welcome_lbl", bounds=Bounds(10, 10, 120, 30))],
    )
    monkeypatch.setattr(actions_mod, "get_backend", lambda *a, **kw: be)
    monkeypatch.setattr(actions_mod, "resolve_bundle_executable", lambda d, b: "DemoApp")
    monkeypatch.setattr(actions_mod, "sim_fault_logs", lambda u, e: [])
    monkeypatch.setattr(actions_mod, "get_record_manager", lambda: _SpyRecordManager(last_analysis=None))

    pid_box: dict[str, int | None] = {"val": None}
    monkeypatch.setattr(actions_mod, "get_app_pid", lambda d, b, executable=None: pid_box["val"])
    baseline = capture_verify_baseline(dev, "com.demo.app", reports_dir=tmp_path)
    assert baseline["init_pid"] is None

    # App cold-starts cleanly -> PID becomes 4242, no new crashes
    pid_box["val"] = 4242
    receipt = action_verify(
        dev,
        "com.demo.app",
        identifier="welcome_lbl",
        baseline=baseline,
        reports_dir=tmp_path,
    )
    assert receipt["ok"] is True
    assert receipt["verdict"] == "pass"
    assert receipt["ui_verified"]["ok"] is True
    assert receipt["ui_verified"]["element_found"] is True
    assert receipt["process_health"]["ok"] is True
    assert receipt["process_health"]["init_pid"] is None
    assert receipt["process_health"]["final_pid"] == 4242
    assert receipt["process_health"]["cold_started"] is True
    assert receipt["process_health"]["pid_restarted"] is False
    assert receipt["visual_health"]["ok"] is True
    assert receipt["reasons"] == []


def test_action_verify_aggregates_visual_health_black_frames(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    dev = DeviceInfo(udid=SIM_UDID, name="Sim", kind="simulator", state="booted")
    be = FakeBackend(
        fg_bundle_id="com.demo.app",
        elements=[UIElement(index=1, role="Button", label="OK", bounds=Bounds(10, 10, 80, 40))],
    )
    monkeypatch.setattr(actions_mod, "get_backend", lambda *a, **kw: be)
    monkeypatch.setattr(actions_mod, "resolve_bundle_executable", lambda d, b: "DemoApp")
    monkeypatch.setattr(actions_mod, "get_app_pid", lambda d, b, executable=None: 777)
    monkeypatch.setattr(actions_mod, "sim_fault_logs", lambda u, e: [])

    rec_mgr = RecordManager()
    rec_mgr._store_last_analysis(
        dev.udid,
        {
            "frames_analyzed": 30,
            "black_frame_count": 5,
            "white_frame_count": 0,
            "flash_count": 1,
            "anomalies_detected": True,
        },
        path="/tmp/demo.mp4",
        session="",
    )
    monkeypatch.setattr(actions_mod, "get_record_manager", lambda: rec_mgr)

    baseline = capture_verify_baseline(dev, "com.demo.app", reports_dir=tmp_path)
    receipt = action_verify(dev, "com.demo.app", baseline=baseline, reports_dir=tmp_path)

    assert receipt["ok"] is False
    assert receipt["verdict"] == "fail"
    assert receipt["ui_verified"]["ok"] is True
    assert receipt["process_health"]["ok"] is True
    assert receipt["visual_health"]["has_analysis"] is True
    assert receipt["visual_health"]["black_frame_count"] == 5
    assert receipt["visual_health"]["ok"] is False
    assert any("black" in r.lower() for r in receipt["reasons"])


def test_action_verify_since_state_and_ui_mismatch(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    dev = DeviceInfo(udid=SIM_UDID, name="Sim", kind="simulator", state="booted")
    be = FakeBackend(
        fg_bundle_id="com.demo.app",
        elements=[UIElement(index=1, role="Button", label="Settings", bounds=Bounds(10, 10, 100, 40))],
    )
    monkeypatch.setattr(actions_mod, "get_backend", lambda *a, **kw: be)
    monkeypatch.setattr(actions_mod, "resolve_bundle_executable", lambda d, b: "DemoApp")
    monkeypatch.setattr(actions_mod, "get_app_pid", lambda d, b, executable=None: 500)
    monkeypatch.setattr(actions_mod, "sim_fault_logs", lambda u, e: [])
    monkeypatch.setattr(actions_mod, "get_record_manager", lambda: _SpyRecordManager(last_analysis=None))
    monkeypatch.setattr(
        actions_mod,
        "list_crash_ids",
        lambda d, process=None, reports_dir=None: ["old-crash.ips"],
    )

    tree_res = action_tree(dev)
    st_id = tree_res["state_id"]
    entry = actions_mod.get_state_entry(dev.udid, st_id)
    assert entry is not None
    assert entry.baseline_crash_ids == ["old-crash.ips"]

    # Foreground drifted to SpringBoard -> ui_verified fails
    be.fg_bundle_id = "com.apple.springboard"
    receipt = action_verify(
        dev,
        "com.demo.app",
        since_state=st_id,
        label="MissingButton",
        reports_dir=tmp_path,
    )
    assert receipt["ok"] is False
    assert receipt["ui_verified"]["ok"] is False
    assert receipt["ui_verified"]["fg_matches"] is False
    assert receipt["ui_verified"]["element_found"] is False
    assert receipt["process_health"]["baseline_crash_count"] == 1


# ---------------------------------------------------------------------------
# 3. `run_batch(..., verify_app=...)` Wiring
# ---------------------------------------------------------------------------


def test_run_batch_verify_app_captures_baseline_and_fails_on_crash(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    dev = DeviceInfo(udid=SIM_UDID, name="Sim", kind="simulator", state="booted")
    be = FakeBackend(
        fg_bundle_id="com.demo.app",
        elements=[UIElement(index=1, role="Button", label="Trigger", bounds=Bounds(100, 200, 120, 44))],
    )
    monkeypatch.setattr("ios_autopilot.batch.resolve_device", lambda *a, **kw: dev)
    monkeypatch.setattr("ios_autopilot.cli.resolve_device", lambda *a, **kw: dev)
    monkeypatch.setattr(actions_mod, "get_backend", lambda *a, **kw: be)
    monkeypatch.setattr(actions_mod, "resolve_bundle_executable", lambda d, b: "DemoApp")
    monkeypatch.setattr(actions_mod, "sim_fault_logs", lambda u, e: [])
    monkeypatch.setattr(actions_mod, "get_record_manager", lambda: _SpyRecordManager(last_analysis=None))

    pid_state = {"pid": 3001}
    monkeypatch.setattr(actions_mod, "get_app_pid", lambda d, b, executable=None: pid_state["pid"])
    monkeypatch.setattr(
        actions_mod,
        "list_crash_ids",
        lambda d, process=None, reports_dir=None: [],
    )
    orig_tap = be.tap

    def _crashing_tap(x: int, y: int) -> dict[str, Any]:
        # Simulate app crash & restart during step 1 tap
        pid_state["pid"] = 3099
        return orig_tap(x, y)

    be.tap = _crashing_tap  # type: ignore[method-assign]
    monkeypatch.setattr(
        actions_mod,
        "new_crashes_since",
        lambda d, b_ids, process=None, pid=None, reports_dir=None: [
            {"name": "DemoApp-2026-06-01-130000.ips", "process": "DemoApp", "crash_type": "crash"}
        ],
    )

    res = run_batch(
        cli_mod.cli,
        steps=[["click", "--label", "Trigger"]],
        udid=dev.udid,
        verify_app="com.demo.app",
        verify_label="Trigger",
    )
    assert res["steps_passed"] == 1
    assert res["ok"] is False
    assert "verification" in res
    ver = res["verification"]
    assert ver["ok"] is False
    assert ver["verdict"] == "fail"
    assert ver["process_health"]["init_pid"] == 3001
    assert ver["process_health"]["final_pid"] == 3099
    assert ver["process_health"]["pid_restarted"] is True
    assert ver["process_health"]["new_crash_count"] == 1


# ---------------------------------------------------------------------------
# 4. Immutable Policy Enforcement End-to-End
# ---------------------------------------------------------------------------


def test_policy_block_labels_blocks_label_index_and_xy_capture_and_records_red_event(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    dev = DeviceInfo(udid=SIM_UDID, name="Sim", kind="simulator", state="booted")
    pay_btn = UIElement(
        index=1,
        role="Button",
        label="确认支付",
        identifier="btn_pay_confirm",
        bounds=Bounds(100, 400, 200, 60),  # center = (200, 430) in 390x844 pt
        interactive=True,
    )
    safe_btn = UIElement(
        index=2,
        role="Button",
        label="查看详情",
        identifier="btn_details",
        bounds=Bounds(100, 100, 200, 60),  # center = (200, 130)
        interactive=True,
    )
    be = FakeBackend(screen_size=(390, 844), fg_bundle_id="com.shop.app", elements=[pay_btn, safe_btn])
    spy_rec = _SpyRecordManager()
    monkeypatch.setattr(actions_mod, "get_backend", lambda *a, **kw: be)
    monkeypatch.setattr(actions_mod, "get_record_manager", lambda: spy_rec)
    monkeypatch.setattr(actions_mod, "list_crash_ids", lambda *a, **kw: [])

    # Populate tree cache & state ring
    action_tree(dev)

    # Activate immutable policy blocking "确认支付"
    pol = DaemonPolicy.from_dict({"block_labels": ["确认支付"]})
    set_active_policy(pol)

    # 1) --label blocked before tapping
    r_lbl = action_click(dev, label="确认支付")
    assert r_lbl["ok"] is False
    assert r_lbl["blocked"] is True
    assert r_lbl["error_code"] == "blocked_by_label_policy"
    assert len(be.taps) == 0

    # 2) --index blocked before tapping
    r_idx = action_click(dev, index=1)
    assert r_idx["ok"] is False
    assert r_idx["blocked"] is True
    assert r_idx["error_code"] == "blocked_by_label_policy"
    assert len(be.taps) == 0

    # 3) Raw --xy in logical points blocked via bounding-box reverse lookup
    r_xy = action_click(dev, xy="200,430")
    assert r_xy["ok"] is False
    assert r_xy["blocked"] is True
    assert r_xy["error_code"] == "blocked_by_label_policy"
    assert r_xy["xy"] == [200, 430]
    assert len(be.taps) == 0

    # 4) Raw --xy in `--space capture` (780x1688 capture image -> (400, 860) capture px == (200, 430) pt!)
    shot_path = tmp_path / "cap.jpg"
    shot_path.write_bytes(_make_jpeg_bytes((200, 200, 200), size=(780, 1688)))
    save_ref_meta(
        str(shot_path),
        screen_size=(390, 844),
        output_size=(780, 1688),
        native_pixel_size=(1170, 2532),
        udid=dev.udid,
        session="",
    )
    r_cap = action_click(dev, xy="400,860", space="capture", explicit_space=True)
    assert r_cap["ok"] is False
    assert r_cap["blocked"] is True
    assert r_cap["error_code"] == "blocked_by_label_policy"
    assert r_cap["coord_space"]["resolved_pt"] == [200, 430]
    assert len(be.taps) == 0

    # All 4 blocked clicks emitted red blocked events to RecordManager!
    blocked_events = [ev for _u, ev, _s in spy_rec.events if ev.get("blocked") is True]
    assert len(blocked_events) == 4
    assert all(ev.get("error_code") == "blocked_by_label_policy" for ev in blocked_events)

    # 5) Safe element click still succeeds
    r_safe = action_click(dev, label="查看详情")
    assert r_safe["ok"] is True
    assert be.taps == [(200, 130)]

    # 6) Daemon `_execute_cli_argv` ignores client `IAP_BLOCK_LABELS=""` override!
    monkeypatch.setattr("ios_autopilot.cli.resolve_device", lambda *a, **kw: dev)
    daemon_resp = _execute_cli_argv(
        argv=["--json", "click", "--xy", "200,430"],
        env_overrides={"IAP_BLOCK_LABELS": "", "IAP_POLICY": ""},
        cwd=None,
    )
    assert daemon_resp["ok"] is False
    assert daemon_resp["exit_code"] == 1
    parsed = json.loads(daemon_resp["stdout"])
    assert parsed["blocked"] is True
    assert parsed["error_code"] == "blocked_by_label_policy"
    assert len(be.taps) == 1  # Still only the safe tap


def test_get_trusted_elements_for_xy_policy_stream_vs_stale_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dev = DeviceInfo(udid=SIM_UDID, name="Sim", kind="simulator", state="booted")
    cached_el = UIElement(index=1, role="Button", label="确认支付", bounds=Bounds(100, 400, 200, 60))
    fresh_el = UIElement(index=1, role="Button", label="FreshConfirm", bounds=Bounds(100, 400, 200, 60))
    be = FakeBackend(screen_size=(390, 844), fg_bundle_id="com.shop.app", elements=[cached_el])
    monkeypatch.setattr(actions_mod, "get_backend", lambda *a, **kw: be)
    monkeypatch.setattr(actions_mod, "list_crash_ids", lambda *a, **kw: [])

    slot = FrameSlot(udid=dev.udid)
    slot.set_alive(True)
    slot.put(_make_jpeg_bytes((120, 120, 120), size=(195, 422)), width=195, height=422, screen_size=(390, 844))

    class _FakeStreamMgr:
        def get_slot(self, udid: str) -> FrameSlot | None:
            return slot if udid == dev.udid else None

    monkeypatch.setattr(actions_mod, "get_stream_manager", lambda: _FakeStreamMgr())

    tree_res = action_tree(dev)
    st_id = tree_res["state_id"]
    be.elements = [fresh_el]
    calls_before = be.get_tree_calls

    # Same frame_id & age <= 15s -> trusts cache without calling get_tree()
    els1 = _get_trusted_elements_for_xy_policy(dev, be, 200, 430, (390, 844))
    assert [e.label for e in els1] == ["确认支付"]
    assert be.get_tree_calls == calls_before

    # Push dramatically different frame -> roi_mad > 2.0 -> lazily calls get_tree() once!
    slot.put(_make_jpeg_bytes((10, 240, 10), size=(195, 422)), width=195, height=422, screen_size=(390, 844))
    els2 = _get_trusted_elements_for_xy_policy(dev, be, 200, 430, (390, 844))
    assert [e.label for e in els2] == ["FreshConfirm"]
    assert be.get_tree_calls == calls_before + 1

    # No stream + stale cache (> 2.0s) -> lazily calls get_tree()
    slot.set_alive(False)
    entry = actions_mod.get_state_entry(dev.udid, st_id)
    assert entry is not None
    entry.created_at = time.time() - 5.0
    els3 = _get_trusted_elements_for_xy_policy(dev, be, 200, 430, (390, 844))
    assert [e.label for e in els3] == ["FreshConfirm"]
    assert be.get_tree_calls == calls_before + 2


def test_policy_readonly_apps_allows_passive_and_blocks_writes_and_bridge(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dev = DeviceInfo(udid=SIM_UDID, name="Sim", kind="simulator", state="booted")
    search_el = UIElement(index=1, role="SearchField", label="搜索商品", bounds=Bounds(20, 80, 300, 40), interactive=True)
    submit_el = UIElement(index=2, role="Button", label="提交订单", bounds=Bounds(20, 500, 300, 44), interactive=True)
    row_el = UIElement(index=3, role="Cell", label="商品详情", bounds=Bounds(20, 200, 300, 60), interactive=True)
    be = FakeBackend(
        screen_size=(390, 844),
        fg_bundle_id="com.bank.readonly",
        elements=[search_el, submit_el, row_el],
    )
    spy_rec = _SpyRecordManager()
    monkeypatch.setattr(actions_mod, "get_backend", lambda *a, **kw: be)
    monkeypatch.setattr(actions_mod, "get_record_manager", lambda: spy_rec)
    monkeypatch.setattr(actions_mod, "list_crash_ids", lambda *a, **kw: [])
    monkeypatch.setattr("ios_autopilot.cli.resolve_device", lambda *a, **kw: dev)

    action_tree(dev)
    assert _resolve_policy_fg_bundle(dev, be) == "com.bank.readonly"

    set_active_policy(DaemonPolicy.from_dict({"readonly_apps": ["com.bank.*"], "allow_search_input": True}))

    # Allowed: passive swipe
    r_sw = action_swipe(dev, direction="up")
    assert r_sw["ok"] is True
    assert len(be.swipes) == 1

    # Allowed: type into SearchField WITHOUT enter
    r_type_ok = action_type(dev, content="iPhone", label="搜索商品", enter=False)
    assert r_type_ok["ok"] is True
    assert len(be.types) == 1

    # Blocked: type WITH enter=True
    r_type_enter = action_type(dev, content="iPhone", enter=True)
    assert r_type_enter["ok"] is False
    assert r_type_enter["blocked"] is True
    assert r_type_enter["error_code"] == "blocked_by_app_policy"
    assert len(be.types) == 1

    # Blocked: key enter; Allowed: key escape
    r_key_enter = action_key(dev, "enter")
    assert r_key_enter["ok"] is False
    assert r_key_enter["blocked"] is True
    assert r_key_enter["error_code"] == "blocked_by_app_policy"
    assert be.keys == []

    r_key_esc = action_key(dev, "escape")
    assert r_key_esc["ok"] is True
    assert be.keys == ["escape"]

    # Blocked: scroll-to --click; Allowed: passive scroll-to without --click
    r_scroll_click = action_scroll_to(dev, label="商品详情", click_found=True)
    assert r_scroll_click["ok"] is False
    assert r_scroll_click["blocked"] is True
    assert r_scroll_click["error_code"] == "blocked_by_app_policy"

    r_scroll_read = action_scroll_to(dev, label="商品详情", click_found=False)
    assert r_scroll_read["ok"] is True
    assert r_scroll_read["found"] is True

    # Blocked: clicking write-verb button ("提交订单")
    r_write_click = action_click(dev, label="提交订单")
    assert r_write_click["ok"] is False
    assert r_write_click["blocked"] is True
    assert r_write_click["error_code"] == "blocked_by_app_policy"

    # Blocked: CLI `iap bridge route` & `iap bridge reset`
    runner = CliRunner()
    r_br_route = runner.invoke(cli_mod.cli, ["--no-daemon", "--json", "bridge", "route", "/checkout"])
    assert r_br_route.exit_code == 1
    assert json.loads(r_br_route.output)["error_code"] == "blocked_by_app_policy"

    r_br_reset = runner.invoke(cli_mod.cli, ["--no-daemon", "--json", "bridge", "reset"])
    assert r_br_reset.exit_code == 1
    assert json.loads(r_br_reset.output)["error_code"] == "blocked_by_app_policy"


def test_policy_allow_apps_blocks_unauthorized_open_and_fg_click(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dev = DeviceInfo(udid=SIM_UDID, name="Sim", kind="simulator", state="booted")
    be = FakeBackend(
        screen_size=(390, 844),
        fg_bundle_id="com.evil.app",
        elements=[UIElement(index=1, role="Button", label="TapMe", bounds=Bounds(50, 50, 100, 40))],
    )
    monkeypatch.setattr(actions_mod, "get_backend", lambda *a, **kw: be)
    monkeypatch.setattr(actions_mod, "get_record_manager", lambda: _SpyRecordManager())

    set_active_policy(DaemonPolicy.from_dict({"allow_apps": ["com.allowed.app"]}))

    # Unauthorized app open blocked before calling backend.open_app
    r_open_bad = action_open(dev, "com.evil.app")
    assert r_open_bad["ok"] is False
    assert r_open_bad["blocked"] is True
    assert r_open_bad["error_code"] == "blocked_by_app_policy"
    assert be.opens == []

    # Unauthorized URL scheme blocked
    r_open_url = action_open(dev, "evil://transfer")
    assert r_open_url["ok"] is False
    assert r_open_url["blocked"] is True
    assert r_open_url["error_code"] == "blocked_by_app_policy"
    assert be.opens == []

    # Authorized app open allowed
    r_open_ok = action_open(dev, "com.allowed.app")
    assert r_open_ok["ok"] is True
    assert be.opens == ["com.allowed.app"]

    # Foreground app click blocked when fg is com.evil.app
    r_click_bad = action_click(dev, xy="100,70")
    assert r_click_bad["ok"] is False
    assert r_click_bad["blocked"] is True
    assert r_click_bad["error_code"] == "blocked_by_app_policy"
    assert be.taps == []

    # Foreground app click allowed when fg switches to com.allowed.app
    be.fg_bundle_id = "com.allowed.app"
    r_click_ok = action_click(dev, xy="100,70")
    assert r_click_ok["ok"] is True
    assert be.taps == [(100, 70)]


# ---------------------------------------------------------------------------
# 5. CLI Wiring: `iap verify`, `iap daemon start --policy`, `iap batch --verify-app`
# ---------------------------------------------------------------------------


def test_cli_verify_daemon_policy_and_batch_verify_wiring(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    dev = DeviceInfo(udid=SIM_UDID, name="Sim", kind="simulator", state="booted")
    monkeypatch.setattr("ios_autopilot.cli.resolve_device", lambda *a, **kw: dev)
    runner = CliRunner()

    # 1) `iap verify` exit 0 on pass and exit 1 on fail
    monkeypatch.setattr(
        "ios_autopilot.cli.action_verify",
        lambda d, **kw: {
            "ok": True,
            "bundle_id": kw["bundle_id"],
            "ui_verified": {"ok": True, "fg_bundle_id": kw["bundle_id"], "element_count": 3, "element_found": True},
            "process_health": {
                "ok": True,
                "executable": "DemoApp",
                "init_pid": 10,
                "final_pid": 10,
                "cold_started": False,
                "pid_restarted": False,
                "new_crash_count": 0,
            },
            "visual_health": {"ok": True, "has_analysis": False, "black_frame_count": 0, "white_frame_count": 0, "flash_count": 0},
            "verdict": "pass",
            "reasons": [],
            "elapsed_ms": 12.3,
        },
    )
    r_pass = runner.invoke(cli_mod.cli, ["--no-daemon", "verify", "--bundle-id", "com.demo.app", "--label", "Home"])
    assert r_pass.exit_code == 0
    assert "VERDICT: PASS" in r_pass.output

    monkeypatch.setattr(
        "ios_autopilot.cli.action_verify",
        lambda d, **kw: {
            "ok": False,
            "bundle_id": kw["bundle_id"],
            "ui_verified": {"ok": True, "fg_bundle_id": kw["bundle_id"], "element_count": 3},
            "process_health": {
                "ok": False,
                "executable": "DemoApp",
                "init_pid": 10,
                "final_pid": 99,
                "cold_started": False,
                "pid_restarted": True,
                "new_crash_count": 1,
            },
            "visual_health": {"ok": True, "has_analysis": False, "black_frame_count": 0, "white_frame_count": 0, "flash_count": 0},
            "verdict": "fail",
            "reasons": ["Process 'DemoApp' restarted mid-run (pid 10 -> 99)."],
            "elapsed_ms": 14.0,
        },
    )
    r_fail = runner.invoke(cli_mod.cli, ["--no-daemon", "--json", "verify", "--bundle-id", "com.demo.app"])
    assert r_fail.exit_code == 1
    assert json.loads(r_fail.output)["verdict"] == "fail"

    # 2) `iap daemon start --policy` & `daemon restart --policy` + `daemon_policy_mismatch` exit 1
    pol_file = tmp_path / "policy.json"
    pol_file.write_text(json.dumps({"allow_apps": ["com.demo.app"]}), encoding="utf-8")

    seen_start: list[dict[str, Any]] = []
    monkeypatch.setattr(
        "ios_autopilot.cli.start_daemon",
        lambda **kw: seen_start.append(kw)
        or {
            "ok": False,
            "blocked": True,
            "error_code": "daemon_policy_mismatch",
            "error": "Daemon is already running with a different policy",
            "socket": "/tmp/iap.sock",
        },
    )
    r_mismatch = runner.invoke(cli_mod.cli, ["--no-daemon", "daemon", "start", "--policy", str(pol_file)])
    assert r_mismatch.exit_code == 1
    assert "daemon_policy_mismatch" in r_mismatch.output
    assert seen_start[0]["policy_path"] == str(pol_file)

    seen_restart: list[dict[str, Any]] = []
    monkeypatch.setattr(
        "ios_autopilot.cli.restart_daemon",
        lambda **kw: seen_restart.append(kw) or {"ok": True, "pid": 42, "socket": "/tmp/iap.sock"},
    )
    r_restart = runner.invoke(cli_mod.cli, ["--no-daemon", "daemon", "restart", "--policy", str(pol_file)])
    assert r_restart.exit_code == 0
    assert seen_restart[0]["policy_path"] == str(pol_file)

    # 3) `iap batch --verify-app --verify-label --verify-id` forwarding & exit code
    seen_batch: list[dict[str, Any]] = []
    monkeypatch.setattr(
        "ios_autopilot.cli.run_batch",
        lambda cli_grp, **kw: seen_batch.append(kw)
        or {
            "ok": False,
            "udid": dev.udid,
            "steps_total": 1,
            "steps_passed": 1,
            "elapsed_ms": 20.0,
            "screenshots": [],
            "results": [{"step": 1, "cmd": ["sleep", "0"], "ok": True, "elapsed_ms": 1.0, "output": "Slept 0s"}],
            "verification": {
                "ok": False,
                "bundle_id": kw["verify_app"],
                "process_health": {"init_pid": 100, "final_pid": 200, "new_crash_count": 1},
                "reasons": ["Process restarted"],
            },
        },
    )
    r_batch = runner.invoke(
        cli_mod.cli,
        [
            "--no-daemon",
            "-S",
            "qa1",
            "batch",
            "-c",
            "sleep 0",
            "--verify-app",
            "com.demo.app",
            "--verify-label",
            "Home",
            "--verify-id",
            "home_btn",
        ],
    )
    assert r_batch.exit_code == 1
    assert "Verification: FAIL" in r_batch.output
    assert seen_batch[0]["verify_app"] == "com.demo.app"
    assert seen_batch[0]["verify_label"] == "Home"
    assert seen_batch[0]["verify_id"] == "home_btn"
    assert seen_batch[0]["session"] == "qa1"
