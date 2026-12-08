import XCTest

final class PhoneDriverUITests: XCTestCase {
    @MainActor
    func testDrive() throws {
        continueAfterFailure = true
        try Driver(defaultDirectory: "/tmp/simulator-companion-driver/phone").run()
    }
}
