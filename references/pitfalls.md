# Pitfalls already hit

From testing an iPhone app with its Apple Watch app on an iPhone 13 mini (iOS 18.4) and Watch Series 10 (watchOS 11.4) simulator pair, November 2026. Traps specific to one app belong in its pack's README.

## Simulators

- **They shut down underneath you.** Xcode's DeviceHub shut both simulators down when it quit, twice in one day ("Shutting down device … on app quit" in `log show`, process DeviceHub), while Xcode itself kept running. So did killing an `xcodebuild` that had booted a simulator to attach a driver; an agent CLI's tool timeout did that twice. Attach drivers in their own process session, never boot simulators without being asked, and check they are booted before a run.
- **Driver sessions boot simulators.** `xcodebuild test-without-building` boots a shut-down simulator, and relaunches a test runner that died, booting it again: after DeviceHub shut the pair down, the running driver sessions booted both 20 s later with fresh apps, and stopping those sessions shut them down once more. `restart-drivers.sh` therefore starts sessions only on booted simulators (exit 4 otherwise), and `driver-session.sh` ends a session as soon as its simulator leaves the booted state. Diagnose with `log show --predicate 'process == "xcodebuild" AND eventMessage CONTAINS "enter state booted"'`.
- **Cold launches under load.** Right after a boot, with the host at full CPU, the phone app was killed by the scene-create watchdog (0x8BADF00D, 8 s) while launching in the background. Not an app bug; let the simulator settle and activate the app again.
- **Booting starts apps fresh.** Anything in progress (a workout, a sign-in flow) is gone. Ask first.
- **Slow models.** An iOS 27 "iPhone Duo" simulator was too slow to drive; a light iPhone model worked.
- **Location.** A fixed `simctl location set` gives one update; apps that need a fresh fix then stall. Keep `engine/tools/location-loop.sh` running (a pack's `prepare.sh` can start it), restart it after reinstalling apps, and keep paired devices at the same place.
- **Watch ↔ phone.** Between simulators, the HealthKit mirroring channel fails (`Started mirroring with success: NO`), `transferUserInfo` never reaches the watch app, there is no Bluetooth, and a WatchConnectivity round trip takes 2.8–3.6 s. Anything that rides those paths needs real devices or a test-only workaround.
- **`healthd` deadlock (watchOS 11.4).** The simulated heart-rate collector can deadlock `healthd`'s workout queue, and then Start never confirms. Two `sample` stacks of `healthd` show it. `simctl spawn <watch> launchctl kickstart -k system/com.apple.healthd` cleared it without ending the app; do it only right before Start, when no workout runs.

## Driver

- **`XCUIElement.tap()` ends the driver.** It re-resolves the element after the tap and fails the whole test when the tap navigated away. The driver taps the element's frame centre instead.
- **Off-screen elements.** Accessibility trees list content scrolled out of view and neighbouring pages. A tap at such an element's centre hits whatever is at the screen edge. Act only on elements wholly on screen (`exists` with `onScreen`, `reveal`).
- **Lost swipes.** A swipe sent while a card was still appearing did not scroll it. Use `reveal`, which checks after every swipe.
- **Swipes on maps pan the map.** Change pages by dragging along a screen edge.
- **Dialogs missing from the tree.** Some watch dialogs are not in the accessibility tree; read them from a screenshot (`packkit.screen_words`) and tap by position.
- **Speed.** Every action waits for the app to be idle and takes 1–40 s; a phone tree dump can take a minute. Budget 30–60 s per step.
- **Screenshots race.** Read an image only after `shot.sh` returns; parallel calls race the file.

## Evidence

- **Logs grow fast.** A debug `log stream` of a whole app process grew to 2.3 GB in 45 min. Filter by subsystem.
- **Screenshots are evidence, not verdicts.** Decide from facts both sides log (matching operation IDs); leave screenshots for a person's review.
- **Earlier success.** Take a cursor before each action and accept only later evidence; when an action repeats in one case, count before it.

## Process

- **Fixed cases.** The case list is approved by a person and fixed for the run. If a case looks wrong, report it; do not edit, skip or weaken it.
- **No masking.** No sleeps added to hide a timing failure, and no retrying until green. After 3 fix rounds, hand the case to a person with its evidence.
- **Racing steps.** When a case needs steps faster than the driver ("end, then immediately set"), say in the verdict that the race was not exercised.
