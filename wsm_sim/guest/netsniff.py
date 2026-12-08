"""Passive network log for the macOS guest (Python 3.9, standard library only).

Runs tcpdump on the guest's network interface and turns packets into one JSON line per connection:
when it started, how long it lasted, bytes each way, the host name (from the TLS server name or the
DNS answer that gave its address) and the process that owned it (from lsof, polled once a second).
Plain HTTP adds the method, the path without its query string and the status code. Nothing else of
the content is kept, and no setting changes: traffic is only observed, never routed.

Traffic to and from the host PC (10.0.2.2: SSH, WSM's file share) is left out.

On SIGTERM, SIGINT or when its time limit runs out it writes the connections still open and exits.

Usage: python3 netsniff.py <interface> <log> <max_seconds>
"""

import json
import os
import signal
import struct
import subprocess
import sys
import threading
import time

IFACE, LOG, MAX_SECONDS = "en0", "/dev/null", 0.0  # set by main()
START = time.time()
LOCK = threading.Lock()
conns = {}      # (proto, local port, remote ip, remote port) -> entry
names = {}      # ip -> host name, from DNS answers
owners = {}     # (proto, local port) -> process name
local_ips = set()
tcpdump = None


def poll_owners():
    while True:
        try:
            out = subprocess.run(["/usr/sbin/lsof", "-nP", "-i", "-Fpcn"], capture_output=True, text=True, timeout=10).stdout
            cmd, found = "", {}
            for line in out.splitlines():
                if line.startswith("c"):
                    cmd = line[1:]
                elif line.startswith("n") and "->" in line:
                    local = line[1:].split("->")[0]
                    port = local.rsplit(":", 1)[-1]
                    if port.isdigit():
                        found[int(port)] = cmd
            with LOCK:
                for port, cmd in found.items():
                    owners[port] = cmd
                for e in conns.values():
                    if not e.get("app") and e["lport"] in found:
                        e["app"] = found[e["lport"]]
        except Exception:
            pass
        time.sleep(1)


def dns_names(payload):
    """Map the A and AAAA answers in a DNS response to the name asked for."""
    try:
        if len(payload) < 12 or not payload[2] & 0x80:
            return
        qd, an = struct.unpack("!HH", payload[4:8])

        def name(off, depth=0):
            labels = []
            while depth < 20:
                n = payload[off]
                if n == 0:
                    return ".".join(labels), off + 1
                if n & 0xC0 == 0xC0:
                    ptr = struct.unpack("!H", payload[off:off + 2])[0] & 0x3FFF
                    rest, _ = name(ptr, depth + 1)
                    return ".".join(labels + [rest]) if rest else ".".join(labels), off + 2
                labels.append(payload[off + 1:off + 1 + n].decode("ascii", "replace"))
                off += 1 + n
            return ".".join(labels), off

        off = 12
        asked = ""
        for _ in range(qd):
            asked, off = name(off)
            off += 4
        for _ in range(an):
            _, off = name(off)
            rtype, _, _, rlen = struct.unpack("!HHIH", payload[off:off + 10])
            off += 10
            data = payload[off:off + rlen]
            off += rlen
            if rtype == 1 and rlen == 4:
                names[".".join(str(b) for b in data)] = asked
            elif rtype == 28 and rlen == 16:
                names[":".join("%x" % struct.unpack("!H", data[i:i + 2])[0] for i in range(0, 16, 2))] = asked
    except Exception:
        pass


def sni(payload):
    """The server name in a TLS ClientHello, if this payload starts one."""
    try:
        if len(payload) < 43 or payload[0] != 0x16 or payload[5] != 0x01:
            return None
        off = 43
        off += 1 + payload[off]                                   # session id
        off += 2 + struct.unpack("!H", payload[off:off + 2])[0]   # cipher suites
        off += 1 + payload[off]                                   # compression
        end = off + 2 + struct.unpack("!H", payload[off:off + 2])[0]
        off += 2
        while off + 4 <= min(end, len(payload)):
            etype, elen = struct.unpack("!HH", payload[off:off + 4])
            if etype == 0:
                n = struct.unpack("!H", payload[off + 7:off + 9])[0]
                return payload[off + 9:off + 9 + n].decode("ascii", "replace")
            off += 4 + elen
    except Exception:
        pass
    return None


def ip_str(b):
    if len(b) == 4:
        return ".".join(str(x) for x in b)
    return ":".join("%x" % struct.unpack("!H", b[i:i + 2])[0] for i in range(0, 16, 2))


def write(e):
    out = {k: v for k, v in e.items() if k not in ("lport", "rip", "first", "last", "fin")}
    out["ms"] = int((e["last"] - e["first"]) * 1000)
    if not out.get("host"):
        out["host"] = names.get(e["rip"], e["rip"])
    with open(LOG, "a") as f:
        f.write(json.dumps(out) + "\n")


def packet(ts, data):
    if len(data) < 14:
        return
    etype = struct.unpack("!H", data[12:14])[0]
    p = data[14:]
    if etype == 0x0800 and len(p) >= 20:
        ihl = (p[0] & 0x0F) * 4
        total = struct.unpack("!H", p[2:4])[0]
        proto, src, dst = p[9], p[12:16], p[16:20]
        body, size = p[ihl:], total - ihl
    elif etype == 0x86DD and len(p) >= 40:
        proto, src, dst = p[6], p[8:24], p[24:40]
        body, size = p[40:], struct.unpack("!H", p[4:6])[0]
    else:
        return
    s_ip, d_ip = ip_str(src), ip_str(dst)
    outgoing = s_ip in local_ips or (not local_ips and s_ip.startswith("10.0.2."))
    if proto == 17 and len(body) >= 8:
        sport, dport = struct.unpack("!HH", body[:4])
        if sport == 53:
            dns_names(body[8:])
            return
        if 443 not in (sport, dport):
            return
        key_proto, hdr, payload = "udp", 8, body[8:]
    elif proto == 6 and len(body) >= 20:
        sport, dport = struct.unpack("!HH", body[:4])
        hdr = (body[12] >> 4) * 4
        flags = body[13]
        key_proto, payload = "tcp", body[hdr:]
    else:
        return
    lport, rip, rport = (sport, d_ip, dport) if outgoing else (dport, s_ip, sport)
    key = (key_proto, lport, rip, rport)
    plen = max(size - hdr, 0)
    with LOCK:
        e = conns.get(key)
        if e is None:
            if key_proto == "tcp" and not (flags & 0x02) and plen == 0:
                return  # the tail of a connection that began before we started
            e = {"t": round(ts - START, 3), "proto": "quic" if key_proto == "udp" else ("https" if rport == 443 else
                 "http" if rport == 80 else "tcp"), "host": "", "port": rport, "up": 0, "down": 0,
                 "app": owners.get(lport, ""), "lport": lport, "rip": rip, "first": ts, "last": ts}
            conns[key] = e
        e["last"] = ts
        e["up" if outgoing else "down"] += plen
        if payload:
            if outgoing and not e["host"] and rport == 443:
                name = sni(payload)
                if name:
                    e["host"] = name
            if rport == 80 and outgoing and "method" not in e:
                line = payload.split(b"\r\n", 1)[0].decode("latin-1", "replace").split(" ")
                if len(line) >= 3 and line[2].startswith("HTTP/"):
                    e["method"], e["path"] = line[0], line[1].split("?", 1)[0][:200]
                    host = [h for h in payload.split(b"\r\n") if h.lower().startswith(b"host:")]
                    if host:
                        e["host"] = host[0][5:].strip().decode("latin-1", "replace")
            if rport == 80 and not outgoing and "status" not in e and payload.startswith(b"HTTP/"):
                parts = payload.split(b" ", 2)
                if len(parts) > 1 and parts[1].isdigit():
                    e["status"] = int(parts[1])
        if key_proto == "tcp" and flags & 0x05:  # FIN or RST
            e["fin"] = e.get("fin", 0) + 1
            if flags & 0x04 or e["fin"] >= 2:
                if flags & 0x04 and e["up"] + e["down"] == 0:
                    e["error"] = "refused"
                write(conns.pop(key))


def finish(*_):
    with LOCK:
        for e in list(conns.values()):
            e["open"] = True
            write(e)
        conns.clear()
    if tcpdump:
        try:
            tcpdump.terminate()
        except OSError:
            pass
    os._exit(0)


def main():
    global tcpdump, IFACE, LOG, MAX_SECONDS, START
    IFACE, LOG, MAX_SECONDS = sys.argv[1], sys.argv[2], float(sys.argv[3])
    START = time.time()
    for line in subprocess.run(["/sbin/ifconfig", IFACE], capture_output=True, text=True).stdout.splitlines():
        parts = line.split()
        if parts and parts[0] in ("inet", "inet6"):
            local_ips.add(parts[1].split("%")[0])
    signal.signal(signal.SIGTERM, finish)
    signal.signal(signal.SIGINT, finish)
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    open(LOG, "w").close()
    threading.Thread(target=poll_owners, daemon=True).start()
    threading.Timer(MAX_SECONDS, finish).start()
    tcpdump = subprocess.Popen(["sudo", "-n", "/usr/sbin/tcpdump", "-i", IFACE, "-n", "-U", "-s", "600", "-w", "-",
                                "not host 10.0.2.2 and (tcp or udp port 53 or udp port 443)"],
                               stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    f = tcpdump.stdout
    head = f.read(24)
    if len(head) < 24:
        sys.stderr.write("tcpdump did not start (needs passwordless sudo)\n")
        sys.exit(1)
    endian = "<" if head[:4] in (b"\xd4\xc3\xb2\xa1", b"\x4d\x3c\xb2\xa1") else ">"
    nano = head[:4] in (b"\x4d\x3c\xb2\xa1", b"\xa1\xb2\x3c\x4d")
    while True:
        rec = f.read(16)
        if len(rec) < 16:
            break
        sec, frac, incl, _ = struct.unpack(endian + "IIII", rec)
        data = f.read(incl)
        try:
            packet(sec + frac / (1e9 if nano else 1e6), data)
        except Exception:
            pass
    finish()


if __name__ == "__main__":
    main()
