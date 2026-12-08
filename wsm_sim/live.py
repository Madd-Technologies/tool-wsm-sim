"""A live view of the simulator for a person to watch in a browser.

`wsm-sim live` (or the sim_live MCP tool) serves a page on 127.0.0.1 that shows the device screen a few
times a second and the actions being made (taps drawn where they land), from any wsm-sim process: the
action log is shared. Frames are only taken while a page is open, so it costs nothing when no one watches.
"""

from __future__ import annotations

import json
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Optional

from .core import Simulator, SimError, _no_window, _ssh_exe, state_dir

PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>wsm-sim live</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>
:root{color-scheme:dark;--bg:#0d0f12;--panel:#15181d;--line:#252a31;--text:#e8eaed;--dim:#8a919b;--accent:#5aa9ff}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text);font:14px/1.45 system-ui,-apple-system,"Segoe UI",sans-serif;
display:flex;gap:28px;justify-content:center;align-items:flex-start;padding:28px;min-height:100vh}
.phone{position:relative;border-radius:46px;padding:12px;background:#000;box-shadow:0 0 0 1px var(--line),0 30px 80px #0008}
.phone img{display:block;border-radius:36px;max-height:calc(100vh - 80px);width:auto;background:#111;min-width:240px;min-height:400px}
canvas{position:absolute;left:12px;top:12px;pointer-events:none}
aside{width:320px;background:var(--panel);border:1px solid var(--line);border-radius:16px;padding:18px;max-height:calc(100vh - 56px);display:flex;flex-direction:column}
h1{font-size:15px;margin:0 0 2px;font-weight:600}.sub{color:var(--dim);font-size:12px;margin-bottom:14px}
.dot{display:inline-block;width:8px;height:8px;border-radius:50%;background:#3ecf6e;margin-right:6px;vertical-align:1px}
.dot.off{background:#d9534f}ol{list-style:none;margin:0;padding:0;overflow:auto;flex:1}
li{padding:7px 0;border-top:1px solid var(--line);display:flex;gap:10px}li time{color:var(--dim);font-variant-numeric:tabular-nums;width:92px;flex:none;white-space:nowrap}
li b{font-weight:600;color:var(--accent)}li.new{animation:flash 1.2s ease-out}@keyframes flash{from{background:#5aa9ff22}to{background:transparent}}
.empty{color:var(--dim);padding:8px 0}
</style></head><body>
<div class="phone"><img id="screen" alt="Simulator screen"><canvas id="marks"></canvas></div>
<aside><h1><span id="dot" class="dot off"></span>wsm-sim live</h1><div class="sub" id="status">connecting…</div>
<ol id="log"><li class="empty">No actions yet.</li></ol></aside>
<script>
const img=document.getElementById('screen'),cv=document.getElementById('marks'),ctx=cv.getContext('2d');
const logEl=document.getElementById('log'),st=document.getElementById('status'),dot=document.getElementById('dot');
let info={pw:0,ph:0},marks=[],last=0,seq=null,seqT=performance.now(),fps=0;
function start(){img.src='/stream.mjpg?'+Date.now();}
img.onload=()=>{dot.classList.remove('off');};
img.onerror=()=>{dot.classList.add('off');st.textContent='reconnecting…';setTimeout(start,1500);};
function showRate(s){const n=performance.now();if(seq!==null&&n-seqT>1500){fps=(s-seq)*1000/(n-seqT);seq=s;seqT=n;}else if(seq===null){seq=s;seqT=n;}
 st.textContent=fps.toFixed(1)+' frames/s · '+(info.device||'');}
function label(a){const k=a.kind;if(k==='tap')return a.label?`tap “${a.label}”`:`tap ${Math.round(a.x)}, ${Math.round(a.y)}`;
 if(k==='type')return `type ${a.chars} character${a.chars===1?'':'s'}`;if(k==='swipe')return 'swipe';
 return k+(a.detail?' '+a.detail:'');}
async function poll(){try{const r=await fetch('/actions?since='+last);const j=await r.json();info=j.info||info;showRate(j.seq||0);
 if(j.actions.length&&logEl.querySelector('.empty'))logEl.innerHTML='';
 for(const a of j.actions){last=Math.max(last,a.at);const li=document.createElement('li');li.className='new';
  li.innerHTML=`<time>${new Date(a.at*1000).toLocaleTimeString([], {hour:'numeric',minute:'2-digit',second:'2-digit'})}</time><span><b></b></span>`;
  li.querySelector('b').textContent=label(a);logEl.prepend(li);
  if(a.x!=null)marks.push({...a,born:performance.now()});}
 }catch(e){}setTimeout(poll,500);}
function draw(){cv.width=img.clientWidth;cv.height=img.clientHeight;ctx.clearRect(0,0,cv.width,cv.height);
 const sx=info.pw?cv.width/info.pw:0,sy=info.ph?cv.height/info.ph:0,now=performance.now();
 marks=marks.filter(m=>now-m.born<1400);
 for(const m of marks){const t=(now-m.born)/1400,e=1-Math.pow(1-t,3);ctx.globalAlpha=1-t;ctx.strokeStyle='#5aa9ff';ctx.fillStyle='#5aa9ff55';ctx.lineWidth=3;
  if(m.kind==='swipe'&&m.x2!=null){ctx.beginPath();ctx.moveTo(m.x*sx,m.y*sy);ctx.lineTo(m.x2*sx,m.y2*sy);ctx.stroke();}
  ctx.beginPath();ctx.arc(m.x*sx,m.y*sy,10+22*e,0,7);ctx.fill();ctx.stroke();}
 ctx.globalAlpha=1;requestAnimationFrame(draw);}
start();poll();draw();
</script></body></html>
"""


class Frames:
    """One SSH session streaming JPEG frames from the guest, running only while someone is watching."""

    def __init__(self, sim: Simulator, fps: float, width: int):
        self.sim, self.fps, self.width = sim, fps, width
        self.frame: Optional[bytes] = None
        self.seq = 0
        self.cond = threading.Condition()
        self.viewers = 0
        self.last_seen = 0.0
        self.proc: Optional[subprocess.Popen] = None
        self.error = ""
        threading.Thread(target=self._run, daemon=True).start()

    def want(self) -> None:
        with self.cond:
            self.last_seen = time.time()

    def _command(self) -> list[str]:
        u = self.sim.device()["udid"]
        d = "/tmp/wsm-sim"
        delay = max(0.0, 1.0 / self.fps - 0.25)
        loop = (f"mkdir -p {d}; while :; do xcrun simctl io {u} screenshot {d}/live.png >/dev/null 2>&1 && "
                f"sips -Z {int(self.width)} -s format jpeg -s formatOptions 70 {d}/live.png --out {d}/live.jpg >/dev/null 2>&1 && "
                f"echo \"FRAME $(stat -f%z {d}/live.jpg)\" && cat {d}/live.jpg || exit 0; sleep {delay:.2f}; done")
        g = self.sim.g
        return [_ssh_exe(), *g._ssh_args(), "-p", str(g.c.port), f"{g.c.user}@{g.c.host}", loop]

    def _run(self) -> None:
        while True:
            if self.viewers <= 0 and time.time() - self.last_seen > 5:
                self._stop()
                time.sleep(0.3)
                continue
            if self.proc is None or self.proc.poll() is not None:
                try:
                    self.proc = subprocess.Popen(self._command(), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                                 stdin=subprocess.DEVNULL, **_no_window())
                    self.error = ""
                except (SimError, OSError) as e:
                    self.error = str(e)
                    time.sleep(2)
                    continue
            line = self.proc.stdout.readline()
            if not line.startswith(b"FRAME "):
                if not line:
                    self._stop()
                    time.sleep(1)
                continue
            size = int(line.split()[1])
            data = self.proc.stdout.read(size)
            with self.cond:
                self.frame, self.seq = data, self.seq + 1
                self.cond.notify_all()

    def _stop(self) -> None:
        if self.proc is not None:
            try:
                self.proc.kill()
            except OSError:
                pass
            self.proc = None

    def close(self) -> None:
        self.viewers = 0
        self.last_seen = 0
        self._stop()


def read_actions(since: float = 0, limit: int = 50) -> list[dict]:
    f = state_dir() / "actions.jsonl"
    try:
        lines = f.read_text(encoding="utf-8").splitlines()[-200:]
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            a = json.loads(line)
        except ValueError:
            continue
        if a.get("at", 0) > since:
            out.append(a)
    return out[-limit:]


class LiveServer:
    def __init__(self, sim: Simulator, port: int = 8765, fps: float = 3, width: int = 420):
        self.sim, self.port = sim, port
        self.frames = Frames(sim, min(max(float(fps), 0.5), 8), min(max(int(width), 200), 1200))
        self._info: dict = {}
        live = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):  # quiet
                pass

            def _send(self, body: bytes, ctype: str) -> None:
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                path, _, query = self.path.partition("?")
                if path == "/":
                    return self._send(PAGE.encode("utf-8"), "text/html; charset=utf-8")
                if path == "/actions":
                    since = 0.0
                    for kv in query.split("&"):
                        if kv.startswith("since="):
                            try:
                                since = float(kv[6:])
                            except ValueError:
                                pass
                    if since == 0:
                        since = time.time() - 120
                    body = json.dumps({"actions": read_actions(since), "info": live.info(), "seq": live.frames.seq}).encode()
                    return self._send(body, "application/json")
                if path == "/frame.jpg":
                    live.frames.want()
                    with live.frames.cond:
                        live.frames.cond.wait_for(lambda: live.frames.frame is not None, timeout=15)
                        frame = live.frames.frame
                    if frame is None:
                        self.send_error(503, "no frame yet")
                        return
                    return self._send(frame, "image/jpeg")
                if path == "/stream.mjpg":
                    self.send_response(200)
                    self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    f = live.frames
                    f.viewers += 1
                    f.want()
                    seen = -1
                    try:
                        while True:
                            with f.cond:
                                f.cond.wait_for(lambda: f.seq != seen, timeout=10)
                                frame, seq = f.frame, f.seq
                            f.want()
                            if frame is None or seq == seen:
                                continue
                            seen = seq
                            self.wfile.write(b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: "
                                             + str(len(frame)).encode() + b"\r\n\r\n" + frame + b"\r\n")
                            self.wfile.flush()
                    except (ConnectionError, OSError):
                        pass
                    finally:
                        f.viewers -= 1
                    return
                self.send_error(404)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", port), Handler)
        self.httpd.daemon_threads = True
        self.port = self.httpd.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}/"

    def info(self) -> dict:
        if not self._info:
            try:
                scr = self.sim.screen()
                self._info = {"pw": scr["pixels"]["w"], "ph": scr["pixels"]["h"], "device": self.sim.device()["name"]}
            except (SimError, KeyError, TypeError):
                return {}
        return self._info

    def serve_forever(self) -> None:
        self.httpd.serve_forever()

    def start(self) -> "LiveServer":
        threading.Thread(target=self.serve_forever, daemon=True).start()
        return self

    def stop(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.frames.close()

