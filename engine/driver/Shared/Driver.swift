import CryptoKit
import Foundation
import XCTest

/// One command written by the agent as `cmd-<id>.json` into the driver directory.
struct DriverCommand: Decodable {
    let action: String
    let requireUniqueHittable: Bool?
    let coverTree: String?
    let coverScope: CoverScope?
    let role: String?
    let tabContainer: String?
    let bundleId: String?
    let label: String?
    let title: String?
    let identifier: String?
    let contains: String?
    let index: Int?
    let x: Double?
    let y: Double?
    let direction: String?
    let duration: Double?
    let timeout: Double?
    let delta: Double?
    let deltaX: Double?
    let deltaY: Double?
    let text: String?
    let key: String?
    let modifiers: [String]?
    let toX: Double?
    let toY: Double?
    let onScreen: Bool?
    let maxSwipes: Int?
    let orientation: String?
}

struct CoverScope: Decodable {
    let role: String
    let identifier: String?
    let label: String?
    let title: String?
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
@MainActor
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
                guard let png = captureScreenshot(of: app), !png.isEmpty else {
                    return .failure("target screenshot unavailable")
                }
                try png.write(to: url)
                return .success("screenshot written", file: url.path)
            } catch {
                return .failure("screenshot write failed: \(error)")
            }
        case "exists":
            guard let query = matches(command, in: app) else { return .success("false") }
            let exists: Bool = query.firstMatch.waitForExistence(timeout: command.timeout ?? 0)
            let visible: Bool = exists && (command.onScreen != true || visibleFrame(in: query, command: command, app: app) != nil)
            return .success(visible ? "true" : "false")
        case "dismissCover":
            return dismissCover(command, in: app)
        case "tap", "click":
            if command.requireUniqueHittable == true {
                guard let query = matches(command, in: app) else { return .failure("unsupported navigation selector") }
                let controls = query.allElementsBoundByIndex.filter {
                    $0.isHittable && $0.isEnabled && (command.tabContainer == nil || !$0.isSelected)
                }
                guard controls.count == 1, let control = controls.first else {
                    return .failure("navigation selector matched \(controls.count) hittable controls")
                }
#if os(macOS)
                control.click()
#else
                control.tap()
#endif
                return .success("used verified navigation control")
            }
            if let x = command.x, let y = command.y {
                performClick(at: normalizedCoordinate(x: x, y: y, in: app))
                return .success("tapped at \(x),\(y)")
            }
            switch target(command, in: app) {
            case let .visible(frame, swipes):
                performClick(at: center(of: frame, in: app))
                return .success("tapped after \(swipes) swipes frame=\(frame)")
            case let .unavailable(reason):
                return .failure(reason)
            }
        case "doubleTap", "doubleClick":
            if let x = command.x, let y = command.y {
                performDoubleClick(at: normalizedCoordinate(x: x, y: y, in: app))
                return .success("double-tapped at \(x),\(y)")
            }
            switch target(command, in: app) {
            case let .visible(frame, swipes):
                performDoubleClick(at: center(of: frame, in: app))
                return .success("double-tapped after \(swipes) swipes frame=\(frame)")
            case let .unavailable(reason):
                return .failure(reason)
            }
        case "rightClick":
#if os(macOS)
            if let x = command.x, let y = command.y {
                normalizedCoordinate(x: x, y: y, in: app).rightClick()
                return .success("right-clicked at \(x),\(y)")
            }
            switch target(command, in: app) {
            case let .visible(frame, swipes):
                center(of: frame, in: app).rightClick()
                return .success("right-clicked after \(swipes) swipes frame=\(frame)")
            case let .unavailable(reason):
                return .failure(reason)
            }
#else
            return .failure("rightClick is macOS only")
#endif
        case "longPress":
            let duration: TimeInterval = command.duration ?? 1
            if let x = command.x, let y = command.y {
                performPress(at: normalizedCoordinate(x: x, y: y, in: app), duration: duration)
                return .success("pressed at \(x),\(y)")
            }
            switch target(command, in: app) {
            case let .visible(frame, swipes):
                performPress(at: center(of: frame, in: app), duration: duration)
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
        case "scroll":
#if os(macOS)
            let coord: XCUICoordinate = normalizedCoordinate(x: command.x ?? 0.5, y: command.y ?? 0.5, in: app)
            coord.scroll(byDeltaX: CGFloat(command.deltaX ?? 0), deltaY: CGFloat(command.deltaY ?? -160))
            return .success("scrolled")
#else
            return .failure("scroll is macOS only; use swipe or reveal")
#endif
        case "drag":
            guard let x = command.x, let y = command.y, let toX = command.toX, let toY = command.toY else {
                return .failure("drag needs x, y, toX, toY")
            }
            let start: XCUICoordinate = normalizedCoordinate(x: x, y: y, in: app)
            let end: XCUICoordinate = normalizedCoordinate(x: toX, y: toY, in: app)
            let duration: TimeInterval = command.duration ?? 0.05
#if os(macOS)
            start.click(forDuration: duration, thenDragTo: end)
#else
            start.press(forDuration: duration, thenDragTo: end)
#endif
            return .success("dragged")
        case "type":
            guard let text = command.text else { return .failure("text missing") }
            app.typeText(text)
            return .success("typed")
        case "key":
#if os(watchOS)
            return .failure("key is not supported on watchOS")
#else
            guard let rawKey = command.key, !rawKey.isEmpty else { return .failure("key missing") }
            let resolved: String = resolveKey(rawKey)
            let flags: XCUIElement.KeyModifierFlags = resolveModifiers(command.modifiers ?? [])
            app.typeKey(resolved, modifierFlags: flags)
            return .success("typed key")
#endif
        case "crown":
#if os(watchOS)
            XCUIDevice.shared.rotateDigitalCrown(delta: command.delta ?? 1)
            return .success("crown rotated")
#else
            return .failure("crown is watchOS only")
#endif
        case "orientation":
#if os(iOS)
            guard let raw = command.orientation else { return .failure("orientation missing") }
            let resolved: UIDeviceOrientation
            switch raw.lowercased() {
            case "portrait": resolved = .portrait
            case "portraitupsidedown": resolved = .portraitUpsideDown
            case "landscapeleft", "landscape": resolved = .landscapeLeft
            case "landscaperight": resolved = .landscapeRight
            default: return .failure("unknown orientation \(raw)")
            }
            XCUIDevice.shared.orientation = resolved
            return .success("orientation=\(raw)")
#else
            return .failure("orientation is iOS/iPadOS only")
#endif
        default:
            return .failure("unknown action \(command.action)")
        }
    }

    private func captureScreenshot(of app: XCUIApplication) -> Data? {
#if os(macOS)
        let (window, bounds) = activeWindow(in: app)
        guard window.elementType == .window, bounds.width > 1, bounds.height > 1 else { return nil }
        return window.screenshot().pngRepresentation
#else
        return app.screenshot().pngRepresentation
#endif
    }

    /// Returns the frontmost non-trivial window and its screen-space bounds.
    /// Avoiding 0x0 helper/status windows keeps macOS visibility and coordinate math accurate.
    private func activeWindow(in app: XCUIApplication) -> (element: XCUIElement, bounds: CGRect) {
        for window in app.windows.allElementsBoundByIndex {
            if let frame = try? window.snapshot().frame, frame.width > 1, frame.height > 1 {
                return (window, frame)
            }
        }
        let first: XCUIElement = app.windows.firstMatch
        if let frame = try? first.snapshot().frame, frame.width > 1, frame.height > 1 {
            return (first, frame)
        }
        return (app, (try? app.snapshot().frame) ?? .zero)
    }

    private func normalizedCoordinate(x: Double, y: Double, in app: XCUIApplication) -> XCUICoordinate {
#if os(macOS)
        let (window, bounds) = activeWindow(in: app)
        if bounds.width > 1, bounds.height > 1 {
            return window.coordinate(withNormalizedOffset: CGVector(dx: x, dy: y))
        }
#endif
        return app.coordinate(withNormalizedOffset: CGVector(dx: x, dy: y))
    }

    /// Converts screen-space `frame.mid` into an offset relative to the active window origin.
    /// `XCUIElement.tap()` re-resolves the element afterwards and fails the run if navigation occurs.
    private func center(of frame: CGRect, in app: XCUIApplication) -> XCUICoordinate {
        let (window, bounds) = activeWindow(in: app)
        if bounds.width > 1, bounds.height > 1 {
            return window.coordinate(withNormalizedOffset: .zero).withOffset(
                CGVector(dx: frame.midX - bounds.minX, dy: frame.midY - bounds.minY)
            )
        }
        return app.coordinate(withNormalizedOffset: .zero).withOffset(CGVector(dx: frame.midX, dy: frame.midY))
    }

    private func performClick(at coordinate: XCUICoordinate) {
#if os(macOS)
        coordinate.click()
#else
        coordinate.tap()
#endif
    }

    private func performDoubleClick(at coordinate: XCUICoordinate) {
#if os(macOS)
        coordinate.doubleClick()
#else
        coordinate.doubleTap()
#endif
    }

    private func performPress(at coordinate: XCUICoordinate, duration: TimeInterval) {
#if os(macOS)
        coordinate.click(forDuration: duration, thenDragTo: coordinate)
#else
        coordinate.press(forDuration: duration)
#endif
    }

#if !os(watchOS)
    private func resolveKey(_ raw: String) -> String {
        switch raw.lowercased() {
        case "return": return XCUIKeyboardKey.return.rawValue
        case "enter": return XCUIKeyboardKey.enter.rawValue
        case "escape", "esc": return XCUIKeyboardKey.escape.rawValue
        case "tab": return XCUIKeyboardKey.tab.rawValue
        case "space": return XCUIKeyboardKey.space.rawValue
        case "delete", "backspace": return XCUIKeyboardKey.delete.rawValue
        case "forwarddelete": return XCUIKeyboardKey.forwardDelete.rawValue
        case "uparrow", "up": return XCUIKeyboardKey.upArrow.rawValue
        case "downarrow", "down": return XCUIKeyboardKey.downArrow.rawValue
        case "leftarrow", "left": return XCUIKeyboardKey.leftArrow.rawValue
        case "rightarrow", "right": return XCUIKeyboardKey.rightArrow.rawValue
        case "home": return XCUIKeyboardKey.home.rawValue
        case "end": return XCUIKeyboardKey.end.rawValue
        case "pageup": return XCUIKeyboardKey.pageUp.rawValue
        case "pagedown": return XCUIKeyboardKey.pageDown.rawValue
        default: return raw
        }
    }

    private func resolveModifiers(_ list: [String]) -> XCUIElement.KeyModifierFlags {
        var flags: XCUIElement.KeyModifierFlags = []
        for item in list {
            switch item.lowercased() {
            case "command", "cmd": flags.insert(.command)
            case "shift": flags.insert(.shift)
            case "option", "alt": flags.insert(.option)
            case "control", "ctrl": flags.insert(.control)
            case "capslock": flags.insert(.capsLock)
            case "function", "fn": flags.insert(.function)
            default: break
            }
        }
        return flags
    }
#endif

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
        let bounds: CGRect = activeWindow(in: app).bounds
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
        let bounds: CGRect = activeWindow(in: app).bounds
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
#if os(macOS)
        let centerPoint: XCUICoordinate = normalizedCoordinate(x: 0.5, y: 0.5, in: app)
        switch direction {
        case "up": centerPoint.scroll(byDeltaX: 0, deltaY: -180)
        case "down": centerPoint.scroll(byDeltaX: 0, deltaY: 180)
        case "left": centerPoint.scroll(byDeltaX: -180, deltaY: 0)
        case "right": centerPoint.scroll(byDeltaX: 180, deltaY: 0)
        default: return false
        }
        return true
#else
        switch direction {
        case "up": app.swipeUp()
        case "down": app.swipeDown()
        case "left": app.swipeLeft()
        case "right": app.swipeRight()
        default: return false
        }
        return true
#endif
    }

    private func dismissCover(_ command: DriverCommand, in app: XCUIApplication) -> DriverResult {
        guard let scope = command.coverScope, let expectedTree = command.coverTree,
              command.role == "Button", command.label != nil || command.title != nil || command.identifier != nil else {
            return .failure("missing verified cover selector")
        }
        let scopeType: XCUIElement.ElementType
        switch scope.role {
        case "Alert": scopeType = .alert
        case "Dialog": scopeType = .dialog
        case "Sheet": scopeType = .sheet
        case "Popover": scopeType = .popover
        case "NavigationBar" where scope.identifier != nil: scopeType = .navigationBar
        default: return .failure("unsupported covering scope")
        }
        var scopes: XCUIElementQuery = app.descendants(matching: scopeType)
        if let identifier = scope.identifier { scopes = scopes.matching(NSPredicate(format: "identifier == %@", identifier)) }
        if let label = scope.label { scopes = scopes.matching(NSPredicate(format: "label == %@", label)) }
        if let title = scope.title { scopes = scopes.matching(NSPredicate(format: "title == %@", title)) }
        guard scopes.count == 1 else { return .failure("covering scope changed or is ambiguous") }

        // Keep the label and title in the query even with an identifier. XCTest resolves the query again at tap time.
        var buttons: XCUIElementQuery = scopes.element.buttons.matching(
            NSPredicate(format: "label == %@ AND title == %@", command.label ?? "", command.title ?? "")
        )
        if let identifier = command.identifier { buttons = buttons.matching(NSPredicate(format: "identifier == %@", identifier)) }
        guard buttons.count == 1 else { return .failure("dismissal control changed or is ambiguous") }
        let button: XCUIElement = buttons.element
        guard button.isEnabled, button.isHittable else { return .failure("dismissal control is not hittable") }

        // Ignore only XCTest's object addresses, not the scope, text, positions or other controls.
        let tree: String = app.debugDescription.replacingOccurrences(
            of: #"(?m)^( *(?:→\s*)?(?:Attributes: )?\w+(?: \(Main\))?, )0x[0-9a-fA-F]+(?=,)"#,
            with: "$1<address>", options: .regularExpression
        )
        let digest: String = SHA256.hash(data: Data(tree.utf8)).map { String(format: "%02x", $0) }.joined()
        guard digest == expectedTree else { return .failure("the accessibility tree changed before dismissal") }
#if os(macOS)
        button.click()
#else
        button.tap()
#endif
        return .success("used verified cover dismissal")
    }

    private func matches(_ command: DriverCommand, in app: XCUIApplication) -> XCUIElementQuery? {
        let predicate: NSPredicate
        if let identifier = command.identifier {
            predicate = NSPredicate(format: "identifier == %@", identifier)
        } else if let label = command.label {
            predicate = NSPredicate(format: "label == %@", label)
        } else if let title = command.title {
            predicate = NSPredicate(format: "title == %@", title)
        } else if let contains = command.contains {
            predicate = NSPredicate(format: "label CONTAINS %@", contains)
        } else {
            return nil
        }
        let type: XCUIElement.ElementType
        switch command.role {
        case nil: type = .any
        case "Button": type = .button
        case "Link": type = .link
        case "Cell": type = .cell
        case "MenuItem": type = .menuItem
        case "Tab": type = .tab
        case "RadioButton": type = .radioButton
        case "MenuButton": type = .menuButton
        case "PopUpButton": type = .popUpButton
        case "MenuBarItem": type = .menuBarItem
        case "CheckBox": type = .checkBox
        case "Switch": type = .switch
        case "TextField": type = .textField
        case "DisclosureTriangle": type = .disclosureTriangle
        case "StaticText": type = .staticText
        case "Image": type = .image
        case "Other": type = .other
        default: return nil
        }
        switch command.tabContainer {
        case nil: return app.descendants(matching: type).matching(predicate)
        case "TabBar" where type == .tab || type == .button:
            return app.tabBars.descendants(matching: type).matching(predicate)
        case "TabGroup" where type == .tab || type == .radioButton:
            return app.descendants(matching: .tabGroup).children(matching: type).matching(predicate)
        default: return nil
        }
    }
}
