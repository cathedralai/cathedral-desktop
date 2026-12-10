"""launch-chip-box.sh: the QEMU line carries the manifest's measured settings exactly, and wrong files are refused."""
import copy
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

HERE = Path(__file__).resolve().parent
SCRIPT = HERE / "launch-chip-box.sh"
BASE = json.loads((HERE.parent / "build/manifests/run5-example.manifest.json").read_text())
DM = "desktop,,,ro,0 8 verity 1 /dev/vda /dev/vdb 4096 4096 1 0 sha256 " + "ab" * 32 + " " + "cd" * 32


class LaunchChipBoxTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        m = copy.deepcopy(BASE)
        for key in ("firmware", "kernel", "initrd"):
            data = f"fake {key}".encode()
            (self.dir / m["inputs"][key]["file"]).write_bytes(data)
            m["inputs"][key]["sha256"] = hashlib.sha256(data).hexdigest()
        prefix = m["cmdline"].split("dm-mod.create=")[0]
        m["cmdline"] = prefix + f'dm-mod.create="{DM}"'
        self.manifest = m
        self.write_manifest()
        (self.dir / "desktop.dm-create").write_text(DM + "\n")
        sums = []
        for name in ("desktop.squashfs", "desktop.verity", "desktop.roothash", "desktop.manifest"):
            (self.dir / name).write_bytes(name.encode())
        for name in ("desktop.squashfs", "desktop.verity", "desktop.roothash", "desktop.dm-create", "desktop.manifest"):
            sums.append(f"{hashlib.sha256((self.dir / name).read_bytes()).hexdigest()}  {name}\n")
        (self.dir / "desktop.sha256").write_text("".join(sums))

    def tearDown(self):
        self.tmp.cleanup()

    def write_manifest(self):
        (self.dir / "manifest.json").write_text(json.dumps(self.manifest))

    def run_script(self, *ports):
        ports = ports or ("18443", "18444")
        return subprocess.run(["bash", str(SCRIPT), str(self.dir), *ports], capture_output=True, text=True,
                              env={**os.environ, "DRY_RUN": "1"})

    def argv(self):
        r = self.run_script()
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout.rstrip("\n").split("\n")

    def after(self, argv, flag):
        return [argv[i + 1] for i, a in enumerate(argv) if a == flag]

    def test_measured_settings_come_from_the_manifest(self):
        argv = self.argv()
        self.assertEqual(argv[0], "qemu-system-x86_64")
        self.assertEqual(self.after(argv, "-append"), [self.manifest["cmdline"]])  # byte for byte, one argv
        self.assertEqual(self.after(argv, "-cpu"), [self.manifest["launch"]["vcpu_type"]])
        self.assertEqual(self.after(argv, "-smp"), ["2"])
        self.assertIn("2", self.manifest["expected"])
        snp = [o for o in self.after(argv, "-object") if o.startswith("sev-snp-guest,")]
        self.assertEqual(len(snp), 1)
        self.assertIn(f"policy={self.manifest['launch']['policy']},", snp[0])
        self.assertTrue(snp[0].endswith(",kernel-hashes=on"))
        for flag, key in (("-bios", "firmware"), ("-kernel", "kernel"), ("-initrd", "initrd")):
            self.assertEqual(self.after(argv, flag), [str(self.dir / self.manifest["inputs"][key]["file"])])

    def test_rootfs_drives_are_squashfs_then_verity(self):
        """The measured dm-mod.create names /dev/vda for data and /dev/vdb for the hash tree."""
        drives = self.after(self.argv(), "-drive")
        self.assertEqual([d.split(",")[0] for d in drives],
                         [f"file={self.dir}/desktop.squashfs", f"file={self.dir}/desktop.verity"])
        self.assertIn("/dev/vda /dev/vdb", self.manifest["cmdline"])

    def test_the_qemu_name_matches_the_runbook_cleanup_pattern(self):
        argv = self.argv()
        self.assertEqual(argv[:3], ["qemu-system-x86_64", "-name", "tee-chip-box-18443"])
        runbook = (HERE / "RUNBOOK-chip-check.md").read_text()
        self.assertIn('pkill -KILL -f "^qemu-system-x86_64 -name tee-chip-box-"', runbook)
        self.assertNotIn('pkill -f "$DIR"', runbook)

    def test_the_runbook_cleanup_does_nothing_and_claims_nothing_without_dir(self):
        """Run the runbook's cleanup block with DIR unset and pkill/pgrep stubbed: no kill, no rm, no `clean`."""
        runbook = (HERE / "RUNBOOK-chip-check.md").read_text()
        block = runbook.split("## After", 1)[1].split("```", 2)[1].strip("\n")
        self.assertTrue(block.startswith("( "), block)
        stubs = self.dir / "stubs"
        stubs.mkdir()
        for name in ("pkill", "pgrep", "rm", "sleep"):
            (stubs / name).write_text(f"#!/bin/sh\necho {name}-called >> {self.dir}/calls\nexit 1\n")
            (stubs / name).chmod(0o755)
        env = {k: v for k, v in os.environ.items() if k != "DIR"}
        env["PATH"] = f"{stubs}:{env['PATH']}"
        for shell_args in (["bash", "-c", block], ["bash", "--norc", "-ic", block]):
            r = subprocess.run(shell_args, capture_output=True, text=True, env=env)
            self.assertNotIn("clean", r.stdout, shell_args)
            self.assertIn("set DIR first", r.stderr, shell_args)
        self.assertFalse((self.dir / "calls").exists(), (self.dir / "calls").read_text() if (self.dir / "calls").exists() else "")

    def test_network_is_loopback_forwards_only(self):
        argv = self.argv()
        self.assertEqual(self.after(argv, "-netdev"),
                         ["user,id=n0,hostfwd=tcp:127.0.0.1:18443-:8443,hostfwd=tcp:127.0.0.1:18444-:8444"])
        self.assertFalse(any("tap" in a for a in argv))

    def test_a_wrong_kernel_is_refused(self):
        (self.dir / self.manifest["inputs"]["kernel"]["file"]).write_bytes(b"other kernel")
        r = self.run_script()
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("kernel", r.stderr)
        self.assertEqual(r.stdout, "")

    def test_a_rootfs_from_another_build_is_refused(self):
        (self.dir / "desktop.dm-create").write_text(DM.replace("ab" * 32, "ef" * 32) + "\n")
        r = self.run_script()
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("not the rootfs", r.stderr)

    def test_a_changed_rootfs_file_is_refused(self):
        (self.dir / "desktop.squashfs").write_bytes(b"changed")
        r = self.run_script()
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(r.stdout, "")

    def test_a_manifest_without_this_vcpu_count_is_refused(self):
        self.manifest["expected"] = {"4": "0" * 96}
        self.write_manifest()
        r = self.run_script()
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("2 vCPUs", r.stderr)

    def test_bad_ports_are_refused(self):
        for ports in (("80", "18444"), ("18443", "x"), ("18443", "70000")):
            r = self.run_script(*ports)
            self.assertEqual(r.returncode, 2, ports)


if __name__ == "__main__":
    unittest.main()
