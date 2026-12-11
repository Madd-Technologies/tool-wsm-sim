# Changelog

Every release of wsm-sim, newest first. Dates are when the release reached `main`.

## 0.6.1 (2026-12-11)

- README brought up to date with 0.5 and 0.6: the intro, requirements (ffmpeg and USB forwarding are optional), the `doctor`, `ui` and `tap --ref` examples, compare and phone examples, the MCP tool count and a Python example.
- Command help mentions refs, USB devices and autocorrect where they apply.
- Added this changelog.

## 0.6.0 (2026-12-10)

- **Real iPhones and iPads over USB** (`phone`, `sim_phone`). Devices that WSM passes through to the Mac are driven through Xcode's `devicectl`: list, info, apps, install (`.ipa` or signed `.app`), uninstall, launch, terminate, and pulling files from a development app's data container. Errors are plain when a device is missing, unpaired, or held by iTunes, Apple Devices or 3uTools on Windows. There are no screenshots or taps on real devices: `devicectl` can't do them.
- **macOS 27.** `doctor` marks a macOS 27 guest as experimental and explains an Xcode that won't run there.
- `doctor` lists attached USB devices, as information only.

## 0.5.0 (2026-12-10)

- **Compare against a saved screen** (`compare save | check | list | delete`, `sim_compare`):
  - `check` waits for the screen to settle and compares it with a known-good capture, leaving out the status bar and any areas or labels you name.
  - It reports the share of the screen that changed and each changed region with the labels in it, plus a saved, now and changes picture.
  - The CLI exits 1 on a difference. Flows gain `baseline` and `compare` steps.
- **Element refs.** `ui` numbers elements `e1`, `e2`, and so on. `tap --ref` (MCP `ref`) presses exactly that element, after checking it is still on screen.
- **Fix:** `settle` needs three identical frames instead of two, so a blank frame from an app still loading no longer counts as settled.
- **Fix:** the `network` help no longer mentions a proxy.

## 0.4.0 (2026-12-08)

- **Network log** (`network start | show | stop`, `sim_network`): a passive per-connection log from tcpdump in the guest, with host, bytes, duration and process. No content is kept and no setting changes.
- **Speed:** `perf` samples a running app's CPU and memory. `launch-time` times the first frame and the point the app is ready over several restarts.
- **Live view** (`live`, `sim_live`): a local page streaming the screen, with each action drawn as it happens. Typed text is never shown.
- An action log shared by every wsm-sim process feeds the live view.

## 0.3.0 (2026-12-08)

- `settle` waits until the screen stops changing and returns that screenshot.
- `watch` reports what appeared and disappeared on screen, and when, optionally after a tap.
- `burst` records at full frame rate and returns one contact sheet of evenly spaced frames (needs ffmpeg).

## 0.2.1 (2026-12-08)

- **Fix:** scale uses the longer sides, so measuring while rotated stays right.
- **Faster `scroll --to`:** it reads the screen once per swipe instead of twice.
- **Shorter errors:** on-screen labels are listed on one line, shortened and without repeats.
- `launch --keep` brings a running app back without restarting it. `settings --autocorrect off` makes typing exact.
- The repository runs on `main` only.

## 0.2.0 (2026-12-08)

- Gestures: long-press, double tap, key combos, rotate and shake.
- Waits: `wait --gone`, `assert` and `scroll --to`.
- Device states: appearance, Dynamic Type, Increase Contrast, location, a demo status bar, permissions, push, Face ID and Touch ID, clipboard and media.
- Screen recording.
- App internals: containers, UserDefaults, console capture and crash reports.
- An accessibility audit, and JSON flows.
- The MCP server returns compact UI tables and can observe after acting.
- Offline tests and CI.

## 0.1.0 (2026-12-08)

- First release: a CLI and MCP server that drive the iOS Simulator in WSM's macOS VM over SSH.
- `simctl` handles devices, installs, screenshots and logs.
- An agent on the macOS Accessibility API reads the screen and taps by label.
