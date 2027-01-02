---
name: ios-ai-friendly
description: Engineering playbook and Debug-only scaffolding skill for making SwiftUI / UIKit iOS apps AI-Friendly (AI-Native Testability). Use when initializing AI debugging infrastructure in an iOS project, adding new SwiftUI views / UIKit view controllers or interactive controls, setting up fast Simulator ad-hoc builds, integrating Xcode `mcpbridge`, or auditing that Debug routes and HTTP bridges never leak into Release builds.
---

# iOS AI-Friendly Engineering Playbook

When you own the source code of an iOS app, pairing `ios-autopilot` (`iap`) with lightweight `#if DEBUG` testability hooks makes AI debugging **18x–80x faster** than black-box UI clicking while keeping Release binaries 100% clean.

Read `references/templates.md` for copy-pasteable Swift (`Network.framework`), `debug-map.json`, `AGENTS.md`, and Release audit scripts.

## 1. Strict Release Isolation (Non-Negotiable)

All AI debugging code MUST be excluded from Release builds:
- Wrap every bridge server, route handler, and mock-data hook inside `#if DEBUG ... #endif` (or place them in a Debug-only local Swift Package target).
- Listen strictly on loopback `127.0.0.1` (default port `18282`), NEVER on `0.0.0.0`.
- Never require third-party networking libraries — use Apple's built-in `Network.framework` (`NWListener`).
- Verify zero leakage before every Release archive:
  ```bash
  strings path/to/Release.app/YourApp | grep -E "AIDebugBridge|/debug/route|/debug/state"
  # Must return 0 matches
  ```

## 2. The Four Pillars of an AI-Friendly iOS App

### Pillar A: `#if DEBUG` Loopback HTTP Bridge (`AIDebugBridge`)
Expose 4 minimal JSON endpoints on `127.0.0.1:18282`:
- `GET /debug/ping` — returns `{"ok": true, "app": "...", "version": "..."}`
- `GET /debug/state` — returns current route, key ViewModel state, error banners, and loaded item counts (~9ms on Simulator, ~12ms over USB forwarding on physical iPhone).
- `POST /debug/route?path=<route>&...` — mutates your `NavigationPath` / coordinator directly to jump straight to any screen without clicking through onboarding or menus.
- `POST /debug/reset` — resets navigation stack / ephemeral state between test runs.

On **iOS Simulator**, the app shares the Mac's `127.0.0.1` directly — `iap bridge state` works immediately with zero port forwarding!
On a **physical iPhone**, `iap bridge` **automatically creates and reuses USB port forwarding (`usbmux`)** — you do **not** need to run `pymobiledevice3 usbmux forward 18282 18282` manually when using `iap bridge`. If local port `18282` is already occupied (for example, by a Simulator app running on the same Mac), `iap bridge` automatically allocates a free local port in `18283..18299` for the physical device forward. (Manual `pymobiledevice3 usbmux forward 18282 18282` is only needed if you want to hit `http://127.0.0.1:18282` directly with `curl` outside `iap`.)

### Pillar B: Stable `accessibilityIdentifier` Naming
Every key interactive control and state label should carry a stable, semantic identifier that never breaks across locales:
- **SwiftUI**: `.accessibilityIdentifier("countries.searchField")`, `.accessibilityIdentifier("country.detail.capital")`
- **UIKit**: `button.accessibilityIdentifier = "checkout.submitButton"`
- Naming convention: `<screen>.<component>.<role>` (lowercase dot or snake_case).

### Pillar C: `debug-map.json` + 5-Line `AGENTS.md`
Keep a small `.ai/debug-map.json` in the repo root listing:
- `bundle_id`, `scheme`, `bridge_port`
- Known `/debug/route` targets and query params
- Key `accessibilityIdentifier`s per screen

Reference it in 5 lines inside `AGENTS.md` so any AI coding agent discovers the shortcuts on turn 1 without grepping the entire codebase.

### Pillar D: Fast Simulator Builds & Xcode `mcpbridge`
1. **Simulator ad-hoc signing for apps with App Groups / entitlements**:
   - Passing `CODE_SIGNING_ALLOWED=NO` builds the binary, but apps using App Groups or Keychain entitlements crash immediately on Simulator launch with `SIGTRAP`.
   - Instead, use **ad-hoc signing** (requires no Apple Developer account or certificate):
     ```bash
     xcodebuild build \
       -scheme YourScheme \
       -destination "platform=iOS Simulator,id=<SIM_UDID>" \
       CODE_SIGN_IDENTITY="-" \
       CODE_SIGNING_REQUIRED=NO \
       DEVELOPMENT_TEAM=""
     ```
2. **Pre-grant Simulator permissions BEFORE launching the app** to skip system alert popups:
   - **Pre-launch execution order rule**: `xcrun simctl privacy` may terminate a running app process, so ALWAYS run `iap sim privacy grant ...` **before** `iap open` launches the target app.
   - **Verified supported services (10 only)**: `location`, `location-always`, `photos`, `photos-add`, `microphone`, `contacts`, `calendar`, `reminders`, `motion`, `siri`.
   - **Unsupported services**: Do **not** rely on `simctl privacy grant camera` or `grant notifications` — both are verified in Xcode 27.2 to fail with `Failed to create TCC authorization record`.
   ```bash
   # Run BEFORE `iap open com.example.yourapp`
   iap sim privacy grant photos com.example.yourapp
   iap sim privacy grant location com.example.yourapp
   iap open com.example.yourapp
   ```
3. **Xcode 26.3+ / 27 `mcpbridge`**:
   - If `xcrun --find mcpbridge` succeeds (`iap doctor` checks this automatically), connect your AI IDE to `xcrun mcpbridge` for incremental builds, exact compiler diagnostics, XCTest runs, and SwiftUI preview checks while `iap` handles runtime interaction and state verification.

## 3. When Adding Any New Screen or Feature

Follow this checklist whenever creating a new View / ViewController:
1. Add `.accessibilityIdentifier(...)` to primary buttons, text fields, toggles, and assertion labels.
2. Register the new screen in `AIDebugBridge` `/debug/route` and expose its essential summary fields in `/debug/state` (inside `#if DEBUG`).
3. Update `.ai/debug-map.json` with the new route and identifiers.
4. Verify in Simulator with `iap daemon start`, `iap bridge route ...`, `iap tree -i`, and `iap verify --bundle-id <your_bundle_id>`.
