#!/usr/bin/env bash
# Boot one sealed desktop box under SEV-SNP for a chip check, console on stdout, for
# tee/client/combined_check.py --launch. See RUNBOOK-chip-check.md.
#
#   launch-chip-box.sh DIR TLS_PORT STREAM_PORT
#
# DIR holds manifest.json (tee/build/manifests shape), the firmware, kernel and initrd it names, and the
# tee-rootfs build outputs (desktop.squashfs, desktop.verity, desktop.dm-create, desktop.sha256 and the
# files it lists). Every measured setting comes from the manifest, so the boot cannot drift from the
# fingerprint it is checked against; a wrong file is refused before QEMU starts.
#
# Nothing per box rides on the measured launch. The box gets QEMU user networking with its two ports
# forwarded on 127.0.0.1 only: no tap, bridge or DHCP change on the host, and nothing reachable from
# outside it. The runner reaches the box with --host 127.0.0.1.
#
# DRY_RUN=1 runs the checks, then prints the QEMU argv one per line instead of booting.
set -euo pipefail

[ $# -eq 3 ] || { echo "usage: $0 DIR TLS_PORT STREAM_PORT" >&2; exit 2; }
dir=$(cd "$1" && pwd)
tls=$2
stream=$3
for p in "$tls" "$stream"; do
  [[ "$p" =~ ^[0-9]+$ ]] && [ "$p" -ge 1024 ] && [ "$p" -le 65535 ] || { echo "bad port: $p" >&2; exit 2; }
done
VCPUS=2  # the manifest must carry a fingerprint for this count; the count is measured

vars=$(python3 -I - "$dir/manifest.json" "$VCPUS" <<'PY'
import hashlib, json, os, shlex, sys

path, vcpus = sys.argv[1], sys.argv[2]
d = os.path.dirname(path)
m = json.load(open(path))
L = m["launch"]

def need(ok, why):
    if not ok:
        sys.exit(f"launch-chip-box: {why}")

need(m["tool"]["mode"] == "snp", "manifest tool.mode is not snp")
need(L["vmm_type"] == "QEMU", "manifest vmm_type is not QEMU")
need(L["kernel_hashes"] is True, "manifest kernel_hashes is not true")
need(vcpus in m["expected"], f"manifest has no expected fingerprint for {vcpus} vCPUs")

for key in ("firmware", "kernel", "initrd"):
    f = os.path.join(d, m["inputs"][key]["file"])
    need(os.path.isfile(f), f"{key} {f} is missing")
    with open(f, "rb") as fh:
        got = hashlib.file_digest(fh, "sha256").hexdigest()
    want = m["inputs"][key]["sha256"]
    need(got == want, f"{key} {f} has sha256 {got}, the manifest says {want}")
    print(f"{key}={shlex.quote(f)}")

# The rootfs in DIR must be the build the manifest's command line names, or dm-verity refuses it at boot.
with open(os.path.join(d, "desktop.dm-create")) as fh:
    dm = fh.read().rstrip("\n")
need(f'dm-mod.create="{dm}"' in m["cmdline"], "desktop.dm-create in DIR is not the rootfs the manifest's cmdline names")

for key, value in (("cpu", L["vcpu_type"]), ("policy", L["policy"]), ("cmdline", m["cmdline"])):
    print(f"{key}={shlex.quote(value)}")
PY
)
eval "$vars"

# stdout is the box console the runner reads, so the checker's own lines go to stderr.
(cd "$dir" && sha256sum -c --quiet desktop.sha256 >&2) || { echo "launch-chip-box: desktop.sha256 does not match DIR" >&2; exit 1; }

# cbitpos=51 and reduced-phys-bits=1 are AMD EPYC 9004 (Genoa) values. They are not measured, but a
# wrong C-bit position does not boot.
args=(
  qemu-system-x86_64 -name "tee-chip-box-$tls" -nodefaults -no-user-config -enable-kvm
  -cpu "$cpu" -smp "$VCPUS" -m 4G
  -machine q35,confidential-guest-support=sev0,memory-backend=ram1
  -object memory-backend-memfd,id=ram1,size=4G,share=true,prealloc=false
  -object "sev-snp-guest,id=sev0,policy=$policy,cbitpos=51,reduced-phys-bits=1,kernel-hashes=on"
  -bios "$firmware" -kernel "$kernel" -initrd "$initrd" -append "$cmdline"
  -drive "file=$dir/desktop.squashfs,if=virtio,format=raw,readonly=on"
  -drive "file=$dir/desktop.verity,if=virtio,format=raw,readonly=on"
  -chardev stdio,id=s0,signal=off -serial chardev:s0
  -netdev "user,id=n0,hostfwd=tcp:127.0.0.1:$tls-:8443,hostfwd=tcp:127.0.0.1:$stream-:8444"
  -device virtio-net-pci,netdev=n0,disable-legacy=on,iommu_platform=true,romfile=
  -display none -vga none -no-reboot
)

if [ "${DRY_RUN:-}" = 1 ]; then
  printf '%s\n' "${args[@]}"
  exit 0
fi
exec "${args[@]}"
