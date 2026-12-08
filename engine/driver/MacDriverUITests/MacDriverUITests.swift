import XCTest

final class MacDriverUITests: XCTestCase {
    @MainActor
    func testDrive() throws {
        continueAfterFailure = true
        try Driver(defaultDirectory: "/tmp/simulator-companion-driver/mac").run()
    }
}
