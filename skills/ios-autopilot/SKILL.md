---
name: ios-autopilot
description: Fast, semantic-first iOS UI automation and debugging using the `ios-autopilot` (`iap`) CLI. Use whenever automating, inspecting, tapping, typing, or verifying UI and system state on an iOS Simulator or a connected physical iPhone/iPad instead of slow screenshot-only coordinate guessing.
---

# iOS Autopilot (`iap`) — Semantic-First iOS Automation

Use `iap` (`ios-autopilot`) to inspect UI trees, tap/type/swipe, manage simulators and physical devices, and query optional `#if DEBUG` in-app debug bridges.

## 1. Choose the Right Mode for the Task

`iap` automatically picks the best backend for your target, following two tracks:

| Scenario | Recommended Track | What `iap` Uses Under the Hood |
|---|---|---|
| **Local development with source code on iOS Simulator** | `S1` / `S2` | `#if DEBUG` `localhost:18282` bridge (`iap bridge`) + persistent `axe serve` daemon (`iap tree/click/type`) + `xcrun simctl` (`iap sim`) |
| **Testing a third-party or closed-source App on physical iPhone** | `L2` | Tuned WebDriverAgent (WDA) over USB port forwarding (`pymobiledevice3 usbmux forward 8100 8100`) |
| **Own Debug build running on a physical iPhone** | `L1` | `#if DEBUG` bridge over USB forwarding (`18282`) + Tuned WDA (`8100`) for visual/UI verification |
| **Physical iPhone without WDA / expired 7-day Personal Team cert** | `L3` (automatic fallback) | Zero-signing CoreDevice (`pymobiledevice3`): fast screenshots (~150ms) and coordinate tap/drag (~61ms), with clear prompts to re-sign WDA for full tree & typing |
| **Games / WebViews / custom Canvas with sparse accessibility tree** | `L4` / `S3` | Lightweight compressed JPEG + Set-of-Mark (`iap observe` auto-attaches or `iap snap --som`) |

## 2. Start Every Session with `doctor` + `daemon`

1. Check environment readiness (read-only):
   ```bash
   iap doctor
   ```
2. Start the local Unix-socket daemon when running multiple commands — it eliminates Python import overhead and keeps `axe serve` (Simulator) and tuned WDA HTTP sessions (Physical) warm across calls:
   ```bash
   iap daemon start
   ```
3. Or chain a fixed sequence in a single process with `iap batch`:
   ```bash
   iap batch -c "open com.apple.Preferences; wait --label General; click --label General; tree -i"
   ```

## 3. Core Operating Rules

1. **Accessibility tree first, screenshots only when needed**:
   - Run `iap tree -i` (or `iap observe`) first. It returns a pruned, numbered list of visible on-screen controls (`[1] Button 'General' @(196,420)`), automatically filtering out off-screen and negative-X SwiftUI `NavigationStack` ghost nodes.
   - Only take a screenshot (`iap snap --som`) when `iap observe` flags `opaque_ui_surface` / `partial_opaque_ui`, or when visually inspecting styling/layout.
2. **Use `#if DEBUG` Bridge whenever the app exposes one**:
   - Check `iap bridge ping`. If reachable, jump directly to deep screens with `iap bridge route <path>` and assert app state with `iap bridge state` (~10ms) instead of clicking through 5 menus.
3. **Never hardcode `sleep` for page transitions**:
   - Always use conditional polling: `iap wait --label "Tokyo" --timeout 10` or `iap click --label "Japan" --wait 5`.
   - On slow hardware or CI, pass `--slow` (2x timeout) or `--timeout-scale 2.5`.
4. **Never fight macOS `remoted` on physical devices**:
   - An iPhone allows only one active RSD tunnel at a time. When forwarding WDA (`8100`) or Debug Bridge (`18282`) alongside Xcode, always use `pymobiledevice3 usbmux forward <port> <port>` (usbmux forwarding does not touch RSD).
   - For physical WDA (`L2`): enable `Settings -> Developer -> Enable UI Automation` on the iPhone AND run `sudo DevToolsSecurity -enable` on Mac (otherwise `xcodebuild test-without-building` hangs 60s with `Timed out while enabling automation mode`).
   - If manually signing WDA with a Wildcard Provisioning Profile, set `PROVISIONING_PROFILE_SPECIFIER` ONLY on the `WebDriverAgentRunner` target — never globally on the `xcodebuild` command line (or `WebDriverAgentLib` framework fails with `does not support provisioning profiles`).
5. **Clean up when done**:
   - If you started `iap daemon`, stop it with `iap daemon stop` after finishing (it also auto-exits after 30 minutes idle).

## 4. Quick Command Reference

```bash
# Environment & devices
iap doctor
iap devices                      # active simulators + physical devices (marks default)
iap devices --all                # include shut-down simulators
iap apps --filter "Settings"     # list installed bundle IDs & names (--user-only optional)
iap prep                         # physical: reveal Dev Mode + mount DDI; sim: boot

# Simulator helpers
iap sim boot                     # boot first available iPhone simulator
iap sim privacy grant photos com.example.app
iap sim container com.example.app
iap sim shutdown

# Observation (semantic first)
iap tree -i                      # pruned interactive elements (caches [index])
iap tree --top-window            # focus only on topmost Modal/Sheet/Alert window
iap observe -i                   # auto-falls back to full text tree if 0 interactive roles
iap snap --som -o /tmp/som.jpg   # lightweight JPEG + numbered #N boxes
iap state                        # backend tier, screen size, active app, bridge status
iap syslog --process MyApp --last 30s --lines 60

# Interaction
iap open com.apple.Preferences   # launch bundle ID or open deep-link URL
iap click --index 3              # tap cached element [3] (never clobbered by wait/click --label)
iap click --label "General" --wait 5
iap click --label "Confirm" --top-window
iap click --id "search_field"
iap click --xy 200,420
iap type "Japan" --label "Search" --clear
iap swipe up                     # up / down / left / right, or --from X,Y --to X,Y
iap scroll-to --label "About" --click
iap key home                     # home, lock, siri, volume-up, volume-down, enter
iap wait --label "Tokyo" --timeout 10
iap wait --label "Loading" --gone

# Optional #if DEBUG in-app bridge (white-box)
iap bridge ping
iap bridge state
iap bridge route /country -p code=JPN
iap bridge reset
iap bridge call /debug/custom -X POST --body '{"flag":true}'

# Speed multipliers
iap daemon start / status / restart / stop
iap batch -c "open com.apple.Preferences; wait --label General; click --label General"
```
