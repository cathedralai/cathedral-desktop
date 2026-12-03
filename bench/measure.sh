#!/bin/bash
# M-S bench (AB#894): run on the sealed hotel's HOST, as root (the hotel key file is root-only).
#   measure.sh --sealed-env /srv/sealed-hotel-4/sealed.env --expect-hotel nc-miner-test \
#              --image ghcr.io/cathedralai/cathedral-desktop@sha256:<digest> --out /root/bench-m-s/run.tsv [options]
#   measure.sh --summary /root/bench-m-s/run.tsv
# All options: measure.sh --help. Needs bash, python3 (stdlib only) and, for --guest-ssh, ssh.
# The script calls only the hotel API of the guest named in sealed.env; see hotel_bench.py.
set -euo pipefail
HERE=$(cd "$(dirname "$0")" && pwd)
command -v python3 >/dev/null || { echo "python3 is required on the host" >&2; exit 1; }
exec python3 -I "$HERE/hotel_bench.py" "$@"
