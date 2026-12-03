# M-S bench desktop (AB#894): Sway (wlroots headless backend, pixman renderer) plus wayvnc on 127.0.0.1:5900
# and websockify on 127.0.0.1:6080 (RFB over WebSocket, the port the hotel port socket dials, spec 2b r3),
# Chromium and python3, under a supervisor that is PID 1 (spec 2a section 3.1). No display device needed;
# runs under gVisor (runsc). Styled after Omarchy's defaults in its Tokyo Night theme (MIT, basecamp/omarchy).
#
# Built and pushed only by .github/workflows/bench-image.yml, as a bench-* tag. Never referenced by a
# catalog template. A room starts it with entrypoint ["/usr/local/bin/desktop-supervisor"] (any hotel kit)
# or start: "image" (a kit whose start_commands.json lists this digest with that argv).

# debian:trixie-slim, multi-arch index digest resolved 2026-11-10 (the same base as the product image).
FROM debian:trixie-slim@sha256:a72b4433de1cf7d6bae0c4cee74d0547f58601a643b3375f070c51600d63b6b2

LABEL org.opencontainers.image.source="https://github.com/cathedralai/cathedral-desktop" \
      org.opencontainers.image.description="M-S bench only: Sway headless, wayvnc, websockify, Chromium. Not a product image."

# The exact package versions go into the image, so a bench result names what it ran.
RUN apt-get update \
 && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
      sway wayvnc websockify foot waybar chromium python3 \
      dbus-daemon dbus-bin dbus-session-bus-common \
      fonts-jetbrains-mono fonts-dejavu-core fonts-font-awesome ca-certificates \
 && fc-cache -f >/dev/null \
 && mkdir -p /usr/share/desktop-bench \
 && dpkg-query -W -f '${Package}\t${Version}\n' > /usr/share/desktop-bench/packages.tsv \
 && rm -rf /var/lib/apt/lists/* \
 && useradd -u 10001 -m -s /bin/bash desktop

COPY sway.conf /etc/sway/config
COPY waybar/ /etc/xdg/waybar/
COPY foot.ini /etc/xdg/foot/foot.ini
COPY scroll.html /usr/share/desktop-bench/scroll.html
COPY desktop-supervisor desktop-bench /usr/local/bin/
RUN chmod 755 /usr/local/bin/desktop-supervisor /usr/local/bin/desktop-bench \
 && for b in dbus-run-session sway wayvnc websockify foot waybar chromium python3; do \
      command -v "$b" >/dev/null || { echo "missing $b" >&2; exit 1; }; \
    done

# No ENTRYPOINT: a hotel create's entrypoint argv replaces this CMD, so both start paths run the same argv.
CMD ["/usr/local/bin/desktop-supervisor"]
