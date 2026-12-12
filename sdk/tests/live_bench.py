#!/usr/bin/env python3
"""Live room integration test & latency benchmark for cathedral-computer.

Creates N sealed desktop rooms on our own account, runs 5 receipted desktop steps
per room (screenshot, click, type, key, scroll), inspects guest-signed receipts,
and ALWAYS deletes every room in a finally block.

Usage:
  # Real Cathedral account (requires CATHEDRAL_API_KEY, CATHEDRAL_KEY_FILE, or ctcli login):
  CATHEDRAL_API_KEY=<key> python3 sdk/tests/live_bench.py --n 3 --out outbox/083-live-results.json

  # Controlled local HTTP loopback test (no API key, verifies harness end-to-end):
  python3 sdk/tests/live_bench.py --n 3 --local-sim
"""

from __future__ import annotations

import argparse
import datetime
import json
import statistics
import sys
import time
from pathlib import Path
from typing import Any

# Allow running directly from repo root without editable install
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from cathedral_computer import Desktop  # noqa: E402
from security_gate import run_security_gate  # noqa: E402


def percentile(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(round((p / 100.0) * (len(ordered) - 1)))))
    return round(ordered[idx], 2)


def run_one_room(
    run_idx: int,
    *,
    size: str,
    keep_alive: bool | None,
    max_spend_usd: float,
    transport: str,
    image: str | None = None,
    security_gate: bool = False,
    local_sim: bool = False,
    api_key: str | None = None,
    api_base: str | None = None,
) -> dict[str, Any]:
    timings: dict[str, float] = {}
    step_receipts: list[dict[str, Any]] = []
    desktop: Desktop | None = None
    t_total = time.monotonic()
    cleanup_confirmed = False
    result: dict[str, Any] = {}

    try:
        t0 = time.monotonic()
        desktop = Desktop.create(
            size=size,
            image=image,
            keep_alive=keep_alive,
            max_spend_usd=max_spend_usd,
            labels={"purpose": "cathedral-desktop-bench", "run": str(run_idx)},
            transport=transport,  # type: ignore[arg-type]
            api_key=api_key,
            api_base=api_base,
        )
        timings["create_ms"] = round((time.monotonic() - t0) * 1000.0, 2)

        # Step 1: initial screenshot
        t0 = time.monotonic()
        shot = desktop.screenshot(format="jpeg", quality=75, scale=80)
        timings["step1_screenshot_ms"] = round((time.monotonic() - t0) * 1000.0, 2)

        # Step 2: click desktop center
        t0 = time.monotonic()
        r2 = desktop.click(shot.width // 2, shot.height // 2, coordinate_space=(shot.width, shot.height))
        timings["step2_click_ms"] = round((time.monotonic() - t0) * 1000.0, 2)

        # Step 3: type text
        t0 = time.monotonic()
        r3 = desktop.type("cathedral-sdk-bench")
        timings["step3_type_ms"] = round((time.monotonic() - t0) * 1000.0, 2)

        # Step 4: press key
        t0 = time.monotonic()
        r4 = desktop.key("Escape")
        timings["step4_key_ms"] = round((time.monotonic() - t0) * 1000.0, 2)

        # Step 5: scroll + post-action screenshot (1-call agent turn)
        t0 = time.monotonic()
        r5 = desktop.scroll(
            shot.width // 2,
            shot.height // 2,
            direction="down",
            amount=3,
            coordinate_space=(shot.width, shot.height),
            include_screenshot=True,
        )
        timings["step5_scroll_with_shot_ms"] = round((time.monotonic() - t0) * 1000.0, 2)

        sec_result: dict[str, Any] | None = None
        if security_gate:
            sec_result = run_security_gate(desktop, local_sim=local_sim)

        report = desktop.receipts(include_remote=True, verify=True)
        step_receipts = [s.__dict__ for s in report.steps]
        verification = report.verification
        chain = verification.get("chain") if isinstance(verification, dict) else None
        receipts_verified = bool(
            len(report.step_receipt_ids) >= 5
            and (
                verification is None
                or verification.get("verified") is True
                or verification.get("ok") is True
                or (isinstance(chain, dict) and chain.get("verified") is True and chain.get("passed", True) is True)
                or (
                    isinstance(verification.get("failed"), int)
                    and verification.get("failed") == 0
                )
            )
        )
        result = {
            "run": run_idx,
            "sandbox_id": desktop.id,
            "image": image,
            "transport_used": desktop.active_transport,
            "screenshot_backend": shot.backend,
            "screenshot_size": [shot.width, shot.height],
            "steps_ok": all([r2.ok, r3.ok, r4.ok, r5.ok, r5.screenshot is not None]),
            "receipts_verified": receipts_verified,
            "security_gate": sec_result,
            "step_receipt_ids": report.step_receipt_ids,
            "verification": verification,
            "timings_ms": timings,
            "steps": step_receipts,
        }
    finally:
        if desktop is not None:
            t0 = time.monotonic()
            del_res = desktop.delete(wait=True)
            timings["delete_ms"] = round((time.monotonic() - t0) * 1000.0, 2)
            timings["total_ms"] = round((time.monotonic() - t_total) * 1000.0, 2)
            cleanup_confirmed = bool(del_res.get("cleanup_confirmed", True))
            if not cleanup_confirmed:
                print(f"[run {run_idx}] WARNING: delete cleanup not yet confirmed for {desktop.id}", file=sys.stderr)
    result["cleanup_confirmed"] = cleanup_confirmed
    return result


def compute_score(summary: dict[str, Any]) -> float:
    """Deterministic higher-is-better composite runtime score from p50 latencies (ms).

    Weights interactive agent responsiveness (65% step + action-with-screenshot latency)
    alongside cold start (35% create_ms). Lower latency -> higher score.
    """
    metrics = summary.get("metrics_ms") or {}
    create_p50 = float((metrics.get("create_ms") or {}).get("p50") or 0.0)
    steps_p50 = float((summary.get("all_steps_ms") or {}).get("p50") or 0.0)
    turn_p50 = float((metrics.get("step5_scroll_with_shot_ms") or {}).get("p50") or steps_p50)
    weighted_ms = (0.35 * create_p50) + (0.40 * steps_p50) + (0.25 * turn_p50)
    if weighted_ms <= 0.0:
        return 0.0
    return round(100_000.0 / weighted_ms, 2)


def evaluate_gate(runs: list[dict[str, Any]]) -> tuple[bool, list[str]]:
    """Hard safety, security & reliability gate: steps, receipts, cleanup, and isolation."""
    failures: list[str] = []
    if not runs:
        return False, ["no benchmark runs recorded"]
    for idx, r in enumerate(runs, start=1):
        if not r.get("steps_ok"):
            failures.append(f"run {idx}: desktop steps failed")
        if r.get("receipts_verified") is False:
            failures.append(f"run {idx}: step receipts not verified")
        if r.get("cleanup_confirmed") is False:
            failures.append(f"run {idx}: room cleanup not confirmed")
        sec = r.get("security_gate")
        if isinstance(sec, dict) and not sec.get("passed"):
            for sf in sec.get("failures") or ["security gate failed"]:
                failures.append(f"run {idx}: security: {sf}")
    return len(failures) == 0, failures


def summarize_server_timing(runs: list[dict[str, Any]]) -> dict[str, float]:
    """Compute per-hop Server-Timing p50s (db, broker, box, total) across recorded steps."""
    buckets: dict[str, list[float]] = {}
    for r in runs:
        for s in r.get("steps") or []:
            st = s.get("server_timing")
            if not isinstance(st, dict):
                continue
            for hop, val in st.items():
                if isinstance(val, (int, float)):
                    buckets.setdefault(str(hop), []).append(float(val))
    return {hop: round(statistics.median(vals), 2) for hop, vals in sorted(buckets.items()) if vals}


def summarize(runs: list[dict[str, Any]]) -> dict[str, Any]:
    keys = [
        "create_ms",
        "step1_screenshot_ms",
        "step2_click_ms",
        "step3_type_ms",
        "step4_key_ms",
        "step5_scroll_with_shot_ms",
        "delete_ms",
    ]
    summary: dict[str, Any] = {"n": len(runs), "metrics_ms": {}}
    all_step_ms: list[float] = []
    for k in keys:
        vals = [r["timings_ms"][k] for r in runs if k in r["timings_ms"]]
        if vals:
            summary["metrics_ms"][k] = {
                "p50": round(statistics.median(vals), 2),
                "p95": percentile(vals, 95),
                "min": round(min(vals), 2),
                "max": round(max(vals), 2),
            }
            if k.startswith("step"):
                all_step_ms.extend(vals)
    if all_step_ms:
        summary["all_steps_ms"] = {
            "count": len(all_step_ms),
            "p50": round(statistics.median(all_step_ms), 2),
            "p95": percentile(all_step_ms, 95),
            "min": round(min(all_step_ms), 2),
            "max": round(max(all_step_ms), 2),
        }
    st_p50 = summarize_server_timing(runs)
    if st_p50:
        summary["server_timing_p50_ms"] = st_p50
    sec_runs = [r["security_gate"] for r in runs if isinstance(r.get("security_gate"), dict)]
    if sec_runs:
        summary["security_gate_passed"] = all(bool(s.get("passed")) for s in sec_runs)
    gate_ok, gate_failures = evaluate_gate(runs)
    summary["gate_passed"] = gate_ok
    summary["gate_failures"] = gate_failures
    summary["score"] = compute_score(summary) if gate_ok else 0.0
    return summary


def compare_reports(
    baseline: dict[str, Any],
    candidate: dict[str, Any],
    *,
    min_improvement_pct: float = 0.0,
) -> dict[str, Any]:
    """Compare candidate benchmark report against a saved baseline report."""
    b_sum = baseline.get("summary") or {}
    c_sum = candidate.get("summary") or {}
    b_m = b_sum.get("metrics_ms") or {}
    c_m = c_sum.get("metrics_ms") or {}

    def _delta_pct(old: float, new: float) -> float | None:
        if old <= 0:
            return None
        return round(((new - old) / old) * 100.0, 2)

    metric_rows: dict[str, dict[str, Any]] = {}
    for k in ("create_ms", "step1_screenshot_ms", "step5_scroll_with_shot_ms", "delete_ms"):
        old_v = float((b_m.get(k) or {}).get("p50") or 0.0)
        new_v = float((c_m.get(k) or {}).get("p50") or 0.0)
        metric_rows[k] = {"baseline_p50": old_v, "candidate_p50": new_v, "delta_pct": _delta_pct(old_v, new_v)}

    old_steps = float((b_sum.get("all_steps_ms") or {}).get("p50") or 0.0)
    new_steps = float((c_sum.get("all_steps_ms") or {}).get("p50") or 0.0)
    metric_rows["all_steps_ms"] = {
        "baseline_p50": old_steps,
        "candidate_p50": new_steps,
        "delta_pct": _delta_pct(old_steps, new_steps),
    }

    b_score = float(b_sum.get("score") or compute_score(b_sum))
    c_score = float(c_sum.get("score") or (compute_score(c_sum) if c_sum.get("gate_passed", True) else 0.0))
    score_delta_pct = _delta_pct(b_score, c_score)
    gate_passed = bool(c_sum.get("gate_passed", False))
    improved = bool(
        gate_passed
        and score_delta_pct is not None
        and score_delta_pct >= min_improvement_pct
    )
    return {
        "baseline_label": baseline.get("label") or "baseline",
        "candidate_label": candidate.get("label") or "candidate",
        "baseline_score": b_score,
        "candidate_score": c_score,
        "score_delta_pct": score_delta_pct,
        "min_improvement_pct": min_improvement_pct,
        "gate_passed": gate_passed,
        "gate_failures": list(c_sum.get("gate_failures") or []),
        "promotable": improved,
        "metrics": metric_rows,
    }


def format_comparison(comp: dict[str, Any]) -> str:
    """Format a compact human-readable comparison table."""
    lines = [
        f"Compare: {comp['baseline_label']} -> {comp['candidate_label']}",
        f"  {'Metric':<28} {'Baseline':>10} {'Candidate':>10} {'Delta':>10}",
        f"  {'-' * 28} {'-' * 10} {'-' * 10} {'-' * 10}",
    ]
    for name, row in (comp.get("metrics") or {}).items():
        d = row.get("delta_pct")
        d_s = "n/a" if d is None else f"{d:+.1f}%"
        lines.append(
            f"  {name:<28} {row['baseline_p50']:>8.1f}ms {row['candidate_p50']:>8.1f}ms {d_s:>10}"
        )
    sd = comp.get("score_delta_pct")
    sd_s = "n/a" if sd is None else f"{sd:+.1f}%"
    lines.append(f"  {'-' * 28} {'-' * 10} {'-' * 10} {'-' * 10}")
    lines.append(
        f"  {'COMPOSITE SCORE (higher=better)':<28} {comp['baseline_score']:>10.1f} {comp['candidate_score']:>10.1f} {sd_s:>10}"
    )
    gate = "PASS" if comp["gate_passed"] else f"FAIL ({'; '.join(comp['gate_failures'])})"
    verdict = "PROMOTABLE" if comp["promotable"] else "HOLD"
    lines.append(f"  Safety gate: {gate} | Verdict: {verdict}")
    return "\n".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--n", type=int, default=3, help="Number of rooms to create, drive (5 steps), and delete")
    ap.add_argument("--size", default="sealed-4x8")
    ap.add_argument("--image", default=None, help="Optional candidate OCI image digest (ghcr.io/...@sha256:...)")
    ap.add_argument("--label", default="live-bench", help="Label for this benchmark run (e.g. prod-baseline, pr-142)")
    ap.add_argument("--git-sha", default=None, help="Optional git commit SHA recorded in the report")
    ap.add_argument("--keep-alive", action=argparse.BooleanOptionalAction, default=None)
    ap.add_argument("--max-spend-usd", type=float, default=0.10)
    ap.add_argument("--transport", choices=("auto", "native", "exec"), default="auto")
    ap.add_argument("--local-sim", action="store_true", help="Run against local loopback mock Cathedral server")
    ap.add_argument("--local-sim-native", action=argparse.BooleanOptionalAction, default=False, help="Enable native /desktop/* in --local-sim")
    ap.add_argument("--security-gate", action=argparse.BooleanOptionalAction, default=False, help="Run in-room isolation/security qualification checks")
    ap.add_argument("--compare", default=None, help="Path to a baseline JSON report to compare against")
    ap.add_argument("--require-improvement-pct", type=float, default=0.0, help="Min score delta %% required when --compare is set")
    ap.add_argument("--out", default=None, help="Optional JSON output file path")
    args = ap.parse_args()

    srv = None
    api_key = None
    api_base = None
    if args.local_sim:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        from test_desktop import MockCathedralState, start_mock_server

        state = MockCathedralState(native_enabled=args.local_sim_native)
        srv, api_base = start_mock_server(state)
        api_key = "local-sim-key"

    runs: list[dict[str, Any]] = []
    try:
        for i in range(1, args.n + 1):
            res = run_one_room(
                i,
                size=args.size,
                image=args.image,
                keep_alive=args.keep_alive,
                max_spend_usd=args.max_spend_usd,
                transport=args.transport,
                security_gate=args.security_gate,
                local_sim=args.local_sim,
                api_key=api_key,
                api_base=api_base,
            )
            runs.append(res)
            print(
                f"[run {i}/{args.n}] id={res['sandbox_id']} transport={res['transport_used']} "
                f"create={res['timings_ms']['create_ms']}ms "
                f"steps={[res['timings_ms'][f'step{k}_{n}_ms'] for k, n in [(1,'screenshot'),(2,'click'),(3,'type'),(4,'key'),(5,'scroll_with_shot')]]} "
                f"delete={res['timings_ms']['delete_ms']}ms receipts={len(res['step_receipt_ids'])}"
            )
    finally:
        if srv is not None:
            srv.shutdown()

    report: dict[str, Any] = {
        "schema": "cathedral_desktop_bench_v1",
        "recorded_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "label": args.label,
        "git_sha": args.git_sha,
        "image": args.image,
        "mode": "local_sim" if args.local_sim else "live",
        "summary": summarize(runs),
        "runs": runs,
    }
    exit_code = 0 if report["summary"]["gate_passed"] else 1
    if args.compare:
        baseline = json.loads(Path(args.compare).read_text(encoding="utf-8"))
        comp = compare_reports(baseline, report, min_improvement_pct=args.require_improvement_pct)
        report["comparison"] = comp
        print()
        print(format_comparison(comp))
        exit_code = 0 if comp["promotable"] else 1
    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(report, indent=2), encoding="utf-8")
        print(f"Wrote results to {out_path}")
    elif not args.compare:
        print(json.dumps(report["summary"], indent=2))
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
