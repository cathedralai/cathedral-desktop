# Cathedral Desktop — Production Miner Benchmark & Safe Promotion Loop

Cathedral uses the same confidential Linux desktop runtime (`cathedral-desktop`) for customers, agents, and Escape Room. Miners compete to make this runtime measurably faster and more reliable **without ever compromising AMD SEV-SNP / gVisor isolation**.

## 1. How Performance Is Measured

Every candidate PR/image (`ghcr.io/cathedralai/cathedral-desktop@sha256:<64-hex>`) is benchmarked head-to-head against the current production baseline on real AMD SEV-SNP confidential desktops:

```bash
# 1. Record current production baseline once
python3 scripts/desktop_bench.py baseline --n 3

# 2. Benchmark a candidate digest head-to-head (includes hard Security Qualification Gate)
python3 scripts/desktop_bench.py compare \
  --pr <PR#> \
  --image ghcr.io/cathedralai/cathedral-desktop@sha256:<digest> \
  --n 3

# 3. Run the 5-task functional suite + emit a verified trajectory bundle
python3 scripts/desktop_bench.py tasks \
  --image ghcr.io/cathedralai/cathedral-desktop@sha256:<digest> \
  --out evidence/trajectories/pr-<PR#>

# 4. Inspect the improvement timeline across merges
python3 scripts/desktop_bench.py history
```

### Per-Hop Latency Transparency (`Server-Timing`)
Native desktop routes (`GET /v1/sandboxes/{id}/desktop/screenshot` and `POST /v1/sandboxes/{id}/desktop/input`) return standard W3C `Server-Timing` headers forwarded through Cloudflare:
- `db` — API auth/ownership/awake prep
- `broker` — broker round-trip + gVisor exec + Ed25519 receipt signing
- `box` — execution time inside the desktop container (`shot`, `xdotool`, Sway/X11, image encode)
- `total` — full API handler wall time

`cathedral-computer` parses these into `StepReceipt.server_timing` and `live_bench.py` aggregates `summary.server_timing_p50_ms` so miners see exactly which hop to optimize.

## 2. Non-Negotiable Security Qualification Gate

No optimization may weaken sandbox isolation to score faster. Every `desktop_bench.py compare` run enforces:

1. **In-room isolation checks (`sdk/tests/security_gate.py`):**
   - `mknod` refused (no device-node creation)
   - `mount` refused (no filesystem mounts)
   - `CapEff` has **no `CAP_SYS_ADMIN`**
   - **Loopback listeners only** in `/proc/net/tcp{,6}` (no `0.0.0.0` or `::` sockets)
   - **No control-plane secrets** in container environment
2. **Cryptographic integrity:** 100% of desktop steps succeed, Ed25519 receipt chain verifies (`chain.verified == true`, `failure_count == 0`), and room teardown is confirmed.
3. **CI gVisor qualification:** `.github/workflows/ci.yml` and `publish-image.yml` qualify images under the exact sealed-hotel `runsc` (`--platform=systrap --overlay2=none --net-raw`).

A failed security gate sets `score = 0.0` and **hard-blocks** `desktop_promote.py` (cannot be overridden with `--force`).

## 3. Safe Promotion Flow to Customers

Customer desktop pins (`yuBot 919e2b5b`, `Reliquary`, `Const`, `CATHEDRAL_DESKTOP_POOL_START_PIN=5807abd7`) are protected at every step:

1. **Review & Merge:** PR passes all CI checks (`runsc` + SDK + unit tests) and receives a `PASS at <HEAD>` review before merging to `main`.
2. **Escape Room Canary:** Promote the published `@sha256:` digest to Escape Room first with automatic rollback saved:
   ```bash
   python3 scripts/desktop_promote.py --pr <PR#> --target escape --digest ghcr.io/cathedralai/cathedral-desktop@sha256:<digest> --execute
   # Instant rollback if anything regresses:
   python3 scripts/desktop_promote.py --rollback --target escape --execute
   ```
3. **Production Handoff (Print-Only):** Generate the verified release handoff plan for Mr Spock's release window (never mutates prod env vars directly):
   ```bash
   python3 scripts/desktop_promote.py --pr <PR#> --target prod --digest ghcr.io/cathedralai/cathedral-desktop@sha256:<digest>
   ```
4. **Post-Deploy Verification:** Run `python3 scripts/desktop_bench.py baseline --label post-pr-<PR#>` to record the new production baseline on the improvement timeline.
