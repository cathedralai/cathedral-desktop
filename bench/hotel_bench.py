#!/usr/bin/env python3
"""M-S bench on one sealed hotel (AB#894). Runs on the hotel's HOST, as root, started by the operator.

--via hotel (default): rooms are made through that hotel's own API (http://<SEALED_GUEST_IP>:18090, the
receipts front) with the hotel key named by sealed.env (SEALED_API_KEY_FILE). No broker is called.
--via broker: rooms are made through the broker on this host (--broker-url, loopback) with the bench guest's
key (--guest-key-file), so the port socket runs the broker's path too. The hotel's own API is still read for
its attestation and /room/health. Keys are read from their files and never printed. It calls no Cathedral
API. It refuses to run unless the guest's attested binding names --expect-hotel and the hotel holds no room
but the bench's. Every room it makes is deleted before it exits, also on Ctrl-C.

Bench step 1 is the port socket (--legs upgrade, first by default; spec 2b r3 section 5.2): GET
/v1/sandboxes/<id>/ports/6080/ws with an RFC 6455 upgrade, timed from the TCP connect to the 101, n of at
least 25 per size. Kill line: p50 over 250 ms or max over 400 ms (or any dial that fails). On a kill the run
writes the verdict row, deletes its rooms, runs no other leg and exits 3.

Output: one TSV row per sample in --out (columns below), and a run record in <out>.run.json.

  run_id utc hotel image size leg sample ok value unit detail

Legs (value, unit):
  pull           prefetch of the image, s
  upgrade        port socket: TCP connect to the 101 from the hotel (or broker), ms; detail: connect, the first
                 WebSocket frame (the RFB greeting from websockify in the room), via, room, dial number
  upgrade_verdict  per size: p50 of the upgrade samples, ms; detail: n, p95, max, kill (the 5.2 line)
  create         create request to the hotel's answer, ms
  first_frame    create request sent to the first full VNC frame read in the room, ms (host clock; an upper
                 bound: it includes the probe's own exec). detail has the room's own split (supervisor start
                 to ready, start to frame) on the room's clock
  painted        create request sent to the first full frame with at least 3 colours (background, bar or a
                 window drawn), ms, host clock; the first frame can be the bare output before anything draws
  dial           `python3 -c <connect 127.0.0.1:5900, read the RFB greeting>` through the exec API, ms: the
                 shape of the hotel's port-socket dial (docker exec -i <room> python3 -c <relay>)
  chromium       Chromium start to its page's load beacon, in the room, ms
  scroll, drag   frame interval p50 while scrolling Chromium / dragging a window over VNC, ms; fps, p95,
                 Mbit/s, CPU per process group and the guest's CPU in detail
  mem_chromium   room memory with Chromium open, MiB (cgroup in the guest with --guest-ssh, else the room's view)
  egress_on      network PUT {"mode":"internet"} on a running room, ms; detail: time until a connect succeeds
  egress_off     network PUT {"mode":"deny_all"}, ms; detail: connects fail again
  delete         delete request, ms
  idle_mem       one idle room's memory, MiB, at idle_h hours (cgroup with --guest-ssh, else the room's view)
  idle_guest     guest memory used per idle room, MiB: (used now - used before the rooms) / rooms, from the
                 guest's own /room/health (MemTotal - MemAvailable, 0.1 GiB steps)
  egress_restart longest connect gap while the guest's egress daemon restarts, ms (needs --guest-ssh)
"""

import argparse
import base64
import hashlib
import http.client
import json
import os
import shlex
import socket
import statistics
import struct
import subprocess
import sys
import threading
import time
import uuid
from urllib.parse import urlsplit

COLUMNS = ["run_id", "utc", "hotel", "image", "size", "leg", "sample", "ok", "value", "unit", "detail"]
SIZES = {
    "1x4": {"vcpu": 1, "memory_gib": 4, "disk_gib": 10},
    "2x8": {"vcpu": 2, "memory_gib": 8, "disk_gib": 10},
    "4x16": {"vcpu": 4, "memory_gib": 16, "disk_gib": 10},
}
LABELS = {"bench": "m-s"}
SUPERVISOR = ["/usr/local/bin/desktop-supervisor"]
# The shape of the hotel's gVisor port dial (cathedral/guest_port_ws.py): a fresh python3 in the room.
DIAL = ("import socket,time;t=time.monotonic();s=socket.create_connection(('127.0.0.1',5900),5);"
        "g=s.recv(12);print(round((time.monotonic()-t)*1000,1),g[:11].decode())")
EGRESS_UNIT = "room-sealed-egress.service"
WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
# Spec 2b r3 section 5.2: bench step 1 and its kill line.
KILL_P50_MS, KILL_MAX_MS, KILL_MIN_N = 250.0, 400.0, 25
# Egress restart leg: watcher length, head start before the restart, the restart's own limit, and the watch time
# that must remain after the restart command returns (so the outage and the recovery are both seen).
WATCH_S, LEAD_S, RESTART_TIMEOUT_S, RECOVER_S = 120, 5, 60, 20
DOCKER_SOCK = "/run/pool-room/docker.sock"

# Runs in the guest over --guest-ssh (a debug build only). One line per container, then one for the guest.
GUEST_SCRIPT = r"""
set -u
D="docker -H unix://%s"
for name in "$@"; do
  pid=$($D inspect -f '{{.State.Pid}}' "$name" 2>/dev/null) || { echo "name=$name error=no_container"; continue; }
  size=$($D inspect --size -f '{{.SizeRw}}' "$name" 2>/dev/null || echo -1)
  cg=$(awk -F: '$1=="0"{print $3}' /proc/$pid/cgroup)
  d=/sys/fs/cgroup$cg
  cur=$(cat "$d/memory.current" 2>/dev/null || echo -1)
  stat=$(awk '$1=="anon"||$1=="file"||$1=="shmem"||$1=="kernel"||$1=="file_mapped"{printf "%%s=%%s ",$1,$2}' "$d/memory.stat" 2>/dev/null)
  rss=0; sentry=0; gofer=0; n=0
  for p in $(cat "$d/cgroup.procs" 2>/dev/null); do
    r=$(awk '/^VmRSS:/{print $2}' /proc/$p/status 2>/dev/null); r=${r:-0}
    a=$(tr '\0' ' ' < /proc/$p/cmdline 2>/dev/null)
    rss=$((rss + r)); n=$((n + 1))
    case "$a" in *" boot "*) sentry=$((sentry + r));; *" gofer "*) gofer=$((gofer + r));; esac
  done
  echo "name=$name pid=$pid cgroup=$cg mem_current=$cur ${stat}procs=$n rss_kb=$rss sentry_rss_kb=$sentry gofer_rss_kb=$gofer size_rw=$size"
done
awk '/^(MemTotal|MemAvailable|Cached|Shmem):/{sub(":","",$1); printf "%%s=%%s ",$1,$2} END{print "name=guest"}' /proc/meminfo
""" % DOCKER_SOCK


def now():
    return time.monotonic()


def ms(seconds):
    return round(seconds * 1000.0, 1)


def log(msg):
    print(f"[bench {time.strftime('%H:%M:%S')}] {msg}", file=sys.stderr, flush=True)


def parse_env(path):
    """KEY=VALUE lines of sealed.env (no shell expansion; only plain values are read)."""
    out = {}
    with open(path) as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            out[key.strip()] = value
    return out


def detail_text(d):
    parts = []
    for k in sorted(d):
        v = d[k]
        if isinstance(v, (dict, list)):
            v = json.dumps(v, sort_keys=True, separators=(",", ":"))
        parts.append(f"{k}={v}")
    return ";".join(parts).replace("\t", " ").replace("\n", " ")


class Rows:
    def __init__(self, path, run_id, hotel, image):
        self.path, self.run_id, self.hotel = path, run_id, hotel
        self.image = image.split("@", 1)[-1][:19] if "@" in image else image
        new = not os.path.exists(path) or os.path.getsize(path) == 0
        self.f = open(path, "a")
        if new:
            self.f.write("\t".join(COLUMNS) + "\n")
            self.f.flush()

    def add(self, size, leg, sample, ok, value, unit, detail=None):
        row = [self.run_id, time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), self.hotel, self.image, size,
               leg, str(sample), "1" if ok else "0", "" if value is None else str(value), unit,
               detail_text(detail or {})]
        self.f.write("\t".join(row) + "\n")
        self.f.flush()
        log(f"{size} {leg} #{sample} ok={int(bool(ok))} {value} {unit}")


class Hotel:
    def __init__(self, host, port, key):
        self.host, self.port, self._key = host, port, key

    def call(self, method, path, body=None, timeout=120.0, auth=True):
        headers = {"Accept": "application/json"}
        if auth:
            headers["Authorization"] = "Bearer " + self._key
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        conn = http.client.HTTPConnection(self.host, self.port, timeout=timeout)
        begin = now()
        try:
            conn.request(method, path, body=data, headers=headers)
            resp = conn.getresponse()
            raw = resp.read()
        finally:
            conn.close()
        took = now() - begin
        try:
            doc = json.loads(raw) if raw else {}
        except ValueError:
            doc = {"raw": raw[:300].decode(errors="replace")}
        return resp.status, doc, took

    def port_ws(self, sid, port, timeout=10.0):
        """GET /v1/sandboxes/<sid>/ports/<port>/ws as a WebSocket client: times to the 101 and the first frame."""
        key = base64.b64encode(os.urandom(16)).decode()
        req = (f"GET /v1/sandboxes/{sid}/ports/{port}/ws HTTP/1.1\r\nHost: {self.host}:{self.port}\r\n"
               "Upgrade: websocket\r\nConnection: Upgrade\r\n"
               f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\nX-Guest-Target: /\r\n"
               f"Authorization: Bearer {self._key}\r\n\r\n")
        begin = now()
        s = socket.create_connection((self.host, self.port), timeout=timeout)
        try:
            t_conn = now()
            s.sendall(req.encode())
            buf = b""
            while b"\r\n\r\n" not in buf and len(buf) < 65536:
                chunk = s.recv(4096)
                if not chunk:
                    break
                buf += chunk
            t_head = now()
            head, _, rest = buf.partition(b"\r\n\r\n")
            status_line = head.split(b"\r\n", 1)[0].decode("latin-1")
            parts = status_line.split(" ")
            status = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0
            doc = {"status": status, "connect_ms": ms(t_conn - begin), "head_ms": ms(t_head - begin),
                   "receipt": b"x-room-receipt:" in head.lower()}
            if status != 101:
                try:
                    err = json.loads(rest.decode() or "{}").get("error")
                except ValueError:
                    err = rest[:200].decode("latin-1")
                doc["error"] = err if isinstance(err, (str, type(None))) else json.dumps(err)[:200]
                return doc
            accept = base64.b64encode(hashlib.sha1((key + WS_GUID).encode()).digest()).decode()
            doc["accept_ok"] = f"sec-websocket-accept: {accept}".lower().encode() in head.lower()
            def fill(buf, want):
                # recv() answers b"" at once on EOF: stop there instead of spinning.
                while len(buf) < want:
                    chunk = s.recv(4096)
                    if not chunk:
                        return buf, False
                    buf += chunk
                return buf, True
            rest, whole = fill(rest, 2)
            if whole:
                n, hdr = rest[1] & 0x7F, 2
                if n == 126:
                    hdr = 4
                elif n == 127:
                    hdr = 10
                rest, whole = fill(rest, hdr)
            if whole:
                n = struct.unpack(">H", rest[2:4])[0] if hdr == 4 else struct.unpack(">Q", rest[2:10])[0] if hdr == 10 else n
                rest, whole = fill(rest, hdr + n)
            if not whole:
                doc["error"] = f"the hotel closed after the 101, before a whole first frame ({len(rest)} bytes)"
                doc["rfb"] = False
                return doc
            doc["first_frame_ms"] = ms(now() - begin)
            doc["rfb"] = rest[hdr:hdr + 8] == b"RFB 003."
            try:  # a masked close frame, code 1000, so both relays end the session at once
                mask = os.urandom(4)
                s.sendall(bytes([0x88, 0x82]) + mask + bytes(b ^ mask[i] for i, b in enumerate(b"\x03\xe8")))
            except OSError:
                pass
            return doc
        finally:
            s.close()

    def must(self, method, path, body=None, timeout=120.0, ok=(200, 201, 202, 204)):
        status, doc, took = self.call(method, path, body, timeout)
        if status not in ok:
            raise RuntimeError(f"{method} {path} answered {status}: {json.dumps(doc)[:300]}")
        return doc, took

    def create(self, image, size, network, start, ttl):
        body = {"image": image, "resources": SIZES[size], "network": network, "labels": LABELS,
                "ttl_seconds": ttl}
        if start == "image":
            body["start"] = "image"
        else:
            body["entrypoint"] = SUPERVISOR
        doc, took = self.must("POST", "/v1/sandboxes", body, timeout=900.0)
        if not doc.get("id"):
            raise RuntimeError(f"create answered no id: {json.dumps(doc)[:300]}")
        return doc, took

    def exec(self, sid, argv, timeout=120):
        doc, took = self.must("POST", f"/v1/sandboxes/{sid}/exec",
                              {"cmd": list(argv), "timeout_seconds": int(timeout)}, timeout=timeout + 30)
        return doc, took

    def probe(self, sid, args, timeout=120):
        """desktop-bench in the room. Return (its JSON, the exec answer, host seconds)."""
        doc, took = self.exec(sid, ["desktop-bench", *args], timeout)
        lines = [ln for ln in (doc.get("stdout") or "").splitlines() if ln.startswith("{")]
        try:
            res = json.loads(lines[-1]) if lines else {}
        except ValueError:
            res = {}
        if not res:
            res = {"ok": False, "error": f"no probe output (exit {doc.get('exit_code')}): "
                                         f"{(doc.get('stderr') or '')[-300:]}"}
        return res, doc, took

    def network(self, sid, mode):
        return self.must("PUT", f"/v1/sandboxes/{sid}/network", {"mode": mode, "allow": []}, timeout=180.0)

    def delete(self, sid):
        return self.must("DELETE", f"/v1/sandboxes/{sid}", timeout=180.0, ok=(200, 202, 204, 404))

    def health(self):
        status, doc, _ = self.call("GET", "/room/health", timeout=30.0)
        return doc if status == 200 else {}

    def rooms(self):
        """Rooms that still exist (a deleted room can stay listed as a tombstone)."""
        doc, _ = self.must("GET", "/v1/sandboxes", timeout=60.0)
        listed = doc.get("sandboxes", []) if isinstance(doc, dict) else doc
        return [r for r in listed if r.get("state") not in ("deleted", "deleting", "destroyed")]


class CpuSampler:
    """The guest's own CPU (/room/health live.host_cpu_pct, a 1 s average over every vCPU) during a load."""

    def __init__(self, hotel):
        self.hotel, self.values, self.stop = hotel, [], threading.Event()
        self.thread = threading.Thread(target=self.run, daemon=True)

    def run(self):
        while not self.stop.wait(1.0):
            try:
                v = (self.hotel.health().get("live") or {}).get("host_cpu_pct")
            except (OSError, http.client.HTTPException):
                v = None
            if isinstance(v, (int, float)):
                self.values.append(v)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.stop.set()
        self.thread.join(timeout=5)

    def summary(self):
        if not self.values:
            return {}
        return {"guest_cpu_pct_mean": round(statistics.mean(self.values), 1), "guest_cpu_pct_max": max(self.values)}


def parse_guest(text):
    out = {}
    for line in text.splitlines():
        fields = dict(p.split("=", 1) for p in line.split() if "=" in p)
        if "name" in fields:
            out[fields["name"]] = fields
    return out


class Bench:
    def __init__(self, a, hotel, rows, run, api=None):
        # hotel: the hotel's own API (attestation, /room/health). api: where rooms are made (the hotel or the broker).
        self.a, self.hotel, self.rows, self.run = a, hotel, rows, run
        self.api = api or hotel
        self.live = set()
        self.killed = None

    # ------------------------------------------------------------ helpers
    def guest(self, names):
        """Per-room cgroup, sentry RSS and disk from inside the guest (a debug build's root SSH only)."""
        if not self.a.guest_ssh:
            return {}
        argv = shlex.split(self.a.guest_ssh) + ["sh", "-s", "--", *names]
        try:
            r = subprocess.run(argv, input=GUEST_SCRIPT, capture_output=True, text=True, timeout=120)
        except (OSError, subprocess.SubprocessError) as exc:
            log(f"guest shell failed: {exc}")
            return {}
        if r.returncode != 0:
            log(f"guest shell exit {r.returncode}: {r.stderr.strip()[-200:]}")
        return parse_guest(r.stdout)

    def guest_detail(self, info):
        d = {}
        for k in ("mem_current", "anon", "file", "shmem", "kernel", "file_mapped", "size_rw"):
            if k in info and info[k].lstrip("-").isdigit() and int(info[k]) >= 0:
                d[f"cg_{k}_mib"] = round(int(info[k]) / 1048576, 1)
        for k in ("rss_kb", "sentry_rss_kb", "gofer_rss_kb"):
            if k in info and info[k].isdigit():
                d[k.replace("_kb", "_mib")] = round(int(info[k]) / 1024, 1)
        if "procs" in info:
            d["cg_procs"] = info["procs"]
        return d

    def create_ready(self, size, network="deny_all", ttl=3600):
        """Create a room and wait for its first frame. Return (sid, t0, create s, first-frame result, end)."""
        t0 = now()
        doc, took = self.api.create(self.a.image, size, network, self.a.start, ttl)
        sid = doc["id"]
        self.live.add(sid)
        try:
            ff, ex, _ = self.api.probe(sid, ["first-frame", "--timeout", "60", "--painted-timeout", "30"], timeout=120)
        except (RuntimeError, OSError, http.client.HTTPException) as exc:
            ff, ex = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}, {}
        return sid, t0, took, ff, ex, now()

    def remove(self, size, sid, sample=None):
        try:
            _, took = self.api.delete(sid)
            if sample is not None:
                self.rows.add(size, "delete", sample, True, ms(took), "ms")
        except (RuntimeError, OSError, http.client.HTTPException) as exc:
            log(f"delete {sid} failed: {exc}")
            if sample is not None:
                self.rows.add(size, "delete", sample, False, None, "ms", {"error": str(exc)})
            return
        self.live.discard(sid)

    def net(self, sid, target, expect_fail=False, wait=0.0):
        args = ["net", "--target", target, "--timeout", "2"]
        if expect_fail:
            args.append("--expect-fail")
        if wait:
            args += ["--wait", str(wait)]
        res, _, took = self.api.probe(sid, args, timeout=60)
        return res, took

    # ------------------------------------------------------------ legs
    def pull(self):
        """Prefetch the image. Return False when the hotel could not pull it (then no room can start)."""
        try:
            doc, took = self.api.must("POST", "/v1/images/prefetch", {"images": [self.a.image]}, timeout=900.0)
        except (RuntimeError, OSError, http.client.HTTPException) as exc:
            self.rows.add("-", "pull", 1, False, None, "s", {"error": f"{type(exc).__name__}: {exc}"})
            return False
        images = ((doc.get("result") or {}).get("images") or [{}])
        info = images[0] if images else {}
        self.rows.add("-", "pull", 1, doc.get("status") not in ("failed", "error"), round(took, 2), "s",
                      {"size_mib": round(int(info.get("size_bytes") or 0) / 1048576, 1),
                       "digest": info.get("digest"), "status": doc.get("status")})
        return doc.get("status") not in ("failed", "error")

    def cold(self, size, i):
        sid = None
        try:
            sid, t0, create_s, ff, ex, t_ff = self.create_ready(size)
            self.rows.add(size, "create", i, True, ms(create_s), "ms", {"sid": sid})
            frame = ff.get("frame") or {}
            paint = ff.get("painted") or {}
            # The probe returns after the painted check, so the host time to the first frame is the host total
            # less the time the probe spent past the frame (both on the room's clock).
            host_total = ms(t_ff - t0)
            host_frame = round(host_total - (ff.get("frame_to_painted_ms") or 0), 1)
            self.rows.add(size, "first_frame", i, bool(ff.get("ok")), host_frame, "ms", {
                "create_ms": ms(create_s), "host_to_probe_exit_ms": host_total, "probe_exec_hotel_ms": ex.get("duration_ms"),
                "start_to_ready_ms": ff.get("start_to_ready_ms"), "start_to_frame_ms": ff.get("start_to_frame_ms"),
                "probe_wait_ms": ff.get("probe_wait_ms"), "frame_bytes": frame.get("bytes"),
                "w": frame.get("w"), "h": frame.get("h"), "error": ff.get("error")})
            if not ff.get("ok"):
                return
            self.rows.add(size, "painted", i, bool(paint.get("ok")), host_total, "ms", {
                "start_to_painted_ms": ff.get("start_to_painted_ms"), "frame_to_painted_ms": ff.get("frame_to_painted_ms"),
                "polls": paint.get("polls"), "sampled_colours": paint.get("sampled_colours")})

            _, true_took = self.api.exec(sid, ["true"], 30)
            for k in (1, 2, 3):
                doc, took = self.api.exec(sid, ["python3", "-c", DIAL], 30)
                out = (doc.get("stdout") or "").split()
                self.rows.add(size, "dial", f"{i}.{k}", doc.get("exit_code") == 0, ms(took), "ms", {
                    "exec_hotel_ms": doc.get("duration_ms"), "in_room_connect_ms": out[0] if out else None,
                    "greeting": out[1] if len(out) > 1 else None, "exec_true_ms": ms(true_took)})

            ch, _, ch_took = self.api.probe(sid, ["chromium", "--timeout", "90"], timeout=150)
            self.rows.add(size, "chromium", i, bool(ch.get("ok")), ch.get("ready_ms"), "ms", {
                "window_ms": ch.get("window_ms"), "host_exec_ms": ms(ch_took), "error": ch.get("error")})
            if ch.get("ok"):
                time.sleep(self.a.settle)
                for mode in ("scroll", "drag"):
                    with CpuSampler(self.hotel) as cpu:
                        ld, _, _ = self.api.probe(
                            sid, ["load", "--mode", mode, "--seconds", str(self.a.load_seconds)],
                            timeout=int(self.a.load_seconds) + 90)
                    d = {k: ld.get(k) for k in ("fps", "frame_ms_p95", "frame_ms_max", "mbit_s", "cpu_room_pct",
                                                 "cpu_pct", "method", "updates", "w", "h", "error")}
                    d.update(cpu.summary())
                    self.rows.add(size, mode, i, bool(ld.get("ok")), ld.get("frame_ms_p50"), "ms", d)

                mem, _, _ = self.api.probe(sid, ["mem"], timeout=60)
                d = {"room_used_mib": round(mem.get("used_kb", 0) / 1024, 1),
                     "room_rss_total_mib": round(mem.get("rss_total_kb", 0) / 1024, 1),
                     "room_rss_kb": mem.get("rss_kb")}
                d.update(self.guest_detail(self.guest([f"cathedral-{sid}"]).get(f"cathedral-{sid}", {})))
                value = d.get("cg_mem_current_mib", d["room_used_mib"])
                d["source"] = "cgroup" if "cg_mem_current_mib" in d else "room"
                self.rows.add(size, "mem_chromium", i, bool(mem.get("ok")), value, "MiB", d)

            self.egress(size, i, sid)
        except (RuntimeError, OSError, http.client.HTTPException, KeyError, ValueError) as exc:
            self.rows.add(size, "error", i, False, None, "", {"error": f"{type(exc).__name__}: {exc}"})
        finally:
            if sid:
                self.remove(size, sid, i)

    def upgrade(self, size):
        """Bench step 1: n port socket upgrades on fresh rooms, then the 5.2 verdict for this size."""
        values, failed = [], 0
        for r in range(1, self.a.upgrade_rooms + 1):
            sid = None
            try:
                sid, _, _, ff, _, _ = self.create_ready(size)
                if not ff.get("ok"):
                    raise RuntimeError(f"the room never showed a frame: {ff.get('error')}")
                for k in range(1, self.a.upgrade_dials + 1):
                    try:
                        d = self.api.port_ws(sid, self.a.ws_port, timeout=10.0)
                    except OSError as exc:
                        d = {"status": 0, "error": f"{type(exc).__name__}: {exc}"}
                    ok = d.get("status") == 101 and bool(d.get("rfb"))
                    d.update({"via": self.a.via, "room": r, "dial": k, "sid": sid})
                    self.rows.add(size, "upgrade", f"{r}.{k}", ok, d.get("head_ms"), "ms", d)
                    if ok:
                        values.append(d["head_ms"])
                    else:
                        failed += 1
                    time.sleep(self.a.upgrade_gap)
            except (RuntimeError, OSError, http.client.HTTPException, KeyError, ValueError) as exc:
                failed += 1
                self.rows.add(size, "upgrade", f"{r}.0", False, None, "ms",
                              {"via": self.a.via, "room": r, "error": f"{type(exc).__name__}: {exc}"})
            finally:
                if sid:
                    self.remove(size, sid)
        vals = sorted(values)
        p50 = statistics.median(vals) if vals else None
        p95 = vals[min(len(vals) - 1, max(0, -(-95 * len(vals) // 100) - 1))] if vals else None
        mx = vals[-1] if vals else None
        reasons = []
        if failed:
            reasons.append(f"{failed} dial(s) failed")
        if p50 is not None and p50 > self.a.kill_p50_ms:
            reasons.append(f"p50 {p50:g} ms over {self.a.kill_p50_ms:g}")
        if mx is not None and mx > self.a.kill_max_ms:
            reasons.append(f"max {mx:g} ms over {self.a.kill_max_ms:g}")
        if not vals:
            reasons.append("no sample")
        self.rows.add(size, "upgrade_verdict", "all", not reasons, p50, "ms", {
            "n": len(vals), "failed": failed, "p95": p95, "max": mx, "via": self.a.via,
            "kill_line": f"p50>{self.a.kill_p50_ms:g} or max>{self.a.kill_max_ms:g}", "n_min": KILL_MIN_N,
            "n_ok": len(vals) >= KILL_MIN_N, "kill": bool(reasons), "why": "; ".join(reasons)})
        if reasons:
            self.killed = f"{size}: " + "; ".join(reasons)

    def egress(self, size, i, sid):
        deny, _ = self.net(sid, self.a.egress_ip, expect_fail=True)
        doc, put_took = self.api.network(sid, "internet")
        on_ip, _ = self.net(sid, self.a.egress_ip, wait=10)
        on_dns, _ = self.net(sid, self.a.egress_host, wait=10)
        self.rows.add(size, "egress_on", i, bool(on_ip.get("ok") and deny.get("ok")), ms(put_took), "ms", {
            "denied_before": bool(deny.get("ok")), "connect_after_put_ms": on_ip.get("to_result_ms"),
            "attempts": on_ip.get("attempts"), "dns_connect_ok": bool(on_dns.get("ok")),
            "policy": doc.get("network") or doc.get("policy"), "error": on_ip.get("error")})
        _, off_took = self.api.network(sid, "deny_all")
        off, _ = self.net(sid, self.a.egress_ip, expect_fail=True)
        self.rows.add(size, "egress_off", i, bool(off.get("ok")), ms(off_took), "ms",
                      {"denied_after": bool(off.get("ok"))})

    def idle(self, size):
        base = self.hotel.health().get("live") or {}
        rooms = []
        try:
            for i in range(1, self.a.idle + 1):
                live = self.hotel.health().get("live") or {}
                if (live.get("host_mem_used_pct") or 0) >= self.a.mem_stop_pct:
                    log(f"guest memory at {live.get('host_mem_used_pct')}%: no more idle rooms")
                    break
                ttl = int(self.a.idle_hours * 3600) + 3600
                sid, _, _, ff, _, _ = self.create_ready(size, ttl=min(ttl, 48 * 3600))
                if not ff.get("ok"):
                    self.rows.add(size, "error", f"idle{i}", False, None, "", {"error": ff.get("error")})
                    self.remove(size, sid)
                    continue
                if self.a.idle_chromium:
                    ch, _, _ = self.api.probe(sid, ["chromium", "--timeout", "90"], timeout=150)
                    if not ch.get("ok"):
                        # A room without Chromium would read as a low Chromium-idle number: leave it out.
                        self.rows.add(size, "error", f"idle{i}", False, None, "",
                                      {"error": f"chromium did not start: {ch.get('error')}", "sid": sid})
                        self.remove(size, sid)
                        continue
                rooms.append(sid)
            if not rooms:
                return
            log(f"{len(rooms)} idle {size} rooms up; settling {self.a.idle_settle:.0f} s")
            time.sleep(self.a.idle_settle)
            self.idle_measure(size, rooms, base, 0)
            if self.a.idle_hours > 0:
                end = now() + self.a.idle_hours * 3600
                while now() < end:
                    log(f"idle: {(end - now()) / 60:.0f} min left")
                    time.sleep(min(600, max(end - now(), 0)))
                self.idle_measure(size, rooms, base, self.a.idle_hours)
        finally:
            for sid in rooms:
                self.remove(size, sid)

    def idle_measure(self, size, rooms, base, idle_h):
        live = self.hotel.health().get("live") or {}
        used0, used1 = base.get("host_mem_used_gib"), live.get("host_mem_used_gib")
        per_room = round((used1 - used0) * 1024 / len(rooms), 1) if None not in (used0, used1) else None
        self.rows.add(size, "idle_guest", f"{idle_h}h", per_room is not None, per_room, "MiB", {
            "idle_h": idle_h, "rooms": len(rooms), "guest_used_gib_before": used0, "guest_used_gib_now": used1,
            "guest_used_pct_now": live.get("host_mem_used_pct"),
            "data_used_pct_before": base.get("room_data_used_pct"), "data_used_pct_now": live.get("room_data_used_pct"),
            "images_mib": round((live.get("images_bytes") or 0) / 1048576, 1)})
        guest = self.guest([f"cathedral-{sid}" for sid in rooms])
        for i, sid in enumerate(rooms, 1):
            mem, _, _ = self.api.probe(sid, ["mem"], timeout=60)
            state, _, _ = self.api.probe(sid, ["state"], timeout=60)
            d = {"idle_h": idle_h, "state": state.get("state"), "sid": sid,
                 "room_used_mib": round(mem.get("used_kb", 0) / 1024, 1),
                 "room_rss_total_mib": round(mem.get("rss_total_kb", 0) / 1024, 1), "room_rss_kb": mem.get("rss_kb"),
                 "chromium": bool(self.a.idle_chromium)}
            d.update(self.guest_detail(guest.get(f"cathedral-{sid}", {})))
            d["source"] = "cgroup" if "cg_mem_current_mib" in d else "room"
            value = d.get("cg_mem_current_mib", d["room_used_mib"])
            self.rows.add(size, "idle_mem", f"{idle_h}h.{i}", bool(mem.get("ok")) and state.get("state") == "ready",
                          value, "MiB", d)
        if "guest" in guest:
            self.run.setdefault("guest_meminfo", []).append({"size": size, "idle_h": idle_h, **guest["guest"]})

    def egress_restart(self, size, k):
        """One egress daemon restart with an internet room and a deny_all room watching (debug build only)."""
        if not self.a.guest_ssh:
            self.rows.add(size, "egress_restart", k, False, None, "ms", {"skipped": "no --guest-ssh"})
            return
        rooms = []
        try:
            open_sid = self.create_ready(size)[0]
            rooms.append(open_sid)
            closed_sid = self.create_ready(size)[0]
            rooms.append(closed_sid)
            self.api.network(open_sid, "internet")
            ok, _ = self.net(open_sid, self.a.egress_ip, wait=10)
            if not ok.get("ok"):
                raise RuntimeError(f"the open room has no egress before the restart: {ok.get('error')}")
            # The watchers must outlast the restart and the recovery: they run WATCH_S, the restart may take up
            # to RESTART_TIMEOUT_S after a LEAD_S head start, and the window must reach RECOVER_S past its end.
            watch = ["desktop-bench", "net-watch", "--target", self.a.egress_ip, "--seconds", str(WATCH_S),
                     "--out", "/tmp/netwatch.json"]
            t_watch = now()
            for sid in rooms:
                self.api.must("POST", f"/v1/sandboxes/{sid}/processes", {"cmd": watch}, timeout=60.0)
            time.sleep(LEAD_S)
            argv = shlex.split(self.a.guest_ssh) + ["systemctl", "restart", EGRESS_UNIT]
            t_r0 = now()
            r = subprocess.run(argv, capture_output=True, text=True, timeout=RESTART_TIMEOUT_S)
            t_r1 = now()
            restarted = r.returncode == 0
            covered_s = round(WATCH_S - (t_r1 - t_watch), 1)  # watch time left after the restart returned
            time.sleep(max(t_watch + WATCH_S + 2 - now(), 0))
            result = {}
            for sid in rooms:
                for _ in range(30):
                    doc, _ = self.api.exec(sid, ["cat", "/tmp/netwatch.json"], 30)
                    if doc.get("exit_code") == 0:
                        result[sid] = json.loads(doc.get("stdout") or "{}")
                        break
                    time.sleep(2)
            o, c = result.get(open_sid, {}), result.get(closed_sid, {})
            after, _ = self.net(open_sid, self.a.egress_ip, wait=5)
            closed_after, _ = self.net(closed_sid, self.a.egress_ip, expect_fail=True)
            # Isolation is the point: the sample passes only with both watchers' results covering the restart
            # and RECOVER_S after it, the internet room back on line inside the window, and not one connect
            # from the deny_all room during or after the restart.
            deny_connects = (c["attempts"] - c.get("failures", 0)) if c.get("attempts") else None
            ok = (restarted and covered_s >= RECOVER_S and bool(o.get("attempts")) and bool(o.get("last_ok"))
                  and bool(after.get("ok")) and deny_connects == 0 and bool(closed_after.get("ok")))
            self.rows.add(size, "egress_restart", k, ok, o.get("longest_gap_ms"), "ms", {
                "unit": EGRESS_UNIT, "restart_rc": r.returncode, "restart_cmd_ms": ms(t_r1 - t_r0),
                "watch_s": WATCH_S, "watch_left_after_restart_s": covered_s,
                "open_failures": o.get("failures"), "open_attempts": o.get("attempts"),
                "open_recovered_in_window": bool(o.get("last_ok")), "open_ok_after": bool(after.get("ok")),
                "deny_room_attempts": c.get("attempts"), "deny_room_connects": deny_connects,
                "deny_room_denied_after": bool(closed_after.get("ok")),
                "watchers": f"open={bool(o)},deny={bool(c)}", "error": (r.stderr or "").strip()[-200:]})
        except (RuntimeError, OSError, http.client.HTTPException, ValueError, subprocess.SubprocessError) as exc:
            self.rows.add(size, "egress_restart", k, False, None, "ms", {"error": f"{type(exc).__name__}: {exc}"})
        finally:
            for sid in rooms:
                self.remove(size, sid)


def bench_room(room, a):
    """A room on the hotel that is the bench's own: its label, or (via the broker) the bench guest's."""
    labels = room.get("labels") or {}
    return labels.get("bench") == "m-s" or (a.via == "broker" and labels.get("broker_guest") == a.bench_guest)


def find_hotel(doc, name):
    """The first dict in a broker answer whose id is the hotel's (the answer's nesting differs by route)."""
    if isinstance(doc, dict):
        if doc.get("id") == name:
            return doc
        doc = list(doc.values())
    if isinstance(doc, list):
        for x in doc:
            hit = find_hotel(x, name)
            if hit is not None:
                return hit
    return None


def broker_reach(a, api):
    """The broker's capacity entry for the bench hotel, as the bench guest sees it, or SystemExit.

    GET /v1/broker/capacity lists, per hotel the key reaches, reserved_for, admission and guest_port_ws
    (broker/capacity.go capacityDoc); a guest's GET /v1/broker/hotels does not carry guest_port_ws.
    """
    status, doc, _ = api.call("GET", "/v1/broker/capacity", timeout=30.0)
    if status != 200:
        raise SystemExit(f"GET /v1/broker/capacity with the bench guest key answered {status}")
    mine = find_hotel(doc, a.expect_hotel)
    if mine is None:
        raise SystemExit(f"the bench guest does not reach {a.expect_hotel} through the broker (join and fence first)")
    return {k: mine.get(k) for k in ("id", "class", "up", "drain", "reserved_for", "admission", "guest_port_ws",
                                     "free_rooms", "slots")}


def preflight(a, hotel):
    status, att, _ = hotel.call("GET", "/room/attestation", auth=False, timeout=30.0)
    if status != 200:
        raise SystemExit(f"no attestation from the hotel API ({status}): is the guest up?")
    binding = att.get("binding") or {}
    if binding.get("hotel") != a.expect_hotel:
        raise SystemExit(f"the guest says it is {binding.get('hotel')!r}, not {a.expect_hotel!r}: refusing to run")
    cmdline = binding.get("kernel_cmdline") or ""
    health = hotel.health()
    if not health:
        raise SystemExit("/room/health did not answer 200 with the key from sealed.env")
    if "upgrade" in a.legs.split(",") and int(health.get("guest_port_ws") or 0) < 1:
        raise SystemExit("the hotel does not advertise guest_port_ws in /room/health: its kit has no port socket "
                         "(merged 30 Nov); build the kit from main first")
    rooms = hotel.rooms()
    foreign = [r.get("id") for r in rooms if not bench_room(r, a)]
    if foreign:
        raise SystemExit(f"the hotel holds {len(foreign)} room(s) that are not the bench's: refusing to run")
    return {
        "hotel": binding.get("hotel"),
        "measurement": binding.get("measurement"),
        "debug_build": "cathedral.debug=1" in cmdline,
        "software": binding.get("software"),
        "kernel_release": binding.get("kernel_release"),
        "runtime": health.get("runtime"),
        "machine": health.get("machine"),
        "guest_port_ws": health.get("guest_port_ws"),
        "live_before": health.get("live"),
        "leftover_bench_rooms": [r.get("id") for r in rooms],
    }


def summary(path):
    rows = {}
    with open(path) as f:
        header = f.readline().rstrip("\n").split("\t")
        for line in f:
            r = dict(zip(header, line.rstrip("\n").split("\t")))
            key = (r["size"], r["leg"], r["unit"])
            rows.setdefault(key, {"ok": [], "bad": 0})
            if r["ok"] == "1" and r["value"] not in ("", "None"):
                rows[key]["ok"].append(float(r["value"]))
            else:
                rows[key]["bad"] += 1
    print("size\tleg\tunit\tn_ok\tn_bad\tp50\tp95\tmax\tunder_1000")
    for (size, leg, unit), v in sorted(rows.items()):
        vals = sorted(v["ok"])
        if vals:
            p50 = statistics.median(vals)
            p95 = vals[min(len(vals) - 1, max(0, -(-95 * len(vals) // 100) - 1))]
            under = sum(1 for x in vals if x < 1000) if unit == "ms" else ""
            print(f"{size}\t{leg}\t{unit}\t{len(vals)}\t{v['bad']}\t{p50:g}\t{p95:g}\t{vals[-1]:g}\t{under}")
        else:
            print(f"{size}\t{leg}\t{unit}\t0\t{v['bad']}\t\t\t\t")


def self_test():
    import tempfile
    with tempfile.TemporaryDirectory() as d:
        env = os.path.join(d, "sealed.env")
        with open(env, "w") as f:
            f.write('# c\nSEALED_NAME=nc-miner-test\nSEALED_GUEST_IP="10.215.0.6"\nSEALED_VCPUS=3\n')
        e = parse_env(env)
        assert e == {"SEALED_NAME": "nc-miner-test", "SEALED_GUEST_IP": "10.215.0.6", "SEALED_VCPUS": "3"}, e
        out = os.path.join(d, "o.tsv")
        rows = Rows(out, "r1", "nc-miner-test", "x@sha256:" + "a" * 64)
        rows.add("1x4", "first_frame", 1, True, 812.5, "ms", {"b": "x\ty", "a": {"k": 1}})
        rows.add("1x4", "first_frame", 2, True, 1200.0, "ms")
        rows.add("1x4", "first_frame", 3, False, None, "ms", {"error": "e"})
        rows.f.close()
        lines = open(out).read().splitlines()
        assert lines[0].split("\t") == COLUMNS and all(len(ln.split("\t")) == len(COLUMNS) for ln in lines), lines
        assert lines[1].split("\t")[-1] == 'a={"k":1};b=x y', lines[1]
        summary(out)
    g = parse_guest("name=cathedral-a pid=9 mem_current=1048576 anon=5 procs=2 rss_kb=2048\n"
                    "MemTotal=1 MemAvailable=2 name=guest\n")
    assert g["cathedral-a"]["mem_current"] == "1048576" and "guest" in g, g
    b = Bench(argparse.Namespace(guest_ssh=""), None, None, {})
    assert b.guest_detail(g["cathedral-a"]) == {"cg_mem_current_mib": 1.0, "cg_anon_mib": 0.0, "rss_mib": 2.0, "cg_procs": "2"}
    cap = {"hotels": [{"id": "nc-sealed-4"}, {"id": "nc-miner-test", "guest_port_ws": 1, "reserved_for": "bench-ms"}]}
    assert find_hotel(cap, "nc-miner-test")["guest_port_ws"] == 1 and find_hotel(cap, "x") is None
    print("self-test ok")


def main():
    p = argparse.ArgumentParser(description="M-S bench on one sealed hotel (run on its host).")
    p.add_argument("--self-test", action="store_true", help=argparse.SUPPRESS)
    p.add_argument("--summary", metavar="TSV", help="print p50/p95/max per size and leg of a result file")
    p.add_argument("--sealed-env", help="the hotel's sealed.env (SEALED_NAME, SEALED_GUEST_IP, SEALED_API_KEY_FILE)")
    p.add_argument("--expect-hotel", help="the hotel name the guest's attested binding must carry")
    p.add_argument("--image", help="the bench image, by digest (repo@sha256:...)")
    p.add_argument("--out", help="TSV file (appended)")
    p.add_argument("--sizes", default="1x4,2x8")
    p.add_argument("--legs", default="pull,upgrade,cold,idle",
                   help="any of pull,upgrade,cold,idle,egress-restart; upgrade (bench step 1) always runs first")
    p.add_argument("--via", choices=("hotel", "broker"), default="hotel",
                   help="make rooms through the hotel's own API (hotel key) or the broker (bench guest key)")
    p.add_argument("--broker-url", default="http://127.0.0.1:18100", help="the broker on this host (http, loopback)")
    p.add_argument("--guest-key-file", help="--via broker: the bench guest's key file (read, never printed)")
    p.add_argument("--bench-guest", default="bench-ms", help="--via broker: the bench guest's id")
    p.add_argument("--ws-port", type=int, default=6080, help="the room's WebSocket port (websockify)")
    p.add_argument("--upgrade-rooms", type=int, default=5, help="fresh rooms per size for the upgrade leg")
    p.add_argument("--upgrade-dials", type=int, default=5, help="port socket dials per room")
    p.add_argument("--upgrade-gap", type=float, default=0.3, help="seconds between dials")
    p.add_argument("--kill-p50-ms", type=float, default=KILL_P50_MS)
    p.add_argument("--kill-max-ms", type=float, default=KILL_MAX_MS)
    p.add_argument("--allow-small-n", action="store_true", help=f"allow fewer than {KILL_MIN_N} upgrade samples")
    p.add_argument("--cold", type=int, default=5, help="cold samples per size")
    p.add_argument("--idle", type=int, default=5, help="idle rooms per size")
    p.add_argument("--idle-hours", type=float, default=0.0, help="hold the idle rooms this long, then measure again")
    p.add_argument("--idle-chromium", action="store_true", help="open Chromium in each idle room")
    p.add_argument("--idle-settle", type=float, default=60.0)
    p.add_argument("--egress-restarts", type=int, default=2, help="egress daemon restarts per size")
    p.add_argument("--start", choices=("entrypoint", "image"), default="entrypoint")
    p.add_argument("--guest-ssh", default="", help="command prefix for a root shell in the guest (debug build)")
    p.add_argument("--load-seconds", type=float, default=15.0)
    p.add_argument("--settle", type=float, default=5.0, help="seconds after Chromium is ready before the loads")
    p.add_argument("--egress-ip", default="1.1.1.1:443")
    p.add_argument("--egress-host", default="one.one.one.one:443")
    p.add_argument("--mem-stop-pct", type=float, default=75.0, help="no new idle room above this guest memory use")
    p.add_argument("--dry-run", action="store_true", help="preflight only: no room is created")
    a = p.parse_args()
    if a.self_test:
        self_test()
        return 0
    if a.summary:
        summary(a.summary)
        return 0
    for name in ("sealed_env", "expect_hotel", "image", "out"):
        if not getattr(a, name):
            p.error(f"--{name.replace('_', '-')} is required")
    if "@sha256:" not in a.image:
        p.error("--image must be pinned by digest")
    sizes = [s for s in a.sizes.split(",") if s]
    legs = [x for x in a.legs.split(",") if x]
    for s in sizes:
        if s not in SIZES:
            p.error(f"unknown size {s}")
    if "upgrade" in legs and a.upgrade_rooms * a.upgrade_dials < KILL_MIN_N and not a.allow_small_n:
        p.error(f"the upgrade leg needs at least {KILL_MIN_N} samples per size (rooms x dials)")
    if a.via == "broker" and not (a.guest_key_file and os.path.isfile(a.guest_key_file)):
        p.error("--via broker needs --guest-key-file (the bench guest's key file)")
    if a.via == "broker":
        u = urlsplit(a.broker_url)
        if u.scheme != "http" or u.hostname not in ("127.0.0.1", "localhost", "::1"):
            p.error("--broker-url must be http on loopback (the broker on this host)")
    env = parse_env(a.sealed_env)
    name = env.get("SEALED_NAME", "")
    guest_ip = env.get("SEALED_GUEST_IP") or "10.215.0.2"
    key_file = env.get("SEALED_API_KEY_FILE", "")
    if env.get("SEALED_MINER") == "1":
        raise SystemExit("this is a miner hotel: the host holds no hotel key, so a host-side bench cannot run")
    if not key_file or not os.path.isfile(key_file):
        raise SystemExit(f"SEALED_API_KEY_FILE is missing or not a file (read from {a.sealed_env})")
    with open(key_file) as f:
        key = f.read().strip()
    hotel = Hotel(guest_ip, 18090, key)
    api = hotel
    if a.via == "broker":
        with open(a.guest_key_file) as f:
            u = urlsplit(a.broker_url)
            api = Hotel(u.hostname, u.port or 80, f.read().strip())
    info = preflight(a, hotel)
    if a.via == "broker":
        info["broker_view"] = broker_reach(a, api)
        if "upgrade" in legs and int(info["broker_view"].get("guest_port_ws") or 0) < 1:
            raise SystemExit("the broker has not seen guest_port_ws from the hotel's /room/health yet")
    run_id = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()) + "-" + uuid.uuid4().hex[:6]
    run = {"run_id": run_id, "hotel": name, "api": f"http://{guest_ip}:18090", "via": a.via, "image": a.image,
           "sizes": sizes, "legs": legs, "args": {k: v for k, v in vars(a).items() if k != "guest_ssh"},
           "guest_shell": bool(a.guest_ssh), "preflight": info, "started_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ")}
    log(f"hotel {info['hotel']} ({run['api']}), measurement {str(info['measurement'])[:16]}, "
        f"debug build {info['debug_build']}, software {info['software']}, runtime {info['runtime']}")
    if a.guest_ssh and not info["debug_build"]:
        log("warning: --guest-ssh given but the guest's command line has no cathedral.debug=1")
    if a.dry_run:
        print(json.dumps(run, indent=2, sort_keys=True))
        return 0
    rows = Rows(a.out, run_id, name, a.image)
    bench = Bench(a, hotel, rows, run, api)
    if a.via == "hotel":
        for sid in info["leftover_bench_rooms"]:
            log(f"deleting a bench room left by an earlier run: {sid}")
            bench.remove("-", sid)
    else:
        for r in api.rooms():
            log(f"deleting a bench room left by an earlier run: {r.get('id')}")
            bench.remove("-", r.get("id"))
    code = 0
    try:
        if "pull" in legs and not bench.pull():
            log("the hotel could not pull the image: no room is started")
            sizes = []
        if "upgrade" in legs:
            for size in sizes:
                bench.upgrade(size)
            if bench.killed:
                log(f"STOP (spec 2b 5.2 kill line): {bench.killed}. No other leg runs.")
                run["killed"] = bench.killed
                sizes, code = [], 3
        for size in sizes:
            if "cold" in legs:
                for i in range(1, a.cold + 1):
                    bench.cold(size, i)
            if "idle" in legs:
                bench.idle(size)
            if "egress-restart" in legs:
                for k in range(1, a.egress_restarts + 1):
                    bench.egress_restart(size, k)
    except KeyboardInterrupt:
        log("interrupted: deleting the bench rooms")
    finally:
        for sid in list(bench.live):
            bench.remove("-", sid)
        run["finished_utc"] = time.strftime("%Y-%m-%dT%H:%M:%SZ")
        run["live_after"] = hotel.health().get("live")
        run["rooms_left"] = [r.get("id") for r in hotel.rooms()]
        with open(a.out + ".run.json", "w") as f:
            json.dump(run, f, indent=2, sort_keys=True)
        rows.f.close()
    log(f"rooms left on the hotel: {len(run['rooms_left'])}")
    summary(a.out)
    return code


if __name__ == "__main__":
    sys.exit(main())
