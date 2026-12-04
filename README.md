# cathedral-desktop

A Linux desktop inside a Cathedral sealed sandbox, driven by a computer-use agent through the
public API. Tracked as ADO AB#573 under AB#56 (mission M-D).

What is receipted, exactly: each exec the agent sends (`ctcli sandbox exec`; by default one per step,
the input and the screenshot after it). The room's guest signs a receipt for it with the sha256 of the
command and the sha256 of the room's answer, which holds the exit code and the output, so a step's
screenshot is covered by that hash. The receipt records hashes, not the command or the picture. What
a person does by hand in the viewer goes over VNC, not exec, and leaves no receipt. The screen stream
to the viewer is not signed either.

**Status: a spike and demo, not a Cathedral product.** On cathedral.computer the streamed desktop
(computer-use) is still marked coming soon, and no sealed desktop evidence is published. The
product path is AB#421 (preview URL with TLS in the guest) and AB#425 (streams through the edge).
Until one of those ships with published evidence, describe this as a demo you run yourself.

What it is: TigerVNC as the display + openbox + tint2 (picom shadows opt in with `--compositor picom`) in the Cathedral look (Inter, JetBrains Mono, one coral
accent), Chromium, xfce4-terminal, xdotool and scrot inside a stock sealed room (AMD SEV-SNP host,
gVisor room). Xtigervnc is the X display and the VNC server in one, on localhost only (x11vnc over Xvfb
remains as `desktop-up --server x11vnc`); a branded noVNC page sits in front of it;
an optional cloudflared quick tunnel makes that page reachable from a browser. The link carries the
VNC password in the URL fragment, so one click opens the live desktop with no prompt and the password
never reaches the tunnel or the server.

What it is not: not Omarchy. Try Omarchy is a Mac app (QEMU on Apple's Hypervisor, aarch64 image)
and cannot run inside a gVisor room. Hyprland headless under gVisor is untested and a follow-up.

## Quick start

```sh
# ctcli 0.5.19+, logged in (CTCLI_CONFIG picks the login file)
./ctdesk new --size sealed-4x8 --hours 2 --tunnel   # create, bootstrap (about 60 s), start, print the one-click URL
./ctdesk shot ID                                    # screenshot to ./screen.png and open it
./ctdesk act ID -- mousemove 640 400 click 1        # one xdotool action
./ctdesk step ID -- mousemove 640 400 click 1       # the action and the screenshot after it, in one exec
./ctdesk run ID -- bash -c 'export DISPLAY=:1; setsid browser https://cathedral.computer &'
./ctdesk url ID                                     # the one-click URL (password in the fragment) and the raw VNC password
./ctdesk down ID                                    # delete the room
```

Agent loop (Claude computer toolset, `claude-opus-5-5`; needs `ANTHROPIC_API_KEY`):

```sh
uv venv .venv && uv pip install --python .venv/bin/python anthropic
.venv/bin/python agent/cathedral_computer_use.py --sandbox ID \
  --max-turns 5 \
  --task "Open a terminal and run uname -a"
```

Each step is one exec by default: the last input of a turn runs through the room's `step`, which
returns the screenshot in the same exec. `--settle auto` (the default) waits by the kind of input:
moves, scrolls, typing and navigation keys return 50 ms after the screen's answer stops changing
(300 ms when nothing changes); anything else, clicks, Return and single-key shortcuts included, waits
at least 300 ms, since its answer can come late; never more than 1 s. `desktop/settle-rules.json` lists
cases. `--settle MS` (or the old `--settle-ms MS`) is a fixed wait.
`--no-one-call-steps` sends the input and the screenshot as two execs, for an image without `step`.
Screenshots go to the model as JPEG at quality 75, scaled to 80 percent (1024x640 of a 1280x800
desktop). The model clicks in screenshot pixels and the agent maps each coordinate back to the desktop.
`--png` and `--scale 100` send the full-size PNG as before; `--display WxH` names another desktop size.

Screenshots and `receipts.json` land in `runs/<timestamp>/`. The log records exec request IDs, not
signed receipt IDs; `complete: true` means the agent ended normally, not that the receipts passed
verification. Before you call a live run verified, download the sandbox evidence and check it offline:

```sh
ctcli sandbox evidence ID -o bundle.json
ctcli receipt verify --bundle bundle.json
```

Keep the bundle with the run log, record the verifier verdict, then delete the test sandbox.

## Prebuilt image

`ctdesk new` spends most of its time in `desktop/bootstrap` (about 117 s of 150 s). The prebuilt image is
that bootstrap run at build time, so a room starts with nothing to install.

- Publish: run the `publish-image` workflow by hand (Actions, workflow_dispatch). It pushes
  `ghcr.io/cathedralai/cathedral-desktop:<git sha>` for linux/amd64 and prints the digest in the job summary.
- Make it public: the sealed pool pulls public images only. GHCR creates the package private; changing its
  visibility is a manual step in the package settings, and the workflow never does it.
- Use: name the image by digest, never by tag.

```sh
./ctdesk new --image ghcr.io/cathedralai/cathedral-desktop@sha256:<digest> --tunnel   # or CTDESK_IMAGE=...
./ctdesk new --image ghcr.io/cathedralai/cathedral-desktop@sha256:<digest> --dry-run  # print the create, send nothing
```

With `--image`, ctdesk skips the upload and bootstrap and execs `desktop-up` straight away; without it,
nothing changes. ctcli's `--image` takes catalog names only, so ctdesk posts this create to
`/v1/sandboxes` itself with the ctcli login's key (`$CTCLI_CONFIG`; the key is never printed). Both paths
print seconds for the create and until the desktop is ready. The VNC password is still generated per room
at start; the image has none.

The next image built from this source declares `desktop-up --tunnel --foreground` as its CMD
(AB#709). A local `docker run` therefore starts the desktop and a Cloudflare quick tunnel. Display
traffic passes through Cloudflare; the per-room VNC password remains required. Foreground startup
waits for the X display, a responding local web page and a VNC protocol greeting, and requires a
fresh tunnel link before reporting ready. This is local readiness, not a check of public tunnel
reachability. If a desktop process exits, startup fails, or the container is stopped, the supervisor
clears the link files and terminates its process groups. It does not print the password-bearing URL.

This source change does not enable image startup in the sealed service. Publication must produce a
new immutable digest; the measured hotel allowlist must pair that digest with the exact CMD above.
The API must opt eligible rooms into `start: "image"`, pass `DESKTOP_ROOM` for their room identity,
and read readiness without starting a second desktop. Until that coordinated cutover, the existing
API and ctdesk create path overrides CMD with `sleep infinity` and keeps its exec-based startup.
Do not change the production image pin before the digest, eligible fleet and API startup mode agree.

Run `python3 desktop/test_startup.py` for isolated readiness, child-exit and signal tests. They do not
start a real desktop or test a live sealed sandbox. CI builds an unpublished image and, for each display
server under runc and under gVisor, runs `bash desktop/test-image.sh IMAGE SERVER RUNTIME` (local
readiness, service failure, missing tunnel, legacy exec; not for kasm) and
`bash desktop/test-image-smoke.sh IMAGE SERVER RUNTIME` (input, screenshots, `step`, wallpaper, the RFB
password check, switch refusal), all in disposable containers with networking disabled. The published
digest and the gated service still need their live acceptance run.

### Pool variant (AB#894)

Ready rooms (the pool) start with `start: "image"` and stay deny_all until a claim, and their viewer goes
through an authenticated private port path, not a public link. The tunnel CMD above cannot serve them: the
quick tunnel has no egress before the claim, after it the room would publish a public link, and
`ctcli desktop` expects no VNC password.

`pool/Dockerfile` is the live desktop (cathedral-desktop 3a7bbe71, `sha256:20f01a75...`), pinned by digest,
plus one layer with this repository's `desktop-up`, and the CMD
`desktop-up --foreground --vnc-auth none --web-listen 127.0.0.1`:

- no tunnel and no VNC password; the gate is the sealed room and the port path, which dials 127.0.0.1
  inside the room;
- `--web-listen 127.0.0.1` binds the page's web server (websockify, 6080) to localhost. Without it,
  websockify binds every address, as it always has. VNC (5901) is localhost only in every mode;
- foreground startup writes `ready` to `/run/desktop/state`, which the hotel's ready probe reads.

The live image is only read, so its layers, digest and tag stay as they are. `publish-image` with target
`pool` (by hand, from main only) builds just this variant, pushes one tag,
`ghcr.io/cathedralai/cathedral-desktop:pool-<git sha>`, and checks in the registry that it is the live
image's layers plus one, with the same config but CMD. Its digest still needs an allowlist entry (with a
ready probe) in cathedral-sandbox before any room can start it. CI pulls the live image, builds the
variant and runs `bash pool/test-image.sh BASE POOL DEFAULT RUNTIME` under runc and gVisor with no
network: ready, nothing listening beyond loopback, VNC security type None only, no tunnel or link files,
and the default bind of the image just built still on every address. Then, on Docker's default network,
it prints `ss -ltnp` and the websockify command line in the pool room (every listener must be 127.0.0.1
or ::1) and in the live desktop as a control (0.0.0.0:6080). `python3 pool/test_pool_image.py` checks
both CMDs.

### Sway pool variant (AB#894)

`pool/sway/` is a second pool desktop: Sway (wlroots headless backend, pixman renderer, no display device,
runs under gVisor), wayvnc on 127.0.0.1:5900, websockify on 127.0.0.1:6080 (RFB over WebSocket, the port
`ctcli desktop` and the pool viewer dial), Chromium, foot and waybar, under `desktop-supervisor` as PID 1.
It is the M-S bench image (PR61, `bench/sway` at 43b32fdc, benched on the sealed hotel nc-miner-test)
without the bench tools: the supervisor and the Sway, foot and waybar configs are that commit's, byte for
byte. Same contract as the pool variant above: `ready` in `/run/desktop/state` once the Sway IPC socket, an
RFB greeting on 5900 and a 101 on 6080 answer; nothing beyond loopback; no tunnel; no VNC password; a dead
Sway, wayvnc or websockify ends the room non-zero. CMD `["/usr/local/bin/desktop-supervisor"]`, no
ENTRYPOINT.

`publish-image` with target `pool-sway` (by hand, from main only) builds it, runs
`bash pool/sway/test-image.sh IMAGE runsc` under the sealed hotels' gVisor, pushes that tested image as
`ghcr.io/cathedralai/cathedral-desktop:pool-sway-<git sha>`, and pulls it back by digest to check the argv
and the supervisor. CI runs the same test under runc and gVisor on every pull request. Its digest needs its
own allowlist entry (with the ready probe) in cathedral-sandbox before any room can start it.

## Rebuild and check the fingerprint

The desktop TEE box (`tee/`) is an AMD SEV-SNP guest. Its launch fingerprint is the MEASUREMENT the
AMD chip signs into each attestation report. It covers the firmware, the kernel, the initrd and the
kernel command line (which carries the dm-verity root hash of the read-only rootfs), and the vCPU count.

Published fingerprint, run 5 (7 Nov 2026), 2 vCPUs, EPYC-v4, policy 0x30000, `sev-snp-measure` 0.0.13:

```
106b6e56b5c5a03bbb759962112ca0c181fb01798dd8f9812a9794974e2f326689ce12732b4af4c0cc8ecc2b1fc2ff6d
```

That value is the MEASUREMENT in the chip-signed report from run 5 on real SEV-SNP hardware. Every
input is pinned in `tee/build/manifests/run5-example.manifest.json`.

Rebuild it yourself (Ubuntu 26.04 x86_64 with gcc 15.2.0-16ubuntu1, binutils 2.46 and zstd 1.5.7; about
3 minutes on 48 cores, 3 GB of disk, no AMD hardware):

```sh
sudo apt-get install -y build-essential libelf-dev libssl-dev flex bison bc gawk zstd cpio curl python3-venv
git clone https://github.com/cathedralai/cathedral-desktop && cd cathedral-desktop
tee/build/recipes/rebuild-and-check.sh
```

It builds Linux 7.0.14 from kernel.org with the pinned config (`62a3737a...`), rebuilds the initrd
(`44108c44...`), takes `OVMF.amdsev.fd` from Ubuntu's `ovmf-amdsev` 2025.11-3ubuntu7.3 (`ac27e626...`),
computes the fingerprint and prints `RESULT: PASS` only if all four equal the manifest. To check a live
box, compare the MEASUREMENT in its attestation report with the value above; `tee/web/snp-verify.js`
verifies the report's AMD signature chain.

What this does and does not show (details in `tee/build/README.md`):
- It shows the number follows from these inputs: the kernel rebuilds byte for byte from kernel.org
  source, and the initrd repacks byte for byte from a copied base. Another gcc, binutils or zstd
  version gives another kernel hash.
- The base initrd (`initrd-net.gz`, release asset `tee-fingerprint-run5`) and the firmware are copied
  files without a build recipe here. The base carries a `boxd` binary of unknown source that the init
  never runs (see "Finding" in `tee/build/README.md`). The rootfs build is not pinned yet.
- Receipts and reports are rooted in the AMD chip, not in a Cathedral key. A matching fingerprint says
  which code booted; it is not by itself a claim that no operator can see inside the box. The open
  items for that claim are tracked separately.

## Layout

| Path | Role |
|---|---|
| `desktop/bootstrap` | apt install of the desktop stack inside a stock room, idempotent, about 60 s |
| `desktop/shot`, `desktop/step` | `shot`: screenshot, PNG by default, `--jpeg [Q]`, `--scale PCT`, `--region X,Y,W,H` for smaller ones; `step ... -- <xdotool args>`: the input and the screenshot in one exec |
| `desktop/desktop-up` | starts the display (TigerVNC by default; `--server x11vnc` or `--server kasm`), openbox, tint2 (picom only with `--compositor picom`), the branded page (every address; `--web-listen 127.0.0.1` for localhost only), optional tunnel; `--restart` reloads the look; `--wallpaper neutral` (default, plain dark), `cathedral` (branded), `'#RRGGBB'` or `/work/your.png` |
| `desktop/theme/` | openbox theme, tint2 panel, picom, terminal colours, GTK dark, wallpaper renderer, launcher entries |
| `desktop/web/index.html` | the branded noVNC page: status chip, room id, password from the URL fragment |
| `desktop/browser` | Chromium with the flags that work as root under gVisor |
| `ctdesk` | the CLI above, customer path only (`ctcli sandbox exec/download`) |
| `agent/cathedral_computer_use.py` | computer-use loop; by default one receipted exec per step (the room's `step`: input and screenshot), `--no-one-call-steps` for two |
| `Dockerfile` | the prebuilt image: runs `desktop/bootstrap` at build, base image and cloudflared pinned |
| `pool/Dockerfile` | the pool variant: the live image by digest, plus `desktop-up`, CMD with no tunnel, no VNC password and the page on localhost |
| `pool/sway/` | the Sway pool variant: Sway headless, wayvnc and websockify on loopback, Chromium, `desktop-supervisor` as PID 1 |
| `.github/workflows/publish-image.yml` | builds and pushes the image (or, with target `pool` or `pool-sway`, only that pool variant) to GHCR, by hand only |
| `evidence/` | screenshots from live rooms |
| `tee/` | the SEV-SNP desktop TEE box: boxd, rootfs, clients, verifiers, fingerprint tools and rebuild recipes |

## Display server and agent step

`desktop-up --server` picks the display for the life of the room; switching on a running desktop is refused.

| `--server` | Display | Viewer |
|---|---|---|
| `tigervnc` (default) | Xtigervnc is display :1 and the RFB server on 127.0.0.1:5901, nothing scrapes the screen | websockify and the branded page, link `https://<tunnel>/#p=<password>&room=<id>` |
| `x11vnc` (fallback) | Xvfb, scraped by x11vnc on 127.0.0.1:5901 | the same page and link |
| `kasm` (opt in, exec start only) | Xkasmvnc serves its own web client on 6080 | KasmVNC's client, basic auth as user `cathedral`, no `#p=` link, so the console cannot frame it |

`/work/desktop.json` names the server (`"server": "tigervnc"`). The page asks for Tight with JPEG at
quality 6 and compression 2. Everything is installed at image build; starting the desktop fetches nothing.

An agent drives the room in one exec per step:

```sh
ctcli sandbox exec ID --timeout 45 -- desktop-up --room ID --tunnel     # once: start the desktop
ctcli sandbox exec ID --timeout 40 -- step --settle 300 -- mousemove 640 400 click 1   # input, then the screenshot, base64 PNG on stdout
ctcli sandbox exec ID --timeout 40 -- step                              # no input: just the screenshot
```

`step` exits 3 and prints nothing when the input fails, so no screenshot stands for an action that did
not happen. `--jpeg [Q]`, `--scale PCT` and `--region X,Y,W,H` make the screenshot smaller, as for `shot`.

## Sealed pool facts this relies on (6 Nov 2026)

- Custom images are closed on the sealed pool today: `image-build` rejects ENV and COPY, and both a
  FROM+RUN-only `image-build` and `image-import` of a registry reference return
  `sandbox_capacity_unavailable` (`sealed_only`). So the desktop installs itself at runtime instead.
  The prebuilt image takes a different path: a create that names a public registry digest in `image`.
- `ctcli sandbox process start` is `unsupported_on_sealed_pool`, but background children of an
  exec survive the exec. `desktop-up` starts everything with `setsid` and returns.
- `--network internet` gives real egress (Debian mirrors, GitHub, Cloudflare). The customer default
  is `deny_all`.
- Receipts are public JSON: `GET https://cathedral.computer/v1/receipts/<room_receipt_id>`, one per
  create, exec and file read, chained by `prev_sha256` and signed by Cathedral.

## The TEE box (tee/)

`tee/` holds a desktop that runs inside an AMD SEV-SNP confidential machine, and the code that checks it.
What is true today, and what is not yet, is in [tee/PROMISE.md](tee/PROMISE.md).

- The TEE box runs inside an AMD SEV-SNP confidential machine. The chip encrypts its memory.
- Before the client sends its ticket or anything you type, it checks the box's attestation report: the AMD
  certificate chain, the report's signature, the build fingerprint against the list the client is given, and
  that the machine does not allow debugging or migration. A link can waive the build list; the page then
  shows ANY BUILD ACCEPTED. The Python client's test flags waive these checks.
- If a check fails, the page stops and says which one.
- The client encrypts to a key that only the checked box holds. Relays and the network carry encrypted
  frames. They see sizes, timing and the box's report: chip id, build fingerprint, firmware level.
- The box has no disk it can write to. Its work lives in encrypted memory and is gone when it stops.
- Today Cathedral holds the key that opens a box, so Cathedral can see its screen.
- Whoever serves the viewer page can see the screen it shows. Today the relay that carries the stream also
  serves the page.
- The host can stop the box, cut the stream, see the names the box looks up and the sites it connects to,
  and read anything it sends unencrypted.
- Reports are vouched for by the AMD chip.

## Security notes

- The quick tunnel is a demo path. TLS ends at Cloudflare, not in the guest, and the tunnel bypasses
  Cathedral's edge and broker. The product path is AB#421 (Preview URL with TLS in the guest) and
  AB#425 (streams through the edge). Do not describe this as an attested desktop.
- noVNC is behind a VNC password (`/work/vnc-password`, generated per room, 0600). RFB listens on
  localhost only. Keep the URL out of public channels, and delete the room when the demo ends.
- The agent sees only screenshots. Keep credentials out of the room.
