"""A minimal MCP server over stdio (JSON-RPC 2.0, one message per line).

It needs nothing beyond the standard library, so any MCP client (Claude Code,
Codex, Antigravity, Cursor, ...) can start it with `python -m wsm_sim mcp`.
"""

from __future__ import annotations

import base64
import json
import sys
import time
import traceback
from pathlib import Path
from typing import Any, Callable, Optional

from . import __version__
from .core import (Config, SimError, Simulator, delete_baseline, filter_requests, format_compare, format_requests,
                   format_timeline, format_ui, list_baselines)
from .flow import ACTIONS, run_flow

PROTOCOL = "2025-06-18"

COORDS = "Coordinates are screenshot pixels of the booted device (the frame sim_ui reports)."
OBSERVE = {"type": "boolean", "description": "after acting, wait briefly and return the screen's elements, saving a separate sim_ui call"}


def _obj(props: dict, required: list[str] = ()) -> dict:
    return {"type": "object", "properties": props, "required": list(required)}


S = {"type": "string"}
N = {"type": "number"}
I = {"type": "integer"}
B = {"type": "boolean"}


def _enum(*v: str, **extra) -> dict:
    return {"type": "string", "enum": list(v), **extra}


TOOLS: list[dict] = [
    {"name": "sim_doctor", "description": "Check that the macOS VM, Xcode, an iOS runtime, Accessibility access and a booted device are ready, and list iPhones and iPads attached over USB. Run this first when anything fails.", "inputSchema": _obj({})},
    {"name": "sim_devices", "description": "List simulator devices with their state and UDID.", "inputSchema": _obj({})},
    {"name": "sim_boot", "description": "Boot a device (default: an iPhone) and open it in the Simulator app. The first boot of a runtime can take many minutes.", "inputSchema": _obj({"device": {**S, "description": "device name or UDID"}})},
    {"name": "sim_install", "description": "Install a simulator build: a .app folder or .tar.gz/.zip path on the host, or an http(s) URL to an archive.", "inputSchema": _obj({"source": S}, ["source"])},
    {"name": "sim_launch", "description": "Launch an app by bundle id, restarting it if it is running (restart=false brings a running app to the front as it was). env sets environment variables in the app (for test hooks); capture keeps stdout/stderr for sim_app_data console.", "inputSchema": _obj({"bundle": S, "args": {"type": "array", "items": S}, "env": {"type": "object", "additionalProperties": S}, "capture": B, "restart": B}, ["bundle"])},
    {"name": "sim_terminate", "description": "Stop an app by bundle id.", "inputSchema": _obj({"bundle": S}, ["bundle"])},
    {"name": "sim_uninstall", "description": "Remove an app and its data.", "inputSchema": _obj({"bundle": S}, ["bundle"])},
    {"name": "sim_apps", "description": "List installed user apps (bundle ids).", "inputSchema": _obj({})},
    {"name": "sim_open_url", "description": "Open a URL or deep link on the device (web pages open in Safari, so web apps can be tested too).", "inputSchema": _obj({"url": S}, ["url"])},
    {"name": "sim_logs", "description": "Recent unified-log lines from an app (NSLog, os_log, console.log in React Native).", "inputSchema": _obj({"bundle": S, "seconds": N, "grep": S}, ["bundle"])},
    {"name": "sim_screenshot", "description": "Screenshot of the device. Comes back shrunk to max_width (default 600) with a note giving the factor to turn points read off it into tap coordinates; full=true gives the full-size PNG; save_to writes the full PNG to a host path instead of returning it.", "inputSchema": _obj({"max_width": I, "full": B, "save_to": S})},
    {"name": "sim_settle", "description": "Wait until the screen stops changing (two identical screenshots in a row), then return that screenshot. Use after an action instead of guessing a sleep, so a check never judges a half-finished transition. Says whether it settled; a spinner or video never does.", "inputSchema": _obj({"timeout": N, "max_width": {**I, "description": "default 600"}})},
    {"name": "sim_watch", "description": "Watch the screen for a few seconds and get a text timeline of what appeared and disappeared, and when (toasts, spinners, errors, banners that vanish too fast for a screenshot). With tap, presses that label after the first sample to see what the tap does. Cheap: text only.", "inputSchema": _obj({"seconds": N, "interval_ms": I, "tap": S})},
    {"name": "sim_burst", "description": "Record a few seconds at full frame rate and get one contact-sheet image of evenly spaced frames (left to right, top to bottom) with their times, to judge animations, transitions, layout jumps and flicker. With tap, presses that label once recording starts. Needs ffmpeg on the host.", "inputSchema": _obj({"seconds": N, "frames": I, "columns": I, "width": I, "tap": S})},
    {"name": "sim_network", "description": "See the app's network traffic. start logs the guest's connections passively (nothing is routed or changed; it stops by itself after minutes, default 15); show lists the connections closed so far with host, bytes, duration and which process made them, per host and newest last; stop ends it and adds those still open. No content is kept: host names come from TLS server names and DNS answers; plain HTTP adds method, path and status. Filter with bundle, app or host. Use it to tell a broken screen from a failed or missing API call.", "inputSchema": _obj({"action": _enum("start", "show", "stop"), "minutes": N, "bundle": S, "app": S, "host": S}, ["action"])},
    {"name": "sim_compare", "description": "Check the screen against a saved known-good capture, to catch layout changes a look would miss. save stores the screen now (settled) under name; check waits for the screen to settle, compares, and returns the share of the screen that changed, each changed region with the labels in it, and a picture: saved | now | changes in red. The status bar (clock, battery) is left out; ignore ([[x, y, w, h], ...] in screenshot pixels) and ignore_labels (elements whose label contains a text, e.g. a date) leave out more. passed means changed_percent <= threshold (default 0). list and delete manage saved screens. name can also be a PNG path for check. Same device and orientation only.", "inputSchema": _obj({"action": _enum("save", "check", "list", "delete"), "name": S, "ignore": {"type": "array", "items": {"type": "array", "items": N}}, "ignore_labels": {"type": "array", "items": S}, "status_bar": {**B, "description": "false to compare the status bar too"}, "tolerance": {**I, "description": "colour difference per channel to ignore, 0-255 (default 32)"}, "threshold": {**N, "description": "percent of the screen allowed to change (default 0)"}, "save_to": {**S, "description": "host path for the picture as a PNG"}}, ["action"])},
    {"name": "sim_phone", "description": "A real iPhone or iPad plugged into the PC and passed through to the Mac (WSM Settings > USB devices), through Xcode's devicectl: list attached devices, info (model, iOS, paired, locked), apps (all=true adds Apple's), install (source: a host .ipa or signed .app), uninstall, launch (restart=false brings it forward), terminate, pull (path in a development app's data container; save_to keeps it on the host). No screenshots or taps: devicectl can't do them, so check screens on the simulator. device picks one by name or UDID.", "inputSchema": _obj({"action": _enum("list", "info", "apps", "install", "uninstall", "launch", "terminate", "pull"), "device": S, "bundle": S, "source": S, "path": S, "save_to": S, "all": B, "restart": B}, ["action"])},
    {"name": "sim_perf", "description": "Sample a running app's CPU (100% = one core) and memory for a few seconds, e.g. while a flow or sim_scroll runs in between, to catch a busy loop, a leak or a slow screen.", "inputSchema": _obj({"bundle": S, "seconds": N, "interval": N}, ["bundle"])},
    {"name": "sim_launch_time", "description": "Restart an app a few times and time each launch from screenshots: first frame and ready (screen stopped changing), with medians. Restarts the app, so not while someone else is using it.", "inputSchema": _obj({"bundle": S, "runs": I, "timeout": N}, ["bundle"])},
    {"name": "sim_live", "description": "Start (or stop) a live view for the person: a page on this computer showing the device screen a few times a second and each action as it happens, taps drawn where they land. Returns the URL to give them. Frames are only taken while the page is open.", "inputSchema": _obj({"action": _enum("start", "stop"), "port": I, "fps": N, "width": I})},
    {"name": "sim_ui", "description": "The screen's elements: a ref (e1, e2, ...), centre point, role, label and actions, as a compact table (format=json for JSON). Prefer this to a screenshot for finding what to tap; sim_tap ref=e3 presses exactly that element, even one with no label or a label shared with others. all=true adds controls with no label; text/role filter. Elements scrolled off screen are left out. " + COORDS, "inputSchema": _obj({"all": B, "text": S, "role": S, "format": _enum("text", "json")})},
    {"name": "sim_tap", "description": "Tap an element by ref from the last sim_ui list (e.g. e3; it must still be on screen), by its label (exact match first, then substring; role and index narrow it; exact=true forbids substring matches), or a point x,y. kind=double or long (ms) for double-tap and long-press. " + COORDS, "inputSchema": _obj({"ref": S, "label": S, "x": N, "y": N, "index": I, "role": S, "exact": B, "kind": _enum("single", "double", "long"), "ms": I, "observe": OBSERVE})},
    {"name": "sim_swipe", "description": "Drag from (x1, y1) to (x2, y2) over ms milliseconds (edge swipes, pull to refresh, sliders, reordering). " + COORDS, "inputSchema": _obj({"x1": N, "y1": N, "x2": N, "y2": N, "ms": I, "observe": OBSERVE}, ["x1", "y1", "x2", "y2"])},
    {"name": "sim_scroll", "description": "Scroll the page. 'down' reveals what is further down. With text, keeps scrolling until an element with that label is on screen and returns it.", "inputSchema": _obj({"direction": _enum("down", "up", "left", "right"), "amount": {**N, "description": "fraction of the screen, 0.1 to 0.8"}, "text": S, "max_swipes": I, "observe": OBSERVE})},
    {"name": "sim_type", "description": "Type text into the focused field (tap the field first).", "inputSchema": _obj({"text": S, "observe": OBSERVE}, ["text"])},
    {"name": "sim_key", "description": "Press a key or combo: return, escape, delete, tab, space, up/down/left/right, home, end, pageup, pagedown, or e.g. cmd+a, cmd+shift+k.", "inputSchema": _obj({"combo": S, "observe": OBSERVE}, ["combo"])},
    {"name": "sim_hardware", "description": "Device hardware: the Home button, rotating the device, or a shake gesture.", "inputSchema": _obj({"action": _enum("home", "rotate_left", "rotate_right", "shake"), "observe": OBSERVE}, ["action"])},
    {"name": "sim_wait_for", "description": "Wait until an element whose label contains the text appears (or with gone=true, disappears). timeout=0 checks once, as an assertion; it fails with what is on screen instead.", "inputSchema": _obj({"label": S, "timeout": N, "gone": B}, ["label"])},
    {"name": "sim_settings", "description": "Get or set device settings for testing every state: appearance light/dark, content_size (Dynamic Type: large is default, accessibility-* the largest), increase_contrast, location (lat/lon; clear_location to remove), status_bar ('demo' pins 9:41 and full bars for clean screenshots, 'clear' removes it), and autocorrect (false types text exactly: no autocorrect, capitals or predictions; true restores iOS's defaults). With no arguments returns the current appearance, text size, contrast and autocorrect.", "inputSchema": _obj({"appearance": _enum("light", "dark"), "content_size": S, "increase_contrast": B, "lat": N, "lon": N, "clear_location": B, "status_bar": _enum("demo", "clear"), "autocorrect": B})},
    {"name": "sim_privacy", "description": "grant, revoke or reset an app's permission (camera, photos, location, location-always, contacts, microphone, calendar, reminders, motion, media-library, siri, all) to skip or exercise permission prompts.", "inputSchema": _obj({"action": _enum("grant", "revoke", "reset"), "service": S, "bundle": S}, ["action", "service"])},
    {"name": "sim_push", "description": "Deliver a push notification to an app. payload is the APNs JSON, e.g. {\"aps\": {\"alert\": {\"title\": \"Hi\", \"body\": \"Test\"}}}.", "inputSchema": _obj({"bundle": S, "payload": {"type": "object"}}, ["bundle", "payload"])},
    {"name": "sim_biometric", "description": "Face ID / Touch ID: enroll or unenroll the device, then match (successful scan) or fail (rejected scan) when the app asks.", "inputSchema": _obj({"action": _enum("enroll", "unenroll", "match", "fail")}, ["action"])},
    {"name": "sim_clipboard", "description": "Read the device's pasteboard, or set it to text (for testing paste).", "inputSchema": _obj({"text": S})},
    {"name": "sim_add_media", "description": "Add a photo or video from a host path to the device's Photos library (for pickers and uploads).", "inputSchema": _obj({"path": S}, ["path"])},
    {"name": "sim_record", "description": "Record the screen: start, then stop with save_to (a host .mp4 path). Use it to capture a bug or an animation.", "inputSchema": _obj({"action": _enum("start", "stop"), "save_to": S}, ["action"])},
    {"name": "sim_app_data", "description": "Inspect an app's own state: what=files (list its data container), defaults (UserDefaults as JSON), pull (read file path, or save it to save_to), container (its folder), console (stdout/stderr from a sim_launch with capture), crashes (crash report list; latest=true for the newest report).", "inputSchema": _obj({"bundle": S, "what": _enum("files", "defaults", "pull", "container", "console", "crashes"), "path": S, "save_to": S, "latest": B}, ["bundle", "what"])},
    {"name": "sim_audit", "description": "Accessibility check of the current screen: controls with no label, touch targets under Apple's 44 pt minimum, and controls sharing one label.", "inputSchema": _obj({})},
    {"name": "sim_run_flow", "description": "Run a test flow: a list of steps, each an object with one action (" + ", ".join(ACTIONS) + ") whose value is its argument, plus options such as timeout, index, role, env. Example: [{\"launch\": \"com.example.app\"}, {\"wait\": \"Sign in\", \"timeout\": 20}, {\"tap\": \"Email\"}, {\"type\": \"demo@example.com\"}, {\"assert\": \"Welcome\"}]. Stops at the first failure and returns a report with a screenshot of the failure. Steps are checked before any runs.", "inputSchema": _obj({"steps": {"type": "array", "items": {"type": "object"}}, "out_dir": {**S, "description": "host folder for screenshot steps"}}, ["steps"])},
    {"name": "sim_erase", "description": "Wipe the device to factory state: every app, account and setting is lost. Needs confirm=true.", "inputSchema": _obj({"confirm": B}, ["confirm"])},
]


def _text(value: Any) -> dict:
    return {"type": "text", "text": value if isinstance(value, str) else json.dumps(value)}


def _image(data: bytes, mime: str) -> dict:
    return {"type": "image", "data": base64.b64encode(data).decode("ascii"), "mimeType": mime}


class Server:
    def __init__(self, config: Optional[Config] = None, sim: Optional[Simulator] = None):
        self.sim = sim or Simulator(config)
        self.live = None
        self.phones = None  # tests put a stand-in here

    def _observe(self, a: dict, result: Any) -> list[dict]:
        out = [_text(result)]
        if a.get("observe"):
            time.sleep(0.6)
            out.append(_text(format_ui(self.sim.ui(remember=True))))
        return out

    def _screenshot(self, a: dict) -> list[dict]:
        s = self.sim
        if a.get("save_to"):
            png = s.screenshot()
            Path(a["save_to"]).write_bytes(png)
            return [_text(f"saved {len(png)} bytes to {Path(a['save_to']).resolve()}")]
        if a.get("full"):
            return [_image(s.screenshot(), "image/png")]
        width = int(a.get("max_width") or 600)
        full = s.full_width()
        if width >= full:
            return [_image(s.screenshot(), "image/png")]
        factor = round(full / width, 4)
        return [_image(s.screenshot(max_width=width, jpeg=True), "image/jpeg"),
                _text(f"This image is {width} px wide; the tap frame is {full} px. "
                      f"Multiply x and y read off this image by {factor} for sim_tap and sim_swipe.")]

    def _settings(self, a: dict) -> Any:
        s = self.sim
        done = []
        if a.get("appearance"):
            done.append("appearance " + s.appearance(a["appearance"]))
        if a.get("content_size"):
            done.append("content size " + s.content_size(a["content_size"]))
        if a.get("increase_contrast") is not None:
            done.append("increase contrast " + s.increase_contrast(bool(a["increase_contrast"])))
        if a.get("clear_location"):
            done.append("location " + s.location())
        elif a.get("lat") is not None and a.get("lon") is not None:
            done.append("location " + s.location(a["lat"], a["lon"]))
        if a.get("status_bar"):
            done.append("status bar " + s.status_bar(clear=a["status_bar"] == "clear"))
        if a.get("autocorrect") is not None:
            done.append("autocorrect " + s.autocorrect(bool(a["autocorrect"])))
        if done:
            return "; ".join(done)
        return {"appearance": s.appearance(), "content_size": s.content_size(),
                "increase_contrast": s.increase_contrast(), "autocorrect": s.autocorrect()}

    def _record(self, a: dict) -> Any:
        if a["action"] == "start":
            return self.sim.record_start()
        mp4 = self.sim.record_stop()
        if not a.get("save_to"):
            raise SimError("stopping needs save_to, a host path for the .mp4")
        Path(a["save_to"]).write_bytes(mp4)
        return f"saved {len(mp4)} bytes to {Path(a['save_to']).resolve()}"

    def _app_data(self, a: dict) -> Any:
        s, b, what = self.sim, a["bundle"], a["what"]
        if what == "files":
            return s.files(b, a.get("path") or "") or "(empty)"
        if what == "defaults":
            return s.defaults(b)
        if what == "container":
            return s.container(b)
        if what == "console":
            return s.console(b)
        if what == "crashes":
            return s.crashes(b, bool(a.get("latest")))
        if what == "pull":
            if not a.get("path"):
                raise SimError("pull needs path, relative to the app's data container")
            data = s.pull(b, a["path"])
            if a.get("save_to"):
                Path(a["save_to"]).write_bytes(data)
                return f"saved {len(data)} bytes to {Path(a['save_to']).resolve()}"
            try:
                return data.decode("utf-8")[:100000]
            except UnicodeDecodeError:
                return f"{len(data)} bytes of binary data; pass save_to to keep it"
        raise SimError(f"unknown what={what}")

    def _settle(self, a: dict) -> list[dict]:
        width = int(a.get("max_width") or 600)
        r = self.sim.settle(float(a.get("timeout") or 5), width, True)
        full = self.sim.full_width()
        note = (f"{'Settled' if r['stable'] else 'Still moving'} after {r['seconds']} s ({r['frames']} frames). "
                f"Image is {width} px wide; multiply x and y by {round(full / width, 4)} for sim_tap.")
        return [_image(r["image"], "image/jpeg"), _text(note)]

    def _burst(self, a: dict) -> list[dict]:
        r = self.sim.burst(float(a.get("seconds") or 2), int(a.get("frames") or 12), int(a.get("columns") or 4),
                           int(a.get("width") or 260), a.get("tap"))
        note = (f"{r['frames']} frames in a {r['columns']}x{r['rows']} grid, left to right then down, at "
                + ", ".join(f"{t}s" for t in r["times"]) + ".")
        return [_image(r["image"], "image/jpeg"), _text(note)]

    def _flow(self, a: dict) -> list[dict]:
        report = run_flow(self.sim, a["steps"], a.get("out_dir"))
        png = report.pop("_failure_png", None)
        out = [_text(report)]
        if png:
            out.append(_image(png, "image/png"))
        return out

    def call(self, name: str, a: dict) -> list[dict]:
        s = self.sim

        def tap() -> Any:
            kind = a.get("kind") or "single"
            idx = int(a.get("index") or 0)
            if kind == "double":
                return s.double_tap(a.get("label"), a.get("x"), a.get("y"), idx, a.get("ref"))
            if kind == "long":
                return s.long_press(a.get("label"), a.get("x"), a.get("y"), int(a.get("ms") or 800), idx, a.get("ref"))
            return s.tap(a.get("label"), a.get("x"), a.get("y"), idx, a.get("role"), bool(a.get("exact")), a.get("ref"))

        def scroll() -> Any:
            if a.get("text"):
                return s.scroll_to(a["text"], a.get("direction") or "down", int(a.get("max_swipes") or 10))
            return s.scroll(a.get("direction") or "down", float(a.get("amount") or 0.5))

        def hardware() -> Any:
            act = a["action"]
            if act == "home":
                return s.home()
            if act == "shake":
                return s.shake()
            return s.rotate(act.split("_", 1)[1])

        def ui() -> Any:
            r = s.ui(bool(a.get("all")), True, a.get("text"), a.get("role"), remember=True)
            return r if a.get("format") == "json" else format_ui(r)

        def wait() -> Any:
            t = float(a["timeout"]) if a.get("timeout") is not None else 30
            return s.wait_gone(a["label"], t) if a.get("gone") else s.wait_for(a["label"], t)

        acting: dict[str, Callable[[], Any]] = {
            "sim_tap": tap,
            "sim_swipe": lambda: s.swipe(a["x1"], a["y1"], a["x2"], a["y2"], int(a.get("ms") or 300)),
            "sim_scroll": scroll,
            "sim_type": lambda: s.type(a["text"]),
            "sim_key": lambda: s.key(a["combo"]),
            "sim_hardware": hardware,
        }
        plain: dict[str, Callable[[], Any]] = {
            "sim_doctor": lambda: [{"check": n, "ok": ok, "detail": d} for n, ok, d in s.doctor()],
            "sim_devices": s.devices,
            "sim_boot": lambda: s.boot(a.get("device")),
            "sim_install": lambda: s.install(a["source"]),
            "sim_launch": lambda: s.launch(a["bundle"], a.get("args") or [], a.get("env"), bool(a.get("capture")),
                                           restart=a.get("restart", True) is not False),
            "sim_terminate": lambda: s.terminate(a["bundle"]) or "stopped",
            "sim_uninstall": lambda: s.uninstall(a["bundle"]) or "removed",
            "sim_apps": s.apps,
            "sim_open_url": lambda: s.open_url(a["url"]) or "opened",
            "sim_logs": lambda: s.logs(a["bundle"], int(a.get("seconds") or 120), a.get("grep")) or "(no lines)",
            "sim_ui": ui,
            "sim_wait_for": wait,
            "sim_settings": lambda: self._settings(a),
            "sim_privacy": lambda: s.privacy(a["action"], a["service"], a.get("bundle")),
            "sim_push": lambda: s.push(a["bundle"], a["payload"]),
            "sim_biometric": lambda: s.biometric(a["action"]),
            "sim_clipboard": lambda: s.clipboard(a.get("text")),
            "sim_add_media": lambda: s.add_media(a["path"]),
            "sim_record": lambda: self._record(a),
            "sim_app_data": lambda: self._app_data(a),
            "sim_perf": lambda: s.perf(a["bundle"], float(a.get("seconds") or 10), float(a.get("interval") or 1)),
            "sim_launch_time": lambda: s.launch_time(a["bundle"], int(a.get("runs") or 3), float(a.get("timeout") or 20)),
            "sim_audit": lambda: s.audit() or "no issues found on this screen",
            "sim_erase": lambda: s.erase(bool(a.get("confirm"))) or "erased",
        }
        if name == "sim_screenshot":
            return self._screenshot(a)
        if name == "sim_run_flow":
            return self._flow(a)
        if name == "sim_settle":
            return self._settle(a)
        if name == "sim_burst":
            return self._burst(a)
        if name == "sim_network":
            return [_text(self._network(a))]
        if name == "sim_phone":
            return [_text(self._phone(a))]
        if name == "sim_compare":
            return self._compare(a)
        if name == "sim_live":
            return [_text(self._live(a))]
        if name == "sim_watch":
            return [_text(format_timeline(s.watch(float(a.get("seconds") or 3), int(a.get("interval_ms") or 250), a.get("tap"))))]
        if name in acting:
            return self._observe(a, acting[name]())
        if name in plain:
            return [_text(plain[name]())]
        raise SimError(f"unknown tool {name}")

    def _network(self, a: dict) -> str:
        s, act = self.sim, a["action"]
        if act == "start":
            r = s.network_start(float(a.get("minutes") or 15))
            return (f"Logging connections on {r['interface']} for up to {r['minutes']:g} minutes. "
                    "Use the app, then sim_network show or stop.")
        app = s._executable(a["bundle"]) if a.get("bundle") else a.get("app")
        r = s.network_show() if act == "show" else s.network_stop()
        rows = filter_requests(r["requests"], app, a.get("host"))
        note = "" if act == "stop" else ("still capturing" if r["capturing"] else "capture has stopped")
        return format_requests(rows) + (f"\n({note})" if note else "")

    def _phone(self, a: dict) -> Any:
        from .phones import Phones, format_devices
        ph, act, dev = self.phones or Phones(self.sim), a["action"], a.get("device")
        if act == "list":
            return format_devices(ph.list())
        if act == "info":
            return ph.info(dev)
        if act == "apps":
            return ph.apps(dev, bool(a.get("all")))
        if act == "install":
            return ph.install(a["source"], dev)
        if act == "uninstall":
            return ph.uninstall(a["bundle"], dev)
        if act == "launch":
            return ph.launch(a["bundle"], dev, a.get("restart", True) is not False)
        if act == "terminate":
            return ph.terminate(a["bundle"], dev)
        data = ph.pull(a["bundle"], a["path"], dev)
        if a.get("save_to"):
            Path(a["save_to"]).write_bytes(data)
            return f"saved {len(data)} bytes to {Path(a['save_to']).resolve()}"
        try:
            return data.decode("utf-8")[:100000]
        except UnicodeDecodeError:
            return f"{len(data)} bytes of binary data; pass save_to to keep it"

    def _compare(self, a: dict) -> list[dict]:
        s, act = self.sim, a["action"]
        if act == "list":
            rows = list_baselines()
            return [_text("\n".join(f'{b["name"]}: {b["device"] or "?"} {"x".join(map(str, b["pixels"] or []))} saved {b["saved"] or "?"}'
                                     for b in rows) or "no saved screens yet")]
        if not a.get("name"):
            raise SimError(f"{act} needs name")
        if act == "delete":
            return [_text(delete_baseline(a["name"]))]
        if act == "save":
            r = s.baseline_save(a["name"])
            return [_text(f'Saved the screen as "{a["name"]}" ({r["pixels"][0]}x{r["pixels"][1]}, {r["device"]})'
                          + ("" if r["stable"] is not False else "; it was still moving, so save again once it settles")
                          + f': {r["path"]}')]
        r = s.compare(a["name"], a.get("ignore") or [], a.get("ignore_labels") or [], a.get("status_bar", True) is not False,
                      int(a.get("tolerance") if a.get("tolerance") is not None else 32),
                      float(a.get("threshold") or 0))
        image = r.pop("image")
        out = [_text(format_compare(r, a["name"]))]
        if a.get("save_to"):
            Path(a["save_to"]).write_bytes(image)
            out.append(_text(f"picture saved to {Path(a['save_to']).resolve()}"))
        return out + [_image(image, "image/png")]

    def _live(self, a: dict) -> str:
        if a.get("action") == "stop":
            if self.live:
                self.live.stop()
                self.live = None
                return "live view stopped"
            return "no live view running"
        if self.live:
            return f"live view already running at {self.live.url}"
        from .live import LiveServer
        self.live = LiveServer(self.sim, int(a.get("port") or 8765), float(a.get("fps") or 3), int(a.get("width") or 420)).start()
        return f"Live view at {self.live.url} : give this link to the person to watch in a browser."

    def handle(self, msg: dict) -> Optional[dict]:
        method, mid = msg.get("method"), msg.get("id")
        if mid is None:  # a notification
            return None
        if method == "initialize":
            want = (msg.get("params") or {}).get("protocolVersion") or PROTOCOL
            result = {
                "protocolVersion": want,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "wsm-sim", "version": __version__},
                "instructions": "Drives the iOS Simulator in a WSM macOS VM. Start with sim_doctor. Use sim_ui to read the "
                "screen and sim_tap with a label to press things (pass observe=true to get the next screen back); "
                "sim_settle before judging a screen, sim_watch to catch things that flash by, sim_burst to see motion, sim_compare to check a screen against a saved good one; sim_network to see the app's connections, sim_perf and sim_launch_time for speed, sim_live to give the person a live view; sim_phone for a real iPhone or iPad plugged in over USB (apps only, no screen); "
                "sim_screenshot to check how it looks; sim_settings, sim_privacy, sim_push and sim_biometric to set up "
                "states; sim_run_flow for repeatable multi-step tests. The simulator may be shared and signed in to "
                "real accounts: never send, buy or delete anything unless the user asked. " + COORDS,
            }
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": TOOLS}
        elif method == "tools/call":
            p = msg.get("params") or {}
            try:
                result = {"content": self.call(p.get("name", ""), p.get("arguments") or {}), "isError": False}
            except SimError as e:
                result = {"content": [_text(str(e))], "isError": True}
            except KeyError as e:
                result = {"content": [_text(f"missing argument {e}")], "isError": True}
            except Exception as e:  # report, don't crash the server
                traceback.print_exc(file=sys.stderr)
                result = {"content": [_text(f"{type(e).__name__}: {e}")], "isError": True}
        else:
            return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"method not found: {method}"}}
        return {"jsonrpc": "2.0", "id": mid, "result": result}


def serve(config: Optional[Config] = None) -> int:
    server = Server(config)
    out = sys.stdout.buffer
    for raw in sys.stdin.buffer:
        raw = raw.strip()
        if not raw:
            continue
        try:
            msg = json.loads(raw.decode("utf-8-sig"))
        except ValueError:
            reply = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}}
        else:
            reply = server.handle(msg) if isinstance(msg, dict) else None
        if reply is not None:
            out.write((json.dumps(reply) + "\n").encode("utf-8"))
            out.flush()
    return 0
