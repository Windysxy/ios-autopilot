# Changelog

All notable changes to `ios-autopilot` (`iap`) will be documented in this file.

## [0.8.0] - 2027-01-02

### Added
- **Multi-session daemon isolation (`-S / --session`) & two-phase `protocol: 2` disconnect protection (`entrypoint.py`, `daemon.py`, `cli.py`, `ui_tree.py`, `vision.py`, `stream.py`)**:
  - Added global `-S / --session <name>` (and `IAP_SESSION`) to isolate daemon sockets (extending the existing 96-byte macOS `AF_UNIX sun_path` fallback), UI element caches, `_STATE_RING`, screenshot metadata, and recording sessions across concurrent agents while keeping physical `device_lock` and WDA state shared per UDID.
  - Upgraded `iap daemon` to a multithreaded `accept()` loop so control RPCs (`ping`, `stream_status`, `invalidate`, `shutdown`) respond in `<1ms` without waiting on `exec_lock`; lock-free `invalidate` pops cached backends immediately and defers `.close()` until active CLI execution finishes.
  - Added `"protocol": 2` two-phase handshake (`MSG_PEEK | MSG_DONTWAIT` client liveness check + `{"phase":"dispatched"}` receipt): if the daemon disconnects after dispatching a mutating command, `entrypoint.py` refuses to replay locally and exits with code `2` and `error_code="uncertain_action_outcome"`.
- **Three-space iOS coordinate contract (`--space [points|capture|pixels]`) (`vision.py`, `actions.py`, `cli.py`)**:
  - `save_ref_meta` now stores `output_size`, `native_pixel_size`, and `screen_size` across all screenshot exits (preserving previously known Retina `native_pixel_size` on downsampled stream frames), and `iap snap` / `iap observe` print an explicit `(540x1174 capture px; device=402x874 pt — use --space capture for image pixel coords)` hint.
  - `click`, `type` (now supporting `--xy`, `--enter`, `--guard-*`, and `--state`), and `swipe` convert coordinates once at Step-0 with strict bounds checks (`coordinate_out_of_bounds`) and `coord_space_warning` when `--guard-ref` is used without an explicit `--space`.
- **Dual-layer `--state <state_id>` optimistic concurrency lock (`models.py`, `ui_tree.py`, `actions.py`, `cli.py`)**:
  - `iap tree` and `iap observe` emit `[state=st_...]` and pin the observation's `FrameData` inside `_STATE_RING[(udid, session)]` so multi-second LLM thinking pauses never lose the reference frame to the 16-frame `FrameSlot` ring.
  - Passing `--state` runs Tier-0 (`<1ms` token check), Tier-A (`<10ms` zero-tree `same_frame` / `full_mad <= 1.0` / `roi_mad <= 8.0` check with orientation-flip guard), and Tier-B lazy structural verification (auto-following small layout shifts within `max(12, round(0.03 * min(w, h)))` pt or aborting on foreground app changes / new modal windows).
- **Intra-window Z-order occlusion pruning & 16x16 blind-spot grid (`ui_tree.py`)**:
  - Added reverse post-order intra-window geometric occlusion pruning (deterministic system opaque roles `Alert`/`Sheet`/`Keyboard`/`NavigationBar`/`TabBar`/`Toolbar` with 2pt inset + strict full-screen pushed-page content-density check that never prunes buttons beneath transparent SwiftUI onboarding overlays).
  - Upgraded blind-spot detection to a 16x16 spatial coverage grid for large `WebView`/`Map`/`MTKView`/`Canvas`/`FlutterView` surfaces (`uncovered_surface_ratio >= 0.45`) plus `unlabeled_icons_only` detection.
- **Physical hybrid `IndigoHID` fast touch, multi-device port allocation & automatic `bridge` USB forwarding (`backends/wda.py`, `backends/coredevice.py`, `wda_manager.py`, `bridge.py`, `diagnostics.py`)**:
  - Added `CoreDeviceHidPool` hosted on a dedicated daemon `asyncio` thread with 4-orientation physical digitizer coordinate inverse transform (activating only when `tunneld` `:49151` is running or in L3 no-WDA mode, and falling back smoothly on `ImportError` when `pymobiledevice3` is installed in an external environment).
  - Tuned WDA `tap` pause (`60ms -> 15ms`), injected `maxTypingFrequency=600` and `accessibilityDeadline=1.5`, and implemented `type_text(..., verify=True)` read-back verification.
  - Added `iap wda start --port auto` multi-device port allocation, automatic physical `usbmux` port forwarding for `iap bridge` (auto-selecting `18283..18299` if `18282` is taken by a Simulator), and `tunneld`/in-process `pymobiledevice3`/AXe capability checks in `iap doctor`.
- **Lock-free offline MP4 trajectory & blocked-action annotation (`annotator.py`, `stream.py`, `actions.py`, `cli.py`)**:
  - Added `iap record start --annotate` tracking exact written MP4 frame indices and action events (both normal and blocked), projecting iOS logical points to MP4 pixel space, and rendering blue/green action rings/arrows and `#EF4444` red blocked badges via Pillow + `ffmpeg` outside `exec_lock` (or inline inside `iap batch` to keep batch JSON intact).
- **Batch structured `fallbacks` & dual-mode hard-abort (`batch.py`, `cli.py`)**:
  - Added structured JSON `fallbacks` for selector retries alongside `_HARD_ABORT_ERROR_CODES` (extracted reliably in both text and JSON modes) that skip remaining fallbacks and override `--continue-on-error` to cancel speculative tail steps.
- **Immutable host guardrails (`policy.py`, `daemon.py`, `actions.py`, `cli.py`)**:
  - Added pure-stdlib frozen `DaemonPolicy` (`iap daemon start --stream --policy policy.json`) enforcing `allow_apps`, `readonly_apps` (blocking `type --enter`, `key enter`, `scroll-to --click`, `terminate`/`sim terminate`, and mutating `bridge` calls), and `block_labels` (including raw `--xy` / `--space capture` bounding-box reverse lookup).
  - Blocked client forwarding/overwriting of `IAP_POLICY*` / `IAP_ALLOW_APPS` / `IAP_READONLY_APPS` / `IAP_BLOCK_LABELS` and guarded `daemon start` / `daemon restart` against policy stripping (`daemon_policy_mismatch`).
- **Simulator `.ips` crash inspection & four-dimensional `iap verify` (`device.py`, `models.py`, `actions.py`, `batch.py`, `cli.py`)**:
  - Unlocked `iap crash ls|latest` on Simulators by scanning `~/Library/Logs/DiagnosticReports/*.ips` strictly scoped to the target Simulator UDID (sharing the real-crash vs Jetsam classifier with physical devices).
  - Added `iap verify --bundle-id <id>` and `iap batch --verify-app <id>` returning a four-dimensional `EvidenceReceipt` (UI foreground + element assertion, cross-PID / `.ips` crash health with cold-start handling, recording visual health, and pass/fail verdict).

### Fixed
- **Static-frame `--wait-stable` & `--guard-ref` false fallback (`stream.py`, `vision.py`, `actions.py`)**: Added `FrameSlot.stream_alive` so live static streams return immediately from memory instead of falling back to slow `backend.screenshot()`, and added a resolution gate so `--preset standard` (`1080px`) bypasses 540px/50%-scaled stream frames.
- **Simulator zero-disk video stream & Xcode 27.2 clipboard reliability (`stream.py`, `backends/simulator.py`)**: Switched Simulator streaming to `axe stream-video --format raw` (with `simctl io ... --type=jpeg -` stdout pipe fallback and Pillow `draft()` 540px downsampling), injected `AXE_NO_TESTMANAGERD_RESTART=1`, upgraded non-ASCII paste and clipboard restore to 3-tier `axe clipboard copy --stdin` -> legacy `axe clipboard` -> `simctl pbcopy`, and resolved Simulator `fg_bundle_id` via cached root `pid -> launchctl list`.
- **Pre-type click block bypass & CLI blocked exit codes (`actions.py`, `cli.py`)**: Fixed `action_type` ignoring blocked `action_click` return values, standardized non-zero `Blocked [<code>]:` handling across all mutating CLI subcommands, and corrected `simctl privacy` documentation to list the 10 verified supported services and pre-launch order.

## [0.7.1] - 2027-01-02

### Fixed
- **Stabilized `stream_tee` unit tests on slower CI runners (`tests/test_v07_stream_and_record.py`)**: Waits for the bounded `maxsize=2` drop-oldest tee sink to drain between synthetic frames instead of relying on fixed sleeps.
- **Automated PyPI publishing on tag pushes (`.github/workflows/publish.yml`)**: Triggers `Publish to PyPI` on `v*` tag pushes in addition to published GitHub Releases, with concurrency serialization and `skip-existing: true`.

## [0.7.0] - 2026-12-31

### Added
- **Screenshot compression presets (`vision.py`, `cli.py`, `actions.py`)**:
  - Added `--preset [standard|fast|agent]` (plus `--max-width` / `--quality` and `IAP_SNAP_PRESET`, `IAP_SNAP_MAX_WIDTH`, `IAP_SNAP_QUALITY` environment variables) to `iap snap` and `iap observe`.
  - Presets map to `standard` (`1080px` / quality `72`), `fast` (`720px` / quality `70`), and `agent` (`540px` / quality `60`), keeping image files small enough for fast vision-model inspection.
- **Background MJPEG screen stream & latest-frame memory slot (`wda_manager.py`, `stream.py`, `daemon.py`, `cli.py`)**:
  - `iap wda start` / `restart` / `status` now also forwards WebDriverAgent's device-side MJPEG (Motion JPEG continuous image stream) port `9100` to localhost (configurable via `--mjpeg-port` or `IAP_WDA_MJPEG_PORT`), and `iap wda stop` terminates both port forwarders cleanly.
  - Added `iap daemon start --stream` and `iap daemon stream start|stop|status` to run a single background reader thread per device (consuming WDA's port `9100` MJPEG stream on physical devices with exponential reconnect backoff, or gentle screenshot polling on Simulators).
  - Incoming frames overwrite a fixed-size latest-frame slot (`FrameSlot`) with a 16-entry `frame_id` cache instead of growing an unbounded queue; `iap snap` reads fresh frames directly from memory (`capture_backend="stream_slot"`) without paying a WDA `/screenshot` HTTP roundtrip.
- **Visual stability wait (`visual_ops.py`, `vision.py`, `actions.py`, `cli.py`)**:
  - Added `--wait-stable`, `--roi <x,y,w,h>`, `--max-ms` (default `850`), `--mad-threshold` (default `1.5`), and `-o/--out` to `iap click`, `iap swipe`, and `iap wait`.
  - Compares consecutive `48x48` grayscale frames using Mean Absolute Difference (MAD, average pixel brightness change `0..255`), cropped to the optional Region of Interest (`--roi`, normalized `0..1` or logical points). When `--out` is passed, saves the exact final converged frame without taking an extra screenshot.
- **Pre-click screen-change guard (`actions.py`, `visual_ops.py`, `cli.py`)**:
  - Added `--guard-ref <frame_id|path>`, `--roi-radius` (default `0.08`), `--guard-threshold` (default `8.0`), `--on-change-out <path>`, and `--guard-app <bundle_id>` to `iap click` to prevent clicking the wrong button if the screen changed between taking a screenshot and executing the click (a Time-of-Check to Time-of-Use, or TOCTOU, race).
  - Checks foreground app bundle ID first (`error_code="guard_fg_app_changed"`), then compares only a small local box around the tap point (`error_code="guard_roi_changed"`), so moving video or tickers elsewhere on the screen do not cause false blocks. When blocked, exits with code `1` and writes the already-captured fresh frame to `--on-change-out` if specified.
- **Screen recording & local temporal anomaly analysis (`stream.py`, `visual_ops.py`, `cli.py`)**:
  - Added `iap record start`, `iap record stop`, `iap record status`, and `iap record analyze <mp4_path>`.
  - When a daemon stream is running, `record start` tees frames into `ffmpeg` via a bounded drop-oldest queue (so encoding never stalls the live stream) while simultaneously running `TemporalAnalyzer` on `48x48` grayscale fingerprints; when no daemon stream is active, falls back to direct MJPEG recording (physical) or `xcrun simctl io recordVideo` (Simulator).
  - `TemporalAnalyzer` and `record analyze` detect scene transitions (rising edges above MAD `8.0`), single-frame flashes, pure black frames (`mean < 12` and `std < 4`), and pure white frames (`mean > 248` and `std < 4`, avoiding false positives on bright UI pages with text) locally without sending video frames to an LLM.
- **Single-device cross-process write mutex (`device_lock.py`, `actions.py`, `cli.py`)**:
  - Protected mutating UI operations (`click`, `type`, `swipe`, `scroll-to`, `key`, `open`, `terminate`) with a re-entrant `fcntl.flock` write lock per device UDID (`IAP_LOCK_TIMEOUT`, default `10.0s`), returning structured `error_code="device_busy"` on timeout instead of interleaving taps from concurrent processes.
- **Batch & daemon forwarding (`batch.py`, `daemon.py`)**:
  - Added snake_case step aliases in `iap batch` for all new v0.7.0 options, forwarded all new `IAP_*` environment variables into `iap daemon`, exposed active `streams` and `recordings` in `iap daemon status`, and ensured daemon shutdown stops all active streams and recordings cleanly.

## [0.6.0] - 2026-12-31

### Fixed (Physical WDA Stability & Daemon Cache Consistency)
- **Automatic WDA session recovery on stale sessions and dropped connections (`backends/wda.py`, `daemon.py`, `wda_manager.py`)**:
  - `WDABackend._request()` now detects expired/missing WDA sessions (`404` / `500` `"Session does not exist"` while leaving normal `no such element` 404s untouched) and dead HTTP keep-alive connections (`RemoteDisconnected`), rebuilds the WDA session once, and replays the request without burning the caller's retry budget.
  - Added an `invalidate` Unix-socket command to `iap daemon` (`notify_daemon_invalidate(udid)`), called automatically by `wda start`, `wda stop`, and `wda restart` so the daemon never reuses a dead WDA connection.
- **More reliable `iap wda stop` / `start` / `restart` (`wda_manager.py`, `cli.py`)**:
  - `wda_stop()` catches `pymobiledevice3 developer dvt pkill` timeouts/failures and falls back to locating and terminating `WebDriverAgentRunner` processes via `xcrun devicectl`, waits for local helper PIDs to exit (sending `SIGKILL` if they refuse to exit), and reports `device_pkill_ok` and `devicectl_terminated_pids`.
  - `wda_restart()` calls `wda_stop()` only once (`skip_stop=True` on `wda_start()`), avoiding races with a lingering port forwarder; `wda_start()` now fails fast and cleans up if the `usbmux forward` process exits early.
- **WDA wedge cooldown and `iap tree --auto-recover` (`backends/wda.py`, `actions.py`, `cli.py`)**:
  - When WDA `GET /source` or `GET /screenshot` times out on video or heavy-animation screens, `WDABackend` raises a structured `BackendError(code="wda_wedged")` and enters a short cooldown (`IAP_WDA_COOLDOWN_SEC`, default 15s). During cooldown, `screenshot()` skips WDA HTTP and goes directly to the faster DVT screenshot fallback (`screenshot_reason="wda_cooldown"`), and `iap snap --som` skips the wedged tree lookup with a clear warning.
  - Added `iap tree --auto-recover` on physical devices to restart WDA, clear the cached backend, and retry the tree lookup once when WDA is wedged.

### Added (Launch Arguments, Bundle-ID Syslog, Health Checks & Batch Ergonomics)
- **Launch arguments and `--env-file` in `iap open` / `iap launch` (`device.py`, `backends/`, `actions.py`, `cli.py`)**:
  - Added repeatable `--arg <value>`, `--args-json '<json array>'`, and `--env-file <path>` (inline `--env` overrides matching keys from `--env-file`; `--arg` appends after `--args-json`).
  - Forwards launch arguments via `xcrun devicectl device process launch ... -- <args...>` on physical iOS 17+ devices (refusing silent fallback to DVT when launch arguments are provided) and `xcrun simctl launch` on Simulators; rejects launch arguments for URL targets.
- **`iap syslog --bundle-id <bundle_id>` and `Executable` in `iap app-info` (`device.py`, `actions.py`, `cli.py`)**:
  - Resolves `CFBundleExecutable` automatically on both Simulators (`Info.plist` / `simctl listapps`) and physical devices (`pymobiledevice3 apps list` / `devicectl`), so you no longer need to look up a binary's process name manually before filtering logs.
  - `iap app-info` now displays the resolved `Executable` name.
- **Scriptable `--check` exit codes for `daemon status` and `wda status` (`cli.py`)**:
  - Added `--check` to `iap daemon status` and `iap wda status`, returning exit code `1` when stopped or unreachable (including when invoked through `iap daemon`), and clarified stopped/unreachable text so it never contains `"running"`.
- **CLI and `iap batch` ergonomics (`cli.py`, `batch.py`, `README.md`, `skills/ios-autopilot/SKILL.md`)**:
  - Added positional target shorthand for `iap wait "<label>"`, `wait-for` / `wait-gone` shorthands in `iap batch`, `--duration` alias for `iap swipe`, `--output` alias for `iap snap`, and helpful hints for common mistyped options (`--bundle`, `--args`, `--env-path`, `--timeout-ms`).
  - `iap batch` now reports per-step and total `elapsed_ms`, collects `screenshots` paths produced by `snap` and `observe` steps, and supports `args`, `args_json`, `arg`, `env_file`, and `wait` fields in JSON step objects.

## [0.5.0] - 2026-12-28

### Fixed (P0 — Real-Device Reliability & Exit-Code Accuracy)
- **Stopped `iap daemon` and `iap batch` from swallowing non-zero exit codes (`daemon.py`, `batch.py`)**:
  - Click 8.x returns the integer exit code from `cli.main(..., standalone_mode=False)` instead of raising `click.exceptions.Exit`. Both `_execute_cli_argv()` and `run_batch()` now inspect the integer return value so daemon invocations propagate real non-zero exit codes (breaking shell `&&` chains properly) and `iap batch` fails fast with populated error details.
- **Fixed `--top-window` on apps with floating debug/FPS `UIWindow` overlays (`ui_tree.py`, `actions.py`, `cli.py`)**:
  - `_finalize_elements()` now inspects per-window frame area, interactive count, and element coverage to skip thin floating debug/HUD/status-bar overlay windows while preserving real Alerts, Sheets, and Modals.
  - `action_click(..., top_window=True)` automatically falls back to all-window matching when a multi-window top-window lookup finds 0 matches (tagging `top_window_fallback=True` in JSON/text output); added `--strict-top-window` to enforce strict single-window isolation when needed.
- **Fixed `scroll-to --click` off-screen cached cell matches and safe-area edge taps (`actions.py`)**:
  - Filters out off-screen/preloaded `UITableView`/`UICollectionView` cells whose centers lie outside the visible viewport before matching.
  - When `--click` hits an element near the top status bar/notch (`y < 90pt`) or bottom safe area (`y > screen_h - 90pt`), automatically performs a gentle centering swipe, re-reads fresh coordinates, and taps safely (reporting `safe_area_nudge=True`).

### Added (P1 / P2 — Env Launch, Fast App Metadata & Ergonomics)
- **`iap open --env '<json>' --restart` (`device.py`, `backends/`, `actions.py`, `cli.py`)**:
  - Injects launch environment variables on physical iOS 17+ devices via `xcrun devicectl device process launch --environment-variables '<json>'` (works on both dev-signed and enterprise `get-task-allow=false` builds) and on Simulators via `xcrun simctl launch` with automatic `SIMCTL_CHILD_` env prefixing.
  - `--restart` is unified across `WDABackend` and `CoreDeviceBackend` as `terminate → sleep(1.0) → devicectl launch` to avoid intermittent `CoreDeviceError 10004` caused by `devicectl --terminate-existing`.
- **`iap app-info <bundle_id> [--key <Info.plist key>]` (`device.py`, `actions.py`, `cli.py`)**:
  - Wraps `pymobiledevice3 apps list --udid <udid> -t User` (<1s on physical devices, with `NO_COLOR=1` + ANSI stripping for `pymobiledevice3` v11 compatibility and auto-fallback to `-t Any` for system apps; reads Simulator `.app/Info.plist` + `codesign` entitlements locally).
  - Displays version/build, `get-task-allow`, `AppIdentifierPrefix`, Entitlements, and requested Info.plist keys (with 0-based indices for lists such as `LSApplicationQueriesSchemes`).
- **Lightweight ergonomics & large-list timeout hint (`cli.py`, `actions.py`, `backends/wda.py`)**:
  - Added `iap launch` as a first-class alias for `iap open` plus `Did you mean '...'?` hints for common command typos.
  - Enriched WDA `GET /source` 12s timeout errors during `action_click` / `get_tree` with an explicit hint for massive unfiltered lists and video streams (`超大列表或视频流请先筛选或改用 --xy`).
- **Agent Skill speed guidelines (`skills/ios-autopilot/SKILL.md`)**:
  - Documented the real-device-verified parent-decision + fast-subagent (`flash` tier) loop with 3-failure circuit breaker, static-page `iap tree -i` preference (low-res default when screenshots are needed), and ~10s deterministic batching rules.

## [0.4.0] - 2026-12-12

### Performance & Physical-Device WDA Resilience
- **Eliminated ~1.0–1.2s per-command device discovery overhead (`device.py`, `batch.py`, `entrypoint.py`, `daemon.py`)**:
  - Added an in-process TTL cache (`IAP_DEVICE_CACHE_TTL_SEC=30`) to `resolve_device()`, automatically invalidated on `sim_boot`/`sim_shutdown`/connection errors and bypassed by `iap devices` & `iap doctor`.
  - Added UDID-format fast-paths: physical UDIDs (`8-16` / 40-char hex) query only `list_physical_devices()` (skipping `xcrun simctl` ~1,038ms completely); simulator UUIDs (`8-4-4-4-12`) query `list_simulators()` first.
  - Scoped a single pre-resolved `DeviceInfo` across all steps in `iap batch` instead of re-resolving per step.
  - Fixed `entrypoint.py` so `iap batch -c "..."` and `iap batch -f script.txt` forward to `iap daemon` even in non-TTY agent subprocesses (only bypassing daemon when actually reading from stdin).
  - Forwarded all `IAP_*` runtime tuning env vars (`IAP_WDA_FAST_INPUT`, `IAP_WDA_TREE_TIMEOUT`, `IAP_WDA_INPUT_TIMEOUT`, `IAP_WDA_SCREENSHOT_TIMEOUT`, `IAP_PMD3_TUNNEL`, etc.) into `iap daemon`.
- **Proactive SpringBoard fast-touch default & screen-size anti-hang (`backends/wda.py`)**:
  - On physical devices, pure coordinate `tap()` and `swipe()` now proactively switch to `com.apple.springboard` by default (opt-out with `IAP_WDA_FAST_INPUT=0`), eliminating first-timeout WDA main-thread wedging on video/animated pages and cutting static tap latency by ~23%; `get_tree()`, `open_app(url)`, and `type_text()` automatically restore `"auto"`.
  - Initial `_apply_speed_settings()` resets `defaultActiveApplication` to `"auto"` so newly attached clients never inherit a stale session mode.
  - Increased W3C pointer `tap` pause from `40ms` to `60ms` for reliable touch landing on heavy video frames.
  - `get_screen_size()` on physical devices now runs in `springboard` mode with a 5s single-attempt timeout and safe fallback so `iap state` / `iap swipe <dir>` never hang on video screens.
- **Faster WDA `type_text(..., clear=True)` (`backends/wda.py`)**:
  - Attempts WDA native active-element clear (`GET /element/active` → `POST /element/{id}/clear`) first, falling back to 40 backspaces only if unavailable (~600–900ms faster).
- **Honest total `elapsed_ms` on semantic `click` (`actions.py`)**:
  - `action_click()` now reports true end-to-end duration in `elapsed_ms` while preserving `tree_elapsed_ms` and `tap_elapsed_ms` breakdown fields.

## [0.3.0] - 2026-12-12

### Added
- **Physical WDA lifecycle manager (`iap wda start / status / restart / stop`)**: Auto-discovers installed `WebDriverAgentRunner` `.xctrunner` bundles, cleans stale `WebDriverAgentRunner-Runner` processes, launches WDA via `pymobiledevice3 developer dvt xcuitest`, and manages `pymobiledevice3 usbmux forward` port forwarding.
- **Cross-platform app lifecycle**: Added unified `iap terminate <bundle_id>` (Simulator + Physical) and `iap open --cold <bundle_id>` for clean cold launches.
- **Physical crash & Jetsam OOM inspection (`iap crash ls / latest`)**: Wraps `pymobiledevice3 crash` and classifies real `app_crash` vs `jetsam_oom` reports with concise exception summaries.
- **`iap daemon reset`** alias for `iap daemon restart`.

### Fixed & Improved
- **WDA quiescence anti-hang mode management (`backends/wda.py`)**: Tracks `defaultActiveApplication` (`auto` vs `com.apple.springboard`). Automatically switches to `com.apple.springboard` on coordinate/keyboard timeouts (e.g. video playback or looping animations, or proactively with `IAP_WDA_FAST_INPUT=1`) and restores `auto` before `get_tree()` and `open_app(url)`.
- **WDA main-thread block protection & DVT screenshot fallback**: `get_tree()` now uses a shorter single-attempt timeout (`IAP_WDA_TREE_TIMEOUT=12s`, avoiding blind 60s retries); `WDABackend.screenshot()` automatically falls back to `pymobiledevice3 developer dvt screenshot` when WDA `/screenshot` times out.
- **Physical `install` error attribution**: `physical_install()` now preserves `devicectl` stderr and diagnoses common causes (team signing mismatch `MismatchedApplicationIdentifierEntitlement`, locked device, untrusted developer cert) instead of swallowing them.
- **Physical `syslog` live streaming**: Replaced `syslog collect` (`.logarchive`) with bounded live streaming via `pymobiledevice3 syslog live` (`--duration`, `--process`, `--lines`).
- **Dynamic CoreDevice resolution & rootless tunnel fallback**: `CoreDeviceBackend` now infers real Retina logical dimensions instead of hardcoding `(414, 896)` and automatically falls back from `--tunnel` to rootless `--userspace --udid` when `tunneld` is not running.
- **Element cache mode metadata**: Records `mode` (`interactive` / `full` / `top_window` / `som`) alongside `cached_at` for clearer `--index` diagnostics.
- **Comprehensive `skills/ios-autopilot/SKILL.md` playbook upgrade**: Added multi-device `-u <UDID>` warnings, `tree -i` → `tree --max 300` → `snap --som` escalation chain, video/animation page rules, `UIModalPresentationCustom` `--gone` assertion rules, physical WDA cleanup checklist, `iap batch` guidance, 2-failure stop-loss rule, and common iOS pitfalls quick reference.

## [0.2.0] - 2026-12-11

### Fixed (P0 — Real-World UIKit & iOS 26 Simulator Reliability)
- **Eliminated 120-element truncation in `click`, `scroll-to`, and `wait`**: Internal tree lookups now scan with `max_elements=0` so bottom TabBars and sheets in large UIKit apps are never silently missed; `iap tree` now explicitly reports `truncated: showing N of M` when truncated.
- **Pruned pure-layout container noise**: Filtered out non-interactive `Group`/`Other` wrapper nodes that only carry auto-generated `AXUniqueId` and have children (override with `--include-containers`).
- **Avoided false `opaque_ui_surface` on `tree -i` / `observe -i`**: When `-i` finds 0 interactive roles on custom UIKit lists/sheets that still expose visible `StaticText` nodes, `tree -i` now emits `no_interactive_roles` instead of `opaque_ui_surface`, and `observe -i` automatically falls back to the compact text tree instead of taking an unnecessary screenshot.
- **Verified non-ASCII Simulator paste (`simctl pbcopy` + Cmd+V)**: `iap type` now verifies post-paste field state by default (with an `axe clipboard` fallback and clear hardware-keyboard warning instead of silent success; disable with `--no-verify`).

### Improved (P1 — Long-Session Stability, Multi-Window & Cache Isolation)
- **`axe serve` session resilience**: Added automatic 1-time retry + process recycle on transient `DTUHID initial guest barrier timed out` errors, proactive `axe serve` rotation on sustained HID calls (`IAP_AXE_ROTATE_CALLS=15`) or latency drift (`IAP_AXE_SLOW_MS=2200`), and a new `iap daemon restart` subcommand.
- **Multi-window / Modal occlusion awareness**: Added `window_index` tracking, `--top-window` filtering for `tree`/`observe`/`click`, explicit hidden/alpha=0 node filtering, frontmost-window match prioritization, and `matched N (picked #k)` output when multiple controls match.
- **Isolated `--index` element cache**: `click --label/--id`, `scroll-to`, and `wait` no longer overwrite the user's explicit `tree`/`observe` index cache; `click --index` echoes the resolved `role + label` and warns when the cache is older than 30s (`IAP_CACHE_STALE_SEC`).

### Added (P2 — Physical Preflight Diagnostics & CLI Ergonomics)
- **Enhanced physical `iap doctor` checks**: Added read-only `DevToolsSecurity -status` and `pymobiledevice3 remote tunneld` (`127.0.0.1:49151`) probes with explicit `Enable UI Automation` and `tunneld` remediation hints; documented WDA Wildcard Provisioning Profile target-only signing in `skills/ios-autopilot/SKILL.md`.
- **CLI quality-of-life upgrades**:
  - `iap apps [--filter ...] [--user-only]` unifying `simctl listapps` and `devicectl device info apps`.
  - `iap snap -o / --out` short flag alias.
  - `iap syslog --process <Name>` predicate shorthand.
  - `iap devices` now annotates the auto-selected `(default)` target.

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
