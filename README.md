# wsm-sim

Drive the iOS Simulator inside [WSM](https://github.com/mxhm11cr/WSM)'s macOS VM from Windows: install builds, launch apps, take screenshots, read what's on screen, and tap, swipe and type. You can use it two ways:

- **`wsm-sim`**, a command line for people and scripts.
- **An MCP server** (`wsm-sim mcp`), so AI coding agents such as Claude Code, Codex, Antigravity and Cursor can test iOS apps themselves.

It's pure Python (3.9+, standard library only) and talks to the guest over the SSH connection WSM already sets up. Nothing gets installed in macOS: a small JavaScript-for-Automation agent is uploaded to `/tmp` and run with `osascript`.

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
4. **A simulator build of your app** that includes x86_64 code. Expo/EAS builds with `"ios": {"simulator": true}` are universal and work. Device builds (`.ipa`) do not run in the Simulator.
5. **OpenSSH on the host.** It's built into Windows 10 and later.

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

## Command line

```powershell
wsm-sim doctor                       # checks SSH, Xcode, runtime, Accessibility, booted device
wsm-sim boot "iPhone 17 Pro"         # the first boot of a runtime can take 20 minutes in a VM
wsm-sim install .\MyApp.tar.gz       # .app folder, .tar.gz, .zip, or an https URL
wsm-sim launch com.example.myapp
wsm-sim screenshot -o home.png
wsm-sim ui                           # x,y  role  label  [press]
wsm-sim tap "Settings"               # by accessibility label (exact first, then substring)
wsm-sim tap --x 600 --y 1200         # or by screenshot pixel
wsm-sim scroll down
wsm-sim swipe 600 2000 600 800 --ms 250
wsm-sim tap "Search"; wsm-sim type "hello"; wsm-sim key return
wsm-sim wait "Welcome" --timeout 30
wsm-sim logs com.example.myapp --seconds 60 --grep error
wsm-sim open-url "myapp://settings"
wsm-sim shutdown
```

Add `--json` to any command for machine-readable output, and `--device NAME|UDID` to target a specific device.

## MCP server

The server speaks MCP over stdio and needs no dependencies. It provides these tools:

`sim_doctor`, `sim_devices`, `sim_boot`, `sim_install`, `sim_launch`, `sim_terminate`, `sim_apps`, `sim_open_url`, `sim_logs`, `sim_screenshot`, `sim_ui`, `sim_tap`, `sim_swipe`, `sim_scroll`, `sim_type`, `sim_key`, `sim_home`, `sim_wait_for`.

`sim_screenshot` returns a JPEG shrunk to 600 px wide, about 40 KB instead of over 1 MB, so it doesn't fill an agent's context. A note with it gives the factor that turns points read off the image into tap coordinates. Pass `full: true` for the full-size PNG. Agents usually do best with `sim_ui` plus `sim_tap` by label, keeping screenshots for checking how things look.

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
```

## Notes and limits

- **The window must stay at 100% zoom.** Taps map the device window's points to screenshot pixels with the scale measured from a screenshot, so resizing the Simulator window mid-run can throw taps off. Run `ui` again after resizing.
- **Typing uses the Mac keyboard.** `type` sends keystrokes to the Simulator. Tap a text field first. If the software keyboard hides itself, that's the Simulator's "Connect Hardware Keyboard" setting.
- **The guest blocks some folders.** macOS privacy protection stops SSH from reading the guest's Desktop, Documents and Downloads. wsm-sim works in `/tmp/wsm-sim`.
- **Shared simulator.** Every session that drives the same simulator sees the same screen. Coordinate between agents and people before tapping.
- **Never force-kill QEMU** to stop the VM. Quit it from WSM.

## License

MIT, see [LICENSE](LICENSE).
