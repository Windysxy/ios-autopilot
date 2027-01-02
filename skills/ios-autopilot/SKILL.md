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
| **Testing a third-party or closed-source App on physical iPhone** | `L2` | Tuned WebDriverAgent (WDA) managed via `iap wda start [--port auto]` (auto-cleans stale runners, launches via `pymobiledevice3 developer dvt xcuitest`, forwards port 8100 + MJPEG 9100 via `usbmux`, plus ~60ms persistent `IndigoHID` fast touch when `pymobiledevice3` is installed in the same Python env and `tunneld` is active) |
| **Own Debug build running on a physical iPhone** | `L1` | `#if DEBUG` bridge via `iap bridge` (auto-managed USB `usbmux` forwarding; auto-picks `18283..18299` if `18282` is taken by a Simulator) + Tuned WDA (`8100`) for visual/UI verification |
| **Physical iPhone without WDA / expired 7-day Personal Team cert** | `L3` (automatic fallback) | Zero-signing CoreDevice (`pymobiledevice3`): fast DVT screenshots (~150ms), dynamic resolution mapping, coordinate tap/drag (~61ms), and rootless `--userspace` fallback when `tunneld` is not running |
| **Games / WebViews / custom Canvas with sparse accessibility tree** | `L4` / `S3` | Lightweight compressed JPEG + Set-of-Mark (`iap observe` auto-attaches or `iap snap --som`) |

## 2. Start Every Session with `doctor` + `daemon` (or `batch`)

1. Check environment readiness (read-only):
   ```bash
   iap doctor
   iap devices
   ```
2. Start (or script-check) the local multithreaded Unix-socket daemon when running multiple sequential commands — it keeps `axe serve` (Simulator), tuned WDA HTTP sessions (Physical), and optional low-overhead MJPEG screen streams warm across calls, and enforces optional immutable host guardrails (`--policy <file>`):
   ```bash
   iap daemon status --check || iap daemon start --stream [--policy policy.json]
   ```
   - **Concurrent subagent isolation (`-S / --session <name>`)**: Always pass `-S <name>` (or `--session <name>`) when multiple subagents run concurrently. It isolates the daemon Unix socket, element cache, ref metadata, and recordings per session. Note that `device_lock` (per-UDID write mutex) and WDA sessions remain **shared per UDID**, so concurrent writers on the same UDID serialize safely (`device_busy` on lock timeout) rather than colliding; use separate UDIDs for true parallel UI execution.
   - **Host policy guardrails (`--policy policy.json`)**: Locks `allow_apps`, `readonly_apps`, and `block_labels` (including raw `--xy` reverse element lookup) immutably inside the daemon host at startup. Client CLI flags and `IAP_POLICY*` env vars cannot override or weaken it.
   - **Two-phase `protocol: 2` disconnect protection**: If a mutating command drops after daemon dispatch, `iap` returns `error_code: "uncertain_action_outcome"` with **exit code 2** — **never blindly retry**; inspect current state (`tree` / `snap` / `verify`) before acting again.
   - When `--stream` is active (powered by WDA's forwarded port `9100` on physical iPhones, or bounded polling on Simulators), `iap snap` reads fresh frames directly from memory (`capture_backend="stream_slot"`), `--wait-stable` converges in milliseconds, `--state` Tier-A checks run in `<1ms`, `--guard-ref <frame_id>` prevents stale taps, and `iap record start [--annotate]` tees live frames to MP4 + 0-Token anomaly analysis without stalling the stream.
3. **Prefer `iap batch` for fixed multi-step flows** (launching an app, waiting, tapping, capturing screenshots) to eliminate repeated Agent round-trip latency. `iap batch` reports per-step timings (`elapsed_ms`), collects all generated `screenshots`, supports `wait "Text"` / `wait-gone "Loading"` shorthands, JSON step `"fallbacks"` arrays for selector recovery, and `--verify-app <bundle_id>` for end-of-flow 4-dimensional verification. Safety/guard/policy/state/disconnect errors (`guard_*`, `stale_state_ref`, `blocked_by_*`, `uncertain_action_outcome`, `device_busy`, `wda_wedged`, `coordinate_out_of_bounds`) **hard-abort** immediately without running fallbacks or `--continue-on-error`:
   ```bash
   iap batch -u <UDID> --verify-app com.apple.Preferences -c 'open --cold com.apple.Preferences; wait "General" --timeout 5; click --label General; snap -o /tmp/general.jpg'
   ```

## 3. Agent Speed & Architecture Rules (Real-Device Verified)

Real-device telemetry shows heavy-reasoning model thinking accounts for **76%–83%** of wall-clock automation time (not device latency). Follow these three rules to cut end-to-end duration by ~5×:

1. **Parent-Agent Decision + Fast-Subagent Hand-Eye Loop**:
   - Keep the long-context parent conversation focused on code analysis, test planning, and root-cause debugging.
   - Delegate repetitive UI execution loops (`iap` actions → `tree`/`snap` → visual verification → teardown) to a clean, short-context fast-model subagent (use `flash` tier — NOT overly weak `flash_lite`).
   - Enforce a **3-failure circuit breaker** on delegated subagents: if the exact same step fails **3 times in a row**, stop immediately and report back to the parent agent with the latest `tree`/`snap`/error instead of burning turns. (Real-device benchmark: single-turn thinking drops from ~22s to ~3.6s, ~5× faster end-to-end, with 0 screenshot bloat in the parent context.)
2. **Static Pages Prefer `iap tree -i`, Avoid Unnecessary Screenshots**:
   - On lightweight static pages (~200 nodes), `iap tree -i` completes in ~0.5s and returns text directly in the same turn — eliminating the `snap` + next-turn `read_file` round-trip (each avoided round-trip saves **15–25s**).
   - Take screenshots only on video/live feeds, opaque custom popups/canvases, massive unfiltered lists, or explicit visual QA. When reading screenshots, default to `MediaResolution="low"` and only escalate to `"medium"` for dense small text.
3. **Batch Deterministic Chains Inside ~10s Windows**:
   - Merge fixed navigation, setup, and cleanup sequences into a single `iap batch -c "..."` (or single shell command) controlled within ~10s, capturing at most 1 screenshot at branch/assertion screens to minimize multi-turn round-trips and background async waits.

## 4. Core Operating Rules

1. **Escalation chain — `tree -i` → `tree --max 300` → `snap --som`**:
   - Start with `iap tree -i` (or `iap observe -i`).
   - If `tree -i` returns 0 elements or misses custom UIKit list cells/action sheets (often exposed as `StaticText` or labeled `Group` without `.button` traits), **do NOT jump straight to screenshots** — run `iap tree --max 300` (without `-i`) first!
   - Only fall back to `iap snap --som` when the full non-`-i` tree still lacks the controls you need (games, WebViews, custom Canvas), or when verifying visual styling.
2. **Dynamic video / live-feed / continuous-animation & massive-list pages (WDA anti-hang & cooldown rule)**:
   - On physical devices, calling `iap tree` / `iap observe` or semantic `iap click --label` directly on a playing video feed, continuously animating screen, or unfiltered multi-thousand-row list can trigger WDA `GET /source` 12s timeouts (returning structured `error_code: "wda_wedged"` in `--json` mode / `Error [wda_wedged]: ...` in human mode).
   - Once WDA times out, `iap` enters a short wedge cooldown (`IAP_WDA_COOLDOWN_SEC`, default 15s) where `iap snap` short-circuits directly to fast DVT screenshots (and `snap --som` skips the blocked tree call with a warning) instead of stalling another 12s.
   - Coordinate `iap click --xy` and `iap swipe` use hybrid persistent `IndigoHID` (~60ms, zero SpringBoard switching) on physical devices when `pymobiledevice3` is installed in the same Python environment and `tunneld` is active, falling back to proactive SpringBoard fast-touch mode (opt-out with `IAP_WDA_FAST_INPUT=0`), so they never trigger the first-tap quiescence hang. Filter large lists first, or use `iap snap` + `iap click --xy X,Y --space capture` to navigate to a static screen before calling `iap tree`.
   - WDA automatically recovers from stale 404 sessions and broken keep-alive connections; if WDA is genuinely wedged, pass `iap tree --auto-recover` to restart WDA and retry once, or run `iap wda restart` (which automatically invalidates cached daemon sessions).
3. **Custom modals (`UIModalPresentationCustom`) & multi-window assertions**:
   - On iOS, custom modals and bottom sheets keep the underlying page's views alive in the accessibility tree, while debug builds often add floating FPS/debug `UIWindow` overlays.
   - `--top-window` (`iap tree --top-window`, `iap click --top-window`) automatically skips thin floating debug/HUD overlay windows and `iap click --top-window` falls back to all windows (`top_window_fallback=True`) if the top window has 0 matches. Use `--strict-top-window` when you strictly want to reject clicks outside the frontmost window.
   - To assert a modal/sheet has closed, **always use `iap wait --label/--id "<unique modal control>" --gone`** (or `wait-gone "<unique modal control>"` inside `iap batch`) — never assert that an underlying background button exists (it was already in the tree while the modal was open!).
4. **Launch with environment variables / launch arguments & inspect installed app metadata**:
   - Use `iap open --env '{"MOCK":"1"}' --env-file env.json --arg -AppleLanguages --arg '(zh-Hans)' --restart <bundle_id>` (or `--args-json '["-AppleLanguages","(zh-Hans)"]'`, alias `iap launch`) to cleanly cold-launch with injected environment variables and launch arguments on both physical iOS 17+ (`devicectl`, works on both dev-signed and enterprise `get-task-allow=false` builds; safely performs `terminate -> sleep(1.0) -> launch` without `--terminate-existing`) and Simulators (`simctl` with automatic `SIMCTL_CHILD_` prefix). When both `--env-file` and `--env` are supplied, inline `--env` overrides matching keys; `--arg` appends after `--args-json`.
   - Use `iap app-info <bundle_id> [--key LSApplicationQueriesSchemes]` to inspect version, executable name, Entitlements (`get-task-allow`, `AppIdentifierPrefix`), and Info.plist keys (with 0-based list indices) in <1s without extracting the IPA.
   - Use `iap syslog --bundle-id <bundle_id>` to stream/query logs by bundle ID (automatically resolves `CFBundleExecutable` without manually looking up the process name).
5. **Use `#if DEBUG` Bridge whenever the app exposes one**:
   - Check `iap bridge ping`. If reachable, jump directly to deep screens with `iap bridge route <path>` and assert app state with `iap bridge state` (~10ms).
6. **Coordinate spaces (`--space`), `--state` optimistic concurrency, conditional waits & `--wait-stable`**:
   - **Never pass compressed screenshot pixels as default logical points!** `iap snap` and `iap observe` print a dual-space hint (image px + device logical pt). Whenever coordinates come from a `snap` / `observe` image (such as a `540px` `--preset agent` JPEG), **always pass `--space capture`** on `click --xy`, `type --xy`, or `swipe --from/--to` (use `--space pixels` for native device pixels; default `--space points` is logical points only).
   - **Use `--state <state_id>` to guard actions against UI drift**: `iap tree` and `iap observe` emit `[state=st_...]` (JSON: `state_id`). Pass `--state st_...` to `click`, `type`, or `swipe`: Tier-A validates the pinned memory frame in `<1ms` (zero extra `get_tree()` calls), and Tier-B lazily re-reads the tree only on visual drift to auto-follow small shifts or abort (`stale_state_ref` / `blocked_by_new_window`).
   - For accessibility controls: `iap wait "Tokyo" --timeout 10`, `iap wait --id "done_btn" --timeout 10`, or `iap click --label "Japan" --wait 5`.
   - For visual transitions / animations / opaque views: attach `--wait-stable --out /tmp/after.jpg` directly to `iap click` or `iap swipe` (or call `iap wait --wait-stable [--roi 0,0.1,1,0.8] --max-ms 850 --mad-threshold 1.5 -o /tmp/after.jpg`) so the exact converged final frame is saved with zero redundant capture.
   - For coordinate taps after `iap snap --preset agent`: pass `--space capture --guard-ref <frame_id|path> --on-change-out /tmp/changed.jpg` to `iap click --xy X,Y`. This checks foreground bundle ID + local tap-centered ROI MAD under the per-device write lock (`device_busy` on contention), staying immune to background video motion while blocking stale taps (`error_code: "guard_roi_changed"` / `"guard_fg_app_changed"`, exit 1).
   - For visual regression / flicker / black-white screen checks and visual audit trails during multi-step flows: wrap the flow with `iap record start -o /tmp/flow.mp4 --annotate` ... `iap record stop` (lock-free offline MP4 rendering of tap/swipe trajectories and red blocked-action warning boxes + 0-Token 48×48 grayscale anomaly detection; or analyze any MP4 offline with `iap record analyze /tmp/flow.mp4`).
   - On slow hardware or CI, pass `--slow` (2x timeout) or `--timeout-scale 2.5`.
7. **Mandatory end-of-flow verification gate (`iap verify` / `batch --verify-app`)**:
   - **Never self-certify a flow as passed** based solely on action exit codes!
   - At the end of every workflow, run `iap verify --bundle-id <id> [--since-state st_...]` (or attach `--verify-app <id>` to `iap batch`) to obtain the 4-dimensional completion receipt: (1) UI tree & foreground state, (2) live app process PID, (3) zero new `.ips` crashes / Jetsam OOMs (works on both physical iPhones and Simulators), and (4) visual health check.
8. **Stop-loss & circuit-breaker rule (never loop blindly)**:
   - If the exact same UI action fails **2 times in a row**, STOP retrying blindly and switch to diagnosis (`iap tree --max 300`, `iap snap --som`, `iap syslog --bundle-id <bundle_id>`, `iap crash latest`, or `iap wda restart` / `iap daemon restart`).
   - In delegated fast-subagent loops, **3 failures on the same step triggers an immediate stop** and structured report back to the parent agent.

## 5. Physical WDA Operations & Session Cleanup

1. **Physical WDA prerequisites**:
   - On iPhone: enable `Settings -> Developer -> Enable UI Automation`.
   - On Mac: run `sudo DevToolsSecurity -enable` (otherwise `xcodebuild` hangs 60s with `Timed out while enabling automation mode`).
   - If manually signing WDA with a Wildcard Provisioning Profile, set `PROVISIONING_PROFILE_SPECIFIER` ONLY on the `WebDriverAgentRunner` target — never globally on the `xcodebuild` CLI (or `WebDriverAgentLib` fails with `does not support provisioning profiles`).
   - Prefer `iap wda start` (which cleans stale `WebDriverAgentRunner-Runner` processes, launches via `pymobiledevice3 developer dvt xcuitest`, and forwards port 8100 via `usbmux`) instead of keeping a heavy `xcodebuild` session open.
2. **End-of-session cleanup checklist**:
   - Stop the local daemon: `iap daemon stop`
   - If you started physical WDA or USB port forwarding: `iap wda stop`
   - If you booted a temporary Simulator just for this task: `iap sim shutdown <UDID>` (do NOT shut down a Simulator that was already booted before your session!).

## 6. Common iOS Pitfalls Quick Reference

- **Duplicate URL Scheme conflict**: If two installed apps register the same custom URL scheme, `iap open myapp://...` may open the wrong app; use `iap apps --filter <name>` to verify installed bundles and launch by explicit bundle ID or use `iap bridge route`.
- **Overwrite install signing conflict (`MismatchedApplicationIdentifierEntitlement`)**: Installing a build signed with a different Apple Team over an existing copy fails; uninstall the old copy first before re-installing.
- **Simulator non-ASCII paste limitation**: `iap type` pastes Chinese/Unicode on Simulators via `simctl pbcopy` + `Cmd+V` and verifies the result; if it warns `UNVERIFIED`, enable Simulator menu `I/O -> Keyboard -> Connect Hardware Keyboard` or test with ASCII / physical WDA.
- **Simulator `simctl privacy` supported services & pre-launch order**: Only **10 verified services** work with `iap sim privacy` (`xcrun simctl privacy`): `location`, `location-always`, `photos`, `photos-add`, `microphone`, `contacts`, `calendar`, `reminders`, `motion`, `siri`. Do **NOT** pass `camera` or `notifications` (verified in Xcode 27.2 to fail with `Failed to create TCC authorization record`). Furthermore, `simctl privacy` may terminate a running app process, so **always run `iap sim privacy grant ...` BEFORE `iap open` launches the target app**.
- **Jetsam OOM vs real App Crash**: Leaving several heavy apps resident on a physical iPhone can trigger silent background kills; run `iap crash ls` / `iap crash latest` (supports both physical devices and Simulator `.ips` logs) to distinguish `jetsam_oom` from a real `app_crash`.

## 7. Quick Command Reference

```bash
# Environment, devices & apps
iap doctor
iap devices [--all]
iap apps --filter "Settings" [--user-only]
iap app-info com.example.app [--key LSApplicationQueriesSchemes]
iap prep

# Physical WDA lifecycle (forwards 8100 API + 9100 MJPEG) & crash / verification checks
iap wda start [--port auto|8100] [--mjpeg-port 9100] / restart / stop
iap wda status [--check]   # exits 1 when unreachable with --check
iap crash ls [--limit 20] [--process MyApp]   # physical iPhone & Simulator .ips
iap crash latest [--process MyApp]
iap verify --bundle-id com.example.app [--since-state st_...]

# App lifecycle (alias: `iap launch`)
iap open com.apple.Preferences [--cold] [--restart] [--env '{"API_ENV":"staging"}'] [--env-file env.json]
iap open com.example.app --restart --arg -AppleLanguages --arg '(zh-Hans)'
iap launch com.example.app --restart --args-json '["--reset-state"]' --env '{"MOCK":"1"}'
iap terminate com.apple.Preferences
iap install path/to/App.app

# Simulator helpers (run `sim privacy` BEFORE `iap open`; 10 supported services only — NO camera/notifications)
iap sim boot / shutdown
iap sim privacy grant photos com.example.app      # location, location-always, photos, photos-add, microphone, contacts, calendar, reminders, motion, siri
iap sim container com.example.app

# Observation (tree -i -> tree --max 300 -> snap --som; emits [state=st_...])
iap tree -i
iap tree --max 300
iap tree --top-window
iap tree --auto-recover
iap observe -i [--preset agent]
iap snap --preset agent -o /tmp/agent.jpg
iap snap --som --output /tmp/som.jpg
iap state
iap syslog --bundle-id com.example.app --duration 3 --lines 60
iap syslog --process MyApp --duration 3 --lines 60

# Interaction, coordinate space (--space), --state lock, visual stability & TOCTOU click guard
iap click --index 3 [--state st_...]
iap click --label "General" --wait 5 [--state st_...]
iap click --label "Confirm" --top-window [--strict-top-window]
iap click --id "search_field"
iap click --xy 270,585 --space capture --state st_... --guard-ref /tmp/agent.jpg --on-change-out /tmp/changed.jpg --wait-stable -o /tmp/after.jpg
iap type "Japan" --label "Search" --clear [--state st_...]
iap swipe up [--duration 400] [--state st_...] [--wait-stable -o /tmp/after_swipe.jpg]
iap swipe --from 270,900 --to 270,250 --space capture [--state st_...]
iap scroll-to --label "About" --click
iap key home
iap wait "Tokyo" --timeout 10
iap wait --label "ModalTitle" --gone
iap wait --wait-stable --roi 0,0.1,1,0.8 --max-ms 850 --mad-threshold 1.5 -o /tmp/settled.jpg

# Screen recording, lock-free offline MP4 annotation & 0-Token temporal anomaly analysis
iap record start -o /tmp/flow.mp4 [--max-size 540] [--fps 20] [--annotate]
iap record status
iap record stop [--analyze|--no-analyze]
iap record analyze /tmp/flow.mp4

# Optional #if DEBUG in-app bridge (white-box; auto-forwards USB on physical iPhones)
iap bridge ping / state / reset
iap bridge route /country -p code=JPN
iap bridge call /debug/custom -X POST --body '{"flag":true}'

# Session isolation (-S), daemon host policy (--policy), streams & verified batch
iap -S worker-a daemon start [--stream] [--stream-max-size 540] [--stream-fps 15] [--policy policy.json]
iap daemon stream start / status / stop
iap daemon status [--check]   # exits 1 when stopped with --check
iap daemon restart / reset / stop
iap -S worker-a batch -u <UDID> --verify-app com.apple.Preferences -c 'open --cold com.apple.Preferences; wait "General" --timeout 5; wait-gone "Loading"; click --label General --wait-stable -o /tmp/out.jpg'
```
