# X11 + cua-driver Canary Image

Separate canary image layered on top of the pinned X11 pool image (`ghcr.io/cathedralai/cathedral-desktop@sha256:2bbb6194a63caba5448ff5d42bca369100aa77cc275725cef094cc4e53eca24c`).

The root `Dockerfile`, `pool/Dockerfile`, and existing X11 pool digests stay untouched. This canary adds X11 and AT-SPI2 runtime libraries plus `/usr/local/bin/cua-driver`, while preserving the exact pool `CMD` (`["desktop-up", "--foreground", "--vnc-auth", "none", "--web-listen", "127.0.0.1"]`), `DISPLAY=:1`, `xdotool`, `scrot`, and loopback port `6080`.

## Build

1. Obtain the Linux `amd64` `cua-driver` binary (for example, download the `cua-driver-linux-amd64` artifact from the `build-linux-amd64` workflow in `cathedralai/cua-driver` and verify its `.sha256` file).
2. Place the binary in a build context directory (default filename `cua-driver-linux-amd64`) and build the canary image:

```bash
docker build \
  -f canary/x11-cua/Dockerfile \
  --build-arg CUA_DRIVER_BIN=cua-driver-linux-amd64 \
  -t cathedral-desktop-x11-cua:canary \
  /path/to/dist
```

## Qualification under gVisor (`runsc`)

Run the smoke script against the built image with `runsc` (or `runc` for a local baseline):

```bash
bash canary/x11-cua/smoke-x11-cua.sh cathedral-desktop-x11-cua:canary runsc
```

The smoke script checks:
- Image `ENTRYPOINT` is unset and `CMD` matches the X11 pool allowlist argv.
- Container boots with `--network none` and reports `/run/desktop/state == ready`.
- Only loopback ports (`127.0.0.1:6080` and loopback `5901`) listen, with no `cloudflared`.
- `DISPLAY=:1`, `xdotool`, and `scrot` still operate as before.
- `cua-driver --version`, `cua-driver doctor --json` (X11 display and AT-SPI2 bus), `list_windows`, and `get_desktop_state` screenshot capture all succeed without `/dev/uinput`.

## Static tests

Run the repository checks locally without Docker:

```bash
python3 -m unittest -v canary/x11-cua/test_canary_x11_cua.py
bash -n canary/x11-cua/smoke-x11-cua.sh
python3 tee/test_wording.py
```
