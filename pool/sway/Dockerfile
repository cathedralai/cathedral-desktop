# The Sway pool variant of the desktop (AB#894): Sway (wlroots headless backend, pixman renderer), wayvnc on
# 127.0.0.1:5900 and websockify on 127.0.0.1:6080 (RFB over WebSocket, the port the hotel's port socket
# dials), Chromium, foot, waybar and python3, under desktop-supervisor as PID 1. No display device needed;
# runs under gVisor (runsc). Styled after Omarchy's defaults in its Tokyo Night theme (MIT, basecamp/omarchy).
#
# Built from the M-S bench image (cathedral-desktop PR61, bench/sway at 43b32fdc, benched on the sealed hotel
# nc-miner-test as bench-sway-43b32fdc8261). desktop-supervisor, sway.conf, foot.ini and waybar/ are
# byte-for-byte that commit's; only the bench tools (desktop-bench, scroll.html) and the bench label are left
# out. It meets the same desktop-up contract as the TigerVNC pool variant (pool/Dockerfile):
#   - /run/desktop/state reads "ready" once the Sway IPC socket, an RFB greeting on 5900 and a 101 on 6080
#     answer; the hotel's ready probe reads that file (spec 2a section 3.1);
#   - websockify binds 127.0.0.1:6080 and wayvnc 127.0.0.1:5900: nothing listens beyond loopback;
#   - no tunnel (no cloudflared) and no VNC password: the gate is the sealed room and the authenticated
#     port path, which dials 127.0.0.1 inside the room;
#   - when Sway, wayvnc or websockify exits, the supervisor stops the rest and the room ends non-zero.
#
# Build from this directory: docker build pool/sway. Published only by publish-image.yml (target pool-sway,
# main only) as :pool-sway-<git sha>, used by digest.

# debian:trixie-slim, multi-arch index digest resolved 2026-11-10 (the same base as the product image).
FROM debian:trixie-slim@sha256:a72b4433de1cf7d6bae0c4cee74d0547f58601a643b3375f070c51600d63b6b2

LABEL org.opencontainers.image.source="https://github.com/cathedralai/cathedral-desktop" \
      org.opencontainers.image.description="Cathedral desktop, Sway pool variant: Sway headless, wayvnc and websockify on loopback, Chromium. No tunnel, no VNC password."

# The exact package versions go into the image, so a room names what it ran.
RUN apt-get update \
 && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
      sway swaybg wayvnc websockify foot waybar chromium python3 \
      dbus-daemon dbus-bin dbus-session-bus-common \
      fonts-jetbrains-mono fonts-dejavu-core fonts-font-awesome ca-certificates \
 && fc-cache -f >/dev/null \
 && mkdir -p /usr/share/desktop-pool /usr/share/cathedral \
 && dpkg-query -W -f '${Package}\t${Version}\n' > /usr/share/desktop-pool/packages.tsv \
 && rm -rf /var/lib/apt/lists/* \
 && useradd -u 10001 -m -s /bin/bash desktop

COPY sway.conf /etc/sway/config
COPY waybar/ /etc/xdg/waybar/
COPY foot.ini /etc/xdg/foot/foot.ini
COPY cathedral-wallpaper.jpg /usr/share/cathedral/wallpaper.jpg
COPY desktop-supervisor /usr/local/bin/
RUN chmod 755 /usr/local/bin/desktop-supervisor \
 && for b in dbus-run-session sway swaybg wayvnc websockify foot waybar chromium python3; do \
      command -v "$b" >/dev/null || { echo "missing $b" >&2; exit 1; }; \
    done

# No ENTRYPOINT: the hotel matches ENTRYPOINT plus CMD against the allowlist, so the argv is exactly this CMD.
CMD ["/usr/local/bin/desktop-supervisor"]
