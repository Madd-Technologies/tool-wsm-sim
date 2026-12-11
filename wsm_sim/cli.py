"""The `wsm-sim` command line."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import __version__
from .core import (Config, SimError, Simulator, delete_baseline, filter_requests, format_compare, format_requests,
                   format_timeline, format_ui, list_baselines)
from .flow import load_flow, run_flow

KEYS_HELP = "return, escape, delete, tab, space, up, down, left, right, home, end, pageup, pagedown, or a combo like cmd+a"


def _print(value, as_json: bool) -> None:
    if as_json:
        print(json.dumps(value))
    elif isinstance(value, str):
        print(value)
    elif isinstance(value, list) and all(isinstance(v, str) for v in value):
        print("\n".join(value))
    else:
        print(json.dumps(value, indent=2))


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

    def cmd(name: str, text: str) -> argparse.ArgumentParser:
        return sub.add_parser(name, help=text, description=text)

    # devices and apps
    cmd("doctor", "check SSH, Xcode, runtimes, Accessibility, the booted device and USB devices")
    cmd("devices", "list simulator devices")
    cmd("boot", "boot a device and open it in the Simulator app").add_argument("name", nargs="?", help="device name or UDID")
    cmd("shutdown", "shut down every simulator device")
    cmd("erase", "wipe the device: every app, account and setting").add_argument("--yes", action="store_true", help="really erase")
    cmd("install", "install a simulator build (.app folder, .tar.gz, .zip or URL)").add_argument("source")
    la = cmd("launch", "launch an app, restarting it if it runs")
    la.add_argument("bundle")
    la.add_argument("args", nargs="*", help="launch arguments")
    la.add_argument("--env", action="append", default=[], metavar="KEY=VALUE", help="environment variable for the app (repeatable)")
    la.add_argument("--capture", action="store_true", help="keep stdout/stderr for `console`")
    la.add_argument("--keep", action="store_true", help="bring a running app to the front as it was, without restarting it")
    for name, text in (("terminate", "stop an app"), ("uninstall", "remove an app and its data")):
        cmd(name, text).add_argument("bundle")
    cmd("apps", "list installed user apps")
    cmd("open-url", "open a URL or deep link on the device").add_argument("url")
    lg = cmd("logs", "recent log lines from an app")
    lg.add_argument("bundle")
    lg.add_argument("--seconds", type=int, default=120)
    lg.add_argument("--grep")

    # screen
    sh = cmd("screenshot", "save a PNG of the device screen")
    sh.add_argument("-o", "--output", default="screenshot.png")
    sh.add_argument("--max-width", type=int, help="shrink to this width (saves a JPEG if the name ends in .jpg)")
    u = cmd("ui", "list on-screen elements with a ref and their centre points")
    u.add_argument("--all", action="store_true", help="include controls with no label")
    u.add_argument("--text", help="only labels containing this")
    u.add_argument("--role", help="only this role, e.g. Button")
    cmd("audit", "accessibility check: missing labels, small touch targets, shared labels")
    se = cmd("settle", "wait until the screen stops changing, then save that screenshot")
    se.add_argument("-o", "--output", default="settled.png")
    se.add_argument("--timeout", type=float, default=5)
    se.add_argument("--max-width", type=int)
    wa = cmd("watch", "report what appears and disappears on screen over a few seconds")
    wa.add_argument("seconds", nargs="?", type=float, default=3)
    wa.add_argument("--interval", type=int, default=250, help="ms between samples")
    wa.add_argument("--tap", metavar="LABEL", help="tap this after the first sample, to see what it does")
    bu = cmd("burst", "record a few seconds and save one contact sheet of evenly spaced frames (needs ffmpeg)")
    bu.add_argument("seconds", nargs="?", type=float, default=2)
    bu.add_argument("-o", "--output", default="burst.jpg")
    bu.add_argument("--frames", type=int, default=12)
    bu.add_argument("--columns", type=int, default=4)
    bu.add_argument("--width", type=int, default=260, help="width of each frame in pixels")
    bu.add_argument("--tap", metavar="LABEL", help="tap this once recording starts")

    co = cmd("compare", "save the screen as a known-good capture, or check the screen against one (exit 1 when it differs)")
    co.add_argument("action", choices=["save", "check", "list", "delete"])
    co.add_argument("name", nargs="?", help="saved screen name (check also takes a PNG path)")
    co.add_argument("-o", "--output", default="compare.png", help="check: where to save the saved | now | changes picture")
    co.add_argument("--ignore", action="append", default=[], metavar="X,Y,W,H", help="leave out a rectangle (screenshot pixels; repeatable)")
    co.add_argument("--ignore-label", action="append", default=[], metavar="TEXT", help="leave out elements whose label contains this (repeatable)")
    co.add_argument("--with-status-bar", action="store_true", help="compare the clock and battery too")
    co.add_argument("--tolerance", type=int, default=32, help="colour difference per channel to ignore, 0-255")
    co.add_argument("--threshold", type=float, default=0.0, help="percent of the screen allowed to change")

    ph = cmd("phone", "real iPhones and iPads plugged into the PC and passed to the Mac: list, info, apps, install, uninstall, launch, terminate, pull")
    ph.add_argument("action", choices=["list", "info", "apps", "install", "uninstall", "launch", "terminate", "pull"])
    ph.add_argument("target", nargs="?", help="bundle id (launch, terminate, uninstall, pull) or build path (install: .ipa or .app)")
    ph.add_argument("path", nargs="?", help="pull: file path inside the app's data container")
    ph.add_argument("--on", metavar="DEVICE", help="device name, UDID or id (default: the first attached)")
    ph.add_argument("--all", action="store_true", help="apps: include Apple's and system apps")
    ph.add_argument("--keep", action="store_true", help="launch: bring a running app forward instead of restarting it")
    ph.add_argument("-o", "--output", help="pull: where to save the file")

    # network, speed, live view
    ne = cmd("network", "log the simulator's network connections, watched passively in the guest (hosts and sizes, no content)")
    ne.add_argument("action", choices=["start", "show", "stop"])
    ne.add_argument("--minutes", type=float, default=15, help="start: stop by itself after this long (max 60)")
    ne.add_argument("--app", help="show/stop: only this process name")
    ne.add_argument("--bundle", help="show/stop: only this installed app")
    ne.add_argument("--host", help="show/stop: only hosts containing this")
    pf = cmd("perf", "sample a running app's CPU and memory")
    pf.add_argument("bundle")
    pf.add_argument("--seconds", type=float, default=10)
    pf.add_argument("--interval", type=float, default=1.0)
    lt = cmd("launch-time", "restart an app a few times and time its first frame and when it is ready")
    lt.add_argument("bundle")
    lt.add_argument("--runs", type=int, default=3)
    lt.add_argument("--timeout", type=float, default=20)
    lv = cmd("live", "serve a live view of the screen and actions at http://127.0.0.1:PORT/ until Ctrl+C")
    lv.add_argument("--port", type=int, default=8765)
    lv.add_argument("--fps", type=float, default=3)
    lv.add_argument("--width", type=int, default=420)
    lv.add_argument("--open", action="store_true", help="open it in the default browser")

    # touch and keys
    t = cmd("tap", "tap an element by label, by --ref from the last `ui` list, or a point with --x/--y")
    t.add_argument("label", nargs="?")
    t.add_argument("--x", type=float)
    t.add_argument("--y", type=float)
    t.add_argument("--index", type=int, default=0, help="which match, when several share the label")
    t.add_argument("--role", help="only match this role, e.g. Button")
    t.add_argument("--exact", action="store_true", help="whole-label matches only")
    t.add_argument("--ref", help="an element ref from the last `ui` list, e.g. e3")
    g = t.add_mutually_exclusive_group()
    g.add_argument("--double", action="store_true", help="double-tap")
    g.add_argument("--long", type=int, nargs="?", const=800, metavar="MS", help="long-press (default 800 ms)")
    sw = cmd("swipe", "drag from one point to another")
    for a in ("x1", "y1", "x2", "y2"):
        sw.add_argument(a, type=float)
    sw.add_argument("--ms", type=int, default=300)
    sc = cmd("scroll", "scroll the page, or with --to until a label is on screen")
    sc.add_argument("direction", nargs="?", default="down", choices=["down", "up", "left", "right"])
    sc.add_argument("--amount", type=float, default=0.5, help="fraction of the screen, 0.1 to 0.8")
    sc.add_argument("--to", metavar="TEXT", help="keep scrolling until an element with this label shows")
    cmd("type", "type text into the focused field").add_argument("text")
    cmd("key", "press a key: " + KEYS_HELP).add_argument("combo")
    cmd("home", "press the Home button")
    cmd("rotate", "rotate the device").add_argument("direction", nargs="?", default="right", choices=["left", "right"])
    cmd("shake", "shake gesture")
    w = cmd("wait", "wait until an element with this label appears (or with --gone disappears)")
    w.add_argument("label")
    w.add_argument("--timeout", type=float, default=30)
    w.add_argument("--gone", action="store_true")
    asr = cmd("assert", "fail unless an element with this label is on screen now (--not: is absent)")
    asr.add_argument("label")
    asr.add_argument("--not", dest="absent", action="store_true")

    # device state
    st = cmd("settings", "show or change appearance, text size, contrast, location, status bar and autocorrect")
    st.add_argument("--appearance", choices=["light", "dark"])
    st.add_argument("--text-size", choices=list(Simulator.CONTENT_SIZES), help="Dynamic Type size")
    st.add_argument("--contrast", choices=["on", "off"], help="Increase Contrast")
    st.add_argument("--location", metavar="LAT,LON", help="GPS position, or 'clear'")
    st.add_argument("--status-bar", choices=["demo", "clear"], help="demo pins 9:41 and full bars")
    st.add_argument("--autocorrect", choices=["on", "off"], help="off types text exactly (autocorrect, capitals, predictions)")
    pv = cmd("privacy", "grant, revoke or reset an app permission")
    pv.add_argument("action", choices=["grant", "revoke", "reset"])
    pv.add_argument("service", choices=list(Simulator.PRIVACY_SERVICES))
    pv.add_argument("bundle", nargs="?")
    pu = cmd("push", "send a push notification to an app")
    pu.add_argument("bundle")
    pu.add_argument("payload", help='APNs JSON, a path to a .json file, or plain text for the alert')
    cmd("biometric", "Face ID / Touch ID").add_argument("action", choices=["enroll", "unenroll", "match", "fail"])
    cb = cmd("clipboard", "read the pasteboard, or set it")
    cb.add_argument("text", nargs="?")
    cmd("add-media", "add a photo or video to the device's Photos").add_argument("path")
    rc = cmd("record", "record the screen: start, then stop -o file.mp4")
    rc.add_argument("action", choices=["start", "stop"])
    rc.add_argument("-o", "--output", default="recording.mp4")

    # app data
    ad = cmd("app-data", "inspect an app: files, defaults, pull, container, console, crashes")
    ad.add_argument("what", choices=["files", "defaults", "pull", "container", "console", "crashes"])
    ad.add_argument("bundle")
    ad.add_argument("path", nargs="?", help="for files: a subfolder; for pull: the file")
    ad.add_argument("-o", "--output", help="for pull: save here instead of printing")
    ad.add_argument("--latest", action="store_true", help="for crashes: print the newest report")

    fl = cmd("flow", "run a JSON test flow (see the README)")
    fl.add_argument("file")
    fl.add_argument("--out", help="folder for screenshots", default=None)

    cmd("mcp", "run as an MCP server over stdio")
    return p


def _payload(text: str) -> dict:
    p = Path(text)
    if text.endswith(".json") and p.is_file():
        text = p.read_text(encoding="utf-8-sig")
    try:
        data = json.loads(text)
    except ValueError:
        return {"aps": {"alert": text}}
    if not isinstance(data, dict):
        raise SimError("the payload must be a JSON object")
    return data


def _dispatch(sim: Simulator, args: argparse.Namespace):
    c = args.cmd
    if c == "devices":
        devs = sim.devices()
        return devs if args.json else [f'{d["state"]:<9} {d["name"]:<28} {d["runtime"]:<10} {d["udid"]}' for d in devs]
    if c == "boot":
        return sim.boot(args.name)
    if c == "shutdown":
        return sim.shutdown() or "shut down"
    if c == "erase":
        return sim.erase(args.yes) or "erased"
    if c == "install":
        return sim.install(args.source)
    if c == "launch":
        env = dict(e.split("=", 1) for e in args.env if "=" in e)
        return sim.launch(args.bundle, args.args, env, args.capture, restart=not args.keep)
    if c == "terminate":
        return sim.terminate(args.bundle) or "stopped"
    if c == "uninstall":
        return sim.uninstall(args.bundle) or "removed"
    if c == "apps":
        return sim.apps()
    if c == "open-url":
        return sim.open_url(args.url) or "opened"
    if c == "logs":
        return sim.logs(args.bundle, args.seconds, args.grep)
    if c == "screenshot":
        jpeg = args.output.lower().endswith((".jpg", ".jpeg"))
        data = sim.screenshot(args.max_width, jpeg)
        Path(args.output).write_bytes(data)
        saved = str(Path(args.output).resolve())
        return {"saved": saved, "bytes": len(data)} if args.json else saved
    if c == "ui":
        r = sim.ui(args.all, True, args.text, args.role, remember=True)
        return r if args.json else format_ui(r)
    if c == "audit":
        issues = sim.audit()
        if args.json:
            return issues
        return [f'{i["issue"]}: {i["role"]} "{i["label"]}" at {i["x"]},{i["y"]} ({i["detail"]})' for i in issues] or "no issues found"
    if c == "settle":
        r = sim.settle(args.timeout, args.max_width, args.output.lower().endswith((".jpg", ".jpeg")))
        Path(args.output).write_bytes(r.pop("image"))
        r["saved"] = str(Path(args.output).resolve())
        return r if args.json else (f'{"settled" if r["stable"] else "still moving"} after {r["seconds"]} s '
                                    f'({r["frames"]} frames): {r["saved"]}')
    if c == "watch":
        w = sim.watch(args.seconds, args.interval, args.tap)
        return w if args.json else format_timeline(w)
    if c == "burst":
        r = sim.burst(args.seconds, args.frames, args.columns, args.width, args.tap)
        Path(args.output).write_bytes(r.pop("image"))
        r["saved"] = str(Path(args.output).resolve())
        return r if args.json else (f'{r["frames"]} frames ({r["columns"]}x{r["rows"]}, left to right) at '
                                    + ", ".join(f"{t}s" for t in r["times"]) + f': {r["saved"]}')
    if c == "phone":
        from .phones import Phones, format_devices
        ph, act = Phones(sim), args.action
        if act == "list":
            r = ph.list()
            return r if args.json else format_devices(r)
        if act == "info":
            return ph.info(args.on)
        if act == "apps":
            r = ph.apps(args.on, args.all)
            return r if args.json else [f'{a["bundle"]}  {a["name"]} {a["version"] or ""}'.rstrip() for a in r] or "no apps"
        if not args.target:
            raise SimError(f"phone {act} needs a " + ("build path" if act == "install" else "bundle id"))
        if act == "install":
            return ph.install(args.target, args.on)
        if act == "uninstall":
            return ph.uninstall(args.target, args.on)
        if act == "launch":
            return ph.launch(args.target, args.on, not args.keep)
        if act == "terminate":
            return ph.terminate(args.target, args.on)
        if not args.path:
            raise SimError("phone pull needs a bundle id and a path inside its data container")
        data = ph.pull(args.target, args.path, args.on)
        out = Path(args.output or Path(args.path).name)
        out.write_bytes(data)
        return f"saved {len(data)} bytes to {out.resolve()}"
    if c == "compare":
        if args.action == "list":
            rows = list_baselines()
            return rows if args.json else ([f'{b["name"]}: {b["device"] or "?"} saved {b["saved"] or "?"}' for b in rows]
                                           or "no saved screens yet")
        if not args.name:
            raise SimError(f"compare {args.action} needs a name")
        if args.action == "delete":
            return delete_baseline(args.name)
        if args.action == "save":
            r = sim.baseline_save(args.name)
            return r if args.json else f'saved "{args.name}" ({r["device"]}): {r["path"]}'
        try:
            boxes = [[float(v) for v in s.split(",")] for s in args.ignore]
        except ValueError:
            raise SimError("--ignore takes X,Y,W,H")
        if any(len(b) != 4 for b in boxes):
            raise SimError("--ignore takes X,Y,W,H")
        r = sim.compare(args.name, boxes, args.ignore_label, not args.with_status_bar, args.tolerance, args.threshold)
        Path(args.output).write_bytes(r.pop("image"))
        r["picture"] = str(Path(args.output).resolve())
        text = r if args.json else format_compare(r, args.name) + f'\n{r["picture"]}'
        if not r["passed"]:
            raise _FlowFailed(json.dumps(text) if args.json else text)
        return text
    if c == "network":
        if args.action == "start":
            r = sim.network_start(args.minutes)
            return r if args.json else (f"logging connections on {r['interface']} for up to {r['minutes']:g} min; "
                                        "wsm-sim network show / stop")
        if args.action == "show":
            r = sim.network_show(args.app, args.host, args.bundle)
            rows = r["requests"]
        else:
            app = sim._executable(args.bundle) if args.bundle else args.app
            r = sim.network_stop()
            rows = filter_requests(r["requests"], app, args.host)
        if args.json:
            return rows
        note = "" if args.action == "stop" else ("still capturing" if r["capturing"] else "capture has stopped")
        return format_requests(rows) + (f"\n({note})" if note else "")
    if c == "perf":
        r = sim.perf(args.bundle, args.seconds, args.interval)
        return r if args.json else (f"{args.bundle} over {r['seconds']} s: CPU avg {r['cpu_percent']['avg']}% "
                                    f"max {r['cpu_percent']['max']}% (100% = one core); memory {r['memory_mb']['start']} -> "
                                    f"{r['memory_mb']['end']} MB, max {r['memory_mb']['max']} MB")
    if c == "launch-time":
        r = sim.launch_time(args.bundle, args.runs, args.timeout)
        if args.json:
            return r
        runs = "; ".join(f"first frame {x['first_frame']} s, "
                         + (f"ready {x['ready']} s" if x["ready"] is not None else "never settled") for x in r["runs"])
        return (f"{args.bundle}: median first frame {r['first_frame_median']} s, ready {r['ready_median']} s "
                f"(from screenshots, about 0.3 s resolution). Runs: {runs}")
    if c == "live":
        from .live import LiveServer
        server = LiveServer(sim, args.port, args.fps, args.width)
        print(f"live view at {server.url} (Ctrl+C to stop)", flush=True)
        if args.open:
            import webbrowser
            webbrowser.open(server.url)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            server.stop()
        return "stopped"
    if c == "tap":
        if args.double:
            return sim.double_tap(args.label, args.x, args.y, args.index, args.ref)
        if args.long:
            return sim.long_press(args.label, args.x, args.y, args.long, args.index, args.ref)
        return sim.tap(args.label, args.x, args.y, args.index, args.role, args.exact, args.ref)
    if c == "swipe":
        return sim.swipe(args.x1, args.y1, args.x2, args.y2, args.ms)
    if c == "scroll":
        return sim.scroll_to(args.to, args.direction) if args.to else sim.scroll(args.direction, args.amount)
    if c == "type":
        return sim.type(args.text)
    if c == "key":
        return sim.key(args.combo)
    if c == "home":
        return sim.home()
    if c == "rotate":
        return sim.rotate(args.direction)
    if c == "shake":
        return sim.shake()
    if c == "wait":
        return sim.wait_gone(args.label, args.timeout) if args.gone else sim.wait_for(args.label, args.timeout)
    if c == "assert":
        return sim.assert_not_visible(args.label) if args.absent else sim.assert_visible(args.label)
    if c == "settings":
        done = []
        if args.appearance:
            done.append("appearance " + sim.appearance(args.appearance))
        if args.text_size:
            done.append("text size " + sim.content_size(args.text_size))
        if args.contrast:
            done.append("contrast " + sim.increase_contrast(args.contrast == "on"))
        if args.location:
            if args.location == "clear":
                done.append("location " + sim.location())
            else:
                lat, lon = (float(n) for n in args.location.split(","))
                done.append("location " + sim.location(lat, lon))
        if args.status_bar:
            done.append("status bar " + sim.status_bar(clear=args.status_bar == "clear"))
        if args.autocorrect:
            done.append("autocorrect " + sim.autocorrect(args.autocorrect == "on"))
        if done:
            return "; ".join(done)
        return {"appearance": sim.appearance(), "content_size": sim.content_size(),
                "increase_contrast": sim.increase_contrast(), "autocorrect": sim.autocorrect()}
    if c == "privacy":
        return sim.privacy(args.action, args.service, args.bundle)
    if c == "push":
        return sim.push(args.bundle, _payload(args.payload))
    if c == "biometric":
        return sim.biometric(args.action)
    if c == "clipboard":
        return sim.clipboard(args.text)
    if c == "add-media":
        return sim.add_media(args.path)
    if c == "record":
        if args.action == "start":
            return sim.record_start()
        data = sim.record_stop()
        Path(args.output).write_bytes(data)
        return str(Path(args.output).resolve())
    if c == "app-data":
        w, b = args.what, args.bundle
        if w == "files":
            return sim.files(b, args.path or "") or "(empty)"
        if w == "defaults":
            return sim.defaults(b)
        if w == "container":
            return sim.container(b)
        if w == "console":
            return sim.console(b)
        if w == "crashes":
            return sim.crashes(b, args.latest)
        if not args.path:
            raise SimError("pull needs a path inside the app's data container")
        data = sim.pull(b, args.path)
        if args.output:
            Path(args.output).write_bytes(data)
            return str(Path(args.output).resolve())
        return data.decode("utf-8", "replace")
    if c == "flow":
        report = run_flow(sim, load_flow(args.file), args.out)
        report.pop("_failure_png", None)
        if args.json:
            return report
        lines = [f'{"ok " if s["ok"] else "NO "} {s["step"]:>3}. {s["action"]} {json.dumps(s["value"])} ({s["ms"]} ms)'
                 + (f'\n       {s["error"]}' if not s["ok"] else "") for s in report["steps"]]
        lines.append(("passed" if report["ok"] else f'failed at step {report["failed_step"]}') + f' in {report["seconds"]} s'
                     + (f'; screenshot: {report["failure_screenshot"]}' if report.get("failure_screenshot") else ""))
        if not report["ok"]:
            raise _FlowFailed("\n".join(lines))
        return lines
    raise SimError(f"unknown command {c}")


class _FlowFailed(Exception):
    pass


def run(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.cmd == "mcp":
        return __import__("wsm_sim.mcp", fromlist=["serve"]).serve(Config(device=args.device) if args.device else None)
    cfg = Config()
    if args.device:
        cfg.device = args.device
    sim = Simulator(cfg)
    try:
        if args.cmd == "doctor":
            checks = sim.doctor()
            if args.json:
                _print([{"check": n, "ok": ok, "detail": d} for n, ok, d in checks], True)
            else:
                for n, ok, d in checks:
                    print(f"{'ok ' if ok else 'NO '} {n}: {d}")
            return 0 if all(ok for _, ok, _ in checks) else 1
        _print(_dispatch(sim, args), args.json)
        return 0
    except _FlowFailed as e:
        print(str(e))
        return 1
    except SimError as e:
        if args.json:
            print(json.dumps({"ok": False, "error": str(e)}))
        else:
            print(f"wsm-sim: {e}", file=sys.stderr)
        return 2


def main() -> None:
    sys.exit(run())
