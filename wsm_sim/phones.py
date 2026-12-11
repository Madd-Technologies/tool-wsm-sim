"""Real iPhones and iPads plugged into the PC and passed through to the Mac (WSM's USB forwarding), through
Xcode's devicectl in the guest.

devicectl installs, launches and stops apps and reads files and device state. It has no screenshots, taps or
accessibility tree, so screen work stays on the simulator. Every call is answered from devicectl's JSON output.
"""

from __future__ import annotations

import io
import json
import shlex
import tarfile
import time
from pathlib import Path
from typing import Any, Optional

from .core import SimError, Simulator, log_action

NOT_ATTACHED = ("no iPhone or iPad is attached to the Mac: plug it into the PC while the Mac is running "
                "(WSM Settings > USB devices), unlock it and tap Trust. iTunes, Apple Devices or 3uTools on Windows "
                "can hold a device back")


def _text(v: Any) -> str:
    if isinstance(v, dict):
        return str(v.get("string") or "")
    return str(v or "")


def error_message(data: dict) -> str:
    """The most useful sentence in a devicectl error: the deepest description it gives."""
    found: list[str] = []

    def walk(e: Any) -> None:
        if not isinstance(e, dict):
            return
        info = e.get("userInfo") or {}
        for key in ("NSLocalizedDescription", "NSLocalizedFailureReason", "NSLocalizedRecoverySuggestion"):
            t = _text(info.get(key)).strip()
            if t and t not in found:
                found.append(t)
        walk(info.get("NSUnderlyingError", {}).get("error") if isinstance(info.get("NSUnderlyingError"), dict) else None)

    walk(data.get("error"))
    return " ".join(found[:3]) or "devicectl failed"


def parse_devices(data: dict) -> list[dict]:
    out = []
    for d in (data.get("result") or {}).get("devices", []):
        hw, dp, cp = d.get("hardwareProperties") or {}, d.get("deviceProperties") or {}, d.get("connectionProperties") or {}
        if hw.get("reality", "physical") != "physical":
            continue
        out.append({
            "name": dp.get("name") or hw.get("marketingName") or "device",
            "model": hw.get("marketingName") or hw.get("productType"),
            "os": " ".join(x for x in (hw.get("platform"), dp.get("osVersionNumber")) if x),
            "id": d.get("identifier"), "udid": hw.get("udid"),
            "transport": cp.get("transportType"), "paired": cp.get("pairingState") == "paired",
            "connected": cp.get("tunnelState") == "connected" or cp.get("transportType") == "wired",
            "developer_mode": dp.get("developerModeStatus"),
        })
    return out


def parse_apps(data: dict) -> list[dict]:
    return [{"bundle": a.get("bundleIdentifier"), "name": a.get("name"), "version": a.get("version"),
             "build": a.get("bundleVersion"), "url": a.get("url"), "developer": bool(a.get("builtByDeveloper"))}
            for a in (data.get("result") or {}).get("apps", [])]


def pids_for(processes: dict, app_url: str) -> list[int]:
    """Running processes whose executable sits inside the app's bundle."""
    base = app_url.rstrip("/").replace("file://", "")
    base = base[len("/private"):] if base.startswith("/private") else base
    out = []
    for p in (processes.get("result") or {}).get("runningProcesses", []):
        exe = str(p.get("executable") or "").replace("file://", "")
        exe = exe[len("/private"):] if exe.startswith("/private") else exe
        if exe.startswith(base + "/"):
            out.append(int(p["processIdentifier"]))
    return out


class Phones:
    """Real devices attached to the Mac."""

    def __init__(self, sim: Simulator):
        self.sim, self.g = sim, sim.g

    def ctl(self, *args: str, timeout: int = 300) -> dict:
        out = f"/tmp/wsm-sim/devicectl-{int(time.time() * 1000)}.json"
        cmd = (f"mkdir -p /tmp/wsm-sim; xcrun devicectl {' '.join(shlex.quote(a) for a in args)} "
               f"--json-output {out} -q >/dev/null 2>{out}.err; cat {out} 2>/dev/null || cat {out}.err; rm -f {out} {out}.err")
        raw = self.g.run(cmd, timeout=timeout, check=False).strip()
        try:
            data = json.loads(raw)
        except ValueError:
            raise SimError("devicectl: " + (raw[-400:] or "no answer (is Xcode installed?)"))
        if (data.get("info") or {}).get("outcome") != "success":
            raise SimError("devicectl: " + error_message(data))
        return data

    def list(self) -> list[dict]:
        return parse_devices(self.ctl("list", "devices", timeout=60))

    def pick(self, want: Optional[str] = None) -> dict:
        devices = self.list()
        if want:
            w = want.lower()
            hits = [d for d in devices if w in (str(d["id"]).lower(), str(d["udid"]).lower()) or w in d["name"].lower()]
            if not hits:
                raise SimError(f'no attached device matches "{want}" (attached: '
                               + (", ".join(d["name"] for d in devices) or "none") + ")")
            devices = hits
        devices = [d for d in devices if d["connected"]] or devices
        if not devices:
            raise SimError(NOT_ATTACHED)
        d = devices[0]
        if not d["paired"]:
            raise SimError(f'{d["name"]} is attached but not paired: unlock it and tap Trust This Computer')
        return d

    def info(self, want: Optional[str] = None) -> dict:
        d = self.pick(want)
        try:
            lock = self.ctl("device", "info", "lockState", "--device", d["id"], timeout=60)
            d["locked"] = bool(((lock.get("result") or {}).get("passcodeRequired")))
        except SimError:
            d["locked"] = None
        return d

    def apps(self, want: Optional[str] = None, everything: bool = False) -> list[dict]:
        d = self.pick(want)
        args = ["device", "info", "apps", "--device", d["id"]] + (["--include-all-apps"] if everything else [])
        return parse_apps(self.ctl(*args, timeout=120))

    def _app(self, d: dict, bundle: str) -> dict:
        hits = parse_apps(self.ctl("device", "info", "apps", "--device", d["id"], "--include-all-apps",
                                   "--bundle-id", bundle, timeout=120))
        if not hits:
            raise SimError(f"{bundle} is not installed on {d['name']}")
        return hits[0]

    def install(self, source: str, want: Optional[str] = None) -> dict:
        """Install a device build: an .ipa, or a signed .app folder (or a .zip/.tar.gz holding one)."""
        d = self.pick(want)
        p = Path(source)
        if not p.exists():
            raise SimError(f"{source} not found")
        work = f"/tmp/wsm-sim/phone-install-{int(time.time())}"
        self.g.run(f"mkdir -p {work}")
        if p.is_dir():
            buf = io.BytesIO()
            with tarfile.open(fileobj=buf, mode="w:gz") as t:
                t.add(str(p), arcname=p.name)
            self.g.put(buf.getvalue(), f"{work}/build.tar.gz")
            self.g.run(f"cd {work} && tar -xzf build.tar.gz && rm build.tar.gz", timeout=600)
        elif p.suffix.lower() == ".ipa":
            self.g.put(p.read_bytes(), f"{work}/build.ipa")
        else:
            name = "build.zip" if p.suffix.lower() == ".zip" else "build.tar.gz"
            self.g.put(p.read_bytes(), f"{work}/{name}")
            self.g.run(f"cd {work} && " + ("ditto -xk build.zip . && rm build.zip" if name.endswith(".zip")
                                           else "tar -xzf build.tar.gz && rm build.tar.gz"), timeout=600)
        target = self.g.run(f"cd {work} && (ls -d *.ipa 2>/dev/null; find . -maxdepth 3 -name '*.app' -type d) | head -1").strip()
        if not target:
            raise SimError("no .ipa or .app found in the build")
        path = f"{work}/{target.lstrip('./')}" if not target.startswith("/") else target
        try:
            r = self.ctl("device", "install", "app", "--device", d["id"], path, timeout=1800)
        finally:
            self.g.run(f"rm -rf {work}", check=False)
        apps = (r.get("result") or {}).get("installedApplications") or [{}]
        log_action("install", detail=d["name"])
        return {"device": d["name"], "bundle": apps[0].get("bundleID") or apps[0].get("bundleIdentifier")}

    def uninstall(self, bundle: str, want: Optional[str] = None) -> str:
        d = self.pick(want)
        self.ctl("device", "uninstall", "app", "--device", d["id"], bundle, timeout=300)
        return f"removed {bundle} from {d['name']}"

    def launch(self, bundle: str, want: Optional[str] = None, restart: bool = True) -> dict:
        d = self.pick(want)
        args = ["device", "process", "launch", "--device", d["id"]] + (["--terminate-existing"] if restart else []) + [bundle]
        r = self.ctl(*args, timeout=180)
        log_action("launch", detail=bundle)
        return {"device": d["name"], "bundle": bundle, "pid": ((r.get("result") or {}).get("process") or {}).get("processIdentifier")}

    def terminate(self, bundle: str, want: Optional[str] = None) -> str:
        d = self.pick(want)
        app = self._app(d, bundle)
        pids = pids_for(self.ctl("device", "info", "processes", "--device", d["id"], timeout=120), app.get("url") or "")
        for pid in pids:
            self.ctl("device", "process", "terminate", "--device", d["id"], "--pid", str(pid), timeout=60)
        return f"stopped {bundle} on {d['name']}" if pids else f"{bundle} was not running on {d['name']}"

    def pull(self, bundle: str, path: str, want: Optional[str] = None) -> bytes:
        """A file from the app's data container (apps built for development only: the device allows nothing else)."""
        d = self.pick(want)
        remote = f"/tmp/wsm-sim/phone-pull-{int(time.time() * 1000)}"
        try:
            self.ctl("device", "copy", "from", "--device", d["id"], "--domain-type", "appDataContainer",
                     "--domain-identifier", bundle, "--source", path, "--destination", remote, timeout=300)
            return self.g.fetch(remote)
        finally:
            self.g.run(f"rm -rf {remote}", check=False)


def format_devices(devices: list[dict]) -> str:
    if not devices:
        return NOT_ATTACHED
    lines = []
    for d in devices:
        state = "ready" if d["connected"] and d["paired"] else ("not paired: tap Trust" if not d["paired"] else "not connected")
        dev = "" if d.get("developer_mode") in (None, "enabled") else f", Developer Mode {d['developer_mode']}"
        lines.append(f'{d["name"]}: {d["model"]}, {d["os"]}, {d["transport"] or "?"}, {state}{dev} (id {d["id"]})')
    return "\n".join(lines)
