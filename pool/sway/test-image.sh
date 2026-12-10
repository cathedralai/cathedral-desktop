#!/bin/bash
# The Sway pool variant (AB#894) in disposable containers, under one runtime: started by its own CMD (the
# hotel's argv) first with no network at all, which is what a pooled room has before its claim (deny_all),
# then on Docker's default network (a claimed room has one). Docker only; nothing is published, no tunnel.
# Usage: pool/sway/test-image.sh IMAGE [RUNTIME]
#   IMAGE    the image pool/sway/Dockerfile built
#   RUNTIME  runc (default) or runsc
set -euo pipefail
IMAGE="${1:?IMAGE}"
RUNTIME="${2:-runc}"
HERE="$(cd "$(dirname "$0")" && pwd)"
CMD='["/usr/local/bin/desktop-supervisor"]'
NAMES=()
cleanup() { for name in "${NAMES[@]}"; do docker rm -f "$name" >/dev/null 2>&1 || true; done; }
trap cleanup EXIT
fail() { echo "FAIL: $*" >&2; exit 1; }

# The hotel matches ENTRYPOINT plus CMD against the allowlist: no ENTRYPOINT, and exactly this CMD.
got="$(docker image inspect "$IMAGE" --format '{{json .Config.Entrypoint}} {{json .Config.Cmd}}')"
[ "$got" = "null $CMD" ] || fail "start argv is $got, want null $CMD"
want="$(sha256sum "$HERE/desktop-supervisor" | cut -d' ' -f1)"
got="$(docker run --rm --runtime "$RUNTIME" --network none --entrypoint sha256sum "$IMAGE" /usr/local/bin/desktop-supervisor | cut -d' ' -f1)"
[ "$got" = "$want" ] || fail "desktop-supervisor in the image is $got, not this repository's $want"
echo "Start argv is $CMD with no ENTRYPOINT; desktop-supervisor is this repository's"

# A room shape like the hotel's (1 vCPU, 4 GiB), started by the image's own CMD.
start_room() { # name network
  NAMES+=("$1")
  docker run -d --runtime "$RUNTIME" --network "$2" --cpus 1 --memory 4g --name "$1" "$IMAGE" >/dev/null
}
# Readiness the way cathedral-sandbox's allowlist entry reads it: one docker exec of the probe argv
# (spec 2a's, exactly) every 100 ms, for at most 60 s.
wait_ready() {
  local name="$1" deadline=$(( SECONDS + 60 ))
  while [ "$SECONDS" -lt "$deadline" ]; do
    [ "$(docker inspect "$name" --format '{{.State.Running}}')" = true ] || break
    if docker exec "$name" sh -c 'grep -qx ready /run/desktop/state'; then return 0; fi
    sleep 0.1
  done
  docker logs "$name" >&2 || true
  fail "$name did not report ready within 60 s"
}
# Every listening TCP socket as host:port, from /proc/net/tcp and tcp6 (the image has no ss or netstat).
listeners() {
  docker exec "$1" python3 -c '
def rows(path, v6):
    try:
        lines = open(path).read().splitlines()[1:]
    except OSError:
        return []
    out = []
    for line in lines:
        f = line.split()
        if f[3] != "0A":  # LISTEN
            continue
        addr, port = f[1].split(":")
        if v6:
            host = {"0" * 32: "::", "0" * 24 + "01000000": "::1"}.get(addr, addr)
        else:
            host = ".".join(str(b) for b in bytes.fromhex(addr)[::-1])
        out.append(f"{host}:{int(port, 16)}")
    return out
print(" ".join(sorted(rows("/proc/net/tcp", False) + rows("/proc/net/tcp6", True))))'
}
loopback_only() { # name label
  local seen
  seen="$(listeners "$1")"
  echo "$2 listeners: $seen"
  case " $seen " in *" 127.0.0.1:6080 "*) ;; *) fail "no listener on 127.0.0.1:6080 ($2)" ;; esac
  case " $seen " in *" 127.0.0.1:5900 "*) ;; *) fail "no listener on 127.0.0.1:5900 ($2)" ;; esac
  for l in $seen; do
    case "$l" in 127.0.0.1:*|::1:*) ;; *) fail "listener beyond loopback: $l ($2)" ;; esac
  done
}
# Kill every process whose comm is $2 (the image has no pkill).
kill_comm() {
  docker exec "$1" python3 -c '
import os, signal, sys
for p in os.listdir("/proc"):
    try:
        if p.isdigit() and open(f"/proc/{p}/comm").read().strip() == sys.argv[1]:
            os.kill(int(p), signal.SIGKILL)
    except OSError:
        pass' "$2"
}

# 1. No network: ready by its own CMD, loopback only, no password, no tunnel, RFB over WebSocket on 6080.
name="pool-sway-$RANDOM"
start_room "$name" none
start=$SECONDS
wait_ready "$name"
echo "Sway pool desktop ready with no network in about $(( SECONDS - start )) s ($RUNTIME)"
loopback_only "$name" "pool, no network"

# wayvnc asks for no password (security type 1, None) and offers nothing else.
rfb="$(docker exec "$name" python3 -c '
import socket
s = socket.create_connection(("127.0.0.1", 5900), timeout=5)
banner = s.recv(12); s.sendall(banner)
n = s.recv(1)[0]; types = list(s.recv(n)) if n else []
print(banner.decode().strip(), "types", sorted(types))')"
case "$rfb" in "RFB 003.00"[0-9]" types [1]") ;; *) fail "VNC on 5900 said: $rfb (want RFB 003.00x types [1])" ;; esac
echo "VNC on 5900: $rfb"

# The port the hotel's port socket dials: a WebSocket upgrade on 127.0.0.1:6080 answers 101, and the first
# frame carries the RFB greeting.
ws="$(docker exec "$name" python3 -c '
import base64, os, socket
key = base64.b64encode(os.urandom(16)).decode()
s = socket.create_connection(("127.0.0.1", 6080), timeout=5)
s.sendall(("GET / HTTP/1.1\r\nHost: 127.0.0.1:6080\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
           "Sec-WebSocket-Key: " + key + "\r\nSec-WebSocket-Version: 13\r\nSec-WebSocket-Protocol: binary\r\n\r\n").encode())
data = b""
while b"\r\n\r\n" not in data:
    chunk = s.recv(4096)
    if not chunk:
        break
    data += chunk
head, _, rest = data.partition(b"\r\n\r\n")
status = head.split(b"\r\n", 1)[0].split(b" ")[1].decode()
while len(rest) < 2:
    rest += s.recv(4096)
n = rest[1] & 0x7F
while len(rest) < 2 + n:
    rest += s.recv(4096)
print(status, rest[2:2 + n][:11].decode(errors="replace"))')"
case "$ws" in "101 RFB 003.00"*) ;; *) fail "WebSocket on 6080 said: $ws (want 101 and an RFB greeting)" ;; esac
echo "WebSocket on 6080: $ws"

if docker exec "$name" python3 -c '
import os, sys
sys.exit(0 if any(p.isdigit() and open(f"/proc/{p}/comm").read().strip() == "cloudflared" for p in os.listdir("/proc")) else 1)'; then
  fail "cloudflared is running"
fi
for f in /work/desktop-url.txt /work/desktop.json /work/vnc-password; do
  if docker exec "$name" test -e "$f"; then fail "$f exists"; fi
done
echo 'Sway pool desktop listens on loopback only, with no VNC password, no tunnel and no link'

# 2. A desktop process that exits ends the container non-zero, so a pooled room whose desktop died is not
#    claimable.
kill_comm "$name" wayvnc
code="$(timeout 15 docker wait "$name")" || fail "the room kept running after wayvnc died"
[ "$code" != 0 ] || fail "the room exited 0 after wayvnc died"
echo "wayvnc killed: room exited with $code"

# 3. A stop (SIGTERM) ends the room cleanly and quickly.
name="pool-sway-stop-$RANDOM"
start_room "$name" none
wait_ready "$name"
t0=$SECONDS
docker stop -t 10 "$name" >/dev/null
code="$(docker inspect "$name" --format '{{.State.ExitCode}}')"
[ "$code" = 0 ] || fail "a stop exited $code"
[ $(( SECONDS - t0 )) -lt 8 ] || fail "a stop took $(( SECONDS - t0 )) s"
echo "docker stop: exit 0 in about $(( SECONDS - t0 )) s"

# 4. On Docker's default network (a claimed room has a network): still loopback only.
name="pool-sway-net-$RANDOM"
start_room "$name" bridge
wait_ready "$name"
loopback_only "$name" "pool, default network"
echo "Sway pool variant checks passed ($RUNTIME)"
