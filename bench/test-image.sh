#!/bin/bash
# CI smoke test of the M-S bench image (bench/sway) under one runtime, with networking off, the way a
# sealed room starts it: `docker run <image> /usr/local/bin/desktop-supervisor` (the hotel's entrypoint argv).
#   bash bench/test-image.sh IMAGE runc|runsc OUT_DIR
# Checks the spec 2a contract and the probe, and keeps each probe's JSON in OUT_DIR. The times are
# runner numbers: they show the image starts and Chromium is usable, nothing about a hotel.
set -euo pipefail
IMAGE=${1:?image}
RUNTIME=${2:?runc or runsc}
OUT=${3:?out dir}
mkdir -p "$OUT"
RT_ARGS=()
[ "$RUNTIME" = runsc ] && RT_ARGS=(--runtime runsc)
C=bench-sut-$RUNTIME
fail() { echo "FAIL: $*" >&2; docker logs "$C" 2>&1 | tail -40 >&2 || true; exit 1; }
now() { date +%s.%N; }
elapsed_ms() { awk -v a="$1" -v b="$2" 'BEGIN{printf "%.0f", (b-a)*1000}'; }

start_room() { # name: a 1x4 room shape, no network, as the hotel runs a deny_all room before egress
  docker rm -f "$1" >/dev/null 2>&1 || true
  docker run -d --name "$1" "${RT_ARGS[@]}" --network none --cpus 1 --memory 4g \
    "$IMAGE" /usr/local/bin/desktop-supervisor >/dev/null
}
wait_ready() { # name
  for _ in $(seq 1 300); do
    [ "$(docker exec "$1" cat /run/desktop/state 2>/dev/null)" = ready ] && return 0
    [ "$(docker inspect -f '{{.State.Running}}' "$1")" = true ] || return 1
    sleep 0.2
  done
  return 1
}
probe() { # name file args...: run the in-room probe, keep its JSON, fail on a failed check
  local name=$1 file=$2; shift 2
  docker exec "$name" desktop-bench "$@" > "$OUT/$file.json" || { cat "$OUT/$file.json" >&2; fail "desktop-bench $*"; }
  cat "$OUT/$file.json"
}
jget() { python3 -c 'import json,sys; d=json.load(open(sys.argv[1])); print(d.get(sys.argv[2]))' "$OUT/$1.json" "$2"; }

# 1. Cold start: host time from docker run to a painted desktop (first-frame returns once painted), three times.
for i in 1 2 3; do
  t0=$(now)
  start_room "$C-cold$i"
  docker exec "$C-cold$i" desktop-bench first-frame --timeout 60 > "$OUT/cold$i.json" || { cat "$OUT/cold$i.json"; fail "first frame, cold run $i"; }
  t1=$(now)
  echo "cold run $i: docker run to painted desktop $(elapsed_ms "$t0" "$t1") ms; $(cat "$OUT/cold$i.json")"
  python3 -c 'import json,sys; d=json.load(open(sys.argv[1])); sys.exit(0 if d.get("painted",{}).get("ok") else 1)' "$OUT/cold$i.json" \
    || fail "the desktop never painted, cold run $i"
  echo "$(elapsed_ms "$t0" "$t1")" > "$OUT/cold$i.host_ms"
  docker rm -f "$C-cold$i" >/dev/null
done

# 2. The contract and the probe, on one room.
start_room "$C"
wait_ready "$C" || fail "the supervisor never wrote ready"
probe "$C" state state
docker exec "$C" sh -c 'command -v python3' >/dev/null || fail "python3 is not on PATH"
# Every listener on the VNC port (5900, 170C) and the WebSocket port (6080, 17C0) is on 127.0.0.1
# (0100007F in /proc/net/tcp); none on another address.
docker exec "$C" python3 -c '
import sys
rows = [l.split() for l in open("/proc/net/tcp").read().splitlines()[1:]]
ok = True
for port in ("170C", "17C0"):
    got = [r[1] for r in rows if r[3] == "0A" and r[1].endswith(":" + port)]
    print("listeners on", int(port, 16), got)
    ok = ok and bool(got) and all(a == "0100007F:" + port for a in got)
sys.exit(0 if ok else 1)' || fail "wayvnc or websockify is not on 127.0.0.1 only"
probe "$C" ws-dial ws-dial
probe "$C" first-frame first-frame
probe "$C" pixels pixels
# The hotel's port socket dials the guest with `docker exec -i <room> python3 -c <relay>` and needs the guest's
# 101 (cathedral/guest_port_ws.py). Time the same shape: docker exec, a python3 start, a WebSocket upgrade on
# 127.0.0.1:6080 to the 101 and the RFB greeting frame. Runner numbers; the hotel's own is bench step 1.
for i in 1 2 3 4 5; do
  t0=$(now)
  docker exec -i "$C" desktop-bench ws-dial > "$OUT/ws-exec$i.json" || { cat "$OUT/ws-exec$i.json"; fail "docker exec ws-dial"; }
  t1=$(now)
  echo "exec + upgrade to 101 $i: $(elapsed_ms "$t0" "$t1") ms (in room: 101 at $(jget "ws-exec$i" upgrade_ms) ms)" | tee -a "$OUT/dial.txt"
done
probe "$C" chromium chromium
sleep 5  # Chromium's own start-up work settles
probe "$C" load-scroll load --mode scroll --seconds 10
probe "$C" load-drag load --mode drag --seconds 10
probe "$C" mem mem

# 3. Killing Sway ends the room with a non-zero exit (the supervisor stops the rest).
docker exec "$C" python3 -c '
import os, signal
for p in os.listdir("/proc"):
    if p.isdigit() and open(f"/proc/{p}/comm").read().strip() == "sway":
        os.kill(int(p), signal.SIGKILL)'
for _ in $(seq 1 100); do
  [ "$(docker inspect -f '{{.State.Running}}' "$C")" = false ] && break
  sleep 0.1
done
[ "$(docker inspect -f '{{.State.Running}}' "$C")" = false ] || fail "the room kept running after Sway died"
code=$(docker inspect -f '{{.State.ExitCode}}' "$C")
[ "$code" != 0 ] || fail "the room exited 0 after Sway died"
echo "sway killed: room exited with $code"
docker rm -f "$C" >/dev/null

# 4. A stop (SIGTERM) ends the room cleanly and quickly.
start_room "$C"
wait_ready "$C" || fail "the supervisor never wrote ready (second room)"
t0=$(now)
docker stop -t 10 "$C" >/dev/null
t1=$(now)
code=$(docker inspect -f '{{.State.ExitCode}}' "$C")
stop_ms=$(elapsed_ms "$t0" "$t1")
echo "docker stop: exit $code in $stop_ms ms"
[ "$code" = 0 ] || fail "a stop exited $code"
[ "$stop_ms" -lt 8000 ] || fail "a stop took $stop_ms ms"
docker rm -f "$C" >/dev/null

# 5. Summary (runner numbers).
{
  echo "### bench image under $RUNTIME (runner numbers, not a hotel)"
  echo
  echo "| check | value |"
  echo "|---|---|"
  for i in 1 2 3; do
    echo "| cold $i: docker run to painted desktop | $(cat "$OUT/cold$i.host_ms") ms (supervisor start to first frame $(jget "cold$i" start_to_frame_ms) ms, to painted $(jget "cold$i" start_to_painted_ms) ms) |"
  done
  echo "| supervisor start to ready | $(jget first-frame start_to_ready_ms) ms |"
  echo "| docker exec + WebSocket upgrade to 101 (hotel relay shape) | $(cut -d' ' -f6-7 "$OUT/dial.txt" | tr '\n' ' ') |"
  echo "| Chromium ready | $(jget chromium ready_ms) ms (window $(jget chromium window_ms) ms) |"
  for m in scroll drag; do
    echo "| $m: fps, frame p50/p95, Mbit/s, room CPU | $(jget "load-$m" fps), $(jget "load-$m" frame_ms_p50)/$(jget "load-$m" frame_ms_p95) ms, $(jget "load-$m" mbit_s), $(jget "load-$m" cpu_room_pct)% ($(jget "load-$m" method)) |"
  done
  echo "| memory: room used, RSS total | $(jget mem used_kb) kB, $(jget mem rss_total_kb) kB |"
  echo
} | tee -a "${GITHUB_STEP_SUMMARY:-/dev/null}"
echo "PASS: bench image under $RUNTIME"
