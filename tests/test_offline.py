"""Tests that need no VM: formatting, the accessibility audit, flows, the MCP protocol and the CLI parser."""

import json
import os
import tempfile
import unittest
import urllib.request

from wsm_sim import flow
from wsm_sim.cli import build_parser
from wsm_sim.core import (SimError, Simulator, audit_elements, burst_command, describe_action, diff_samples,
                          filter_requests, format_requests, format_timeline, format_ui, log_action, parse_perf,
                          summarize_labels, summarize_launches, summarize_perf)
from wsm_sim.mcp import TOOLS, Server

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR" + (1206).to_bytes(4, "big") + (2622).to_bytes(4, "big")


def el(role, label, x=100, y=100, w=150, h=150, actions=("AXPress",)):
    return {"role": role, "label": label, "x": x, "y": y, "w": w, "h": h, "actions": list(actions)}


NET_ROWS = [
    {"t": 0.5, "app": "MyApp", "proto": "https", "host": "api.example.com", "port": 443, "ms": 120, "up": 900, "down": 4200},
    {"t": 1.0, "app": "MyApp", "method": "GET", "proto": "http", "host": "cdn.example.com", "port": 80, "path": "/a.png", "status": 404, "ms": 30, "up": 200, "down": 300},
    {"t": 1.2, "app": "nsurlsessiond", "proto": "https", "host": "apple.com", "open": True, "port": 443, "ms": 50, "up": 10, "down": 10, "error": "timeout"},
]


class FakeSim:
    """Records calls; elements decide what wait/assert see."""

    def __init__(self, elements=()):
        self.calls = []
        self.elements = list(elements)

    def __getattr__(self, name):
        def call(*a, **k):
            self.calls.append((name, a, k))
            return "ok"
        return call

    def _labels(self, text):
        return [e for e in self.elements if text.lower() in e["label"].lower()]

    def wait_for(self, label, timeout=30):
        self.calls.append(("wait_for", (label, timeout), {}))
        hits = self._labels(label)
        if not hits:
            raise SimError(f'"{label}" did not appear')
        return hits[0]

    def assert_visible(self, label, timeout=0):
        return self.wait_for(label, timeout)

    def network_start(self, minutes=15):
        return {"interface": "en0", "minutes": minutes}

    def network_show(self, *a):
        return {"capturing": True, "requests": NET_ROWS}

    def network_stop(self):
        return {"capturing": False, "requests": NET_ROWS}

    def screen(self):
        return {"pixels": {"w": 1206, "h": 2622}}

    def device(self, want=None):
        return {"name": "iPhone 17 Pro", "udid": "U"}

    def assert_not_visible(self, label, timeout=0):
        if self._labels(label):
            raise SimError(f'"{label}" was still on screen')
        return {"ok": True}

    def screenshot(self, max_width=None, jpeg=False):
        return PNG

    def ui(self, *a, **k):
        return {"screen": {"pixels": {"w": 1206, "h": 2622}, "scale": 3}, "elements": self.elements}

    def full_width(self):
        return 1206

    def doctor(self):
        return [("macOS reachable over SSH", True, "fake")]

    def settle(self, timeout=5, max_width=None, jpeg=False):
        return {"stable": True, "seconds": 0.6, "frames": 2, "image": PNG}

    def watch(self, seconds=3, interval_ms=250, tap=None):
        return {"tapped": tap, "samples": 3, "seconds": seconds, "start": [], "timeline": []}

    def burst(self, seconds=2, frames=12, columns=4, width=260, tap=None):
        return {"image": PNG, "frames": frames, "columns": columns, "rows": 3, "times": [0.0], "video_bytes": 1}


class FormatAndAudit(unittest.TestCase):
    def test_format_ui_is_compact(self):
        text = format_ui({"screen": {"pixels": {"w": 1206, "h": 2622}},
                          "elements": [el("Button", "Sign in"), el("StaticText", "Hello", actions=())]})
        self.assertIn("screen 1206x2622 px, 2 elements", text)
        self.assertIn('100,100 Button "Sign in" [press]', text)
        self.assertIn('StaticText "Hello"', text.splitlines()[2])

    def test_audit_finds_missing_labels_small_targets_and_shared_labels(self):
        issues = audit_elements([
            el("Button", ""),
            el("Button", "Close", w=60, h=60),  # 20 pt at 3x
            el("Button", "Delete"), el("Button", "Delete"),
            el("StaticText", "Tiny text", w=30, h=30),  # not a control: no size issue
        ], 3, Simulator.INTERACTIVE)
        kinds = sorted(i["issue"] for i in issues)
        self.assertEqual(kinds, ["no label", "shared label", "small touch target"])

    def test_audit_clean_screen(self):
        self.assertEqual(audit_elements([el("Button", "OK")], 3, Simulator.INTERACTIVE), [])


class Watching(unittest.TestCase):
    def test_timeline_reports_appear_and_gone_once(self):
        samples = [{"t": 0, "labels": ["Button: Save"]},
                   {"t": 0.25, "labels": ["Button: Save", "StaticText: Saving..."]},
                   {"t": 0.5, "labels": ["Button: Save", "StaticText: Saving..."]},
                   {"t": 1.1, "labels": ["Button: Save", "StaticText: Saved"]}]
        tl = diff_samples(samples)
        self.assertEqual(tl, [{"t": 0.25, "appeared": ["StaticText: Saving..."], "gone": []},
                              {"t": 1.1, "appeared": ["StaticText: Saved"], "gone": ["StaticText: Saving..."]}])
        text = format_timeline({"seconds": 1.1, "samples": 4, "tapped": "Save", "timeline": tl})
        self.assertIn(" 0.25s + StaticText: Saving...", text)
        self.assertIn(" 1.10s - StaticText: Saving...", text)
        self.assertIn("nothing on screen changed", format_timeline({"seconds": 1, "samples": 2, "timeline": []}))

    def test_burst_command_tiles_even_frames(self):
        cmd = burst_command("ffmpeg", "in.mp4", "out.jpg", 2, 12, 4, 260)
        vf = cmd[cmd.index("-vf") + 1]
        self.assertIn("fps=6.0000", vf)
        self.assertIn("tile=4x3", vf)
        self.assertEqual(cmd[-1], "out.jpg")
        other = burst_command("ffmpeg", "a", "b", 1, 10, 5, 200)
        self.assertIn("tile=5x2", other[other.index("-vf") + 1])


class Labels(unittest.TestCase):
    def test_summary_is_short_single_line_and_deduped(self):
        long_text = "Hi there,\n\nthis draft goes on and on " * 5
        text = summarize_labels(["OK", "OK", long_text] + [f"Row {i}" for i in range(40)])
        self.assertNotIn("\n", text)
        self.assertEqual(text.count("OK"), 1)
        self.assertIn("...", text)
        self.assertTrue(text.endswith("and 17 more"))


class Flows(unittest.TestCase):
    def test_every_action_has_a_handler(self):
        handlers = flow._actions(FakeSim(), [], None)
        self.assertEqual(sorted(handlers), flow.ACTIONS)

    def test_bad_steps_fail_before_running(self):
        for bad in ([], {}, [{"tap": "a", "type": "b"}], [{"nope": 1}], [3]):
            with self.assertRaises(SimError):
                flow.parse_steps(bad)
        self.assertEqual(flow.parse_steps(["home"])[0][0], "home")
        self.assertEqual(flow.parse_steps({"steps": [{"tap": "OK", "index": 1}]}),
                         [("tap", "OK", {"index": 1})])

    def test_flow_passes_and_dispatches(self):
        sim = FakeSim([el("Button", "Welcome back")])
        report = flow.run_flow(sim, [
            {"launch": "com.example.app", "env": {"UITEST": "1"}},
            {"launch": "com.example.app", "restart": False},
            {"autocorrect": "off"},
            {"tap": "Sign in", "index": 1},
            {"tap": [10, 20]},
            {"long_press": "Row", "ms": 500},
            {"type": "hi"}, {"key": "cmd+a"},
            {"assert": "Welcome"}, {"assert_not": "Error"},
            {"location": [30.27, -97.74]},
        ])
        self.assertTrue(report["ok"], report)
        names = [c[0] for c in sim.calls]
        self.assertIn("launch", names)
        self.assertIn(("tap", ("Sign in",), {"index": 1, "role": None, "exact": False}), sim.calls)
        self.assertIn(("tap", (), {"x": 10.0, "y": 20.0}), sim.calls)
        self.assertIn(("long_press", ("Row", None, None, 500, 0), {}), sim.calls)
        self.assertIn(("location", (30.27, -97.74), {}), sim.calls)
        self.assertIn(("launch", ("com.example.app", [], None, False), {"restart": False}), sim.calls)
        self.assertIn(("autocorrect", (False,), {}), sim.calls)

    def test_flow_stops_at_first_failure_with_a_screenshot(self):
        sim = FakeSim([])
        report = flow.run_flow(sim, [{"home": True}, {"assert": "Welcome"}, {"tap": "Never"}])
        self.assertFalse(report["ok"])
        self.assertEqual(report["failed_step"], 2)
        self.assertEqual(len(report["steps"]), 2)
        self.assertEqual(report["_failure_png"], PNG)
        self.assertNotIn("tap", [c[0] for c in sim.calls])


class NetworkPerfLive(unittest.TestCase):
    def test_filter_and_format_requests(self):
        self.assertEqual(len(filter_requests(NET_ROWS, app="myapp")), 2)
        self.assertEqual(len(filter_requests(NET_ROWS, host="apple")), 1)
        text = format_requests(NET_ROWS)
        self.assertIn("3 connection(s) to 3 host(s)", text)
        self.assertIn("GET http://cdn.example.com/a.png -> 404", text)
        self.assertIn("ERROR timeout", text)
        self.assertIn("(still open)", text)
        self.assertIn("no connections logged", format_requests([]))

    def test_perf_summary(self):
        rows = parse_perf("100.0 102400 0:01.00\n101.0 103424 0:01.50\n102.0 104448 0:02.50\nbad line\n")
        self.assertEqual(len(rows), 3)
        r = summarize_perf(rows)
        self.assertEqual(r["cpu_series"], [50.0, 100.0])
        self.assertEqual(r["cpu_percent"], {"avg": 75.0, "max": 100.0})
        self.assertEqual(r["memory_mb"], {"start": 100.0, "end": 102.0, "max": 102.0})
        self.assertEqual(parse_perf("1.0 10 1:02:03.50")[0][2], 3723.5)

    def test_launch_summary(self):
        r = summarize_launches([{"first_frame": 0.4, "ready": 1.2}, {"first_frame": 0.6, "ready": None},
                                {"first_frame": 0.5, "ready": 1.6}])
        self.assertEqual(r, {"first_frame_median": 0.5, "ready_median": 1.4, "never_settled": 1})

    def test_action_log_never_keeps_typed_text(self):
        self.assertEqual(describe_action(("type", "secret"), {"ok": True}), {"kind": "type", "chars": 6})
        self.assertEqual(describe_action(("tap-label", "OK", "0"), {"ok": True, "tapped": {"x": 5, "y": 6}}),
                         {"kind": "tap", "label": "OK", "x": 5, "y": 6})
        self.assertEqual(describe_action(("swipe", "1", "2", "3", "4", "300"), {})["x2"], 3.0)

    def test_live_page_and_actions(self):
        from wsm_sim.live import LiveServer
        with tempfile.TemporaryDirectory() as tmp:
            old = os.environ.get("WSM_SIM_HOME")
            os.environ["WSM_SIM_HOME"] = tmp
            try:
                log_action("tap", label="OK", x=10, y=20)
                srv = LiveServer(FakeSim(), port=0).start()
                try:
                    page = urllib.request.urlopen(srv.url, timeout=5).read().decode()
                    self.assertIn("wsm-sim live", page)
                    data = json.loads(urllib.request.urlopen(srv.url + "actions", timeout=5).read())
                    self.assertEqual(data["actions"][-1]["label"], "OK")
                    self.assertEqual(data["info"]["pw"], 1206)
                finally:
                    srv.stop()
            finally:
                if old is None:
                    os.environ.pop("WSM_SIM_HOME", None)
                else:
                    os.environ["WSM_SIM_HOME"] = old


class GuestSniffer(unittest.TestCase):
    """The guest's packet parser: server names from TLS, names from DNS, plain HTTP lines."""

    @classmethod
    def setUpClass(cls):
        import importlib.util
        from pathlib import Path
        import wsm_sim
        path = Path(wsm_sim.__file__).with_name("guest") / "netsniff.py"
        spec = importlib.util.spec_from_file_location("netsniff", path)
        cls.ns = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.ns)

    def test_sni(self):
        import struct
        name = b"api.example.com"
        ext = struct.pack("!HHHBH", 0, len(name) + 5, len(name) + 3, 0, len(name)) + name
        body = b"\x03\x03" + b"\x00" * 32 + b"\x00" + struct.pack("!H", 2) + b"\x13\x01" + b"\x01\x00" \
            + struct.pack("!H", len(ext)) + ext
        hello = b"\x01" + len(body).to_bytes(3, "big") + body
        record = b"\x16\x03\x01" + struct.pack("!H", len(hello)) + hello
        self.assertEqual(self.ns.sni(record), "api.example.com")
        self.assertIsNone(self.ns.sni(b"GET / HTTP/1.1\r\n"))

    def test_dns_answer(self):
        import struct
        q = b"\x03www\x07example\x03com\x00" + struct.pack("!HH", 1, 1)
        a = b"\xc0\x0c" + struct.pack("!HHIH", 1, 1, 60, 4) + bytes([93, 184, 216, 34])
        msg = struct.pack("!HHHHHH", 1, 0x8180, 1, 1, 0, 0) + q + a
        self.ns.dns_names(msg)
        self.assertEqual(self.ns.names["93.184.216.34"], "www.example.com")

    def test_plain_http_connection(self):
        import struct
        ns = self.ns
        ns.local_ips.clear()
        ns.local_ips.add("10.0.2.15")
        ns.conns.clear()
        out = []
        ns.write = lambda e: out.append(e)

        def pkt(src, dst, sport, dport, flags, payload=b""):
            tcp = struct.pack("!HHIIBBHHH", sport, dport, 0, 0, 5 << 4, flags, 65535, 0, 0) + payload
            ip = struct.pack("!BBHHHBBH4s4s", 0x45, 0, 20 + len(tcp), 0, 0, 64, 6, 0, bytes(src), bytes(dst)) + tcp
            return b"\x00" * 12 + b"\x08\x00" + ip

        me, them = [10, 0, 2, 15], [93, 184, 216, 34]
        ns.packet(1.0, pkt(me, them, 50000, 80, 0x02))
        ns.packet(1.1, pkt(me, them, 50000, 80, 0x18, b"GET /a.png?token=x HTTP/1.1\r\nHost: cdn.example.com\r\n\r\n"))
        ns.packet(1.3, pkt(them, me, 80, 50000, 0x18, b"HTTP/1.1 404 Not Found\r\n\r\n"))
        ns.packet(1.4, pkt(me, them, 50000, 80, 0x11))
        ns.packet(1.5, pkt(them, me, 80, 50000, 0x11))
        self.assertEqual(len(out), 1)
        e = out[0]
        self.assertEqual((e["host"], e["method"], e["path"], e["status"]), ("cdn.example.com", "GET", "/a.png", 404))
        self.assertGreater(e["up"], 0)
        self.assertGreater(e["down"], 0)


class Mcp(unittest.TestCase):
    def setUp(self):
        self.sim = FakeSim([el("Button", "OK")])
        self.server = Server(sim=self.sim)

    def rpc(self, method, params=None, mid=1):
        return self.server.handle({"jsonrpc": "2.0", "id": mid, "method": method, "params": params or {}})

    def test_handshake_and_tool_list(self):
        r = self.rpc("initialize", {"protocolVersion": "2025-06-18"})["result"]
        self.assertEqual(r["serverInfo"]["name"], "wsm-sim")
        self.assertIsNone(self.server.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}))
        tools = self.rpc("tools/list")["result"]["tools"]
        names = [t["name"] for t in tools]
        self.assertEqual(len(names), len(set(names)))
        for t in tools:
            self.assertEqual(t["inputSchema"]["type"], "object")
            json.dumps(t)
        self.assertEqual(self.rpc("nope")["error"]["code"], -32601)

    def test_every_tool_routes(self):
        args = {"sim_boot": {}, "sim_install": {"source": "x"}, "sim_launch": {"bundle": "b"}, "sim_terminate": {"bundle": "b"},
                "sim_uninstall": {"bundle": "b"}, "sim_open_url": {"url": "u"}, "sim_logs": {"bundle": "b"},
                "sim_ui": {}, "sim_tap": {"label": "OK"}, "sim_swipe": {"x1": 1, "y1": 2, "x2": 3, "y2": 4},
                "sim_scroll": {}, "sim_type": {"text": "t"}, "sim_key": {"combo": "return"},
                "sim_hardware": {"action": "rotate_left"}, "sim_wait_for": {"label": "OK"},
                "sim_settings": {"appearance": "dark"}, "sim_privacy": {"action": "grant", "service": "photos", "bundle": "b"},
                "sim_push": {"bundle": "b", "payload": {"aps": {"alert": "hi"}}}, "sim_biometric": {"action": "match"},
                "sim_clipboard": {"text": "x"}, "sim_add_media": {"path": "p"}, "sim_record": {"action": "start"},
                "sim_app_data": {"bundle": "b", "what": "container"}, "sim_erase": {"confirm": True},
                "sim_run_flow": {"steps": [{"assert": "OK"}]}, "sim_screenshot": {"full": True},
                "sim_settle": {}, "sim_watch": {}, "sim_burst": {},
                "sim_network": {"action": "show", "host": "example"}, "sim_perf": {"bundle": "b"},
                "sim_launch_time": {"bundle": "b"}, "sim_live": {"action": "stop"}}
        for t in TOOLS:
            r = self.rpc("tools/call", {"name": t["name"], "arguments": args.get(t["name"], {})})["result"]
            self.assertFalse(r["isError"], (t["name"], r))

    def test_errors_are_results_not_crashes(self):
        r = self.rpc("tools/call", {"name": "sim_wait_for", "arguments": {"label": "Missing", "timeout": 0}})["result"]
        self.assertTrue(r["isError"])
        r = self.rpc("tools/call", {"name": "sim_tap", "arguments": {}})["result"]  # FakeSim accepts; no crash either way
        r = self.rpc("tools/call", {"name": "sim_push", "arguments": {}})["result"]
        self.assertTrue(r["isError"])
        self.assertIn("missing argument", r["content"][0]["text"])

    def test_observe_appends_the_next_screen(self):
        r = self.rpc("tools/call", {"name": "sim_tap", "arguments": {"label": "OK", "observe": True}})["result"]
        self.assertEqual(len(r["content"]), 2)
        self.assertIn('Button "OK"', r["content"][1]["text"])

    def test_shrunk_screenshot_names_its_factor(self):
        r = self.rpc("tools/call", {"name": "sim_screenshot", "arguments": {"max_width": 603}})["result"]
        self.assertEqual(r["content"][0]["type"], "image")
        self.assertIn("by 2.0", r["content"][1]["text"])

    def test_failed_flow_returns_its_screenshot(self):
        r = self.rpc("tools/call", {"name": "sim_run_flow", "arguments": {"steps": [{"assert": "Nope"}]}})["result"]
        self.assertEqual(json.loads(r["content"][0]["text"])["failed_step"], 1)
        self.assertEqual(r["content"][1]["type"], "image")


class Cli(unittest.TestCase):
    def test_every_command_parses(self):
        p = build_parser()
        for argv in (["doctor"], ["ui", "--all", "--role", "Button"], ["tap", "OK", "--long"], ["tap", "--x", "1", "--y", "2", "--double"],
                     ["scroll", "--to", "Terms"], ["settings", "--appearance", "dark", "--location", "1,2"],
                     ["privacy", "grant", "photos", "com.example"], ["push", "com.example", "hello"], ["record", "stop", "-o", "a.mp4"],
                     ["app-data", "pull", "com.example", "Library/x.plist"], ["flow", "f.json"], ["erase", "--yes"],
                     ["launch", "com.example", "--env", "A=1", "--capture"], ["launch", "com.example", "--keep"],
                     ["settings", "--autocorrect", "off"], ["settle", "--max-width", "400"], ["watch", "4", "--tap", "Save"],
                     ["burst", "1.5", "--frames", "9", "--columns", "3", "-o", "b.jpg"], ["key", "cmd+a"], ["assert", "OK", "--not"], ["mcp"]):
            p.parse_args(argv)


if __name__ == "__main__":
    unittest.main()
