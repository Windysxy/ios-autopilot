"""iOS Simulator and physical device discovery and control helpers."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from .models import DeviceInfo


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


def run_cmd(
    cmd: list[str],
    timeout: float = 30.0,
    check: bool = False,
) -> subprocess.CompletedProcess[str]:
    """Run a subprocess safely and capture UTF-8 text output."""
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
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


def resolve_device(udid: str | None = None) -> DeviceInfo:
    """Resolve the target iOS device or simulator from CLI flag, env var, or auto-discovery."""
    target = (udid or os.environ.get("IAP_UDID") or os.environ.get("IOS_UDID") or "").strip()

    all_sims = list_simulators(include_shutdown=True)
    phys = list_physical_devices()
    all_known = [*all_sims, *phys]

    if target:
        for dev in all_known:
            if dev.udid == target or dev.name == target:
                return dev
        # Allow passing a simulator/physical UDID directly even if devicectl hasn't indexed it yet
        kind = "simulator" if len(target) == 36 and target.count("-") == 4 else "physical"
        return DeviceInfo(udid=target, name=target, kind=kind, state="unknown")

    booted_sims = [d for d in all_sims if d.state == "booted"]
    active = [*booted_sims, *phys]

    if len(active) == 1:
        return active[0]
    if len(active) > 1:
        # Prefer a single booted simulator when developing locally if only one simulator is booted
        if len(booted_sims) == 1 and os.environ.get("IAP_PREFER_SIMULATOR", "1") == "1":
            return booted_sims[0]
        listing = "\n".join(f"  - {d.udid}  ({d.kind}, {d.state})  {d.name} {d.os_version}".rstrip() for d in active)
        raise DeviceError(
            "Multiple iOS devices/simulators are active. Pass `-u <UDID>` or set `IAP_UDID`:\n" + listing
        )

    hint = "Boot a simulator with `iap sim boot` or connect an unlocked iPhone via USB."
    if all_sims:
        hint = f"No simulator is booted and no physical iPhone is connected. Try `iap sim boot {all_sims[0].udid}` ({all_sims[0].name})."
    raise DeviceError(hint)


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
    return target


def sim_shutdown(udid: str) -> dict[str, Any]:
    """Shut down a running simulator."""
    run_cmd(["xcrun", "simctl", "shutdown", udid], timeout=30.0, check=False)
    return {"ok": True, "udid": udid, "state": "shutdown"}


def sim_install(udid: str, app_path: str) -> dict[str, Any]:
    path = os.path.expanduser(app_path)
    if not os.path.exists(path):
        raise DeviceError(f"App bundle not found: {path}")
    run_cmd(["xcrun", "simctl", "install", udid, path], timeout=120.0, check=True)
    return {"ok": True, "udid": udid, "installed": path}


def sim_launch(udid: str, bundle_id: str, args: list[str] | None = None) -> dict[str, Any]:
    cmd = ["xcrun", "simctl", "launch", udid, bundle_id, *(args or [])]
    proc = run_cmd(cmd, timeout=30.0, check=True)
    return {"ok": True, "udid": udid, "bundle_id": bundle_id, "output": proc.stdout.strip()}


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

def physical_install(udid: str, app_path: str) -> dict[str, Any]:
    path = os.path.expanduser(app_path)
    if not os.path.exists(path):
        raise DeviceError(f"App/IPA not found: {path}")
    xcrun = find_executable("xcrun")
    if xcrun:
        proc = run_cmd([xcrun, "devicectl", "device", "install", "app", "--device", udid, path], timeout=180.0)
        if proc.returncode == 0:
            return {"ok": True, "udid": udid, "installed": path, "via": "devicectl"}
    pmd3 = pymobiledevice3_cmd()
    if pmd3:
        run_cmd([*pmd3, "apps", "install", "--udid", udid, path], timeout=180.0, check=True)
        return {"ok": True, "udid": udid, "installed": path, "via": "pymobiledevice3"}
    raise DeviceError("Unable to install app: neither `xcrun devicectl` nor `pymobiledevice3` succeeded.")


def physical_launch(udid: str, bundle_id: str) -> dict[str, Any]:
    xcrun = find_executable("xcrun")
    if xcrun:
        proc = run_cmd([xcrun, "devicectl", "device", "process", "launch", "--device", udid, bundle_id], timeout=30.0)
        if proc.returncode == 0:
            return {"ok": True, "udid": udid, "bundle_id": bundle_id, "via": "devicectl"}
    pmd3 = pymobiledevice3_cmd()
    if pmd3:
        proc = run_cmd(
            [*pmd3, "developer", "dvt", "launch", "--tunnel", udid, bundle_id],
            timeout=30.0,
        )
        if proc.returncode == 0:
            return {"ok": True, "udid": udid, "bundle_id": bundle_id, "via": "pymobiledevice3"}
    raise DeviceError(
        f"Could not launch '{bundle_id}' on physical device {udid}. "
        "Make sure the device is unlocked and Developer Mode is enabled."
    )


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
            proc = run_cmd([*pmd3, "apps", "list", "--udid", device.udid, "--no-color"], timeout=30.0, check=True)
            raw = json.loads(proc.stdout)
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
