# Separate X11 + cua-driver canary image layered on top of the pinned X11 pool image.
# Root Dockerfile and pool/Dockerfile (and their published digests) remain untouched.
#
# Build from a directory containing the Linux amd64 cua-driver binary (default filename:
# cua-driver-linux-amd64):
#   docker build -f canary/x11-cua/Dockerfile \
#     --build-arg CUA_DRIVER_BIN=cua-driver-linux-amd64 \
#     -t cathedral-desktop-x11-cua:canary \
#     /path/to/dist

FROM ghcr.io/cathedralai/cathedral-desktop@sha256:2bbb6194a63caba5448ff5d42bca369100aa77cc275725cef094cc4e53eca24c

LABEL org.opencontainers.image.source="https://github.com/cathedralai/cathedral-desktop" \
      org.opencontainers.image.description="Cathedral X11 + cua-driver canary image: pinned X11 pool desktop plus AT-SPI2/X11 runtime libraries and cua-driver"

ARG CUA_DRIVER_BIN=cua-driver-linux-amd64

RUN apt-get update \
 && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
      at-spi2-core \
      dbus-x11 \
      libglib2.0-bin \
      libx11-6 \
      libxtst6 \
      libxi6 \
      libxrandr2 \
      libxfixes3 \
      libxkbcommon0 \
 && rm -rf /var/lib/apt/lists/*

COPY --chmod=755 ${CUA_DRIVER_BIN} /usr/local/bin/cua-driver

RUN test -x /usr/local/bin/cua-driver \
 && /usr/local/bin/cua-driver --version \
 && test -x /usr/local/bin/desktop-up \
 && command -v xdotool >/dev/null \
 && command -v scrot >/dev/null

# Preserve the exact X11 pool CMD and leave ENTRYPOINT unset so the ready probe
# (/run/desktop/state == ready) and X11 pool allowlist contract stay unchanged.
CMD ["desktop-up", "--foreground", "--vnc-auth", "none", "--web-listen", "127.0.0.1"]
