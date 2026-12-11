# Changelog

All notable changes to `ios-autopilot` (`iap`) will be documented in this file.

## [0.1.0] - 2026-12-11

### Added
- **Unified `iap` / `ios-autopilot` CLI** mirroring `android-autopilot` (`aap`) command conventions (`doctor`, `devices`, `prep`, `tree`, `observe`, `click`, `type`, `swipe`, `scroll-to`, `key`, `open`, `install`, `wait`, `state`, `syslog`, `snap`, `bridge`, `sim`, `batch`, `daemon`).
- **Simulator Backend (`S2` / `S3`)**:
  - Persistent `axe serve` child process with auto-restart and `describe-ui --minimal-keys` (~151ms per tree, 5.1x faster than cold `axe` CLI).
  - Automatic ASCII fast typing (`axe type`) and Unicode/Chinese fallback (`xcrun simctl pbcopy` + Cmd+V).
  - Graceful `S3` `simctl`-only fallback when `axe` is not installed.
  - Simulator utilities via `iap sim` (`boot`, `shutdown`, `terminate`, `privacy`, `container`).
- **Tuned WebDriverAgent Backend (`L2`)**:
  - Persistent HTTP keep-alive connection and automatic session tuning (`waitForIdleTimeout=0`, `animationCoolOffTimeout=0`, `snapshotMaxDepth=50`).
  - Always queries `/source?excluded_attributes=visible` (2x–4.3x faster on normal pages, >50x faster on SpringBoard).
  - W3C touch tap/swipe and direct Unicode/Chinese input via `/wda/keys`.
- **CoreDevice Fallback Backend (`L3`)**:
  - Automatic zero-signing fallback via `pymobiledevice3` when WDA is not reachable (screenshots, normalized IndigoHID tap/drag, app launch, read-only accessibility labels, and actionable remediation hints).
- **UI Tree Pruning & Visual Fallback (`L4`)**:
  - Automatic filtering of off-screen elements and negative-X SwiftUI `NavigationStack` ghost nodes (`ghost_nodes_filtered`).
  - Blind-spot detection (`opaque_ui_surface`, `partial_opaque_ui`) with Retina-aware Set-of-Mark (`--som`) JPEG overlay in `iap observe` and `iap snap --som`.
- **White-Box `#if DEBUG` Bridge Client (`L1` / `S1`)**:
  - Stdlib HTTP client (`iap bridge ping/state/route/reset/call`) targeting loopback `127.0.0.1:18282`.
- **Local Unix-Socket Daemon & Single-Process Batch Runner**:
  - Stdlib-only fast CLI entrypoint (`entrypoint.py`) forwarding to `iap daemon` (~20ms overhead, 30-minute idle auto-exit, clean backend shutdown).
  - `iap batch` supporting semicolon strings, script files, stdin, and JSON arrays.
- **Dual Agent Skills & Benchmark Documentation**:
  - `skills/ios-autopilot/SKILL.md` and `skills/ios-ai-friendly/SKILL.md` (+ `references/templates.md` with `#if DEBUG` `Network.framework` bridge, ad-hoc signing tip, and Release zero-leakage audit script).
  - Complete 10-way physical + simulator benchmark report in `docs/benchmark-report.md`.
