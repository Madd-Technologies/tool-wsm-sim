// simagent.js: drives the iOS Simulator app from inside macOS.
//
// It runs with `osascript -l JavaScript simagent.js <command> [args...]`
// and always prints one line of JSON.
//
// Coordinates are screenshot pixels of the booted device: the same frame as
// `xcrun simctl io <udid> screenshot`, so an agent can read a position off a
// screenshot and tap it.
//
// Commands:
//   ui                          list the device screen's elements
//   tap-label <text> [index]    press the element whose label contains <text>
//   tap <x> <y>                 click at a screenshot pixel
//   swipe <x1> <y1> <x2> <y2> [ms]
//   type <text>                 type text into the focused field
//   key <name>                  return | escape | delete | tab | space | up | down | left | right
//   home                        press the device's Home button
//
// The process that runs it (for SSH, /usr/libexec/sshd-keygen-wrapper) needs
// Accessibility access in System Settings > Privacy & Security.

ObjC.import("ApplicationServices");
ObjC.import("AppKit");
ObjC.import("CoreGraphics");

const KEYS = { return: 36, escape: 53, delete: 51, tab: 48, space: 49, left: 123, right: 124, down: 125, up: 126 };

function run(argv) {
  try {
    return JSON.stringify(main(argv));
  } catch (e) {
    return JSON.stringify({ ok: false, error: String(e && e.message ? e.message : e) });
  }
}

function main(argv) {
  const cmd = argv[0];
  if (!cmd) throw new Error("no command");
  if (!$.AXIsProcessTrusted()) {
    throw new Error(
      "this process lacks Accessibility access: add /usr/libexec/sshd-keygen-wrapper " +
        "in System Settings > Privacy & Security > Accessibility and turn it on",
    );
  }
  const sim = simulator();
  const screen = deviceScreen(sim);
  if (cmd === "ui") return { ok: true, screen: screen.info, elements: listElements(screen) };
  if (cmd === "tap") {
    const p = toScreen(screen, +argv[1], +argv[2]);
    click(sim, p.x, p.y);
    return { ok: true, tapped: { x: +argv[1], y: +argv[2] } };
  }
  if (cmd === "tap-label") {
    const needle = String(argv[1] || "").toLowerCase();
    const index = argv[2] ? +argv[2] : 0;
    const all = listElements(screen, true);
    const exact = all.filter((e) => e.label.toLowerCase() === needle);
    const hits = exact.length ? exact : all.filter((e) => e.label.toLowerCase().includes(needle));
    const hit = hits[index];
    if (!hit) return { ok: false, error: `no element matches "${argv[1]}"`, candidates: all.map((e) => e.label).slice(0, 60) };
    let how = "click";
    if (hit.actions.includes("AXPress") && $.AXUIElementPerformAction(hit.ref, $("AXPress")) === 0) how = "press";
    else {
      const p = toScreen(screen, hit.x, hit.y);
      click(sim, p.x, p.y);
    }
    delete hit.ref;
    return { ok: true, tapped: hit, how, matches: hits.length };
  }
  if (cmd === "swipe") {
    const a = toScreen(screen, +argv[1], +argv[2]);
    const b = toScreen(screen, +argv[3], +argv[4]);
    drag(sim, a, b, argv[5] ? +argv[5] : 300);
    return { ok: true };
  }
  if (cmd === "type") {
    activate(sim);
    Application("System Events").keystroke(String(argv[1] || ""));
    return { ok: true };
  }
  if (cmd === "key") {
    const code = KEYS[argv[1]];
    if (code == null) throw new Error("unknown key " + argv[1]);
    activate(sim);
    Application("System Events").keyCode(code);
    return { ok: true };
  }
  if (cmd === "home") {
    activate(sim);
    Application("System Events").keystroke("h", { using: ["command down", "shift down"] });
    return { ok: true };
  }
  throw new Error("unknown command " + cmd);
}

// ---------- accessibility helpers ----------

function attr(el, name) {
  const ref = Ref();
  if ($.AXUIElementCopyAttributeValue(el, $(name), ref) !== 0) return null;
  return ref[0];
}

function str(v) {
  if (v == null) return "";
  try {
    const o = ObjC.castRefToObject(v);
    if (o.isKindOfClass($.NSString)) return o.js;
    if (o.isKindOfClass($.NSNumber)) return String(o.js);
    return "";
  } catch (e) {
    return "";
  }
}

function point(el, name) {
  const v = attr(el, name);
  if (!v) return null;
  // An AXValue's description reads "{value = x:12.0 y:34.0 type = kAXValueCGPointType}"
  // (or "w:… h:…" for a size). JXA can't pass a struct pointer to AXValueGetValue, so parse it.
  let text = "";
  try {
    text = ObjC.castRefToObject(v).description.js;
  } catch (e) {
    return null;
  }
  const n = (k) => {
    const m = text.match(new RegExp(k + ":(-?[0-9.]+)"));
    return m ? parseFloat(m[1]) : NaN;
  };
  const r = name === "AXSize" ? { w: n("w"), h: n("h") } : { x: n("x"), y: n("y") };
  return Object.values(r).every(isFinite) ? r : null;
}

function children(el) {
  const k = attr(el, "AXChildren");
  if (!k) return [];
  const arr = ObjC.castRefToObject(k);
  const out = [];
  for (let i = 0; i < arr.count; i++) out.push(arr.objectAtIndex(i));
  return out;
}

function actions(el) {
  const ref = Ref();
  if ($.AXUIElementCopyActionNames(el, ref) !== 0 || !ref[0]) return [];
  const arr = ObjC.castRefToObject(ref[0]);
  const out = [];
  for (let i = 0; i < arr.count; i++) out.push(arr.objectAtIndex(i).js);
  return out;
}

function simulator() {
  const apps = $.NSRunningApplication.runningApplicationsWithBundleIdentifier("com.apple.iphonesimulator");
  if (apps.count === 0) throw new Error("the Simulator app is not running (wsm-sim boot opens it)");
  const running = apps.objectAtIndex(0);
  const ax = $.AXUIElementCreateApplication(running.processIdentifier);
  return { running, ax };
}

// The device screen is the large group inside the Simulator's device window.
function deviceScreen(sim) {
  for (const win of children(sim.ax)) {
    if (str(attr(win, "AXRole")) !== "AXWindow") continue;
    for (const g of children(win)) {
      if (str(attr(g, "AXRole")) !== "AXGroup") continue;
      const size = point(g, "AXSize");
      const pos = point(g, "AXPosition");
      if (size && pos && size.w > 200 && size.h > 300) {
        const title = str(attr(win, "AXTitle"));
        const scale = screenshotScale(title);
        return { el: g, pos, size, scale, info: { window: title, points: size, scale } };
      }
    }
  }
  throw new Error("no device window: boot a device and open it in the Simulator app");
}

// Screenshot pixels per window point. The host passes it in after taking a
// screenshot (WSM_SIM_SCALE); 3 fits every current iPhone at 100% window zoom.
function screenshotScale() {
  const env = $.NSProcessInfo.processInfo.environment.objectForKey("WSM_SIM_SCALE");
  const v = env ? parseFloat(env.js) : NaN;
  return isFinite(v) && v > 0 ? v : 3;
}

function toScreen(screen, px, py) {
  return { x: screen.pos.x + px / screen.scale, y: screen.pos.y + py / screen.scale };
}

function listElements(screen, keepRefs) {
  const out = [];
  function walk(el, depth) {
    if (depth > 60 || out.length > 1500) return;
    const role = str(attr(el, "AXRole"));
    const label = [str(attr(el, "AXTitle")), str(attr(el, "AXDescription")), str(attr(el, "AXValue"))]
      .filter(Boolean)
      .filter((s, i, a) => a.indexOf(s) === i)
      .join(" | ");
    const pos = point(el, "AXPosition");
    const size = point(el, "AXSize");
    if (label && pos && size && depth > 0) {
      const s = screen.scale;
      const e = {
        role: role.replace(/^AX/, ""),
        label,
        x: Math.round((pos.x - screen.pos.x + size.w / 2) * s),
        y: Math.round((pos.y - screen.pos.y + size.h / 2) * s),
        w: Math.round(size.w * s),
        h: Math.round(size.h * s),
        actions: actions(el).filter((a) => a === "AXPress" || a === "AXIncrement" || a === "AXDecrement"),
      };
      if (keepRefs) e.ref = el;
      out.push(e);
    }
    for (const k of children(el)) walk(k, depth + 1);
  }
  walk(screen.el, 0);
  return out;
}

// ---------- input ----------

function activate(sim) {
  sim.running.activateWithOptions($.NSApplicationActivateIgnoringOtherApps);
  delay(0.15);
}

function post(type, x, y) {
  const e = $.CGEventCreateMouseEvent(null, type, $.CGPointMake(x, y), $.kCGMouseButtonLeft);
  $.CGEventPost($.kCGHIDEventTap, e);
}

function click(sim, x, y) {
  activate(sim);
  post($.kCGEventMouseMoved, x, y);
  post($.kCGEventLeftMouseDown, x, y);
  delay(0.05);
  post($.kCGEventLeftMouseUp, x, y);
}

function drag(sim, a, b, ms) {
  activate(sim);
  const steps = Math.max(8, Math.round(ms / 16));
  post($.kCGEventLeftMouseDown, a.x, a.y);
  for (let i = 1; i <= steps; i++) {
    post($.kCGEventLeftMouseDragged, a.x + ((b.x - a.x) * i) / steps, a.y + ((b.y - a.y) * i) / steps);
    delay(ms / 1000 / steps);
  }
  post($.kCGEventLeftMouseUp, b.x, b.y);
}
