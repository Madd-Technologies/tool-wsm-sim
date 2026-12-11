"""Flows: a test written as a JSON list of steps, run in order until one fails.

    [
      {"launch": "com.example.app", "env": {"UITEST": "1"}},
      {"wait": "Sign in", "timeout": 20},
      {"tap": "Email"}, {"type": "demo@example.com"}, {"key": "return"},
      {"scroll_to": "Terms"},
      {"assert": "Welcome"},
      {"screenshot": "home"},
      {"compare": "home", "ignore_labels": ["Updated"]}
    ]

Each step has one action key. Its value is the main argument; other keys are
options. A failure stops the flow, takes a screenshot and reports which step
failed and what was on screen.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, Callable, Optional

from .core import SimError, Simulator


def _xy(v: Any) -> Optional[tuple[float, float]]:
    if isinstance(v, (list, tuple)) and len(v) == 2:
        return float(v[0]), float(v[1])
    return None


def _actions(sim: Simulator, shots: list, out: Optional[Path]) -> dict[str, Callable[[Any, dict], Any]]:
    def tap(v, o):
        p = _xy(v)
        if p:
            return sim.tap(x=p[0], y=p[1])
        return sim.tap(str(v), index=int(o.get("index", 0)), role=o.get("role"), exact=bool(o.get("exact")))

    def press(kind):
        def run(v, o):
            p = _xy(v)
            label = None if p else str(v)
            x, y = p if p else (None, None)
            if kind == "double":
                return sim.double_tap(label, x, y, int(o.get("index", 0)))
            return sim.long_press(label, x, y, int(o.get("ms", 800)), int(o.get("index", 0)))
        return run

    def screenshot(v, o):
        png = sim.screenshot()
        name = str(v or f"step-{len(shots) + 1}")
        if out:
            out.mkdir(parents=True, exist_ok=True)
            path = out / (name if name.endswith(".png") else name + ".png")
            path.write_bytes(png)
            shots.append(str(path))
            return str(path)
        shots.append(name)
        return f"{len(png)} bytes"

    def location(v, o):
        if v in (None, "clear"):
            return sim.location()
        lat, lon = _xy(v) or (None, None)
        return sim.location(lat, lon)

    def compare(v, o):
        r = sim.compare(str(v), o.get("ignore") or [], o.get("ignore_labels") or [], o.get("status_bar", True) is not False,
                        int(o.get("tolerance", 32)), float(o.get("threshold", 0)))
        image = r.pop("image")
        if out:
            out.mkdir(parents=True, exist_ok=True)
            path = out / f"compare-{v}.png"
            path.write_bytes(image)
            shots.append(str(path))
        if not r["passed"]:
            from .core import format_compare
            raise SimError(format_compare(r, str(v)))
        return f"matches {v}"

    return {
        "baseline": lambda v, o: sim.baseline_save(str(v))["path"],
        "compare": compare,
        "launch": lambda v, o: sim.launch(str(v), o.get("args") or [], o.get("env"), bool(o.get("capture")),
                                          restart=o.get("restart", True) is not False),
        "terminate": lambda v, o: sim.terminate(str(v)),
        "open_url": lambda v, o: sim.open_url(str(v)),
        "tap": tap,
        "double_tap": press("double"),
        "long_press": press("long"),
        "type": lambda v, o: sim.type(str(v)),
        "key": lambda v, o: sim.key(str(v)),
        "swipe": lambda v, o: sim.swipe(*[float(n) for n in v], int(o.get("ms", 300))),
        "scroll": lambda v, o: sim.scroll(str(v or "down"), float(o.get("amount", 0.5))),
        "scroll_to": lambda v, o: sim.scroll_to(str(v), o.get("direction", "down"), int(o.get("max_swipes", 10))),
        "wait": lambda v, o: sim.wait_for(str(v), float(o.get("timeout", 30))),
        "wait_gone": lambda v, o: sim.wait_gone(str(v), float(o.get("timeout", 30))),
        "assert": lambda v, o: sim.assert_visible(str(v), float(o.get("timeout", 0))),
        "assert_not": lambda v, o: sim.assert_not_visible(str(v), float(o.get("timeout", 0))),
        "screenshot": screenshot,
        "sleep": lambda v, o: time.sleep(min(float(v), 60)),
        "home": lambda v, o: sim.home(),
        "rotate": lambda v, o: sim.rotate(str(v or "right")),
        "shake": lambda v, o: sim.shake(),
        "appearance": lambda v, o: sim.appearance(str(v)),
        "content_size": lambda v, o: sim.content_size(str(v)),
        "location": location,
        "privacy": lambda v, o: sim.privacy(str(v), o["service"], o.get("bundle")),
        "push": lambda v, o: sim.push(str(v), o["payload"]),
        "biometric": lambda v, o: sim.biometric(str(v)),
        "clipboard": lambda v, o: sim.clipboard(None if v is None else str(v)),
        "status_bar": lambda v, o: sim.status_bar(clear=(v == "clear")),
        "autocorrect": lambda v, o: sim.autocorrect(v in (True, "on")),
        "settle": lambda v, o: f"{'settled' if sim.settle(float(v or 5))['stable'] else 'still moving'}",
    }


ACTIONS = sorted([
    "launch", "terminate", "open_url", "tap", "double_tap", "long_press", "type", "key", "swipe", "scroll",
    "scroll_to", "wait", "wait_gone", "assert", "assert_not", "screenshot", "sleep", "home", "rotate", "shake",
    "appearance", "content_size", "location", "privacy", "push", "biometric", "clipboard", "status_bar",
    "autocorrect", "settle", "baseline", "compare",
])


def parse_steps(steps: Any) -> list[tuple[str, Any, dict]]:
    """Check a flow before running any of it, so a typo never fails halfway through."""
    if isinstance(steps, dict) and "steps" in steps:
        steps = steps["steps"]
    if not isinstance(steps, list) or not steps:
        raise SimError("a flow is a non-empty JSON list of steps")
    parsed = []
    for i, step in enumerate(steps, 1):
        if isinstance(step, str):
            step = {step: None}
        if not isinstance(step, dict):
            raise SimError(f"step {i} must be an object like {{\"tap\": \"Sign in\"}}")
        keys = [k for k in step if k in ACTIONS]
        if len(keys) != 1:
            raise SimError(f"step {i} needs exactly one action ({', '.join(ACTIONS)}); got {sorted(step)}")
        action = keys[0]
        parsed.append((action, step[action], {k: v for k, v in step.items() if k != action}))
    return parsed


def run_flow(sim: Simulator, steps: Any, out_dir: Optional[str] = None) -> dict:
    parsed = parse_steps(steps)
    out = Path(out_dir) if out_dir else None
    shots: list = []
    actions = _actions(sim, shots, out)
    report: dict = {"ok": True, "steps": [], "screenshots": shots}
    started = time.time()
    for i, (action, value, opts) in enumerate(parsed, 1):
        t = time.time()
        entry: dict = {"step": i, "action": action, "value": value}
        try:
            result = actions[action](value, opts)
            entry["ok"] = True
            if isinstance(result, (str, int, float)) and result != "":
                entry["result"] = result
        except (SimError, KeyError, TypeError, ValueError) as e:
            entry["ok"] = False
            entry["error"] = str(e) if not isinstance(e, KeyError) else f"missing option {e}"
            report["ok"] = False
            report["failed_step"] = i
            try:
                png = sim.screenshot()
                if out:
                    out.mkdir(parents=True, exist_ok=True)
                    path = out / f"failure-step-{i}.png"
                    path.write_bytes(png)
                    report["failure_screenshot"] = str(path)
                report["_failure_png"] = png
            except SimError:
                pass
        entry["ms"] = round((time.time() - t) * 1000)
        report["steps"].append(entry)
        if not entry["ok"]:
            break
    report["seconds"] = round(time.time() - started, 1)
    return report


def load_flow(path: str) -> Any:
    try:
        return json.loads(Path(path).read_text(encoding="utf-8-sig"))
    except ValueError as e:
        raise SimError(f"{path} isn't valid JSON: {e}")
