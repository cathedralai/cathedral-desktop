#!/usr/bin/env python3
"""Unit & local-sim tests for live_bench scoring/comparison and the 2-command bench/promote loop."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "sdk" / "tests"))
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import desktop_bench  # noqa: E402
import desktop_promote  # noqa: E402
import live_bench  # noqa: E402

SAMPLE_DIGEST = "ghcr.io/cathedralai/cathedral-desktop@sha256:" + ("a" * 64)
PREV_DIGEST = "ghcr.io/cathedralai/cathedral-desktop@sha256:" + ("b" * 64)


def _fake_report(label: str, *, create_ms: float, step_ms: float, gate_ok: bool = True) -> dict:
    run = {
        "run": 1,
        "sandbox_id": "sbx_1",
        "steps_ok": gate_ok,
        "receipts_verified": gate_ok,
        "cleanup_confirmed": gate_ok,
        "security_gate": {"passed": gate_ok, "simulated": False, "failures": [] if gate_ok else ["mock failure"]},
        "timings_ms": {
            "create_ms": create_ms,
            "step1_screenshot_ms": step_ms,
            "step2_click_ms": step_ms,
            "step3_type_ms": step_ms,
            "step4_key_ms": step_ms,
            "step5_scroll_with_shot_ms": step_ms * 1.2,
            "delete_ms": 100.0,
        },
    }
    return {
        "schema": "cathedral_desktop_bench_v1",
        "recorded_at": "2026-12-12T19:00:00Z",
        "mode": "live",
        "label": label,
        "summary": live_bench.summarize([run]),
        "runs": [run],
    }


class TestBenchAndPromote(unittest.TestCase):
    def test_faster_candidate_beats_baseline_and_passes_gate(self) -> None:
        base = _fake_report("prod-baseline", create_ms=4000.0, step_ms=300.0)
        cand = _fake_report("pr-142", create_ms=2000.0, step_ms=150.0)
        comp = live_bench.compare_reports(base, cand, min_improvement_pct=10.0)
        self.assertTrue(comp["gate_passed"])
        self.assertTrue(comp["promotable"])
        self.assertGreater(comp["score_delta_pct"], 50.0)
        table = live_bench.format_comparison(comp)
        self.assertIn("PROMOTABLE", table)
        self.assertIn("pr-142", table)

    def test_failed_safety_gate_blocks_promotion_even_if_faster(self) -> None:
        base = _fake_report("prod-baseline", create_ms=4000.0, step_ms=300.0)
        cand = _fake_report("pr-bad", create_ms=500.0, step_ms=50.0, gate_ok=False)
        comp = live_bench.compare_reports(base, cand)
        self.assertFalse(comp["gate_passed"])
        self.assertFalse(comp["promotable"])
        self.assertEqual(cand["summary"]["score"], 0.0)
        self.assertTrue(comp["gate_failures"])

    def test_local_sim_end_to_end_baseline_compare_and_history(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rc_base = desktop_bench.main(["--bench-dir", tmp, "baseline", "--n", "1", "--local-sim"])
            self.assertEqual(rc_base, 0)
            self.assertTrue((Path(tmp) / "baseline.json").exists())

            rc_cmp = desktop_bench.main([
                "--bench-dir", tmp,
                "compare", "--pr", "142", "--n", "1", "--min-improvement-pct", "-100", "--local-sim",
            ])
            self.assertEqual(rc_cmp, 0)
            cand_path = Path(tmp) / "candidates" / "pr-142.json"
            self.assertTrue(cand_path.exists())

            hist = json.loads((Path(tmp) / "history.json").read_text(encoding="utf-8"))
            self.assertEqual(len(hist), 2)
            self.assertEqual(hist[0]["kind"], "baseline")
            self.assertEqual(hist[1]["kind"], "candidate")
            self.assertEqual(hist[1]["pr"], 142)

            rc_hist = desktop_bench.main(["--bench-dir", tmp, "history"])
            self.assertEqual(rc_hist, 0)

    def test_promote_guardrails_require_digest_passing_report_and_confirm_prod(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bench_dir = Path(tmp)
            cand_dir = bench_dir / "candidates"
            cand_dir.mkdir(parents=True)

            base = _fake_report("prod-baseline", create_ms=4000.0, step_ms=300.0)
            cand = _fake_report("pr-142", create_ms=2000.0, step_ms=150.0)
            cand["comparison"] = live_bench.compare_reports(base, cand)
            (cand_dir / "pr-142.json").write_text(json.dumps(cand), encoding="utf-8")

            # Mutable tag rejected
            rc_bad_tag = desktop_promote.main([
                "--bench-dir", tmp, "--pr", "142", "--target", "escape",
                "--digest", "ghcr.io/cathedralai/cathedral-desktop:latest",
            ])
            self.assertEqual(rc_bad_tag, 2)

            # Prod refuses --execute and --force (release handoff is print-only for Mr Spock)
            rc_prod_exec = desktop_promote.main([
                "--bench-dir", tmp, "--pr", "142", "--target", "prod", "--digest", SAMPLE_DIGEST, "--execute",
            ])
            self.assertEqual(rc_prod_exec, 2)
            rc_prod_force = desktop_promote.main([
                "--bench-dir", tmp, "--pr", "142", "--target", "prod", "--digest", SAMPLE_DIGEST, "--force",
            ])
            self.assertEqual(rc_prod_force, 2)

            # Plan never includes `gh pr merge` (merging stays in the review/release flow)
            plan = desktop_promote.build_promotion_plan(digest=SAMPLE_DIGEST, target="escape")
            self.assertFalse(any("merge" in cmd for cmd in plan))

            # Escape dry-run succeeds cleanly
            rc_escape_dry = desktop_promote.main([
                "--bench-dir", tmp, "--pr", "142", "--target", "escape", "--digest", SAMPLE_DIGEST,
            ])
            self.assertEqual(rc_escape_dry, 0)

            # Prod print-only handoff plan succeeds without --execute
            rc_prod_handoff = desktop_promote.main([
                "--bench-dir", tmp, "--pr", "142", "--target", "prod", "--digest", SAMPLE_DIGEST,
            ])
            self.assertEqual(rc_prod_handoff, 0)

            # Rollback dry-run reads previous_digest
            desktop_promote.save_rollback(
                bench_dir / "rollback.json",
                target="escape",
                previous_digest=PREV_DIGEST,
                new_digest=SAMPLE_DIGEST,
                pr=142,
            )
            rc_rb = desktop_promote.main(["--bench-dir", tmp, "--rollback", "--target", "escape"])
            self.assertEqual(rc_rb, 0)


if __name__ == "__main__":
    unittest.main()
