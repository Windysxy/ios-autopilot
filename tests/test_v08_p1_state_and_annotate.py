"""Unit tests for iOS Autopilot v0.8-P1: Dual-Layer --state OCC, Record Annotation, & CLI Wiring."""

from __future__ import annotations

import io
import json
import os
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner
from PIL import Image, ImageDraw

from ios_autopilot import actions as actions_mod
from ios_autopilot import cli as cli_mod
from ios_autopilot import daemon as daemon_mod
from ios_autopilot import stream as stream_mod
from ios_autopilot.actions import (
    action_click,
    action_observe,
    action_record_start,
    action_record_stop,
    action_scroll_to,
    action_state,
    action_swipe,
    action_tree,
    action_type,
    clear_state_ring,
    get_state_entry,
)
from ios_autopilot.backends import IOSBackend
from ios_autopilot.cli import (
    cli,
    pop_last_cmd_outcome,
    set_last_cmd_outcome,
)
from ios_autopilot.models import Bounds, DeviceInfo, TreeSnapshot, UIElement
from ios_autopilot.stream import FrameSlot


def _make_jpeg(
    color: tuple[int, int, int] = (40, 60, 80),
    size: tuple[int, int] = (200, 434),
    rect: tuple[tuple[int, int, int, int], tuple[int, int, int]] | None = None,
) -> bytes:
    img = Image.new("RGB", size, color=color)
    if rect is not None:
        box, fill = rect
        draw = ImageDraw.Draw(img)
        draw.rectangle(box, fill=fill)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=92)
    return buf.getvalue()


class _FakeOCCBackend(IOSBackend):
    """Programmable fake backend for OCC Tier-0 / Tier-A / Tier-B & action recording tests."""

    name = "wda"
    tier = "L2"

    def __init__(
        self,
        device: DeviceInfo,
        *,
        screen_size: tuple[int, int] = (402, 874),
        fg_bundle_id: str = "com.example.shop",
        window_count: int = 1,
        elements: list[UIElement] | None = None,
    ) -> None:
        super().__init__(device)
        self.screen_size = screen_size
        self.fg_bundle_id = fg_bundle_id
        self.window_count = window_count
        self.elements = list(elements or [])
        self.tree_calls = 0
        self.taps: list[tuple[int, int]] = []
        self.swipes: list[tuple[int, int, int, int]] = []
        self.typed: list[tuple[str, bool, bool]] = []
        self.keys: list[str] = []

    def get_screen_size(self) -> tuple[int, int]:
        return self.screen_size

    def get_tree(self, **kw: Any) -> TreeSnapshot:
        self.tree_calls += 1
        w, h = self.screen_size
        return TreeSnapshot(
            udid=self.device.udid,
            backend=self.name,
            screen_width=w,
            screen_height=h,
            elements=list(self.elements),
            window_count=self.window_count,
            fg_bundle_id=self.fg_bundle_id,
            elapsed_ms=12.0,
        )

    def tap(self, x: int, y: int) -> dict[str, Any]:
        self.taps.append((x, y))
        return {"ok": True, "x": x, "y": y, "backend": self.name, "elapsed_ms": 5.0}

    def type_text(self, text: str, clear: bool = False, verify: bool = True) -> dict[str, Any]:
        self.typed.append((text, clear, verify))
        return {"ok": True, "text": text, "backend": self.name, "elapsed_ms": 8.0}

    def swipe(self, x1: int, y1: int, x2: int, y2: int, duration_s: float = 0.35) -> dict[str, Any]:
        self.swipes.append((x1, y1, x2, y2))
        return {"ok": True, "from": [x1, y1], "to": [x2, y2], "backend": self.name, "elapsed_ms": 14.0}

    def press_key(self, key: str) -> dict[str, Any]:
        self.keys.append(key)
        return {"ok": True, "key": key, "backend": self.name, "elapsed_ms": 4.0}

    def screenshot(self, out_path: str) -> str:
        Image.new("RGB", (200, 434), color=(90, 90, 90)).save(out_path, format="PNG")
        return out_path

    def open_app(self, target: str, **kw: Any) -> dict[str, Any]:
        return {"ok": True, "target": target, "backend": self.name}

    def get_state(self) -> dict[str, Any]:
        return {
            "udid": self.device.udid,
            "name": self.device.name,
            "kind": self.device.kind,
            "backend": self.name,
            "tier": self.tier,
            "screen": {"width": self.screen_size[0], "height": self.screen_size[1]},
        }


class _FakeStreamMgr:
    def __init__(self, slot: FrameSlot | None = None) -> None:
        self._slot = slot

    def get_slot(self, udid: str) -> FrameSlot | None:
        if self._slot is not None and self._slot.udid == udid:
            return self._slot
        return None

    def get_frame_by_id(self, frame_id: str) -> Any:
        if self._slot is not None:
            return self._slot.get_by_id(frame_id)
        return None


@pytest.fixture(autouse=True)
def _clean_state_and_session(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.delenv("IAP_SESSION", raising=False)
    daemon_mod.set_current_session("")
    clear_state_ring()
    set_last_cmd_outcome(None)
    yield
    clear_state_ring()
    set_last_cmd_outcome(None)
    daemon_mod.set_current_session("")


def _default_elements() -> list[UIElement]:
    return [
        UIElement(
            index=1,
            role="Button",
            label="Pay Now",
            identifier="btn_pay",
            bounds=Bounds(150, 700, 100, 44),
            interactive=True,
        ),
        UIElement(
            index=2,
            role="TextField",
            label="Promo Code",
            identifier="tf_promo",
            bounds=Bounds(40, 300, 320, 40),
            interactive=True,
        ),
        UIElement(
            index=3,
            role="StaticText",
            label="Total: $19.99",
            identifier="lbl_total",
            bounds=Bounds(40, 200, 200, 24),
            interactive=False,
        ),
    ]


# ---------------------------------------------------------------------------
# 1. State ID Generation, [state=st_...] Text Output & Pinned FrameData
# ---------------------------------------------------------------------------


def test_tree_and_observe_emit_state_id_and_pin_frame_across_ring_rollover(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dev = DeviceInfo(udid="OCC-PIN-1", name="iPhone 16 Pro", kind="physical", state="connected")
    be = _FakeOCCBackend(dev, elements=_default_elements())
    slot = FrameSlot(udid=dev.udid, ring_size=16)
    slot.set_alive(True)
    initial_jpg = _make_jpeg((50, 80, 110))
    ref_frame = slot.put(initial_jpg, width=200, height=434, screen_size=(402, 874))

    monkeypatch.setattr(actions_mod, "get_backend", lambda *a, **kw: be)
    monkeypatch.setattr(actions_mod, "get_stream_manager", lambda: _FakeStreamMgr(slot))

    tree_res = action_tree(dev)
    st1 = tree_res["state_id"]
    assert st1.startswith("st_") and len(st1) == 11
    assert f"[state={st1}]" in tree_res["text"]

    entry = get_state_entry(dev.udid, st1)
    assert entry is not None
    assert entry.frame_data is ref_frame
    assert entry.stream_frame_id == ref_frame.frame_id

    # Roll over FrameSlot with 24 new frames (> 16-entry ring capacity)
    for _ in range(24):
        slot.put(initial_jpg, width=200, height=434, screen_size=(402, 874))

    # Original frame_id was evicted from FrameSlot's 16-frame ring...
    assert slot.get_by_id(ref_frame.frame_id) is None
    # ...but _StateEntry STILL holds the pinned FrameData reference directly!
    pinned_entry = get_state_entry(dev.udid, st1)
    assert pinned_entry is not None
    assert pinned_entry.frame_data is ref_frame

    # Tier-A click with --state succeeds via full_mad <= 1.0 with ZERO get_tree() calls!
    be.tree_calls = 0
    click_res = action_click(dev, index=1, state=st1)
    assert click_res["ok"] is True
    assert click_res["state_check"]["tier"] == "tier_a_full_mad"
    assert be.tree_calls == 0

    # action_observe also returns state_id at top-level and in tree text
    obs_res = action_observe(dev)
    st2 = obs_res["state_id"]
    assert st2.startswith("st_") and st2 != st1
    assert f"[state={st2}]" in obs_res["tree"]["text"]


# ---------------------------------------------------------------------------
# 2. Tier-0: Stale / Superseded / Unknown Token Blocking in <2ms
# ---------------------------------------------------------------------------


def test_state_tier0_blocks_unknown_and_superseded_in_under_2ms(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dev = DeviceInfo(udid="OCC-TIER0-1", name="iPhone", kind="physical", state="connected")
    be = _FakeOCCBackend(dev, elements=_default_elements())
    monkeypatch.setattr(actions_mod, "get_backend", lambda *a, **kw: be)
    monkeypatch.setattr(actions_mod, "get_stream_manager", lambda: _FakeStreamMgr(None))

    st1 = action_tree(dev)["state_id"]
    st2 = action_tree(dev)["state_id"]
    assert st1 != st2

    be.tree_calls = 0
    t0 = time.perf_counter()
    res_superseded = action_click(dev, index=1, state=st1)
    dt_ms = (time.perf_counter() - t0) * 1000.0
    assert res_superseded["ok"] is False
    assert res_superseded["blocked"] is True
    assert res_superseded["error_code"] == "stale_state_ref"
    assert res_superseded["latest_state"] == st2
    assert be.tree_calls == 0
    assert be.taps == []
    assert dt_ms < 20.0  # fast local lock check (<2ms typical; generous CI margin)
    assert res_superseded["state_elapsed_ms"] < 2.0

    # Unknown token on click, type, and swipe
    res_unknown = action_click(dev, xy="200,722", state="st_deadbeef")
    assert res_unknown["blocked"] is True
    assert res_unknown["error_code"] == "stale_state_ref"
    assert res_unknown["state_elapsed_ms"] < 2.0

    res_swipe = action_swipe(dev, direction="up", state="st_deadbeef")
    assert res_swipe["blocked"] is True
    assert res_swipe["error_code"] == "stale_state_ref"
    assert be.swipes == []

    res_type = action_type(dev, content="hello", state="st_deadbeef")
    assert res_type["blocked"] is True
    assert res_type["error_code"] == "stale_state_ref"
    assert be.typed == []


# ---------------------------------------------------------------------------
# 3. Tier-A: same_frame, full_mad <= 1.0, roi_mad <= 8.0 (0 get_tree calls)
#            and orientation aspect flip immediate block
# ---------------------------------------------------------------------------


def test_state_tier_a_progressive_checks_and_orientation_flip(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dev = DeviceInfo(udid="OCC-TIERA-1", name="iPhone", kind="physical", state="connected")
    be = _FakeOCCBackend(dev, elements=_default_elements())
    slot = FrameSlot(udid=dev.udid, ring_size=16)
    slot.set_alive(True)

    base_jpg = _make_jpeg((60, 60, 60), size=(200, 434))
    slot.put(base_jpg, width=200, height=434, screen_size=(402, 874))

    monkeypatch.setattr(actions_mod, "get_backend", lambda *a, **kw: be)
    monkeypatch.setattr(actions_mod, "get_stream_manager", lambda: _FakeStreamMgr(slot))

    st = action_tree(dev)["state_id"]
    be.tree_calls = 0

    # (a) Same frame_id -> tier_a_same_frame (0 get_tree calls)
    r_same = action_click(dev, index=1, state=st)
    assert r_same["ok"] is True
    assert r_same["state_check"]["tier"] == "tier_a_same_frame"
    assert be.tree_calls == 0

    # (b) New frame with identical/near-identical pixels -> tier_a_full_mad <= 1.0 (0 get_tree calls)
    slot.put(_make_jpeg((60, 60, 60), size=(200, 434)), width=200, height=434, screen_size=(402, 874))
    r_full = action_click(dev, index=1, state=st)
    assert r_full["ok"] is True
    assert r_full["state_check"]["tier"] == "tier_a_full_mad"
    assert r_full["state_check"]["mad"] <= 1.0
    assert be.tree_calls == 0

    # (c) Large top-half banner animation changes full-screen MAD > 1.0,
    #     while bottom Pay Now button at (200, 722) stays unchanged -> tier_a_roi_mad <= 8.0 (0 get_tree calls!)
    animated_top_jpg = _make_jpeg(
        (60, 60, 60),
        size=(200, 434),
        rect=((0, 0, 199, 200), (240, 240, 240)),
    )
    slot.put(animated_top_jpg, width=200, height=434, screen_size=(402, 874))
    r_roi = action_click(dev, index=1, state=st)
    assert r_roi["ok"] is True
    assert r_roi["state_check"]["tier"] == "tier_a_roi_mad"
    assert r_roi["state_check"]["roi_mad"] <= 8.0
    assert be.tree_calls == 0

    # (d) Orientation aspect flip (portrait 402x874 -> landscape 874x402) -> immediately blocks (0 get_tree calls!)
    landscape_jpg = _make_jpeg((60, 60, 60), size=(434, 200))
    slot.put(landscape_jpg, width=434, height=200, screen_size=(874, 402))
    taps_before = len(be.taps)
    r_rot = action_click(dev, index=1, state=st)
    assert r_rot["ok"] is False
    assert r_rot["blocked"] is True
    assert r_rot["error_code"] == "stale_state_ref"
    assert r_rot["reason"] == "orientation_changed"
    assert be.tree_calls == 0
    assert len(be.taps) == taps_before


# ---------------------------------------------------------------------------
# 4. Tier-B: Lazy Structural Re-check (fg app, new modal, auto-follow, shift/missing)
# ---------------------------------------------------------------------------


def test_state_tier_b_fg_app_modal_autofollow_and_shift_blocks(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    dev = DeviceInfo(udid="OCC-TIERB-1", name="iPhone", kind="physical", state="connected")
    be = _FakeOCCBackend(dev, screen_size=(402, 874), fg_bundle_id="com.example.shop", elements=_default_elements())
    monkeypatch.setattr(actions_mod, "get_backend", lambda *a, **kw: be)
    # Stream OFF -> forces Tier-B lazy get_tree()
    monkeypatch.setattr(actions_mod, "get_stream_manager", lambda: _FakeStreamMgr(None))

    st = action_tree(dev)["state_id"]
    # On 402x874, tol_pt = max(12, round(0.03 * 402)) = 12
    assert max(12, round(0.03 * min(402, 874))) == 12

    # 4a. Small shift (+5, +8) within tol_pt=12 -> auto-follows target coords!
    be.elements = [
        UIElement(
            index=1,
            role="Button",
            label="Pay Now",
            identifier="btn_pay",
            bounds=Bounds(155, 708, 100, 44),  # center shifted (200,722) -> (205,730)
            interactive=True,
        ),
        *_default_elements()[1:],
    ]
    r_follow = action_click(dev, index=1, state=st)
    assert r_follow["ok"] is True
    assert r_follow["state_check"]["tier"] == "tier_b_followed"
    assert r_follow["state_check"]["shifted_pt"] == [5, 8]
    assert be.taps[-1] == (205, 730)

    # 4b. Large shift (+0, +40 > tol_pt=12) -> blocks stale_state_ref and saves --on-change-out
    be.elements = [
        UIElement(
            index=1,
            role="Button",
            label="Pay Now",
            identifier="btn_pay",
            bounds=Bounds(150, 740, 100, 44),  # center shifted by +40pt
            interactive=True,
        ),
        *_default_elements()[1:],
    ]
    chg_jpg = tmp_path / "shifted.jpg"
    r_shift = action_click(dev, index=1, state=st, on_change_out=str(chg_jpg))
    assert r_shift["ok"] is False
    assert r_shift["blocked"] is True
    assert r_shift["error_code"] == "stale_state_ref"
    assert r_shift["reason"] == "target_shifted"
    assert chg_jpg.is_file() and r_shift["on_change_path"] == str(chg_jpg)

    # 4c. Missing element -> blocks stale_state_ref
    be.elements = _default_elements()[1:]
    r_missing = action_click(dev, index=1, state=st)
    assert r_missing["blocked"] is True
    assert r_missing["error_code"] == "stale_state_ref"
    assert r_missing["reason"] == "target_element_missing"

    # 4d. New modal window covering target (via Alert element, same window_count) -> blocked_by_new_window
    be.elements = [
        *_default_elements(),
        UIElement(
            index=9,
            role="Alert",
            label="Session Expired",
            identifier="alert_expired",
            bounds=Bounds(40, 650, 320, 160),
            interactive=False,
        ),
    ]
    r_modal = action_click(dev, index=1, state=st)
    assert r_modal["blocked"] is True
    assert r_modal["error_code"] == "blocked_by_new_window"

    # 4e. Window count increased -> blocked_by_new_window
    be.elements = _default_elements()
    be.window_count = 2
    r_win = action_click(dev, index=1, state=st)
    assert r_win["blocked"] is True
    assert r_win["error_code"] == "blocked_by_new_window"
    be.window_count = 1

    # 4f. Foreground app changed -> guard_fg_app_changed
    be.fg_bundle_id = "com.apple.springboard"
    r_fg = action_click(dev, index=1, state=st)
    assert r_fg["blocked"] is True
    assert r_fg["error_code"] == "guard_fg_app_changed"
    assert r_fg["expected_app"] == "com.example.shop"
    assert r_fg["current_app"] == "com.apple.springboard"

    # 4g. Raw --xy Tier-B structure overlap: matching screen passes, completely replaced page blocks
    be.fg_bundle_id = "com.example.shop"
    be.elements = _default_elements()
    r_xy_ok = action_click(dev, xy="200,722", state=st)
    assert r_xy_ok["ok"] is True
    assert r_xy_ok["state_check"]["tier"] == "tier_b_structure_ok"

    be.elements = [
        UIElement(index=1, role="StaticText", label="Completely Different Screen", bounds=Bounds(10, 10, 200, 30)),
    ]
    r_xy_stale = action_click(dev, xy="200,722", state=st)
    assert r_xy_stale["blocked"] is True
    assert r_xy_stale["error_code"] == "stale_state_ref"


# ---------------------------------------------------------------------------
# 5. Action Event Recording & Lock-Free Post-Exec Video Annotation
# ---------------------------------------------------------------------------


def test_actions_record_normal_and_blocked_events_and_post_exec_annotate_outside_lock(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    dev = DeviceInfo(udid="REC-EVT-1", name="iPhone", kind="physical", state="connected")
    be = _FakeOCCBackend(dev, elements=_default_elements())

    recorded_events: list[tuple[str, dict[str, Any], str]] = []
    fake_payload = {
        "video_path": str(tmp_path / "rec.mp4"),
        "fps": 15,
        "screen_size": [402, 874],
        "written_frames": [(0, "f1", 100.0)],
        "action_events": [],
    }

    class _FakeRecMgr:
        def __init__(self) -> None:
            self._tee_sessions: dict[Any, Any] = {(dev.udid, ""): object()}
            self.started_kwargs: list[dict[str, Any]] = []

        def record_action_event(self, udid: str, event: dict[str, Any], *, session: str = "") -> bool:
            recorded_events.append((udid, dict(event), session))
            fake_payload["action_events"].append(dict(event))
            return True

        def start_recording(self, device: DeviceInfo, **kw: Any) -> dict[str, Any]:
            self.started_kwargs.append(dict(kw))
            return {
                "ok": True,
                "udid": device.udid,
                "mode": "stream_tee",
                "path": str(tmp_path / "rec.mp4"),
                "fps": kw.get("fps", 20),
                "max_size": kw.get("max_size", 540),
                "annotate": bool(kw.get("annotate")),
                "pid": 4242,
            }

        def stop_recording_with_payload(
            self, udid: str, analyze: bool | None = None, *, session: str = ""
        ) -> tuple[dict[str, Any], dict[str, Any] | None]:
            return (
                {
                    "ok": True,
                    "udid": udid,
                    "mode": "stream_tee",
                    "path": str(tmp_path / "rec.mp4"),
                    "bytes": 1234,
                    "duration_ms": 500.0,
                    "annotate": True,
                },
                dict(fake_payload),
            )

    fake_mgr = _FakeRecMgr()
    monkeypatch.setattr(actions_mod, "get_backend", lambda *a, **kw: be)
    monkeypatch.setattr(actions_mod, "get_record_manager", lambda: fake_mgr)
    monkeypatch.setattr(actions_mod, "get_stream_manager", lambda: _FakeStreamMgr(None))

    # Start recording with annotate=True
    start_res = action_record_start(dev, annotate=True, fps=15)
    assert start_res["ok"] is True
    assert fake_mgr.started_kwargs[-1]["annotate"] is True

    # Normal click, blocked click (stale state), normal type, blocked type, normal swipe, scroll-to
    st = action_tree(dev)["state_id"]
    assert action_click(dev, xy="200,722")["ok"] is True
    assert action_click(dev, xy="200,722", state="st_stale000")["blocked"] is True
    assert action_type(dev, content="SAVE20", xy="200,320")["ok"] is True
    assert action_type(dev, content="NOPE", state="st_stale000")["blocked"] is True
    assert action_swipe(dev, direction="up")["ok"] is True
    assert action_scroll_to(dev, label="Pay Now", click_found=True)["ok"] is True

    actions_seen = [(ev["action"], ev["blocked"], ev.get("error_code")) for _, ev, _ in recorded_events]
    assert ("click", False, None) in actions_seen
    assert ("click", True, "stale_state_ref") in actions_seen
    assert ("type", False, None) in actions_seen
    assert ("type", True, "stale_state_ref") in actions_seen
    assert ("swipe", False, None) in actions_seen
    assert ("scroll-to", False, None) in actions_seen

    # Verify daemon post-exec hook scheduling runs annotate_recording_mp4 OUTSIDE exec_lock!
    exec_lock_held = True
    annotate_calls: list[tuple[dict[str, Any], bool]] = []

    def fake_annotate(payload: dict[str, Any]) -> dict[str, Any]:
        annotate_calls.append((payload, exec_lock_held))
        return {
            "ok": True,
            "annotated": True,
            "path": payload["video_path"],
            "events_drawn": len(payload["action_events"]),
            "blocked_events": 2,
            "frames_total": 10,
            "frames_annotated": 6,
            "bytes": 9876,
            "elapsed_ms": 18.5,
        }

    monkeypatch.setattr(actions_mod, "annotate_recording_mp4", fake_annotate)

    scheduled_hooks: list[Any] = []
    monkeypatch.setattr(actions_mod, "is_in_daemon_exec", lambda: True)
    monkeypatch.setattr(actions_mod, "schedule_post_exec_hook", lambda fn: scheduled_hooks.append(fn))

    stop_res = action_record_stop(dev, json_output=True)
    # While still inside exec_lock, annotation has NOT run yet!
    assert stop_res.get("_annotation_deferred") is True
    assert len(scheduled_hooks) == 1
    assert annotate_calls == []

    # Simulate daemon releasing exec_lock and running post_exec_hooks
    exec_lock_held = False
    hook_stdout = scheduled_hooks[0]()
    assert len(annotate_calls) == 1
    assert annotate_calls[0][1] is False  # Ran OUTSIDE exec_lock!
    parsed = json.loads(hook_stdout)
    assert parsed["annotation"]["annotated"] is True
    assert parsed["annotation"]["events_drawn"] >= 6
    assert parsed["bytes"] == 9876
    assert "_annotation_deferred" not in parsed

    # Also verify --no-daemon inline annotation path
    monkeypatch.setattr(actions_mod, "is_in_daemon_exec", lambda: False)
    annotate_calls.clear()
    inline_res = action_record_stop(dev)
    assert len(annotate_calls) == 1
    assert inline_res["annotation"]["annotated"] is True
    assert inline_res["bytes"] == 9876


# ---------------------------------------------------------------------------
# 6. CLI Wiring: Outcome Slot (Text Mode), --state, --annotate, wda --port auto, bridge auto-forward
# ---------------------------------------------------------------------------


def test_cli_outcome_slot_state_annotate_wda_auto_and_bridge_wiring(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = CliRunner()
    phys_dev = DeviceInfo(udid="PHYS-CLI-1", name="iPhone 16 Pro", kind="physical", state="connected")
    monkeypatch.setattr(cli_mod, "resolve_device", lambda *a, **kw: phys_dev)

    # 6a. Thread-local outcome slot captures exact error_code in plain text mode!
    monkeypatch.setattr(
        cli_mod,
        "action_click",
        lambda d, **kw: {
            "ok": False,
            "blocked": True,
            "error_code": "stale_state_ref",
            "error": "State token 'st_00001111' was superseded.",
            "hint": "Re-run `iap tree`.",
        },
    )
    r_blk = runner.invoke(cli, ["--no-daemon", "click", "--xy", "100,200", "--state", "st_00001111"])
    assert r_blk.exit_code == 1
    assert "Blocked [stale_state_ref]:" in r_blk.output
    outcome = pop_last_cmd_outcome()
    assert outcome is not None
    assert outcome["blocked"] is True
    assert outcome["error_code"] == "stale_state_ref"
    # Popping again returns None
    assert pop_last_cmd_outcome() is None

    # _fail also populates outcome slot in text mode
    from ios_autopilot.backends import BackendError

    monkeypatch.setattr(
        cli_mod,
        "action_tree",
        lambda *a, **kw: (_ for _ in ()).throw(BackendError("WDA timed out", code="wda_wedged")),
    )
    r_fail = runner.invoke(cli, ["--no-daemon", "tree"])
    assert r_fail.exit_code == 1
    fail_outcome = pop_last_cmd_outcome()
    assert fail_outcome is not None
    assert fail_outcome["ok"] is False
    assert fail_outcome["error_code"] == "wda_wedged"

    # 6b. CLI --state forwarding on click, type, swipe
    seen_type: list[dict[str, Any]] = []
    seen_swipe: list[dict[str, Any]] = []
    monkeypatch.setattr(
        cli_mod,
        "action_type",
        lambda d, **kw: seen_type.append(kw) or {"ok": True, "backend": "wda", "elapsed_ms": 9.0},
    )
    monkeypatch.setattr(
        cli_mod,
        "action_swipe",
        lambda d, **kw: seen_swipe.append(kw)
        or {"ok": True, "from": [200, 600], "to": [200, 200], "backend": "wda", "elapsed_ms": 12.0},
    )
    assert runner.invoke(cli, ["--no-daemon", "type", "abc", "--state", "st_11223344"]).exit_code == 0
    assert seen_type[-1]["state"] == "st_11223344"
    assert runner.invoke(cli, ["--no-daemon", "swipe", "up", "--state", "st_11223344"]).exit_code == 0
    assert seen_swipe[-1]["state"] == "st_11223344"

    # 6c. CLI record start --annotate forwards annotate=True
    seen_rec_start: list[dict[str, Any]] = []

    class _RecMgrStub:
        def start_recording(self, d: DeviceInfo, **kw: Any) -> dict[str, Any]:
            seen_rec_start.append(kw)
            return {
                "ok": True,
                "udid": d.udid,
                "mode": "stream_tee",
                "path": "/tmp/a.mp4",
                "fps": kw["fps"],
                "max_size": kw["max_size"],
                "annotate": kw.get("annotate", False),
                "pid": 11,
            }

    monkeypatch.setattr(cli_mod, "get_record_manager", lambda: _RecMgrStub())
    r_rec = runner.invoke(cli, ["--no-daemon", "record", "start", "--annotate"])
    assert r_rec.exit_code == 0, r_rec.output
    assert seen_rec_start[-1]["annotate"] is True
    assert "annotate=True" in r_rec.output

    # 6d. CLI wda start --port auto and wda restart --port auto
    wda_start_ports: list[Any] = []
    wda_restart_ports: list[Any] = []
    monkeypatch.setattr(
        cli_mod,
        "wda_start",
        lambda d, **kw: wda_start_ports.append(kw["port"])
        or {
            "ok": True,
            "port": 8123,
            "mjpeg_port": 9123,
            "bundle_id": "com.example.wda",
            "xcuitest_pid": 100,
            "forward_pid": 101,
            "elapsed_ms": 50.0,
        },
    )
    monkeypatch.setattr(
        cli_mod,
        "wda_restart",
        lambda d, **kw: wda_restart_ports.append(kw["port"])
        or {
            "ok": True,
            "port": 8123,
            "mjpeg_port": 9123,
            "bundle_id": "com.example.wda",
            "xcuitest_pid": 102,
            "forward_pid": 103,
        },
    )
    assert runner.invoke(cli, ["--no-daemon", "wda", "start", "--port", "auto"]).exit_code == 0
    assert wda_start_ports[-1] == "auto"
    assert runner.invoke(cli, ["--no-daemon", "wda", "start", "--port", "8105"]).exit_code == 0
    assert wda_start_ports[-1] == 8105
    assert runner.invoke(cli, ["--no-daemon", "wda", "restart", "--port", "auto"]).exit_code == 0
    assert wda_restart_ports[-1] == "auto"

    # 6e. Bridge CLI & action_state pass udid + device_kind to BridgeClient for physical auto-forward
    bridge_inits: list[dict[str, Any]] = []

    class _SpyBridgeClient:
        def __init__(self, port: int | None = None, udid: str | None = None, device_kind: str | None = None, **kw: Any) -> None:
            self.port = port or 18282
            bridge_inits.append({"port": port, "udid": udid, "device_kind": device_kind})

        def ping(self) -> dict[str, Any]:
            return {"ok": True, "elapsed_ms": 4.0, "data": {"pong": True}}

        def state(self) -> dict[str, Any]:
            return {"ok": True, "elapsed_ms": 5.0, "data": {"screen": "home"}}

    monkeypatch.setattr(cli_mod, "BridgeClient", _SpyBridgeClient)
    monkeypatch.setattr(actions_mod, "BridgeClient", _SpyBridgeClient)
    monkeypatch.setattr(actions_mod, "get_backend", lambda *a, **kw: _FakeOCCBackend(phys_dev))

    r_bp = runner.invoke(cli, ["--no-daemon", "bridge", "ping"])
    assert r_bp.exit_code == 0, r_bp.output
    assert bridge_inits[-1] == {"port": None, "udid": phys_dev.udid, "device_kind": "physical"}

    st_res = action_state(phys_dev)
    assert st_res["ok"] is True
    assert st_res["bridge"]["reachable"] is True
    assert bridge_inits[-1] == {"port": None, "udid": phys_dev.udid, "device_kind": "physical"}


# ---------------------------------------------------------------------------
# 7. Real Daemon Integration: `record stop` post-exec annotation never holds exec_lock
# ---------------------------------------------------------------------------


def test_daemon_record_stop_annotates_concurrently_outside_exec_lock(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    sock_path = f"/tmp/iap-test-occ-ann-{os.getpid()}.sock"
    dev = DeviceInfo(udid="DAEMON-ANN-1", name="iPhone", kind="physical", state="connected")
    be = _FakeOCCBackend(dev, elements=_default_elements())

    monkeypatch.setattr(cli_mod, "resolve_device", lambda *a, **kw: dev)
    monkeypatch.setattr(actions_mod, "get_backend", lambda *a, **kw: be)

    ann_started = threading.Event()
    ann_release = threading.Event()

    class _DaemonRecMgr:
        def stop_recording_with_payload(
            self, udid: str, analyze: bool | None = None, *, session: str = ""
        ) -> tuple[dict[str, Any], dict[str, Any] | None]:
            return (
                {
                    "ok": True,
                    "udid": udid,
                    "mode": "stream_tee",
                    "path": str(tmp_path / "d.mp4"),
                    "bytes": 1000,
                    "duration_ms": 400.0,
                    "annotate": True,
                },
                {
                    "video_path": str(tmp_path / "d.mp4"),
                    "fps": 15,
                    "written_frames": [(0, "f1", 10.0)],
                    "action_events": [{"action": "click", "monotonic_ts": 10.0, "pt_xy": [200, 722]}],
                },
            )

        def status(self, udid: str | None = None, *, session: str = "") -> dict[str, Any]:
            return {}

        def stop_all(self) -> None:
            pass

    def blocking_annotate(payload: dict[str, Any]) -> dict[str, Any]:
        ann_started.set()
        ann_release.wait(timeout=5.0)
        return {
            "ok": True,
            "annotated": True,
            "path": payload["video_path"],
            "events_drawn": 1,
            "blocked_events": 0,
            "frames_total": 6,
            "frames_annotated": 4,
            "bytes": 5555,
            "elapsed_ms": 22.0,
        }

    fake_mgr = _DaemonRecMgr()
    monkeypatch.setattr(cli_mod, "get_record_manager", lambda: fake_mgr)
    monkeypatch.setattr(actions_mod, "get_record_manager", lambda: fake_mgr)
    monkeypatch.setattr(actions_mod, "annotate_recording_mp4", blocking_annotate)

    srv_thread = threading.Thread(
        target=daemon_mod.serve_daemon,
        kwargs={"socket_path": sock_path, "idle_timeout": 30},
        daemon=True,
    )
    srv_thread.start()

    try:
        deadline = time.perf_counter() + 5.0
        while time.perf_counter() < deadline:
            if daemon_mod.daemon_status(sock_path).get("running"):
                break
            time.sleep(0.05)

        stop_holder: list[dict[str, Any]] = []

        def run_stop() -> None:
            stop_holder.append(
                daemon_mod.send_daemon_request(
                    {"action": "exec", "protocol": 2, "argv": ["--json", "record", "stop"], "env": {}},
                    socket_path=sock_path,
                    timeout=10.0,
                )
            )

        t_stop = threading.Thread(target=run_stop, daemon=True)
        t_stop.start()

        # Wait until post-exec annotation is actively running
        assert ann_started.wait(timeout=3.0), "Post-exec annotation hook did not start"

        # While annotation is blocked, another exec (`tree`) MUST complete without waiting!
        tree_resp = daemon_mod.send_daemon_request(
            {"action": "exec", "protocol": 2, "argv": ["--json", "tree"], "env": {}},
            socket_path=sock_path,
            timeout=3.0,
        )
        assert tree_resp["ok"] is True
        assert json.loads(tree_resp["stdout"])["state_id"].startswith("st_")

        # Now let annotation finish and verify record stop returned single valid JSON with annotation metadata
        ann_release.set()
        t_stop.join(timeout=5.0)
        assert len(stop_holder) == 1
        assert stop_holder[0]["ok"] is True
        stop_json = json.loads(stop_holder[0]["stdout"])
        assert stop_json["annotation"]["annotated"] is True
        assert stop_json["annotation"]["events_drawn"] == 1
        assert stop_json["bytes"] == 5555
        assert "_annotation_deferred" not in stop_json
    finally:
        ann_release.set()
        daemon_mod.stop_daemon(sock_path)
        srv_thread.join(timeout=3.0)

