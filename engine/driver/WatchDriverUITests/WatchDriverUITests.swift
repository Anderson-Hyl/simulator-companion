import XCTest

final class WatchDriverUITests: XCTestCase {
    @MainActor
    func testDrive() throws {
        continueAfterFailure = true
        try Driver(defaultDirectory: "/tmp/simulator-companion-driver/watch").run()
    }
}
