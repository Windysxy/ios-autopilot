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
from collections.abc import Iterable, Iterator
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from .models import DeviceInfo

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_PHYS_UDID_RE = re.compile(r"^(?:[0-9A-Fa-f]{8}-[0-9A-Fa-f]{16}|[0-9A-Fa-f]{40})$")
_SIM_UUID_RE = re.compile(r"^[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}$")

_CRASH_EXTENSIONS = (".ips", ".crash", ".ips.synced")
_SIM_DEVICE_PATH_RE = re.compile(r"CoreSimulator/Devices/([^/\\\"\'\s]+)", re.IGNORECASE)
_SIM_COALITION_UUID_RE = re.compile(
    r"SimDevice\.([0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12})",
    re.IGNORECASE,
)
_CRASH_FILENAME_TS_RE = re.compile(
    r"^(?P<proc>.+?)-(?P<ts>\d{4}-\d{2}-\d{2}-\d{6})(?:\.[^.]+)?(?:\.ips(?:\.synced)?|\.crash)$",
    re.IGNORECASE,
)
_LEGACY_PROCESS_RE = re.compile(r"^Process:\s*(?P<proc>.+?)\s*\[(?P<pid>\d+)\]", re.MULTILINE)
_REAL_CRASH_SIGNALS = (
    "exc_bad_access",
    "exc_crash",
    "exc_breakpoint",
    "exc_bad_instruction",
    "exc_arithmetic",
    "exc_guard",
    "exc_software",
    "sigabrt",
    "sigsegv",
    "sigbus",
    "sigtrap",
    "sigill",
    "sigfpe",
)
_JETSAM_TOKENS = (
    "jetsam",
    "memorystatus",
    "exc_resource",
    "per-process-limit",
    "vm-pageshortage",
    "highwater",
)

_DEVICE_CACHE_LOCK = threading.Lock()
_DEVICE_CACHE: dict[tuple[str, str], tuple[float, DeviceInfo]] = {}
_SCOPED_DEVICE: contextvars.ContextVar[DeviceInfo | None] = contextvars.ContextVar("iap_scoped_device", default=None)

_SIM_PID_BUNDLE_LOCK = threading.Lock()
_SIM_PID_BUNDLE_CACHE: dict[tuple[str, int], tuple[float, str]] = {}
_SIM_PID_BUNDLE_TTL_SEC = 30.0
_SIM_PID_BUNDLE_MAX_ENTRIES = 256
_SIM_LAUNCHCTL_UIKIT_RE = re.compile(r"^UIKitApplication:([^\[\s]+)")
_SIM_LAUNCHCTL_APP_RE = re.compile(r"^application\.(.+?)\.\d+\.\d+(?:\[.*)?$")
_SIM_REVERSE_DNS_RE = re.compile(r"^[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)+$")


def invalidate_sim_pid_bundle_cache() -> None:
    """Clear the in-process `(udid, pid) -> bundle_id` Simulator cache."""
    with _SIM_PID_BUNDLE_LOCK:
        _SIM_PID_BUNDLE_CACHE.clear()


def _parse_launchctl_bundle_id(label: str) -> str | None:
    cleaned = (label or "").strip()
    if not cleaned:
        return None
    m_uikit = _SIM_LAUNCHCTL_UIKIT_RE.match(cleaned)
    if m_uikit:
        return m_uikit.group(1).strip() or None
    m_app = _SIM_LAUNCHCTL_APP_RE.match(cleaned)
    if m_app:
        return m_app.group(1).strip() or None
    stripped = re.sub(r"\[.*$", "", cleaned).strip()
    if stripped and _SIM_REVERSE_DNS_RE.match(stripped):
        return stripped
    return None


def sim_pid_to_bundle_id(udid: str, pid: int | None) -> str | None:
    """Resolve a Simulator process PID to its bundle ID via `launchctl list` with a 30s TTL cache."""
    target_udid = (udid or "").strip()
    if not target_udid or pid is None or isinstance(pid, bool):
        return None
    try:
        target_pid = int(pid)
    except (TypeError, ValueError):
        return None
    if target_pid <= 0:
        return None

    key = (target_udid, target_pid)
    now = time.monotonic()
    with _SIM_PID_BUNDLE_LOCK:
        hit = _SIM_PID_BUNDLE_CACHE.get(key)
        if hit is not None:
            if (now - hit[0]) < _SIM_PID_BUNDLE_TTL_SEC:
                return hit[1]
            _SIM_PID_BUNDLE_CACHE.pop(key, None)

    xcrun = find_executable("xcrun") or "xcrun"
    try:
        proc = run_cmd([xcrun, "simctl", "spawn", target_udid, "launchctl", "list"], timeout=4.0)
    except Exception:
        return None
    if proc.returncode != 0 or not proc.stdout:
        return None

    resolved: str | None = None
    for raw_line in proc.stdout.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        parts = line.split(None, 2)
        if len(parts) < 3:
            continue
        pid_col, _status_col, label = parts[0], parts[1], parts[2].strip()
        if pid_col == "-" or pid_col.upper() == "PID":
            continue
        try:
            line_pid = int(pid_col)
        except ValueError:
            continue
        if line_pid != target_pid:
            continue
        resolved = _parse_launchctl_bundle_id(label)
        break

    if not resolved:
        return None

    ts = time.monotonic()
    with _SIM_PID_BUNDLE_LOCK:
        if len(_SIM_PID_BUNDLE_CACHE) >= _SIM_PID_BUNDLE_MAX_ENTRIES:
            expired = [k for k, (t, _) in _SIM_PID_BUNDLE_CACHE.items() if (ts - t) >= _SIM_PID_BUNDLE_TTL_SEC]
            for k in expired:
                _SIM_PID_BUNDLE_CACHE.pop(k, None)
            while len(_SIM_PID_BUNDLE_CACHE) >= _SIM_PID_BUNDLE_MAX_ENTRIES:
                oldest_key = min(_SIM_PID_BUNDLE_CACHE.items(), key=lambda item: item[1][0])[0]
                _SIM_PID_BUNDLE_CACHE.pop(oldest_key, None)
        _SIM_PID_BUNDLE_CACHE[key] = (ts, resolved)
    return resolved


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
    invalidate_sim_pid_bundle_cache()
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
    if "jetsam" in low or "oom" in low or "exc_resource" in low or "memorystatus" in low:
        return "jetsam_oom"
    if low.endswith(_CRASH_EXTENSIONS):
        return "app_crash"
    return "other"


def _kind_to_crash_type(kind: str) -> str:
    return "jetsam" if kind == "jetsam_oom" else "crash"


def _parse_crash_filename_meta(name: str) -> tuple[str, str]:
    m = _CRASH_FILENAME_TS_RE.match(name)
    if not m:
        return ("", "")
    return (m.group("proc").strip(), m.group("ts").strip())


def _parse_ips_timestamp_epoch(ts: str, fallback_mtime: float = 0.0) -> float:
    raw = (ts or "").strip()
    if not raw:
        return fallback_mtime
    # Handle YYYY-MM-DD-HHMMSS (from filenames)
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}-\d{6}", raw):
        try:
            dt = datetime.strptime(raw, "%Y-%m-%d-%H%M%S").replace(tzinfo=timezone.utc)
            return dt.timestamp()
        except ValueError:
            pass
    # Normalize trailing Z or macOS " +0800" timezone offsets for fromisoformat
    iso = raw.replace("Z", "+00:00")
    tz_match = re.search(r"\s([+-]\d{2})(\d{2})$", iso)
    if tz_match:
        iso = iso[: tz_match.start()] + f"{tz_match.group(1)}:{tz_match.group(2)}"
    try:
        dt = datetime.fromisoformat(iso)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        pass
    for fmt in ("%Y-%m-%d %H:%M:%S.%f %z", "%Y-%m-%d %H:%M:%S %z", "%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S"):
        try:
            dt = datetime.strptime(raw, fmt)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.timestamp()
        except ValueError:
            continue
    return fallback_mtime


def _decode_ips_json(content: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """Decode macOS/iOS `.ips` JSON (header + body pair, or single JSON object)."""
    stripped = content.lstrip()
    if not stripped.startswith("{"):
        return ({}, {})

    decoder = json.JSONDecoder()
    try:
        first, end_idx = decoder.raw_decode(stripped)
        if isinstance(first, dict):
            rest = stripped[end_idx:].lstrip()
            if rest.startswith("{"):
                try:
                    second, _ = decoder.raw_decode(rest)
                    if isinstance(second, dict):
                        return (first, second)
                except json.JSONDecodeError:
                    return (first, {})
            return (first, first)
    except json.JSONDecodeError:
        pass

    # Line-by-line fallback if body is truncated or malformed
    lines = content.splitlines()
    header: dict[str, Any] = {}
    body: dict[str, Any] = {}
    if lines and lines[0].lstrip().startswith("{"):
        try:
            obj = json.loads(lines[0])
            if isinstance(obj, dict):
                header = obj
        except json.JSONDecodeError:
            pass
        if len(lines) > 1:
            try:
                obj2 = json.loads("\n".join(lines[1:]))
                if isinstance(obj2, dict):
                    body = obj2
            except json.JSONDecodeError:
                pass
    return (header, body)


def _format_termination_reason(body: dict[str, Any]) -> str:
    term = body.get("termination")
    if isinstance(term, str):
        return term.strip()
    if isinstance(term, dict):
        parts: list[str] = []
        ns = str(term.get("namespace") or "").strip()
        code = term.get("code")
        indicator = str(term.get("indicator") or "").strip()
        reason = str(term.get("reason") or "").strip()
        reasons = term.get("reasons")
        if ns:
            parts.append(f"Namespace {ns}")
        if code is not None and str(code) != "":
            parts.append(f"Code {code}")
        head = ", ".join(parts)
        tail_parts: list[str] = []
        if indicator:
            tail_parts.append(indicator)
        if reason and reason != indicator:
            tail_parts.append(reason)
        if isinstance(reasons, list):
            for r in reasons:
                rs = str(r).strip()
                if rs and rs not in tail_parts:
                    tail_parts.append(rs)
        tail = " / ".join(tail_parts)
        if head and tail:
            return f"{head} {tail}"
        return head or tail
    if "largestProcess" in body:
        return f"Jetsam OOM (largestProcess={body.get('largestProcess')})"
    return ""


def _classify_crash(
    name: str,
    header: dict[str, Any],
    body: dict[str, Any],
    content: str,
    *,
    exception_type: str = "",
    termination_reason: str = "",
) -> tuple[str, str]:
    """Shared real-crash vs Jetsam classifier used by both physical and simulator `.ips` reports.

    Returns `(kind, crash_type)` where `kind` is `"jetsam_oom" | "app_crash" | "other"`
    and `crash_type` is `"jetsam" | "crash"`.
    """
    base_kind = _classify_crash_filename(name)
    bug_type = str(header.get("bug_type") or body.get("bug_type") or "").strip()
    header_names = f"{header.get('name') or ''} {header.get('app_name') or ''}".lower()

    term = body.get("termination") if isinstance(body.get("termination"), dict) else {}
    term_ns = str(term.get("namespace") or "").strip().lower()
    term_reasons = term.get("reasons") if isinstance(term.get("reasons"), list) else []
    term_blob = " ".join(
        [
            term_ns,
            str(term.get("indicator") or ""),
            str(term.get("reason") or ""),
            " ".join(str(r) for r in term_reasons),
        ]
    ).lower()

    exc_low = exception_type.lower()
    reason_low = termination_reason.lower()

    # 1. Explicit Jetsam / memorystatus signals (checked first because Jetsam files also end in .ips)
    is_jetsam = (
        base_kind == "jetsam_oom"
        or bug_type == "298"
        or "jetsam" in header_names
        or "memorystatus" in header_names
        or "largestProcess" in body
        or term_ns in ("jetsam", "memorystatus")
        or any(tok in term_blob or tok in reason_low or tok in exc_low for tok in _JETSAM_TOKENS)
    )
    if not is_jetsam:
        for ln in content.splitlines()[:80]:
            ln_low = ln.lower()
            if (
                "largest process:" in ln_low
                or "namespace jetsam" in ln_low
                or "jetsamevent" in ln_low
                or "memorystatus" in ln_low
            ):
                is_jetsam = True
                break
    if is_jetsam:
        return ("jetsam_oom", "jetsam")

    # 2. Explicit real-crash signals (EXC_BAD_ACCESS, SIGABRT, EXC_BREAKPOINT, EXC_CRASH, etc.)
    exc_obj = body.get("exception") if isinstance(body.get("exception"), dict) else {}
    has_exc_fields = bool(exc_obj.get("type") or exc_obj.get("signal"))
    is_real_crash = (
        any(sig in exc_low or sig in reason_low for sig in _REAL_CRASH_SIGNALS)
        or bug_type in ("309", "109")
        or has_exc_fields
        or base_kind == "app_crash"
    )
    if is_real_crash:
        return ("app_crash", "crash")

    return (base_kind, _kind_to_crash_type(base_kind))


def _build_crash_summary_lines(
    *,
    header: dict[str, Any],
    body: dict[str, Any],
    raw_lines: list[str],
    process: str,
    bundle_id: str,
    pid: int | None,
    timestamp: str,
    crash_type: str,
    exception_type: str,
    termination_reason: str,
    max_lines: int = 45,
) -> list[str]:
    if not header and not body:
        lines = [ln for ln in raw_lines if ln.strip()]
        return lines[:max_lines] if max_lines > 0 else lines

    out: list[str] = []
    proc_desc = process or "unknown"
    if pid is not None:
        proc_desc += f" [{pid}]"
    if bundle_id:
        proc_desc += f" ({bundle_id})"
    out.append(f"Process: {proc_desc}")
    if timestamp:
        out.append(f"Timestamp: {timestamp}")
    out.append(f"Crash Type: {crash_type}")
    if exception_type:
        out.append(f"Exception Type: {exception_type}")
    exc = body.get("exception") if isinstance(body.get("exception"), dict) else {}
    subtype = str(exc.get("subtype") or "").strip()
    if subtype:
        out.append(f"Exception Subtype: {subtype}")
    if termination_reason:
        out.append(f"Termination Reason: {termination_reason}")
    if "largestProcess" in body:
        out.append(f"Largest Process: {body.get('largestProcess')}")

    asi = body.get("asi")
    if isinstance(asi, dict):
        asi_count = 0
        for key, vals in asi.items():
            if isinstance(vals, list):
                for item in vals:
                    msg = str(item).strip()
                    if msg:
                        out.append(f"ASI ({key}): {msg}")
                        asi_count += 1
                        if asi_count >= 5:
                            break
            elif vals:
                out.append(f"ASI ({key}): {vals}")
                asi_count += 1
            if asi_count >= 5:
                break

    threads = body.get("threads")
    fault_idx = body.get("faultingThread")
    if isinstance(threads, list) and isinstance(fault_idx, int) and 0 <= fault_idx < len(threads):
        fault_thread = threads[fault_idx]
        if isinstance(fault_thread, dict):
            frames = fault_thread.get("frames")
            used_images = body.get("usedImages") if isinstance(body.get("usedImages"), list) else []
            if isinstance(frames, list) and frames:
                out.append(f"Faulting Thread {fault_idx}:")
                for i, fr in enumerate(frames[:8]):
                    if not isinstance(fr, dict):
                        continue
                    img_name = ""
                    img_idx = fr.get("imageIndex")
                    if isinstance(img_idx, int) and 0 <= img_idx < len(used_images) and isinstance(used_images[img_idx], dict):
                        img_name = str(used_images[img_idx].get("name") or "")
                    sym = str(fr.get("symbol") or "").strip()
                    off = fr.get("symbolLocation", fr.get("imageOffset", ""))
                    if sym:
                        frame_desc = f"  #{i} {img_name} {sym} + {off}".strip()
                    else:
                        frame_desc = f"  #{i} {img_name} + {off}".strip()
                    out.append(frame_desc)

    return out[:max_lines] if max_lines > 0 else out


def _parse_ips_report(
    name: str,
    path: str,
    content: str,
    *,
    max_lines: int = 45,
    fallback_mtime: float = 0.0,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Parse a macOS/iOS `.ips` or legacy `.crash` report into a unified structured dict."""
    lines = content.splitlines()
    header, body = _decode_ips_json(content)
    fname_proc, fname_ts = _parse_crash_filename_meta(name)

    # Process name
    proc_name = str(
        body.get("procName")
        or header.get("app_name")
        or header.get("procName")
        or body.get("largestProcess")
        or header.get("name")
        or ""
    ).strip()

    # PID
    pid: int | None = None
    for raw_pid in (body.get("pid"), header.get("pid")):
        if raw_pid is not None and not isinstance(raw_pid, bool):
            try:
                pid = int(raw_pid)
                break
            except (TypeError, ValueError):
                pass

    # Bundle ID
    bundle_info = body.get("bundleInfo") if isinstance(body.get("bundleInfo"), dict) else {}
    coalition = str(body.get("coalitionName") or header.get("coalitionName") or "").strip()
    bundle_id = str(
        header.get("bundleID")
        or body.get("bundleID")
        or bundle_info.get("CFBundleIdentifier")
        or ""
    ).strip()
    if not bundle_id and coalition and "SimDevice." not in coalition:
        bundle_id = coalition

    # Timestamp
    timestamp = str(
        body.get("captureTime")
        or header.get("timestamp")
        or body.get("timestamp")
        or ""
    ).strip()

    # Exception type
    exception_type = ""
    exc = body.get("exception") if isinstance(body.get("exception"), dict) else {}
    if exc.get("type") or exc.get("signal"):
        exc_t = str(exc.get("type") or "").strip()
        exc_s = str(exc.get("signal") or "").strip()
        if exc_t and exc_s:
            exception_type = f"{exc_t} ({exc_s})"
        else:
            exception_type = exc_t or exc_s

    # Termination reason
    termination_reason = _format_termination_reason(body)

    # Legacy text fallback scanning (for `.crash` or truncated/non-JSON `.ips`)
    if not proc_name or pid is None:
        m_proc = _LEGACY_PROCESS_RE.search(content[:4096])
        if m_proc:
            if not proc_name:
                proc_name = m_proc.group("proc").strip()
            if pid is None:
                try:
                    pid = int(m_proc.group("pid"))
                except ValueError:
                    pass

    for ln in lines[:80]:
        stripped_ln = ln.strip()
        low_ln = stripped_ln.lower()
        if not bundle_id and low_ln.startswith("identifier:"):
            bundle_id = stripped_ln.split(":", 1)[1].strip()
        elif not timestamp and low_ln.startswith("date/time:"):
            timestamp = stripped_ln.split(":", 1)[1].strip()
        elif not exception_type and low_ln.startswith("exception type:"):
            exception_type = stripped_ln.split(":", 1)[1].strip()
        elif not termination_reason and low_ln.startswith("termination reason:"):
            termination_reason = stripped_ln.split(":", 1)[1].strip()
        elif low_ln.startswith("largest process:"):
            largest = stripped_ln.split(":", 1)[1].strip()
            if not proc_name and largest:
                proc_name = largest
            if not termination_reason:
                termination_reason = f"Jetsam OOM (largestProcess={largest})"

    if not proc_name:
        proc_name = fname_proc
    if not timestamp:
        if fname_ts:
            timestamp = fname_ts
        elif fallback_mtime > 0:
            timestamp = datetime.fromtimestamp(fallback_mtime, tz=timezone.utc).isoformat()

    kind, crash_type = _classify_crash(
        name,
        header,
        body,
        content,
        exception_type=exception_type,
        termination_reason=termination_reason,
    )
    if crash_type == "jetsam" and not exception_type:
        exception_type = "JetsamEvent"

    # Backward-compatible concise `exception` field
    if "largestProcess" in body:
        exception = f"Jetsam OOM (largestProcess={body.get('largestProcess')})"
    elif exception_type:
        exception = exception_type
    elif termination_reason:
        exception = termination_reason
    else:
        exception = ""

    summary_lines = _build_crash_summary_lines(
        header=header,
        body=body,
        raw_lines=lines,
        process=proc_name,
        bundle_id=bundle_id,
        pid=pid,
        timestamp=timestamp,
        crash_type=crash_type,
        exception_type=exception_type,
        termination_reason=termination_reason,
        max_lines=max_lines,
    )

    entry: dict[str, Any] = {
        "name": name,
        "path": path,
        "process": proc_name,
        "bundle_id": bundle_id,
        "pid": pid,
        "timestamp": timestamp,
        "crash_type": crash_type,
        "exception_type": exception_type,
        "termination_reason": termination_reason,
        "summary_lines": summary_lines,
        # Backward-compatible fields shared with existing physical crash callers
        "kind": kind,
        "is_jetsam_oom": crash_type == "jetsam",
        "exception": exception,
    }
    return (entry, header, body)


def _extract_simulator_udids(header: dict[str, Any], body: dict[str, Any], content: str) -> set[str]:
    udids: set[str] = set()
    candidates: list[str] = []
    for obj in (header, body):
        if not isinstance(obj, dict):
            continue
        for key in ("procPath", "coalitionName", "path"):
            val = obj.get(key)
            if isinstance(val, str) and val:
                candidates.append(val)
        used_images = obj.get("usedImages")
        if isinstance(used_images, list):
            for img in used_images:
                if isinstance(img, dict):
                    p = img.get("path")
                    if isinstance(p, str) and p:
                        candidates.append(p)
    for text in candidates:
        for m in _SIM_DEVICE_PATH_RE.finditer(text):
            udids.add(m.group(1).lower())
        for m in _SIM_COALITION_UUID_RE.finditer(text):
            udids.add(m.group(1).lower())
    unescaped = content.replace("\\/", "/") if "\\/" in content else content
    for m in _SIM_DEVICE_PATH_RE.finditer(unescaped):
        udids.add(m.group(1).lower())
    for m in _SIM_COALITION_UUID_RE.finditer(unescaped):
        udids.add(m.group(1).lower())
    return udids


def _is_macos_host_report(header: dict[str, Any], body: dict[str, Any], content: str) -> bool:
    unescaped = content.replace("\\/", "/") if "\\/" in content else content
    if "coresimulator" in unescaped.lower():
        return False
    for obj in (header, body):
        if not isinstance(obj, dict):
            continue
        plat = obj.get("platform")
        if plat == 1 or (isinstance(plat, str) and plat.strip().lower() in ("1", "macos")):
            return True
        proc_path = str(obj.get("procPath") or "").strip()
        if proc_path.startswith(("/Applications/", "/System/Applications/", "/System/Library/CoreServices/", "/usr/libexec/")):
            return True
    return False


def _report_matches_pid(pid: int, parsed_pid: int | None, body: dict[str, Any]) -> bool:
    if parsed_pid is not None and parsed_pid == pid:
        return True
    procs = body.get("processes")
    if isinstance(procs, list):
        for item in procs:
            if isinstance(item, dict):
                raw_p = item.get("pid")
                if raw_p is not None and not isinstance(raw_p, bool):
                    try:
                        if int(raw_p) == pid:
                            return True
                    except (TypeError, ValueError):
                        pass
    return False


def _matches_simulator_scope(
    udid: str,
    pid: int | None,
    parsed_pid: int | None,
    header: dict[str, Any],
    body: dict[str, Any],
    content: str,
) -> bool:
    """Strict Simulator UDID scoping (R1-5 / R2-5): reject other simulators & macOS host apps."""
    target_low = (udid or "").strip().lower()
    found_udids = _extract_simulator_udids(header, body, content)
    coalition = str(body.get("coalitionName") or header.get("coalitionName") or "").lower()
    udid_match = bool(target_low) and (
        target_low in found_udids or (len(target_low) >= 8 and target_low in coalition)
    )

    # Report explicitly references one or more Simulator UDIDs, and none is ours -> reject!
    if found_udids and not udid_match:
        return False
    if udid_match:
        return True

    # Fallback: explicit PID match (when report lacks CoreSimulator/Devices/<UDID>), excluding macOS host apps
    if pid is not None and _report_matches_pid(pid, parsed_pid, body):
        if _is_macos_host_report(header, body, content):
            return False
        return True

    return False


def _matches_process_filter(
    process: str | None,
    entry: dict[str, Any],
    header: dict[str, Any],
    body: dict[str, Any],
) -> bool:
    if not process or not process.strip():
        return True
    q = process.strip().lower()
    haystacks = [
        str(entry.get("process") or ""),
        str(entry.get("bundle_id") or ""),
        str(entry.get("name") or ""),
        str(header.get("app_name") or ""),
        str(header.get("name") or ""),
        str(header.get("bundleID") or ""),
        str(body.get("procName") or ""),
        str(body.get("coalitionName") or ""),
        str(body.get("largestProcess") or ""),
    ]
    return any(q in h.lower() for h in haystacks if h)


def sim_crash_list(
    udid: str,
    limit: int = 20,
    process: str | None = None,
    *,
    pid: int | None = None,
    reports_dir: Path | str | None = None,
    max_lines: int = 45,
) -> list[dict[str, Any]]:
    """List and parse macOS DiagnosticReports `.ips` crashes scoped strictly to a Simulator UDID."""
    base_dir = (
        Path(os.path.expanduser(str(reports_dir)))
        if reports_dir is not None
        else Path.home() / "Library" / "Logs" / "DiagnosticReports"
    )
    if not base_dir.is_dir():
        return []

    matched: list[tuple[float, float, str, dict[str, Any]]] = []
    try:
        candidates = list(base_dir.iterdir())
    except OSError:
        return []

    for fpath in candidates:
        try:
            if not fpath.is_file():
                continue
        except OSError:
            continue
        name = fpath.name
        if not name.lower().endswith(_CRASH_EXTENSIONS):
            continue
        try:
            stat = fpath.stat()
            content = fpath.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue

        entry, header, body = _parse_ips_report(
            name=name,
            path=str(fpath),
            content=content,
            max_lines=max_lines,
            fallback_mtime=stat.st_mtime,
        )
        if not _matches_simulator_scope(udid, pid, entry["pid"], header, body, content):
            continue
        if not _matches_process_filter(process, entry, header, body):
            continue

        ts_epoch = _parse_ips_timestamp_epoch(entry["timestamp"], fallback_mtime=stat.st_mtime)
        matched.append((ts_epoch, stat.st_mtime, name, entry))

    # Newest first by parsed crash timestamp, breaking ties by mtime and filename
    matched.sort(key=lambda item: (item[0], item[1], item[2]), reverse=True)
    entries = [item[3] for item in matched]
    return entries[:limit] if limit > 0 else entries


def sim_crash_latest(
    udid: str,
    process: str | None = None,
    max_lines: int = 45,
    *,
    pid: int | None = None,
    reports_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Read and summarize the latest crash / Jetsam report for a Simulator UDID."""
    entries = sim_crash_list(
        udid,
        limit=1,
        process=process,
        pid=pid,
        reports_dir=reports_dir,
        max_lines=max_lines,
    )
    if not entries:
        return {"ok": True, "udid": udid, "found": False, "message": "No matching crash reports found."}

    latest = entries[0]
    excerpt = "\n".join(latest.get("summary_lines") or [])
    try:
        raw_text = Path(latest["path"]).read_text(encoding="utf-8", errors="replace")
        raw_lines = raw_text.splitlines()
        excerpt = "\n".join(raw_lines[:max_lines] if max_lines > 0 else raw_lines)
    except OSError:
        pass

    return {
        "ok": True,
        "udid": udid,
        "found": True,
        "file": latest,
        **latest,
        "excerpt": excerpt,
    }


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
        if not any(base.lower().endswith(ext) for ext in _CRASH_EXTENSIONS):
            continue
        if process and process.lower() not in base.lower():
            continue
        kind = _classify_crash_filename(base)
        crash_type = _kind_to_crash_type(kind)
        fname_proc, fname_ts = _parse_crash_filename_meta(base)
        entries.append(
            {
                "path": name,
                "name": base,
                "kind": kind,
                "crash_type": crash_type,
                "is_jetsam_oom": crash_type == "jetsam",
                "process": fname_proc,
                "bundle_id": "",
                "pid": None,
                "timestamp": fname_ts,
                "exception_type": "",
                "termination_reason": "",
                "summary_lines": [],
            }
        )
    # Filenames embed YYYY-MM-DD-HHMMSS timestamps; reverse sort surfaces newest first
    entries.sort(key=lambda e: e["name"], reverse=True)
    return entries[:limit] if limit > 0 else entries


def _pull_physical_crash_content(udid: str, report_path: str) -> str:
    pmd3 = pymobiledevice3_cmd()
    if not pmd3:
        raise DeviceError("`pymobiledevice3` is required to inspect device crash reports.")
    with tempfile.TemporaryDirectory(prefix="iap-crash-") as tmpdir:
        proc = run_cmd(
            [*pmd3, "crash", "pull", "--udid", udid, tmpdir, report_path],
            timeout=30.0,
        )
        pulled_files = sorted(Path(tmpdir).rglob("*"))
        content = ""
        for p in pulled_files:
            if p.is_file():
                content = p.read_text(encoding="utf-8", errors="replace")
                break
        if not content and proc.returncode != 0:
            raise DeviceError(f"Failed to pull crash report '{report_path}': {(proc.stderr or proc.stdout).strip()}")
        return content


def crash_latest(udid: str, process: str | None = None, max_lines: int = 45) -> dict[str, Any]:
    """Pull and summarize the latest crash / Jetsam report from a physical device."""
    entries = crash_list(udid, limit=1, process=process)
    if not entries:
        return {"ok": True, "udid": udid, "found": False, "message": "No matching crash reports found."}

    latest = entries[0]
    content = _pull_physical_crash_content(udid, latest["path"])
    summary = _summarize_crash_content(latest["name"], latest["kind"], content, max_lines=max_lines, path=latest["path"])
    return {
        "ok": True,
        "udid": udid,
        "found": True,
        "file": latest,
        **summary,
    }


def _summarize_crash_content(
    name: str,
    kind: str,
    content: str,
    max_lines: int = 45,
    *,
    path: str = "",
) -> dict[str, Any]:
    """Extract concise summary (crash vs Jetsam OOM, process, exception, top lines)."""
    entry, _header, _body = _parse_ips_report(name=name, path=path or name, content=content, max_lines=max_lines)
    # Preserve caller-provided kind only if parser couldn't classify more specifically
    if entry["kind"] == "other" and kind in ("jetsam_oom", "app_crash"):
        entry["kind"] = kind
        entry["crash_type"] = _kind_to_crash_type(kind)
        entry["is_jetsam_oom"] = entry["crash_type"] == "jetsam"

    lines = content.splitlines()
    excerpt = lines[:max_lines] if max_lines > 0 else lines
    return {
        **entry,
        "excerpt": "\n".join(excerpt),
    }


def list_crash_ids(
    device: DeviceInfo,
    process: str | None = None,
    *,
    reports_dir: Path | str | None = None,
) -> list[str]:
    """Return current crash report filenames/IDs for baseline set-diff (clock-skew-free).

    Returns `[]` gracefully on error so crash observation never fails an action.
    """
    is_sim = getattr(device, "is_simulator", device.kind == "simulator")
    try:
        if is_sim:
            entries = sim_crash_list(device.udid, limit=0, process=process, reports_dir=reports_dir)
        else:
            entries = crash_list(device.udid, limit=0, process=process)
    except Exception:
        return []
    return [str(e.get("name") or e.get("path") or "") for e in entries if e.get("name") or e.get("path")]


def new_crashes_since(
    device: DeviceInfo,
    baseline_ids: Iterable[str],
    *,
    process: str | None = None,
    pid: int | None = None,
    reports_dir: Path | str | None = None,
) -> list[dict[str, Any]]:
    """Return full parsed crash entries whose filename/ID is NOT in `baseline_ids`.

    Uses pure filename/ID set-difference, making detection completely immune to
    host-vs-device clock skew.
    """
    seen = {str(cid) for cid in baseline_ids if cid}
    is_sim = getattr(device, "is_simulator", device.kind == "simulator")

    if is_sim:
        try:
            entries = sim_crash_list(
                device.udid,
                limit=0,
                process=process,
                pid=pid,
                reports_dir=reports_dir,
            )
        except Exception:
            return []
        return [e for e in entries if e.get("name") not in seen and e.get("path") not in seen]

    try:
        entries = crash_list(device.udid, limit=0, process=process)
    except Exception:
        return []

    fresh = [e for e in entries if e.get("name") not in seen and e.get("path") not in seen]
    parsed_results: list[dict[str, Any]] = []
    for item in fresh:
        try:
            content = _pull_physical_crash_content(device.udid, item["path"])
            parsed_entry, _hdr, _body = _parse_ips_report(
                name=item["name"],
                path=item["path"],
                content=content,
            )
            parsed_results.append(parsed_entry)
        except Exception:
            parsed_results.append(item)
    return parsed_results


def get_app_pid(
    device: DeviceInfo,
    bundle_id: str,
    *,
    executable: str | None = None,
) -> int | None:
    """Lightweight probe for an app's current PID (returns None if not running or unavailable).

    - Simulator: `xcrun simctl spawn <udid> launchctl list`
    - Physical: `pymobiledevice3 processes pgrep --udid <udid> <exec>` (zero tunnel / zero DDI)
    """
    bid = (bundle_id or "").strip()
    exec_name = (executable or "").strip()
    if not bid and not exec_name:
        return None

    if not exec_name and bid:
        try:
            exec_name = resolve_bundle_executable(device, bid)
        except Exception:
            exec_name = bid.rsplit(".", 1)[-1]

    is_sim = getattr(device, "is_simulator", device.kind == "simulator")
    if is_sim:
        xcrun = find_executable("xcrun") or "xcrun"
        try:
            proc = run_cmd([xcrun, "simctl", "spawn", device.udid, "launchctl", "list"], timeout=10.0)
        except Exception:
            return None
        if proc.returncode != 0 or not proc.stdout:
            return None

        exact_bundle_re = (
            re.compile(rf"(?:^|[:.\s]){re.escape(bid)}(?:$|[\[\s]|\.\d)", re.IGNORECASE)
            if bid
            else None
        )
        exact_pids: list[int | None] = []
        sub_bundle_pids: list[int | None] = []
        exec_pids: list[int | None] = []

        bid_low = bid.lower()
        exec_low = exec_name.lower()

        for raw_line in proc.stdout.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            parts = line.split(None, 2)
            if len(parts) < 3:
                continue
            pid_col, _status_col, label = parts[0], parts[1], parts[2].strip()
            if pid_col.upper() == "PID":
                continue

            parsed_pid: int | None = None
            if pid_col != "-":
                try:
                    val = int(pid_col)
                    if val > 0:
                        parsed_pid = val
                except ValueError:
                    continue

            label_low = label.lower()
            if exact_bundle_re and exact_bundle_re.search(label):
                exact_pids.append(parsed_pid)
            elif bid_low and bid_low in label_low:
                sub_bundle_pids.append(parsed_pid)
            elif exec_low and exec_low in label_low:
                exec_pids.append(parsed_pid)

        for bucket in (exact_pids, sub_bundle_pids, exec_pids):
            if bucket:
                for p in bucket:
                    if p is not None:
                        return p
                return None
        return None

    # Physical device: zero-tunnel / zero-DDI `pymobiledevice3 processes pgrep`
    pmd3 = pymobiledevice3_cmd()
    if not pmd3 or not exec_name:
        return None
    try:
        proc = run_cmd([*pmd3, "processes", "pgrep", "--udid", device.udid, exec_name], timeout=10.0)
    except Exception:
        return None
    if proc.returncode != 0:
        return None

    cleaned = _ANSI_RE.sub("", proc.stdout or "").strip()
    if not cleaned:
        return None

    # Handle JSON output variants if any pymobiledevice3 version emits JSON
    if cleaned.startswith("{") or cleaned.startswith("["):
        try:
            payload = json.loads(cleaned)
            if isinstance(payload, dict):
                exact_hit: int | None = None
                first_hit: int | None = None
                for k, v in payload.items():
                    try:
                        p = int(k)
                    except (TypeError, ValueError):
                        continue
                    if p <= 0:
                        continue
                    if first_hit is None:
                        first_hit = p
                    pname = ""
                    if isinstance(v, dict):
                        pname = str(v.get("ProcessName") or v.get("name") or "")
                    elif isinstance(v, str):
                        pname = v
                    if pname.lower() == exec_name.lower():
                        exact_hit = p
                        break
                return exact_hit if exact_hit is not None else first_hit
            if isinstance(payload, list):
                for item in payload:
                    if isinstance(item, int) and item > 0:
                        return item
                    if isinstance(item, dict):
                        for key in ("pid", "Pid", "PID"):
                            if key in item:
                                try:
                                    p = int(item[key])
                                    if p > 0:
                                        return p
                                except (TypeError, ValueError):
                                    pass
        except json.JSONDecodeError:
            pass

    exact_match: int | None = None
    first_match: int | None = None
    exec_low = exec_name.lower()
    for raw_line in cleaned.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        parts = line.split(None, 1)
        try:
            pid_val = int(parts[0])
        except ValueError:
            continue
        if pid_val <= 0:
            continue
        if first_match is None:
            first_match = pid_val
        if len(parts) > 1 and parts[1].strip().lower() == exec_low:
            exact_match = pid_val
            break
    return exact_match if exact_match is not None else first_match


def sim_fault_logs(
    udid: str,
    executable: str,
    last: str = "60s",
    limit: int = 20,
) -> list[str]:
    """Fetch recent Simulator fault-level unified logs for an executable process."""
    target_udid = (udid or "").strip()
    target_exec = (executable or "").strip()
    if not target_udid or not target_exec:
        return []

    safe_exec = target_exec.replace("\\", "\\\\").replace('"', '\\"')
    predicate = f'process == "{safe_exec}" AND messageType == fault'
    xcrun = find_executable("xcrun") or "xcrun"
    cmd = [
        xcrun,
        "simctl",
        "spawn",
        target_udid,
        "log",
        "show",
        "--last",
        str(last),
        "--style",
        "compact",
        "--predicate",
        predicate,
    ]
    try:
        proc = run_cmd(cmd, timeout=15.0)
    except Exception:
        return []
    if proc.returncode != 0 or not proc.stdout:
        return []

    lines: list[str] = []
    for raw in proc.stdout.splitlines():
        ln = raw.strip()
        if not ln:
            continue
        if ln.startswith("Filtering the log data using"):
            continue
        if ln.startswith("Skipping info and debug messages"):
            continue
        if ln.startswith("Timestamp") and "Process[" in ln:
            continue
        lines.append(ln)

    if limit > 0:
        return lines[-limit:]
    return lines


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
