# Driver protocol

`engine/driver/` is a small XcodeGen project; the generated `E2EDriver.xcodeproj` ships with the engine, so XcodeGen is needed only after editing `project.yml`:

- **Placeholder host apps:** `HostPhone` (iOS) and `HostWatch` (watchOS).
- **UI-test bundles:** `PhoneDriverUITests` and `WatchDriverUITests`, sharing `Shared/Driver.swift`.

Each bundle runs one long test, `testDrive`. The test polls a directory for command files, runs each one against an app attached with `XCUIApplication(bundleIdentifier:).activate()`, and writes a result. Attaching never relaunches the app, so state persists between commands. A UI-test bundle can drive any installed app by bundle ID, so the driver needs no code from the app.

## Files

- **Directory:** a fresh `$DRIVER_ROOT/<phone|watch>-XXXXXX/` per attachment, named in `$DRIVER_ROOT/<side>.current`. `DRIVER_ROOT` is `~/Library/Caches/simulator-companion/drivers/<simulator UDIDs>/control`; `companion env <workspace>` prints it.
- **`status.txt`:** written when the driver is ready.
- **`cmd-<id>.json`:** a command. `drive.sh` writes it atomically (temp file, then `mv`).
- **`res-<id>.json`:** the result, `{"ok": Bool, "message": String, "file": String?}`.
- **`tree-<id>.txt`, `shot-<id>.png`:** outputs of `tree` and `screenshot`.
- **Shutdown:** the driver exits after `DRIVER_IDLE_TIMEOUT` seconds without a command (default 1800), or on `stop`.

## Actions

| action | fields | notes |
| --- | --- | --- |
| `activate` | `bundleId` | Must come first. Attaches to the running app. |
| `tap` | `label` / `identifier` / `contains` (+ `index`, `timeout`, `maxSwipes`) or `x`,`y` | Taps the frame centre of the first match that is wholly on screen, so navigation caused by the tap cannot fail the run. A match above or below the window is scrolled toward first (see below). Fails with `element is off screen` instead of tapping anything else. |
| `longPress` | same as `tap`, `duration` | Same on-screen rule. |
| `reveal` | query + `direction` (optional), `maxSwipes` (default 3) | Swipes until a match is wholly on screen, checking after every swipe. Fails with `element not revealed`. |
| `drag` | `x`,`y`,`toX`,`toY`, `duration` (press before dragging) | Normalized coordinates. |
| `swipe` | `direction` (`up`, `down`, `left`, `right`) | On the app element; on maps this pans. |
| `exists` | query + `timeout`, `onScreen` | Message is `"true"` or `"false"`. With `onScreen: true`, an element scrolled out of view counts as absent. |
| `tree` | | Writes `app.debugDescription`: types, frames, labels, identifiers. |
| `screenshot` | | Writes a PNG; `file` holds the path. |
| `crown` | `delta` | watchOS only. |
| `type` | `text` | |
| `stop` | | Ends the driver. |

## Behavior to know

- **On screen only:** accessibility keeps elements that are scrolled out of view and those on neighbouring pages. A tap at such an element's centre lands on whatever lies at the screen edge: a watch tap on an element at y≈287 on a 248 pt screen hit the control at the bottom edge and opened another screen. Element taps therefore act only on matches wholly inside the window; when several elements share a label, the visible one is used.
- **Scrolling toward a target:** without an explicit direction, `tap`, `longPress` and `reveal` scroll only vertically, toward a match below or above the window, at most `maxSwipes` times. A horizontal swipe changes watch pages or pans a map, so pages are changed with `drag` along the bottom edge instead.
- **Lost swipes:** a swipe sent while a card is still appearing can be lost. Declare scrolling as `reveal` of the control you need next, never as a single `swipe`.

- **Test failures:** the test sets `continueAfterFailure = true`. A failed XCTest query records a failure but keeps the loop alive; a hard error such as a snapshot failure inside `XCUIElement.tap()` still ends the run.
- **Idle waits:** every query waits for the app to be idle. With a live workout on screen that takes seconds, and a full phone tree dump can take a minute.
- **Missing elements:** sheets presented in another window (some watch dialogs) can be missing from `tree`. Use a screenshot and tap by position.
- **Rebuilding:** `ready-drivers.sh`, which every run calls, rebuilds the driver when a hash of `engine/driver/` changed and attaches it again. Builds go to `~/Library/Caches/simulator-companion/drivers/<simulator UDIDs>/`; the runner apps installed on the simulators are `dev.simulator-companion.*`.

## Sending commands by hand

```sh
eval "$(companion env <workspace>)"           # simulators, bundles and driver folders
"$E2E_CONNECT"                                  # make the drivers ready (builds the first time)
"$COMPANION_ENGINE/drive.sh" phone '{"action":"tree"}'
"$COMPANION_ENGINE/shot.sh" watch /tmp/watch.png
```

Take the simulator lock first if a page may start a run meanwhile: `shlock -p $$ -f "$E2E_LOCK"`, and remove the file when done. The side chat's `simulators.sh` does both.
