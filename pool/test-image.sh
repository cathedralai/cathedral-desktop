#!/bin/bash
# The pool variant (AB#894) in disposable containers with no network at all, which is what a pooled room
# has before its claim (deny_all). Docker only; no published image, no tunnel.
# Usage: pool/test-image.sh BASE_IMAGE POOL_IMAGE [RUNTIME]. RUNTIME is runc (default) or runsc.
set -euo pipefail
BASE="${1:?BASE_IMAGE}"
POOL="${2:?POOL_IMAGE}"
RUNTIME="${3:-runc}"
NAMES=()
cleanup() { for name in "${NAMES[@]}"; do docker rm -f "$name" >/dev/null 2>&1 || true; done; }
trap cleanup EXIT

# Same layers, the base keeps its tunnel CMD, and the pool image differs only in CMD. No ENTRYPOINT: the
# hotel matches ENTRYPOINT plus CMD against the allowlist, so the argv is exactly this CMD.
python3 - "$(docker image inspect "$BASE")" "$(docker image inspect "$POOL")" <<'PY'
import json, sys
base, pool = (json.loads(arg)[0] for arg in sys.argv[1:3])
assert base["RootFS"]["Layers"] == pool["RootFS"]["Layers"], "layers differ"
assert base["Config"]["Cmd"] == ["desktop-up", "--tunnel", "--foreground"], base["Config"]["Cmd"]
assert pool["Config"]["Cmd"] == ["desktop-up", "--foreground", "--vnc-auth", "none"], pool["Config"]["Cmd"]
assert not pool["Config"].get("Entrypoint"), pool["Config"].get("Entrypoint")
for key in ("Env", "Entrypoint", "WorkingDir", "User", "Labels", "ExposedPorts", "Volumes", "StopSignal"):
    assert base["Config"].get(key) == pool["Config"].get(key), (key, base["Config"].get(key), pool["Config"].get(key))
PY
echo 'Pool image is the base with only CMD changed'

# Its own CMD with no network. Readiness is read the way cathedral-sandbox's allowlist entry reads it: one
# docker exec of the probe argv (spec 2a's, exactly) every 100 ms.
name="pool-desktop-$RANDOM"
NAMES+=("$name")
docker run -d --runtime "$RUNTIME" --network none --name "$name" "$POOL" >/dev/null
start=$SECONDS
ready=0
for _ in $(seq 1 300); do
  [ "$(docker inspect "$name" --format '{{.State.Running}}')" = true ] || break
  if docker exec "$name" sh -c 'grep -qx ready /run/desktop/state'; then ready=1; break; fi
  sleep 0.1
done
if [ "$ready" != 1 ]; then docker logs "$name" >&2 || true; echo "pool desktop did not report ready" >&2; exit 1; fi
echo "Pool desktop ready with no network in about $(( SECONDS - start )) s ($RUNTIME)"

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
echo 'Pool desktop has no VNC password, no tunnel and no link'

# A desktop process that exits ends the container, so a pooled room whose desktop died is not claimable.
docker exec "$name" pkill -x Xtigervnc
test "$(timeout 15 docker wait "$name")" = 1
echo "Pool variant checks passed ($RUNTIME)"
