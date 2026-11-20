import XCTest

final class PhoneDriverUITests: XCTestCase {
    func testDrive() throws {
        continueAfterFailure = true
        try Driver(defaultDirectory: "/tmp/simulator-companion-driver/phone").run()
    }
}
