"""Tests that need no VM: formatting, the accessibility audit, flows, the MCP protocol and the CLI parser."""

import json
import unittest

from wsm_sim import flow
from wsm_sim.cli import build_parser
from wsm_sim.core import SimError, Simulator, audit_elements, format_ui, summarize_labels
from wsm_sim.mcp import TOOLS, Server

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR" + (1206).to_bytes(4, "big") + (2622).to_bytes(4, "big")


def el(role, label, x=100, y=100, w=150, h=150, actions=("AXPress",)):
    return {"role": role, "label": label, "x": x, "y": y, "w": w, "h": h, "actions": list(actions)}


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
                "sim_run_flow": {"steps": [{"assert": "OK"}]}, "sim_screenshot": {"full": True}}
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
                     ["settings", "--autocorrect", "off"], ["key", "cmd+a"], ["assert", "OK", "--not"], ["mcp"]):
            p.parse_args(argv)


if __name__ == "__main__":
    unittest.main()
