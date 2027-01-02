"""Regression tests for v0.8 QA-reproduced defects (Builder A: P0-1, P0-3, P1-4, P1-5, P1-6, P2-8, P2-9)."""

from __future__ import annotations

import io
import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner
from PIL import Image

from ios_autopilot import actions as actions_mod
from ios_autopilot import cli as cli_mod
from ios_autopilot import daemon as daemon_mod
from ios_autopilot import stream as stream_mod
from ios_autopilot import ui_tree as ui_tree_mod
from ios_autopilot import vision as vision_mod
from ios_autopilot.actions import (
    _capture_fresh_guard_frame,
    _register_state_snapshot,
    action_observe,
    action_snap,
    action_terminate,
    action_verify,
    clear_state_ring,
    get_state_entry,
)
from ios_autopilot.cli import cli
from ios_autopilot.device import DeviceInfo
from ios_autopilot.models import Bounds, TreeSnapshot, UIElement
from ios_autopilot.policy import DaemonPolicy, set_active_policy
from ios_autopilot.stream import FrameData, FrameSlot, RecordManager
from ios_autopilot.ui_tree import load_element_cache
from ios_autopilot.vision import load_latest_ref_meta, load_ref_meta, save_ref_meta


def _make_jpeg_bytes(size: tuple[int, int] = (540, 1174), color: tuple[int, int, int] = (40, 90, 160)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color=color).save(buf, format="JPEG", quality=75)
    return buf.getvalue()


def _make_sim(udid: str = "SIM-QA-0001") -> DeviceInfo:
    return DeviceInfo(
        udid=udid,
        name="iPhone 16 Pro",
        kind="simulator",
        state="Booted",
        os_version="18.2",
        model="iPhone 16 Pro",
    )


def _make_phys(udid: str = "PHYS-QA-0001") -> DeviceInfo:
    return DeviceInfo(
        udid=udid,
        name="Test iPhone",
        kind="physical",
        state="Connected",
        os_version="18.2",
        model="iPhone17,1",
    )


class _DummyBackend:
    name = "axe"
    tier = "full"
    fallback_reason = None

    def __init__(
        self,
        device: DeviceInfo,
        *,
        elements: list[UIElement] | None = None,
        warnings: list[str] | None = None,
        fg_bundle_id: str | None = "com.demo.app",
        screen_size: tuple[int, int] = (402, 874),
        native_size: tuple[int, int] = (1206, 2622),
    ) -> None:
        self.device = device
        self.elements = list(elements or [])
        self.warnings = list(warnings or [])
        self.fg_bundle_id = fg_bundle_id
        self.screen_size = screen_size
        self.native_size = native_size
        self.tree_calls: list[dict[str, Any]] = []
        self.screenshot_calls = 0
        self.terminated: list[str] = []

    def get_screen_size(self) -> tuple[int, int]:
        return self.screen_size

    def get_foreground_app(self) -> str | None:
        return self.fg_bundle_id

    def get_tree(
        self,
        interactive_only: bool = False,
        include_containers: bool = False,
        top_window: bool = False,
        max_elements: int = 120,
    ) -> TreeSnapshot:
        self.tree_calls.append(
            {
                "interactive_only": interactive_only,
                "include_containers": include_containers,
                "top_window": top_window,
                "max_elements": max_elements,
            }
        )
        els = [e for e in self.elements if (not interactive_only or e.interactive)]
        return TreeSnapshot(
            udid=self.device.udid,
            backend=self.name,
            screen_width=self.screen_size[0],
            screen_height=self.screen_size[1],
            elements=els,
            fg_bundle_id=self.fg_bundle_id,
            window_count=1,
            warnings=list(self.warnings),
        )

    def screenshot(self, out_path: str) -> None:
        self.screenshot_calls += 1
        Image.new("RGB", self.native_size, color=(60, 120, 180)).save(out_path, format="PNG")

    def terminate_app(self, bundle_id: str) -> dict[str, Any]:
        self.terminated.append(bundle_id)
        return {"ok": True, "udid": self.device.udid, "bundle_id": bundle_id, "backend": self.name}


def _write_sim_ips(
    directory: Path,
    *,
    filename: str,
    udid: str,
    process: str,
    bundle_id: str,
    timestamp_str: str,
    mtime: float | None = None,
) -> Path:
    header = {
        "app_name": process,
        "timestamp": timestamp_str,
        "bundleID": bundle_id,
        "bug_type": "309",
    }
    body = {
        "procName": process,
        "pid": 1234,
        "captureTime": timestamp_str,
        "coalitionName": f"SimDevice.{udid}.{bundle_id}",
        "procPath": f"/Users/test/Library/Developer/CoreSimulator/Devices/{udid}/data/Containers/Bundle/{process}.app/{process}",
        "exception": {"type": "EXC_CRASH", "signal": "SIGABRT"},
        "termination": {"namespace": "SIGNAL", "code": 6, "indicator": "Abort trap: 6"},
    }
    p = directory / filename
    p.write_text(json.dumps(header) + "\n" + json.dumps(body), encoding="utf-8")
    if mtime is not None:
        os.utime(p, (mtime, mtime))
    return p


@pytest.fixture(autouse=True)
def _reset_globals():
    clear_state_ring()
    set_active_policy(None)
    daemon_mod.set_current_session("")
    yield
    clear_state_ring()
    set_active_policy(None)
    daemon_mod.set_current_session("")


# ---------------------------------------------------------------------------
# P0-1: action_observe(..., force_snap=True) / blind-spot observe must NEVER
# clobber disk element cache state_id with None; standalone snap --som MUST
# register a valid state_id.
# ---------------------------------------------------------------------------


def _patch_ui_cache(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(
        ui_tree_mod,
        "_cache_path",
        lambda udid, session=None: cache_dir / f"{udid}{f'-{session}' if session else ''}.json",
    )


def test_p0_1_observe_force_snap_and_blind_spot_preserve_disk_cache_state_id(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _patch_ui_cache(monkeypatch, tmp_path)
    monkeypatch.setattr(vision_mod, "_ref_meta_dir", lambda: tmp_path / "refs")

    dev = _make_sim("SIM-P0-1")
    elements = [
        UIElement(index=1, role="StaticText", label="Header", bounds=Bounds(10, 40, 200, 30), interactive=False),
        UIElement(index=2, role="Button", label="Submit", bounds=Bounds(10, 100, 160, 44), interactive=True),
    ]
    be = _DummyBackend(dev, elements=elements)
    monkeypatch.setattr(actions_mod, "get_backend", lambda *a, **kw: be)
    monkeypatch.setattr(actions_mod.get_stream_manager(), "get_slot", lambda _u: None)

    # 1. observe(..., force_snap=True)
    res = action_observe(dev, force_snap=True, max_width=540, quality=60)
    assert res["ok"] is True
    obs_state_id = res["state_id"]
    assert obs_state_id and obs_state_id.startswith("st_")
    assert res["screenshot"]["som"] is True
    assert res["screenshot"].get("state_id") == obs_state_id
    # Reused captured snap instead of calling get_tree(interactive_only=True) again
    assert len(be.tree_calls) == 1

    cached = load_element_cache(dev.udid)
    assert cached is not None
    assert cached["state_id"] == obs_state_id
    assert len(cached["elements"]) == 2  # Full tree preserved, not clobbered by interactive-only SoM

    # 2. Blind-spot observe (opaque_ui warning triggers auto-snap)
    be_opaque = _DummyBackend(dev, elements=elements, warnings=["opaque_ui: MetalView covers viewport"])
    monkeypatch.setattr(actions_mod, "get_backend", lambda *a, **kw: be_opaque)
    res_blind = action_observe(dev, force_snap=False, max_width=540, quality=60)
    blind_state_id = res_blind["state_id"]
    assert blind_state_id and blind_state_id.startswith("st_")
    assert res_blind["screenshot"]["som"] is True
    assert len(be_opaque.tree_calls) == 1

    cached_blind = load_element_cache(dev.udid)
    assert cached_blind is not None
    assert cached_blind["state_id"] == blind_state_id
    assert len(cached_blind["elements"]) == 2


def test_p0_1_standalone_snap_som_registers_valid_state_id(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _patch_ui_cache(monkeypatch, tmp_path)
    monkeypatch.setattr(vision_mod, "_ref_meta_dir", lambda: tmp_path / "refs")

    dev = _make_sim("SIM-P0-1-SOM")
    elements = [
        UIElement(index=1, role="Button", label="Play", bounds=Bounds(40, 200, 120, 44), interactive=True),
    ]
    be = _DummyBackend(dev, elements=elements)
    monkeypatch.setattr(actions_mod, "get_backend", lambda *a, **kw: be)
    monkeypatch.setattr(actions_mod.get_stream_manager(), "get_slot", lambda _u: None)

    out_jpg = str(tmp_path / "som.jpg")
    res = action_snap(dev, som=True, out_path=out_jpg, max_width=540, quality=60)
    assert res["ok"] is True
    assert res["som"] is True
    som_sid = res.get("state_id")
    assert som_sid and som_sid.startswith("st_")

    cached = load_element_cache(dev.udid)
    assert cached is not None
    assert cached["state_id"] == som_sid
    assert get_state_entry(dev.udid, som_sid) is not None


# ---------------------------------------------------------------------------
# P0-3: DaemonPolicy enforcement on `bridge call`, `terminate`, and `sim terminate`
# ---------------------------------------------------------------------------


def test_p0_3_daemon_policy_blocks_bridge_call_terminate_and_sim_terminate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dev = _make_sim("SIM-P0-3")
    policy = DaemonPolicy(
        allow_apps=("com.example.readonly", "com.example.writable"),
        readonly_apps=("com.example.readonly",),
    )
    set_active_policy(policy)

    fg_holder = {"bundle": "com.example.other"}
    be = _DummyBackend(dev, fg_bundle_id=fg_holder["bundle"])
    monkeypatch.setattr(actions_mod, "get_backend", lambda *a, **kw: be)
    monkeypatch.setattr(cli_mod, "_device", lambda ctx: dev)

    bridge_calls: list[tuple[str, str, Any]] = []

    class _FakeBridge:
        def call(self, path: str, method: str = "GET", body: Any = None) -> dict[str, Any]:
            bridge_calls.append((method, path, body))
            return {"ok": True, "elapsed_ms": 1.2, "data": {"path": path, "method": method}}

    monkeypatch.setattr(cli_mod, "_bridge_client", lambda ctx: _FakeBridge())

    sim_term_calls: list[tuple[str, str]] = []

    def _fake_sim_terminate(udid: str, bundle_id: str) -> dict[str, Any]:
        sim_term_calls.append((udid, bundle_id))
        return {"ok": True, "udid": udid, "bundle_id": bundle_id, "via": "simctl"}

    monkeypatch.setattr(actions_mod, "sim_terminate", _fake_sim_terminate)
    monkeypatch.setattr(cli_mod, "sim_terminate", _fake_sim_terminate)

    runner = CliRunner()

    # --- 1. bridge call ---
    # 1a. Foreground app outside allow_apps -> blocked even for GET
    be.fg_bundle_id = "com.example.other"
    r = runner.invoke(cli, ["--no-daemon", "--json", "bridge", "call", "/debug/state"])
    assert r.exit_code == 1
    payload = json.loads(r.output)
    assert payload["blocked"] is True
    assert payload["error_code"] == "blocked_by_app_policy"
    assert bridge_calls == []

    # 1b. Foreground app is readonly: GET /debug/countries is allowed
    be.fg_bundle_id = "com.example.readonly"
    r_ok = runner.invoke(cli, ["--no-daemon", "--json", "bridge", "call", "/debug/countries"])
    assert r_ok.exit_code == 0, r_ok.output
    assert len(bridge_calls) == 1

    # 1c. Readonly app: POST /debug/items -> blocked
    r_post = runner.invoke(
        cli, ["--no-daemon", "--json", "bridge", "call", "-X", "POST", "/debug/items", "--body", '{"x": 1}']
    )
    assert r_post.exit_code == 1
    assert json.loads(r_post.output)["error_code"] == "blocked_by_app_policy"
    assert len(bridge_calls) == 1

    # 1d. Readonly app: GET /debug/route -> blocked
    r_route = runner.invoke(cli, ["--no-daemon", "--json", "bridge", "call", "/debug/route?target=home"])
    assert r_route.exit_code == 1
    assert json.loads(r_route.output)["error_code"] == "blocked_by_app_policy"
    assert len(bridge_calls) == 1

    # 1e. Readonly app: GET /debug/reset -> blocked
    r_reset = runner.invoke(cli, ["--no-daemon", "--json", "bridge", "call", "/debug/reset"])
    assert r_reset.exit_code == 1
    assert json.loads(r_reset.output)["error_code"] == "blocked_by_app_policy"
    assert len(bridge_calls) == 1

    # --- 2. terminate (action + CLI) ---
    # 2a. Outside allow_apps -> blocked
    res_t1 = action_terminate(dev, "com.example.other")
    assert res_t1["blocked"] is True
    assert res_t1["error_code"] == "blocked_by_app_policy"
    assert sim_term_calls == []

    r_t1 = runner.invoke(cli, ["--no-daemon", "--json", "terminate", "com.example.other"])
    assert r_t1.exit_code == 1
    assert json.loads(r_t1.output)["error_code"] == "blocked_by_app_policy"

    # 2b. Inside readonly_apps -> blocked
    r_t2 = runner.invoke(cli, ["--no-daemon", "--json", "terminate", "com.example.readonly"])
    assert r_t2.exit_code == 1
    assert json.loads(r_t2.output)["error_code"] == "blocked_by_app_policy"
    assert sim_term_calls == []

    # 2c. Allowed writable app -> succeeds
    r_t3 = runner.invoke(cli, ["--no-daemon", "--json", "terminate", "com.example.writable"])
    assert r_t3.exit_code == 0, r_t3.output
    assert sim_term_calls == [(dev.udid, "com.example.writable")]

    # --- 3. sim terminate ---
    sim_term_calls.clear()
    r_st1 = runner.invoke(cli, ["--no-daemon", "--json", "sim", "terminate", "com.example.other"])
    assert r_st1.exit_code == 1
    assert json.loads(r_st1.output)["error_code"] == "blocked_by_app_policy"
    assert sim_term_calls == []

    r_st2 = runner.invoke(cli, ["--no-daemon", "--json", "sim", "terminate", "com.example.readonly"])
    assert r_st2.exit_code == 1
    assert json.loads(r_st2.output)["error_code"] == "blocked_by_app_policy"
    assert sim_term_calls == []

    r_st3 = runner.invoke(cli, ["--no-daemon", "--json", "sim", "terminate", "com.example.writable"])
    assert r_st3.exit_code == 0, r_st3.output
    assert sim_term_calls == [(dev.udid, "com.example.writable")]


# ---------------------------------------------------------------------------
# P1-4 CLI hook: `iap record analyze` populates RecordManager._last_analysis
# ---------------------------------------------------------------------------


def test_p1_4_cli_record_analyze_populates_record_manager_last_analysis(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    dev = _make_sim("SIM-P1-4")
    mgr = RecordManager()
    monkeypatch.setattr(cli_mod, "get_record_manager", lambda: mgr)
    monkeypatch.setattr(cli_mod, "_device", lambda ctx: dev)

    video_file = tmp_path / "demo.mp4"
    video_file.write_bytes(b"fake-mp4")

    def _fake_analyze_video_file(video_path: str, **kwargs: Any) -> dict[str, Any]:
        return {
            "ok": True,
            "path": os.path.abspath(video_path),
            "frames_analyzed": 12,
            "duration_ms": 1200.0,
            "effective_fps": 10.0,
            "analyze_elapsed_ms": 5.4,
            "transitions_count": 1,
            "flash_count": 0,
            "black_frame_count": 4,
            "white_frame_count": 0,
            "anomalies_detected": True,
        }

    monkeypatch.setattr(stream_mod, "analyze_video_file", _fake_analyze_video_file)

    runner = CliRunner()
    res = runner.invoke(
        cli,
        ["--no-daemon", "--json", "-S", "sess_p14", "record", "analyze", str(video_file)],
    )
    assert res.exit_code == 0, res.output
    parsed = json.loads(res.output)
    assert parsed["black_frame_count"] == 4

    cached = mgr.get_last_analysis(dev.udid, session="sess_p14")
    assert cached is not None
    assert cached["black_frame_count"] == 4
    assert cached["path"] == os.path.abspath(str(video_file))


# ---------------------------------------------------------------------------
# P1-5: _capture_fresh_guard_frame honors slot.stream_alive for static streams
# ---------------------------------------------------------------------------


def test_p1_5_capture_fresh_guard_frame_uses_live_stream_slot_even_when_old(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dev = _make_sim("SIM-P1-5")
    be = _DummyBackend(dev)
    slot = FrameSlot(udid=dev.udid)
    slot.set_alive(True)

    old_frame = FrameData(
        jpeg_bytes=_make_jpeg_bytes((540, 1174)),
        width=540,
        height=1174,
        timestamp=time.time() - 3.0,
        seq=1,
        frame_id="fr_static_3s",
        screen_size=(402, 874),
        _monotonic=time.monotonic() - 3.0,
    )
    slot._latest = old_frame
    monkeypatch.setattr(actions_mod.get_stream_manager(), "get_slot", lambda _u: slot)

    # Live stream -> accepts 3s-old static frame without calling slow be.screenshot()
    img, jpeg_bytes, source, frame_id = _capture_fresh_guard_frame(dev, be)
    assert source == "stream_slot"
    assert frame_id == "fr_static_3s"
    assert jpeg_bytes is not None
    assert img.size == (540, 1174)
    assert be.screenshot_calls == 0

    # Dead stream -> 3s-old frame is rejected (>1500ms), falls back to be.screenshot()
    slot.set_alive(False)
    img2, jpeg_bytes2, source2, frame_id2 = _capture_fresh_guard_frame(dev, be)
    assert source2 == "screenshot_fallback"
    assert frame_id2 is None
    assert jpeg_bytes2 is None
    assert img2.size == (1206, 2622)
    assert be.screenshot_calls == 1


# ---------------------------------------------------------------------------
# P1-6: daemon + `--json batch -c "record stop"` with --annotate emits valid JSON
# ---------------------------------------------------------------------------


def test_p1_6_daemon_batch_json_record_stop_annotate_emits_valid_json(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dev = _make_sim("SIM-P1-6")
    monkeypatch.setattr("ios_autopilot.batch.resolve_device", lambda *a, **kw: dev)
    monkeypatch.setattr(cli_mod, "_device", lambda ctx: dev)

    ann_calls: list[dict[str, Any]] = []

    def _fake_annotate(payload: dict[str, Any]) -> dict[str, Any]:
        ann_calls.append(dict(payload))
        return {
            "annotated": True,
            "events_drawn": 2,
            "blocked_events": 0,
            "frames_annotated": 10,
            "frames_total": 10,
            "bytes": 9876,
            "elapsed_ms": 11.2,
        }

    class _FakeAnnotatedRecMgr:
        def stop_recording_with_payload(self, udid: str, analyze: bool | None = None, session: str = ""):
            res = {
                "ok": True,
                "udid": udid,
                "path": "/tmp/demo_ann.mp4",
                "bytes": 4096,
                "duration_ms": 1000.0,
                "mode": "stream_tee",
                "annotate": True,
            }
            payload = {"udid": udid, "path": "/tmp/demo_ann.mp4", "action_events": [{"action": "click"}]}
            return res, payload

    fake_mgr = _FakeAnnotatedRecMgr()
    monkeypatch.setattr(actions_mod, "get_record_manager", lambda: fake_mgr)
    monkeypatch.setattr(cli_mod, "get_record_manager", lambda: fake_mgr)
    monkeypatch.setattr(actions_mod, "annotate_recording_mp4", _fake_annotate)

    # 1a. Inside daemon + batch (default text steps): annotation runs inline, stdout is a SINGLE valid JSON object
    resp = daemon_mod._execute_cli_argv(["--json", "batch", "-c", "record stop"], {}, None)
    assert resp["ok"] is True, resp
    assert resp["exit_code"] == 0
    parsed = json.loads(resp["stdout"])
    assert parsed["ok"] is True
    assert parsed["steps_total"] == 1
    assert parsed["steps_passed"] == 1
    assert "Annotation: events=2" in parsed["results"][0]["output"]
    assert "9876 bytes" in parsed["results"][0]["output"]
    assert len(ann_calls) == 1
    assert daemon_mod.is_in_batch_exec() is False

    # 1b. Inside daemon + batch (--step-json): structured step data contains full annotation
    resp_sj = daemon_mod._execute_cli_argv(["--json", "batch", "--step-json", "-c", "record stop"], {}, None)
    assert resp_sj["ok"] is True, resp_sj
    parsed_sj = json.loads(resp_sj["stdout"])
    step_data = parsed_sj["results"][0]["data"]
    assert step_data["annotation"]["annotated"] is True
    assert step_data["bytes"] == 9876
    assert "_annotation_deferred" not in step_data
    assert len(ann_calls) == 2

    # 2. Standalone daemon `record stop`: still defers via post-exec hook and returns valid JSON
    resp_single = daemon_mod._execute_cli_argv(["--json", "record", "stop"], {}, None)
    assert resp_single["ok"] is True, resp_single
    parsed_single = json.loads(resp_single["stdout"])
    assert parsed_single["annotation"]["annotated"] is True
    assert parsed_single["bytes"] == 9876
    assert len(ann_calls) == 3


# ---------------------------------------------------------------------------
# P2-8: action_verify without baseline ignores historical .ips, catches recent
# ---------------------------------------------------------------------------


def test_p2_8_action_verify_without_baseline_ignores_historical_ips_catches_recent(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    dev = _make_sim("SIM-P2-8")
    be = _DummyBackend(dev, fg_bundle_id="com.demo.DemoApp")
    monkeypatch.setattr(actions_mod, "get_backend", lambda *a, **kw: be)
    monkeypatch.setattr(actions_mod, "get_app_pid", lambda *a, **kw: 5555)
    monkeypatch.setattr(actions_mod, "resolve_bundle_executable", lambda *a, **kw: "DemoApp")
    monkeypatch.setattr(actions_mod, "sim_fault_logs", lambda *a, **kw: [])
    monkeypatch.setattr(actions_mod.get_record_manager(), "get_last_analysis", lambda *a, **kw: None)

    # 1. Historical .ips file from 2024
    old_epoch = datetime(2024, 1, 15, 10, 0, 0, tzinfo=timezone.utc).timestamp()
    _write_sim_ips(
        tmp_path,
        filename="DemoApp-2024-01-15-100000.ips",
        udid=dev.udid,
        process="DemoApp",
        bundle_id="com.demo.DemoApp",
        timestamp_str="2024-01-15 10:00:00.0000 +0000",
        mtime=old_epoch,
    )

    # Without baseline -> recency_window filters out 2024 historical crash -> PASS
    r_hist = action_verify(dev, "com.demo.DemoApp", reports_dir=tmp_path)
    assert r_hist["ok"] is True
    assert r_hist["verdict"] == "pass"
    assert r_hist["process_health"]["new_crash_count"] == 0
    assert r_hist["process_health"]["baseline_mode"] == "recency_window"

    # With explicit baseline=[] -> exact set-diff catches it (no recency_window override)
    r_explicit = action_verify(
        dev,
        "com.demo.DemoApp",
        baseline={"executable": "DemoApp", "init_pid": 5555, "baseline_crash_ids": []},
        reports_dir=tmp_path,
    )
    assert r_explicit["ok"] is False
    assert r_explicit["process_health"]["new_crash_count"] == 1
    assert "baseline_mode" not in r_explicit["process_health"]

    # 2. Recent .ips file (just happened) -> caught even without baseline!
    now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S.0000 +0000")
    _write_sim_ips(
        tmp_path,
        filename="DemoApp-2099-recent.ips",
        udid=dev.udid,
        process="DemoApp",
        bundle_id="com.demo.DemoApp",
        timestamp_str=now_str,
    )
    r_recent = action_verify(dev, "com.demo.DemoApp", reports_dir=tmp_path)
    assert r_recent["ok"] is False
    assert r_recent["verdict"] == "fail"
    assert r_recent["process_health"]["new_crash_count"] == 1
    assert r_recent["process_health"]["baseline_mode"] == "recency_window"


def test_p2_8_action_verify_physical_since_state_without_baseline_crash_ids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dev = _make_phys("PHYS-P2-8")
    be = _DummyBackend(dev, fg_bundle_id="com.demo.DemoApp")
    monkeypatch.setattr(actions_mod, "get_backend", lambda *a, **kw: be)
    monkeypatch.setattr(actions_mod, "get_app_pid", lambda *a, **kw: 7777)
    monkeypatch.setattr(actions_mod, "resolve_bundle_executable", lambda *a, **kw: "DemoApp")
    monkeypatch.setattr(actions_mod.get_record_manager(), "get_last_analysis", lambda *a, **kw: None)

    snap = be.get_tree()
    sid = _register_state_snapshot(dev, snap, mode="full")
    entry = get_state_entry(dev.udid, sid)
    assert entry is not None
    assert entry.baseline_crash_ids is None  # Physical device does not pre-list crashes on observe

    old_crash = {
        "name": "DemoApp-2024-01-01-000000.ips",
        "path": "DemoApp-2024-01-01-000000.ips",
        "timestamp": "2024-01-01 00:00:00.0000 +0000",
    }
    monkeypatch.setattr(actions_mod, "new_crashes_since", lambda *a, **kw: [old_crash])

    r_old = action_verify(dev, "com.demo.DemoApp", since_state=sid)
    assert r_old["ok"] is True
    assert r_old["process_health"]["new_crash_count"] == 0
    assert r_old["process_health"]["baseline_mode"] == "recency_window"

    fresh_crash = {
        "name": "DemoApp-fresh.ips",
        "path": "DemoApp-fresh.ips",
        "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S.0000 +0000"),
    }
    monkeypatch.setattr(actions_mod, "new_crashes_since", lambda *a, **kw: [old_crash, fresh_crash])
    r_fresh = action_verify(dev, "com.demo.DemoApp", since_state=sid)
    assert r_fresh["ok"] is False
    assert r_fresh["process_health"]["new_crash_count"] == 1
    assert r_fresh["process_health"]["new_crashes"][0]["name"] == "DemoApp-fresh.ips"


# ---------------------------------------------------------------------------
# P2-9: stream_slot fast path does not overwrite native_pixel_size with downsampled dims
# ---------------------------------------------------------------------------


def test_p2_9_stream_slot_snap_does_not_overwrite_native_pixel_size(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(vision_mod, "_ref_meta_dir", lambda: tmp_path / "refs")
    _patch_ui_cache(monkeypatch, tmp_path)

    dev = _make_sim("SIM-P2-9")
    be = _DummyBackend(
        dev,
        elements=[UIElement(index=1, role="Button", label="OK", bounds=Bounds(10, 20, 80, 40), interactive=True)],
        screen_size=(402, 874),
        native_size=(1206, 2622),
    )
    monkeypatch.setattr(actions_mod, "get_backend", lambda *a, **kw: be)

    slot = FrameSlot(udid=dev.udid)
    slot.set_alive(True)
    slot.put(
        _make_jpeg_bytes((540, 1174)),
        width=540,
        height=1174,
        screen_size=(402, 874),
    )
    monkeypatch.setattr(actions_mod.get_stream_manager(), "get_slot", lambda _u: slot)

    # 1. Fresh device (no prior native meta): stream_slot snap must NOT claim 540x1174 is native_pixel_size
    fresh_jpg = str(tmp_path / "fresh_slot.jpg")
    res_fresh = action_snap(dev, out_path=fresh_jpg, max_width=540, quality=60)
    assert res_fresh["capture_backend"] == "stream_slot"
    meta_fresh = load_ref_meta(fresh_jpg)
    assert meta_fresh is not None
    assert meta_fresh["output_size"] == [540, 1174]
    assert "native_pixel_size" not in meta_fresh

    # 2. Seed known Retina native_pixel_size [1206, 2622] for this device
    native_jpg = str(tmp_path / "native_seed.jpg")
    save_ref_meta(
        native_jpg,
        screen_size=(402, 874),
        udid=dev.udid,
        output_size=(1080, 2348),
        native_pixel_size=(1206, 2622),
        session="",
    )

    # 3. Stream-slot fast path snap preserves [1206, 2622] instead of overwriting with [540, 1174]
    slot_jpg = str(tmp_path / "slot_after_native.jpg")
    res_slot = action_snap(dev, out_path=slot_jpg, max_width=540, quality=60)
    assert res_slot["capture_backend"] == "stream_slot"
    assert be.screenshot_calls == 0
    meta_slot = load_ref_meta(slot_jpg)
    assert meta_slot is not None
    assert meta_slot["output_size"] == [540, 1174]
    assert meta_slot["native_pixel_size"] == [1206, 2622]
    latest = load_latest_ref_meta(dev.udid, "")
    assert latest is not None
    assert latest["native_pixel_size"] == [1206, 2622]

    # 4. Stream-slot SoM snap also preserves [1206, 2622]
    som_jpg = str(tmp_path / "slot_som.jpg")
    res_som = action_snap(dev, som=True, out_path=som_jpg, max_width=540, quality=60)
    assert res_som["capture_backend"] == "stream_slot"
    assert res_som["som"] is True
    meta_som = load_ref_meta(som_jpg)
    assert meta_som is not None
    assert meta_som["native_pixel_size"] == [1206, 2622]


# ---------------------------------------------------------------------------
# BUG-1: Simulator fg_bundle_id resolution via root pid -> launchctl list cache
# ---------------------------------------------------------------------------


def test_bug1_sim_pid_to_bundle_id_parsing_caching_and_axe_parse(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import subprocess

    from ios_autopilot import device as device_mod
    from ios_autopilot.ui_tree import parse_axe_json

    device_mod.invalidate_sim_pid_bundle_cache()
    calls: list[list[str]] = []

    launchctl_output = "\n".join(
        [
            "PID\tStatus\tLabel",
            "-\t0\tUIKitApplication:com.apple.notrunning[1111]",
            "4102\t0\tUIKitApplication:com.apple.Preferences[564c][rb-legacy]",
            "4208\t0\tapplication.com.demo.app.123.456",
            "4300\t0\tcom.apple.springboard",
            "4400\t0\tcom.apple.SpringBoard[dead]",
        ]
    )

    def _fake_run_cmd(cmd: list[str], timeout: float = 30.0, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, launchctl_output, "")

    monkeypatch.setattr(device_mod, "find_executable", lambda name: "/usr/bin/xcrun" if name == "xcrun" else None)
    monkeypatch.setattr(device_mod, "run_cmd", _fake_run_cmd)

    assert device_mod.sim_pid_to_bundle_id("SIM-BUG1-UDID", 4102) == "com.apple.Preferences"
    assert device_mod.sim_pid_to_bundle_id("SIM-BUG1-UDID", 4208) == "com.demo.app"
    assert device_mod.sim_pid_to_bundle_id("SIM-BUG1-UDID", 4300) == "com.apple.springboard"
    assert device_mod.sim_pid_to_bundle_id("SIM-BUG1-UDID", 4400) == "com.apple.SpringBoard"
    assert len(calls) == 4

    # Cached lookup costs 0 subprocess calls
    assert device_mod.sim_pid_to_bundle_id("SIM-BUG1-UDID", 4102) == "com.apple.Preferences"
    assert device_mod.sim_pid_to_bundle_id("SIM-BUG1-UDID", 4208) == "com.demo.app"
    assert len(calls) == 4

    # Invalid inputs return None without shelling out
    assert device_mod.sim_pid_to_bundle_id("", 4102) is None
    assert device_mod.sim_pid_to_bundle_id("SIM-BUG1-UDID", None) is None
    assert device_mod.sim_pid_to_bundle_id("SIM-BUG1-UDID", 0) is None
    assert device_mod.sim_pid_to_bundle_id("SIM-BUG1-UDID", -5) is None
    assert len(calls) == 4

    # parse_axe_json resolves fg_bundle_id from root Application pid when bundleId/AXUniqueId absent
    axe_payload = [
        {
            "type": "Application",
            "pid": 4102,
            "frame": {"x": 0, "y": 0, "width": 393, "height": 852},
            "children": [
                {
                    "type": "Button",
                    "AXLabel": "General",
                    "frame": {"x": 16, "y": 200, "width": 360, "height": 44},
                }
            ],
        }
    ]
    snap = parse_axe_json(axe_payload, udid="SIM-BUG1-UDID")
    assert snap.fg_bundle_id == "com.apple.Preferences"
    assert len(calls) == 4  # Hit the (udid, pid) cache!

    device_mod.invalidate_sim_pid_bundle_cache()


def test_bug1_simulator_get_foreground_app_and_policy_enforcement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import subprocess

    from ios_autopilot import device as device_mod
    from ios_autopilot.actions import action_key, action_swipe, action_type
    from ios_autopilot.backends import simulator as sim_mod
    from ios_autopilot.backends.simulator import SimulatorBackend

    device_mod.invalidate_sim_pid_bundle_cache()
    dev = _make_sim("SIM-BUG1-POLICY")

    monkeypatch.setattr(sim_mod, "find_executable", lambda name: "/fake/axe" if name == "axe" else None)
    be = SimulatorBackend(dev)

    class _FakeAxeSession:
        def __init__(self) -> None:
            self.cmds: list[str] = []

        def execute(self, cmd: str) -> dict[str, Any]:
            self.cmds.append(cmd)
            if cmd.startswith("describe-ui"):
                return {
                    "data": {
                        "result": [
                            {
                                "type": "Application",
                                "pid": 5678,
                                "frame": {"x": 0, "y": 0, "width": 393, "height": 852},
                                "children": [
                                    {
                                        "type": "Button",
                                        "AXLabel": "General",
                                        "frame": {"x": 16, "y": 200, "width": 360, "height": 44},
                                    }
                                ],
                            }
                        ]
                    }
                }
            return {"ok": True}

    fake_sess = _FakeAxeSession()
    be._session = fake_sess  # type: ignore[assignment]

    def _fake_run_cmd(cmd: list[str], timeout: float = 30.0, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            cmd,
            0,
            "PID\tStatus\tLabel\n5678\t0\tUIKitApplication:com.apple.Preferences[564c][rb-legacy]\n",
            "",
        )

    monkeypatch.setattr(device_mod, "find_executable", lambda name: "/usr/bin/xcrun" if name == "xcrun" else None)
    monkeypatch.setattr(device_mod, "run_cmd", _fake_run_cmd)
    monkeypatch.setattr(actions_mod, "get_backend", lambda *a, **kw: be)

    # First probe discovers com.apple.Preferences via describe-ui root pid -> launchctl
    assert be.get_foreground_app() == "com.apple.Preferences"
    describe_count_1 = sum(1 for c in fake_sess.cmds if c.startswith("describe-ui"))
    assert describe_count_1 == 1

    # Immediate repeat hits 5s cache (no extra describe-ui)
    assert be.get_foreground_app() == "com.apple.Preferences"
    assert sum(1 for c in fake_sess.cmds if c.startswith("describe-ui")) == 1

    # Policy: allow + readonly com.apple.Preferences
    policy = DaemonPolicy(
        allow_apps=("com.apple.Preferences",),
        readonly_apps=("com.apple.Preferences",),
    )
    set_active_policy(policy)

    # Passive swipe down is ALLOWED
    res_swipe = action_swipe(dev, direction="down")
    assert res_swipe["ok"] is True
    assert any(c.startswith("swipe ") for c in fake_sess.cmds)

    # `type --enter` is BLOCKED in readonly app
    cmds_before_type = len(fake_sess.cmds)
    res_type = action_type(dev, "General", enter=True)
    assert res_type["ok"] is False
    assert res_type["blocked"] is True
    assert res_type["error_code"] == "blocked_by_app_policy"
    assert len(fake_sess.cmds) == cmds_before_type

    # `key enter` is BLOCKED in readonly app
    res_key = action_key(dev, "enter")
    assert res_key["ok"] is False
    assert res_key["blocked"] is True
    assert res_key["error_code"] == "blocked_by_app_policy"
    assert len(fake_sess.cmds) == cmds_before_type

    device_mod.invalidate_sim_pid_bundle_cache()


# ---------------------------------------------------------------------------
# BUG-2: `daemon restart` / `reset` refuses policy mismatch without stopping daemon
# ---------------------------------------------------------------------------


def test_bug2_restart_daemon_refuses_policy_mismatch_and_keeps_daemon_running(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    import tempfile
    import threading

    from ios_autopilot.policy import load_policy

    policy_a = tmp_path / "policy_a.json"
    policy_a.write_text(
        json.dumps({"allow_apps": ["com.apple.Preferences"], "readonly_apps": ["com.apple.Preferences"]}),
        encoding="utf-8",
    )
    policy_b = tmp_path / "policy_b.json"
    policy_b.write_text(
        json.dumps({"allow_apps": ["com.apple.mobilesafari"]}),
        encoding="utf-8",
    )
    expected_hash_a = load_policy(str(policy_a)).policy_hash
    expected_hash_b = load_policy(str(policy_b)).policy_hash

    # Use short socket path under /tmp to stay well below macOS 104-byte AF_UNIX limit
    sock_dir = Path(tempfile.mkdtemp(prefix="iap-b2-"))
    sock_path = str(sock_dir / "d.sock")

    t = threading.Thread(
        target=daemon_mod.serve_daemon,
        kwargs={"socket_path": sock_path, "idle_timeout": 30, "policy_path": str(policy_a)},
        daemon=True,
    )
    t.start()
    try:
        deadline = time.perf_counter() + 5.0
        while time.perf_counter() < deadline:
            if daemon_mod.is_daemon_running(sock_path):
                break
            time.sleep(0.05)
        assert daemon_mod.is_daemon_running(sock_path) is True
        st_before = daemon_mod.daemon_status(sock_path)
        assert st_before["policy_active"] is True
        assert st_before["policy_hash"] == expected_hash_a

        # 1. restart_daemon without --policy -> refused, original daemon STILL running
        res_none = daemon_mod.restart_daemon(socket_path=sock_path)
        assert res_none["ok"] is False
        assert res_none["blocked"] is True
        assert res_none["error_code"] == "daemon_policy_mismatch"
        assert res_none["running_policy_hash"] == expected_hash_a
        assert res_none["requested_policy_hash"] is None
        assert daemon_mod.is_daemon_running(sock_path) is True
        assert daemon_mod.daemon_status(sock_path)["policy_hash"] == expected_hash_a

        # 2. restart_daemon with different --policy -> refused, original daemon STILL running
        res_diff = daemon_mod.restart_daemon(socket_path=sock_path, policy_path=str(policy_b))
        assert res_diff["ok"] is False
        assert res_diff["blocked"] is True
        assert res_diff["error_code"] == "daemon_policy_mismatch"
        assert res_diff["running_policy_hash"] == expected_hash_a
        assert res_diff["requested_policy_hash"] == expected_hash_b
        assert daemon_mod.is_daemon_running(sock_path) is True

        # 3. CLI `daemon restart` and `daemon reset` without --policy both exit 1 with daemon_policy_mismatch
        monkeypatch.setenv("IAP_DAEMON_SOCKET", sock_path)
        runner = CliRunner()
        for subcmd in ("restart", "reset"):
            r_cli = runner.invoke(cli, ["--no-daemon", "--json", "daemon", subcmd])
            assert r_cli.exit_code == 1
            payload = json.loads(r_cli.output)
            assert payload["blocked"] is True
            assert payload["error_code"] == "daemon_policy_mismatch"
            assert daemon_mod.is_daemon_running(sock_path) is True
    finally:
        daemon_mod.stop_daemon(sock_path)
        t.join(timeout=3.0)
        try:
            sock_dir.rmdir()
        except OSError:
            pass


# ---------------------------------------------------------------------------
# BUG-3: SimulatorBackend._restore_clipboard() prefers axe clipboard copy --stdin
# ---------------------------------------------------------------------------


def test_bug3_simulator_restore_clipboard_prefers_axe_copy_stdin_over_simctl_pbcopy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import subprocess

    from ios_autopilot.backends import simulator as sim_mod
    from ios_autopilot.backends.simulator import SimulatorBackend

    sim_mod._reset_axe_clipboard_cache()
    dev = _make_sim("SIM-BUG3-CLIP")
    monkeypatch.setattr(sim_mod, "find_executable", lambda name: "/fake/axe" if name == "axe" else None)
    monkeypatch.setattr(sim_mod.time, "sleep", lambda s: None)
    monkeypatch.delenv("AXE_DEVICE_SET_PATH", raising=False)

    be = SimulatorBackend(dev)

    class _FakeSess:
        def __init__(self) -> None:
            self.cmds: list[str] = []

        def execute(self, cmd: str) -> dict[str, Any]:
            self.cmds.append(cmd)
            return {"ok": True}

    be._session = _FakeSess()  # type: ignore[assignment]

    calls: list[tuple[list[str], str | None, dict[str, str] | None]] = []

    def _fake_run(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        calls.append((list(cmd), kw.get("input"), kw.get("env")))
        # Simulate Xcode 27.2 broken `xcrun simctl pbcopy`
        if cmd[:3] == ["xcrun", "simctl", "pbcopy"]:
            return subprocess.CompletedProcess(cmd, 1, "", "simctl pbcopy failed on Xcode 27.2")
        if cmd[:3] == ["xcrun", "simctl", "pbpaste"]:
            return subprocess.CompletedProcess(cmd, 0, "ORIG_CLIP_27_2", "")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(sim_mod.subprocess, "run", _fake_run)

    # 1. Direct _restore_clipboard with copy_stdin uses `axe clipboard copy --stdin` and succeeds
    monkeypatch.setattr(sim_mod, "_axe_clipboard_mode", lambda _b: "copy_stdin")
    assert be._restore_clipboard("SAVED_TEXT") is True
    assert len(calls) == 1
    assert calls[0][0] == ["/fake/axe", "clipboard", "copy", "--stdin", "--udid", "SIM-BUG3-CLIP"]
    assert calls[0][1] == "SAVED_TEXT"
    assert (calls[0][2] or {}).get("AXE_NO_TESTMANAGERD_RESTART") == "1"

    # 2. Direct _restore_clipboard with legacy axe uses `axe clipboard <text> --udid <udid>`
    calls.clear()
    monkeypatch.setattr(sim_mod, "_axe_clipboard_mode", lambda _b: "legacy")
    assert be._restore_clipboard("LEGACY_TEXT") is True
    assert len(calls) == 1
    assert calls[0][0] == ["/fake/axe", "clipboard", "LEGACY_TEXT", "--udid", "SIM-BUG3-CLIP"]

    # 3. End-to-end type_text non-ASCII restores clipboard via `axe clipboard copy --stdin` (never touching broken pbcopy)
    calls.clear()
    monkeypatch.setattr(sim_mod, "_axe_clipboard_mode", lambda _b: "copy_stdin")
    monkeypatch.setattr(sim_mod, "is_in_daemon_exec", lambda: False)
    res = be.type_text("你好世界", verify=False)
    assert res["ok"] is True
    assert res["method"] == "axe-clipboard-copy+paste"
    assert not any(c[:3] == ["xcrun", "simctl", "pbcopy"] for (c, _, _) in calls)
    axe_copy_inputs = [
        inp
        for (c, inp, _) in calls
        if c == ["/fake/axe", "clipboard", "copy", "--stdin", "--udid", "SIM-BUG3-CLIP"]
    ]
    assert axe_copy_inputs == ["你好世界", "ORIG_CLIP_27_2"]

    # 4. With AXE_DEVICE_SET_PATH set, falls back to `xcrun simctl pbcopy`
    calls.clear()
    monkeypatch.setenv("AXE_DEVICE_SET_PATH", "/tmp/custom-set")
    assert be._restore_clipboard("FALLBACK_TEXT") is False  # broken pbcopy returned exit 1
    assert len(calls) == 1
    assert calls[0][0] == ["xcrun", "simctl", "pbcopy", "SIM-BUG3-CLIP"]
    assert calls[0][1] == "FALLBACK_TEXT"
    monkeypatch.delenv("AXE_DEVICE_SET_PATH", raising=False)
