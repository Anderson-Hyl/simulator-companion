import SwiftUI

/// Placeholder host required by the macOS UI-test bundle; the driver operates target apps by bundle ID.
@main
struct HostMacApp: App {
    var body: some Scene {
        WindowGroup {
            Text("E2E driver host")
        }
    }
}
