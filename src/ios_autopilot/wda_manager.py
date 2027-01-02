"""Physical device WebDriverAgent (WDA) lifecycle manager (`iap wda start/restart/stop/status`).

Automates the physical WDA launch sequence:
  1. Clean up stale `WebDriverAgentRunner-Runner` processes on the device
  2. Launch installed WDA via `pymobiledevice3 developer dvt xcuitest`
  3. Forward device port 8100 (HTTP API) and port 9100 (MJPEG screen stream) via `pymobiledevice3 usbmux forward`
"""

from __future__ import annotations

import hashlib
import http.client
import json
import os
import re
import signal
import socket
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
DEFAULT_WDA_MJPEG_PORT = 9100
WDA_PORT_MIN = 8100
WDA_PORT_MAX = 8199
WDA_MJPEG_PORT_MIN = 9100
WDA_MJPEG_PORT_MAX = 9199


def _parse_port_env(name: str) -> int | None:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return None
    try:
        val = int(raw)
        return val if val > 0 else None
    except ValueError:
        return None


def resolve_mjpeg_port(port: int = 8100, mjpeg_port: int | None = None) -> int:
    """Resolve the local forwarded MJPEG port for WDA's device-side port 9100."""
    if mjpeg_port is not None and int(mjpeg_port) > 0:
        return int(mjpeg_port)
    env_port = _parse_port_env("IAP_WDA_MJPEG_PORT")
    if env_port is not None:
        return env_port
    return DEFAULT_WDA_MJPEG_PORT if int(port) == 8100 else int(port) + 1000


def get_wda_mjpeg_url(udid: str) -> str:
    """Return the local WDA MJPEG stream URL for `udid`.

    Precedence: `IAP_WDA_MJPEG_URL` > saved WDA state JSON `mjpeg_port` > `IAP_WDA_MJPEG_PORT` > 9100.
    """
    env_url = os.environ.get("IAP_WDA_MJPEG_URL", "").strip()
    if env_url:
        return env_url
    state = _load_state(udid)
    state_port = state.get("mjpeg_port")
    if state_port is not None:
        try:
            p = int(state_port)
            if p > 0:
                return f"http://127.0.0.1:{p}/"
        except (TypeError, ValueError):
            pass
    env_port = _parse_port_env("IAP_WDA_MJPEG_PORT")
    eff_port = env_port if env_port is not None else DEFAULT_WDA_MJPEG_PORT
    return f"http://127.0.0.1:{eff_port}/"


def get_wda_url_for_udid(udid: str) -> str | None:
    """Return the saved local WDA HTTP URL for `udid` when its state PID or port is active."""
    if not udid:
        return None
    state = _load_state(udid)
    raw_port = state.get("port")
    if raw_port is None:
        return None
    try:
        port = int(raw_port)
    except (TypeError, ValueError):
        return None
    if port <= 0:
        return None
    if (
        _pid_alive(state.get("forward_pid"))
        or _pid_alive(state.get("xcuitest_pid"))
        or _probe_tcp_port(port, timeout=0.25)
    ):
        return f"http://127.0.0.1:{port}"
    return None


def _state_dir_for_udid(udid: str) -> Path:
    return _state_path(udid).parent


def _deterministic_port_offset(udid: str) -> int:
    """Return a deterministic offset in 1..99 derived from `udid`."""
    digest = hashlib.sha256((udid or "default").encode("utf-8")).digest()
    return (int.from_bytes(digest[:4], "big") % 99) + 1


def _collect_other_wda_ports(udid: str) -> tuple[set[int], set[int]]:
    """Scan saved WDA state files for ports held by OTHER devices."""
    used_wda: set[int] = set()
    used_mjpeg: set[int] = set()
    state_dir = _state_dir_for_udid(udid)
    if not state_dir.exists():
        return used_wda, used_mjpeg

    for path in state_dir.glob("*.json"):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(data, dict):
            continue
        other_udid = str(data.get("udid") or "")
        if other_udid == udid:
            continue
        raw_p = data.get("port")
        raw_mp = data.get("mjpeg_port")
        try:
            p_int = int(raw_p) if raw_p is not None else None
        except (TypeError, ValueError):
            p_int = None
        try:
            mp_int = int(raw_mp) if raw_mp is not None else None
        except (TypeError, ValueError):
            mp_int = None

        has_pids = any(data.get(k) is not None for k in ("forward_pid", "xcuitest_pid", "mjpeg_forward_pid"))
        pid_live = (
            _pid_alive(data.get("forward_pid"))
            or _pid_alive(data.get("xcuitest_pid"))
            or _pid_alive(data.get("mjpeg_forward_pid"))
        )
        port_live = bool(p_int and _probe_tcp_port(p_int, timeout=0.15))
        # Treat active PIDs, listening ports, or fresh PID-less port reservations as held
        if pid_live or port_live or not has_pids:
            if p_int and p_int > 0:
                used_wda.add(p_int)
            if mp_int and mp_int > 0:
                used_mjpeg.add(mp_int)
    return used_wda, used_mjpeg


def _allocate_wda_ports(
    udid: str,
    requested_port: int | str = 8100,
    requested_mjpeg: int | None = None,
) -> tuple[int, int]:
    """Allocate non-colliding `(wda_port, mjpeg_port)` for `udid` and persist to state JSON.

    Supports `requested_port="auto"` as well as automatic alternate-port allocation in
    `8100..8199` / `9100..9199` (deterministically hashed from `udid`) when `8100` is
    already held by a different `udid` or bound on localhost by another process.
    """
    is_auto = isinstance(requested_port, str) and requested_port.strip().lower() == "auto"
    if not is_auto:
        try:
            req_int = int(requested_port)
        except (TypeError, ValueError) as exc:
            raise DeviceError(f"Invalid WDA port '{requested_port}'. Pass an integer port or 'auto'.") from exc
    else:
        req_int = WDA_PORT_MIN

    own_state = _load_state(udid)
    try:
        own_port = int(own_state["port"]) if own_state.get("port") is not None else None
    except (TypeError, ValueError):
        own_port = None
    try:
        own_mjpeg = int(own_state["mjpeg_port"]) if own_state.get("mjpeg_port") is not None else None
    except (TypeError, ValueError):
        own_mjpeg = None

    used_wda, used_mjpeg = _collect_other_wda_ports(udid)
    start_offset = _deterministic_port_offset(udid)

    def _pick_free_wda_port() -> int:
        for i in range(99):
            offset = ((start_offset - 1 + i) % 99) + 1
            cand = WDA_PORT_MIN + offset
            if cand in used_wda:
                continue
            if own_port == cand or not _probe_tcp_port(cand, timeout=0.15):
                return cand
        raise DeviceError(f"No free local WDA port available in {WDA_PORT_MIN}..{WDA_PORT_MAX} for {udid}.")

    if not is_auto and req_int != WDA_PORT_MIN:
        chosen_port = req_int
    else:
        if is_auto and own_port is not None and WDA_PORT_MIN <= own_port <= WDA_PORT_MAX and own_port not in used_wda:
            chosen_port = own_port
        elif WDA_PORT_MIN not in used_wda and (own_port == WDA_PORT_MIN or not _probe_tcp_port(WDA_PORT_MIN, timeout=0.15)):
            chosen_port = WDA_PORT_MIN
        else:
            chosen_port = _pick_free_wda_port()

    if requested_mjpeg is not None and int(requested_mjpeg) > 0:
        chosen_mjpeg = int(requested_mjpeg)
    else:
        preferred_mjpeg = resolve_mjpeg_port(port=chosen_port, mjpeg_port=None)
        if preferred_mjpeg not in used_mjpeg and (
            own_mjpeg == preferred_mjpeg or not _probe_tcp_port(preferred_mjpeg, timeout=0.15)
        ):
            chosen_mjpeg = preferred_mjpeg
        else:
            chosen_mjpeg = preferred_mjpeg
            for i in range(99):
                offset = ((start_offset - 1 + i) % 99) + 1
                cand_mp = WDA_MJPEG_PORT_MIN + offset
                if cand_mp in used_mjpeg:
                    continue
                if own_mjpeg == cand_mp or not _probe_tcp_port(cand_mp, timeout=0.15):
                    chosen_mjpeg = cand_mp
                    break

    merged_state = dict(own_state)
    merged_state["udid"] = udid
    merged_state["port"] = chosen_port
    merged_state["mjpeg_port"] = chosen_mjpeg
    _save_state(udid, merged_state)
    return chosen_port, chosen_mjpeg


def list_wda_port_mappings() -> list[dict[str, Any]]:
    """Summarize active/saved WDA port assignments from `<tempdir>/ios-autopilot-wda/*.json`."""
    state_dir = Path(tempfile.gettempdir()) / "ios-autopilot-wda"
    if not state_dir.exists():
        return []
    mappings: list[dict[str, Any]] = []
    for path in sorted(state_dir.glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(data, dict) or not data.get("port"):
            continue
        try:
            port = int(data["port"])
        except (TypeError, ValueError):
            continue
        mjpeg_port = data.get("mjpeg_port")
        fwd_alive = _pid_alive(data.get("forward_pid"))
        xc_alive = _pid_alive(data.get("xcuitest_pid"))
        port_open = _probe_tcp_port(port, timeout=0.15)
        mappings.append(
            {
                "udid": str(data.get("udid") or path.stem),
                "port": port,
                "mjpeg_port": int(mjpeg_port) if mjpeg_port is not None else None,
                "url": f"http://127.0.0.1:{port}",
                "forward_alive": fwd_alive,
                "xcuitest_alive": xc_alive,
                "active": bool(fwd_alive or xc_alive or port_open),
            }
        )
    return mappings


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


def _probe_tcp_port(port: int, timeout: float = 0.4) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", int(port)), timeout=timeout):
            return True
    except OSError:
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


def wda_status(device: DeviceInfo, port: int = 8100, mjpeg_port: int | None = None) -> dict[str, Any]:
    state = _load_state(device.udid)
    eff_port = int(state.get("port") or port)
    state_mjpeg = state.get("mjpeg_port")
    eff_mjpeg_port = (
        int(mjpeg_port)
        if mjpeg_port is not None
        else (int(state_mjpeg) if state_mjpeg else resolve_mjpeg_port(port=eff_port))
    )
    reachable = _probe_wda_http(eff_port)
    mjpeg_pid = state.get("mjpeg_forward_pid")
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
        "mjpeg_port": eff_mjpeg_port,
        "mjpeg_forward_pid": mjpeg_pid,
        "mjpeg_forward_alive": _pid_alive(mjpeg_pid),
        "mjpeg_url": f"http://127.0.0.1:{eff_mjpeg_port}/",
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
    for key in ("mjpeg_forward_pid", "forward_pid", "xcuitest_pid"):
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
    port: int | str = 8100,
    timeout: float = 25.0,
    skip_stop: bool = False,
    mjpeg_port: int | None = None,
) -> dict[str, Any]:
    """Clean stale WDA processes, launch installed WDA via pymobiledevice3, and forward ports 8100 & 9100."""
    if device.kind != "physical":
        raise DeviceError("`iap wda` manages WebDriverAgent on physical iPhones; Simulators use `axe serve` via `iap daemon`.")

    pmd3 = pymobiledevice3_cmd()
    if not pmd3:
        raise DeviceError(
            "`pymobiledevice3` is required for `iap wda start`. "
            "Install with `pip install 'ios-autopilot[device]'` or `uv tool install pymobiledevice3`."
        )

    eff_port, eff_mjpeg_port = _allocate_wda_ports(
        device.udid,
        requested_port=port,
        requested_mjpeg=mjpeg_port,
    )

    if not skip_stop and _probe_wda_http(eff_port):
        state = _load_state(device.udid)
        mjpeg_pid = state.get("mjpeg_forward_pid")
        mjpeg_ok = (
            int(state.get("mjpeg_port") or 0) == eff_mjpeg_port and _pid_alive(mjpeg_pid)
        ) or _probe_tcp_port(eff_mjpeg_port)
        spawned_mjpeg_proc: Any = None
        if not mjpeg_ok:
            log_dir = _state_dir_for_udid(device.udid)
            log_dir.mkdir(parents=True, exist_ok=True)
            safe = re.sub(r"[^A-Za-z0-9._-]", "_", device.udid)
            mjpeg_fwd_log_path = log_dir / f"{safe}-mjpeg-forward.log"
            mjpeg_fwd_cmd = [*pmd3, "usbmux", "forward", "--udid", device.udid, str(eff_mjpeg_port), "9100"]
            try:
                with open(mjpeg_fwd_log_path, "wb") as mjpeg_log:
                    spawned_mjpeg_proc = subprocess.Popen(
                        mjpeg_fwd_cmd,
                        stdin=subprocess.DEVNULL,
                        stdout=mjpeg_log,
                        stderr=subprocess.STDOUT,
                        start_new_session=True,
                        close_fds=True,
                    )
                state.setdefault("udid", device.udid)
                state["port"] = eff_port
                state["mjpeg_port"] = eff_mjpeg_port
                state["mjpeg_forward_pid"] = spawned_mjpeg_proc.pid
                state["mjpeg_forward_log"] = str(mjpeg_fwd_log_path)
                _save_state(device.udid, state)
            except Exception:
                spawned_mjpeg_proc = None

        st = wda_status(device, port=eff_port, mjpeg_port=eff_mjpeg_port)
        if spawned_mjpeg_proc is not None and not st.get("mjpeg_forward_alive"):
            st["mjpeg_forward_pid"] = spawned_mjpeg_proc.pid
            st["mjpeg_forward_alive"] = spawned_mjpeg_proc.poll() is None
        st["already_running"] = True
        st["daemon_cache_invalidated"] = notify_daemon_invalidate(device.udid)
        return st

    # Clean any stale managed processes or leftover WebDriverAgentRunner-Runner on device
    if not skip_stop:
        wda_stop(device, port=eff_port)

    resolved_bundle = bundle_id or discover_wda_bundle_id(device)
    t0 = time.perf_counter()

    log_dir = _state_dir_for_udid(device.udid)
    log_dir.mkdir(parents=True, exist_ok=True)
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", device.udid)
    xc_log_path = log_dir / f"{safe}-xcuitest.log"
    fwd_log_path = log_dir / f"{safe}-forward.log"
    mjpeg_fwd_log_path = log_dir / f"{safe}-mjpeg-forward.log"

    xc_cmd = [*pmd3, "developer", "dvt", "xcuitest", *pmd3_tunnel_args(device.udid), resolved_bundle]
    fwd_cmd = [*pmd3, "usbmux", "forward", "--udid", device.udid, str(eff_port), "8100"]
    mjpeg_fwd_cmd = [*pmd3, "usbmux", "forward", "--udid", device.udid, str(eff_mjpeg_port), "9100"]

    mjpeg_fwd_proc: Any = None
    with open(xc_log_path, "wb") as xc_log, open(fwd_log_path, "wb") as fwd_log, open(
        mjpeg_fwd_log_path, "wb"
    ) as mjpeg_log:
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
        try:
            mjpeg_fwd_proc = subprocess.Popen(
                mjpeg_fwd_cmd,
                stdin=subprocess.DEVNULL,
                stdout=mjpeg_log,
                stderr=subprocess.STDOUT,
                start_new_session=True,
                close_fds=True,
            )
        except Exception as exc:
            try:
                mjpeg_log.write(f"mjpeg forward failed to start: {exc}\n".encode("utf-8"))
            except OSError:
                pass
            mjpeg_fwd_proc = None

    mjpeg_pid = mjpeg_fwd_proc.pid if mjpeg_fwd_proc is not None else None
    _save_state(
        device.udid,
        {
            "udid": device.udid,
            "bundle_id": resolved_bundle,
            "port": eff_port,
            "mjpeg_port": eff_mjpeg_port,
            "xcuitest_pid": xc_proc.pid,
            "forward_pid": fwd_proc.pid,
            "mjpeg_forward_pid": mjpeg_pid,
            "xcuitest_log": str(xc_log_path),
            "forward_log": str(fwd_log_path),
            "mjpeg_forward_log": str(mjpeg_fwd_log_path),
            "started_at": time.time(),
        },
    )

    deadline = time.perf_counter() + max(3.0, timeout)
    while time.perf_counter() < deadline:
        if _probe_wda_http(eff_port, timeout=1.0):
            daemon_cache_invalidated = notify_daemon_invalidate(device.udid)
            mjpeg_alive = bool(mjpeg_fwd_proc is not None and mjpeg_fwd_proc.poll() is None)
            return {
                "ok": True,
                "udid": device.udid,
                "port": eff_port,
                "bundle_id": resolved_bundle,
                "xcuitest_pid": xc_proc.pid,
                "forward_pid": fwd_proc.pid,
                "mjpeg_port": eff_mjpeg_port,
                "mjpeg_forward_pid": mjpeg_pid,
                "mjpeg_forward_alive": mjpeg_alive,
                "mjpeg_url": f"http://127.0.0.1:{eff_mjpeg_port}/",
                "already_running": False,
                "daemon_cache_invalidated": daemon_cache_invalidated,
                "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
            }
        if xc_proc.poll() is not None:
            tail = xc_log_path.read_text(encoding="utf-8", errors="replace")[-800:].strip()
            wda_stop(device, port=eff_port)
            raise DeviceError(
                f"WDA runner '{resolved_bundle}' exited prematurely (code {xc_proc.returncode}).\n{tail}"
            )
        if fwd_proc.poll() is not None:
            tail = fwd_log_path.read_text(encoding="utf-8", errors="replace")[-800:].strip()
            wda_stop(device, port=eff_port)
            raise DeviceError(
                f"WDA port forwarder (`usbmux forward {eff_port} 8100`) exited prematurely (code {fwd_proc.returncode}).\n{tail}"
            )
        time.sleep(0.4)

    tail = xc_log_path.read_text(encoding="utf-8", errors="replace")[-600:].strip()
    wda_stop(device, port=eff_port)
    raise DeviceError(
        f"Timed out after {timeout:.0f}s waiting for WDA at http://127.0.0.1:{eff_port}/status. "
        f"Verify '{resolved_bundle}' is installed and trusted on the iPhone.\n{tail}"
    )


def wda_restart(
    device: DeviceInfo,
    bundle_id: str | None = None,
    port: int | str = 8100,
    timeout: float = 25.0,
    mjpeg_port: int | None = None,
) -> dict[str, Any]:
    stop_port = int(port) if isinstance(port, int) or (isinstance(port, str) and port.isdigit()) else 8100
    stop_res = wda_stop(device, port=stop_port)
    start_kwargs: dict[str, Any] = {
        "bundle_id": bundle_id,
        "port": port,
        "timeout": timeout,
        "skip_stop": True,
    }
    if mjpeg_port is not None:
        start_kwargs["mjpeg_port"] = mjpeg_port
    res = wda_start(device, **start_kwargs)
    invalidated = notify_daemon_invalidate(device.udid)
    res["restarted"] = True
    for key in ("killed_local_pids", "device_pkill_ok", "device_pkill_error", "devicectl_terminated_pids"):
        if key in stop_res:
            res[key] = stop_res[key]
    res["daemon_cache_invalidated"] = bool(
        invalidated or res.get("daemon_cache_invalidated") or stop_res.get("daemon_cache_invalidated")
    )
    return res
