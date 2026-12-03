# The pool variant of the prebuilt desktop (AB#894): the image the root Dockerfile builds, named by its
# digest, with only CMD changed. Same layers and the same config otherwise. The root Dockerfile, its CMD
# and its tag are not touched by this file.
#
# A pooled (ready) room starts deny_all and keeps no egress until it is claimed, and its viewer reaches
# the desktop through the broker's authenticated per-guest port, never a public link. So:
#   - no --tunnel: no cloudflared, no public URL, nothing to reach before the claim;
#   - --vnc-auth none: desktop-up allows it "only where something else is the gate". Here the gate is the
#     sealed room and the broker's per-guest port. VNC (5901) and the page (6080) stay on localhost;
#   - --foreground: checks readiness and supervises. /run/desktop/state reads "ready" once the display,
#     the page and an RFB greeting answer; the hotel's ready probe reads that file.
#
# BASE has no default, so a build without it fails. The publish workflow passes the digest it just pushed;
# CI passes the image it just built.
ARG BASE
FROM ${BASE}
CMD ["desktop-up", "--foreground", "--vnc-auth", "none"]
