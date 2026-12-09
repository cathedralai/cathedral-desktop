#!/bin/bash
# Smoke test for the X11 + cua-driver canary image in a disposable container.
# Verifies the existing X11 pool contract (ready state, loopback listeners, DISPLAY=:1,
# xdotool, scrot) alongside cua-driver X11 screenshot, window list, and AT-SPI2 health.
# Safe under gVisor (runsc) without /dev/uinput.
#
# Usage: canary/x11-cua/smoke-x11-cua.sh IMAGE [RUNTIME]
#   IMAGE    built canary image tag or digest
#   RUNTIME  runc (default) or runsc
set -euo pipefail

IMAGE="${1:?IMAGE}"
RUNTIME="${2:-runc}"
EXPECTED_CMD='["desktop-up","--foreground","--vnc-auth","none","--web-listen","127.0.0.1"]'
NAME="canary-x11-cua-${RANDOM}-$$"

cleanup() {
  docker rm -f "$NAME" >/dev/null 2>&1 || true
}
trap cleanup EXIT

fail() {
  echo "FAIL: $*" >&2
  exit 1
}

# 1. Verify image ENTRYPOINT/CMD contract matches the X11 pool image.
got_cfg="$(docker image inspect "$IMAGE" --format '{{json .Config.Entrypoint}} {{json .Config.Cmd}}')"
[ "$got_cfg" = "null $EXPECTED_CMD" ] || fail "start argv is $got_cfg, want null $EXPECTED_CMD"
echo "OK: image CMD matches X11 pool contract with no ENTRYPOINT"

# 2. Boot with no network (deny_all pooled start) under the requested runtime.
docker run -d --runtime "$RUNTIME" --network none --name "$NAME" "$IMAGE" >/dev/null

wait_ready() {
  local deadline=$(( SECONDS + 60 ))
  while [ "$SECONDS" -lt "$deadline" ]; do
    [ "$(docker inspect "$NAME" --format '{{.State.Running}}')" = true ] || break
    if docker exec "$NAME" sh -c 'grep -qx ready /run/desktop/state'; then
      return 0
    fi
    sleep 0.1
  done
  docker logs "$NAME" >&2 || true
  fail "$NAME did not report /run/desktop/state == ready within 60 s"
}

t0=$SECONDS
wait_ready
echo "OK: /run/desktop/state == ready in $(( SECONDS - t0 ))s ($RUNTIME)"

# 3. Verify loopback-only listeners (127.0.0.1:6080 and loopback 5901) and no cloudflared.
listeners="$(docker exec "$NAME" python3 -c '
def rows(path, v6):
    try:
        lines = open(path).read().splitlines()[1:]
    except OSError:
        return []
    out = []
    for line in lines:
        f = line.split()
        if f[3] != "0A":
            continue
        addr, port = f[1].split(":")
        if v6:
            host = {"0" * 32: "::", "0" * 24 + "01000000": "::1"}.get(addr, addr)
        else:
            host = ".".join(str(b) for b in bytes.fromhex(addr)[::-1])
        out.append(f"{host}:{int(port, 16)}")
    return out
print(" ".join(sorted(rows("/proc/net/tcp", False) + rows("/proc/net/tcp6", True))))
')"
echo "listeners: $listeners"
case " $listeners " in *" 127.0.0.1:6080 "*) ;; *) fail "no listener on 127.0.0.1:6080" ;; esac
case " $listeners " in *" 127.0.0.1:5901 "*|*" ::1:5901 "*) ;; *) fail "no loopback listener on 5901" ;; esac
for l in $listeners; do
  case "$l" in 127.0.0.1:*|::1:*) ;; *) fail "listener beyond loopback: $l" ;; esac
done
if docker exec "$NAME" pgrep -x cloudflared >/dev/null 2>&1; then
  fail "cloudflared is running"
fi
echo "OK: loopback-only 6080/5901 and no cloudflared"

# 4. Verify DISPLAY=:1, xdotool, and scrot remain working.
docker exec "$NAME" sh -eu -c '
  export DISPLAY=:1
  xdpyinfo >/dev/null
  geom="$(xdotool getdisplaygeometry)"
  [ -n "$geom" ]
  rm -f /tmp/smoke-scrot.png
  scrot /tmp/smoke-scrot.png
  python3 -c "
data = open(\"/tmp/smoke-scrot.png\", \"rb\").read(8)
assert data == b\"\\x89PNG\\r\\n\\x1a\\n\", f\"unexpected header: {data!r}\"
"
  rm -f /tmp/smoke-scrot.png
  echo "OK: DISPLAY=:1 intact (geometry: $geom), xdotool and scrot work"
'

# 5. Verify cua-driver --version.
version="$(docker exec "$NAME" env DO_NOT_TRACK=1 CUA_TELEMETRY=0 cua-driver --version)"
[ -n "$version" ] || fail "cua-driver --version returned empty output"
echo "OK: $version"

# 6. Verify cua-driver X11 screenshot, window list, and AT-SPI2 health under dbus-run-session.
# Avoids /dev/uinput so this check runs cleanly under gVisor (runsc).
docker exec "$NAME" env \
  DISPLAY=:1 \
  DO_NOT_TRACK=1 \
  CUA_TELEMETRY=0 \
  GTK_MODULES=gail:atk-bridge \
  NO_AT_BRIDGE=0 \
  dbus-run-session -- bash -euo pipefail -c '
    SOCK="/tmp/cua-smoke.sock"
    SHOT="/tmp/cua-smoke.png"
    AT_SPI_PID=""
    DAEMON_PID=""

    cleanup_inner() {
      cua-driver stop --socket "$SOCK" >/dev/null 2>&1 || true
      if [ -n "$DAEMON_PID" ]; then kill "$DAEMON_PID" 2>/dev/null || true; fi
      if [ -n "$AT_SPI_PID" ]; then kill "$AT_SPI_PID" 2>/dev/null || true; fi
      rm -f "$SOCK" "$SHOT"
    }
    trap cleanup_inner EXIT

    if [ -x /usr/libexec/at-spi-bus-launcher ]; then
      /usr/libexec/at-spi-bus-launcher --launch-immediately >/tmp/at-spi.log 2>&1 &
      AT_SPI_PID="$!"
      for _ in $(seq 1 40); do
        if gdbus call --session --dest org.a11y.Bus --object-path /org/a11y/bus --method org.a11y.Bus.GetAddress >/dev/null 2>&1; then
          break
        fi
        sleep 0.1
      done
    fi

    a11y_addr="$(gdbus call --session --dest org.a11y.Bus --object-path /org/a11y/bus --method org.a11y.Bus.GetAddress)"
    echo "OK: AT-SPI2 bus address: $a11y_addr"

    doctor_json="$(cua-driver doctor --json)"
    python3 - "$doctor_json" <<PY
import json, sys
doc = json.loads(sys.argv[1])
assert doc.get("ok") is True, f"doctor not ok: {doc}"
by_label = {p["label"]: p for p in doc.get("probes", [])}
assert by_label.get("display server", {}).get("status") == "ok", f"display probe: {by_label}"
assert by_label.get("AT-SPI", {}).get("status") == "ok", f"AT-SPI probe: {by_label}"
print("OK: cua-driver doctor reports display server and AT-SPI ok")
PY

    cua-driver serve \
      --socket "$SOCK" \
      --no-overlay \
      --permission-mode unrestricted \
      --dangerously-bypass-approvals >/tmp/cua-serve.log 2>&1 &
    DAEMON_PID="$!"

    ready=0
    for _ in $(seq 1 60); do
      if cua-driver status --socket "$SOCK" >/dev/null 2>&1; then
        ready=1
        break
      fi
      kill -0 "$DAEMON_PID" 2>/dev/null || { cat /tmp/cua-serve.log >&2; exit 1; }
      sleep 0.1
    done
    [ "$ready" = 1 ] || { cat /tmp/cua-serve.log >&2; echo "cua-driver serve did not become ready" >&2; exit 1; }

    windows_json="$(cua-driver call list_windows "{}" --socket "$SOCK")"
    python3 - "$windows_json" <<PY
import json, sys
res = json.loads(sys.argv[1])
assert not res.get("isError"), f"list_windows failed: {res}"
print("OK: cua-driver list_windows returned valid response")
PY

    shot_json="$(cua-driver call get_desktop_state "{}" --socket "$SOCK" --screenshot-out-file "$SHOT")"
    python3 - "$shot_json" "$SHOT" <<PY
import json, os, sys
res = json.loads(sys.argv[1])
assert not res.get("isError"), f"get_desktop_state failed: {res}"
path = sys.argv[2]
assert os.path.isfile(path) and os.path.getsize(path) > 0, f"missing screenshot: {path}"
head = open(path, "rb").read(8)
assert head == b"\x89PNG\r\n\x1a\n", f"not a PNG: {head!r}"
print(f"OK: cua-driver get_desktop_state wrote valid PNG ({os.path.getsize(path)} bytes)")
PY
  '

echo "All X11 + cua-driver canary smoke checks passed ($RUNTIME)"
