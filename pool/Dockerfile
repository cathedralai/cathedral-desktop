# The pool variant of the desktop (AB#894): the live desktop image, pinned by digest, plus one layer with
# the updated desktop-up, and its own CMD. The live image is only read here: its layers, digest and tag
# cannot change. Build from the repository root: docker build -f pool/Dockerfile .
#
# A pooled (ready) room starts deny_all and keeps no egress until it is claimed, and its viewer reaches
# the desktop through an authenticated private port path, never a public link. So:
#   - no --tunnel: no cloudflared, no public URL, nothing to reach before the claim;
#   - --vnc-auth none: desktop-up allows it "only where something else is the gate". Here the gate is
#     the sealed room and the authenticated port path, which dials 127.0.0.1 inside the room;
#   - --web-listen 127.0.0.1: the page's web server (websockify, 6080) binds localhost only. Without it,
#     websockify binds every address. VNC (5901) is localhost only in every mode;
#   - --foreground: checks readiness and supervises. /run/desktop/state reads "ready" once the display,
#     the page and an RFB greeting answer; the hotel's ready probe reads that file.
#
# The live image is cathedral-desktop 3a7bbe71 (desktop PR32, publish run 45485629321), the digest the
# API and the hotel allowlist pin. desktop-up here is this repository's: since 3a7bbe71 it also gained
# --compositor (picom off unless asked) and --web-listen; desktop-supervise is unchanged.
FROM ghcr.io/cathedralai/cathedral-desktop@sha256:20f01a7562ed9ec894dbb6fb8904ff92b64d9b6c810d5bd3307fa063c2e2ec72
COPY --chmod=755 desktop/desktop-up /usr/local/bin/desktop-up
CMD ["desktop-up", "--foreground", "--vnc-auth", "none", "--web-listen", "127.0.0.1"]
