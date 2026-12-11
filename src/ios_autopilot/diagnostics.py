"""Read-only environment, toolchain, simulator, and physical device diagnostics (`iap doctor`)."""

from __future__ import annotations

import http.client
import os
import platform
from typing import Any

from .backends.wda import WDABackend
from .bridge import BridgeClient
from .device import (
    find_executable,
    list_physical_devices,
    list_simulators,
    pymobiledevice3_cmd,
    run_cmd,
)
from .models import DeviceInfo, DoctorCheck


def _check_macos_xcode() -> list[DoctorCheck]:
    checks: list[DoctorCheck] = []
    if platform.system() != "Darwin":
        checks.append(
            DoctorCheck(
                name="macos",
                status="error",
                detail=f"Running on {platform.system()}; iOS Simulator and Xcode tools require macOS.",
                hint="Run ios-autopilot on macOS (or connect to a remote WDA URL with --wda-url).",
            )
        )
        return checks

    checks.append(DoctorCheck(name="macos", status="ok", detail=f"macOS {platform.mac_ver()[0]} ({platform.machine()})"))

    xcodebuild = find_executable("xcodebuild")
    if not xcodebuild:
        checks.append(
            DoctorCheck(
                name="xcode",
                status="error",
                detail="xcodebuild not found",
                hint="Install Xcode from the App Store and run `sudo xcode-select -s /Applications/Xcode.app`.",
            )
        )
    else:
        proc = run_cmd([xcodebuild, "-version"], timeout=10.0)
        first_line = (proc.stdout.splitlines() or ["unknown"])[0].strip()
        checks.append(
            DoctorCheck(
                name="xcode",
                status="ok" if proc.returncode == 0 else "warn",
                detail=first_line if proc.returncode == 0 else (proc.stderr or "xcodebuild error").strip(),
            )
        )

    xcrun = find_executable("xcrun")
    if xcrun:
        proc = run_cmd([xcrun, "--find", "mcpbridge"], timeout=5.0)
        if proc.returncode == 0 and proc.stdout.strip():
            checks.append(DoctorCheck(name="xcode_mcpbridge", status="ok", detail=proc.stdout.strip()))
        else:
            checks.append(
                DoctorCheck(
                    name="xcode_mcpbridge",
                    status="info",
                    detail="Not present in this Xcode version (optional; Xcode 26.3+ ships `xcrun mcpbridge`).",
                )
            )
    return checks


def _check_axe() -> DoctorCheck:
    axe = find_executable("axe")
    if not axe:
        return DoctorCheck(
            name="axe",
            status="warn",
            detail="AXe CLI not installed (Simulator will fall back to S3 simctl-only screenshots).",
            hint="Install AXe for fast Simulator accessibility trees & gestures: brew install cameroncooke/axe/axe",
        )
    proc = run_cmd([axe, "--version"], timeout=5.0)
    ver = (proc.stdout or proc.stderr or "installed").strip().splitlines()[0]
    return DoctorCheck(name="axe", status="ok", detail=f"{ver} ({axe})")


def _check_pymobiledevice3() -> DoctorCheck:
    cmd = pymobiledevice3_cmd()
    if not cmd:
        return DoctorCheck(
            name="pymobiledevice3",
            status="warn",
            detail="Not installed (needed for USB port forwarding and physical CoreDevice L3 fallback).",
            hint="Install with `pip install 'ios-autopilot[device]'` or `uv tool install pymobiledevice3`.",
        )
    return DoctorCheck(name="pymobiledevice3", status="ok", detail=" ".join(cmd))


def _check_devtools_security() -> DoctorCheck:
    """Check macOS `DevToolsSecurity -status` (required for unattended WDA automation on real iPhones)."""
    exe = find_executable("DevToolsSecurity") or "/usr/sbin/DevToolsSecurity"
    if not os.path.exists(exe):
        return DoctorCheck(
            name="devtools_security",
            status="info",
            detail="DevToolsSecurity tool not found on this host.",
        )
    proc = run_cmd([exe, "-status"], timeout=5.0)
    text = (proc.stdout or proc.stderr or "").strip()
    if "enabled" in text.lower():
        return DoctorCheck(name="devtools_security", status="ok", detail=text)
    return DoctorCheck(
        name="devtools_security",
        status="warn",
        detail=text or "Developer mode is currently disabled on macOS.",
        hint=(
            "For physical WDA (L2): run `sudo DevToolsSecurity -enable` on Mac AND enable "
            "`Settings -> Developer -> Enable UI Automation` on the iPhone "
            "(otherwise xcodebuild hangs 60s with 'Timed out while enabling automation mode')."
        ),
    )


def _check_tunneld(port: int = 49151) -> DoctorCheck:
    """Probe `pymobiledevice3 remote tunneld` local control endpoint (default 127.0.0.1:49151)."""
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=0.8)
    try:
        conn.request("GET", "/")
        resp = conn.getresponse()
        resp.read()
        return DoctorCheck(
            name="tunneld",
            status="ok",
            detail=f"pymobiledevice3 tunneld is running on 127.0.0.1:{port} (HTTP {resp.status})",
        )
    except Exception:
        return DoctorCheck(
            name="tunneld",
            status="warn",
            detail=f"pymobiledevice3 tunneld not running on 127.0.0.1:{port} (L3 CoreDevice actions need an active tunnel).",
            hint="Start tunneld with `sudo pymobiledevice3 remote tunneld` before using L3 CoreDevice fallback (or use WDA L2).",
        )
    finally:
        conn.close()


def _check_simulators() -> tuple[DoctorCheck, list[DeviceInfo]]:
    sims = list_simulators(include_shutdown=True)
    booted = [s for s in sims if s.state == "booted"]
    if booted:
        summary = ", ".join(f"{s.name} ({s.os_version})" for s in booted)
        return DoctorCheck(name="simulators", status="ok", detail=f"{len(booted)} booted / {len(sims)} available: {summary}"), sims
    if sims:
        return (
            DoctorCheck(
                name="simulators",
                status="info",
                detail=f"0 booted / {len(sims)} available (e.g. {sims[0].name} {sims[0].os_version}).",
                hint=f"Boot one with `iap sim boot {sims[0].udid}`.",
            ),
            sims,
        )
    return (
        DoctorCheck(
            name="simulators",
            status="warn",
            detail="No available iOS Simulators.",
            hint="Install an iOS Simulator runtime via `xcodebuild -downloadPlatform iOS` or Xcode Settings -> Components.",
        ),
        sims,
    )


def _check_physical() -> tuple[DoctorCheck, list[DeviceInfo]]:
    phys = list_physical_devices()
    if phys:
        summary = ", ".join(f"{d.name} ({d.os_version or d.model}, {d.state})" for d in phys)
        return DoctorCheck(name="physical_devices", status="ok", detail=f"{len(phys)} detected: {summary}"), phys
    return (
        DoctorCheck(
            name="physical_devices",
            status="info",
            detail="No physical iPhone/iPad connected via USB.",
            hint="Connect an unlocked iPhone via USB if testing on real hardware.",
        ),
        phys,
    )


def _check_wda(wda_url: str) -> DoctorCheck:
    dummy = DeviceInfo(udid="probe", name="probe", kind="physical", state="unknown")
    wda = WDABackend(dummy, base_url=wda_url, timeout=2.0)
    try:
        status = wda.ensure_reachable()
        val = status.get("value") or {}
        os_info = val.get("os") or {}
        os_str = f"iOS {os_info.get('version')}" if os_info.get("version") else "ready"
        return DoctorCheck(name="wda", status="ok", detail=f"Reachable at {wda_url} ({os_str})")
    except Exception:
        return DoctorCheck(
            name="wda",
            status="info",
            detail=f"Not running at {wda_url} (only needed for physical device L2 full UI tree & typing).",
            hint=(
                "For physical device L2: enable `Settings -> Developer -> Enable UI Automation` on iPhone, "
                "run `sudo DevToolsSecurity -enable` on Mac, start WebDriverAgent, and run "
                "`pymobiledevice3 usbmux forward 8100 8100`."
            ),
        )
    finally:
        wda.close()


def _check_bridge(bridge_port: int | None) -> DoctorCheck:
    client = BridgeClient(port=bridge_port, timeout=1.5)
    try:
        res = client.ping()
        return DoctorCheck(
            name="debug_bridge",
            status="ok",
            detail=f"Reachable at http://127.0.0.1:{client.port} ({res['elapsed_ms']}ms)",
        )
    except Exception:
        return DoctorCheck(
            name="debug_bridge",
            status="info",
            detail=f"No `#if DEBUG` AIDebugBridge listening on 127.0.0.1:{client.port} (optional L1/S1 accelerator).",
            hint="If you have source code, add the `#if DEBUG` AIDebugBridge snippet from the `ios-ai-friendly` skill.",
        )


def run_doctor(
    wda_url: str | None = None,
    bridge_port: int | None = None,
) -> dict[str, Any]:
    """Run all read-only diagnostic checks and summarize recommended operating tiers."""
    url = wda_url or os.environ.get("IAP_WDA_URL") or "http://127.0.0.1:8100"

    checks: list[DoctorCheck] = []
    checks.extend(_check_macos_xcode())
    axe_check = _check_axe()
    pmd3_check = _check_pymobiledevice3()
    sim_check, sims = _check_simulators()
    phys_check, phys = _check_physical()
    wda_check = _check_wda(url)
    bridge_check = _check_bridge(bridge_port)

    checks.extend([axe_check, pmd3_check, sim_check, phys_check])

    tunneld_check: DoctorCheck | None = None
    if phys:
        if platform.system() == "Darwin":
            checks.append(_check_devtools_security())
        if pmd3_check.status == "ok":
            tunneld_check = _check_tunneld()
            checks.append(tunneld_check)

    checks.extend([wda_check, bridge_check])

    # Determine ready tiers for both tracks
    if sims:
        if bridge_check.status == "ok" and axe_check.status == "ok":
            sim_tier = "S1 (White-box Bridge + AXe serve + simctl)"
        elif axe_check.status == "ok":
            sim_tier = "S2 (AXe serve + simctl)"
        else:
            sim_tier = "S3 (simctl screenshot fallback; install AXe for S2)"
    else:
        sim_tier = "Unavailable (no iOS Simulator runtime installed)"

    if phys:
        if bridge_check.status == "ok" and wda_check.status == "ok":
            phys_tier = "L1 (White-box Bridge + Tuned WDA)"
        elif wda_check.status == "ok":
            phys_tier = "L2 (Tuned WDA)"
        elif pmd3_check.status == "ok" and tunneld_check is not None and tunneld_check.status == "ok":
            phys_tier = "L3 (CoreDevice ready via tunneld; start WDA for L2)"
        elif pmd3_check.status == "ok":
            phys_tier = "L3 needs tunneld (`sudo pymobiledevice3 remote tunneld`) — or start WDA for L2"
        else:
            phys_tier = "Blocked (install pymobiledevice3 or start WDA)"
    else:
        phys_tier = "No physical iPhone connected"

    has_error = any(c.status == "error" for c in checks)
    return {
        "ok": not has_error,
        "recommended_tiers": {
            "simulator": sim_tier,
            "physical": phys_tier,
        },
        "checks": [c.to_dict() for c in checks],
    }
