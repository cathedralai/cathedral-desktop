#!/usr/bin/env python3
"""Command 2 of the miner -> Cathedral desktop promotion loop.

Safe-by-default promotion helper for a benchmark-verified desktop digest:
  - Never merges PRs (merging stays strictly in the PASS-at-head review/release flow).
  - Dry-run by default (pass --execute to apply --target escape pin changes).
  - Refuses promotion unless the candidate benchmark JSON passed the hard safety gate
    AND beat the saved baseline (unless --force is passed explicitly for --target escape).
  - Production (--target prod) is ALWAYS print-only: it outputs a release handoff plan
    for Mr Spock's release window and refuses --force or direct mutation of prod env vars.
  - Saves the previous digest into evidence/benchmarks/rollback.json for 1-command escape rollback.

Usage:
  # Dry-run promotion of PR #142's digest to Escape Room canary:
  python3 scripts/desktop_promote.py --pr 142 --target escape --digest ghcr.io/cathedralai/cathedral-desktop@sha256:...

  # Apply promotion to Escape Room canary (after PR is merged & digest published):
  python3 scripts/desktop_promote.py --pr 142 --target escape --digest ghcr.io/cathedralai/cathedral-desktop@sha256:... --execute

  # Print production release handoff plan for Mr Spock (always print-only):
  python3 scripts/desktop_promote.py --pr 142 --target prod --digest ghcr.io/cathedralai/cathedral-desktop@sha256:...

  # Roll back Escape Room canary to previous digest:
  python3 scripts/desktop_promote.py --rollback --target escape --execute
"""

from __future__ import annotations

import argparse
import datetime
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_BENCH_DIR = REPO_ROOT / "evidence" / "benchmarks"
DIGEST_IMAGE_RE = re.compile(r"^ghcr\.io/cathedralai/cathedral-desktop@sha256:[0-9a-f]{64}$")

TARGET_ENV_VARS: dict[str, str] = {
    "escape": "CATHEDRAL_ESCAPE_DESKTOP_IMAGE",
    "prod": "CATHEDRAL_DESKTOP_IMAGE",
}

PROD_HANDOFF_NOTICE = (
    "NOTE: --target prod is print-only. Production config changes (CATHEDRAL_DESKTOP_IMAGE) "
    "are applied by Mr Spock in a named release window after Escape canary verification "
    "(protecting customer pins: yuBot 919e2b5b, Reliquary, Const, CATHEDRAL_DESKTOP_POOL_START_PIN=5807abd7)."
)


def validate_digest_ref(ref: str) -> str:
    clean = ref.strip()
    if not DIGEST_IMAGE_RE.fullmatch(clean):
        raise ValueError(
            "digest must match ghcr.io/cathedralai/cathedral-desktop@sha256:<64 lowercase hex>, "
            f"got: {ref!r}"
        )
    return clean


def verify_candidate_report(report_path: Path, *, allow_force: bool = False) -> dict[str, Any]:
    """Verify candidate benchmark & hard security qualification report before promotion.

    Hard, unbypassable gates (never skipped even with ``--force``):
    - Candidate report JSON must exist.
    - Report must come from a live run (not ``mode == "local_sim"`` and no simulated security gate).
    - ``summary.security_gate_passed`` must be strictly ``True`` (missing/None/False are all refused).
    - ``summary.gate_passed`` must be strictly ``True``.
    ``--force`` (on ``--target escape`` only) may only override the score-improvement threshold.
    """
    if not report_path.exists():
        raise FileNotFoundError(
            f"Candidate benchmark report not found at {report_path}. "
            "Run `python3 scripts/desktop_bench.py compare --pr <N> --image <digest>` first."
        )
    data = json.loads(report_path.read_text(encoding="utf-8"))
    summary = data.get("summary") or {}
    comp = data.get("comparison") or {}
    runs = data.get("runs") or []

    if data.get("mode") == "local_sim" or any(
        isinstance(r.get("security_gate"), dict) and r["security_gate"].get("simulated") is True
        for r in runs
    ):
        raise RuntimeError(
            "Refusing promotion: simulated (--local-sim) benchmark reports cannot qualify a live image."
        )

    sec_ok = summary.get("security_gate_passed")
    if sec_ok is not True:
        failures = "; ".join(summary.get("gate_failures") or ["security qualification gate missing or failed"])
        raise RuntimeError(
            f"Refusing promotion: HARD SECURITY GATE REQUIRED ({failures}). Cannot be bypassed."
        )

    gate_ok = bool(summary.get("gate_passed", False))
    if not gate_ok:
        failures = "; ".join(summary.get("gate_failures") or ["unknown gate failure"])
        raise RuntimeError(f"Refusing promotion: safety gate FAILED ({failures}).")

    promotable = bool(comp.get("promotable", False))
    if not promotable and not allow_force:
        delta = comp.get("score_delta_pct")
        raise RuntimeError(
            f"Refusing promotion: candidate did not beat baseline (score delta: {delta}%). "
            "Pass --force to override on --target escape."
        )
    return data


def save_rollback(rollback_path: Path, *, target: str, previous_digest: str | None, new_digest: str, pr: int | None) -> None:
    rollback_path.parent.mkdir(parents=True, exist_ok=True)
    state: dict[str, Any] = {}
    if rollback_path.exists():
        try:
            loaded = json.loads(rollback_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                state = loaded
        except Exception:
            state = {}
    state[target] = {
        "updated_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "env_var": TARGET_ENV_VARS[target],
        "previous_digest": previous_digest,
        "current_digest": new_digest,
        "pr": pr,
    }
    rollback_path.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")


def build_promotion_plan(
    *,
    digest: str,
    target: str,
    publish_target: str | None = None,
) -> list[list[str]]:
    """Build post-merge promotion commands. Never includes PR merge (handled by review/release flow)."""
    env_var = TARGET_ENV_VARS[target]
    cmds: list[list[str]] = []
    if publish_target:
        cmds.append([
            "gh", "workflow", "run", "publish-image.yml",
            "--repo", "cathedralai/cathedral-desktop",
            "--ref", "main",
            "-f", f"target={publish_target}",
        ])
    cmds.append(["railway", "variables", "--set", f"{env_var}={digest}"])
    return cmds


def _run_commands(cmds: list[list[str]], *, execute: bool, print_only_reason: str | None = None) -> int:
    effective_execute = execute and print_only_reason is None
    mode = "EXECUTING" if effective_execute else ("RELEASE-HANDOFF (PRINT-ONLY)" if print_only_reason else "DRY-RUN")
    if print_only_reason:
        print(f"\n{print_only_reason}")
    print(f"\n[{mode}] Promotion plan ({len(cmds)} step(s)):")
    for idx, cmd in enumerate(cmds, start=1):
        print(f"  {idx}. {' '.join(cmd)}")
        if effective_execute:
            proc = subprocess.run(cmd, check=False)
            if proc.returncode != 0:
                print(f"ERROR: step {idx} exited with code {proc.returncode}", file=sys.stderr)
                return int(proc.returncode)
    if not effective_execute and not print_only_reason:
        print("\nRe-run with --execute to apply these steps to Escape canary.")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Safely promote a merged, benchmarked desktop digest to Escape canary or print a prod release handoff plan."
    )
    ap.add_argument("--bench-dir", default=str(DEFAULT_BENCH_DIR))
    ap.add_argument("--target", choices=tuple(TARGET_ENV_VARS.keys()), default="escape")
    ap.add_argument("--pr", type=int, default=None, help="PR number used to locate candidates/pr-<N>.json (never auto-merged)")
    ap.add_argument("--digest", default=None, help="Immutable image digest (ghcr.io/cathedralai/cathedral-desktop@sha256:...)")
    ap.add_argument("--previous-digest", default=None, help="Current digest to record for 1-command rollback")
    ap.add_argument("--report", default=None, help="Override path to candidate benchmark JSON")
    ap.add_argument("--publish-target", choices=("desktop", "pool", "pool-sway"), default=None, help="Optional publish-image.yml workflow trigger from main")
    ap.add_argument("--rollback", action="store_true", help="Roll back target to previous_digest from rollback.json")
    ap.add_argument("--force", action="store_true", help="Bypass benchmark improvement check (--target escape only; refused on prod)")
    ap.add_argument("--execute", action="store_true", help="Apply steps for --target escape (--target prod is always print-only)")
    args = ap.parse_args(argv)

    bench_dir = Path(args.bench_dir)
    rollback_path = bench_dir / "rollback.json"

    if args.target == "prod" and args.force:
        print("ERROR: --force cannot be combined with --target prod.", file=sys.stderr)
        return 2

    if args.target == "prod" and args.execute:
        print(
            "ERROR: --execute is refused for --target prod. Re-run without --execute to print the release handoff plan for Mr Spock.",
            file=sys.stderr,
        )
        return 2

    if args.rollback:
        if not rollback_path.exists():
            print(f"ERROR: no rollback record at {rollback_path}", file=sys.stderr)
            return 2
        state = json.loads(rollback_path.read_text(encoding="utf-8"))
        rec = state.get(args.target) or {}
        prev = rec.get("previous_digest")
        if not prev:
            print(f"ERROR: no previous_digest recorded for target={args.target}", file=sys.stderr)
            return 2
        prev = validate_digest_ref(prev)
        cmds = [["railway", "variables", "--set", f"{TARGET_ENV_VARS[args.target]}={prev}"]]
        return _run_commands(
            cmds,
            execute=args.execute,
            print_only_reason=PROD_HANDOFF_NOTICE if args.target == "prod" else None,
        )

    if not args.digest:
        print("ERROR: --digest ghcr.io/cathedralai/cathedral-desktop@sha256:<64 hex> is required.", file=sys.stderr)
        return 2
    try:
        digest = validate_digest_ref(args.digest)
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    report_path = Path(args.report) if args.report else (
        bench_dir / "candidates" / (f"pr-{args.pr}.json" if args.pr else "candidate.json")
    )
    try:
        report = verify_candidate_report(report_path, allow_force=args.force)
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    comp = report.get("comparison") or {}
    if comp:
        print(
            f"Verified benchmark report ({report_path.name}): "
            f"score {comp.get('baseline_score')} -> {comp.get('candidate_score')} "
            f"({comp.get('score_delta_pct')}%), gate=PASS"
        )

    cmds = build_promotion_plan(
        digest=digest,
        target=args.target,
        publish_target=args.publish_target,
    )
    rc = _run_commands(
        cmds,
        execute=args.execute,
        print_only_reason=PROD_HANDOFF_NOTICE if args.target == "prod" else None,
    )
    if rc == 0 and args.execute and args.target != "prod":
        save_rollback(
            rollback_path,
            target=args.target,
            previous_digest=args.previous_digest,
            new_digest=digest,
            pr=args.pr,
        )
        print(f"\nSaved rollback record to {rollback_path}.")
        print(f"Record new baseline next: python3 scripts/desktop_bench.py baseline --label post-pr-{args.pr or 'promote'}")
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
