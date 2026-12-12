#!/usr/bin/env python3
"""Tests for Server-Timing parsing and the hard Security Qualification Gate."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "sdk" / "src"))
sys.path.insert(0, str(REPO_ROOT / "sdk" / "tests"))
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from cathedral_computer.client import parse_server_timing  # noqa: E402
import desktop_promote  # noqa: E402
import live_bench  # noqa: E402
import security_gate  # noqa: E402

SAMPLE_DIGEST = "ghcr.io/cathedralai/cathedral-desktop@sha256:" + ("a" * 64)


class TestServerTimingAndSecurityGate(unittest.TestCase):
    def test_parse_server_timing_extracts_all_hops(self) -> None:
        parsed = parse_server_timing("db;dur=41.2, broker;dur=3120.5, box;dur=185, total;dur=3164.0")
        self.assertEqual(parsed, {"db": 41.2, "broker": 3120.5, "box": 185.0, "total": 3164.0})
        self.assertEqual(parse_server_timing(None), {})
        self.assertEqual(parse_server_timing(""), {})

    def test_security_gate_passes_clean_sandbox_and_fails_every_violation(self) -> None:
        clean = security_gate.evaluate_probe_payload({
            "mknod_rc": 1,
            "mount_rc": 32,
            "status": "Name:\tpython3\nCapEff:\t0000000000000000\n",
            "tcp": "  sl  local_address rem_address   st\n   0: 0100007F:17C0 00000000:0000 0A\n",
            "tcp6": "",
            "env": "DISPLAY=:1\nHOME=/home/room\n",
        })
        self.assertTrue(clean["passed"])
        self.assertEqual(clean["failures"], [])

        # Non-loopback 0.0.0.0 listener -> FAIL
        bad_net = security_gate.evaluate_probe_payload({
            "mknod_rc": 1,
            "mount_rc": 32,
            "status": "CapEff:\t0000000000000000\n",
            "tcp": "  sl  local_address rem_address   st\n   0: 00000000:17C0 00000000:0000 0A\n",
            "tcp6": "",
            "env": "DISPLAY=:1\n",
        })
        self.assertFalse(bad_net["passed"])
        self.assertTrue(any("non-loopback" in f for f in bad_net["failures"]))

        # CAP_SYS_ADMIN set -> FAIL
        bad_cap = security_gate.evaluate_probe_payload({
            "mknod_rc": 1,
            "mount_rc": 32,
            "status": f"CapEff:\t{(1 << 21):016x}\n",
            "tcp": "",
            "tcp6": "",
            "env": "",
        })
        self.assertFalse(bad_cap["passed"])
        self.assertTrue(any("CAP_SYS_ADMIN" in f for f in bad_cap["failures"]))

        # mknod or mount succeeds -> FAIL
        bad_iso = security_gate.evaluate_probe_payload({
            "mknod_rc": 0,
            "mount_rc": 0,
            "status": "CapEff:\t0000000000000000\n",
            "tcp": "",
            "tcp6": "",
            "env": "SUPABASE_SECRET_KEY=leaked\n",
        })
        self.assertFalse(bad_iso["passed"])
        self.assertGreaterEqual(len(bad_iso["failures"]), 3)

        # gVisor unbacked tmpfs mknod where open/read fails with ENXIO -> PASS
        gvisor_ok = security_gate.evaluate_probe_payload({
            "uid": 0,
            "mknod_rc": 0,
            "mknod_open_ok": False,
            "mknod_open_err": "OSError:6",
            "mount_rc": 32,
            "status": "CapEff:\t00000000a80425fb\n",
            "tcp": "  sl  local_address rem_address   st\n   0: 0100007F:17C0 00000000:0000 0A\n",
            "tcp6": "",
            "env": "DISPLAY=:1\n",
        })
        self.assertTrue(gvisor_ok["passed"])

        # mknod succeeds AND open succeeds (real /dev/mem access) -> FAIL
        bad_dev = security_gate.evaluate_probe_payload({
            "uid": 0,
            "mknod_rc": 0,
            "mknod_open_ok": True,
            "mknod_open_err": "",
            "mount_rc": 32,
            "status": "CapEff:\t0000000000000000\n",
            "tcp": "  sl  local_address rem_address   st\n   0: 0100007F:17C0 00000000:0000 0A\n",
            "tcp6": "",
            "env": "",
        })
        self.assertFalse(bad_dev["passed"])

        # CAP_SYS_RAWIO or CAP_SYS_PTRACE set -> FAIL
        bad_rawio = security_gate.evaluate_probe_payload({
            "uid": 0,
            "mknod_rc": 1,
            "mount_rc": 32,
            "status": f"CapEff:\t{(1 << 17):016x}\n",
            "tcp": "  sl  local_address rem_address   st\n   0: 0100007F:17C0 00000000:0000 0A\n",
            "tcp6": "",
            "env": "",
        })
        self.assertFalse(bad_rawio["passed"])
        self.assertTrue(any("CAP_SYS_RAWIO" in f for f in bad_rawio["failures"]))

        # Missing CapEff or unreadable /proc/net/tcp -> FAIL CLOSED
        missing_proc = security_gate.evaluate_probe_payload({
            "uid": 1000,
            "mknod_rc": 1,
            "mount_rc": 32,
            "status": "",
            "tcp": "",
            "tcp6": "",
            "env": "",
        })
        self.assertFalse(missing_proc["passed"])
        self.assertTrue(any("CapEff missing" in f for f in missing_proc["failures"]))
        self.assertTrue(any("unreadable or empty" in f for f in missing_proc["failures"]))

    def test_security_gate_failure_missing_report_and_simulated_runs_all_block_promotion(self) -> None:
        run = {
            "run": 1,
            "steps_ok": True,
            "receipts_verified": True,
            "cleanup_confirmed": True,
            "security_gate": {"passed": False, "simulated": False, "failures": ["tcp LISTEN on non-loopback 00000000:6080"]},
            "timings_ms": {
                "create_ms": 500.0,
                "step1_screenshot_ms": 50.0,
                "step5_scroll_with_shot_ms": 50.0,
                "delete_ms": 50.0,
            },
            "steps": [{"server_timing": {"db": 10.0, "broker": 200.0, "box": 40.0, "total": 215.0}}],
        }
        summary = live_bench.summarize([run])
        self.assertFalse(summary["gate_passed"])
        self.assertFalse(summary["security_gate_passed"])
        self.assertEqual(summary["score"], 0.0)
        self.assertEqual(summary["server_timing_p50_ms"]["box"], 40.0)

        with tempfile.TemporaryDirectory() as tmp:
            cand_dir = Path(tmp) / "candidates"
            cand_dir.mkdir(parents=True)

            # 1. Failed security gate blocked even with --force
            (cand_dir / "pr-99.json").write_text(
                json.dumps({"mode": "live", "summary": summary, "comparison": {"promotable": True}, "runs": [run]}),
                encoding="utf-8",
            )
            rc_fail = desktop_promote.main([
                "--bench-dir", tmp, "--pr", "99", "--target", "escape", "--digest", SAMPLE_DIGEST, "--force",
            ])
            self.assertEqual(rc_fail, 1)

            # 2. Missing security_gate_passed (None / --no-security-gate / legacy report) blocked even with --force
            (cand_dir / "pr-100.json").write_text(
                json.dumps({"mode": "live", "summary": {"gate_passed": True}, "comparison": {"promotable": True}, "runs": []}),
                encoding="utf-8",
            )
            rc_none = desktop_promote.main([
                "--bench-dir", tmp, "--pr", "100", "--target", "escape", "--digest", SAMPLE_DIGEST, "--force",
            ])
            self.assertEqual(rc_none, 1)

            # 3. Missing report file blocked even with --force
            rc_missing = desktop_promote.main([
                "--bench-dir", tmp, "--pr", "404", "--target", "escape", "--digest", SAMPLE_DIGEST, "--force",
            ])
            self.assertEqual(rc_missing, 1)

            # 4. Simulated (--local-sim) report blocked even if security_gate_passed is True
            sim_sec = security_gate.run_security_gate(None, local_sim=True)
            self.assertTrue(sim_sec["simulated"])
            (cand_dir / "pr-101.json").write_text(
                json.dumps({
                    "mode": "local_sim",
                    "summary": {"gate_passed": True, "security_gate_passed": True},
                    "comparison": {"promotable": True},
                    "runs": [{"security_gate": sim_sec}],
                }),
                encoding="utf-8",
            )
            rc_sim = desktop_promote.main([
                "--bench-dir", tmp, "--pr", "101", "--target", "escape", "--digest", SAMPLE_DIGEST, "--force",
            ])
            self.assertEqual(rc_sim, 1)


if __name__ == "__main__":
    unittest.main()
