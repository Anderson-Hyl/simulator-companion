import Foundation
import XCTest

/// One command written by the agent as `cmd-<id>.json` into the driver directory.
struct DriverCommand: Decodable {
    let action: String
    let bundleId: String?
    let label: String?
    let identifier: String?
    let contains: String?
    let index: Int?
    let x: Double?
    let y: Double?
    let direction: String?
    let duration: Double?
    let timeout: Double?
    let delta: Double?
    let text: String?
    let toX: Double?
    let toY: Double?
    let onScreen: Bool?
    let maxSwipes: Int?
}

/// Result written back as `res-<id>.json`.
struct DriverResult: Encodable {
    let ok: Bool
    let message: String
    let file: String?

    static func success(_ message: String, file: String? = nil) -> DriverResult {
        DriverResult(ok: true, message: message, file: file)
    }

    static func failure(_ message: String) -> DriverResult {
        DriverResult(ok: false, message: message, file: nil)
    }
}

/// Long-running UI-test loop: polls the driver directory for command files, runs each against
/// an already running app (attached with `activate()`, never relaunched) and writes a result.
final class Driver {
    private let directory: URL
    private let idleTimeout: TimeInterval
    private var app: XCUIApplication?

    init(defaultDirectory: String) {
        let environment: [String: String] = ProcessInfo.processInfo.environment
        directory = URL(fileURLWithPath: environment["DRIVER_DIR"] ?? defaultDirectory)
        idleTimeout = TimeInterval(environment["DRIVER_IDLE_TIMEOUT"] ?? "") ?? 1800
    }

    func run() throws {
        let fileManager: FileManager = .default
        try fileManager.createDirectory(at: directory, withIntermediateDirectories: true)
        let statusURL = directory.appendingPathComponent("status.txt")
        try "ready \(ProcessInfo.processInfo.processIdentifier)\n".write(to: statusURL, atomically: true, encoding: .utf8)
        defer { try? fileManager.removeItem(at: statusURL) }
        var lastActivity: Date = .init()
        while Date().timeIntervalSince(lastActivity) < idleTimeout {
            let names: [String] = (try? fileManager.contentsOfDirectory(atPath: directory.path)) ?? []
            guard let commandName = names.filter({ $0.hasPrefix("cmd-") && $0.hasSuffix(".json") }).sorted().first else {
                RunLoop.current.run(until: Date(timeIntervalSinceNow: 0.1))
                continue
            }
            let identifier: String = String(commandName.dropFirst("cmd-".count).dropLast(".json".count))
            let commandURL: URL = directory.appendingPathComponent(commandName)
            let result: DriverResult
            let shouldStop: Bool
            do {
                let command: DriverCommand = try JSONDecoder().decode(DriverCommand.self, from: Data(contentsOf: commandURL))
                result = execute(command, identifier: identifier)
                shouldStop = command.action == "stop"
            } catch {
                result = .failure("bad command: \(error)")
                shouldStop = false
            }
            try JSONEncoder().encode(result).write(to: directory.appendingPathComponent("res-\(identifier).json"), options: .atomic)
            try? fileManager.removeItem(at: commandURL)
            lastActivity = Date()
            if shouldStop { break }
        }
    }

    private func execute(_ command: DriverCommand, identifier: String) -> DriverResult {
        if command.action == "activate" {
            guard let bundleId = command.bundleId else { return .failure("bundleId missing") }
            let application: XCUIApplication = .init(bundleIdentifier: bundleId)
            application.activate()
            app = application
            return .success("activated state=\(application.state.rawValue)")
        }
        if command.action == "stop" {
            return .success("stopping")
        }
        guard let app else { return .failure("no app; send activate first") }
        switch command.action {
        case "tree":
            let url: URL = directory.appendingPathComponent("tree-\(identifier).txt")
            do {
                try app.debugDescription.write(to: url, atomically: true, encoding: .utf8)
                return .success("tree written", file: url.path)
            } catch {
                return .failure("tree write failed: \(error)")
            }
        case "screenshot":
            let url: URL = directory.appendingPathComponent("shot-\(identifier).png")
            do {
                try app.screenshot().pngRepresentation.write(to: url)
                return .success("screenshot written", file: url.path)
            } catch {
                return .failure("screenshot write failed: \(error)")
            }
        case "exists":
            guard let query = matches(command, in: app) else { return .success("false") }
            let exists: Bool = query.firstMatch.waitForExistence(timeout: command.timeout ?? 0)
            let visible: Bool = exists && (command.onScreen != true || visibleFrame(in: query, command: command, app: app) != nil)
            return .success(visible ? "true" : "false")
        case "tap":
            if let x = command.x, let y = command.y {
                app.coordinate(withNormalizedOffset: CGVector(dx: x, dy: y)).tap()
                return .success("tapped at \(x),\(y)")
            }
            switch target(command, in: app) {
            case let .visible(frame, swipes):
                center(of: frame, in: app).tap()
                return .success("tapped after \(swipes) swipes frame=\(frame)")
            case let .unavailable(reason):
                return .failure(reason)
            }
        case "longPress":
            let duration: TimeInterval = command.duration ?? 1
            if let x = command.x, let y = command.y {
                app.coordinate(withNormalizedOffset: CGVector(dx: x, dy: y)).press(forDuration: duration)
                return .success("pressed at \(x),\(y)")
            }
            switch target(command, in: app) {
            case let .visible(frame, swipes):
                center(of: frame, in: app).press(forDuration: duration)
                return .success("pressed after \(swipes) swipes frame=\(frame)")
            case let .unavailable(reason):
                return .failure(reason)
            }
        case "reveal":
            guard let query = matches(command, in: app) else { return .failure("no query given") }
            guard command.direction == nil || ["up", "down", "left", "right"].contains(command.direction ?? "") else {
                return .failure("direction must be up, down, left or right")
            }
            guard query.firstMatch.waitForExistence(timeout: command.timeout ?? 5) else { return .failure("element not found") }
            guard let (frame, swipes) = reveal(query, command: command, app: app) else { return .failure("element not revealed") }
            return .success("revealed after \(swipes) swipes frame=\(frame)")
        case "swipe":
            guard swipe(command.direction, in: app) else { return .failure("direction must be up, down, left or right") }
            return .success("swiped")
        case "drag":
            guard let x = command.x, let y = command.y, let toX = command.toX, let toY = command.toY else {
                return .failure("drag needs x, y, toX, toY")
            }
            let start: XCUICoordinate = app.coordinate(withNormalizedOffset: CGVector(dx: x, dy: y))
            let end: XCUICoordinate = app.coordinate(withNormalizedOffset: CGVector(dx: toX, dy: toY))
            start.press(forDuration: command.duration ?? 0.05, thenDragTo: end)
            return .success("dragged")
        case "type":
            guard let text = command.text else { return .failure("text missing") }
            app.typeText(text)
            return .success("typed")
        case "crown":
#if os(watchOS)
            XCUIDevice.shared.rotateDigitalCrown(delta: command.delta ?? 1)
            return .success("crown rotated")
#else
            return .failure("crown is watchOS only")
#endif
        default:
            return .failure("unknown action \(command.action)")
        }
    }

    /// Taps by screen coordinate: `XCUIElement.tap()` re-resolves the element after the tap, and
    /// when the tap navigates away that lookup fails and ends the whole driver run.
    private func center(of frame: CGRect, in app: XCUIApplication) -> XCUICoordinate {
        app.coordinate(withNormalizedOffset: .zero).withOffset(CGVector(dx: frame.midX, dy: frame.midY))
    }

    /// The element frame a tap or long press acts on, or the reason there is none.
    private enum Target {
        case visible(CGRect, swipes: Int)
        case unavailable(String)
    }

    private func target(_ command: DriverCommand, in app: XCUIApplication) -> Target {
        guard let query = matches(command, in: app) else { return .unavailable("no query given") }
        guard query.firstMatch.waitForExistence(timeout: command.timeout ?? 5) else { return .unavailable("element not found") }
        guard let (frame, swipes) = reveal(query, command: command, app: app) else { return .unavailable("element is off screen") }
        return .visible(frame, swipes: swipes)
    }

    /// Scrolls until a match is wholly on screen. A single swipe can be lost while the screen is
    /// still changing, so every swipe is followed by a fresh check rather than assumed to work.
    /// Without an explicit direction it scrolls only vertically, toward a match below or above the
    /// window: a horizontal swipe changes pages or pans a map instead of scrolling.
    private func reveal(_ query: XCUIElementQuery, command: DriverCommand, app: XCUIApplication) -> (CGRect, Int)? {
        let maxSwipes: Int = command.maxSwipes ?? 3
        for swipes in 0...maxSwipes {
            if let frame = visibleFrame(in: query, command: command, app: app) { return (frame, swipes) }
            guard swipes < maxSwipes, let direction = command.direction ?? verticalDirection(toward: query, command: command, app: app) else {
                return nil
            }
            swipe(direction, in: app)
            Thread.sleep(forTimeInterval: 0.6)
        }
        return nil
    }

    private func verticalDirection(toward query: XCUIElementQuery, command: DriverCommand, app: XCUIApplication) -> String? {
        let bounds: CGRect = app.windows.firstMatch.frame
        for frame in frames(in: query, command: command) where bounds.minX < frame.midX && frame.midX < bounds.maxX {
            if frame.maxY > bounds.maxY { return "up" }
            if frame.minY < bounds.minY { return "down" }
        }
        return nil
    }

    /// Accessibility also lists elements scrolled out of view and those on neighbouring pages.
    /// Acting on one hits whatever lies at the screen edge, so a match counts only when it lies
    /// wholly inside the window, or, if it is larger than the window, when its centre does.
    /// With `index`, only that match is considered.
    private func visibleFrame(in query: XCUIElementQuery, command: DriverCommand, app: XCUIApplication) -> CGRect? {
        let bounds: CGRect = app.windows.firstMatch.frame
        return frames(in: query, command: command).first { frame in
            let fits: Bool = frame.width <= bounds.width && frame.height <= bounds.height
            return fits ? bounds.contains(frame) : bounds.contains(CGPoint(x: frame.midX, y: frame.midY))
        }
    }

    private func frames(in query: XCUIElementQuery, command: DriverCommand) -> [CGRect] {
        let candidates: [XCUIElement] = command.index.map { [query.element(boundBy: $0)] } ?? query.allElementsBoundByIndex
        // A snapshot throws for an element that has just gone; reading `frame` records a test failure.
        return candidates.compactMap { try? $0.snapshot().frame }.filter { $0.width > 0 && $0.height > 0 }
    }

    @discardableResult
    private func swipe(_ direction: String?, in app: XCUIApplication) -> Bool {
        switch direction {
        case "up": app.swipeUp()
        case "down": app.swipeDown()
        case "left": app.swipeLeft()
        case "right": app.swipeRight()
        default: return false
        }
        return true
    }

    private func matches(_ command: DriverCommand, in app: XCUIApplication) -> XCUIElementQuery? {
        let predicate: NSPredicate
        if let identifier = command.identifier {
            predicate = NSPredicate(format: "identifier == %@", identifier)
        } else if let label = command.label {
            predicate = NSPredicate(format: "label == %@", label)
        } else if let contains = command.contains {
            predicate = NSPredicate(format: "label CONTAINS %@", contains)
        } else {
            return nil
        }
        return app.descendants(matching: .any).matching(predicate)
    }
}
