# M-S bench: Sway desktop on a sealed hotel (AB#894)

A test image and the scripts that time it on the bench hotel nc-miner-test (plan r4.1 step 3).
Nothing here is a product image.

- **Never in a catalog template.** The image is pushed only as
  `ghcr.io/cathedralai/cathedral-desktop:bench-sway-<commit>` and used by digest from the runbook.
- **Built only by CI** (`.github/workflows/bench-image.yml`), never on a host or a Mac.

## What is in it

| Path | What |
|---|---|
| `sway/Dockerfile` | Debian trixie, Sway (wlroots headless backend, pixman renderer), wayvnc, Chromium, foot, waybar, python3 |
| `sway/desktop-supervisor` | PID 1. Starts Sway under `dbus-run-session` as uid 10001, then `wayvnc 127.0.0.1 5900`. Writes `/run/desktop/state`: `starting`, then `ready` once the Sway IPC socket answers and the VNC port answers an RFB greeting, or `failed`. Exits non-zero when Sway or wayvnc dies, so the room ends. Same contract as spec 2a section 3.1 |
| `sway/desktop-bench` | The in-room probe: first frame, Chromium ready, scroll and drag load (CPU and frame time), memory, egress checks |
| `measure.sh`, `hotel_bench.py` | Run on the hotel's host. Create rooms through the hotel API with the hotel key, run the probe in each room, write one TSV row per sample |
| `test-image.sh` | CI smoke test under runc and runsc |

## Contract checked in CI

- The supervisor reaches `ready` with no network.
- `python3` is on PATH (the hotel dials guest ports with `docker exec python3` under runsc).
- wayvnc listens on 127.0.0.1 only.
- The first full RFB frame is not blank.
- Killing Sway ends the container with a non-zero exit.

## Defaults

- Output 1280x800 at scale 1 (spec 2a boot setting). A top bar with a clock that ticks once a minute, one terminal. No btop.
- Chromium is not started at boot. The probe starts it on demand and times it.
