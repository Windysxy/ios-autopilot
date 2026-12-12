---
name: ios-autopilot
description: Fast, semantic-first iOS UI automation and debugging using the `ios-autopilot` (`iap`) CLI. Use whenever automating, inspecting, tapping, typing, or verifying UI and system state on an iOS Simulator or a connected physical iPhone/iPad instead of slow screenshot-only coordinate guessing.
---

# iOS Autopilot (`iap`) — Semantic-First iOS Automation

Use `iap` (`ios-autopilot`) to inspect UI trees, tap/type/swipe, manage simulators and physical devices, manage physical WDA lifecycles, inspect crash/Jetsam reports, and query optional `#if DEBUG` in-app debug bridges.

## 1. Choose the Right Mode & Device Explicitly

> **Multi-device warning**: When both a physical iPhone and a single booted Simulator are active, `iap` defaults to the booted Simulator (`IAP_PREFER_SIMULATOR=1`). Run `iap devices` first (it marks `(default)`), and in any multi-device environment **always pass `-u <UDID>` or export `IAP_UDID=<UDID>`** so you never operate on the wrong device!

| Scenario | Recommended Track | What `iap` Uses Under the Hood |
|---|---|---|
| **Local development with source code on iOS Simulator** | `S1` / `S2` | `#if DEBUG` `localhost:18282` bridge (`iap bridge`) + persistent `axe serve` daemon (`iap tree/click/type`) + `xcrun simctl` (`iap sim`) |
| **Testing a third-party or closed-source App on physical iPhone** | `L2` | Tuned WebDriverAgent (WDA) managed via `iap wda start` (auto-cleans stale runners, launches via `pymobiledevice3 developer dvt xcuitest`, forwards port 8100 via `usbmux`) |
| **Own Debug build running on a physical iPhone** | `L1` | `#if DEBUG` bridge over USB forwarding (`18282`) + Tuned WDA (`8100`) for visual/UI verification |
| **Physical iPhone without WDA / expired 7-day Personal Team cert** | `L3` (automatic fallback) | Zero-signing CoreDevice (`pymobiledevice3`): fast DVT screenshots (~150ms), dynamic resolution mapping, coordinate tap/drag (~61ms), and rootless `--userspace` fallback when `tunneld` is not running |
| **Games / WebViews / custom Canvas with sparse accessibility tree** | `L4` / `S3` | Lightweight compressed JPEG + Set-of-Mark (`iap observe` auto-attaches or `iap snap --som`) |

## 2. Start Every Session with `doctor` + `daemon` (or `batch`)

1. Check environment readiness (read-only):
   ```bash
   iap doctor
   iap devices
   ```
2. Start the local Unix-socket daemon when running multiple sequential commands — it keeps `axe serve` (Simulator) and tuned WDA HTTP sessions (Physical) warm across calls:
   ```bash
   iap daemon start
   ```
3. **Prefer `iap batch` for fixed multi-step flows** (launching an app, waiting, tapping, asserting) to eliminate repeated Agent round-trip latency:
   ```bash
   iap batch -u <UDID> -c "open --cold com.apple.Preferences; wait --label General; click --label General; tree -i"
   ```

## 3. Core Operating Rules

1. **Escalation chain — `tree -i` → `tree --max 300` → `snap --som`**:
   - Start with `iap tree -i` (or `iap observe -i`).
   - If `tree -i` returns 0 elements or misses custom UIKit list cells/action sheets (often exposed as `StaticText` or labeled `Group` without `.button` traits), **do NOT jump straight to screenshots** — run `iap tree --max 300` (without `-i`) first!
   - Only fall back to `iap snap --som` when the full non-`-i` tree still lacks the controls you need (games, WebViews, custom Canvas), or when verifying visual styling.
2. **Dynamic video / live-feed / continuous-animation pages (WDA anti-hang rule)**:
   - On physical devices, calling `iap tree` / `iap observe` directly on a playing video feed or continuously animating screen can block WDA's main thread.
   - Coordinate `iap click --xy` and `iap swipe` proactively use SpringBoard fast-touch mode by default on physical devices (opt-out with `IAP_WDA_FAST_INPUT=0`), so they never trigger the first-tap quiescence hang. Use `iap snap` (auto-falls back to DVT screenshot if WDA is blocked) + `iap click --xy X,Y` to leave the dynamic screen first, confirm you are on a static page, and then call `iap tree`.
   - If WDA ever becomes unresponsive after a heavy animation page, recover cleanly with `iap wda restart`.
3. **Custom modals (`UIModalPresentationCustom`) & multi-window assertions**:
   - On iOS, custom modals and bottom sheets keep the underlying page's views alive in the accessibility tree!
   - Use `--top-window` (`iap tree --top-window`, `iap click --top-window`) to isolate the frontmost sheet/modal.
   - To assert a modal/sheet has closed, **always use `iap wait --label/--id "<unique modal control>" --gone`** — never assert that an underlying background button exists (it was already in the tree while the modal was open!).
4. **Use `#if DEBUG` Bridge whenever the app exposes one**:
   - Check `iap bridge ping`. If reachable, jump directly to deep screens with `iap bridge route <path>` and assert app state with `iap bridge state` (~10ms).
5. **Never hardcode `sleep` for page transitions**:
   - Always use conditional polling: `iap wait --label "Tokyo" --timeout 10` or `iap click --label "Japan" --wait 5`.
   - On slow hardware or CI, pass `--slow` (2x timeout) or `--timeout-scale 2.5`.
6. **Two-failure stop-loss rule (never loop blindly)**:
   - If the exact same UI action fails **2 times in a row**, STOP retrying it blindly. Immediately switch to diagnosis: run `iap tree --max 300` or `iap snap --som`, inspect logs (`iap syslog --process <App>`), check `iap crash latest` (to see if the app crashed or was killed by Jetsam OOM), or recover WDA/daemon (`iap wda restart` / `iap daemon restart`).

## 4. Physical WDA Operations & Session Cleanup

1. **Physical WDA prerequisites**:
   - On iPhone: enable `Settings -> Developer -> Enable UI Automation`.
   - On Mac: run `sudo DevToolsSecurity -enable` (otherwise `xcodebuild` hangs 60s with `Timed out while enabling automation mode`).
   - If manually signing WDA with a Wildcard Provisioning Profile, set `PROVISIONING_PROFILE_SPECIFIER` ONLY on the `WebDriverAgentRunner` target — never globally on the `xcodebuild` CLI (or `WebDriverAgentLib` fails with `does not support provisioning profiles`).
   - Prefer `iap wda start` (which cleans stale `WebDriverAgentRunner-Runner` processes, launches via `pymobiledevice3 developer dvt xcuitest`, and forwards port 8100 via `usbmux`) instead of keeping a heavy `xcodebuild` session open.
2. **End-of-session cleanup checklist**:
   - Stop the local daemon: `iap daemon stop`
   - If you started physical WDA or USB port forwarding: `iap wda stop`
   - If you booted a temporary Simulator just for this task: `iap sim shutdown <UDID>` (do NOT shut down a Simulator that was already booted before your session!).

## 5. Common iOS Pitfalls Quick Reference

- **Duplicate URL Scheme conflict**: If two installed apps register the same custom URL scheme, `iap open myapp://...` may open the wrong app; use `iap apps --filter <name>` to verify installed bundles and launch by explicit bundle ID or use `iap bridge route`.
- **Overwrite install signing conflict (`MismatchedApplicationIdentifierEntitlement`)**: Installing a build signed with a different Apple Team over an existing copy fails; uninstall the old copy first before re-installing.
- **Simulator non-ASCII paste limitation**: `iap type` pastes Chinese/Unicode on Simulators via `simctl pbcopy` + `Cmd+V` and verifies the result; if it warns `UNVERIFIED`, enable Simulator menu `I/O -> Keyboard -> Connect Hardware Keyboard` or test with ASCII / physical WDA.
- **Jetsam OOM vs real App Crash**: Leaving several heavy apps resident on a physical iPhone can trigger silent background kills; run `iap crash ls` / `iap crash latest` to distinguish `jetsam_oom` from a real `app_crash`.

## 6. Quick Command Reference

```bash
# Environment, devices & apps
iap doctor
iap devices [--all]
iap apps --filter "Settings" [--user-only]
iap prep

# Physical WDA lifecycle & crash inspection
iap wda start / status / restart / stop
iap crash ls [--limit 20] [--process MyApp]
iap crash latest [--process MyApp]

# App lifecycle
iap open com.apple.Preferences [--cold]
iap terminate com.apple.Preferences
iap install path/to/App.app

# Simulator helpers
iap sim boot / shutdown
iap sim privacy grant photos com.example.app
iap sim container com.example.app

# Observation (tree -i -> tree --max 300 -> snap --som)
iap tree -i
iap tree --max 300
iap tree --top-window
iap observe -i
iap snap --som -o /tmp/som.jpg
iap state
iap syslog --process MyApp --duration 3 --lines 60

# Interaction
iap click --index 3
iap click --label "General" --wait 5
iap click --label "Confirm" --top-window
iap click --id "search_field"
iap click --xy 200,420
iap type "Japan" --label "Search" --clear
iap swipe up
iap scroll-to --label "About" --click
iap key home
iap wait --label "Tokyo" --timeout 10
iap wait --label "ModalTitle" --gone

# Optional #if DEBUG in-app bridge (white-box)
iap bridge ping / state / reset
iap bridge route /country -p code=JPN
iap bridge call /debug/custom -X POST --body '{"flag":true}'

# Speed multipliers
iap daemon start / status / restart / reset / stop
iap batch -u <UDID> -c "open --cold com.apple.Preferences; wait --label General; click --label General"
```
