# Runbook: the desktop TEE box on c48 (AB#364 with AB#591 to AB#593)

For Mr Spock, after 18:00Z on 6 Nov. Nothing here touches the miner box, the broker or the hotels.
One box at a time; c48 memory is the limit.

## Inputs

- Kernel: `/root/snptest/kbuild.sh` output with `SQUASHFS`, `DM_VERITY`, `DM_INIT`, `OVERLAY_FS`,
  `VIRTIO_BLK` built in (plus what AB#362 already has).
- Initrd: `initrd-net.gz` with `init` replaced by `tee/rootfs/initrd-init-desktop` (same busybox,
  same `tsm_report.ko` and `sev-guest.ko`), rebuilt the way `kit/retime/mkinitrd.sh` does it.
- Rootfs: `INBOX/blueprint2-tee-20261104/rootfs/desktop.squashfs`, `desktop.verity`,
  `desktop.dm-create` (checksums in `desktop.sha256`). Copy to `/root/snptest/`.
- boxd is inside the rootfs (`/usr/local/bin/boxd`, built from `tee/boxd` during the rootfs build).
- Host side: `tee/client/` (Python 3.11+, `pip install cryptography playwright websockify`) and
  `tee/web/` with `bash tee/web/get-novnc.sh` run once.

## Boot one box

On top of the AB#362 QEMU line (2 vCPU, 4 GiB, tap, kernel-hashes=on), add:

```
-drive file=/root/snptest/desktop.squashfs,if=virtio,format=raw,readonly=on
-drive file=/root/snptest/desktop.verity,if=virtio,format=raw,readonly=on
-append "console=ttyS0 rdinit=/init panic=-1 quiet loglevel=0 dm-mod.create=\"$(cat /root/snptest/desktop.dm-create)\""
```

Per-box networking by DHCP on the tap (dnsmasq), nothing per box on the command line. The console
prints `ROOTFS ok`, `NET <ip>`, `KEY`, `CERT`, `STREAMKEY`, `BINDING`, `ATTEST ok`, `LISTEN :8443 :8444`,
`DESKTOP ready <uptime>`. Record that uptime: it is the boot-to-desktop number for AB#364.

## Capture the fixture and check the link (host)

```
python3 tee/client/capture_fixture.py --box BOXIP:8443 --out ~/Documents/INBOX/blueprint2-tee-20261104/fixtures
```

Writes report.bin, cert.der, vcek.der, prints the MEASUREMENT (the AB#363 fingerprint), and opens a
sealed stream to target `job` with the full verifier on. Then on the Mac: `node tee/web/test-snp-verify.mjs`
runs the real-report checks.

## See the desktop (host relay, browser on the Mac)

```
websockify --web tee/web 6090 BOXIP:8444          # relay: carries ciphertext only
# browser (over an SSH tunnel to the host, or the host's address):
http://HOST:6090/index.html?relay=ws://HOST:6090/websockify&target=vnc&fp=<MEASUREMENT>&certs=<url serving vcek.der>
```

The page verifies the report in the browser, shows `attested · <measurement> · chip <id>`, and
renders the desktop over the stream. Without `fp=` the page refuses. To learn a build's fingerprint, add `nofp=1`; the chip then says `ANY BUILD ACCEPTED`.
Screenshot that chip and the desktop for AB#592.

## Tampered relay frame (AB#591)

Stop the websockify from the step above first (it holds port 6090). Same page, with
`tee/client/tamper_relay.py` between websockify and the box. The relay forwards the
stream frames unchanged except one, where it flips a bit in the AES-GCM tag, and prints
`TAMPER flipped <direction> frame <n> (<len> bytes)` when it does.

```
python3 tee/client/tamper_relay.py --listen 127.0.0.1:8445 --box BOXIP:8444 --direction down --after-seconds 20
websockify --web tee/web 6090 127.0.0.1:8445
T=$(python3 tee/client/mint_ticket.py issue --key $K --box BOXIP:8444 --target vnc)   # K as in Tickets below
# browser: the URL from "See the desktop" plus the ticket as a fragment:
# http://HOST:6090/index.html?relay=ws://HOST:6090/websockify&target=vnc&fp=<MEASUREMENT>&certs=<...>#ticket=$T
```

One ticket is one view (see Tickets below): every reload, including the one for `--direction up`,
needs a freshly minted `T` in the URL. Reusing the old link is refused as a replay, not as a tamper.

Expect: the chip shows `attested`, the desktop renders, then about 20 s in the relay prints the
TAMPER line (if it does not, move the mouse: the flip waits for the next frame) and the page
drops to `Disconnected`, `The stream dropped.`, `authentication failed`. Nothing after the flipped
frame is drawn. Then the other direction: restart the relay with `--direction up`, mint a new
`T`, open the URL with it; after 20 s move the mouse over the desktop (an idle viewer may send
nothing up, and the flip waits for the next frame); the box console prints
`STREAM auth failure, closing` and the page shows `Disconnected`, `The stream dropped.`,
`pipe closed` (the box hung up; the browser saw no bad frame itself).
`--frame 3` instead of `--after-seconds` flips the first DATA frame, before the desktop draws.

Post on AB#591: the screenshot of the desktop with the chip, the screenshot after the drop, the
relay log with the TAMPER lines, the box console line, and the MEASUREMENT.

## Drive it (CDP, host or Mac through a tunnel)

```
python3 tee/client/cdp_shim.py --box BOXIP:8444 --listen 127.0.0.1:9333 --measurement <MEASUREMENT>
python3 -c "from playwright.sync_api import sync_playwright as p
with p() as pw: b=pw.chromium.connect_over_cdp('http://127.0.0.1:9333'); pg=b.contexts[0].new_page(); pg.goto('https://cathedral.computer'); print(pg.title())"
```

Record connect and action latency for AB#593. `HALT` on the console powers the box off.

## What to post

AB#363: the MEASUREMENT and what the command line contains. AB#364: boot-to-desktop time, the
console lines, one box at 2 vCPU / 4 GiB. AB#592: the chip screenshot and the desktop screenshot.
AB#593: the Playwright title and timings. Then Toby.

## Tickets (from image 3 onward)

The image carries `/etc/boxd/ticket.pub`, so boxd no longer runs `-noticket`: every stream needs a
single-use ticket. A ticket names the box it is for by the box's stream key, so `--box` is the box
itself and the mint reads the key off it (it is in ATTEST, before any ticket is asked for):

```sh
K=~/Documents/TOOLS/.credentials/cathedral-tee-ticket-20261106.key
T=$(python3 tee/client/mint_ticket.py issue --key $K --box BOXIP:8444 --target vnc)
```

One ticket, one stream: the box refuses a repeat (`TICKET replay refused`), a ticket minted for
another box (`TICKET for another box refused`), and any expiry more than 10 minutes out. Anything
that opens more than one stream mints per connection rather than carrying a ticket:

- `capture_fixture.py --ticket-key $K` mints its own.
- `cdp_shim.py --ticket-key $K` mints one per connection, which is what CDP needs: Chromium opens a
  connection per target and reconnects freely, so a single `--ticket` serves the first and nothing
  after it.
- viewer: add `#ticket=$T` to the URL (after the `?...` part, as a fragment: the page removes it from the address bar; a link with a `ticket=` in the query is refused, and the page says the ticket must follow the `#`. Treat a ticket that was put in a query as used and mint a new one) (`--target vnc`). The page cannot mint (the mint key stays off
  the browser), so one ticket is one view: a reload needs a fresh `T`. AB#591's mint API is what
  removes that step.

## VNC authentication

The TEE box runs TigerVNC (x11vnc before this change) with no password (`desktop-up --vnc-auth none`, set by `box-init`): it
listens on localhost inside the box and the sealed stream, attested and ticketed, is the gate. The
viewer still handles a box that asks for one, and the public-tunnel path keeps its password.

## Ten boxes in one sequence (AB#364)

`tee/client/combined_check.py` runs what a customer buys, per box: boot, REPORT over TLS on 8443,
AMD chain plus key binding plus MEASUREMENT against the published fingerprint, the sealed stream to
that same key, then a real job over target `run` (upload a static binary, run it, return output and
exit code). One box at a time; each box is killed (process group) before the next boots.

Inputs: an image with the `run` target in boxd (this changes the root hash, so the MEASUREMENT
moves: publish the new one for AB#363 first), a launch script that boots one box with the serial
console on stdout (the QEMU line above, or Cloud Hypervisor), a static test binary, and a tampered
image that boots and serves a genuine report with a different MEASUREMENT (for example the same
rootfs with one file changed and a fresh root hash). Keep SNP debug policy disabled: a debug-policy
refusal is a different check and does not satisfy this measurement negative control. The launcher
and its children must remain in the process group created by the runner; do not daemonize or use
setsid to escape it. Prefer exec for the hypervisor. An exited shell wrapper does not prevent
cleanup of children that remain in that group.

```sh
K=~/Documents/TOOLS/.credentials/cathedral-tee-ticket-20261106.key
printf 'package main\nimport "fmt"\nfunc main(){fmt.Println("hello from the box")}\n' > /tmp/hello.go
CGO_ENABLED=0 go build -o /tmp/hello /tmp/hello.go
python3 tee/client/combined_check.py --boxes 10 --wait-desktop \
  --launch '/root/snptest/launch-desktop.sh {i}' \
  --fingerprint-file /root/snptest/fingerprint.txt --ticket-key $K \
  --binary /tmp/hello --expect-output 'hello from the box' \
  --tampered-launch '/root/snptest/launch-desktop.sh tampered' \
  --json-out ~/Documents/INBOX/ab364-ten-boxes.json
```

Run it from main's `tee/client` (1 Dec 2026 or later): with `--wait-desktop` it refuses a box whose
console says `DESKTOP ready ... vnc-down`, so a box whose TigerVNC died fails at boot instead of
passing. An older copy reads the uptime from the wrong word and never sees `vnc-down`.

It prints one line per box, a table of per-step times (boot to `LISTEN`, or to `DESKTOP ready`
with `--wait-desktop`; report; link; verify; job) with min, median and max, the offline tamper
checks on a real report, and `ALL CHECKS PASSED` with exit 0 only when all ten pass and the tampered
box is refused specifically for a MEASUREMENT outside the published allowlist. Failed boot,
missing report, transport timeout and other verifier failures are failures, not a passing negative
control. The whole tampered HELLO/ATTEST exchange has a ten-second deadline; no job is sent.
Fewer than ten normally booted boxes, no tampered box, or --allow-dev is INCOMPLETE (exit 2), even
if individual checks pass. Pre-existing --box hosts do not count toward the ten boots. Post the
table and the JSON on AB#364.
