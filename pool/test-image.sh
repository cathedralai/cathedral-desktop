#!/bin/bash
# The pool variant (AB#894) in disposable containers. First with no network at all, which is what a pooled
# room has before its claim (deny_all). Then on Docker's default network beside the live desktop, listing
# listeners with ss. Docker only; nothing is published, no tunnel.
# Usage: pool/test-image.sh BASE POOL DEFAULT [RUNTIME]
#   BASE     the live desktop pool/Dockerfile names by digest (the ss control)
#   POOL     the image pool/Dockerfile built
#   DEFAULT  an image built from the root Dockerfile, to show desktop-up's default bind is unchanged
#   RUNTIME  runc (default) or runsc
set -euo pipefail
BASE="${1:?BASE}"
POOL="${2:?POOL}"
DEFAULT="${3:?DEFAULT}"
RUNTIME="${4:-runc}"
HERE="$(cd "$(dirname "$0")" && pwd)"
NAMES=()
cleanup() { for name in "${NAMES[@]}"; do docker rm -f "$name" >/dev/null 2>&1 || true; done; }
trap cleanup EXIT

# The base's layers plus exactly one, the same config but CMD, and no ENTRYPOINT: the hotel matches
# ENTRYPOINT plus CMD against the allowlist, so the argv is exactly this CMD.
python3 - "$(docker image inspect "$BASE")" "$(docker image inspect "$POOL")" <<'PY'
import json, sys
base, pool = (json.loads(arg)[0] for arg in sys.argv[1:3])
layers = base["RootFS"]["Layers"]
assert pool["RootFS"]["Layers"][:-1] == layers and len(pool["RootFS"]["Layers"]) == len(layers) + 1, "layers"
assert base["Config"]["Cmd"] == ["desktop-up", "--tunnel", "--foreground"], base["Config"]["Cmd"]
want = ["desktop-up", "--foreground", "--vnc-auth", "none", "--web-listen", "127.0.0.1"]
assert pool["Config"]["Cmd"] == want, pool["Config"]["Cmd"]
assert not pool["Config"].get("Entrypoint"), pool["Config"].get("Entrypoint")
for key in ("Env", "Entrypoint", "WorkingDir", "User", "Labels", "ExposedPorts", "Volumes", "StopSignal"):
    assert base["Config"].get(key) == pool["Config"].get(key), (key, base["Config"].get(key), pool["Config"].get(key))
PY
want="$(sha256sum "$HERE/../desktop/desktop-up" | cut -d' ' -f1)"
got="$(docker run --rm --runtime "$RUNTIME" --network none --entrypoint sha256sum "$POOL" /usr/local/bin/desktop-up | cut -d' ' -f1)"
[ "$got" = "$want" ] || { echo "desktop-up in the pool image is $got, not this repository's $want" >&2; exit 1; }
echo 'Pool image is the base plus one layer (desktop-up) and its CMD'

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
  echo "$name did not report ready within 60 s" >&2
  return 1
}

# Every listening TCP socket as host:port, from /proc/net/tcp and tcp6.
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

# The pool image by its own CMD, with no network.
name="pool-desktop-$RANDOM"
NAMES+=("$name")
docker run -d --runtime "$RUNTIME" --network none --name "$name" "$POOL" >/dev/null
start=$SECONDS
wait_ready "$name"
echo "Pool desktop ready with no network in about $(( SECONDS - start )) s ($RUNTIME)"

# Nothing listens beyond loopback: the page on 127.0.0.1:6080, VNC on loopback 5901.
seen="$(listeners "$name")"
echo "pool listeners: $seen"
case " $seen " in *" 127.0.0.1:6080 "*) ;; *) echo "no listener on 127.0.0.1:6080" >&2; exit 1 ;; esac
case " $seen " in *" 127.0.0.1:5901 "*|*" ::1:5901 "*) ;; *) echo "no loopback listener on 5901" >&2; exit 1 ;; esac
for l in $seen; do
  case "$l" in 127.0.0.1:*|::1:*) ;; *) echo "listener beyond loopback: $l" >&2; exit 1 ;; esac
done

# The VNC server asks for no password (security type 1, None) and offers nothing else.
rfb="$(docker exec "$name" python3 -c '
import socket
s = socket.create_connection(("127.0.0.1", 5901), timeout=5)
banner = s.recv(12); s.sendall(banner)
n = s.recv(1)[0]; types = list(s.recv(n)) if n else []
print(banner.decode().strip(), "types", sorted(types))')"
[ "$rfb" = "RFB 003.008 types [1]" ] || { echo "VNC on 5901 said: $rfb (want RFB 003.008 types [1])" >&2; exit 1; }
test "$(docker exec "$name" curl -s -o /dev/null -m 10 -w '%{http_code}' http://127.0.0.1:6080/)" = 200
# No tunnel, no link files and no room password.
if docker exec "$name" pgrep -x cloudflared >/dev/null; then echo "cloudflared is running" >&2; exit 1; fi
for f in /work/desktop-url.txt /work/desktop.json /work/vnc-password; do
  if docker exec "$name" test -e "$f"; then echo "$f exists" >&2; exit 1; fi
done
echo 'Pool desktop listens on loopback only, with no VNC password, no tunnel and no link'

# A desktop process that exits ends the container, so a pooled room whose desktop died is not claimable.
docker exec "$name" pkill -x Xtigervnc
test "$(timeout 15 docker wait "$name")" = 1

# Without --web-listen, desktop-up binds the page on every address, as before (and as the live image does).
name="default-desktop-$RANDOM"
NAMES+=("$name")
docker run -d --runtime "$RUNTIME" --network none --name "$name" "$DEFAULT" desktop-up --foreground >/dev/null
wait_ready "$name"
seen="$(listeners "$name")"
echo "default listeners: $seen"
case " $seen " in *" 0.0.0.0:6080 "*) ;; *) echo "the default bind changed: no 0.0.0.0:6080" >&2; exit 1 ;; esac

# ss -ltnp in a running room, on Docker's default network (a claimed room has a network too). The image has
# no ss and no netstat (procps only, no iproute2 or net-tools), so after ready each test container gets
# iproute2 from Debian. Only these throwaway containers change; the images do not.
ss_listening() {
  local name="$1"
  docker exec "$name" sh -c 'command -v ss >/dev/null || { apt-get update -qq >/dev/null &&
    DEBIAN_FRONTEND=noninteractive apt-get install -y -qq --no-install-recommends iproute2 >/dev/null; }'
  echo "--- $2: ss -ltnp"
  docker exec "$name" ss -ltnp
  echo "--- $2: websockify from ps"
  docker exec "$name" sh -c 'ps -eo pid,args | grep "[w]ebsockify"'
}
# Every listening address that is not loopback, from ss.
beyond_loopback() {
  docker exec "$1" ss -Hltn | awk '{print $4}' | while read -r addr; do
    case "${addr%:*}" in 127.0.0.1|127.0.0.1%*|'[::1]'|'[::1]%'*) ;; *) echo "$addr" ;; esac
  done
}

# The pool image by its own CMD: every listener must be loopback, and the page and VNC must be there.
name="pool-ss-$RANDOM"
NAMES+=("$name")
docker run -d --runtime "$RUNTIME" --name "$name" "$POOL" >/dev/null
wait_ready "$name"
ss_listening "$name" "pool ($RUNTIME, its own CMD)"
local_addrs="$(docker exec "$name" ss -Hltn | awk '{print $4}' | tr '\n' ' ')"
case " $local_addrs " in *" 127.0.0.1:6080 "*) ;; *) echo "ss shows no 127.0.0.1:6080 in the pool room" >&2; exit 1 ;; esac
case " $local_addrs " in *" 127.0.0.1:5901 "*|*" [::1]:5901 "*) ;; *) echo "ss shows no loopback 5901 in the pool room" >&2; exit 1 ;; esac
wide="$(beyond_loopback "$name")"
if [ -n "$wide" ]; then echo "the pool room listens beyond loopback: $wide" >&2; exit 1; fi
echo "Pool room (ss): every listener is 127.0.0.1 or ::1"

# Control: the live desktop by digest, started the same way but without --tunnel (its CMD's tunnel would
# open a public quick-tunnel link from CI; the websockify launch line does not depend on it). It binds
# 0.0.0.0:6080, so this is what the check above catches. Printed, not failed on.
name="live-ss-$RANDOM"
NAMES+=("$name")
docker run -d --runtime "$RUNTIME" --name "$name" "$BASE" desktop-up --foreground >/dev/null
wait_ready "$name"
ss_listening "$name" "live control ($RUNTIME, desktop-up --foreground)"
wide="$(beyond_loopback "$name" | tr '\n' ' ')"
if [ -n "$wide" ]; then
  echo "Control: the pool check would fail on the live desktop, which listens beyond loopback on: $wide"
else
  echo "::warning::the live control showed no listener beyond loopback, so it did not show the check failing"
fi
echo "Pool variant checks passed ($RUNTIME)"
