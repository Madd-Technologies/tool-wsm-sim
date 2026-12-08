"""The `wsm-sim` command line."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import __version__
from .core import Config, SimError, Simulator


def _print(value, as_json: bool) -> None:
    if as_json or not isinstance(value, (str, list)):
        print(json.dumps(value, indent=None if as_json else 2))
    elif isinstance(value, list):
        for item in value:
            print(item if isinstance(item, str) else json.dumps(item))
    else:
        print(value)


def _ui_text(ui: dict) -> str:
    lines = []
    for e in ui["elements"]:
        acts = " [" + ",".join(a.replace("AX", "").lower() for a in e["actions"]) + "]" if e["actions"] else ""
        lines.append(f'{e["x"]:>5},{e["y"]:<5} {e["role"]:<14} {e["label"]}{acts}')
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="wsm-sim",
        description="Drive the iOS Simulator in WSM's macOS VM from the host. "
        "Coordinates are screenshot pixels of the booted device.",
    )
    p.add_argument("--version", action="version", version=f"wsm-sim {__version__}")
    p.add_argument("--json", action="store_true", help="print machine-readable JSON")
    p.add_argument("--device", help="device name or UDID (default: the booted one, or $WSM_SIM_DEVICE)")
    sub = p.add_subparsers(dest="cmd", required=True, metavar="command")

    sub.add_parser("doctor", help="check SSH, Xcode, runtimes, Accessibility and the booted device")
    sub.add_parser("devices", help="list simulator devices")
    b = sub.add_parser("boot", help="boot a device and open it in the Simulator app")
    b.add_argument("name", nargs="?", help="device name or UDID")
    sub.add_parser("shutdown", help="shut down every simulator device")

    i = sub.add_parser("install", help="install a simulator build (.app folder, .tar.gz, .zip or URL)")
    i.add_argument("source")
    for name, text in (("launch", "launch an app (restarting it if running)"), ("terminate", "stop an app"),
                       ("uninstall", "remove an app")):
        s = sub.add_parser(name, help=text)
        s.add_argument("bundle", help="bundle identifier")
        if name == "launch":
            s.add_argument("args", nargs="*", help="launch arguments")
    sub.add_parser("apps", help="list installed user apps")
    o = sub.add_parser("open-url", help="open a URL or deep link on the device")
    o.add_argument("url")
    lg = sub.add_parser("logs", help="recent log lines from an app")
    lg.add_argument("bundle")
    lg.add_argument("--seconds", type=int, default=120)
    lg.add_argument("--grep")

    sh = sub.add_parser("screenshot", help="save a PNG of the device screen")
    sh.add_argument("-o", "--output", default="screenshot.png")
    sub.add_parser("ui", help="list on-screen elements with their centre points")
    t = sub.add_parser("tap", help="tap an element by label, or a point with --x/--y")
    t.add_argument("label", nargs="?")
    t.add_argument("--x", type=float)
    t.add_argument("--y", type=float)
    t.add_argument("--index", type=int, default=0, help="which match, when several share the label")
    sw = sub.add_parser("swipe", help="drag from one point to another")
    for a in ("x1", "y1", "x2", "y2"):
        sw.add_argument(a, type=float)
    sw.add_argument("--ms", type=int, default=300)
    sc = sub.add_parser("scroll", help="scroll the page")
    sc.add_argument("direction", nargs="?", default="down", choices=["down", "up", "left", "right"])
    sc.add_argument("--amount", type=float, default=0.5, help="fraction of the screen, 0.1 to 0.8")
    ty = sub.add_parser("type", help="type text into the focused field")
    ty.add_argument("text")
    k = sub.add_parser("key", help="press a key")
    k.add_argument("name", choices=["return", "escape", "delete", "tab", "space", "up", "down", "left", "right"])
    sub.add_parser("home", help="press the Home button")
    w = sub.add_parser("wait", help="wait until an element with this label appears")
    w.add_argument("label")
    w.add_argument("--timeout", type=float, default=30)

    sub.add_parser("mcp", help="run as an MCP server over stdio")
    return p


def run(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.cmd == "mcp":
        from .mcp import serve
        return serve(Config(device=args.device) if args.device else None)

    cfg = Config()
    if args.device:
        cfg.device = args.device
    sim = Simulator(cfg)
    j = args.json
    try:
        c = args.cmd
        if c == "doctor":
            checks = sim.doctor()
            if j:
                _print([{"check": n, "ok": ok, "detail": d} for n, ok, d in checks], True)
            else:
                for n, ok, d in checks:
                    print(f"{'ok ' if ok else 'NO '} {n}: {d}")
            return 0 if all(ok for _, ok, _ in checks) else 1
        if c == "devices":
            devs = sim.devices()
            _print(devs if j else [f'{d["state"]:<9} {d["name"]:<28} {d["runtime"]:<10} {d["udid"]}' for d in devs], j)
        elif c == "boot":
            _print(sim.boot(args.name), j)
        elif c == "shutdown":
            sim.shutdown()
        elif c == "install":
            _print(sim.install(args.source), j)
        elif c == "launch":
            _print(sim.launch(args.bundle, args.args), j)
        elif c == "terminate":
            sim.terminate(args.bundle)
        elif c == "uninstall":
            sim.uninstall(args.bundle)
        elif c == "apps":
            _print(sim.apps(), j)
        elif c == "open-url":
            sim.open_url(args.url)
        elif c == "logs":
            print(sim.logs(args.bundle, args.seconds, args.grep))
        elif c == "screenshot":
            png = sim.screenshot()
            Path(args.output).write_bytes(png)
            _print({"saved": str(Path(args.output).resolve()), "bytes": len(png)} if j else str(Path(args.output).resolve()), j)
        elif c == "ui":
            ui = sim.ui()
            print(json.dumps(ui) if j else _ui_text(ui))
        elif c == "tap":
            _print(sim.tap(args.label, args.x, args.y, args.index), j)
        elif c == "swipe":
            _print(sim.swipe(args.x1, args.y1, args.x2, args.y2, args.ms), j)
        elif c == "scroll":
            _print(sim.scroll(args.direction, args.amount), j)
        elif c == "type":
            _print(sim.type(args.text), j)
        elif c == "key":
            _print(sim.key(args.name), j)
        elif c == "home":
            _print(sim.home(), j)
        elif c == "wait":
            _print(sim.wait_for(args.label, args.timeout), j)
        return 0
    except SimError as e:
        if j:
            print(json.dumps({"ok": False, "error": str(e)}))
        else:
            print(f"wsm-sim: {e}", file=sys.stderr)
        return 2


def main() -> None:
    sys.exit(run())
