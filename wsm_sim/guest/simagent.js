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
//   screen                      the device screen's frame only (cheap)
//   ui [all]                    list the device screen's elements; "all" adds unlabelled controls
//   tap-label <text> [index] [role] [exact]
//                               press the element whose label matches <text>
//   tap <x> <y>                 click at a screenshot pixel
//   double-tap <x> <y>
//   long-press <x> <y> [ms]
//   swipe <x1> <y1> <x2> <y2> [ms]
//   type <text>                 type text into the focused field
//   key <combo>                 a key name or combo: return, escape, delete, tab, space, arrows,
//                               or e.g. cmd+a, cmd+shift+h
//   home                        press the device's Home button
//   rotate <left|right>         rotate the device
//   shake                       shake gesture
//   watch <seconds> <ms> [label] sample the screen's labels every <ms> for <seconds>; with a label,
//                               tap it after the first sample (to watch what the tap does)
//
// The process that runs it (for SSH, /usr/libexec/sshd-keygen-wrapper) needs
// Accessibility access in System Settings > Privacy & Security.

ObjC.import("ApplicationServices");
ObjC.import("AppKit");
ObjC.import("CoreGraphics");

const KEYS = {
  return: 36, enter: 36, escape: 53, esc: 53, delete: 51, backspace: 51, forwarddelete: 117, tab: 48, space: 49,
  left: 123, right: 124, down: 125, up: 126, home: 115, end: 119, pageup: 116, pagedown: 121,
};
const MODS = { cmd: "command down", command: "command down", shift: "shift down", ctrl: "control down",
  control: "control down", alt: "option down", option: "option down" };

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
  const px = (i) => toScreen(screen, +argv[i], +argv[i + 1]);
  switch (cmd) {
    case "screen":
      return { ok: true, screen: screen.info };
    case "ui":
      return { ok: true, screen: screen.info, elements: listElements(screen, false, argv[1] === "all") };
    case "tap": {
      const p = px(1);
      click(sim, p.x, p.y, 1);
      return { ok: true, tapped: { x: +argv[1], y: +argv[2] } };
    }
    case "double-tap": {
      const p = px(1);
      click(sim, p.x, p.y, 1);
      delay(0.06);
      click(sim, p.x, p.y, 2);
      return { ok: true };
    }
    case "long-press": {
      const p = px(1);
      activate(sim);
      post($.kCGEventMouseMoved, p.x, p.y);
      post($.kCGEventLeftMouseDown, p.x, p.y);
      delay((argv[3] ? +argv[3] : 800) / 1000);
      post($.kCGEventLeftMouseUp, p.x, p.y);
      return { ok: true };
    }
    case "tap-label":
      return tapLabel(sim, screen, argv[1], argv[2] ? +argv[2] : 0, argv[3] || "", argv[4] === "exact");
    case "watch": {
      const seconds = Math.min(Math.max(+argv[1] || 3, 0.5), 30);
      const every = Math.max(+argv[2] || 250, 50) / 1000;
      const px = screen.info.pixels;
      const sample = () =>
        listElements(screen)
          .filter((e) => e.x >= 0 && e.y >= 0 && e.x <= px.w && e.y <= px.h)
          .map((e) => e.role.replace(/^AX/, "") + ": " + e.label);
      const t0 = Date.now();
      const samples = [{ t: 0, labels: sample() }];
      let tapped = null;
      if (argv[3]) {
        const r = tapLabel(sim, screen, argv[3], 0, "", false);
        if (!r.ok) return r;
        tapped = r.tapped.label;
      }
      while ((Date.now() - t0) / 1000 < seconds) {
        delay(every);
        samples.push({ t: (Date.now() - t0) / 1000, labels: sample() });
      }
      return { ok: true, tapped, samples };
    }
    case "swipe": {
      drag(sim, px(1), px(3), argv[5] ? +argv[5] : 300);
      return { ok: true };
    }
    case "type":
      activate(sim);
      Application("System Events").keystroke(String(argv[1] || ""));
      return { ok: true };
    case "key":
      activate(sim);
      pressCombo(String(argv[1] || ""));
      return { ok: true };
    case "home":
      activate(sim);
      pressCombo("cmd+shift+h");
      return { ok: true };
    case "rotate":
      activate(sim);
      pressCombo(argv[1] === "left" ? "cmd+left" : "cmd+right");
      return { ok: true };
    case "shake":
      activate(sim);
      pressCombo("ctrl+cmd+z");
      return { ok: true };
  }
  throw new Error("unknown command " + cmd);
}

function tapLabel(sim, screen, text, index, roleName, exactOnly) {
  const needle = String(text || "").toLowerCase();
  const role = String(roleName || "").toLowerCase();
  const all = listElements(screen, true).filter((e) => !role || e.role.toLowerCase() === role);
  const exact = all.filter((e) => e.label.toLowerCase() === needle);
  const hits = exact.length || exactOnly ? exact : all.filter((e) => e.label.toLowerCase().includes(needle));
  const hit = hits[index || 0];
  if (!hit) return { ok: false, error: `no element matches "${text}"`, candidates: all.map((e) => e.label).slice(0, 60) };
  let how = "click";
  if (hit.actions.includes("AXPress") && $.AXUIElementPerformAction(hit.ref, $("AXPress")) === 0) how = "press";
  else {
    const p = toScreen(screen, hit.x, hit.y);
    click(sim, p.x, p.y, 1);
  }
  delete hit.ref;
  return { ok: true, tapped: hit, how, matches: hits.length };
}

function pressCombo(combo) {
  const parts = combo.toLowerCase().split("+").filter(Boolean);
  const name = parts.pop();
  if (!name) throw new Error("no key given");
  const using = parts.map((m) => {
    if (!MODS[m]) throw new Error("unknown modifier " + m + " (use cmd, shift, ctrl, alt)");
    return MODS[m];
  });
  const se = Application("System Events");
  const opts = using.length ? { using } : {};
  if (KEYS[name] != null) se.keyCode(KEYS[name], opts);
  else if (name.length === 1) se.keystroke(name, opts);
  else throw new Error("unknown key " + name);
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
  // With several device windows open, the host names the one to drive (WSM_SIM_WINDOW, the device's name).
  const envWin = $.NSProcessInfo.processInfo.environment.objectForKey("WSM_SIM_WINDOW");
  const want = envWin ? envWin.js : "";
  const titles = [];
  for (const win of children(sim.ax)) {
    if (str(attr(win, "AXRole")) !== "AXWindow") continue;
    const winTitle = str(attr(win, "AXTitle"));
    titles.push(winTitle);
    if (want && !(winTitle === want || winTitle.startsWith(want + " "))) continue;
    for (const g of children(win)) {
      if (str(attr(g, "AXRole")) !== "AXGroup") continue;
      const size = point(g, "AXSize");
      const pos = point(g, "AXPosition");
      if (size && pos && size.w > 200 && size.h > 300) {
        const title = str(attr(win, "AXTitle"));
        const scale = screenshotScale(title);
        return {
          el: g, pos, size, scale,
          info: { window: title, points: size, scale, pixels: { w: Math.round(size.w * scale), h: Math.round(size.h * scale) } },
        };
      }
    }
  }
  throw new Error(
    want
      ? `no Simulator window for "${want}" (open: ${titles.join(", ") || "none"}); boot it with wsm-sim boot`
      : "no device window: boot a device and open it in the Simulator app",
  );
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

function listElements(screen, keepRefs, includeUnlabelled) {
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
    const acts = actions(el).filter((a) => a === "AXPress" || a === "AXIncrement" || a === "AXDecrement");
    if ((label || (includeUnlabelled && acts.length)) && pos && size && depth > 0) {
      const s = screen.scale;
      const e = {
        role: role.replace(/^AX/, ""),
        label,
        x: Math.round((pos.x - screen.pos.x + size.w / 2) * s),
        y: Math.round((pos.y - screen.pos.y + size.h / 2) * s),
        w: Math.round(size.w * s),
        h: Math.round(size.h * s),
        actions: acts,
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

function post(type, x, y, clickCount) {
  const e = $.CGEventCreateMouseEvent(null, type, $.CGPointMake(x, y), $.kCGMouseButtonLeft);
  if (clickCount) $.CGEventSetIntegerValueField(e, $.kCGMouseEventClickState, clickCount);
  $.CGEventPost($.kCGHIDEventTap, e);
}

function click(sim, x, y, count) {
  activate(sim);
  post($.kCGEventMouseMoved, x, y);
  post($.kCGEventLeftMouseDown, x, y, count);
  delay(0.05);
  post($.kCGEventLeftMouseUp, x, y, count);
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
