import SwiftUI

/// Placeholder host required by the UI-test bundle; the driver operates other apps by bundle ID.
@main
struct HostPhoneApp: App {
    var body: some Scene {
        WindowGroup {
            Text("E2E driver host")
        }
    }
}
