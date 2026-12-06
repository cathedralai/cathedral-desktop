#!/bin/bash
# desktop-link (spec 8.2) in a disposable pool room, with NO network, under runc or runsc.
# The pool room is started by its own CMD (display :1, viewer on 6080 with VNC type None). desktop-link is run
# the way the API runs it: flock ... sh -c "<script text>" <sandbox_id>.
# Usage: pool/test-desktop-link.sh POOL [RUNTIME]     POOL: the image pool/Dockerfile built
# shellcheck disable=SC2046,SC2016,SC2015  # word splitting of pid lists is intended; sh -c bodies run in the room
set -euo pipefail
POOL="${1:?POOL}"
RUNTIME="${2:-runc}"
HERE="$(cd "$(dirname "$0")" && pwd)"
ID="sbx-ci-$RANDOM"
STUB_URL="https://ci-stub-link.trycloudflare.com"
name="pool-link-$RANDOM"
cleanup() { docker rm -f "$name" >/dev/null 2>&1 || true; }
trap cleanup EXIT
fail() { echo "FAIL $*" >&2; exit 1; }
ok() { echo "ok   $*"; }
x() { docker exec "$name" "$@"; }

docker run -d --runtime "$RUNTIME" --network none --name "$name" "$POOL" >/dev/null
deadline=$(( SECONDS + 60 ))
until x sh -c 'grep -qx ready /run/desktop/state' 2>/dev/null; do
  [ "$SECONDS" -lt "$deadline" ] || { docker logs "$name" >&2; fail "pool room not ready in 60 s"; }
  sleep 0.2
done
ok "pool room ready ($RUNTIME)"

# The API's invocation, with the script text from this repository. $1 is extra env for PATH.
link() {
  docker exec -i -e DESKTOP_TUNNEL_WAIT="${WAIT:-6}" -e "PATH=${LINKPATH:-/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin}" "$name" \
    flock -o -w 150 /run/cathedral-desktop-start.lock sh -c "$(cat "$HERE/desktop-link")" "$ID"
}
# Start time of a pid, so "the same process" survives pid reuse.
pstate() { x sh -c 'for p in "$@"; do printf "%s " "$p"; sed "s/.*) //" /proc/$p/stat | cut -d" " -f1,20; done' sh "$@"; }
display_pids() { x sh -c 'pgrep -x Xtigervnc; pgrep -x openbox; pgrep -x tint2; ps -eo pid,args | grep "[w]ebsockify.*6080" | sed "s/^ *//" | cut -d" " -f1'; }
rfb() { x python3 -c '
import socket, sys
s = socket.create_connection(("127.0.0.1", int(sys.argv[1])), timeout=5)
banner = s.recv(12); s.sendall(banner)
n = s.recv(1)[0]; types = list(s.recv(n)) if n else []
print(banner.decode().strip(), "types", sorted(types))' "$1"; }
link_procs() { x sh -c 'ps -eo args | grep -E "^(x11vnc .*-rfbport 5902|.*[w]ebsockify .*127.0.0.1:6081|.*cloudflared tunnel|sleep 100000)" | grep -v grep || true'; }

before_display="$(pstate $(display_pids))"
before_mouse="$(x env DISPLAY=:1 xdotool getmouselocation)"
code6080="$(x curl -s -o /dev/null -m 10 -w '%{http_code}' http://127.0.0.1:6080/)"
[ "$code6080" = 200 ] || fail "viewer on 6080 answered $code6080 before the link"

# 1. No tunnel (network off, real cloudflared): fails closed and leaves nothing behind.
set +e
out="$(link 2>&1)"; rc=$?
set -e
[ "$rc" -ne 0 ] || fail "desktop-link exited 0 with no tunnel"
for f in /work/desktop.json /work/desktop-url.txt; do
  if x test -e "$f"; then fail "$f exists after a failed link"; fi
done
[ -z "$(link_procs)" ] || fail "link processes left after a failed link: $(link_procs)"
if x sh -c 'cat /proc/net/tcp /proc/net/tcp6' | awk '$4 == "0A" {print $2}' | grep -Eiq ':(170E|17C1)$'; then fail "5902 or 6081 still listening after a failed link"; fi
ok "no tunnel: exit $rc, no link files, no leftover processes (${out:-no output})"

# 2. Stub cloudflared that prints a trycloudflare link: exit 0, files, auth, listeners.
x sh -c "mkdir -p /opt/ci-stub && printf '%s\n' '#!/bin/sh' 'echo \"INF |  $STUB_URL  |\" >&2' 'exec sleep 100000' > /opt/ci-stub/cloudflared && chmod 755 /opt/ci-stub/cloudflared"
LINKPATH="/opt/ci-stub:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
export LINKPATH
set +e
out="$(link 2>&1)"; rc=$?
set -e
[ "$rc" -eq 0 ] || { echo "$out" >&2; fail "desktop-link exit $rc with a stub tunnel"; }
pw="$(x cat /work/vnc-password)"
[ "${#pw}" -eq 12 ] || fail "room password is not 12 characters"
case "$out" in *"$pw"*|*ci-stub-link*) fail "desktop-link printed the password or the link" ;; esac
[ "$(x stat -c %a /work/vnc-password)" = 600 ] || fail "vnc-password is not 0600"
python3 - "$ID" "$pw" "$STUB_URL" "$(x cat /work/desktop.json)" "$(x cat /work/desktop-url.txt)" <<'PY'
import json, re, sys
room, pw, base, raw, urlfile = sys.argv[1:6]
d = json.loads(raw)
assert list(d) == ["url", "room", "display", "server", "started_at"], list(d)
assert all(isinstance(v, str) for v in d.values()), d
assert d["room"] == room and d["display"] == "1280x800" and d["server"] == "tigervnc", d
assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", d["started_at"]), d["started_at"]
assert re.match(r"^https://[a-z0-9-]+\.trycloudflare\.com/#p=", d["url"]), d["url"]
assert d["url"] == f"{base}/#p={pw}&room={room}" == urlfile, "url"
PY
[ "$(x tail -c 1 /work/desktop-url.txt | od -An -c | tr -d ' ')" = '\n' ] || fail "desktop-url.txt has no trailing newline"
[ "$(x sh -c 'wc -l < /work/desktop.json')" -eq 1 ] || fail "desktop.json is not one line"
ok "stub tunnel: exit 0, desktop.json has the five keys in desktop-up's order, url equals desktop-url.txt"

[ "$(rfb 5902)" = "RFB 003.008 types [2]" ] || fail "5902 does not offer VNC password only: $(rfb 5902)"
[ "$(rfb 5901)" = "RFB 003.008 types [1]" ] || fail "5901 changed: $(rfb 5901)"
ok "5902 offers VNC password only; 5901 still offers None"
[ "$(x curl -s -o /dev/null -m 10 -w '%{http_code}' http://127.0.0.1:6081/)" = 200 ] || fail "6081 is not 200"
[ "$(x curl -s -o /dev/null -m 10 -w '%{http_code}' http://127.0.0.1:6080/)" = 200 ] || fail "6080 is not 200"
up="$(x curl -s -m 5 -o /dev/null -w '%{http_code}' -H 'Connection: Upgrade' -H 'Upgrade: websocket' -H 'Sec-WebSocket-Version: 13' -H 'Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==' http://127.0.0.1:6081/websockify || true)"
case "$up" in 101|000) ;; *) fail "/websockify on 6081 answered $up" ;; esac
ok "6081 serves the page (200) and /websockify upgrades; 6080 still 200"
x python3 -c '
import sys
bad = []
for path, v6 in (("/proc/net/tcp", False), ("/proc/net/tcp6", True)):
    try: lines = open(path).read().splitlines()[1:]
    except OSError: continue
    for line in lines:
        f = line.split()
        if f[3] != "0A": continue
        addr = f[1].split(":")[0]
        if addr not in ("0100007F", "0" * 24 + "01000000"): bad.append(f[1])
sys.exit(1 if bad else 0)' || fail "a listener beyond loopback"
ok "every listener is loopback"

# 3. The display and the console viewer were not touched.
[ "$(pstate $(display_pids))" = "$before_display" ] || fail "display or viewer processes changed"
[ "$(x cat /run/desktop/state)" = ready ] || fail "state is not ready"
x env DISPLAY=:1 xdotool mousemove 123 234
case "$(x env DISPLAY=:1 xdotool getmouselocation)" in *"x:123 y:234"*) ;; *) fail "xdotool does not move the pointer" ;; esac
x env DISPLAY=:1 xhost >/dev/null || fail "xhost fails"
png="$(mktemp)"
x shot --b64 | tr -d '\n' | base64 -d > "$png" || fail "shot --b64 failed"
[ "$(head -c 8 "$png" | od -An -tx1 | tr -d ' \n')" = 89504e470d0a1a0a ] || fail "shot --b64 is not a PNG"
rm -f "$png"
ok "display and viewer processes unchanged (was: $before_mouse); xdotool, xhost, shot work"

# 4. Run twice: the same processes, no second x11vnc, websockify or tunnel; same password.
procs1="$(link_procs)"; pids1="$(x sh -c 'cat /run/desktop/link-*.pid')"
set +e; link >/dev/null 2>&1; rc=$?; set -e
[ "$rc" -eq 0 ] || fail "second run exit $rc"
[ "$(x sh -c 'cat /run/desktop/link-*.pid')" = "$pids1" ] || fail "a second run changed the link processes"
[ "$(link_procs)" = "$procs1" ] || fail "a second run added a process"
[ "$(x cat /work/vnc-password)" = "$pw" ] || fail "password changed on the second run"
[ "$(x python3 -c 'import json; print(json.load(open("/work/desktop.json"))["room"])')" = "$ID" ] || fail "second run desktop.json"
ok "second run: same processes, same password, link files rewritten"

# 5. Tunnel dies: the watcher removes both files; a later run brings the link back.
x pkill -f 'sleep 100000'
for _ in $(seq 1 20); do x test -e /work/desktop.json || break; sleep 0.5; done
if x test -e /work/desktop.json || x test -e /work/desktop-url.txt; then fail "link files stayed after the tunnel ended"; fi
ok "tunnel ended: the watcher removed both files"
set +e; link >/dev/null 2>&1; rc=$?; set -e
[ "$rc" -eq 0 ] && x test -s /work/desktop.json || fail "link did not come back (exit $rc)"
[ "$(pstate $(display_pids))" = "$before_display" ] || fail "display or viewer changed on the third run"
ok "third run after the tunnel ended: link back, display untouched"
echo "desktop-link checks passed ($RUNTIME)"
