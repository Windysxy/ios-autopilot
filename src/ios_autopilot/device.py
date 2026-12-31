"""iOS Simulator and physical device discovery and control helpers."""

from __future__ import annotations

import contextlib
import contextvars
import http.client
import json
import os
import plistlib
import re
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.parse
from collections.abc import Iterator
from datetime import date, datetime
from pathlib import Path
from typing import Any

from .models import DeviceInfo

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_PHYS_UDID_RE = re.compile(r"^(?:[0-9A-Fa-f]{8}-[0-9A-Fa-f]{16}|[0-9A-Fa-f]{40})$")
_SIM_UUID_RE = re.compile(r"^[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}$")

_DEVICE_CACHE_LOCK = threading.Lock()
_DEVICE_CACHE: dict[tuple[str, str], tuple[float, DeviceInfo]] = {}
_SCOPED_DEVICE: contextvars.ContextVar[DeviceInfo | None] = contextvars.ContextVar("iap_scoped_device", default=None)


def _device_cache_ttl() -> float:
    raw = os.environ.get("IAP_DEVICE_CACHE_TTL_SEC", "").strip()
    if not raw:
        return 30.0
    try:
        return max(0.0, float(raw))
    except ValueError:
        return 30.0


def invalidate_device_cache() -> None:
    """Clear the in-process `resolve_device()` TTL cache."""
    with _DEVICE_CACHE_LOCK:
        _DEVICE_CACHE.clear()


@contextlib.contextmanager
def scoped_resolved_device(device: DeviceInfo | None) -> Iterator[None]:
    """Pin a pre-resolved DeviceInfo for the duration of a batch or multi-step operation."""
    token = _SCOPED_DEVICE.set(device)
    try:
        yield
    finally:
        _SCOPED_DEVICE.reset(token)


class DeviceError(RuntimeError):
    """Raised when an iOS device cannot be located or operated on."""


def find_executable(name: str) -> str | None:
    """Locate a CLI executable on PATH or common Homebrew locations."""
    found = shutil.which(name)
    if found:
        return found
    for prefix in ("/opt/homebrew/bin", "/usr/local/bin", os.path.expanduser("~/.local/bin")):
        candidate = os.path.join(prefix, name)
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


def pymobiledevice3_cmd() -> list[str] | None:
    """Return a command prefix to invoke pymobiledevice3, or None if unavailable."""
    direct = find_executable("pymobiledevice3")
    if direct:
        return [direct]
    uvx = find_executable("uvx")
    if uvx:
        return [uvx, "pymobiledevice3"]
    return None


def is_tunneld_running(port: int = 49151) -> bool:
    """Return True if `pymobiledevice3 remote tunneld` is responding on localhost."""
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=0.6)
    try:
        conn.request("GET", "/")
        resp = conn.getresponse()
        resp.read()
        return True
    except Exception:
        return False
    finally:
        conn.close()


def pmd3_tunnel_args(udid: str) -> list[str]:
    """Return the best iOS 17+ tunnel flags for `pymobiledevice3 developer ...`.

    Uses `--tunnel <udid>` when `tunneld` is active, otherwise falls back to
    rootless `--userspace --udid <udid>`. Override with `IAP_PMD3_TUNNEL`
    (`tunneld` | `userspace` | `native`).
    """
    override = os.environ.get("IAP_PMD3_TUNNEL", "").strip().lower()
    if override == "tunneld":
        return ["--tunnel", udid]
    if override == "userspace":
        return ["--userspace", "--udid", udid]
    if override == "native":
        return ["--native", "--udid", udid]
    if is_tunneld_running():
        return ["--tunnel", udid]
    return ["--userspace", "--udid", udid]


def run_cmd(
    cmd: list[str],
    timeout: float = 30.0,
    check: bool = False,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run a subprocess safely and capture UTF-8 text output."""
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            env=env,
        )
    except FileNotFoundError as exc:
        raise DeviceError(f"Command not found: {cmd[0]}") from exc
    except subprocess.TimeoutExpired as exc:
        raise DeviceError(f"Command timed out after {timeout:.1f}s: {' '.join(cmd)}") from exc

    if check and proc.returncode != 0:
        msg = (proc.stderr or proc.stdout or "").strip()
        raise DeviceError(f"Command failed ({proc.returncode}): {' '.join(cmd)}\n{msg}")
    return proc


def _runtime_to_version(runtime_id: str) -> str:
    # e.g. com.apple.CoreSimulator.SimRuntime.iOS-27-2 -> iOS 27.2
    tail = runtime_id.rsplit(".", 1)[-1]
    if tail.startswith("iOS-"):
        return "iOS " + tail[4:].replace("-", ".")
    return tail.replace("-", " ")


def list_simulators(include_shutdown: bool = True) -> list[DeviceInfo]:
    """List available iOS Simulators via `xcrun simctl`."""
    xcrun = find_executable("xcrun")
    if not xcrun:
        return []
    proc = run_cmd([xcrun, "simctl", "list", "devices", "available", "-j"], timeout=15.0)
    if proc.returncode != 0 or not proc.stdout.strip():
        return []
    try:
        payload = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return []

    devices: list[DeviceInfo] = []
    for runtime_id, entries in (payload.get("devices") or {}).items():
        if "iOS" not in runtime_id:
            continue
        os_ver = _runtime_to_version(runtime_id)
        for item in entries or []:
            if not item.get("isAvailable", True):
                continue
            state_raw = str(item.get("state", "")).lower()
            if not include_shutdown and state_raw != "booted":
                continue
            devices.append(
                DeviceInfo(
                    udid=str(item.get("udid", "")),
                    name=str(item.get("name", "iOS Simulator")),
                    kind="simulator",
                    state=state_raw or "unknown",
                    os_version=os_ver,
                    model=str(item.get("deviceTypeIdentifier", "")).rsplit(".", 1)[-1],
                    connection="local",
                )
            )
    # Booted simulators first, then alphabetical by name
    devices.sort(key=lambda d: (0 if d.state == "booted" else 1, d.name))
    return devices


def _list_physical_via_devicectl() -> list[DeviceInfo]:
    xcrun = find_executable("xcrun")
    if not xcrun:
        return []
    with tempfile.NamedTemporaryFile(prefix="iap-devicectl-", suffix=".json", delete=False) as tf:
        tmp_path = tf.name
    try:
        proc = run_cmd([xcrun, "devicectl", "list", "devices", "--json-output", tmp_path], timeout=15.0)
        if proc.returncode != 0 or not os.path.exists(tmp_path):
            return []
        raw = Path(tmp_path).read_text(encoding="utf-8", errors="replace").strip()
        if not raw:
            return []
        data = json.loads(raw)
    except (OSError, json.JSONDecodeError):
        return []
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass

    out: list[DeviceInfo] = []
    for dev in (data.get("result") or {}).get("devices") or []:
        hw = dev.get("hardwareProperties") or {}
        if hw.get("platform") and hw.get("platform") != "iOS":
            continue
        # Xcode 26+/27+ devicectl also includes booted simulators with reality="simulated"
        if str(hw.get("reality") or "").lower() == "simulated":
            continue
        udid = str(hw.get("udid") or dev.get("identifier") or "")
        if not udid:
            continue
        dp = dev.get("deviceProperties") or {}
        cp = dev.get("connectionProperties") or {}
        transport = str(cp.get("transportType") or "").lower()
        if transport == "samemachine":
            continue
        tunnel = str(cp.get("tunnelState") or "").lower()
        pairing = str(cp.get("pairingState") or "").lower()
        # Only report currently reachable/connected physical devices unless paired over USB
        if tunnel in ("unavailable", "disconnected") and not transport:
            continue
        os_ver = str(dp.get("osVersionNumber") or "")
        if os_ver:
            os_ver = f"iOS {os_ver}"
        state = "connected" if tunnel in ("connected", "available") or pairing == "paired" else (tunnel or pairing or "connected")
        out.append(
            DeviceInfo(
                udid=udid,
                name=str(dp.get("name") or hw.get("marketingName") or "iPhone"),
                kind="physical",
                state=state,
                os_version=os_ver,
                model=str(hw.get("marketingName") or hw.get("productType") or ""),
                connection=transport or "usb",
            )
        )
    return out


def _list_physical_via_usbmux() -> list[DeviceInfo]:
    cmd = pymobiledevice3_cmd()
    if not cmd:
        return []
    proc = run_cmd([*cmd, "usbmux", "list", "--no-color"], timeout=15.0)
    if proc.returncode != 0 or not proc.stdout.strip():
        return []
    try:
        items = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return []
    out: list[DeviceInfo] = []
    for item in items if isinstance(items, list) else []:
        udid = str(item.get("UniqueDeviceID") or item.get("Identifier") or "")
        if not udid:
            continue
        ver = str(item.get("ProductVersion") or "")
        out.append(
            DeviceInfo(
                udid=udid,
                name=str(item.get("DeviceName") or "iPhone"),
                kind="physical",
                state="connected",
                os_version=f"iOS {ver}" if ver else "",
                model=str(item.get("ProductType") or ""),
                connection=str(item.get("ConnectionType") or "usb").lower(),
            )
        )
    return out


def list_physical_devices() -> list[DeviceInfo]:
    """List connected physical iOS devices via devicectl with usbmux fallback."""
    devices = _list_physical_via_devicectl()
    if devices:
        return devices
    return _list_physical_via_usbmux()


def list_devices(include_shutdown: bool = False) -> list[DeviceInfo]:
    """List active iOS targets (booted simulators + connected physical devices)."""
    sims = list_simulators(include_shutdown=include_shutdown)
    phys = list_physical_devices()
    return [*sims, *phys]


def resolve_device(udid: str | None = None, use_cache: bool = True) -> DeviceInfo:
    """Resolve the target iOS device or simulator with TTL caching and UDID-format fast-paths.

    Fast-paths avoid running `xcrun simctl list devices -j` (~1s) when an explicit
    physical iPhone UDID is provided, and cache resolved targets for 30s inside
    `iap daemon` / `iap batch` (`IAP_DEVICE_CACHE_TTL_SEC`).
    """
    target = (udid or os.environ.get("IAP_UDID") or os.environ.get("IOS_UDID") or "").strip()

    # Reuse batch-scoped DeviceInfo if already resolved for this batch
    scoped = _SCOPED_DEVICE.get()
    if use_cache and scoped is not None and (not target or target in (scoped.udid, scoped.name)):
        return scoped

    prefer_sim = os.environ.get("IAP_PREFER_SIMULATOR", "1")
    cache_key = (target or "__auto__", prefer_sim)
    ttl = _device_cache_ttl()

    if use_cache and ttl > 0:
        now = time.monotonic()
        with _DEVICE_CACHE_LOCK:
            hit = _DEVICE_CACHE.get(cache_key)
            if hit is not None and (now - hit[0]) < ttl:
                return hit[1]

    resolved: DeviceInfo | None = None

    if target:
        if _PHYS_UDID_RE.match(target):
            # Physical iPhone/iPad UDID fast-path: skip slow `xcrun simctl` (~1s) entirely
            phys = list_physical_devices()
            for dev in phys:
                if dev.udid == target or dev.name == target:
                    resolved = dev
                    break
            if resolved is None:
                resolved = DeviceInfo(udid=target, name=target, kind="physical", state="unknown")
        elif _SIM_UUID_RE.match(target):
            # Simulator UUID fast-path: query simulators first, only query physical on miss
            sims = list_simulators(include_shutdown=True)
            for dev in sims:
                if dev.udid == target or dev.name == target:
                    resolved = dev
                    break
            if resolved is None:
                for dev in list_physical_devices():
                    if dev.udid == target or dev.name == target:
                        resolved = dev
                        break
            if resolved is None:
                resolved = DeviceInfo(udid=target, name=target, kind="simulator", state="unknown")
        else:
            all_known = [*list_simulators(include_shutdown=True), *list_physical_devices()]
            for dev in all_known:
                if dev.udid == target or dev.name == target:
                    resolved = dev
                    break
            if resolved is None:
                kind = "simulator" if _SIM_UUID_RE.match(target) else "physical"
                resolved = DeviceInfo(udid=target, name=target, kind=kind, state="unknown")
    else:
        all_sims = list_simulators(include_shutdown=True)
        phys = list_physical_devices()
        booted_sims = [d for d in all_sims if d.state == "booted"]
        active = [*booted_sims, *phys]

        if len(active) == 1:
            resolved = active[0]
        elif len(active) > 1:
            if len(booted_sims) == 1 and prefer_sim == "1":
                resolved = booted_sims[0]
            else:
                listing = "\n".join(
                    f"  - {d.udid}  ({d.kind}, {d.state})  {d.name} {d.os_version}".rstrip() for d in active
                )
                raise DeviceError(
                    "Multiple iOS devices/simulators are active. Pass `-u <UDID>` or set `IAP_UDID`:\n" + listing
                )
        else:
            hint = "Boot a simulator with `iap sim boot` or connect an unlocked iPhone via USB."
            if all_sims:
                hint = (
                    f"No simulator is booted and no physical iPhone is connected. "
                    f"Try `iap sim boot {all_sims[0].udid}` ({all_sims[0].name})."
                )
            raise DeviceError(hint)

    if use_cache and ttl > 0:
        with _DEVICE_CACHE_LOCK:
            _DEVICE_CACHE[cache_key] = (time.monotonic(), resolved)
    return resolved


# ---------------------------------------------------------------------------
# Simulator helpers (xcrun simctl)
# ---------------------------------------------------------------------------

def sim_boot(udid: str | None = None) -> DeviceInfo:
    """Boot a simulator by UDID/name (or the first available iPhone simulator)."""
    sims = list_simulators(include_shutdown=True)
    if not sims:
        raise DeviceError("No available iOS Simulators found. Install an iOS Simulator runtime in Xcode.")

    target: DeviceInfo | None = None
    if udid:
        for s in sims:
            if s.udid == udid or s.name.lower() == udid.lower():
                target = s
                break
        if target is None:
            raise DeviceError(f"Simulator not found: {udid}")
    else:
        # Prefer already-booted, else first iPhone simulator
        booted = [s for s in sims if s.state == "booted"]
        if booted:
            return booted[0]
        iphones = [s for s in sims if "iphone" in s.name.lower()]
        target = iphones[0] if iphones else sims[0]

    if target.state != "booted":
        run_cmd(["xcrun", "simctl", "boot", target.udid], timeout=60.0, check=True)
        run_cmd(["xcrun", "simctl", "bootstatus", target.udid, "-b"], timeout=120.0, check=False)
        target.state = "booted"
        invalidate_device_cache()
    return target


def sim_shutdown(udid: str) -> dict[str, Any]:
    """Shut down a running simulator."""
    run_cmd(["xcrun", "simctl", "shutdown", udid], timeout=30.0, check=False)
    invalidate_device_cache()
    return {"ok": True, "udid": udid, "state": "shutdown"}


def sim_install(udid: str, app_path: str) -> dict[str, Any]:
    path = os.path.expanduser(app_path)
    if not os.path.exists(path):
        raise DeviceError(f"App bundle not found: {path}")
    run_cmd(["xcrun", "simctl", "install", udid, path], timeout=120.0, check=True)
    return {"ok": True, "udid": udid, "installed": path}


def sim_launch(
    udid: str,
    bundle_id: str,
    args: list[str] | None = None,
    env: dict[str, str] | None = None,
) -> dict[str, Any]:
    norm_args = [str(a) for a in args] if args else []
    cmd = ["xcrun", "simctl", "launch", udid, bundle_id, *norm_args]
    launch_env: dict[str, str] | None = None
    if env:
        launch_env = os.environ.copy()
        for k, v in env.items():
            prefixed = k if k.startswith("SIMCTL_CHILD_") else f"SIMCTL_CHILD_{k}"
            launch_env[prefixed] = str(v)
    proc = run_cmd(cmd, timeout=30.0, check=True, env=launch_env)
    res: dict[str, Any] = {"ok": True, "udid": udid, "bundle_id": bundle_id, "output": proc.stdout.strip()}
    if env:
        res["env_keys"] = sorted(env.keys())
    if norm_args:
        res["args"] = norm_args
    return res


def sim_terminate(udid: str, bundle_id: str) -> dict[str, Any]:
    run_cmd(["xcrun", "simctl", "terminate", udid, bundle_id], timeout=15.0, check=False)
    return {"ok": True, "udid": udid, "bundle_id": bundle_id, "terminated": True}


def sim_open_url(udid: str, url: str) -> dict[str, Any]:
    run_cmd(["xcrun", "simctl", "openurl", udid, url], timeout=20.0, check=True)
    return {"ok": True, "udid": udid, "url": url}


def sim_privacy(udid: str, action: str, service: str, bundle_id: str) -> dict[str, Any]:
    if action not in ("grant", "revoke", "reset"):
        raise DeviceError(f"Invalid privacy action '{action}'. Use grant, revoke, or reset.")
    run_cmd(["xcrun", "simctl", "privacy", udid, action, service, bundle_id], timeout=20.0, check=True)
    return {"ok": True, "udid": udid, "action": action, "service": service, "bundle_id": bundle_id}


def sim_get_app_container(udid: str, bundle_id: str, container: str = "data") -> str:
    proc = run_cmd(["xcrun", "simctl", "get_app_container", udid, bundle_id, container], timeout=15.0, check=True)
    return proc.stdout.strip()


def sim_screenshot(udid: str, out_path: str) -> str:
    Path(out_path).parent.mkdir(parents=True, exist_ok=True)
    run_cmd(["xcrun", "simctl", "io", udid, "screenshot", out_path], timeout=20.0, check=True)
    return out_path


# ---------------------------------------------------------------------------
# Physical device helpers (devicectl / pymobiledevice3)
# ---------------------------------------------------------------------------

def classify_install_error(stderr: str) -> str:
    """Summarize common iOS installation errors into a clear, actionable reason."""
    low = (stderr or "").lower()
    if "mismatchedapplicationidentifierentitlement" in low or "application-identifier" in low:
        return (
            "Signing team / bundle identifier mismatch (MismatchedApplicationIdentifierEntitlement): "
            "an existing install on the device was signed by a different Apple Team; uninstall the existing app first."
        )
    if "device is locked" in low or "passcode" in low or "locked" in low:
        return "Device is locked: unlock the iPhone screen and retry installation."
    if "untrusted" in low or "developer app certificate" in low or "not been explicitly trusted" in low:
        return (
            "Untrusted developer certificate: on iPhone open Settings -> General -> VPN & Device Management "
            "and trust your Apple ID certificate."
        )
    if "provisioning profile" in low or "code signature" in low or "codesign" in low:
        return "Code signing / provisioning profile error: verify Xcode signing team and provisioning profile."
    if "minimumosversion" in low or "incompatible" in low:
        return "App is incompatible with this device's iOS version or architecture."
    return ""


def physical_install(udid: str, app_path: str) -> dict[str, Any]:
    path = os.path.expanduser(app_path)
    if not os.path.exists(path):
        raise DeviceError(f"App/IPA not found: {path}")
    xcrun = find_executable("xcrun")
    devicectl_err = ""
    if xcrun:
        proc = run_cmd([xcrun, "devicectl", "device", "install", "app", "--device", udid, path], timeout=180.0)
        if proc.returncode == 0:
            return {"ok": True, "udid": udid, "installed": path, "via": "devicectl"}
        devicectl_err = (proc.stderr or proc.stdout or "").strip()

    pmd3 = pymobiledevice3_cmd()
    pmd3_err = ""
    if pmd3:
        proc2 = run_cmd([*pmd3, "apps", "install", "--udid", udid, path], timeout=180.0)
        if proc2.returncode == 0:
            return {"ok": True, "udid": udid, "installed": path, "via": "pymobiledevice3"}
        pmd3_err = (proc2.stderr or proc2.stdout or "").strip()

    combined_raw = "\n".join(part for part in (devicectl_err, pmd3_err) if part)
    diagnosis = classify_install_error(combined_raw)
    lines = [f"Failed to install '{path}' on physical device {udid}."]
    if diagnosis:
        lines.append(f"Likely cause: {diagnosis}")
    if devicectl_err:
        lines.append(f"[devicectl]: {devicectl_err}")
    if pmd3_err:
        lines.append(f"[pymobiledevice3]: {pmd3_err}")
    raise DeviceError("\n".join(lines))


def physical_terminate(udid: str, bundle_id: str) -> dict[str, Any]:
    """Terminate a running app on a physical device via devicectl or pymobiledevice3."""
    xcrun = find_executable("xcrun")
    if xcrun:
        with tempfile.NamedTemporaryFile(prefix="iap-procs-", suffix=".json", delete=False) as tf:
            tmp_path = tf.name
        try:
            proc = run_cmd(
                [xcrun, "devicectl", "device", "info", "processes", "--device", udid, "--json-output", tmp_path],
                timeout=20.0,
            )
            if proc.returncode == 0 and os.path.exists(tmp_path):
                data = json.loads(Path(tmp_path).read_text(encoding="utf-8", errors="replace"))
                procs = (data.get("result") or {}).get("runningProcesses") or []
                tail = bundle_id.rsplit(".", 1)[-1].lower()
                pids: list[int] = []
                for p in procs:
                    exe = str(p.get("executable") or "")
                    pid = p.get("processIdentifier")
                    if pid is None:
                        continue
                    if bundle_id.lower() in exe.lower() or f"/{tail}.app/" in exe.lower():
                        pids.append(int(pid))
                for pid in pids:
                    run_cmd(
                        [xcrun, "devicectl", "device", "process", "terminate", "--device", udid, "--pid", str(pid)],
                        timeout=15.0,
                    )
                if pids:
                    return {"ok": True, "udid": udid, "bundle_id": bundle_id, "terminated_pids": pids, "via": "devicectl"}
        except (OSError, json.JSONDecodeError):
            pass
        finally:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass

    pmd3 = pymobiledevice3_cmd()
    if pmd3:
        short_name = bundle_id.rsplit(".", 1)[-1]
        proc2 = run_cmd(
            [*pmd3, "developer", "dvt", "pkill", *pmd3_tunnel_args(udid), short_name],
            timeout=20.0,
        )
        if proc2.returncode == 0:
            return {"ok": True, "udid": udid, "bundle_id": bundle_id, "via": "pymobiledevice3"}

    return {
        "ok": True,
        "udid": udid,
        "bundle_id": bundle_id,
        "terminated_pids": [],
        "note": "Process not found running (already stopped).",
    }


def physical_launch(
    udid: str,
    bundle_id: str,
    env: dict[str, str] | None = None,
    args: list[str] | None = None,
) -> dict[str, Any]:
    xcrun = find_executable("xcrun")
    norm_args = [str(a) for a in args] if args else []
    if env or norm_args:
        if not xcrun:
            raise DeviceError(
                "`xcrun devicectl` is required to launch an app with `--env` or launch arguments on a physical iOS device."
            )
        cmd = [xcrun, "devicectl", "device", "process", "launch", "--device", udid]
        if env:
            env_payload = json.dumps({str(k): str(v) for k, v in env.items()}, ensure_ascii=False)
            cmd.extend(["--environment-variables", env_payload])
        cmd.append(bundle_id)
        if norm_args:
            cmd.extend(["--", *norm_args])
        proc = run_cmd(cmd, timeout=30.0)
        if proc.returncode == 0:
            res: dict[str, Any] = {
                "ok": True,
                "udid": udid,
                "bundle_id": bundle_id,
                "via": "devicectl",
            }
            if env:
                res["env_keys"] = sorted(env.keys())
            if norm_args:
                res["args"] = norm_args
            return res
        err = (proc.stderr or proc.stdout or "").strip()
        raise DeviceError(
            f"Could not launch '{bundle_id}' with custom env/args on physical device {udid} via devicectl: {err}"
        )

    if xcrun:
        proc = run_cmd([xcrun, "devicectl", "device", "process", "launch", "--device", udid, bundle_id], timeout=30.0)
        if proc.returncode == 0:
            return {"ok": True, "udid": udid, "bundle_id": bundle_id, "via": "devicectl"}
    pmd3 = pymobiledevice3_cmd()
    if pmd3:
        proc = run_cmd(
            [*pmd3, "developer", "dvt", "launch", *pmd3_tunnel_args(udid), bundle_id],
            timeout=30.0,
        )
        if proc.returncode == 0:
            return {"ok": True, "udid": udid, "bundle_id": bundle_id, "via": "pymobiledevice3"}
    raise DeviceError(
        f"Could not launch '{bundle_id}' on physical device {udid}. "
        "Make sure the device is unlocked and Developer Mode is enabled."
    )


def _classify_crash_filename(name: str) -> str:
    low = name.lower()
    if "jetsam" in low or "oom" in low or "exc_resource" in low:
        return "jetsam_oom"
    if low.endswith((".ips", ".crash", ".ips.synced")):
        return "app_crash"
    return "other"


def crash_list(udid: str, limit: int = 20, process: str | None = None) -> list[dict[str, Any]]:
    """List crash reports on a physical device via `pymobiledevice3 crash ls`."""
    pmd3 = pymobiledevice3_cmd()
    if not pmd3:
        raise DeviceError("`pymobiledevice3` is required to inspect device crash reports.")
    proc = run_cmd([*pmd3, "crash", "ls", "--udid", udid, "-d", "2"], timeout=25.0, check=True)
    entries: list[dict[str, Any]] = []
    for raw in proc.stdout.splitlines():
        name = raw.strip()
        if not name or name.endswith("/"):
            continue
        base = os.path.basename(name)
        if not any(base.lower().endswith(ext) for ext in (".ips", ".crash", ".ips.synced")):
            continue
        if process and process.lower() not in base.lower():
            continue
        entries.append(
            {
                "path": name,
                "name": base,
                "kind": _classify_crash_filename(base),
            }
        )
    # Filenames embed YYYY-MM-DD-HHMMSS timestamps; reverse sort surfaces newest first
    entries.sort(key=lambda e: e["name"], reverse=True)
    return entries[:limit] if limit > 0 else entries


def crash_latest(udid: str, process: str | None = None, max_lines: int = 45) -> dict[str, Any]:
    """Pull and summarize the latest crash / Jetsam report from a physical device."""
    entries = crash_list(udid, limit=1, process=process)
    if not entries:
        return {"ok": True, "udid": udid, "found": False, "message": "No matching crash reports found."}

    latest = entries[0]
    pmd3 = pymobiledevice3_cmd()
    assert pmd3 is not None
    with tempfile.TemporaryDirectory(prefix="iap-crash-") as tmpdir:
        proc = run_cmd(
            [*pmd3, "crash", "pull", "--udid", udid, tmpdir, latest["path"]],
            timeout=30.0,
        )
        pulled_files = sorted(Path(tmpdir).rglob("*"))
        content = ""
        for p in pulled_files:
            if p.is_file():
                content = p.read_text(encoding="utf-8", errors="replace")
                break
        if not content and proc.returncode != 0:
            raise DeviceError(f"Failed to pull crash report '{latest['path']}': {(proc.stderr or proc.stdout).strip()}")

    summary = _summarize_crash_content(latest["name"], latest["kind"], content, max_lines=max_lines)
    return {
        "ok": True,
        "udid": udid,
        "found": True,
        "file": latest,
        **summary,
    }


def _summarize_crash_content(name: str, kind: str, content: str, max_lines: int = 45) -> dict[str, Any]:
    """Extract concise summary (crash vs Jetsam OOM, process, exception, top lines)."""
    lines = content.splitlines()
    detected_kind = kind
    proc_name = ""
    exception = ""

    # Modern `.ips` files start with a 1-line JSON header followed by a JSON body
    if lines and lines[0].lstrip().startswith("{"):
        try:
            header = json.loads(lines[0])
            proc_name = str(header.get("app_name") or header.get("procName") or header.get("name") or "")
            bug_type = str(header.get("bug_type") or "")
            if bug_type == "298" or "jetsam" in str(header).lower():
                detected_kind = "jetsam_oom"
        except json.JSONDecodeError:
            pass
        if len(lines) > 1:
            try:
                body = json.loads("\n".join(lines[1:]))
                exc = body.get("exception") or {}
                if isinstance(exc, dict) and (exc.get("type") or exc.get("signal")):
                    exception = f"{exc.get('type', '')} ({exc.get('signal', '')})".strip(" ()")
                if not proc_name:
                    proc_name = str(body.get("procName") or "")
                if "largestProcess" in body:
                    detected_kind = "jetsam_oom"
                    exception = f"Jetsam OOM (largestProcess={body.get('largestProcess')})"
            except json.JSONDecodeError:
                pass

    if not exception:
        for ln in lines[:80]:
            if any(k in ln for k in ("Exception Type:", "Termination Reason:", "Largest process:")):
                exception = ln.strip()
                if "jetsam" in ln.lower() or "largest process" in ln.lower():
                    detected_kind = "jetsam_oom"
                break

    excerpt = lines[:max_lines]
    return {
        "kind": detected_kind,
        "is_jetsam_oom": detected_kind == "jetsam_oom",
        "process": proc_name,
        "exception": exception,
        "excerpt": "\n".join(excerpt),
    }


def reveal_developer_mode(udid: str) -> dict[str, Any]:
    """Reveal the Developer Mode toggle on iOS 16+ Settings -> Privacy & Security."""
    pmd3 = pymobiledevice3_cmd()
    if not pmd3:
        raise DeviceError("`pymobiledevice3` is required to reveal Developer Mode. Install with `pip install pymobiledevice3`.")
    proc = run_cmd([*pmd3, "amfi", "reveal-developer-mode", "--udid", udid], timeout=20.0)
    return {
        "ok": proc.returncode == 0,
        "udid": udid,
        "output": (proc.stdout or proc.stderr).strip(),
    }


def mount_ddi(udid: str) -> dict[str, Any]:
    """Auto-mount the Developer Disk Image (DDI) on a physical device."""
    pmd3 = pymobiledevice3_cmd()
    if not pmd3:
        raise DeviceError("`pymobiledevice3` is required to mount the Developer Disk Image.")
    proc = run_cmd([*pmd3, "mounter", "auto-mount", "--udid", udid], timeout=60.0)
    return {
        "ok": proc.returncode == 0,
        "udid": udid,
        "output": (proc.stdout or proc.stderr).strip(),
    }


def list_apps(
    device: DeviceInfo,
    filter_text: str | None = None,
    user_only: bool = False,
) -> list[dict[str, Any]]:
    """List installed apps on a Simulator (`simctl listapps`) or physical device (`devicectl`)."""
    apps: list[dict[str, Any]] = []
    if device.kind == "simulator":
        xcrun = find_executable("xcrun")
        plutil = find_executable("plutil") or "/usr/bin/plutil"
        if not xcrun:
            raise DeviceError("`xcrun` not found; cannot list Simulator apps.")
        proc = run_cmd([xcrun, "simctl", "listapps", device.udid], timeout=20.0, check=True)
        conv = subprocess.run(
            [plutil, "-convert", "json", "-o", "-", "-"],
            input=proc.stdout,
            text=True,
            capture_output=True,
            timeout=10.0,
            check=False,
        )
        if conv.returncode != 0 or not conv.stdout.strip():
            raise DeviceError(f"Failed to parse `simctl listapps` output: {conv.stderr.strip()}")
        raw = json.loads(conv.stdout)
        for bid, meta in (raw if isinstance(raw, dict) else {}).items():
            if not isinstance(meta, dict):
                continue
            app_type = str(meta.get("ApplicationType") or "")
            if user_only and app_type.lower() == "system":
                continue
            apps.append(
                {
                    "bundle_id": str(meta.get("CFBundleIdentifier") or bid),
                    "name": str(meta.get("CFBundleDisplayName") or meta.get("CFBundleName") or ""),
                    "version": str(meta.get("CFBundleShortVersionString") or meta.get("CFBundleVersion") or ""),
                    "type": app_type or "Unknown",
                }
            )
    else:
        xcrun = find_executable("xcrun")
        loaded = False
        if xcrun:
            with tempfile.NamedTemporaryFile(prefix="iap-apps-", suffix=".json", delete=False) as tf:
                tmp_path = tf.name
            try:
                proc = run_cmd(
                    [xcrun, "devicectl", "device", "info", "apps", "--device", device.udid, "--json-output", tmp_path],
                    timeout=30.0,
                )
                if proc.returncode == 0 and os.path.exists(tmp_path):
                    data = json.loads(Path(tmp_path).read_text(encoding="utf-8", errors="replace"))
                    for item in (data.get("result") or {}).get("apps") or []:
                        bid = str(item.get("bundleIdentifier") or "")
                        if not bid:
                            continue
                        is_removable = bool(item.get("removable", True))
                        app_type = "User" if is_removable else "System"
                        if user_only and not is_removable:
                            continue
                        apps.append(
                            {
                                "bundle_id": bid,
                                "name": str(item.get("name") or ""),
                                "version": str(item.get("version") or ""),
                                "type": app_type,
                            }
                        )
                    loaded = True
            except (OSError, json.JSONDecodeError):
                pass
            finally:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass

        if not loaded:
            pmd3 = pymobiledevice3_cmd()
            if not pmd3:
                raise DeviceError("Unable to list physical device apps: neither `devicectl` nor `pymobiledevice3` succeeded.")
            no_color_env = {**os.environ, "NO_COLOR": "1"}
            proc = run_cmd(
                [*pmd3, "apps", "list", "--udid", device.udid],
                timeout=30.0,
                check=True,
                env=no_color_env,
            )
            raw = json.loads(_ANSI_RE.sub("", proc.stdout))
            for bid, meta in (raw if isinstance(raw, dict) else {}).items():
                if not isinstance(meta, dict):
                    continue
                app_type = str(meta.get("ApplicationType") or "")
                if user_only and app_type.lower() == "system":
                    continue
                apps.append(
                    {
                        "bundle_id": bid,
                        "name": str(meta.get("CFBundleDisplayName") or meta.get("CFBundleName") or ""),
                        "version": str(meta.get("CFBundleShortVersionString") or ""),
                        "type": app_type or "Unknown",
                    }
                )

    if filter_text:
        q = filter_text.strip().lower()
        apps = [a for a in apps if q in a["bundle_id"].lower() or q in a["name"].lower()]

    apps.sort(key=lambda a: (0 if a["type"].lower() == "user" else 1, a["bundle_id"].lower()))
    return apps


def _json_safe(val: Any) -> Any:
    if isinstance(val, (str, int, float, bool)) or val is None:
        return val
    if isinstance(val, bytes):
        return val.decode("utf-8", errors="replace")
    if isinstance(val, (datetime, date)):
        return val.isoformat()
    if isinstance(val, list):
        return [_json_safe(v) for v in val]
    if isinstance(val, dict):
        return {str(k): _json_safe(v) for k, v in val.items()}
    return str(val)


def _format_key_lookup(meta: dict[str, Any], entitlements: dict[str, Any], key: str) -> dict[str, Any]:
    source = "info_plist"
    if key in meta:
        val = meta[key]
    elif key in entitlements:
        val = entitlements[key]
        source = "entitlements"
    else:
        return {"found": False, "value": None}

    safe_val = _json_safe(val)
    if isinstance(safe_val, list):
        return {
            "found": True,
            "source": source,
            "type": "list",
            "count": len(safe_val),
            "items": [{"index": i, "value": item} for i, item in enumerate(safe_val)],
            "value": safe_val,
        }
    return {
        "found": True,
        "source": source,
        "type": type(safe_val).__name__,
        "value": safe_val,
    }


def _pmd3_apps_list_raw(udid: str, app_type: str = "User") -> dict[str, Any]:
    pmd3 = pymobiledevice3_cmd()
    if not pmd3:
        raise DeviceError(
            "`pymobiledevice3` is required for `iap app-info` on physical devices. "
            "Install with `pip install 'ios-autopilot[device]'` or `uv tool install pymobiledevice3`."
        )
    no_color_env = {**os.environ, "NO_COLOR": "1"}
    proc = run_cmd(
        [*pmd3, "apps", "list", "--udid", udid, "-t", app_type],
        timeout=25.0,
        check=True,
        env=no_color_env,
    )
    cleaned = _ANSI_RE.sub("", proc.stdout).strip()
    if not cleaned:
        raise DeviceError(f"`pymobiledevice3 apps list` returned empty output for device {udid}.")
    try:
        parsed = json.loads(cleaned)
    except json.JSONDecodeError as exc:
        raise DeviceError(f"Failed to parse `pymobiledevice3 apps list` JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise DeviceError("Unexpected non-dict JSON from `pymobiledevice3 apps list`.")
    return parsed


def _sim_read_app_metadata(udid: str, bundle_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
    app_dir = Path(sim_get_app_container(udid, bundle_id, container="app"))
    plist_path = app_dir / "Info.plist"
    if not plist_path.is_file():
        raise DeviceError(f"Info.plist not found in Simulator app container: {plist_path}")
    meta = plistlib.loads(plist_path.read_bytes())
    if not isinstance(meta, dict):
        meta = {}
    meta.setdefault("CFBundleIdentifier", bundle_id)
    meta.setdefault("Path", str(app_dir))
    meta.setdefault("ApplicationType", "User")

    entitlements: dict[str, Any] = {}
    codesign = find_executable("codesign") or "/usr/bin/codesign"
    if os.path.isfile(codesign):
        proc = run_cmd([codesign, "-d", "--entitlements", "-", "--xml", str(app_dir)], timeout=10.0)
        if proc.returncode == 0 and proc.stdout.strip():
            xml_start = proc.stdout.find("<?xml")
            if xml_start != -1:
                try:
                    ent_obj = plistlib.loads(proc.stdout[xml_start:].encode("utf-8"))
                    if isinstance(ent_obj, dict):
                        entitlements = ent_obj
                except Exception:
                    pass
    return meta, entitlements


def resolve_bundle_executable(device: DeviceInfo, bundle_id: str) -> str:
    """Resolve an app's `CFBundleExecutable` process name from its bundle identifier."""
    bid = (bundle_id or "").strip()
    if not bid:
        raise DeviceError("Bundle ID must not be empty.")

    is_sim = getattr(device, "is_simulator", device.kind == "simulator")
    if is_sim:
        try:
            meta, _ = _sim_read_app_metadata(device.udid, bid)
            exe = str(meta.get("CFBundleExecutable") or "").strip()
            if exe:
                return exe
        except Exception:
            pass

        xcrun = find_executable("xcrun")
        plutil = find_executable("plutil") or "/usr/bin/plutil"
        if xcrun:
            proc = run_cmd([xcrun, "simctl", "listapps", device.udid], timeout=20.0)
            if proc.returncode == 0 and proc.stdout.strip():
                conv = subprocess.run(
                    [plutil, "-convert", "json", "-o", "-", "-"],
                    input=proc.stdout,
                    text=True,
                    capture_output=True,
                    timeout=10.0,
                    check=False,
                )
                if conv.returncode == 0 and conv.stdout.strip():
                    try:
                        raw = json.loads(conv.stdout)
                        entry = raw.get(bid) if isinstance(raw, dict) else None
                        if isinstance(entry, dict):
                            exe = str(entry.get("CFBundleExecutable") or "").strip()
                            if exe:
                                return exe
                    except json.JSONDecodeError:
                        pass
    else:
        for app_type in ("User", "Any"):
            try:
                raw_apps = _pmd3_apps_list_raw(device.udid, app_type=app_type)
                entry = raw_apps.get(bid)
                if isinstance(entry, dict):
                    exe = str(entry.get("CFBundleExecutable") or "").strip()
                    if exe:
                        return exe
            except Exception:
                break

        xcrun = find_executable("xcrun")
        if xcrun:
            with tempfile.NamedTemporaryFile(prefix="iap-apps-exe-", suffix=".json", delete=False) as tf:
                tmp_path = tf.name
            try:
                proc = run_cmd(
                    [xcrun, "devicectl", "device", "info", "apps", "--device", device.udid, "--json-output", tmp_path],
                    timeout=30.0,
                )
                if proc.returncode == 0 and os.path.exists(tmp_path):
                    data = json.loads(Path(tmp_path).read_text(encoding="utf-8", errors="replace"))
                    for item in (data.get("result") or {}).get("apps") or []:
                        if str(item.get("bundleIdentifier") or "") != bid:
                            continue
                        url = str(item.get("url") or "")
                        if url:
                            parsed_path = urllib.parse.unquote(urllib.parse.urlparse(url).path).rstrip("/")
                            base = os.path.basename(parsed_path)
                            if base.lower().endswith(".app"):
                                stem = base[:-4].strip()
                                if stem:
                                    return stem
            except (OSError, json.JSONDecodeError):
                pass
            finally:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass

    raise DeviceError(f"Could not resolve executable process name (CFBundleExecutable) for bundle ID '{bid}'")


def get_app_info(
    device: DeviceInfo,
    bundle_id: str,
    keys: list[str] | None = None,
    app_type: str = "User",
) -> dict[str, Any]:
    """Read installed app metadata, Entitlements, and Info.plist keys (<1s via pymobiledevice3)."""
    t0 = time.perf_counter()
    if device.kind == "simulator":
        meta, entitlements = _sim_read_app_metadata(device.udid, bundle_id)
        via = "simctl+plistlib"
    else:
        raw_apps = _pmd3_apps_list_raw(device.udid, app_type=app_type)
        meta = raw_apps.get(bundle_id)
        if not isinstance(meta, dict) and app_type.lower() == "user":
            raw_any = _pmd3_apps_list_raw(device.udid, app_type="Any")
            meta = raw_any.get(bundle_id)
        if not isinstance(meta, dict):
            raise DeviceError(f"App '{bundle_id}' is not installed on {device.name} ({device.udid}).")
        ent_raw = meta.get("Entitlements")
        entitlements = ent_raw if isinstance(ent_raw, dict) else {}
        via = "pymobiledevice3"

    safe_ent = _json_safe(entitlements)
    app_identifier = safe_ent.get("application-identifier")
    team_id = safe_ent.get("com.apple.developer.team-identifier")
    prefix = meta.get("AppIdentifierPrefix")
    if not prefix and isinstance(app_identifier, str) and "." in app_identifier:
        prefix = app_identifier.split(".", 1)[0] + "."
    elif not prefix and isinstance(team_id, str) and team_id:
        prefix = f"{team_id}."

    signing: dict[str, Any] = {
        "get_task_allow": safe_ent.get("get-task-allow"),
        "app_identifier_prefix": _json_safe(prefix),
        "application_identifier": app_identifier,
        "team_identifier": team_id,
    }

    result: dict[str, Any] = {
        "ok": True,
        "udid": device.udid,
        "device": device.name,
        "kind": device.kind,
        "via": via,
        "bundle_id": str(meta.get("CFBundleIdentifier") or bundle_id),
        "executable": str(meta.get("CFBundleExecutable") or ""),
        "name": str(meta.get("CFBundleDisplayName") or meta.get("CFBundleName") or ""),
        "version": str(meta.get("CFBundleShortVersionString") or ""),
        "build": str(meta.get("CFBundleVersion") or ""),
        "type": str(meta.get("ApplicationType") or "Unknown"),
        "minimum_os_version": str(meta.get("MinimumOSVersion") or ""),
        "path": str(meta.get("Path") or ""),
        "signing": signing,
        "entitlements": safe_ent,
        "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
    }

    if keys:
        result["keys"] = {k: _format_key_lookup(meta, entitlements, k) for k in keys}

    return result
