#!/usr/bin/env python3
"""Tests for the 5-task Desktop Benchmark & Verified Trajectory Bundle Exporter."""

from __future__ import annotations

import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "sdk" / "src"))
sys.path.insert(0, str(REPO_ROOT / "sdk" / "tests"))
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import desktop_bench  # noqa: E402
import desktop_tasks  # noqa: E402


class TestDesktopTasks(unittest.TestCase):
    def test_five_task_suite_produces_verified_trajectory_bundle_in_local_sim(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "bundle"
            rc = desktop_tasks.main(["--out", str(out), "--label", "sim-test", "--local-sim"])
            self.assertEqual(rc, 0)

            manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["schema"], desktop_tasks.SCHEMA_VERSION)
            self.assertEqual(manifest["summary"]["tasks_passed"], 5)
            self.assertEqual(manifest["summary"]["tasks_total"], 5)
            self.assertTrue(manifest["summary"]["gate_passed"])
            self.assertTrue(manifest["summary"]["receipts_verified"])

            jsonl_bytes = (out / "trajectory.jsonl").read_bytes()
            self.assertEqual(hashlib.sha256(jsonl_bytes).hexdigest(), manifest["sha256"])

            lines = [json.loads(line) for line in jsonl_bytes.decode("utf-8").splitlines() if line.strip()]
            self.assertEqual(len(lines), 5)
            gui_ep = next(ep for ep in lines if ep["task_id"] == "task_03_desktop_gui")
            # GUI task saves real frame files referenced by steps
            frame_paths = [s["screenshot_path"] for s in gui_ep["steps"] if s.get("screenshot_path")]
            self.assertGreaterEqual(len(frame_paths), 2)
            for rel in frame_paths:
                self.assertTrue((out / rel).exists(), f"missing frame {rel}")

            card = (out / "DATASET_CARD.md").read_text(encoding="utf-8")
            self.assertIn("task_03_desktop_gui", card)
            self.assertIn(manifest["sha256"], card)

    def test_desktop_bench_tasks_subcommand_works_end_to_end(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "tasks-run"
            rc = desktop_bench.main(["--bench-dir", tmp, "tasks", "--out", str(out), "--local-sim"])
            self.assertEqual(rc, 0)
            self.assertTrue((out / "manifest.json").exists())
            self.assertTrue((out / "trajectory.jsonl").exists())


if __name__ == "__main__":
    unittest.main()
