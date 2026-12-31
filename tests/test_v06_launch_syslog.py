"""Tests for v0.6 Track B: launch args, tree --auto-recover, snap cooldown guard, and syslog --bundle-id."""

from __future__ import annotations

import io
import json
import plistlib
import subprocess
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from ios_autopilot.actions import action_open, action_snap, action_syslog, action_tree
from ios_autopilot.backends import BackendError, IOSBackend
from ios_autopilot.device import (
    DeviceError,
    get_app_info,
    physical_launch,
    resolve_bundle_executable,
    sim_launch,
)
from ios_autopilot.models import Bounds, DeviceInfo, TreeSnapshot, UIElement


def _write_dummy_png(path: str, size: tuple[int, int] = (120, 240)) -> str:
    img = Image.new("RGB", size, color=(32, 64, 96))
    img.save(path, format="PNG")
    return path


class _FakeBackend(IOSBackend):
    name = "wda"
    tier = "L2"

    def __init__(
        self,
        device: DeviceInfo,
        *,
        wedged: bool = False,
        screenshot_via: str | None = None,
        screenshot_reason: str | None = None,
        tree_result: TreeSnapshot | Exception | None = None,
    ) -> None:
        super().__init__(device)
        self._wedged = wedged
        self.last_screenshot_via = screenshot_via
        self.last_screenshot_reason = screenshot_reason
        self._tree_result = tree_result
        self.tree_calls: list[dict[str, Any]] = []
        self.open_calls: list[dict[str, Any]] = []
        self.screenshot_calls: list[str] = []

    def is_wda_wedged(self) -> bool:
        return self._wedged

    def get_screen_size(self) -> tuple[int, int]:
        return (393, 852)

    def get_tree(
        self,
        interactive_only: bool = False,
        include_offscreen: bool = False,
        include_containers: bool = False,
        top_window: bool = False,
        max_elements: int = 120,
    ) -> TreeSnapshot:
        self.tree_calls.append(
            {
                "interactive_only": interactive_only,
                "include_offscreen": include_offscreen,
                "include_containers": include_containers,
                "top_window": top_window,
                "max_elements": max_elements,
            }
        )
        if isinstance(self._tree_result, Exception):
            raise self._tree_result
        if self._tree_result is not None:
            return self._tree_result
        return TreeSnapshot(
            udid=self.device.udid,
            backend=self.name,
            screen_width=393,
            screen_height=852,
            elements=[
                UIElement(
                    index=1,
                    role="Button",
                    label="OK",
                    bounds=Bounds(100, 200, 80, 44),
                    interactive=True,
                )
            ],
        )

    def tap(self, x: int, y: int) -> dict[str, Any]:
        return {"ok": True, "x": x, "y": y, "backend": self.name}

    def type_text(self, text: str, clear: bool = False, verify: bool = True) -> dict[str, Any]:
        return {"ok": True, "text": text, "backend": self.name}

    def swipe(self, x1: int, y1: int, x2: int, y2: int, duration_s: float = 0.35) -> dict[str, Any]:
        return {"ok": True, "backend": self.name}

    def press_key(self, key: str) -> dict[str, Any]:
        return {"ok": True, "key": key, "backend": self.name}

    def screenshot(self, out_path: str) -> str:
        self.screenshot_calls.append(out_path)
        return _write_dummy_png(out_path)

    def open_app(
        self,
        target: str,
        env: dict[str, str] | None = None,
        restart: bool = False,
        args: list[str] | None = None,
    ) -> dict[str, Any]:
        self.open_calls.append({"target": target, "env": env, "restart": restart, "args": args})
        return {
            "ok": True,
            "target": target,
            "env": env,
            "restart": restart,
            "args": args,
            "backend": self.name,
        }


# ---------------------------------------------------------------------------
# Item 3: Launch arguments in physical_launch, sim_launch, and action_open
# ---------------------------------------------------------------------------


def test_physical_launch_args_alone_and_with_env(monkeypatch: pytest.MonkeyPatch) -> None:
    seen_cmds: list[list[str]] = []

    def fake_run_cmd(cmd, timeout=30.0, check=False, env=None):
        seen_cmds.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, "Launched pid 42", "")

    monkeypatch.setattr("ios_autopilot.device.find_executable", lambda name: "/usr/bin/xcrun" if name == "xcrun" else None)
    monkeypatch.setattr("ios_autopilot.device.run_cmd", fake_run_cmd)

    # Args alone
    res1 = physical_launch("00008110-001234567890001E", "com.example.app", args=["-AppleLanguages", "(en)", 123])
    assert res1["ok"] is True
    assert res1["via"] == "devicectl"
    assert res1["args"] == ["-AppleLanguages", "(en)", "123"]
    assert "env_keys" not in res1
    assert seen_cmds[0] == [
        "/usr/bin/xcrun",
        "devicectl",
        "device",
        "process",
        "launch",
        "--device",
        "00008110-001234567890001E",
        "com.example.app",
        "--",
        "-AppleLanguages",
        "(en)",
        "123",
    ]

    # Args combined with env
    res2 = physical_launch(
        "00008110-001234567890001E",
        "com.example.app",
        env={"MOCK": "1", "MODE": "qa"},
        args=["--reset-state", "--port", "8080"],
    )
    assert res2["ok"] is True
    assert res2["env_keys"] == ["MOCK", "MODE"]
    assert res2["args"] == ["--reset-state", "--port", "8080"]
    cmd2 = seen_cmds[1]
    assert cmd2[:7] == ["/usr/bin/xcrun", "devicectl", "device", "process", "launch", "--device", "00008110-001234567890001E"]
    assert cmd2[7] == "--environment-variables"
    assert json.loads(cmd2[8]) == {"MOCK": "1", "MODE": "qa"}
    assert cmd2[9:] == ["com.example.app", "--", "--reset-state", "--port", "8080"]


def test_physical_launch_refuses_dvt_fallback_when_args_supplied(monkeypatch: pytest.MonkeyPatch) -> None:
    seen_cmds: list[list[str]] = []

    def fake_run_cmd(cmd, timeout=30.0, check=False, env=None):
        seen_cmds.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 1, "", "devicectl launch failed")

    monkeypatch.setattr("ios_autopilot.device.find_executable", lambda name: "/usr/bin/xcrun" if name == "xcrun" else None)
    monkeypatch.setattr("ios_autopilot.device.pymobiledevice3_cmd", lambda: ["pymobiledevice3"])
    monkeypatch.setattr("ios_autopilot.device.run_cmd", fake_run_cmd)

    with pytest.raises(DeviceError, match="devicectl"):
        physical_launch("00008110-001234567890001E", "com.example.app", args=["-UI_TESTING", "YES"])

    # Only devicectl was attempted; dvt launch was NOT invoked
    assert len(seen_cmds) == 1
    assert seen_cmds[0][1] == "devicectl"


def test_physical_launch_without_env_or_args_still_falls_back_to_dvt(monkeypatch: pytest.MonkeyPatch) -> None:
    seen_cmds: list[list[str]] = []

    def fake_run_cmd(cmd, timeout=30.0, check=False, env=None):
        seen_cmds.append(list(cmd))
        if "devicectl" in cmd:
            return subprocess.CompletedProcess(cmd, 1, "", "devicectl failed")
        return subprocess.CompletedProcess(cmd, 0, "Launched", "")

    monkeypatch.setattr("ios_autopilot.device.find_executable", lambda name: "/usr/bin/xcrun" if name == "xcrun" else None)
    monkeypatch.setattr("ios_autopilot.device.pymobiledevice3_cmd", lambda: ["pymobiledevice3"])
    monkeypatch.setattr("ios_autopilot.device.pmd3_tunnel_args", lambda udid: ["--tunnel", udid])
    monkeypatch.setattr("ios_autopilot.device.run_cmd", fake_run_cmd)

    res = physical_launch("00008110-001234567890001E", "com.example.app")
    assert res["ok"] is True
    assert res["via"] == "pymobiledevice3"
    assert len(seen_cmds) == 2
    assert seen_cmds[1][:4] == ["pymobiledevice3", "developer", "dvt", "launch"]


def test_sim_launch_coerces_non_string_args(monkeypatch: pytest.MonkeyPatch) -> None:
    seen_cmds: list[list[str]] = []

    def fake_run_cmd(cmd, timeout=30.0, check=False, env=None):
        seen_cmds.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, "com.example.sim: 999", "")

    monkeypatch.setattr("ios_autopilot.device.run_cmd", fake_run_cmd)
    res = sim_launch("SIM-1", "com.example.sim", args=["--port", 8080, True])
    assert res["ok"] is True
    assert res["args"] == ["--port", "8080", "True"]
    assert seen_cmds[0] == ["xcrun", "simctl", "launch", "SIM-1", "com.example.sim", "--port", "8080", "True"]


def test_action_open_passes_launch_args_and_rejects_url(monkeypatch: pytest.MonkeyPatch) -> None:
    dev = DeviceInfo(udid="00008110-001234567890001E", name="iPhone", kind="physical", state="connected")
    be = _FakeBackend(dev)
    monkeypatch.setattr("ios_autopilot.actions.get_backend", lambda *a, **kw: be)

    res = action_open(
        dev,
        "com.example.app",
        restart=True,
        env_vars={"ENV": "qa"},
        launch_args=["-AppleLanguages", "(zh-Hans)", 42],
    )
    assert res["ok"] is True
    assert res["restarted"] is True
    assert res["args"] == ["-AppleLanguages", "(zh-Hans)", "42"]
    assert be.open_calls == [
        {
            "target": "com.example.app",
            "env": {"ENV": "qa"},
            "restart": True,
            "args": ["-AppleLanguages", "(zh-Hans)", "42"],
        }
    ]

    # Rejects launch_args with URL targets
    with pytest.raises(DeviceError, match="cannot be used with URL targets"):
        action_open(dev, "myapp://settings", launch_args=["--debug"])


def test_action_open_legacy_backend_without_args_kwarg_still_works(monkeypatch: pytest.MonkeyPatch) -> None:
    dev = DeviceInfo(udid="00008110-001234567890001E", name="iPhone", kind="physical", state="connected")

    class _LegacyBackend(_FakeBackend):
        def open_app(self, target: str, env: dict[str, str] | None = None, restart: bool = False) -> dict[str, Any]:
            return {"ok": True, "target": target, "env": env, "restart": restart, "backend": self.name}

    monkeypatch.setattr("ios_autopilot.actions.get_backend", lambda *a, **kw: _LegacyBackend(dev))
    res = action_open(dev, "com.example.app", restart=True, env_vars={"A": "1"}, launch_args=None)
    assert res["ok"] is True
    assert "args" not in res


# ---------------------------------------------------------------------------
# Item 4: action_tree --auto-recover & action_snap cooldown guard
# ---------------------------------------------------------------------------


def test_action_tree_auto_recover_on_wda_wedged_and_propagates_when_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dev = DeviceInfo(udid="00008110-001234567890001E", name="iPhone", kind="physical", state="connected")
    wedged_err = BackendError("WDA GET /source wedged after 12s", code="wda_wedged")

    be_wedged = _FakeBackend(dev, tree_result=wedged_err)
    be_fresh = _FakeBackend(dev)
    backends = [be_wedged, be_fresh]
    events: list[tuple[str, Any]] = []

    def fake_get_backend(device, preference="auto", wda_url=None):
        events.append(("get_backend", len(backends)))
        return backends.pop(0)

    def fake_wda_restart(device, port=8100):
        events.append(("wda_restart", device.udid, port))
        return {"ok": True, "restarted": True}

    def fake_invalidate(udid=None):
        events.append(("invalidate_backend", udid))

    monkeypatch.setattr("ios_autopilot.actions.get_backend", fake_get_backend)
    monkeypatch.setattr("ios_autopilot.wda_manager.wda_restart", fake_wda_restart)
    monkeypatch.setattr("ios_autopilot.backends.base.invalidate_backend", fake_invalidate)
    monkeypatch.setattr("ios_autopilot.actions.save_element_cache", lambda *a, **kw: None)

    res = action_tree(dev, auto_recover=True)
    assert res["auto_recovered"] is True
    assert res["element_count"] == 1
    assert events == [
        ("get_backend", 2),
        ("wda_restart", dev.udid, 8100),
        ("invalidate_backend", dev.udid),
        ("get_backend", 1),
    ]

    # When auto_recover=False, propagate the exact BackendError with code="wda_wedged" intact
    events.clear()
    monkeypatch.setattr("ios_autopilot.actions.get_backend", lambda *a, **kw: _FakeBackend(dev, tree_result=wedged_err))
    with pytest.raises(BackendError) as exc_info:
        action_tree(dev, auto_recover=False)
    assert getattr(exc_info.value, "code", None) == "wda_wedged"
    assert events == []


def test_action_tree_auto_recover_on_timeout_message_and_skips_simulator(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    phys = DeviceInfo(udid="00008110-001234567890001E", name="iPhone", kind="physical", state="connected")
    timeout_err = BackendError("WDA GET /source timed out after 12s")
    backends = [_FakeBackend(phys, tree_result=timeout_err), _FakeBackend(phys)]
    restarted: list[str] = []

    monkeypatch.setattr("ios_autopilot.actions.get_backend", lambda *a, **kw: backends.pop(0))
    monkeypatch.setattr("ios_autopilot.wda_manager.wda_restart", lambda d, port=8100: restarted.append(d.udid) or {"ok": True})
    monkeypatch.setattr("ios_autopilot.backends.base.invalidate_backend", lambda u=None: None)
    monkeypatch.setattr("ios_autopilot.actions.save_element_cache", lambda *a, **kw: None)

    res = action_tree(phys, auto_recover=True)
    assert res["auto_recovered"] is True
    assert restarted == [phys.udid]

    # Simulator should NOT invoke wda_restart even with auto_recover=True
    sim = DeviceInfo(udid="11111111-2222-3333-4444-555555555555", name="Sim", kind="simulator", state="booted")
    restarted.clear()
    monkeypatch.setattr("ios_autopilot.actions.get_backend", lambda *a, **kw: _FakeBackend(sim, tree_result=timeout_err))
    with pytest.raises(BackendError, match="timed out"):
        action_tree(sim, auto_recover=True)
    assert restarted == []


def test_action_tree_auto_recover_passes_custom_wda_url_port(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    phys = DeviceInfo(udid="00008110-001234567890001E", name="iPhone", kind="physical", state="connected")
    wedged_err = BackendError("WDA GET /source wedged", code="wda_wedged")
    backends = [_FakeBackend(phys, tree_result=wedged_err), _FakeBackend(phys)]
    restart_ports: list[int] = []

    monkeypatch.setattr("ios_autopilot.actions.get_backend", lambda *a, **kw: backends.pop(0))
    monkeypatch.setattr(
        "ios_autopilot.wda_manager.wda_restart",
        lambda d, port=8100: restart_ports.append(port) or {"ok": True, "restarted": True},
    )
    monkeypatch.setattr("ios_autopilot.backends.base.invalidate_backend", lambda u=None: None)
    monkeypatch.setattr("ios_autopilot.actions.save_element_cache", lambda *a, **kw: None)

    res = action_tree(phys, wda_url="http://127.0.0.1:8200", auto_recover=True)
    assert res["auto_recovered"] is True
    assert restart_ports == [8200]


def test_action_snap_som_skips_tree_when_wda_wedged_and_records_screenshot_reason(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    dev = DeviceInfo(udid="00008110-001234567890001E", name="iPhone", kind="physical", state="connected")
    be = _FakeBackend(
        dev,
        wedged=True,
        screenshot_via="pymobiledevice3",
        screenshot_reason="wda_cooldown_active",
    )
    monkeypatch.setattr("ios_autopilot.actions.get_backend", lambda *a, **kw: be)

    out_jpg = str(tmp_path / "snap.jpg")
    res = action_snap(dev, som=True, out_path=out_jpg)
    assert res["ok"] is True
    assert res["som"] is False
    assert "WDA cooldown active; skipped SoM overlay" in res["warning"]
    assert res["screenshot_via"] == "pymobiledevice3"
    assert res["screenshot_reason"] == "wda_cooldown_active"
    assert be.tree_calls == []
    assert Path(out_jpg).exists()


# ---------------------------------------------------------------------------
# Item 5: resolve_bundle_executable, get_app_info.executable, syslog --bundle-id
# ---------------------------------------------------------------------------


def test_resolve_bundle_executable_simulator_metadata_and_listapps_fallback(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    sim = DeviceInfo(udid="SIM-EXE-1", name="iPhone Sim", kind="simulator", state="booted")

    # 1. Direct _sim_read_app_metadata
    app_dir = tmp_path / "DemoApp.app"
    app_dir.mkdir()
    (app_dir / "Info.plist").write_bytes(
        plistlib.dumps(
            {
                "CFBundleIdentifier": "com.example.demo",
                "CFBundleExecutable": "DemoBinary",
                "CFBundleDisplayName": "Demo App",
            }
        )
    )
    monkeypatch.setattr("ios_autopilot.device.sim_get_app_container", lambda u, b, container="app": str(app_dir))
    monkeypatch.setattr("ios_autopilot.device.find_executable", lambda name: None)

    assert resolve_bundle_executable(sim, "com.example.demo") == "DemoBinary"
    info = get_app_info(sim, "com.example.demo")
    assert info["executable"] == "DemoBinary"

    # 2. Fallback to `simctl listapps` + `plutil` when _sim_read_app_metadata fails
    monkeypatch.setattr(
        "ios_autopilot.device._sim_read_app_metadata",
        lambda u, b: (_ for _ in ()).throw(DeviceError("container unavailable")),
    )
    monkeypatch.setattr(
        "ios_autopilot.device.find_executable",
        lambda name: f"/usr/bin/{name}" if name in ("xcrun", "plutil") else None,
    )
    monkeypatch.setattr(
        "ios_autopilot.device.run_cmd",
        lambda cmd, timeout=20.0, check=False, env=None: subprocess.CompletedProcess(cmd, 0, "{plist}", ""),
    )
    monkeypatch.setattr(
        "ios_autopilot.device.subprocess.run",
        lambda *a, **kw: subprocess.CompletedProcess(
            a[0],
            0,
            json.dumps({"com.example.fallback": {"CFBundleExecutable": "FallbackBin"}}),
            "",
        ),
    )
    assert resolve_bundle_executable(sim, "com.example.fallback") == "FallbackBin"


def test_resolve_bundle_executable_physical_pmd3_and_devicectl_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    phys = DeviceInfo(udid="00008110-001234567890001E", name="iPhone", kind="physical", state="connected")

    # 1. Physical via _pmd3_apps_list_raw (User -> Any fallback for system app)
    seen_types: list[str] = []

    def fake_pmd3_raw(udid: str, app_type: str = "User") -> dict[str, Any]:
        seen_types.append(app_type)
        if app_type == "User":
            return {"com.example.corp": {"CFBundleExecutable": "CorpMainBin"}}
        return {"com.apple.Preferences": {"CFBundleExecutable": "Preferences"}}

    monkeypatch.setattr("ios_autopilot.device._pmd3_apps_list_raw", fake_pmd3_raw)
    assert resolve_bundle_executable(phys, "com.example.corp") == "CorpMainBin"
    assert seen_types == ["User"]

    seen_types.clear()
    assert resolve_bundle_executable(phys, "com.apple.Preferences") == "Preferences"
    assert seen_types == ["User", "Any"]

    # 2. Physical fallback via `xcrun devicectl device info apps` (.app URL unquoting)
    monkeypatch.setattr(
        "ios_autopilot.device._pmd3_apps_list_raw",
        lambda u, app_type="User": (_ for _ in ()).throw(DeviceError("pmd3 unavailable")),
    )
    monkeypatch.setattr(
        "ios_autopilot.device.find_executable",
        lambda name: "/usr/bin/xcrun" if name == "xcrun" else None,
    )

    def fake_devicectl_run(cmd, timeout=30.0, check=False, env=None):
        out_path = cmd[cmd.index("--json-output") + 1]
        Path(out_path).write_text(
            json.dumps(
                {
                    "result": {
                        "apps": [
                            {
                                "bundleIdentifier": "com.example.cool",
                                "url": "file:///private/var/containers/Bundle/Application/UUID/My%20Cool%20App.app/",
                            }
                        ]
                    }
                }
            ),
            encoding="utf-8",
        )
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr("ios_autopilot.device.run_cmd", fake_devicectl_run)
    assert resolve_bundle_executable(phys, "com.example.cool") == "My Cool App"

    # 3. Missing bundle & empty bundle raise DeviceError
    with pytest.raises(DeviceError, match="Could not resolve executable process name"):
        resolve_bundle_executable(phys, "com.example.nonexistent")
    with pytest.raises(DeviceError, match="must not be empty"):
        resolve_bundle_executable(phys, "   ")


def test_action_syslog_bundle_id_simulator_physical_and_conflict(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sim = DeviceInfo(udid="SIM-LOG-1", name="Sim", kind="simulator", state="booted")
    phys = DeviceInfo(udid="00008110-001234567890001E", name="iPhone", kind="physical", state="connected")

    # 1. Conflict between process and bundle_id
    with pytest.raises(DeviceError, match="Cannot specify both --process and --bundle-id"):
        action_syslog(sim, process="Demo", bundle_id="com.example.demo")

    # 2. Simulator log show with resolved bundle executable
    sim_cmds: list[list[str]] = []
    monkeypatch.setattr("ios_autopilot.actions.resolve_bundle_executable", lambda d, b: "MyAppExec")
    monkeypatch.setattr("ios_autopilot.actions.find_executable", lambda name: "/usr/bin/xcrun" if name == "xcrun" else None)

    def fake_sim_log(cmd, timeout=25.0, check=False, env=None):
        sim_cmds.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, "line 1\nline 2\n", "")

    monkeypatch.setattr("ios_autopilot.actions.run_cmd", fake_sim_log)
    res_sim = action_syslog(sim, bundle_id="com.example.myapp", predicate='eventMessage CONTAINS "boot"')
    assert res_sim["ok"] is True
    assert res_sim["bundle_id"] == "com.example.myapp"
    assert res_sim["resolved_process"] == "MyAppExec"
    assert res_sim["lines"] == ["line 1", "line 2"]
    pred_arg = sim_cmds[0][sim_cmds[0].index("--predicate") + 1]
    assert 'process == "MyAppExec"' in pred_arg
    assert 'eventMessage CONTAINS "boot"' in pred_arg

    # 3. Physical syslog live with resolved --process-name
    phys_cmds: list[list[str]] = []
    monkeypatch.setattr("ios_autopilot.actions.pymobiledevice3_cmd", lambda: ["pymobiledevice3"])

    class _FakePopen:
        def __init__(self, cmd, **kwargs) -> None:
            phys_cmds.append(list(cmd))
            self.stdout = io.StringIO("log A\nlog B\n")
            self._terminated = False

        def poll(self):
            return 0 if self._terminated else None

        def terminate(self):
            self._terminated = True

        def wait(self, timeout=None):
            return 0

        def kill(self):
            self._terminated = True

    monkeypatch.setattr("ios_autopilot.actions.subprocess.Popen", _FakePopen)
    monkeypatch.setattr("ios_autopilot.actions.select.select", lambda r, w, x, t: (r, [], []))

    res_phys = action_syslog(phys, bundle_id="com.example.myapp", duration=0.5, lines=10)
    assert res_phys["ok"] is True
    assert res_phys["bundle_id"] == "com.example.myapp"
    assert res_phys["resolved_process"] == "MyAppExec"
    assert res_phys["process"] == "MyAppExec"
    assert res_phys["lines"] == ["log A", "log B"]
    assert phys_cmds[0] == [
        "pymobiledevice3",
        "syslog",
        "live",
        "--no-color",
        "--udid",
        phys.udid,
        "--process-name",
        "MyAppExec",
    ]
