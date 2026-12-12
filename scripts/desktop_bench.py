#!/usr/bin/env python3
"""Command 1 of the miner -> Cathedral desktop promotion loop.

Usage:
  # Capture current prod baseline (writes evidence/benchmarks/baseline.json + history.json)
  python3 scripts/desktop_bench.py baseline --n 3

  # Benchmark a candidate miner PR/image head-to-head against prod baseline
  python3 scripts/desktop_bench.py compare --pr 142 --image ghcr.io/cathedralai/cathedral-desktop@sha256:... --n 3

  # Print the performance improvement timeline
  python3 scripts/desktop_bench.py history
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
LIVE_BENCH = REPO_ROOT / "sdk" / "tests" / "live_bench.py"
DESKTOP_TASKS = REPO_ROOT / "sdk" / "tests" / "desktop_tasks.py"
DEFAULT_BENCH_DIR = REPO_ROOT / "evidence" / "benchmarks"
DIGEST_IMAGE_RE = re.compile(r"^[a-z0-9._/-]+@sha256:[0-9a-f]{64}$")


def validate_candidate_image(image: str) -> str:
    clean = image.strip()
    if not DIGEST_IMAGE_RE.fullmatch(clean):
        raise ValueError(
            "candidate --image must be an immutable digest ref (<repo>@sha256:<64 hex chars>), "
            f"got: {image!r}"
        )
    return clean


def current_git_sha() -> str:
    try:
        out = subprocess.check_output(
            ["git", "-C", str(REPO_ROOT), "rev-parse", "--short=12", "HEAD"],
            stderr=subprocess.DEVNULL,
            text=True,
        )
        return out.strip()
    except Exception:
        return "unknown"


def append_history(history_path: Path, report: dict[str, Any], *, pr: int | None = None, kind: str = "baseline") -> dict[str, Any]:
    history_path.parent.mkdir(parents=True, exist_ok=True)
    if history_path.exists():
        entries = json.loads(history_path.read_text(encoding="utf-8"))
        if not isinstance(entries, list):
            entries = []
    else:
        entries = []

    summary = report.get("summary") or {}
    metrics = summary.get("metrics_ms") or {}
    comp = report.get("comparison") or {}
    entry = {
        "recorded_at": report.get("recorded_at") or datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "kind": kind,
        "label": report.get("label") or kind,
        "pr": pr,
        "git_sha": report.get("git_sha"),
        "image": report.get("image"),
        "mode": report.get("mode"),
        "create_p50_ms": (metrics.get("create_ms") or {}).get("p50"),
        "steps_p50_ms": (summary.get("all_steps_ms") or {}).get("p50"),
        "turn_p50_ms": (metrics.get("step5_scroll_with_shot_ms") or {}).get("p50"),
        "score": summary.get("score"),
        "score_delta_pct": comp.get("score_delta_pct"),
        "gate_passed": bool(summary.get("gate_passed", False)),
        "promotable": comp.get("promotable") if comp else None,
    }
    entries.append(entry)
    history_path.write_text(json.dumps(entries, indent=2) + "\n", encoding="utf-8")
    return entry


def format_history(entries: list[dict[str, Any]]) -> str:
    if not entries:
        return "No desktop benchmark history recorded yet. Run: python3 scripts/desktop_bench.py baseline"
    header = (
        f"{'Date (UTC)':<20} {'Kind':<10} {'Label':<18} {'PR':>5} "
        f"{'Create p50':>11} {'Step p50':>10} {'Score':>8} {'Delta':>8} {'Gate':<6}"
    )
    rule = "-" * len(header)
    lines = [header, rule]
    for e in entries:
        dt = str(e.get("recorded_at") or "")[:19].replace("T", " ")
        kind = str(e.get("kind") or "")[:10]
        label = str(e.get("label") or "")[:18]
        pr_s = f"#{e['pr']}" if e.get("pr") else "-"
        c_ms = e.get("create_p50_ms")
        s_ms = e.get("steps_p50_ms")
        sc = e.get("score")
        delta = e.get("score_delta_pct")
        c_s = f"{c_ms:.0f}ms" if isinstance(c_ms, (int, float)) else "-"
        s_s = f"{s_ms:.0f}ms" if isinstance(s_ms, (int, float)) else "-"
        sc_s = f"{sc:.1f}" if isinstance(sc, (int, float)) else "-"
        d_s = f"{delta:+.1f}%" if isinstance(delta, (int, float)) else "-"
        gate = "PASS" if e.get("gate_passed") else "FAIL"
        lines.append(f"{dt:<20} {kind:<10} {label:<18} {pr_s:>5} {c_s:>11} {s_s:>10} {sc_s:>8} {d_s:>8} {gate:<6}")
    return "\n".join(lines)


def _run_live_bench(args_list: list[str]) -> int:
    cmd = [sys.executable, str(LIVE_BENCH), *args_list]
    proc = subprocess.run(cmd, check=False)
    return int(proc.returncode)


def cmd_baseline(args: argparse.Namespace) -> int:
    bench_dir = Path(args.bench_dir)
    baseline_path = bench_dir / "baseline.json"
    history_path = bench_dir / "history.json"
    cli = [
        "--n", str(args.n),
        "--size", args.size,
        "--transport", args.transport,
        "--max-spend-usd", str(args.max_spend_usd),
        "--label", args.label,
        "--git-sha", args.git_sha or current_git_sha(),
        "--out", str(baseline_path),
    ]
    if args.image:
        cli.extend(["--image", validate_candidate_image(args.image)])
    if args.local_sim:
        cli.append("--local-sim")
    rc = _run_live_bench(cli)
    if baseline_path.exists():
        report = json.loads(baseline_path.read_text(encoding="utf-8"))
        append_history(history_path, report, kind="baseline")
    return rc


def cmd_compare(args: argparse.Namespace) -> int:
    bench_dir = Path(args.bench_dir)
    baseline_path = bench_dir / "baseline.json"
    history_path = bench_dir / "history.json"
    if not baseline_path.exists():
        print(f"ERROR: baseline not found at {baseline_path}. Run `desktop_bench.py baseline` first.", file=sys.stderr)
        return 2

    image = validate_candidate_image(args.image) if args.image else None
    if image is None and not args.local_sim:
        print("ERROR: --image <repo>@sha256:<digest> is required for live candidate comparison.", file=sys.stderr)
        return 2

    slug = f"pr-{args.pr}" if args.pr else (args.label or "candidate")
    out_path = bench_dir / "candidates" / f"{slug}.json"
    cli = [
        "--n", str(args.n),
        "--size", args.size,
        "--transport", args.transport,
        "--max-spend-usd", str(args.max_spend_usd),
        "--label", args.label or slug,
        "--git-sha", args.git_sha or current_git_sha(),
        "--compare", str(baseline_path),
        "--require-improvement-pct", str(args.min_improvement_pct),
        "--out", str(out_path),
    ]
    if image:
        cli.extend(["--image", image])
    if getattr(args, "security_gate", True):
        cli.append("--security-gate")
    if args.local_sim:
        cli.append("--local-sim")

    rc = _run_live_bench(cli)
    if out_path.exists():
        report = json.loads(out_path.read_text(encoding="utf-8"))
        append_history(history_path, report, pr=args.pr, kind="candidate")
        if rc == 0 and args.pr:
            print(f"\nNext step to promote PR #{args.pr} to Escape canary:")
            print(f"  python3 scripts/desktop_promote.py --pr {args.pr} --target escape --digest {image or '<repo>@sha256:<digest>'}")
    return rc


def cmd_tasks(args: argparse.Namespace) -> int:
    out_dir = Path(args.out) if args.out else (Path(args.bench_dir) / "trajectories" / (args.label or "latest"))
    cli = [
        sys.executable,
        str(DESKTOP_TASKS),
        "--out", str(out_dir),
        "--size", args.size,
        "--transport", args.transport,
        "--max-spend-usd", str(args.max_spend_usd),
        "--label", args.label,
    ]
    if args.image:
        cli.extend(["--image", validate_candidate_image(args.image)])
    if args.local_sim:
        cli.append("--local-sim")
    proc = subprocess.run(cli, check=False)
    return int(proc.returncode)


def cmd_history(args: argparse.Namespace) -> int:
    history_path = Path(args.bench_dir) / "history.json"
    entries = json.loads(history_path.read_text(encoding="utf-8")) if history_path.exists() else []
    print(format_history(entries))
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Benchmark & compare Cathedral desktop runtime candidates.")
    ap.add_argument("--bench-dir", default=str(DEFAULT_BENCH_DIR), help="Directory for baseline, candidates, and history JSON")
    sub = ap.add_subparsers(dest="subcmd", required=True)

    p_base = sub.add_parser("baseline", help="Capture prod baseline and record in history")
    p_base.add_argument("--n", type=int, default=3)
    p_base.add_argument("--size", default="sealed-4x8")
    p_base.add_argument("--transport", choices=("auto", "native", "exec"), default="auto")
    p_base.add_argument("--max-spend-usd", type=float, default=0.10)
    p_base.add_argument("--image", default=None)
    p_base.add_argument("--label", default="prod-baseline")
    p_base.add_argument("--git-sha", default=None)
    p_base.add_argument("--local-sim", action="store_true")
    p_base.set_defaults(func=cmd_baseline)

    p_cmp = sub.add_parser("compare", help="Benchmark candidate PR/image against saved baseline")
    p_cmp.add_argument("--pr", type=int, default=None, help="GitHub PR number in cathedralai/cathedral-desktop")
    p_cmp.add_argument("--image", default=None, help="Immutable candidate OCI image digest (<repo>@sha256:...)")
    p_cmp.add_argument("--label", default=None)
    p_cmp.add_argument("--git-sha", default=None)
    p_cmp.add_argument("--n", type=int, default=3)
    p_cmp.add_argument("--size", default="sealed-4x8")
    p_cmp.add_argument("--transport", choices=("auto", "native", "exec"), default="auto")
    p_cmp.add_argument("--max-spend-usd", type=float, default=0.10)
    p_cmp.add_argument("--min-improvement-pct", type=float, default=0.0)
    p_cmp.add_argument("--security-gate", action=argparse.BooleanOptionalAction, default=True, help="Run hard security/isolation qualification gate (default: on)")
    p_cmp.add_argument("--local-sim", action="store_true")
    p_cmp.set_defaults(func=cmd_compare)

    p_tasks = sub.add_parser("tasks", help="Run 5-task desktop benchmark and emit a verified trajectory bundle")
    p_tasks.add_argument("--out", default=None, help="Output directory for trajectory.jsonl, frames/, manifest.json, DATASET_CARD.md")
    p_tasks.add_argument("--image", default=None, help="Optional candidate OCI digest (<repo>@sha256:...)")
    p_tasks.add_argument("--label", default="desktop-tasks")
    p_tasks.add_argument("--size", default="sealed-4x8")
    p_tasks.add_argument("--transport", choices=("auto", "native", "exec"), default="auto")
    p_tasks.add_argument("--max-spend-usd", type=float, default=0.15)
    p_tasks.add_argument("--local-sim", action="store_true")
    p_tasks.set_defaults(func=cmd_tasks)

    p_hist = sub.add_parser("history", help="Print the performance timeline")
    p_hist.set_defaults(func=cmd_history)

    args = ap.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
