# Driver protocol

`engine/driver/` is a small XcodeGen project; the generated `E2EDriver.xcodeproj` ships with the engine, so XcodeGen is needed only after editing `project.yml`:

- **Placeholder host apps:** `HostPhone` (iOS & iPadOS simulators), `HostWatch` (watchOS simulators), and `HostMac` (macOS).
- **UI-test bundles:** `PhoneDriverUITests`, `WatchDriverUITests`, and `MacDriverUITests`, sharing `Shared/Driver.swift`.

Each bundle runs one long test, `testDrive`. The test polls a directory for command files, runs each one against an app attached with `XCUIApplication(bundleIdentifier:).activate()`, and writes a result. Attaching never relaunches the app, so state persists between commands. A UI-test bundle can drive any installed app by bundle ID, so the driver needs no code from the app.

## Files

- **Directory:** a fresh `$DRIVER_ROOT/<side>-XXXXXX/` per attachment, named in `$DRIVER_ROOT/<side>.current`. `DRIVER_ROOT` is `~/Library/Caches/simulator-companion/drivers/<target keys>/control`; `companion env <workspace>` prints it.
- **`status.txt`:** written when the driver is ready.
- **`cmd-<id>.json`:** a command. `drive.sh` writes it atomically (temp file, then `mv`).
- **`res-<id>.json`:** the result, `{"ok": Bool, "message": String, "file": String?}`.
- **`tree-<id>.txt`, `shot-<id>.png`:** outputs of `tree` and `screenshot`.
- **Shutdown:** the driver exits after `DRIVER_IDLE_TIMEOUT` seconds without a command (default 1800), or on `stop`.
- **Sensitive input:** pass `-` in place of the command JSON argument to `drive.sh` and provide the JSON on stdin. The runner uses stdin for catalog commands. The transient command file is restricted to the local user; XCTest logs may still contain the typed text.
- **Generic covering dismissal:** the engine uses `dismissCover` instead of an ordinary `tap`. The driver verifies the exact observed control inside its presentation and checks that the accessibility snapshot still matches immediately before asking XCTest to tap. If the screen changed or the selection is ambiguous, the command fails without falling back to an unguarded tap.

## Actions

| action | fields | notes |
| --- | --- | --- |
| `activate` | `bundleId` | Must come first. Attaches to the running app. |
| `tap` / `click` | `label` / `identifier` / `contains` (+ `index`, `timeout`, `maxSwipes`) or `x`,`y` | Acts on the frame centre of the first match wholly inside the active window (`click()` on macOS, `tap()` on iOS/watchOS). A match above or below the window is scrolled toward first. Fails with `element is off screen` instead of hitting anything else. |
| `doubleTap` / `doubleClick` | same as `tap` | Double-clicks on macOS, double-taps on iOS/watchOS. |
| `rightClick` | same as `tap` | macOS only. Opens context menus at the element centre or normalized `(x, y)`. |
| `longPress` | same as `tap`, `duration` | Same on-screen rule (`click(forDuration:)` on macOS). |
| `reveal` | query + `direction` (optional), `maxSwipes` (default 3) | Scrolls until a match is wholly inside the active window, checking after every step. Fails with `element not revealed`. |
| `drag` | `x`,`y`,`toX`,`toY`, `duration` (press before dragging) | Normalized coordinates relative to the active window on macOS, or app screen on iOS/watchOS. |
| `swipe` | `direction` (`up`, `down`, `left`, `right`) | Touch swipe on iOS/watchOS; scroll wheel event at active window centre on macOS. |
| `scroll` | `deltaX`, `deltaY`, optional `x`,`y` | macOS only. Sends scroll-wheel deltas at normalized `(x, y)` (default `0.5, 0.5`, `deltaY: -160`). |
| `exists` | query + `timeout`, `onScreen` | Message is `"true"` or `"false"`. With `onScreen: true`, an element scrolled out of view counts as absent. |
| `tree` | | Writes `app.debugDescription`: types, frames, labels, identifiers. |
| `screenshot` | | Writes a PNG; `file` holds the path. On macOS, captures the active non-trivial window when present, falling back to the app or main screen. |
| `crown` | `delta` | watchOS only. |
| `orientation` | `portrait` / `landscapeLeft` / `landscapeRight` / `portraitUpsideDown` | iOS/iPadOS only. Sets `XCUIDevice.shared.orientation`. |
| `type` | `text` | Types text into the focused field. |
| `key` | `key`, optional `modifiers` (`command`, `shift`, `option`, `control`, `capsLock`, `function`) | macOS and iOS/iPadOS. Supports literal characters and named keys (`return`, `enter`, `escape`, `tab`, `space`, `delete`, `forwardDelete`, `upArrow`, `downArrow`, `leftArrow`, `rightArrow`, `home`, `end`, `pageUp`, `pageDown`). |
| `stop` | | Ends the driver. |

## Behavior to know

- **Input timeouts:** XCTest may wait for app animations both before and after delivering input. Input commands allow 150 seconds for a reply by default; read-only tree/exists commands allow 30 seconds. A transport timeout is not proof the input was discarded. Inspect the resulting screen instead of replaying a tap. Explicit transport deadlines (including the short session health check) take precedence.
- **On screen only:** accessibility keeps elements that are scrolled out of view and those on neighbouring pages. Acting at such an element's centre hits whatever lies at the screen edge. Element actions therefore act only on matches wholly inside the active window; when several elements share a label, the visible one is used.
- **macOS window coordinates:** `snapshot().frame` is in global screen coordinates, while `XCUIElement.coordinate(withNormalizedOffset:)` offsets from the referenced element's origin. The driver picks the first non-trivial window (`width > 1 && height > 1`) via `activeWindow(in:)` and subtracts its origin so floating macOS windows click accurately.
- **Scrolling toward a target:** without an explicit direction, `tap`, `longPress` and `reveal` scroll only vertically, toward a match below or above the window, at most `maxSwipes` times. A horizontal swipe changes pages or pans a map, so pages are changed with `drag` along the edge instead.
- **Lost swipes:** a swipe sent while a card is still appearing can be lost. Declare scrolling as `reveal` of the control you need next, never as a single `swipe`.
- **Test failures:** the test sets `continueAfterFailure = true`. A failed XCTest query records a failure but keeps the loop alive; a hard error such as a snapshot failure inside `XCUIElement.tap()` still ends the run.
- **Idle waits:** every query waits for the app to be idle. With animations or live data on screen that takes seconds, and a full phone tree dump can take a minute.
- **Missing elements:** sheets presented in another window (some watch dialogs) can be missing from `tree`. Use a screenshot and tap by position.
- **Rebuilding:** `ready-drivers.sh`, which every run calls, rebuilds the driver when a hash of `engine/driver/` changed and attaches it again. Builds go to `~/Library/Caches/simulator-companion/drivers/<target keys>/`. The cache key follows the destinations, not workspace side names. Known sessions in a legacy cache for the same destinations are retired before reattaching; the runner apps installed on simulators are `dev.simulator-companion.*`.

## Sending commands by hand

```sh
eval "$(companion env <workspace>)"           # targets, bundles and driver folders
"$E2E_CONNECT"                                  # make the drivers ready (builds the first time)
"$COMPANION_ENGINE/drive.sh" phone '{"action":"tree"}'   # or mac / ipad / watch
"$COMPANION_ENGINE/shot.sh" mac /tmp/mac.png
```

Take the target lock first if a page may start a run meanwhile (`E2E_LOCK_KEYS`). The side chat's `simulators.sh` handles locking and driver attachment automatically.
