# iOS AI-Friendly Templates

Copy-pasteable templates for equipping a SwiftUI or UIKit project with `#if DEBUG` white-box debugging.

## 1. `AIDebugBridge.swift` (Zero-Dependency `Network.framework` Loopback Server)

Save as `Debug/AIDebugBridge.swift` and start it in your `App.init()` or `AppDelegate.didFinishLaunchingWithOptions` inside `#if DEBUG`.

```swift
#if DEBUG
import Foundation
import Network

/// Lightweight loopback-only HTTP server for AI-assisted debugging (`iap bridge`).
/// Completely stripped from Release builds via `#if DEBUG`.
final class AIDebugBridge {
    static let shared = AIDebugBridge()

    private var listener: NWListener?
    private let queue = DispatchQueue(label: "ai.debug.bridge", qos: .userInitiated)

    /// Hook these closures into your AppState / Router on launch.
    var onState: (() -> [String: Any])?
    var onRoute: ((_ path: String, _ params: [String: String]) -> [String: Any])?
    var onReset: (() -> [String: Any])?

    func start(port: UInt16 = 18282) {
        guard listener == nil else { return }
        guard let nwPort = NWEndpoint.Port(rawValue: port) else { return }

        let params = NWParameters.tcp
        params.allowLocalEndpointReuse = true
        // Bind strictly to loopback (127.0.0.1) so the port is never exposed on LAN/Wi-Fi.
        params.requiredLocalEndpoint = NWEndpoint.hostPort(host: .ipv4(.loopback), port: nwPort)

        do {
            let newListener = try NWListener(using: params)
            newListener.newConnectionHandler = { [weak self] conn in
                self?.handle(connection: conn)
            }
            newListener.start(queue: queue)
            self.listener = newListener
            print("[AIDebugBridge] Listening on http://127.0.0.1:\(port)")
        } catch {
            print("[AIDebugBridge] Failed to start: \(error)")
        }
    }

    private func handle(connection: NWConnection) {
        connection.start(queue: queue)
        connection.receive(minimumIncompleteLength: 1, maximumLength: 65536) { [weak self] data, _, _, _ in
            guard let self, let data, let request = String(data: data, encoding: .utf8) else {
                connection.cancel()
                return
            }
            let (status, payload) = self.dispatch(rawRequest: request)
            let body = (try? JSONSerialization.data(withJSONObject: payload, options: [])) ?? Data("{}".utf8)
            let header = """
            HTTP/1.1 \(status)\r
            Content-Type: application/json; charset=utf-8\r
            Content-Length: \(body.count)\r
            Connection: close\r
            \r
            """
            var response = Data(header.utf8)
            response.append(body)
            connection.send(content: response, completion: .contentProcessed { _ in
                connection.cancel()
            })
        }
    }

    private func dispatch(rawRequest: String) -> (String, [String: Any]) {
        guard let firstLine = rawRequest.split(separator: "\r\n").first else {
            return ("400 Bad Request", ["ok": false, "error": "empty_request"])
        }
        let parts = firstLine.split(separator: " ")
        guard parts.count >= 2 else {
            return ("400 Bad Request", ["ok": false, "error": "malformed_request"])
        }
        let rawTarget = String(parts[1])
        let comps = URLComponents(string: "http://127.0.0.1" + rawTarget)
        let path = comps?.path ?? rawTarget
        var query: [String: String] = [:]
        for item in comps?.queryItems ?? [] {
            query[item.name] = item.value ?? ""
        }

        switch path {
        case "/debug/ping":
            return ("200 OK", [
                "ok": true,
                "bundle_id": Bundle.main.bundleIdentifier ?? "",
                "version": Bundle.main.infoDictionary?["CFBundleShortVersionString"] as? String ?? ""
            ])

        case "/debug/state":
            var snapshot: [String: Any] = ["ok": true]
            DispatchQueue.main.sync {
                if let custom = self.onState?() {
                    for (k, v) in custom { snapshot[k] = v }
                }
            }
            return ("200 OK", snapshot)

        case "/debug/route":
            let target = query["path"] ?? "/"
            var result: [String: Any] = ["ok": true, "routed_to": target]
            DispatchQueue.main.sync {
                if let custom = self.onRoute?(target, query) {
                    for (k, v) in custom { result[k] = v }
                }
            }
            return ("200 OK", result)

        case "/debug/reset":
            var result: [String: Any] = ["ok": true]
            DispatchQueue.main.sync {
                if let custom = self.onReset?() {
                    for (k, v) in custom { result[k] = v }
                }
            }
            return ("200 OK", result)

        default:
            return ("404 Not Found", ["ok": false, "error": "unknown_endpoint", "path": path])
        }
    }
}
#endif
```

## 2. Wiring in SwiftUI `App`

```swift
@main
struct MyApp: App {
    @StateObject private var router = AppRouter()

    init() {
        #if DEBUG
        AIDebugBridge.shared.start(port: 18282)
        #endif
    }

    var body: some Scene {
        WindowGroup {
            RootView()
                .environmentObject(router)
                .onAppear {
                    #if DEBUG
                    AIDebugBridge.shared.onState = { router.debugSnapshot() }
                    AIDebugBridge.shared.onRoute = { path, params in router.navigateDebug(path: path, params: params) }
                    AIDebugBridge.shared.onReset = { router.resetDebug() }
                    #endif
                }
        }
    }
}
```

## 3. `.ai/debug-map.json`

```json
{
  "platform": "ios",
  "bundle_id": "com.example.myapp",
  "scheme": "MyApp",
  "bridge_port": 18282,
  "routes": {
    "/home": "Reset to root list screen",
    "/detail?id=JPN": "Open item detail screen directly",
    "/settings": "Open settings sheet"
  },
  "identifiers": {
    "home.searchField": "Top search bar on Home",
    "detail.title": "Detail screen headline",
    "settings.saveButton": "Save button in Settings"
  }
}
```

## 4. 5-Line `AGENTS.md` Snippet

```markdown
## iOS AI Debugging
- Check `.ai/debug-map.json` before interacting with the UI.
- Prefer `iap bridge route` / `iap bridge state` (port 18282) over multi-step tapping in Debug builds.
- For UI verification on Simulator, run `iap daemon start` then `iap tree -i` / `iap wait`.
- Build for Simulator with ad-hoc signing (`CODE_SIGN_IDENTITY="-" CODE_SIGNING_REQUIRED=NO DEVELOPMENT_TEAM=""`).
- Every new screen must add `.accessibilityIdentifier` and stay strictly inside `#if DEBUG` for debug hooks.
```

## 5. Release Binary Zero-Leakage Audit Script

```bash
#!/usr/bin/env bash
set -euo pipefail

APP_BINARY="${1:?Usage: $0 path/to/Release.app/Executable}"
HITS=$(strings "$APP_BINARY" | grep -E "AIDebugBridge|/debug/route|/debug/state|/debug/reset" || true)

if [ -n "$HITS" ]; then
  echo "FAIL: Debug bridge symbols leaked into Release binary:"
  echo "$HITS"
  exit 1
fi

echo "PASS: 0 debug bridge symbols found in $APP_BINARY"
```
