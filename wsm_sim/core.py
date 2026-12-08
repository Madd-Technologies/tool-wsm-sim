"""Talks to the macOS guest over SSH and drives the iOS Simulator there.

Everything runs through the system `ssh` and `scp` clients, so the only
requirement on the host is OpenSSH (built into Windows 10 and later, macOS
and Linux) and Python 3.10 or later.
"""

from __future__ import annotations

import hashlib
import json
import os
import shlex
import shutil
import struct
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

AGENT_SOURCE = Path(__file__).with_name("guest") / "simagent.js"
SIMULATOR_BUNDLE = "com.apple.iphonesimulator"


class SimError(RuntimeError):
    """A failure worth showing to the person or agent as is."""


def _default_key() -> str:
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA", "")
        return str(Path(base) / "Programs" / "WSM" / "runtime" / "config" / "guest" / "id_ed25519")
    return str(Path.home() / ".wsm" / "guest" / "id_ed25519")


@dataclass
class Config:
    host: str = os.environ.get("WSM_SIM_HOST", "127.0.0.1")
    port: int = int(os.environ.get("WSM_SIM_PORT", "2222"))
    user: str = os.environ.get("WSM_SIM_USER", "wsm")
    key: str = os.environ.get("WSM_SIM_KEY", _default_key())
    device: Optional[str] = os.environ.get("WSM_SIM_DEVICE") or None
    timeout: int = int(os.environ.get("WSM_SIM_TIMEOUT", "180"))


def _ssh_exe() -> str:
    # Prefer Windows' own OpenSSH: an ssh from Git Bash or MSYS would treat "NUL" as a file name.
    if os.name == "nt":
        own = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "OpenSSH" / "ssh.exe"
        if own.exists():
            return str(own)
    return "ssh"


def _no_window() -> dict:
    # Never flash a console window on Windows, even from a background process.
    if os.name == "nt":
        return {"creationflags": 0x08000000}  # CREATE_NO_WINDOW
    return {}


class Guest:
    """An SSH connection to the WSM macOS guest."""

    def __init__(self, config: Optional[Config] = None):
        self.c = config or Config()

    def _ssh_args(self) -> list[str]:
        return [
            "-i", self.c.key,
            "-o", "BatchMode=yes",
            "-o", "ConnectTimeout=10",
            "-o", "StrictHostKeyChecking=no",
            "-o", f"UserKnownHostsFile={'NUL' if os.name == 'nt' else '/dev/null'}",
            "-o", "LogLevel=ERROR",
        ]

    def run(self, command: str, stdin: Optional[bytes] = None, timeout: Optional[int] = None, check: bool = True) -> str:
        if not Path(self.c.key).exists():
            raise SimError(f"SSH key not found at {self.c.key}. Set WSM_SIM_KEY to the guest's private key.")
        args = [_ssh_exe(), *self._ssh_args(), "-p", str(self.c.port), f"{self.c.user}@{self.c.host}", command]
        try:
            p = subprocess.run(
                args, input=stdin, capture_output=True, timeout=timeout or self.c.timeout, **_no_window()
            )
        except subprocess.TimeoutExpired:
            raise SimError(f"timed out after {timeout or self.c.timeout} s: {command[:80]}")
        out = p.stdout.decode("utf-8", "replace")
        err = p.stderr.decode("utf-8", "replace").strip()
        if p.returncode == 255 and ("Connection refused" in err or "timed out" in err):
            raise SimError(
                "macOS isn't reachable over SSH. Start it from WSM (open any Mac app and keep it open), then retry."
            )
        if check and p.returncode != 0:
            raise SimError((err or out).strip()[-2000:] or f"command failed ({p.returncode})")
        return out

    def fetch(self, remote: str) -> bytes:
        args = [_ssh_exe(), *self._ssh_args(), "-p", str(self.c.port), f"{self.c.user}@{self.c.host}", f"cat {shlex.quote(remote)}"]
        p = subprocess.run(args, capture_output=True, timeout=120, **_no_window())
        if p.returncode != 0:
            raise SimError(p.stderr.decode("utf-8", "replace").strip() or "could not read " + remote)
        return p.stdout

    def put(self, data: bytes, remote: str) -> None:
        self.run(f"mkdir -p {shlex.quote(str(Path(remote).parent.as_posix()))} && cat > {shlex.quote(remote)}", stdin=data, timeout=600)


class Simulator:
    """The iOS Simulator inside the guest."""

    def __init__(self, config: Optional[Config] = None):
        self.g = Guest(config)
        self.c = self.g.c
        self._agent: Optional[str] = None
        self._scale_cache: dict[str, float] = {}
        self._booted: Optional[tuple[float, dict]] = None  # (when, device): saves a simctl call per action
        self._recording: dict[str, str] = {}

    # ---------- guest agent ----------

    def agent_path(self) -> str:
        if self._agent:
            return self._agent
        data = AGENT_SOURCE.read_bytes()
        digest = hashlib.sha256(data).hexdigest()[:12]
        remote = f"/tmp/wsm-sim/simagent-{digest}.js"
        if self.g.run(f"test -f {remote} && echo yes || echo no").strip() != "yes":
            self.g.put(data, remote)
        self._agent = remote
        return remote

    def agent(self, *args: str, scale: Optional[float] = None) -> dict:
        env = f"WSM_SIM_SCALE={scale} " if scale else ""
        try:
            env += f"WSM_SIM_WINDOW={shlex.quote(self.device()['name'])} "
        except SimError:
            pass
        cmd = env + "osascript -l JavaScript " + self.agent_path() + " " + " ".join(shlex.quote(str(a)) for a in args)
        out = self.g.run(cmd, check=False).strip().splitlines()
        if not out:
            raise SimError("no answer from the guest agent")
        result = json.loads(out[-1])
        if not result.get("ok"):
            raise SimError(result.get("error", "failed") + (
                ("; on screen: " + summarize_labels(result["candidates"])) if result.get("candidates") else ""))
        return result

    # ---------- devices ----------

    def devices(self) -> list[dict]:
        data = json.loads(self.g.run("xcrun simctl list devices available -j"))
        out = []
        for runtime, devs in data.get("devices", {}).items():
            for d in devs:
                out.append({
                    "name": d["name"], "udid": d["udid"], "state": d["state"],
                    "runtime": runtime.rsplit(".", 1)[-1].replace("-", " ", 1).replace("-", "."),
                })
        return out

    def device(self, want: Optional[str] = None) -> dict:
        want = want or self.c.device
        if not want and self._booted and time.time() - self._booted[0] < 20:
            return self._booted[1]
        devs = self.devices()
        if want:
            for d in devs:
                if want in (d["udid"], d["name"]):
                    return d
            raise SimError(f"no device named {want!r}; available: " + ", ".join(sorted({d['name'] for d in devs})))
        booted = [d for d in devs if d["state"] == "Booted"]
        if booted:
            self._booted = (time.time(), booted[0])
            return booted[0]
        raise SimError("no device is booted: run `wsm-sim boot` (or pass a device name)")

    def boot(self, want: Optional[str] = None, timeout: int = 1800) -> dict:
        devs = self.devices()
        target = None
        if want or self.c.device:
            target = self.device(want)
        else:
            booted = [d for d in devs if d["state"] == "Booted"]
            phones = [d for d in devs if d["name"].startswith("iPhone")]
            target = (booted or phones or devs or [None])[0]
        if not target:
            raise SimError("no simulator devices: install an iOS runtime in Xcode (Settings > Components)")
        u = target["udid"]
        self._booted = None
        if target["state"] != "Booted":
            self.g.run(f"xcrun simctl boot {u}", check=False)
        # bootstatus blocks until SpringBoard is up; the first boot of a runtime can take 20 minutes in a VM.
        self.g.run(f"xcrun simctl bootstatus {u} -b >/dev/null 2>&1; open -a Simulator --args -CurrentDeviceUDID {u}",
                   timeout=timeout, check=False)
        time.sleep(2)
        return self.device(u)

    def shutdown(self) -> None:
        self._booted = None
        self.g.run("xcrun simctl shutdown all", check=False)

    def erase(self, confirm: bool = False) -> None:
        """Wipe the device to factory state: every app, account and setting on it is lost."""
        if not confirm:
            raise SimError("erase wipes every app and account on the device; pass confirm=True (CLI: --yes) to do it")
        u = self.device()["udid"]
        self._booted = None
        self.g.run(f"xcrun simctl shutdown {u} >/dev/null 2>&1; xcrun simctl erase {u}", timeout=600)

    # ---------- apps ----------

    def install(self, source: str) -> dict:
        """Install a simulator build: a .app folder, a .tar.gz/.tgz/.zip holding one, or an http(s) URL to such an archive."""
        u = self.device()["udid"]
        work = f"/tmp/wsm-sim/install-{int(time.time())}"
        self.g.run(f"mkdir -p {work}")
        if source.startswith(("http://", "https://")):
            name = "build.zip" if source.split("?")[0].endswith(".zip") else "build.tar.gz"
            self.g.run(f"curl -fsSL -o {work}/{name} {shlex.quote(source)}", timeout=1800)
        else:
            p = Path(source)
            if not p.exists():
                raise SimError(f"{source} not found")
            if p.is_dir():
                import tarfile, io
                buf = io.BytesIO()
                with tarfile.open(fileobj=buf, mode="w:gz") as t:
                    t.add(str(p), arcname=p.name)
                name, data = "build.tar.gz", buf.getvalue()
            else:
                name, data = ("build.zip" if p.suffix == ".zip" else "build.tar.gz"), p.read_bytes()
            self.g.put(data, f"{work}/{name}")
        unpack = f"cd {work} && " + ("ditto -xk build.zip ." if name.endswith(".zip") else "tar -xzf build.tar.gz")
        self.g.run(unpack, timeout=600)
        app = self.g.run(f"find {work} -maxdepth 3 -name '*.app' -type d | head -1").strip()
        if not app:
            raise SimError("no .app found in the build (is it a simulator build?)")
        bundle = self.g.run(f"/usr/libexec/PlistBuddy -c 'Print CFBundleIdentifier' {shlex.quote(app + '/Info.plist')}").strip()
        archs = self.g.run(f"exe=$(/usr/libexec/PlistBuddy -c 'Print CFBundleExecutable' {shlex.quote(app + '/Info.plist')}); "
                           f"lipo -archs {shlex.quote(app)}/\"$exe\" 2>/dev/null", check=False).strip()
        host_arch = self.g.run("uname -m").strip()
        if archs and host_arch not in archs.split():
            raise SimError(f"the build has {archs} code but this Mac is {host_arch}; build it for the simulator with {host_arch} included")
        self.g.run(f"xcrun simctl install {u} {shlex.quote(app)}", timeout=900)
        self.g.run(f"rm -rf {work}", check=False)
        return {"bundle": bundle, "archs": archs, "device": u}

    def launch(self, bundle: str, args: list[str] = (), env: Optional[dict] = None, capture: bool = False,
               restart: bool = True) -> dict:
        """Launch the app. restart=True starts it fresh; restart=False brings a running app to the front as it was.
        env sets the app's environment; capture keeps its stdout and stderr for console()."""
        u = self.device()["udid"]
        pre = " ".join(f"SIMCTL_CHILD_{k}={shlex.quote(str(v))}" for k, v in (env or {}).items())
        out_opts = ""
        if capture:
            base = f"/tmp/wsm-sim/console-{u}-{bundle}"
            out_opts = f"--stdout={shlex.quote(base + '.out')} --stderr={shlex.quote(base + '.err')} "
            self.g.run(f"mkdir -p /tmp/wsm-sim && : > {shlex.quote(base + '.out')} && : > {shlex.quote(base + '.err')}")
        fresh = "--terminate-running-process " if restart else ""
        out = self.g.run(f"{pre} xcrun simctl launch {fresh}{out_opts}{u} {shlex.quote(bundle)} "
                         + " ".join(shlex.quote(a) for a in args)).strip()
        pid = out.rsplit(":", 1)[-1].strip()
        return {"bundle": bundle, "pid": int(pid) if pid.isdigit() else None, "captured": capture}

    def console(self, bundle: str, tail: int = 300) -> str:
        """stdout and stderr of an app launched with capture=True."""
        u = self.device()["udid"]
        base = shlex.quote(f"/tmp/wsm-sim/console-{u}-{bundle}")
        return self.g.run(f"for f in {base}.out {base}.err; do [ -s \"$f\" ] && echo \"== ${{f##*.}}\" && tail -n {int(tail)} \"$f\"; done; true",
                          check=False).strip() or "(no output captured; launch with capture=True)"

    def terminate(self, bundle: str) -> None:
        self.g.run(f"xcrun simctl terminate {self.device()['udid']} {shlex.quote(bundle)}", check=False)

    def uninstall(self, bundle: str) -> None:
        self.g.run(f"xcrun simctl uninstall {self.device()['udid']} {shlex.quote(bundle)}")

    def apps(self) -> list[str]:
        out = self.g.run(f"xcrun simctl listapps {self.device()['udid']} | plutil -convert json -o - -- -")
        data = json.loads(out)
        return sorted(k for k, v in data.items() if v.get("ApplicationType") == "User")

    def open_url(self, url: str) -> None:
        self.g.run(f"xcrun simctl openurl {self.device()['udid']} {shlex.quote(url)}")

    def logs(self, bundle: str, seconds: int = 120, grep: Optional[str] = None) -> str:
        u = self.device()["udid"]
        exe = self.g.run(
            f"c=$(xcrun simctl get_app_container {u} {shlex.quote(bundle)} app) && "
            f"/usr/libexec/PlistBuddy -c 'Print CFBundleExecutable' \"$c/Info.plist\"").strip()
        pred = f'process == "{exe}"'
        out = self.g.run(
            f"xcrun simctl spawn {u} log show --last {int(seconds)}s --style compact --predicate {shlex.quote(pred)}",
            timeout=300, check=False)
        lines = out.splitlines()
        if grep:
            lines = [l for l in lines if grep.lower() in l.lower()]
        return "\n".join(lines[-400:])

    # ---------- screen ----------

    def _capture(self, u: str) -> str:
        remote = f"/tmp/wsm-sim/shot-{u}.png"
        self.g.run(f"mkdir -p /tmp/wsm-sim && xcrun simctl io {u} screenshot {remote} >/dev/null 2>&1")
        if u not in self._scale_cache:
            # The longer sides, so a rotated window gives the same scale (screenshots stay in the device's frame).
            dims = self.g.run(f"sips -g pixelWidth -g pixelHeight {remote} | awk '/pixel/ {{print $2}}'").split()
            pts = self.agent("screen")["screen"]["points"]
            if dims and max(pts["w"], pts["h"]):
                self._scale_cache[u] = round(max(int(n) for n in dims) / max(pts["w"], pts["h"]), 4)
        return remote

    def screenshot(self, max_width: Optional[int] = None, jpeg: bool = False) -> bytes:
        """A screenshot of the device. With max_width or jpeg it is shrunk in the guest (sips) to save bytes;
        tap coordinates stay in the full-size frame, so scale them by full width / max_width."""
        u = self.device()["udid"]
        remote = self._capture(u)
        if not max_width and not jpeg:
            return self.g.fetch(remote)
        small = f"/tmp/wsm-sim/shot-{u}-small." + ("jpg" if jpeg else "png")
        opts = (f"-Z {int(max_width)} " if max_width else "") + ("-s format jpeg -s formatOptions 75 " if jpeg else "")
        self.g.run(f"sips {opts}{remote} --out {small} >/dev/null")
        return self.g.fetch(small)

    def screen(self) -> dict:
        """The device screen: window title, size in points, scale and size in screenshot pixels."""
        return self.agent("screen", scale=self.scale())["screen"]

    def full_width(self) -> int:
        """Width in pixels of a full-size screenshot (the coordinate frame)."""
        return self.screen()["pixels"]["w"]

    def scale(self) -> float:
        u = self.device()["udid"]
        if u not in self._scale_cache:
            self._capture(u)
        return self._scale_cache[u]

    def ui(self, all: bool = False, visible: bool = True, text: Optional[str] = None, role: Optional[str] = None) -> dict:
        """On-screen elements. all adds controls without a label; visible drops elements scrolled off screen;
        text and role filter (text matches part of the label, case-insensitive)."""
        r = self.agent("ui", *(["all"] if all else []), scale=self.scale())
        px = r["screen"].get("pixels") or {}
        els = r["elements"]
        if visible and px:
            els = [e for e in els if 0 <= e["x"] <= px["w"] and 0 <= e["y"] <= px["h"]]
        if text:
            els = [e for e in els if text.lower() in e["label"].lower()]
        if role:
            els = [e for e in els if e["role"].lower() == role.lower()]
        r["elements"] = els
        return r

    def find(self, text: str, role: Optional[str] = None) -> list[dict]:
        return self.ui(text=text, role=role)["elements"]

    # ---------- touch and keys ----------

    def tap(self, label: Optional[str] = None, x: Optional[float] = None, y: Optional[float] = None,
            index: int = 0, role: Optional[str] = None, exact: bool = False) -> dict:
        if label is not None:
            return self.agent("tap-label", label, str(index), role or "", "exact" if exact else "", scale=self.scale())
        if x is None or y is None:
            raise SimError("give a label, or both x and y")
        return self.agent("tap", str(x), str(y), scale=self.scale())

    def _point(self, label: Optional[str], x: Optional[float], y: Optional[float], index: int = 0) -> tuple[float, float]:
        if label is not None:
            hits = self.find(label)
            exact = [e for e in hits if e["label"].lower() == label.lower()]
            hits = exact or hits
            if len(hits) <= index:
                raise SimError(f'no element matches "{label}"')
            return hits[index]["x"], hits[index]["y"]
        if x is None or y is None:
            raise SimError("give a label, or both x and y")
        return x, y

    def double_tap(self, label: Optional[str] = None, x: Optional[float] = None, y: Optional[float] = None, index: int = 0) -> dict:
        px, py = self._point(label, x, y, index)
        return self.agent("double-tap", str(px), str(py), scale=self.scale())

    def long_press(self, label: Optional[str] = None, x: Optional[float] = None, y: Optional[float] = None,
                   ms: int = 800, index: int = 0) -> dict:
        px, py = self._point(label, x, y, index)
        return self.agent("long-press", str(px), str(py), str(int(ms)), scale=self.scale())

    def swipe(self, x1: float, y1: float, x2: float, y2: float, ms: int = 300) -> dict:
        return self.agent("swipe", str(x1), str(y1), str(x2), str(y2), str(ms), scale=self.scale())

    def scroll(self, direction: str = "down", amount: float = 0.5, pixels: Optional[dict] = None) -> dict:
        """Scroll the page: 'down' shows what's further down (drags up)."""
        px = pixels or self.screen()["pixels"]
        w, h = px["w"], px["h"]
        cx, cy = w / 2, h / 2
        dv, dh = h * min(max(amount, 0.1), 0.8) / 2, w * min(max(amount, 0.1), 0.8) / 2
        try:
            x1, y1, x2, y2 = {
                "down": (cx, cy + dv, cx, cy - dv), "up": (cx, cy - dv, cx, cy + dv),
                "left": (cx + dh, cy, cx - dh, cy), "right": (cx - dh, cy, cx + dh, cy),
            }[direction]
        except KeyError:
            raise SimError("direction must be down, up, left or right")
        return self.swipe(x1, y1, x2, y2, 350)

    def scroll_to(self, text: str, direction: str = "down", max_swipes: int = 10) -> dict:
        """Scroll until an element whose label contains text is on screen, and return it."""
        before = None
        needle = text.lower()
        for _ in range(max_swipes + 1):
            r = self.ui()  # one walk of the screen per swipe
            hits = [e for e in r["elements"] if needle in e["label"].lower()]
            if hits:
                return hits[0]
            sig = tuple(e["label"] for e in r["elements"])
            if sig == before:
                break  # the page stopped moving
            before = sig
            self.scroll(direction, 0.6, r["screen"].get("pixels"))
            time.sleep(0.3)
        raise SimError(f'"{text}" not found after scrolling {direction}')

    def type(self, text: str) -> dict:
        return self.agent("type", text)

    def key(self, combo: str) -> dict:
        """A key or combo: return, escape, delete, tab, space, arrows, home, end, pageup, pagedown, or e.g. cmd+a."""
        return self.agent("key", combo)

    def home(self) -> dict:
        return self.agent("home")

    def rotate(self, direction: str = "right") -> dict:
        if direction not in ("left", "right"):
            raise SimError("direction must be left or right")
        return self.agent("rotate", direction)

    def shake(self) -> dict:
        return self.agent("shake")

    def wait_for(self, label: str, timeout: float = 30) -> dict:
        end = time.time() + timeout
        last: list[str] = []
        while True:
            els = self.ui()["elements"]
            for e in els:
                if label.lower() in e["label"].lower():
                    return e
            last = [e["label"] for e in els]
            if time.time() >= end:
                break
            time.sleep(0.7)
        raise SimError(f'"{label}" did not appear within {timeout:g} s; on screen: ' + summarize_labels(last))

    def wait_gone(self, label: str, timeout: float = 30) -> dict:
        end = time.time() + timeout
        while True:
            if not self.find(label):
                return {"ok": True, "gone": label}
            if time.time() >= end:
                break
            time.sleep(0.7)
        raise SimError(f'"{label}" was still on screen after {timeout:g} s')

    def assert_visible(self, label: str, timeout: float = 0) -> dict:
        return self.wait_for(label, timeout)

    def assert_not_visible(self, label: str, timeout: float = 0) -> dict:
        return self.wait_gone(label, timeout)

    # ---------- device state ----------

    def _simctl(self, *parts: str, timeout: Optional[int] = None) -> str:
        u = self.device()["udid"]
        sub, rest = parts[0], parts[1:]
        return self.g.run(f"xcrun simctl {sub} {u} " + " ".join(rest), timeout=timeout).strip()

    def appearance(self, mode: Optional[str] = None) -> str:
        """Get, or set to light or dark, the system appearance."""
        if mode is None:
            return self._simctl("ui", "appearance")
        if mode not in ("light", "dark"):
            raise SimError("appearance is light or dark")
        self._simctl("ui", "appearance", mode)
        return mode

    CONTENT_SIZES = ("extra-small", "small", "medium", "large", "extra-large", "extra-extra-large",
                     "extra-extra-extra-large", "accessibility-medium", "accessibility-large",
                     "accessibility-extra-large", "accessibility-extra-extra-large",
                     "accessibility-extra-extra-extra-large", "increment", "decrement")

    def content_size(self, size: Optional[str] = None) -> str:
        """Get or set Dynamic Type (the text size): large is the default; accessibility-* are the largest."""
        if size is None:
            return self._simctl("ui", "content_size")
        if size not in self.CONTENT_SIZES:
            raise SimError("content size is one of: " + ", ".join(self.CONTENT_SIZES))
        self._simctl("ui", "content_size", size)
        return size

    def increase_contrast(self, on: Optional[bool] = None) -> str:
        if on is None:
            return self._simctl("ui", "increase_contrast")
        self._simctl("ui", "increase_contrast", "enabled" if on else "disabled")
        return "enabled" if on else "disabled"

    KEYBOARD_KEYS = ("KeyboardAutocorrection", "KeyboardAutocapitalization", "KeyboardCheckSpelling", "KeyboardPrediction")

    def autocorrect(self, on: Optional[bool] = None) -> str:
        """Get, or turn off (for exact typing in tests) or back on, autocorrect, auto-capitalisation, spell check
        and predictions. "on" removes the overrides, restoring iOS's defaults. Fields that ask for
        capitalisation themselves may still capitalise."""
        u = self.device()["udid"]
        d = f"xcrun simctl spawn {u} defaults"
        if on is None:
            v = self.g.run(f"{d} read com.apple.Preferences KeyboardAutocorrection 2>/dev/null || echo default", check=False).strip()
            return "off" if v == "0" else "on"
        if on:
            cmd = "; ".join(f"{d} delete com.apple.Preferences {k} 2>/dev/null" for k in self.KEYBOARD_KEYS)
        else:
            cmd = "; ".join(f"{d} write com.apple.Preferences {k} -bool NO" for k in self.KEYBOARD_KEYS)
        self.g.run(cmd + "; true")
        return "on" if on else "off"

    def location(self, lat: Optional[float] = None, lon: Optional[float] = None) -> str:
        """Set the device's GPS position, or clear it with no arguments."""
        if lat is None or lon is None:
            self._simctl("location", "clear")
            return "cleared"
        self._simctl("location", "set", f"{float(lat)},{float(lon)}")
        return f"{float(lat)},{float(lon)}"

    PRIVACY_SERVICES = ("all", "calendar", "contacts-limited", "contacts", "location", "location-always",
                        "photos-add", "photos", "media-library", "microphone", "motion", "reminders", "siri", "camera")

    def privacy(self, action: str, service: str, bundle: Optional[str] = None) -> str:
        """grant, revoke or reset a permission (camera, photos, location, contacts, microphone, ...) for an app,
        so tests skip or exercise the permission prompt."""
        if action not in ("grant", "revoke", "reset"):
            raise SimError("action is grant, revoke or reset")
        if service not in self.PRIVACY_SERVICES:
            raise SimError("service is one of: " + ", ".join(self.PRIVACY_SERVICES))
        if action != "reset" and not bundle:
            raise SimError("grant and revoke need a bundle id")
        self._simctl("privacy", action, service, *( [shlex.quote(bundle)] if bundle else []))
        return f"{action} {service}" + (f" for {bundle}" if bundle else "")

    def push(self, bundle: str, payload: dict) -> str:
        """Deliver a push notification to an app. payload is the APNs JSON, e.g. {"aps": {"alert": "Hi"}}."""
        if "aps" not in payload:
            payload = {"aps": payload}
        remote = f"/tmp/wsm-sim/push-{int(time.time() * 1000)}.json"
        self.g.put(json.dumps(payload).encode("utf-8"), remote)
        self._simctl("push", shlex.quote(bundle), remote)
        self.g.run(f"rm -f {remote}", check=False)
        return "delivered"

    def status_bar(self, clear: bool = False, time_text: str = "9:41", battery: int = 100, wifi_bars: int = 3,
                   cellular_bars: int = 4, operator: str = "") -> str:
        """Pin the status bar for clean screenshots (9:41, full battery and signal), or clear the override."""
        if clear:
            self._simctl("status_bar", "clear")
            return "cleared"
        self._simctl("status_bar", "override", "--time", shlex.quote(time_text), "--batteryState", "charged",
                     "--batteryLevel", str(int(battery)), "--wifiMode", "active", "--wifiBars", str(int(wifi_bars)),
                     "--cellularMode", "active", "--cellularBars", str(int(cellular_bars)), "--dataNetwork", "wifi",
                     "--operatorName", shlex.quote(operator))
        return "overridden"

    def clipboard(self, text: Optional[str] = None) -> str:
        """Read the device's pasteboard, or set it to text."""
        u = self.device()["udid"]
        if text is None:
            return self.g.run(f"xcrun simctl pbpaste {u}", check=False)
        self.g.run(f"xcrun simctl pbcopy {u}", stdin=text.encode("utf-8"))
        return "copied"

    def add_media(self, path: str) -> str:
        """Add a photo or video from the host to the device's Photos library."""
        p = Path(path)
        if not p.is_file():
            raise SimError(f"{path} not found")
        remote = f"/tmp/wsm-sim/media-{int(time.time() * 1000)}{p.suffix.lower()}"
        self.g.put(p.read_bytes(), remote)
        self._simctl("addmedia", remote, timeout=300)
        self.g.run(f"rm -f {remote}", check=False)
        return f"added {p.name}"

    def biometric(self, action: str) -> str:
        """Face ID / Touch ID: enroll, unenroll, match (a successful scan) or fail (a failed scan)."""
        u = self.device()["udid"]
        n = f"xcrun simctl spawn {u} notifyutil"
        cmds = {
            "enroll": f"{n} -s com.apple.BiometricKit.enrollmentChanged 1 && {n} -p com.apple.BiometricKit.enrollmentChanged",
            "unenroll": f"{n} -s com.apple.BiometricKit.enrollmentChanged 0 && {n} -p com.apple.BiometricKit.enrollmentChanged",
            "match": f"{n} -p com.apple.BiometricKit_Sim.pearl.match && {n} -p com.apple.BiometricKit_Sim.fingerTouch.match",
            "fail": f"{n} -p com.apple.BiometricKit_Sim.pearl.nomatch && {n} -p com.apple.BiometricKit_Sim.fingerTouch.nomatch",
        }
        if action not in cmds:
            raise SimError("action is enroll, unenroll, match or fail")
        self.g.run(cmds[action])
        return action

    # ---------- video ----------

    def record_start(self) -> str:
        u = self.device()["udid"]
        if u in self._recording or self.g.run(f"test -f /tmp/wsm-sim/rec-{u}.pid && echo y || true").strip() == "y":
            raise SimError("already recording; call record_stop first")
        f, pid = f"/tmp/wsm-sim/rec-{u}.mp4", f"/tmp/wsm-sim/rec-{u}.pid"
        self.g.run(f"mkdir -p /tmp/wsm-sim && rm -f {f} && (nohup xcrun simctl io {u} recordVideo --codec=h264 --force {f} "
                   f">/tmp/wsm-sim/rec-{u}.log 2>&1 & echo $! > {pid})")
        time.sleep(1.0)
        self._recording[u] = f
        return "recording"

    def record_stop(self) -> bytes:
        """Stop recording and return the MP4."""
        u = self.device()["udid"]
        f, pid = f"/tmp/wsm-sim/rec-{u}.mp4", f"/tmp/wsm-sim/rec-{u}.pid"
        out = self.g.run(
            f"p=$(cat {pid} 2>/dev/null) || {{ echo none; exit 0; }}; kill -INT $p 2>/dev/null; "
            f"for i in $(seq 1 60); do kill -0 $p 2>/dev/null || break; sleep 0.25; done; rm -f {pid}; echo done",
            timeout=60).strip()
        self._recording.pop(u, None)
        if out == "none":
            raise SimError("not recording; call record_start first")
        return self.g.fetch(f)

    # ---------- watching the screen ----------

    def settle(self, timeout: float = 5, max_width: Optional[int] = None, jpeg: bool = False) -> dict:
        """Wait until the screen stops changing (two screenshots in a row are identical), then return that
        screenshot. Use after an action instead of a fixed sleep. Something that never stops moving (a spinner,
        a video) returns the last frame with stable=False when the timeout runs out."""
        u = self.device()["udid"]
        self._capture(u)  # makes sure the scale is known
        tries = max(2, int(float(timeout) / 0.3) + 1)
        d = "/tmp/wsm-sim"
        script = (
            f'prev=""; n=0; for i in $(seq 1 {tries}); do f={d}/settle-{u}-$((i % 2)).png; '
            f'xcrun simctl io {u} screenshot "$f" >/dev/null 2>&1 || continue; n=$i; h=$(md5 -q "$f"); '
            f'if [ "$h" = "$prev" ]; then echo "stable $i $f"; exit 0; fi; prev=$h; last=$f; done; echo "moving $n $last"'
        )
        t = time.time()
        out = self.g.run(script, timeout=int(timeout) + 60).strip().split()
        elapsed = round(time.time() - t, 2)
        if len(out) < 3:
            raise SimError("could not take screenshots")
        state, frames, path = out[0], int(out[1]), out[2]
        if max_width or jpeg:
            small = f"{d}/settle-{u}-small." + ("jpg" if jpeg else "png")
            opts = (f"-Z {int(max_width)} " if max_width else "") + ("-s format jpeg -s formatOptions 75 " if jpeg else "")
            self.g.run(f"sips {opts}{path} --out {small} >/dev/null")
            path = small
        return {"stable": state == "stable", "seconds": elapsed, "frames": frames, "image": self.g.fetch(path)}

    def watch(self, seconds: float = 3, interval_ms: int = 250, tap: Optional[str] = None) -> dict:
        """Sample the screen's elements for a few seconds and report what appeared and disappeared, and when.
        With tap, presses that label right after the first sample, to see what the tap does (toasts, spinners
        and errors that vanish before a screenshot would catch them)."""
        args = ["watch", str(float(seconds)), str(int(interval_ms))] + ([tap] if tap else [])
        r = self.agent(*args, scale=self.scale())
        timeline = diff_samples(r["samples"])
        return {"tapped": r.get("tapped"), "samples": len(r["samples"]),
                "seconds": r["samples"][-1]["t"] if r["samples"] else 0,
                "start": r["samples"][0]["labels"] if r["samples"] else [], "timeline": timeline}

    def burst(self, seconds: float = 2, frames: int = 12, columns: int = 4, width: int = 260,
              tap: Optional[str] = None, ffmpeg: Optional[str] = None) -> dict:
        """Record the screen for a few seconds (optionally tapping a label first) and return one contact-sheet
        image of evenly spaced frames, left to right, top to bottom, with their times. Shows an animation,
        layout jump or flicker in a single image. Needs ffmpeg on the host (WSM_SIM_FFMPEG or PATH)."""
        exe = ffmpeg or os.environ.get("WSM_SIM_FFMPEG") or shutil.which("ffmpeg")
        if not exe:
            raise SimError("burst needs ffmpeg on this computer: install it (winget install Gyan.FFmpeg) "
                           "or set WSM_SIM_FFMPEG to its path")
        seconds = min(max(float(seconds), 0.5), 15)
        frames = min(max(int(frames), 2), 36)
        columns = min(max(int(columns), 1), frames)
        started = time.time()
        self.record_start()
        try:
            # The recorder's first frame comes about a third of a second after the start command;
            # the sheet begins at the tap (or now), so skip what came before.
            offset = max(0.0, time.time() - started - 0.35)
            if tap:
                self.tap(tap)
            time.sleep(seconds)
        finally:
            mp4 = self.record_stop()
        import tempfile
        with tempfile.TemporaryDirectory(prefix="wsm-sim-") as tmp:
            src, out = Path(tmp) / "burst.mp4", Path(tmp) / "sheet.jpg"
            src.write_bytes(mp4)
            cmd = burst_command(exe, str(src), str(out), seconds, frames, columns, width, offset)
            p = subprocess.run(cmd, capture_output=True, timeout=120, **_no_window())
            if p.returncode != 0 or not out.exists():
                raise SimError("ffmpeg failed: " + p.stderr.decode("utf-8", "replace").strip()[-600:])
            image = out.read_bytes()
        step = seconds / frames
        rows = -(-frames // columns)
        return {"image": image, "frames": frames, "columns": columns, "rows": rows,
                "times": [round(i * step, 2) for i in range(frames)], "video_bytes": len(mp4)}

    # ---------- app data and diagnostics ----------

    def container(self, bundle: str, kind: str = "data") -> str:
        """The app's folder in the guest: app (the bundle), data (Documents, Library), or a group id."""
        return self._simctl("get_app_container", shlex.quote(bundle), shlex.quote(kind))

    def files(self, bundle: str, path: str = "", depth: int = 3) -> str:
        """List files in the app's data container (sizes and paths relative to it)."""
        root = self.container(bundle) + ("/" + path.strip("/") if path else "")
        return self.g.run(f"cd {shlex.quote(root)} && find . -maxdepth {int(depth)} -type f -exec ls -ln {{}} + "
                          f"| awk '{{print $5, $9}}' | head -500", check=False).strip()

    def pull(self, bundle: str, path: str) -> bytes:
        """Read a file from the app's data container, e.g. Library/Preferences/<bundle>.plist."""
        if ".." in Path(path).parts:
            raise SimError("path must stay inside the container")
        return self.g.fetch(self.container(bundle) + "/" + path.lstrip("/"))

    def defaults(self, bundle: str) -> dict:
        """The app's UserDefaults as JSON (values that aren't JSON types come back as strings)."""
        plist = shlex.quote(self.container(bundle) + f"/Library/Preferences/{bundle}.plist")
        out = self.g.run(f"[ -f {plist} ] || {{ echo '{{}}'; exit 0; }}; plutil -convert json -r -o - {plist} 2>/dev/null "
                         f"|| plutil -p {plist}", check=False)
        try:
            return json.loads(out)
        except ValueError:
            return {"_text": out.strip()}

    def _executable(self, bundle: str) -> str:
        app = self.container(bundle, "app")
        return self.g.run(f"/usr/libexec/PlistBuddy -c 'Print CFBundleExecutable' {shlex.quote(app + '/Info.plist')}").strip()

    def crashes(self, bundle: str, latest: bool = False) -> str:
        """The app's crash reports: a list, or with latest=True the newest report's text."""
        exe = shlex.quote(self._executable(bundle))
        d = "~/Library/Logs/DiagnosticReports"
        if not latest:
            return self.g.run(f"ls -t {d} 2>/dev/null | grep -i -- ^{exe} | head -20", check=False).strip() or "(no crash reports)"
        return self.g.run(f"f=$(ls -t {d} 2>/dev/null | grep -i -- ^{exe} | head -1); [ -n \"$f\" ] && head -c 60000 {d}/\"$f\" "
                          f"|| echo '(no crash reports)'", check=False).strip()

    # ---------- checks ----------

    INTERACTIVE = {"button", "link", "checkbox", "radiobutton", "switch", "toggle", "slider", "textfield",
                   "securetextfield", "searchfield", "popupbutton", "menubutton", "tab", "incrementor", "textarea"}

    def audit(self) -> list[dict]:
        """Accessibility checks on the current screen: controls without a label, touch targets under 44 pt
        (Apple's minimum), and several controls sharing one label."""
        r = self.ui(all=True)
        scale = r["screen"]["scale"] or 3
        return audit_elements(r["elements"], scale, self.INTERACTIVE)

    # ---------- health ----------

    def doctor(self) -> list[tuple[str, bool, str]]:
        checks: list[tuple[str, bool, str]] = []
        try:
            arch = self.g.run("uname -m; sw_vers -productVersion").split()
            checks.append(("macOS reachable over SSH", True, f"macOS {arch[1]} ({arch[0]})"))
        except SimError as e:
            return [("macOS reachable over SSH", False, str(e))]
        x = self.g.run("xcodebuild -version 2>&1 | head -1", check=False).strip()
        checks.append(("Xcode", x.startswith("Xcode"), x or "not installed"))
        if "Bad CPU type" in x or (arch[0] == "x86_64" and x.startswith("Xcode 27")):
            checks.append(("Xcode runs on this CPU", False, "Xcode 27 and later are Apple silicon only; on an Intel guest use Xcode 26.x"))
        rt = self.g.run("xcrun simctl list runtimes 2>/dev/null | grep -c iOS", check=False).strip()
        checks.append(("iOS simulator runtime", rt not in ("", "0"), f"{rt} iOS runtime(s)" if rt not in ("", "0") else "none: Xcode > Settings > Components"))
        trusted = self.g.run("osascript -l JavaScript -e 'ObjC.import(\"ApplicationServices\"); $.AXIsProcessTrusted()'", check=False).strip()
        checks.append(("Accessibility access for SSH", trusted == "true",
                       "on" if trusted == "true" else "add /usr/libexec/sshd-keygen-wrapper in System Settings > Privacy & Security > Accessibility"))
        try:
            d = self.device()
            checks.append(("Booted device", True, f"{d['name']} ({d['runtime']})"))
        except SimError as e:
            checks.append(("Booted device", False, str(e)))
        return checks


def audit_elements(elements: list[dict], scale: float, interactive: set) -> list[dict]:
    issues: list[dict] = []
    seen: dict[str, list[dict]] = {}
    for e in elements:
        role = e["role"].lower()
        is_control = role in interactive
        where = {"role": e["role"], "label": e["label"], "x": e["x"], "y": e["y"]}
        if not e["label"].strip() and (is_control or e.get("actions")):
            issues.append({"issue": "no label", "detail": "VoiceOver users can't tell what this control does", **where})
            continue
        if is_control:
            w, h = e["w"] / scale, e["h"] / scale
            if w < 44 or h < 44:
                issues.append({"issue": "small touch target",
                               "detail": f"{w:.0f}x{h:.0f} pt; Apple's minimum is 44x44 pt", **where})
            seen.setdefault(e["label"].strip().lower(), []).append(e)
    for label, group in seen.items():
        if len(group) > 1:
            issues.append({"issue": "shared label", "detail": f"{len(group)} controls are all called this",
                           "role": group[0]["role"], "label": group[0]["label"], "x": group[0]["x"], "y": group[0]["y"]})
    return issues


def diff_samples(samples: list[dict]) -> list[dict]:
    """Turn sampled label lists into a timeline of what appeared and what went away."""
    timeline: list[dict] = []
    if not samples:
        return timeline
    prev = list(samples[0]["labels"])
    for smp in samples[1:]:
        cur = list(smp["labels"])
        appeared = [x for x in dict.fromkeys(cur) if x not in prev]
        gone = [x for x in dict.fromkeys(prev) if x not in cur]
        if appeared or gone:
            timeline.append({"t": round(smp["t"], 2), "appeared": appeared, "gone": gone})
        prev = cur
    return timeline


def format_timeline(w: dict, width: int = 80) -> str:
    def short(x: str) -> str:
        x = " ".join(x.split())
        return x if len(x) <= width else x[: width - 3] + "..."
    lines = [f"watched {w['seconds']:.1f} s in {w['samples']} samples"
             + (f", after tapping {w['tapped']!r}" if w.get("tapped") else "")]
    if not w["timeline"]:
        lines.append("nothing on screen changed")
    for ev in w["timeline"][:60]:
        for x in ev["appeared"][:15]:
            lines.append(f"{ev['t']:5.2f}s + {short(x)}")
        for x in ev["gone"][:15]:
            lines.append(f"{ev['t']:5.2f}s - {short(x)}")
    return "\n".join(lines)


def burst_command(exe: str, src: str, out: str, seconds: float, frames: int, columns: int, width: int,
                  offset: float = 0.0) -> list[str]:
    """ffmpeg arguments for a contact sheet: frames evenly spaced over seconds from offset, tiled columns wide.
    The Simulator records a frame only when the screen changes, so the last frame is held to fill the time."""
    rows = -(-frames // columns)
    fps = frames / seconds
    vf = (f"tpad=stop_mode=clone:stop_duration={offset + seconds + 1:.2f},fps={fps:.4f},"
          f"trim=start={offset:.2f},setpts=PTS-STARTPTS,scale={int(width)}:-2,"
          f"tile={columns}x{rows}:padding=6:margin=6:color=white,format=yuvj420p")
    return [exe, "-hide_banner", "-loglevel", "error", "-y", "-i", src, "-vf", vf, "-frames:v", "1", "-q:v", "4", out]


def summarize_labels(labels: list[str], limit: int = 25, width: int = 60) -> str:
    """On-screen labels for an error message: one line each, shortened, without repeats."""
    out: list[str] = []
    for label in labels:
        one = " ".join(str(label).split())
        if len(one) > width:
            one = one[: width - 3] + "..."
        if one and one not in out:
            out.append(one)
    more = len(out) - limit
    return "; ".join(out[:limit]) + (f"; and {more} more" if more > 0 else "")


def format_ui(ui: dict) -> str:
    """A compact table of elements: about a third of the JSON's size, for people and agents."""
    lines = []
    for e in ui["elements"]:
        acts = " [" + ",".join(a.replace("AX", "").lower() for a in e["actions"]) + "]" if e["actions"] else ""
        label = e["label"].replace("\n", " ")
        if len(label) > 160:
            label = label[:157] + "..."
        lines.append(f'{e["x"]},{e["y"]} {e["role"]} "{label}"{acts}')
    px = ui.get("screen", {}).get("pixels")
    head = f"screen {px['w']}x{px['h']} px" if px else "screen"
    return head + f", {len(lines)} elements (x,y = centre in screenshot pixels)\n" + "\n".join(lines)


def png_size(png: bytes) -> tuple[int, int]:
    if png[:8] != b"\x89PNG\r\n\x1a\n":
        raise SimError("the screenshot isn't a PNG")
    return struct.unpack(">II", png[16:24])
