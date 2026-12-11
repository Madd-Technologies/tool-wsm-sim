"""Talks to the macOS guest over SSH and drives the iOS Simulator there.

Everything runs through the system `ssh` and `scp` clients, so the only
requirement on the host is OpenSSH (built into Windows 10 and later, macOS
and Linux) and Python 3.10 or later.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import shutil
import struct
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

AGENT_SOURCE = Path(__file__).with_name("guest") / "simagent.js"
NETSNIFF_SOURCE = Path(__file__).with_name("guest") / "netsniff.py"
ACTIONS = {"tap", "tap-label", "double-tap", "long-press", "swipe", "type", "key", "home", "rotate", "shake"}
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


def state_dir() -> Path:
    """Where wsm-sim keeps host-side state (the action log the live view reads)."""
    if os.environ.get("WSM_SIM_HOME"):
        return Path(os.environ["WSM_SIM_HOME"])
    if os.name == "nt":
        return Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "wsm-sim"
    return Path.home() / ".wsm-sim"


def baseline_path(name: str, new: bool = False) -> Path:
    """A saved screen: a short name kept under the state folder, or the path of any PNG."""
    name = str(name).strip()
    if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}", name) and not name.lower().endswith(".png"):
        path = state_dir() / "baselines" / f"{name}.png"
    elif new:
        raise SimError("a saved screen's name is letters, digits, dots, dashes and underscores (up to 80)")
    else:
        path = Path(name).expanduser()
    if not new and not path.exists():
        have = ", ".join(b["name"] for b in list_baselines()) or "none yet"
        raise SimError(f'no saved screen "{name}" (saved: {have}); save one first')
    return path


def list_baselines() -> list[dict]:
    d = state_dir() / "baselines"
    out = []
    for p in sorted(d.glob("*.png")) if d.exists() else []:
        meta = {}
        if p.with_suffix(".json").exists():
            try:
                meta = json.loads(p.with_suffix(".json").read_text(encoding="utf-8"))
            except ValueError:
                pass
        out.append({"name": p.stem, "device": meta.get("device"), "pixels": meta.get("pixels"),
                    "saved": meta.get("saved")})
    return out


def delete_baseline(name: str) -> str:
    path = baseline_path(name)
    if path.parent != state_dir() / "baselines":
        raise SimError("only saved screens kept by wsm-sim can be deleted here")
    path.unlink()
    path.with_suffix(".json").unlink(missing_ok=True)
    return f'deleted saved screen "{path.stem}"'


def status_bar_points(w: int, h: int) -> int:
    """Height in points of the band holding the clock and battery: iPads 24, iPhones with a notch or
    Dynamic Island 62 in portrait, older iPhones 20, and none for a phone in landscape."""
    if min(w, h) >= 700:
        return 24
    if h > w:
        return 62 if h >= 812 else 20
    return 0


def labels_in(elements: list[dict], box: list[float], limit: int = 6) -> list[str]:
    """Labels of elements whose frame overlaps a box [x, y, w, h], smallest first (the most specific)."""
    x, y, w, h = box
    hits = []
    for e in elements:
        ex, ey = e["x"] - e.get("w", 0) / 2, e["y"] - e.get("h", 0) / 2
        if ex < x + w and x < ex + e.get("w", 0) and ey < y + h and y < ey + e.get("h", 0) and e["label"].strip():
            hits.append((e.get("w", 0) * e.get("h", 0), " ".join(e["label"].split())[:60]))
    out: list[str] = []
    for _, label in sorted(hits):
        if label not in out:
            out.append(label)
    return out[:limit]


def log_action(kind: str, **fields) -> None:
    """Append an action to the shared log, so a live view in another process can show what is being done.
    Typed text is never written, only its length."""
    try:
        d = state_dir()
        d.mkdir(parents=True, exist_ok=True)
        f = d / "actions.jsonl"
        if f.exists() and f.stat().st_size > 200_000:
            f.write_text("\n".join(f.read_text(encoding="utf-8").splitlines()[-200:]) + "\n", encoding="utf-8")
        with f.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"at": round(time.time(), 3), "kind": kind, **fields}) + "\n")
    except OSError:
        pass


def describe_action(args: tuple, result: dict) -> dict:
    """The fields the action log keeps for a guest agent command."""
    cmd, rest = args[0], [str(a) for a in args[1:]]
    num = lambda v: round(float(v), 1)
    if cmd == "tap-label":
        hit = result.get("tapped") or {}
        return {"kind": "tap", "label": rest[0][:60], "x": hit.get("x"), "y": hit.get("y")}
    if cmd == "tap":
        return {"kind": "tap", "x": num(rest[0]), "y": num(rest[1])}
    if cmd in ("double-tap", "long-press"):
        return {"kind": cmd, "x": num(rest[0]), "y": num(rest[1])}
    if cmd == "swipe":
        return {"kind": "swipe", "x": num(rest[0]), "y": num(rest[1]), "x2": num(rest[2]), "y2": num(rest[3])}
    if cmd == "type":
        return {"kind": "type", "chars": len(rest[0]) if rest else 0}
    if cmd in ("key", "rotate"):
        return {"kind": cmd, "detail": rest[0] if rest else ""}
    return {"kind": cmd}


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
        if not self._agent:
            self._agent = self._guest_file(AGENT_SOURCE)
        return self._agent

    def _guest_file(self, source: Path) -> str:
        """Copy a helper script to the guest once per version and return its path there."""
        data = source.read_bytes()
        digest = hashlib.sha256(data).hexdigest()[:12]
        remote = f"/tmp/wsm-sim/{source.stem}-{digest}{source.suffix}"
        if self.g.run(f"test -f {remote} && echo yes || echo no").strip() != "yes":
            self.g.put(data, remote)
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
        if args and args[0] in ACTIONS and result.get("ok"):
            log_action(**describe_action(args, result))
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
        log_action("launch", detail=bundle)
        return {"bundle": bundle, "pid": int(pid) if pid.isdigit() else None, "captured": capture}

    def console(self, bundle: str, tail: int = 300) -> str:
        """stdout and stderr of an app launched with capture=True."""
        u = self.device()["udid"]
        base = shlex.quote(f"/tmp/wsm-sim/console-{u}-{bundle}")
        return self.g.run(f"for f in {base}.out {base}.err; do [ -s \"$f\" ] && echo \"== ${{f##*.}}\" && tail -n {int(tail)} \"$f\"; done; true",
                          check=False).strip() or "(no output captured; launch with capture=True)"

    def terminate(self, bundle: str) -> None:
        log_action("terminate", detail=bundle)
        self.g.run(f"xcrun simctl terminate {self.device()['udid']} {shlex.quote(bundle)}", check=False)

    def uninstall(self, bundle: str) -> None:
        self.g.run(f"xcrun simctl uninstall {self.device()['udid']} {shlex.quote(bundle)}")

    def apps(self) -> list[str]:
        out = self.g.run(f"xcrun simctl listapps {self.device()['udid']} | plutil -convert json -o - -- -")
        data = json.loads(out)
        return sorted(k for k, v in data.items() if v.get("ApplicationType") == "User")

    def open_url(self, url: str) -> None:
        log_action("open-url", detail=url.split("?", 1)[0][:80])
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

    def ui(self, all: bool = False, visible: bool = True, text: Optional[str] = None, role: Optional[str] = None,
           remember: bool = False) -> dict:
        """On-screen elements. all adds controls without a label; visible drops elements scrolled off screen;
        text and role filter (text matches part of the label, case-insensitive). remember numbers the
        elements e1, e2, ... and keeps that list, so tap(ref=...) can press one of them later."""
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
        if remember:
            for i, e in enumerate(els, 1):
                e["ref"] = f"e{i}"
            try:
                d = state_dir()
                d.mkdir(parents=True, exist_ok=True)
                (d / "last-ui.json").write_text(json.dumps(
                    {"udid": self.device()["udid"], "at": round(time.time(), 1), "elements": els}), encoding="utf-8")
            except OSError:
                pass
        return r

    def find(self, text: str, role: Optional[str] = None) -> list[dict]:
        return self.ui(text=text, role=role)["elements"]

    # ---------- touch and keys ----------

    def tap(self, label: Optional[str] = None, x: Optional[float] = None, y: Optional[float] = None,
            index: int = 0, role: Optional[str] = None, exact: bool = False, ref: Optional[str] = None) -> dict:
        if ref:
            x, y = self.resolve_ref(ref)
        elif label is not None:
            return self.agent("tap-label", label, str(index), role or "", "exact" if exact else "", scale=self.scale())
        if x is None or y is None:
            raise SimError("give a label, or both x and y")
        return self.agent("tap", str(x), str(y), scale=self.scale())

    def resolve_ref(self, ref: str) -> tuple[float, float]:
        """Where an element from the last remembered ui list is now. It must still be on screen with the same
        role and label; when several match, the one nearest its old place."""
        ref = str(ref).strip().lstrip("@").lower()
        try:
            snap = json.loads((state_dir() / "last-ui.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raise SimError("no element list to take refs from: read the screen with sim_ui first")
        old = next((e for e in snap.get("elements", []) if e.get("ref") == ref), None)
        if old is None:
            raise SimError(f"no {ref} in the last sim_ui list (it had e1 to e{len(snap.get('elements', []))})")
        if snap.get("udid") != self.device()["udid"]:
            raise SimError("the last sim_ui list came from another device: read the screen again")
        now = [e for e in self.ui(all=True)["elements"] if e["role"] == old["role"] and e["label"] == old["label"]]
        if not now:
            raise SimError(f'{ref} ({old["role"]} "{old["label"][:60]}") is no longer on screen: read the screen again')
        best = min(now, key=lambda e: (e["x"] - old["x"]) ** 2 + (e["y"] - old["y"]) ** 2)
        return best["x"], best["y"]

    def _point(self, label: Optional[str], x: Optional[float], y: Optional[float], index: int = 0,
               ref: Optional[str] = None) -> tuple[float, float]:
        if ref:
            return self.resolve_ref(ref)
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

    def double_tap(self, label: Optional[str] = None, x: Optional[float] = None, y: Optional[float] = None, index: int = 0,
                   ref: Optional[str] = None) -> dict:
        px, py = self._point(label, x, y, index, ref)
        return self.agent("double-tap", str(px), str(py), scale=self.scale())

    def long_press(self, label: Optional[str] = None, x: Optional[float] = None, y: Optional[float] = None,
                   ms: int = 800, index: int = 0, ref: Optional[str] = None) -> dict:
        px, py = self._point(label, x, y, index, ref)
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
        r = self._settle_remote(timeout)
        path = r.pop("path")
        if max_width or jpeg:
            small = f"/tmp/wsm-sim/settle-{self.device()['udid']}-small." + ("jpg" if jpeg else "png")
            opts = (f"-Z {int(max_width)} " if max_width else "") + ("-s format jpeg -s formatOptions 75 " if jpeg else "")
            self.g.run(f"sips {opts}{path} --out {small} >/dev/null")
            path = small
        r["image"] = self.g.fetch(path)
        return r

    def _settle_remote(self, timeout: float = 5) -> dict:
        """settle without fetching: the settled full-size screenshot stays in the guest at path."""
        u = self.device()["udid"]
        self._capture(u)  # makes sure the scale is known
        # Three identical frames in a row: two can both catch the blank frame an app shows while it loads.
        tries = max(3, int(float(timeout) / 0.3) + 1)
        d = "/tmp/wsm-sim"
        script = (
            f'prev=""; same=0; n=0; for i in $(seq 1 {tries}); do f={d}/settle-{u}-$((i % 2)).png; '
            f'xcrun simctl io {u} screenshot "$f" >/dev/null 2>&1 || continue; n=$i; h=$(md5 -q "$f"); '
            f'if [ "$h" = "$prev" ]; then same=$((same + 1)); else same=0; fi; '
            f'if [ $same -ge 2 ]; then echo "stable $i $f"; exit 0; fi; prev=$h; last=$f; done; echo "moving $n $last"'
        )
        t = time.time()
        out = self.g.run(script, timeout=int(timeout) + 60).strip().split()
        elapsed = round(time.time() - t, 2)
        if len(out) < 3:
            raise SimError("could not take screenshots")
        return {"stable": out[0] == "stable", "seconds": elapsed, "frames": int(out[1]), "path": out[2]}

    # ---------- comparing with a saved screen ----------

    def baseline_save(self, name: str, settle: bool = True, timeout: float = 5) -> dict:
        """Save the screen now (settled first) as the known-good capture for compare."""
        path = baseline_path(name, new=True)
        d = self.device()
        st = self._settle_remote(timeout) if settle else {"stable": None, "path": self._capture(d["udid"])}
        png = self.g.fetch(st["path"])
        w, h = png_size(png)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(png)
        meta = {"device": d["name"], "runtime": d.get("runtime"), "pixels": [w, h],
                "saved": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "stable": st["stable"]}
        path.with_suffix(".json").write_text(json.dumps(meta, indent=1), encoding="utf-8")
        return {"path": str(path), **meta}

    def compare(self, name: str, ignore: list = (), ignore_labels: list = (), status_bar: bool = True,
                tolerance: int = 32, threshold: float = 0.0, settle: bool = True, timeout: float = 5) -> dict:
        """Compare the screen now with a saved capture (a name from baseline_save, or a PNG path).

        Both are shrunk to about one pixel per point in the guest and compared on this computer. The status
        bar (clock, battery, signal), the rectangles in ignore ([x, y, w, h] in screenshot pixels) and the
        elements whose label contains a text in ignore_labels are left out. Returns the share of the screen
        that changed, each changed region (screenshot pixels) with the labels found in it, and a picture:
        saved | now | changes in red. passed means changed_percent <= threshold."""
        from .compare import decode_png, diff, picture
        path = baseline_path(name)
        base = path.read_bytes()
        bw, bh = png_size(base)
        meta = {}
        if path.with_suffix(".json").exists():
            meta = json.loads(path.with_suffix(".json").read_text(encoding="utf-8"))
        u = self.device()["udid"]
        st = self._settle_remote(timeout) if settle else {"stable": None, "path": self._capture(u)}
        scale = self.scale()
        sw, sh = max(1, round(bw / scale)), max(1, round(bh / scale))
        digest = hashlib.sha256(base).hexdigest()[:12]
        remote_base = f"/tmp/wsm-sim/base-{digest}.png"
        if self.g.run(f"test -f {remote_base} && echo yes || echo no").strip() != "yes":
            self.g.put(base, remote_base)
        d = "/tmp/wsm-sim"
        dims = self.g.run(
            f"sips -g pixelWidth -g pixelHeight {st['path']} | awk '/pixel/ {{print $2}}'; "
            f"sips -s format png -z {sh} {sw} {remote_base} --out {d}/cmp-base-{u}.png >/dev/null && "
            f"sips -s format png -z {sh} {sw} {st['path']} --out {d}/cmp-now-{u}.png >/dev/null && echo done").split()
        if dims[:2] != [str(bw), str(bh)]:
            was = f" ({meta['device']})" if meta.get("device") else ""
            raise SimError(f"the saved screen is {bw}x{bh}{was} but this screen is {'x'.join(dims[:2])}: "
                           "compare needs the same device and orientation")
        if dims[-1:] != ["done"]:
            raise SimError("could not shrink the screenshots in the guest")
        _, _, a = decode_png(self.g.fetch(f"{d}/cmp-base-{u}.png"))
        _, _, b = decode_png(self.g.fetch(f"{d}/cmp-now-{u}.png"))
        f = bw / sw  # screenshot pixels per comparison pixel
        masks = [[v / f for v in r] for r in ignore]
        if status_bar:
            masks.append([0, 0, sw, status_bar_points(sw, sh)])
        elements = None
        if ignore_labels:
            elements = self.ui()["elements"]
            for e in elements:
                if any(t.lower() in e["label"].lower() for t in ignore_labels):
                    masks.append([(e["x"] - e["w"] / 2) / f, (e["y"] - e["h"] / 2) / f, e["w"] / f, e["h"] / f])
        r = diff(a, b, sw, sh, masks, int(tolerance))
        image = picture(a, b, sw, sh, r)
        found = []
        if r["regions"]:
            if elements is None:
                elements = self.ui()["elements"]
            for x, y, w, h in r["regions"]:
                box = [round(x * f), round(y * f), round(w * f), round(h * f)]
                found.append({"x": box[0], "y": box[1], "w": box[2], "h": box[3],
                              "labels": labels_in(elements, box)})
        return {"passed": r["percent"] <= float(threshold), "changed_percent": r["percent"],
                "changed_pixels": round(r["changed"] * f * f), "regions": found, "stable": st["stable"],
                "baseline": str(path), "baseline_device": meta.get("device"), "image": image,
                "compared_at": [sw, sh]}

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

    # ---------- network ----------

    NET_DIR = "/tmp/wsm-sim"

    def _net_paths(self) -> tuple[str, str]:
        return f"{self.NET_DIR}/net.jsonl", f"{self.NET_DIR}/net.err"

    def _net_running(self) -> bool:
        return self.g.run("pgrep -f 'netsniff-[0-9a-f]+[.]py' >/dev/null && echo y || true").strip() == "y"

    def network_start(self, minutes: float = 15) -> dict:
        """Start a passive log of the guest's network connections (the simulator's apps included): for each,
        the host name, port, bytes each way, timing and the process. Nothing is routed or changed, and no
        content is kept (only TLS server names, DNS answers and, for plain HTTP, method, path and status).
        It stops by itself after `minutes` (at most 60), or on network_stop."""
        minutes = min(max(float(minutes), 1), 60)
        log, err = self._net_paths()
        script = self._guest_file(NETSNIFF_SOURCE)
        if self._net_running():
            raise SimError("network capture is already running; use network_show or network_stop")
        if self.g.run("sudo -n true 2>/dev/null && echo y || true").strip() != "y":
            raise SimError("network capture needs passwordless sudo in the guest (to run tcpdump)")
        iface = self.g.run("route -n get default 2>/dev/null | awk '/interface:/ {print $2}'", check=False).strip() or "en0"
        self.g.run(f"mkdir -p {self.NET_DIR} && (nohup /usr/bin/python3 {script} {shlex.quote(iface)} {log} "
                   f"{int(minutes * 60)} >{err} 2>&1 &)")
        time.sleep(1.0)
        if not self._net_running():
            raise SimError("network capture did not start: " + (self.g.run(f"tail -5 {err}", check=False).strip() or "no error given"))
        log_action("network", detail="capture on")
        return {"capturing": True, "minutes": minutes, "interface": iface}

    def network_log(self) -> list[dict]:
        log, _ = self._net_paths()
        out = self.g.run(f"cat {log} 2>/dev/null", check=False)
        rows = []
        for line in out.splitlines():
            try:
                rows.append(json.loads(line))
            except ValueError:
                pass
        return rows

    def network_show(self, app: Optional[str] = None, host: Optional[str] = None, bundle: Optional[str] = None) -> dict:
        """Connections logged so far (each is written when it closes). app filters by process name, bundle by
        an installed app's executable, host by a substring of the host name."""
        if bundle:
            app = self._executable(bundle)
        return {"capturing": self._net_running(), "requests": filter_requests(self.network_log(), app, host)}

    def network_stop(self) -> dict:
        """Stop the capture and return every connection it saw, including those still open."""
        self.g.run("pkill -TERM -f 'netsniff-[0-9a-f]+[.]py' 2>/dev/null; true", check=False)
        for _ in range(20):
            if not self._net_running():
                break
            time.sleep(0.25)
        self.g.run("sudo -n pkill -f 'tcpdump -i [a-z0-9]+ -n -U -s 600' 2>/dev/null; true", check=False)
        log_action("network", detail="capture off")
        return {"capturing": False, "requests": self.network_log()}

    # ---------- performance ----------

    def _pid(self, bundle: str) -> tuple[str, int]:
        exe = self._executable(bundle)
        pid = self.g.run(f"pgrep -nf {shlex.quote('[.]app/' + exe + '$')} || true").strip()
        if not pid.isdigit():
            raise SimError(f"{bundle} is not running; launch it first")
        return exe, int(pid)

    def perf(self, bundle: str, seconds: float = 10, interval: float = 1.0) -> dict:
        """Sample a running app's CPU use and memory for a few seconds. CPU comes from the process's CPU time
        between samples (100% = one full core); memory is its resident size."""
        exe, pid = self._pid(bundle)
        n = max(2, int(float(seconds) / max(float(interval), 0.2)) + 1)
        script = (f'for i in $(seq 1 {n}); do t=$(perl -MTime::HiRes=time -e \'printf "%.3f", time\'); '
                  f'l=$(ps -o rss=,time= -p {pid}) || break; echo "$t $l"; if [ $i -lt {n} ]; then sleep {float(interval)}; fi; done')
        out = self.g.run(script, timeout=int(seconds) + 60)
        samples = parse_perf(out)
        if len(samples) < 2:
            raise SimError(f"{bundle} stopped while being measured")
        return {"bundle": bundle, "pid": pid, **summarize_perf(samples)}

    def launch_time(self, bundle: str, runs: int = 3, timeout: float = 20) -> dict:
        """Restart the app `runs` times and time each launch from screenshots: when the screen first changes
        (the app's first frame) and when it stops changing (ready). Accurate to about the 0.3 s between
        screenshots. It restarts the app, so don't use it while someone else is using that app."""
        u = self.device()["udid"]
        d = self.NET_DIR
        tries = max(4, int(float(timeout) / 0.25))
        q = shlex.quote(bundle)
        now = "perl -MTime::HiRes=time -e 'printf \"%.3f\", time'"
        script = (
            f'mkdir -p {d}; xcrun simctl terminate {u} {q} >/dev/null 2>&1; sleep 1.5; '
            f'xcrun simctl io {u} screenshot {d}/lt.png >/dev/null 2>&1; base=$(md5 -q {d}/lt.png); '
            f't0=$({now}); xcrun simctl launch {u} {q} >/dev/null || exit 3; first=""; prev=""; pt=""; '
            f'for i in $(seq 1 {tries}); do xcrun simctl io {u} screenshot {d}/lt.png >/dev/null 2>&1; t=$({now}); '
            f'h=$(md5 -q {d}/lt.png); if [ -z "$first" ] && [ "$h" != "$base" ]; then first=$t; fi; '
            f'if [ -n "$first" ] && [ "$h" = "$prev" ]; then echo "$t0 $first $pt"; exit 0; fi; prev=$h; pt=$t; done; '
            f'echo "$t0 ${{first:-none}} none"'
        )
        results = []
        for _ in range(min(max(int(runs), 1), 10)):
            parts = self.g.run(script, timeout=int(timeout) + 60).split()
            t0 = float(parts[0])
            first = None if parts[1] == "none" else round(float(parts[1]) - t0, 2)
            ready = None if parts[2] == "none" else round(float(parts[2]) - t0, 2)
            results.append({"first_frame": first, "ready": ready})
        log_action("launch", detail=f"{bundle} timed x{len(results)}")
        return {"bundle": bundle, "runs": results, **summarize_launches(results)}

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
        major = int(arch[1].split(".")[0]) if arch[1].split(".")[0].isdigit() else 0
        if major >= 27:
            checks.append(("macOS 27 (experimental in WSM)", True, f"build {self.g.run('sw_vers -buildVersion', check=False).strip()}; "
                           "report anything that works on macOS 26 but not here"))
        x = self.g.run("xcodebuild -version 2>&1 | head -1", check=False).strip()
        hint = "" if x.startswith("Xcode") or major < 27 else "; this Xcode may not run on macOS 27 yet: open it once in the Mac to see why"
        checks.append(("Xcode", x.startswith("Xcode"), (x or "not installed") + hint))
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
        if x.startswith("Xcode"):
            from .phones import Phones  # optional: a plugged-in device never fails the check
            try:
                phones = Phones(self).list()
                checks.append(("iPhones and iPads over USB", True, ", ".join(f'{p["name"]} ({p["os"]})' for p in phones)
                               or "none attached (optional: plug one in for sim_phone)"))
            except SimError as e:
                checks.append(("iPhones and iPads over USB", True, f"unknown ({e})"))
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


def filter_requests(rows: list[dict], app: Optional[str] = None, host: Optional[str] = None) -> list[dict]:
    a, h = (app or "").lower(), (host or "").lower()
    return [r for r in rows if (not a or a in (r.get("app") or "").lower()) and (not h or h in (r.get("host") or "").lower())]


def _size(n: int) -> str:
    return f"{n / 1048576:.1f} MB" if n >= 1048576 else f"{n / 1024:.1f} KB" if n >= 1024 else f"{n} B"


def format_requests(rows: list[dict], limit: int = 60) -> str:
    """The proxy's log as a per-host summary, then the latest requests, newest last."""
    if not rows:
        return "no connections logged yet (each one is written when it closes; network_stop adds those still open)"
    hosts: dict[str, dict] = {}
    for r in rows:
        k = f"{r.get('host')}:{r.get('port')}"
        e = hosts.setdefault(k, {"n": 0, "up": 0, "down": 0, "errors": 0, "ms": 0, "apps": set()})
        e["n"] += 1
        e["up"] += r.get("up", 0)
        e["down"] += r.get("down", 0)
        e["ms"] += r.get("ms", 0)
        e["errors"] += 1 if r.get("error") or (r.get("status") or 0) >= 400 else 0
        if r.get("app"):
            e["apps"].add(r["app"])
    lines = [f"{len(rows)} connection(s) to {len(hosts)} host(s)", "", "host                                         conns  sent      received  errors  apps"]
    for k, e in sorted(hosts.items(), key=lambda kv: -kv[1]["n"]):
        lines.append(f"{k[:44]:44} {e['n']:5}  {_size(e['up']):9} {_size(e['down']):9} {e['errors']:6}  {', '.join(sorted(e['apps']))[:40]}")
    lines += ["", "latest (when it started, how long it lasted):"]
    for r in rows[-limit:]:
        proto, port = r.get("proto") or r.get("scheme") or "tcp", r.get("port")
        std = {"https": 443, "quic": 443, "http": 80}.get(proto)
        what = (f"{r['method']} " if r.get("method") else "") + f"{proto}://{r.get('host')}" \
            + (f":{port}" if port and port != std else "") + (r.get("path") or "")
        tail = f" -> {r['status']}" if r.get("status") is not None else ""
        tail += f" ERROR {r['error']}" if r.get("error") else ""
        tail += " (still open)" if r.get("open") else ""
        lines.append(f"{r.get('t', 0):8.2f}s {r.get('ms', 0):6} ms  {(r.get('app') or '?')[:26]:26} "
                     f"{_size(r.get('up', 0)):>8} up {_size(r.get('down', 0)):>8} down  {what[:80]}{tail}")
    return "\n".join(lines)


def _cpu_seconds(t: str) -> float:
    total = 0.0
    for part in t.split(":"):
        total = total * 60 + float(part)
    return total


def parse_perf(out: str) -> list[tuple[float, int, float]]:
    """Lines of `<epoch> <rss KB> <cpu time>` into (time, rss KB, cpu seconds)."""
    rows = []
    for line in out.splitlines():
        p = line.split()
        if len(p) == 3:
            try:
                rows.append((float(p[0]), int(p[1]), _cpu_seconds(p[2])))
            except ValueError:
                pass
    return rows


def summarize_perf(samples: list[tuple[float, int, float]]) -> dict:
    cpu = []
    for (t1, _, c1), (t2, _, c2) in zip(samples, samples[1:]):
        if t2 > t1:
            cpu.append(round(max(c2 - c1, 0) / (t2 - t1) * 100, 1))
    mem = [r / 1024 for _, r, _ in samples]
    return {"seconds": round(samples[-1][0] - samples[0][0], 2), "samples": len(samples),
            "cpu_percent": {"avg": round(sum(cpu) / len(cpu), 1), "max": max(cpu)},
            "memory_mb": {"start": round(mem[0], 1), "end": round(mem[-1], 1), "max": round(max(mem), 1)},
            "cpu_series": cpu}


def summarize_launches(results: list[dict]) -> dict:
    def median(v: list[float]) -> Optional[float]:
        v = sorted(x for x in v if x is not None)
        return None if not v else v[len(v) // 2] if len(v) % 2 else round((v[len(v) // 2 - 1] + v[len(v) // 2]) / 2, 2)
    return {"first_frame_median": median([r["first_frame"] for r in results]),
            "ready_median": median([r["ready"] for r in results]),
            "never_settled": sum(1 for r in results if r["ready"] is None)}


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
        ref = f'{e["ref"]} ' if e.get("ref") else ""
        lines.append(f'{ref}{e["x"]},{e["y"]} {e["role"]} "{label}"{acts}')
    px = ui.get("screen", {}).get("pixels")
    head = f"screen {px['w']}x{px['h']} px" if px else "screen"
    refs = "; eN = ref for tap" if any(e.get("ref") for e in ui["elements"]) else ""
    return head + f", {len(lines)} elements (x,y = centre in screenshot pixels{refs})\n" + "\n".join(lines)


def format_compare(r: dict, name: str) -> str:
    """One paragraph and a line per region, for people and agents."""
    if r["passed"] and not r["regions"]:
        head = f'Matches "{name}": nothing changed'
    elif r["passed"]:
        head = f'Matches "{name}" within the threshold: {r["changed_percent"]}% changed'
    else:
        head = f'Differs from "{name}": {r["changed_percent"]}% of the screen changed'
    if r["regions"]:
        head += f' in {len(r["regions"])} region{"s" if len(r["regions"]) != 1 else ""} (x,y wxh in screenshot pixels):'
    lines = [head + ("" if r["regions"] else ".")]
    for i, g in enumerate(r["regions"], 1):
        near = ("; holds " + ", ".join(f'"{t}"' for t in g["labels"])) if g["labels"] else ""
        lines.append(f'{i}. {g["x"]},{g["y"]} {g["w"]}x{g["h"]}{near}')
    if r.get("stable") is False:
        lines.append("The screen was still moving, so some changes may be motion; sim_settle and compare again.")
    lines.append("Picture: saved | now | changes (red changed, blue ignored, yellow boxes).")
    return "\n".join(lines)


def png_size(png: bytes) -> tuple[int, int]:
    if png[:8] != b"\x89PNG\r\n\x1a\n":
        raise SimError("the screenshot isn't a PNG")
    return struct.unpack(">II", png[16:24])
