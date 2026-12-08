"""A minimal MCP server over stdio (JSON-RPC 2.0, one message per line).

It needs nothing beyond the standard library, so any MCP client (Claude Code,
Codex, Antigravity, Cursor, ...) can start it with `python -m wsm_sim mcp`.
"""

from __future__ import annotations

import base64
import json
import sys
import traceback
from typing import Any, Callable, Optional

from . import __version__
from .core import Config, SimError, Simulator

PROTOCOL = "2025-06-18"

COORDS = "Coordinates are screenshot pixels of the booted device (the same frame as sim_screenshot)."


def _obj(props: dict, required: list[str] = ()) -> dict:
    return {"type": "object", "properties": props, "required": list(required)}


S = {"type": "string"}
N = {"type": "number"}

TOOLS: list[dict] = [
    {"name": "sim_doctor", "description": "Check that the macOS VM, Xcode, an iOS runtime, Accessibility access and a booted device are ready. Run this first when anything fails.", "inputSchema": _obj({})},
    {"name": "sim_devices", "description": "List simulator devices with their state and UDID.", "inputSchema": _obj({})},
    {"name": "sim_boot", "description": "Boot a device (default: an iPhone) and open it in the Simulator app. The first boot of a runtime can take many minutes.", "inputSchema": _obj({"device": {**S, "description": "device name or UDID"}})},
    {"name": "sim_install", "description": "Install a simulator build: a .app folder or .tar.gz/.zip path on the host, or an http(s) URL to an archive.", "inputSchema": _obj({"source": S}, ["source"])},
    {"name": "sim_launch", "description": "Launch an app by bundle id, restarting it if it is running.", "inputSchema": _obj({"bundle": S, "args": {"type": "array", "items": S}}, ["bundle"])},
    {"name": "sim_terminate", "description": "Stop an app by bundle id.", "inputSchema": _obj({"bundle": S}, ["bundle"])},
    {"name": "sim_apps", "description": "List installed user apps (bundle ids).", "inputSchema": _obj({})},
    {"name": "sim_open_url", "description": "Open a URL or deep link on the device.", "inputSchema": _obj({"url": S}, ["url"])},
    {"name": "sim_logs", "description": "Recent log lines from an app.", "inputSchema": _obj({"bundle": S, "seconds": N, "grep": S}, ["bundle"])},
    {"name": "sim_screenshot", "description": "Take a screenshot of the device screen. It comes back shrunk to max_width (default 600) to save context, with a note giving the factor to scale points read off it into tap coordinates; pass full=true for the full-size PNG. " + COORDS, "inputSchema": _obj({"max_width": {"type": "integer"}, "full": {"type": "boolean"}})},
    {"name": "sim_ui", "description": "List the on-screen elements with role, label, centre point (x, y), size and available actions. Prefer this to a screenshot when you only need to find something to tap. " + COORDS, "inputSchema": _obj({})},
    {"name": "sim_tap", "description": "Tap an element by its label (exact match first, then substring; `index` picks among several), or a point with x and y. " + COORDS, "inputSchema": _obj({"label": S, "x": N, "y": N, "index": {"type": "integer"}})},
    {"name": "sim_swipe", "description": "Drag from (x1, y1) to (x2, y2). " + COORDS, "inputSchema": _obj({"x1": N, "y1": N, "x2": N, "y2": N, "ms": {"type": "integer"}}, ["x1", "y1", "x2", "y2"])},
    {"name": "sim_scroll", "description": "Scroll the page. 'down' reveals what is further down.", "inputSchema": _obj({"direction": {"type": "string", "enum": ["down", "up", "left", "right"]}, "amount": {**N, "description": "fraction of the screen, 0.1 to 0.8"}})},
    {"name": "sim_type", "description": "Type text into the focused field (tap the field first).", "inputSchema": _obj({"text": S}, ["text"])},
    {"name": "sim_key", "description": "Press a key.", "inputSchema": _obj({"name": {"type": "string", "enum": ["return", "escape", "delete", "tab", "space", "up", "down", "left", "right"]}}, ["name"])},
    {"name": "sim_home", "description": "Press the device's Home button.", "inputSchema": _obj({})},
    {"name": "sim_wait_for", "description": "Wait until an element whose label contains the text appears; returns it.", "inputSchema": _obj({"label": S, "timeout": N}, ["label"])},
]


def _text(value: Any) -> dict:
    return {"type": "text", "text": value if isinstance(value, str) else json.dumps(value)}


class Server:
    def __init__(self, config: Optional[Config] = None):
        self.sim = Simulator(config)

    def call(self, name: str, a: dict) -> list[dict]:
        s = self.sim
        handlers: dict[str, Callable[[], Any]] = {
            "sim_doctor": lambda: [{"check": n, "ok": ok, "detail": d} for n, ok, d in s.doctor()],
            "sim_devices": s.devices,
            "sim_boot": lambda: s.boot(a.get("device")),
            "sim_install": lambda: s.install(a["source"]),
            "sim_launch": lambda: s.launch(a["bundle"], a.get("args") or []),
            "sim_terminate": lambda: s.terminate(a["bundle"]) or "stopped",
            "sim_apps": s.apps,
            "sim_open_url": lambda: s.open_url(a["url"]) or "opened",
            "sim_logs": lambda: s.logs(a["bundle"], int(a.get("seconds") or 120), a.get("grep")) or "(no lines)",
            "sim_ui": s.ui,
            "sim_tap": lambda: s.tap(a.get("label"), a.get("x"), a.get("y"), int(a.get("index") or 0)),
            "sim_swipe": lambda: s.swipe(a["x1"], a["y1"], a["x2"], a["y2"], int(a.get("ms") or 300)),
            "sim_scroll": lambda: s.scroll(a.get("direction") or "down", float(a.get("amount") or 0.5)),
            "sim_type": lambda: s.type(a["text"]),
            "sim_key": lambda: s.key(a["name"]),
            "sim_home": s.home,
            "sim_wait_for": lambda: s.wait_for(a["label"], float(a.get("timeout") or 30)),
        }
        if name == "sim_screenshot":
            if a.get("full"):
                png = s.screenshot()
                return [{"type": "image", "data": base64.b64encode(png).decode("ascii"), "mimeType": "image/png"}]
            width = int(a.get("max_width") or 600)
            full = s.full_width()
            if width >= full:
                png = s.screenshot()
                return [{"type": "image", "data": base64.b64encode(png).decode("ascii"), "mimeType": "image/png"}]
            jpg = s.screenshot(max_width=width, jpeg=True)
            factor = round(full / width, 4)
            return [
                {"type": "image", "data": base64.b64encode(jpg).decode("ascii"), "mimeType": "image/jpeg"},
                _text(f"This image is {width} px wide; the tap frame is {full} px. "
                      f"Multiply x and y read off this image by {factor} for sim_tap and sim_swipe."),
            ]
        if name not in handlers:
            raise SimError(f"unknown tool {name}")
        return [_text(handlers[name]())]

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
                "instructions": "Drives the iOS Simulator in a WSM macOS VM. Start with sim_doctor; use sim_ui to find "
                "elements and sim_tap with a label to press them; sim_screenshot to look. " + COORDS,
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
            except Exception as e:  # report, don't crash the server
                traceback.print_exc(file=sys.stderr)
                result = {"content": [_text(f"{type(e).__name__}: {e}")], "isError": True}
        else:
            return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"method not found: {method}"}}
        return {"jsonrpc": "2.0", "id": mid, "result": result}


def serve(config: Optional[Config] = None) -> int:
    server = Server(config)
    stdin = sys.stdin.buffer
    out = sys.stdout.buffer
    for raw in stdin:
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
