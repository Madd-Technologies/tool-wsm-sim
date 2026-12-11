# wsm-sim

Drive the iOS Simulator inside [WSM](https://github.com/mxhm11cr/WSM)'s macOS VM from Windows: install builds, launch apps, take screenshots, read what's on screen, tap, swipe and type, check a screen against a saved good one, and watch network traffic and speed. It also manages apps on a real iPhone or iPad plugged in over USB. You can use it two ways:

- **`wsm-sim`**, a command line for people and scripts.
- **An MCP server** (`wsm-sim mcp`), so AI coding agents such as Claude Code, Codex, Antigravity and Cursor can test iOS apps themselves.

It's pure Python (3.10+, standard library only) and talks to the guest over the SSH connection WSM already sets up. Nothing gets installed in macOS: a small JavaScript-for-Automation agent is uploaded to `/tmp` and run with `osascript`.

## How it works

```
Windows host                          macOS guest (WSM)
┌──────────────┐   ssh :2222   ┌──────────────────────────────────────┐
│ wsm-sim CLI  │ ────────────► │ xcrun simctl   (boot, install, shot)│
│ or MCP server│               │ osascript simagent.js               │
└──────────────┘               │   └─ Accessibility API → Simulator  │
                               └──────────────────────────────────────┘
```

- Device management, installs, screenshots and logs use `xcrun simctl`.
- Reading the screen and touching it uses the macOS Accessibility API on the Simulator app. That exposes the iOS app's own accessibility elements, with their labels, frames and a Press action, so an agent can say `tap "Settings"` instead of guessing pixels.
- Every coordinate is a pixel of the device screenshot (for example 1206 × 2622 on an iPhone 17 Pro), so a point read off a screenshot can be tapped directly.

## Requirements

1. **WSM running with macOS up.** WSM shuts macOS down when no Mac app is open, so keep one open (the Simulator window counts).
2. **Xcode and an iOS simulator runtime in the guest.** On Intel or AMD hosts the guest is x86_64, and Xcode 27 and later run only on Apple silicon, so use **Xcode 26.x** with its matching iOS runtime (Xcode > Settings > Components).
3. **Accessibility access for SSH.** In the guest, open System Settings > Privacy & Security > Accessibility, add `/usr/libexec/sshd-keygen-wrapper` (press ⌘⇧G in the file picker to type the path), and turn it on. Without it, `ui`, `tap`, `swipe` and `type` fail, but screenshots and installs still work.
4. **A simulator build of your app** that includes x86_64 code. Expo/EAS builds with `"ios": {"simulator": true}` are universal and work. Device builds (`.ipa`) do not run in the Simulator; install them on a real device with `phone install`.
5. **OpenSSH on the host.** It's built into Windows 10 and later.
6. **Optional:** ffmpeg on the host for `burst`, and a WSM version with USB device forwarding (and UsbDk) for `phone`.

The tool finds WSM's guest key at `%LOCALAPPDATA%\Programs\WSM\runtime\config\guest\id_ed25519`. Override anything with environment variables:

| Variable | Default |
|---|---|
| `WSM_SIM_HOST` | `127.0.0.1` |
| `WSM_SIM_PORT` | `2222` |
| `WSM_SIM_USER` | `wsm` |
| `WSM_SIM_KEY` | WSM's guest key (path above) |
| `WSM_SIM_DEVICE` | the booted device |
| `WSM_SIM_TIMEOUT` | `180` (seconds per guest command) |

## Install

```powershell
pip install git+https://github.com/Madd-Technologies/tool-wsm-sim
```

or, from a clone, `pip install .`. You can also run it without installing: `python -m wsm_sim …` from the repository folder.

## What it can do

| Area | Commands (CLI) | MCP tools |
|---|---|---|
| Devices | `doctor`, `devices`, `boot`, `shutdown`, `erase --yes` | `sim_doctor`, `sim_devices`, `sim_boot`, `sim_erase` |
| Apps | `install`, `launch` (with `--env` and `--capture`), `terminate`, `uninstall`, `apps`, `open-url`, `logs` | `sim_install`, `sim_launch`, `sim_terminate`, `sim_uninstall`, `sim_apps`, `sim_open_url`, `sim_logs` |
| Reading the screen | `screenshot`, `ui` (`--all`, `--text`, `--role`; each element gets a ref such as `e3`), `audit` | `sim_screenshot`, `sim_ui`, `sim_audit` |
| Touch and keys | `tap` (by label, `--ref` or point, `--double`, `--long`), `swipe`, `scroll` (`--to TEXT`), `type`, `key` (combos such as `cmd+a`), `home`, `rotate`, `shake` | `sim_tap`, `sim_swipe`, `sim_scroll`, `sim_type`, `sim_key`, `sim_hardware` |
| Waiting and checking | `wait` (`--gone`), `assert` (`--not`) | `sim_wait_for` |
| Watching the screen | `settle`, `watch` (`--tap`), `burst` (`--tap`) | `sim_settle`, `sim_watch`, `sim_burst` |
| Comparing with a saved screen | `compare save` / `check` / `list` / `delete` | `sim_compare` |
| Network, speed, live view | `network start` / `show` / `stop`, `perf`, `launch-time`, `live` | `sim_network`, `sim_perf`, `sim_launch_time`, `sim_live` |
| Device states | `settings` (light or dark, Dynamic Type, Increase Contrast, GPS location, a demo status bar, autocorrect), `privacy` (grant, revoke or reset permissions), `push`, `biometric` (Face ID / Touch ID), `clipboard`, `add-media` | `sim_settings`, `sim_privacy`, `sim_push`, `sim_biometric`, `sim_clipboard`, `sim_add_media` |
| Evidence | `record start` / `record stop -o run.mp4` | `sim_record` |
| App internals | `app-data files`, `defaults`, `pull`, `container`, `console`, `crashes` | `sim_app_data` |
| Repeatable tests | `flow test.json` | `sim_run_flow` |
| Real iPhones and iPads over USB | `phone list` / `info` / `apps` / `install` / `uninstall` / `launch` / `terminate` / `pull` | `sim_phone` |

## Command line

```powershell
wsm-sim doctor                       # checks SSH, Xcode, runtime, Accessibility, booted device, USB devices
wsm-sim boot "iPhone 17 Pro"         # the first boot of a runtime can take 20 minutes in a VM
wsm-sim install .\MyApp.tar.gz       # .app folder, .tar.gz, .zip, or an https URL
wsm-sim launch com.example.myapp --env UITEST=1 --capture
wsm-sim launch com.example.myapp --keep    # back to the front without restarting
wsm-sim screenshot -o home.png       # or -o home.jpg --max-width 600 for a small copy
wsm-sim ui                           # e1 x,y role "label" [press]
wsm-sim tap "Settings"               # by accessibility label (exact first, then substring)
wsm-sim tap "Delete" --role Button --index 1
wsm-sim tap --ref e4                 # the 4th element of the last `ui` list
wsm-sim tap --x 600 --y 1200         # or by screenshot pixel
wsm-sim tap "Photo" --long           # long-press; --double for a double tap
wsm-sim scroll --to "Privacy Policy" # scroll until it's on screen
wsm-sim tap "Search"; wsm-sim type "hello"; wsm-sim key return
wsm-sim wait "Welcome" --timeout 30
wsm-sim assert "Error" --not
wsm-sim settings --appearance dark --text-size accessibility-large --location 51.5072,-0.1276
wsm-sim privacy grant photos com.example.myapp
wsm-sim push com.example.myapp '{"aps":{"alert":{"title":"Hi","body":"Test"}}}'
wsm-sim biometric enroll; wsm-sim biometric match
wsm-sim record start; wsm-sim record stop -o run.mp4
wsm-sim app-data defaults com.example.myapp
wsm-sim app-data console com.example.myapp
wsm-sim app-data crashes com.example.myapp --latest
wsm-sim audit                        # missing labels, touch targets under 44 pt, shared labels
wsm-sim flow checkout.json --out shots
wsm-sim compare save home; wsm-sim compare check home
wsm-sim phone list                   # iPhones and iPads plugged in over USB
```

Add `--json` to any command for machine-readable output, and `--device NAME|UDID` to target a specific device. With several devices booted, each command drives that device's own window.

## Watching the screen

An AI model can't watch video, but these three tools give it the frames it needs for UI checks:

- **`settle`** takes screenshots until three in a row match (two can both catch the blank frame an app shows while it loads), then returns that one, so a check never judges a half-finished transition. On a still screen it returns in under a second. A spinner or video never settles, so it returns the last frame when the timeout runs out and says so.
- **`watch [seconds] [--tap LABEL]`** samples the screen's labels and prints a timeline of what appeared and what disappeared, catching toasts, spinners, banners and errors that vanish before a screenshot. It's text only, so it's cheap. Each sample walks the accessibility tree, so the resolution is about 0.3 s on simple screens and 0.7 s on long lists.
- **`burst [seconds] [--tap LABEL]`** records at full frame rate and returns one contact-sheet image of evenly spaced frames, left to right and then down, with their times. It shows an animation, a layout jump or a flicker in a single image. It needs ffmpeg on the host (`winget install Gyan.FFmpeg`, or set `WSM_SIM_FFMPEG`). The Simulator records a frame only when the screen changes, and burst holds the last frame to fill the time.

```powershell
wsm-sim tap "Save"; wsm-sim settle -o saved.png
wsm-sim watch 4 --tap "Save"          # 0.25s + StaticText: Saving... / 1.10s - StaticText: Saving...
wsm-sim burst 1.5 --tap "Open" --frames 9 --columns 3 -o open-animation.jpg
```

## Comparing with a saved screen

`compare save NAME` keeps the screen as it is now (settled first) as a known-good capture. `compare check NAME` waits for the screen to settle, compares, and reports the share of the screen that changed and each changed region, with the labels of the elements in it. It also saves a picture: the saved screen, the screen now, and the changes in red, with each region boxed in yellow. It catches a layout change a look at a screenshot would miss.

- The status bar (clock, battery, signal) is left out; `--with-status-bar` keeps it. `--ignore X,Y,W,H` (screenshot pixels) and `--ignore-label TEXT` (elements whose label contains it, such as a date or a count) leave out more. Ignored areas show in blue.
- Both screens are shrunk to about one pixel per point in the guest, so a 1-point shift still shows, and the comparison runs on this computer with no dependencies. A colour difference of up to `--tolerance` (default 32 of 255) per channel, and isolated specks, don't count.
- `check` exits 1 when more than `--threshold` percent (default 0) changed, so a script can fail on it. Saved screens live under `%LOCALAPPDATA%\wsm-sim\baselines` (or `WSM_SIM_HOME`), and `check` also takes the path of any PNG. Compare needs the same device and orientation.

```powershell
wsm-sim compare save home
wsm-sim compare check home --ignore-label "Updated" -o home-diff.png
```

## Network, speed and a live view

- **`network start | show | stop`** logs every connection the guest makes, the simulator's apps included: the host name, bytes each way, how long it lasted and which process made it. It's passive (tcpdump in the guest): nothing is routed through a proxy and no setting changes. No content is kept. Host names come from the TLS server name and from DNS answers, and plain HTTP adds the method, the path without its query string, and the status code. Use it to tell a broken screen apart from a failed or missing API call. Filter with `--bundle`, `--app` or `--host`. It stops by itself after `--minutes` (default 15, at most 60), and `stop` adds the connections still open. It needs passwordless `sudo` in the guest, which WSM's guest has. QUIC (HTTP/3) connections show their host from DNS, since their server name is encrypted.
- **`perf BUNDLE`** samples a running app's CPU (100% is one full core, from the CPU time used between samples, at a resolution of 0.01 s of CPU) and its resident memory, for example while a flow runs, to catch a busy loop, a leak or a slow screen.
- **`launch-time BUNDLE --runs 3`** restarts the app and times, from screenshots, its first frame and when the screen stops changing, with medians. It is accurate to about the 0.3 s between screenshots. It restarts the app, so don't use it while someone else is using that app.
- **`live`** serves a page at `http://127.0.0.1:8765/` that shows the device screen about three times a second and each action as it happens, from any wsm-sim process (CLI or MCP), with taps and swipes drawn where they land. Typed text is never shown, only its length. Frames are only taken while the page is open. The MCP tool `sim_live` starts it inside the MCP server and returns the link to hand to a person.

```powershell
wsm-sim network start; wsm-sim tap "Refresh"; wsm-sim network stop --bundle com.example.app
wsm-sim perf com.example.app --seconds 20
wsm-sim launch-time com.example.app --runs 5
wsm-sim live --open
```

## Real iPhones and iPads over USB

WSM can pass an iPhone or iPad plugged into the PC through to the Mac (Settings > USB devices), where Xcode sees it. `phone` drives it through Xcode's `devicectl`:

- `phone list` and `phone info` show the attached devices, with model, iOS version, pairing and whether the device is locked.
- `phone apps` lists the installed apps (`--all` adds Apple's).
- `phone install` takes a signed device build: an `.ipa`, or a `.app` folder or an archive holding one.
- `phone uninstall`, `phone launch` (`--keep` brings a running app forward) and `phone terminate` manage an app by bundle id.
- `phone pull BUNDLE PATH` copies a file out of a development app's data container.

`devicectl` can't take screenshots, tap or read the screen, so screen checks stay on the simulator. Launching needs Developer Mode on the device and an app signed for it. `--on NAME` picks a device when several are attached. A device attached to the Mac is unavailable to Windows until WSM releases it. If a device doesn't show up, unlock it and tap Trust. iTunes, Apple Devices or 3uTools on Windows can also hold a device back.

```powershell
wsm-sim phone list
wsm-sim phone install .\build\MyApp.ipa
wsm-sim phone launch com.example.myapp
```

## Flows

A flow is a JSON list of steps. Each step has one action, whose value is its main argument, plus options. Every step is checked before any of them runs. A flow stops at the first failure and saves a screenshot of it.

```json
[
  {"launch": "com.example.myapp", "env": {"UITEST": "1"}},
  {"privacy": "grant", "service": "photos", "bundle": "com.example.myapp"},
  {"wait": "Sign in", "timeout": 20},
  {"tap": "Email"}, {"type": "demo@example.com"}, {"key": "return"},
  {"tap": "Continue", "role": "Button"},
  {"scroll_to": "Terms of Service"},
  {"assert": "Welcome"},
  {"assert_not": "Something went wrong"},
  {"appearance": "dark"},
  {"screenshot": "home-dark"},
  {"compare": "home-dark", "ignore_labels": ["Updated"]}
]
```

The actions are `launch`, `terminate`, `open_url`, `tap`, `double_tap`, `long_press`, `type`, `key`, `swipe`, `scroll`, `scroll_to`, `wait`, `wait_gone`, `assert`, `assert_not`, `screenshot`, `sleep`, `home`, `rotate`, `shake`, `appearance`, `content_size`, `location`, `privacy`, `push`, `biometric`, `clipboard`, `status_bar`, `autocorrect`, `settle`, `baseline` (save the screen under a name) and `compare` (fail when the screen differs from a saved one; options `ignore`, `ignore_labels`, `tolerance`, `threshold`). A tap can take a label (`{"tap": "OK"}`) or a point (`{"tap": [600, 1200]}`).

## MCP server

The server speaks MCP over stdio and needs no dependencies. Its 39 tools are listed in the table above. A few choices keep it cheap for agents:

- `sim_ui` returns a compact table by default, about a third the size of the JSON. Each element has a ref (`e1`, `e2`, ...), and `sim_tap ref=e3` presses exactly that element, even one with no label or a label it shares with others. The ref is checked against the screen when used: if the element has gone, the tap fails instead of pressing whatever is there now.
- The action tools take `observe: true`, which returns the next screen's elements with the result, so an agent needs no separate `sim_ui` call.
- `sim_screenshot` returns a JPEG shrunk to 600 px wide, about 40 KB instead of over 1 MB. A note with it gives the factor that turns points read off the image into tap coordinates. Pass `full: true` for the full-size PNG, or `save_to` to write it to disk.
- `sim_run_flow` runs a whole test in one call, and returns a screenshot if it fails.

Agents usually do best with `sim_ui` plus `sim_tap` by label or ref, keeping screenshots for checking how things look.

### Testing any app

- **Native and cross-platform apps** (Swift, React Native, Expo, Flutter, .NET MAUI): install a simulator build. Flutter and other apps that draw their own UI only expose what they label for accessibility, so labelled widgets work best. Otherwise use coordinates from a screenshot.
- **Web apps**: `open-url https://…` opens Safari, and Safari's page content is in the accessibility tree too.
- **Every state**: switch to dark mode and large text, deny or grant each permission, set a GPS position, deliver a push, fail Face ID, and run `audit` on each screen.

**Claude Code**

```powershell
claude mcp add wsm-sim -- wsm-sim mcp
```

**Codex** (`~/.codex/config.toml`)

```toml
[mcp_servers.wsm-sim]
command = "wsm-sim"
args = ["mcp"]
```

**Antigravity, Cursor and other JSON-configured clients**

```json
{
  "mcpServers": {
    "wsm-sim": { "command": "wsm-sim", "args": ["mcp"] }
  }
}
```

If you didn't install the package, use `"command": "python", "args": ["-m", "wsm_sim", "mcp"]` and set the client's working directory to the repository folder, or add the folder to `PYTHONPATH`.

## Python

```python
from wsm_sim import Simulator

sim = Simulator()
sim.launch("com.example.myapp")
sim.wait_for("Sign in")
sim.tap("Sign in")
open("shot.png", "wb").write(sim.screenshot())
print(sim.compare("home")["changed_percent"])   # after sim.baseline_save("home") on a good run

from wsm_sim.phones import Phones
print(Phones(sim).list())                      # iPhones and iPads attached over USB
```

Every release is listed in [CHANGELOG.md](CHANGELOG.md).

## Notes and limits

- **The window must stay at 100% zoom.** Taps map the device window's points to screenshot pixels with the scale measured from a screenshot, so resizing the Simulator window mid-run can throw taps off. Run `ui` again after resizing.
- **Typing uses the Mac keyboard.** `type` sends keystrokes to whatever field has focus, so tap the field first. If a search runs or the keyboard closes, the field loses focus and later keys go nowhere; tap it again. iOS autocorrects and capitalises what you type, so `settings --autocorrect off` turns that off for exact text, and `--autocorrect on` restores iOS's defaults. A field can still capitalise if it asks to. If the software keyboard hides itself, that's the Simulator's "Connect Hardware Keyboard" setting.
- **Rotation turns the Simulator window.** Apps that support landscape redraw; portrait-only apps don't. Screenshots stay in the device's own frame, so read positions again with `ui` after rotating.
- **Coming back to an app.** `launch --keep` (MCP: `restart: false`) brings a running app to the front as it was. Plain `launch` restarts it.
- **The guest blocks some folders.** macOS privacy protection stops SSH from reading the guest's Desktop, Documents and Downloads. wsm-sim works in `/tmp/wsm-sim`.
- **Shared simulator.** Every session that drives the same simulator sees the same screen. Coordinate between agents and people before tapping. `erase`, `biometric`, `privacy` and `settings` change the device for everyone.
- **Face ID and Touch ID** use the Simulator's own notifications. `enroll` first, then `match` or `fail` while the app is asking.
- **Action log.** Taps, swipes, keys, launches and URLs opened go to `actions.jsonl` in `%LOCALAPPDATA%\wsm-sim` (`~/.wsm-sim` elsewhere, or `WSM_SIM_HOME`), which the live view reads. It keeps the last 200 entries and never the text typed.
- **macOS 27 is experimental in WSM.** wsm-sim works the same on a macOS 27 guest, and `doctor` says when it is on one. Xcode 27 and later need Apple silicon, so an Intel guest keeps Xcode 26 and its iOS 26 simulators. If that Xcode won't run on macOS 27, `doctor` says so. After WSM builds macOS 27, check `doctor` again: Accessibility access for SSH may need granting a second time.
- **Never force-kill QEMU** to stop the VM. Quit it from WSM.

## License

MIT, see [LICENSE](LICENSE).
