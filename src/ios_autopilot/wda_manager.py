"""Physical device WebDriverAgent (WDA) lifecycle manager (`iap wda start/restart/stop/status`).

Automates the 3-step physical WDA launch sequence:
  1. Clean up stale `WebDriverAgentRunner-Runner` processes on the device
  2. Launch installed WDA via `pymobiledevice3 developer dvt xcuitest`
  3. Forward device port 8100 to localhost via `pymobiledevice3 usbmux forward`
"""

from __future__ import annotations

import http.client
import json
import os
import re
import signal
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

from .daemon import notify_daemon_invalidate
from .device import (
    DeviceError,
    find_executable,
    list_apps,
    pmd3_tunnel_args,
    pymobiledevice3_cmd,
    run_cmd,
)
from .models import DeviceInfo

DEFAULT_WDA_BUNDLE_ID = "com.facebook.WebDriverAgentRunner.xctrunner"


def _state_path(udid: str) -> Path:
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", udid or "default")
    d = Path(tempfile.gettempdir()) / "ios-autopilot-wda"
    d.mkdir(parents=True, exist_ok=True)
    return d / f"{safe}.json"


def _load_state(udid: str) -> dict[str, Any]:
    path = _state_path(udid)
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def _save_state(udid: str, state: dict[str, Any]) -> None:
    try:
        _state_path(udid).write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        pass


def _pid_alive(pid: int | None) -> bool:
    if not pid or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _kill_pid(pid: int | None) -> bool:
    if not pid or pid <= 0:
        return False
    try:
        os.killpg(os.getpgid(pid), signal.SIGTERM)
        return True
    except Exception:
        try:
            os.kill(pid, signal.SIGTERM)
            return True
        except Exception:
            return False


def _probe_wda_http(port: int, timeout: float = 1.2) -> bool:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        conn.request("GET", "/status")
        resp = conn.getresponse()
        resp.read()
        return resp.status == 200
    except Exception:
        return False
    finally:
        conn.close()


def discover_wda_bundle_id(device: DeviceInfo) -> str:
    """Find an installed WebDriverAgentRunner `.xctrunner` bundle ID on the device."""
    try:
        apps = list_apps(device, filter_text="webdriveragent")
        for app in apps:
            bid = app.get("bundle_id", "")
            if bid.endswith(".xctrunner") or "webdriveragentrunner" in bid.lower():
                return bid
    except Exception:
        pass
    return DEFAULT_WDA_BUNDLE_ID


def wda_status(device: DeviceInfo, port: int = 8100) -> dict[str, Any]:
    state = _load_state(device.udid)
    eff_port = int(state.get("port") or port)
    reachable = _probe_wda_http(eff_port)
    return {
        "ok": True,
        "udid": device.udid,
        "port": eff_port,
        "reachable": reachable,
        "bundle_id": state.get("bundle_id"),
        "xcuitest_pid": state.get("xcuitest_pid"),
        "xcuitest_alive": _pid_alive(state.get("xcuitest_pid")),
        "forward_pid": state.get("forward_pid"),
        "forward_alive": _pid_alive(state.get("forward_pid")),
    }


def _devicectl_terminate_wda(udid: str) -> list[int]:
    """Fallback WDA process cleanup via `xcrun devicectl` when `dvt pkill` fails or times out."""
    xcrun = find_executable("xcrun")
    if not xcrun:
        return []
    terminated: list[int] = []
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(prefix="iap-wda-procs-", suffix=".json", delete=False) as tf:
            tmp_path = tf.name
        proc = run_cmd(
            [xcrun, "devicectl", "device", "info", "processes", "--device", udid, "--json-output", tmp_path],
            timeout=15.0,
        )
        if proc.returncode != 0 or not os.path.exists(tmp_path):
            return []
        data = json.loads(Path(tmp_path).read_text(encoding="utf-8", errors="replace"))
        procs = (data.get("result") or {}).get("runningProcesses") or []
        pids: list[int] = []
        for p in procs:
            if not isinstance(p, dict):
                continue
            exe = str(p.get("executable") or "")
            name = str(p.get("name") or "")
            pid = p.get("processIdentifier")
            if pid is None:
                continue
            if "webdriveragent" in exe.lower() or "webdriveragent" in name.lower():
                try:
                    pids.append(int(pid))
                except (TypeError, ValueError):
                    continue
        for pid in pids:
            try:
                term_proc = run_cmd(
                    [xcrun, "devicectl", "device", "process", "terminate", "--device", udid, "--pid", str(pid)],
                    timeout=10.0,
                )
                if term_proc.returncode == 0:
                    terminated.append(pid)
            except Exception:
                continue
    except Exception:
        return terminated
    finally:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
    return terminated


def wda_stop(device: DeviceInfo, port: int = 8100) -> dict[str, Any]:
    """Stop managed WDA runner + port forwarder and kill stale on-device WDA processes."""
    state = _load_state(device.udid)
    killed_local: list[int] = []
    for key in ("forward_pid", "xcuitest_pid"):
        pid = state.get(key)
        if _kill_pid(pid):
            killed_local.append(int(pid))

    if killed_local:
        wait_deadline = time.monotonic() + 0.5
        while time.monotonic() < wait_deadline:
            if not any(_pid_alive(pid) for pid in killed_local):
                break
            time.sleep(0.05)
        for pid in killed_local:
            if _pid_alive(pid):
                try:
                    os.killpg(os.getpgid(pid), signal.SIGKILL)
                except (ProcessLookupError, PermissionError, OSError):
                    try:
                        os.kill(pid, signal.SIGKILL)
                    except (ProcessLookupError, PermissionError, OSError):
                        pass

    # Also clean up lingering on-device WebDriverAgentRunner-Runner process
    pmd3 = pymobiledevice3_cmd()
    device_pkill_ok = False
    device_pkill_error: str | None = None
    devicectl_terminated_pids: list[int] = []
    if pmd3 and device.kind == "physical":
        try:
            proc = run_cmd(
                [*pmd3, "developer", "dvt", "pkill", *pmd3_tunnel_args(device.udid), "WebDriverAgentRunner-Runner"],
                timeout=12.0,
            )
            device_pkill_ok = proc.returncode == 0
            if not device_pkill_ok:
                device_pkill_error = (proc.stderr or proc.stdout or f"pkill exited with code {proc.returncode}").strip()
        except (subprocess.TimeoutExpired, OSError, Exception) as exc:
            device_pkill_ok = False
            device_pkill_error = str(exc)

    if device.kind == "physical" and not device_pkill_ok:
        devicectl_terminated_pids = _devicectl_terminate_wda(device.udid)

    try:
        _state_path(device.udid).unlink(missing_ok=True)
    except OSError:
        pass

    daemon_cache_invalidated = notify_daemon_invalidate(device.udid)

    return {
        "ok": True,
        "udid": device.udid,
        "port": int(state.get("port") or port),
        "killed_local_pids": killed_local,
        "device_pkill_ok": device_pkill_ok,
        "device_pkill_error": device_pkill_error,
        "devicectl_terminated_pids": devicectl_terminated_pids,
        "daemon_cache_invalidated": daemon_cache_invalidated,
    }


def wda_start(
    device: DeviceInfo,
    bundle_id: str | None = None,
    port: int = 8100,
    timeout: float = 25.0,
    skip_stop: bool = False,
) -> dict[str, Any]:
    """Clean stale WDA processes, launch installed WDA via pymobiledevice3, and forward port."""
    if device.kind != "physical":
        raise DeviceError("`iap wda` manages WebDriverAgent on physical iPhones; Simulators use `axe serve` via `iap daemon`.")

    pmd3 = pymobiledevice3_cmd()
    if not pmd3:
        raise DeviceError(
            "`pymobiledevice3` is required for `iap wda start`. "
            "Install with `pip install 'ios-autopilot[device]'` or `uv tool install pymobiledevice3`."
        )

    if not skip_stop and _probe_wda_http(port):
        st = wda_status(device, port=port)
        st["already_running"] = True
        st["daemon_cache_invalidated"] = notify_daemon_invalidate(device.udid)
        return st

    # Clean any stale managed processes or leftover WebDriverAgentRunner-Runner on device
    if not skip_stop:
        wda_stop(device, port=port)

    resolved_bundle = bundle_id or discover_wda_bundle_id(device)
    t0 = time.perf_counter()

    log_dir = Path(tempfile.gettempdir()) / "ios-autopilot-wda"
    log_dir.mkdir(parents=True, exist_ok=True)
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", device.udid)
    xc_log_path = log_dir / f"{safe}-xcuitest.log"
    fwd_log_path = log_dir / f"{safe}-forward.log"

    xc_cmd = [*pmd3, "developer", "dvt", "xcuitest", *pmd3_tunnel_args(device.udid), resolved_bundle]
    fwd_cmd = [*pmd3, "usbmux", "forward", "--udid", device.udid, str(port), "8100"]

    with open(xc_log_path, "wb") as xc_log, open(fwd_log_path, "wb") as fwd_log:
        xc_proc = subprocess.Popen(
            xc_cmd,
            stdin=subprocess.DEVNULL,
            stdout=xc_log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            close_fds=True,
        )
        fwd_proc = subprocess.Popen(
            fwd_cmd,
            stdin=subprocess.DEVNULL,
            stdout=fwd_log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            close_fds=True,
        )

    _save_state(
        device.udid,
        {
            "udid": device.udid,
            "bundle_id": resolved_bundle,
            "port": port,
            "xcuitest_pid": xc_proc.pid,
            "forward_pid": fwd_proc.pid,
            "xcuitest_log": str(xc_log_path),
            "forward_log": str(fwd_log_path),
            "started_at": time.time(),
        },
    )

    deadline = time.perf_counter() + max(3.0, timeout)
    while time.perf_counter() < deadline:
        if _probe_wda_http(port, timeout=1.0):
            daemon_cache_invalidated = notify_daemon_invalidate(device.udid)
            return {
                "ok": True,
                "udid": device.udid,
                "port": port,
                "bundle_id": resolved_bundle,
                "xcuitest_pid": xc_proc.pid,
                "forward_pid": fwd_proc.pid,
                "already_running": False,
                "daemon_cache_invalidated": daemon_cache_invalidated,
                "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
            }
        if xc_proc.poll() is not None:
            tail = xc_log_path.read_text(encoding="utf-8", errors="replace")[-800:].strip()
            wda_stop(device, port=port)
            raise DeviceError(
                f"WDA runner '{resolved_bundle}' exited prematurely (code {xc_proc.returncode}).\n{tail}"
            )
        if fwd_proc.poll() is not None:
            tail = fwd_log_path.read_text(encoding="utf-8", errors="replace")[-800:].strip()
            wda_stop(device, port=port)
            raise DeviceError(
                f"WDA port forwarder (`usbmux forward {port} 8100`) exited prematurely (code {fwd_proc.returncode}).\n{tail}"
            )
        time.sleep(0.4)

    tail = xc_log_path.read_text(encoding="utf-8", errors="replace")[-600:].strip()
    wda_stop(device, port=port)
    raise DeviceError(
        f"Timed out after {timeout:.0f}s waiting for WDA at http://127.0.0.1:{port}/status. "
        f"Verify '{resolved_bundle}' is installed and trusted on the iPhone.\n{tail}"
    )


def wda_restart(
    device: DeviceInfo,
    bundle_id: str | None = None,
    port: int = 8100,
    timeout: float = 25.0,
) -> dict[str, Any]:
    stop_res = wda_stop(device, port=port)
    res = wda_start(device, bundle_id=bundle_id, port=port, timeout=timeout, skip_stop=True)
    invalidated = notify_daemon_invalidate(device.udid)
    res["restarted"] = True
    for key in ("killed_local_pids", "device_pkill_ok", "device_pkill_error", "devicectl_terminated_pids"):
        if key in stop_res:
            res[key] = stop_res[key]
    res["daemon_cache_invalidated"] = bool(
        invalidated or res.get("daemon_cache_invalidated") or stop_res.get("daemon_cache_invalidated")
    )
    return res
