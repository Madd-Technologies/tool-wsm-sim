"""Talks to the macOS guest over SSH and drives the iOS Simulator there.

Everything runs through the system `ssh` and `scp` clients, so the only
requirement on the host is OpenSSH (built into Windows 10 and later, macOS
and Linux) and Python 3.9 or later.
"""

from __future__ import annotations

import hashlib
import json
import os
import shlex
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
        cmd = env + "osascript -l JavaScript " + self.agent_path() + " " + " ".join(shlex.quote(str(a)) for a in args)
        out = self.g.run(cmd, check=False).strip().splitlines()
        if not out:
            raise SimError("no answer from the guest agent")
        result = json.loads(out[-1])
        if not result.get("ok"):
            raise SimError(result.get("error", "failed") + (
                ("; on screen: " + ", ".join(result["candidates"][:30])) if result.get("candidates") else ""))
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
        devs = self.devices()
        if want:
            for d in devs:
                if want in (d["udid"], d["name"]):
                    return d
            raise SimError(f"no device named {want!r}; available: " + ", ".join(sorted({d['name'] for d in devs})))
        booted = [d for d in devs if d["state"] == "Booted"]
        if booted:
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
        if target["state"] != "Booted":
            self.g.run(f"xcrun simctl boot {u}", check=False)
        # bootstatus blocks until SpringBoard is up; the first boot of a runtime can take 20 minutes in a VM.
        self.g.run(f"xcrun simctl bootstatus {u} -b >/dev/null 2>&1; open -a Simulator --args -CurrentDeviceUDID {u}",
                   timeout=timeout, check=False)
        time.sleep(2)
        return self.device(u)

    def shutdown(self) -> None:
        self.g.run("xcrun simctl shutdown all", check=False)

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

    def launch(self, bundle: str, args: list[str] = ()) -> str:
        u = self.device()["udid"]
        return self.g.run(f"xcrun simctl launch --terminate-running-process {u} {shlex.quote(bundle)} "
                          + " ".join(shlex.quote(a) for a in args)).strip()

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
            w = self.g.run(f"sips -g pixelWidth {remote} | awk '/pixelWidth/ {{print $2}}'").strip()
            self._remember_scale(u, int(w))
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

    def full_width(self) -> int:
        """Width in pixels of a full-size screenshot (the coordinate frame)."""
        s = self.scale()
        return round(self.agent("ui", scale=s)["screen"]["points"]["w"] * s)

    def _remember_scale(self, udid: str, png_width: int) -> None:
        info = self.agent("ui")["screen"]
        pts = info["points"]["w"]
        if pts:
            self._scale_cache[udid] = round(png_width / pts, 4)

    def scale(self) -> float:
        u = self.device()["udid"]
        if u not in self._scale_cache:
            self._capture(u)
        return self._scale_cache[u]

    def ui(self) -> dict:
        return self.agent("ui", scale=self.scale())

    def tap(self, label: Optional[str] = None, x: Optional[float] = None, y: Optional[float] = None, index: int = 0) -> dict:
        if label is not None:
            return self.agent("tap-label", label, str(index), scale=self.scale())
        if x is None or y is None:
            raise SimError("give a label, or both x and y")
        return self.agent("tap", str(x), str(y), scale=self.scale())

    def swipe(self, x1: float, y1: float, x2: float, y2: float, ms: int = 300) -> dict:
        return self.agent("swipe", str(x1), str(y1), str(x2), str(y2), str(ms), scale=self.scale())

    def scroll(self, direction: str = "down", amount: float = 0.5) -> dict:
        """Scroll the page: 'down' shows what's further down (drags up)."""
        s = self.scale()
        info = self.agent("ui", scale=s)["screen"]["points"]
        w, h = info["w"] * s, info["h"] * s
        cx, cy, d = w / 2, h / 2, h * min(max(amount, 0.1), 0.8) / 2
        x1, y1, x2, y2 = {
            "down": (cx, cy + d, cx, cy - d), "up": (cx, cy - d, cx, cy + d),
            "left": (cx + d, cy, cx - d, cy), "right": (cx - d, cy, cx + d, cy),
        }[direction]
        return self.swipe(x1, y1, x2, y2, 350)

    def type(self, text: str) -> dict:
        return self.agent("type", text)

    def key(self, name: str) -> dict:
        return self.agent("key", name)

    def home(self) -> dict:
        return self.agent("home")

    def wait_for(self, label: str, timeout: float = 30) -> dict:
        end = time.time() + timeout
        last: list[str] = []
        while time.time() < end:
            els = self.ui()["elements"]
            for e in els:
                if label.lower() in e["label"].lower():
                    return e
            last = [e["label"] for e in els]
            time.sleep(1)
        raise SimError(f'"{label}" did not appear within {timeout:g} s; on screen: ' + ", ".join(last[:30]))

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


def png_size(png: bytes) -> tuple[int, int]:
    if png[:8] != b"\x89PNG\r\n\x1a\n":
        raise SimError("the screenshot isn't a PNG")
    return struct.unpack(">II", png[16:24])
