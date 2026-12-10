# Runbook: chip check of a desktop TEE build on any SNP host

Confirms on real hardware that a rootfs build boots under SEV-SNP with the fingerprint its manifest
computed. One box, 2 vCPU, 4 GiB, about 15 minutes. Needs Toby's or Fred's words for the named host.
Touches no tap, bridge, DHCP, other QEMU unit or customer room: the box uses QEMU user networking with
its ports on 127.0.0.1 only.

## Before

- On the host: the capacity ledger check, free memory, and the SNP guest count. Stop if the host is
  short on either or the guest count is near the ASID limit.
  ```
  free -g; pgrep -fa qemu-system | grep -c sev-snp; cat /sys/module/kvm_amd/parameters/sev_snp
  ```
- The host's QEMU and OVMF must be the manifest's `launch.qemu` and firmware source, or the number
  can differ. The runner needs Python 3.11+ with `cryptography`. The mint key must be the pair of
  `tee/fixtures/ticket.pub` in this build, or boxd refuses the job.
  ```
  qemu-system-x86_64 --version; dpkg -l ovmf-amdsev | tail -1; python3 -c "import cryptography"
  ```
- Post the host and why in Core before the first host step.

## Folder (one per run, removed after)

Set it in every shell that runs a step below; the cleanup refuses to run without it.
```
export DIR=/root/tee-chip-<date>
```
`$DIR` holds:
- `manifest.json`: the build's manifest (its `cmdline` carries the rootfs root hash; `expected["2"]` is the computed fingerprint);
- the firmware, kernel and initrd the manifest names, from `c48-boot-artifacts-20261110`;
- the tee-rootfs build outputs: `desktop.squashfs`, `desktop.verity`, `desktop.dm-create`, `desktop.roothash`, `desktop.manifest`, `desktop.sha256`;
- `tee/` from main (the runner and this script), a static `hello` binary, and the ticket mint key (mode 0600);
- `fingerprint.txt`: `python3 -c "import json;print(json.load(open('$DIR/manifest.json'))['expected']['2'])" > $DIR/fingerprint.txt`.

`DRY_RUN=1 bash $DIR/tee/rootfs/launch-chip-box.sh $DIR 18443 18444` checks every file against the
manifest and prints the QEMU line without booting.

## Run

```
: "${DIR:?set DIR first}"; cd "$DIR" && python3 tee/client/combined_check.py --boxes 1 --wait-desktop \
  --launch "bash $DIR/tee/rootfs/launch-chip-box.sh $DIR {tls_port} {stream_port}" \
  --tls-port 18443 --stream-port 18444 --host 127.0.0.1 \
  --fingerprint-file $DIR/fingerprint.txt --ticket-key $DIR/ticket.key \
  --binary $DIR/hello --expect-output 'hello' --json-out $DIR/result.json
```

`--boxes 1` with no tampered box exits 2 (INCOMPLETE) by design: a smoke check, not AB#364 evidence.
Pass means `result.json` shows the box's MEASUREMENT accepted against `fingerprint.txt`, a desktop
uptime, and the job output.

## After

The runner halts the box's process group on exit, including on TERM, HUP and Ctrl-C. Then copy
`result.json` off, and run this on the host, as is:
```
( : "${DIR:?set DIR first}"; pkill -KILL -f "^qemu-system-x86_64 -name tee-chip-box-"; sleep 1
  pgrep -fa "^qemu-system-x86_64 -name tee-chip-box-" || echo clean; rm -rf -- "$DIR"; ls -d "$DIR" 2>&1 )
```
The parentheses make it one unit: with DIR unset, nothing in it runs, so it cannot print `clean`.
It must print `clean` and `No such file or directory`; the copied mint key goes with the folder.

Never match on `$DIR` with `pkill`. Unset, the pattern is empty and matches every process on the host.
Set, it also matches the shell running the line (an `ssh host "..."` one-liner), which then dies
before `rm` runs. The pattern above matches only this script's QEMU (`-name tee-chip-box-<port>`).
