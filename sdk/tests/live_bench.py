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
import json
import statistics
import sys
import time
from pathlib import Path
from typing import Any

# Allow running directly from repo root without editable install
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from cathedral_computer import Desktop  # noqa: E402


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
    api_key: str | None = None,
    api_base: str | None = None,
) -> dict[str, Any]:
    timings: dict[str, float] = {}
    step_receipts: list[dict[str, Any]] = []
    desktop: Desktop | None = None
    t_total = time.monotonic()

    try:
        t0 = time.monotonic()
        desktop = Desktop.create(
            size=size,
            keep_alive=keep_alive,
            max_spend_usd=max_spend_usd,
            labels={"purpose": "task083-sdk-bench", "run": str(run_idx)},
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

        report = desktop.receipts(include_remote=True, verify=True)
        step_receipts = [s.__dict__ for s in report.steps]
        return {
            "run": run_idx,
            "sandbox_id": desktop.id,
            "transport_used": desktop.active_transport,
            "screenshot_backend": shot.backend,
            "screenshot_size": [shot.width, shot.height],
            "steps_ok": all([r2.ok, r3.ok, r4.ok, r5.ok, r5.screenshot is not None]),
            "step_receipt_ids": report.step_receipt_ids,
            "verification": report.verification,
            "timings_ms": timings,
            "steps": step_receipts,
        }
    finally:
        if desktop is not None:
            t0 = time.monotonic()
            del_res = desktop.delete(wait=True)
            timings["delete_ms"] = round((time.monotonic() - t0) * 1000.0, 2)
            timings["total_ms"] = round((time.monotonic() - t_total) * 1000.0, 2)
            if not del_res.get("cleanup_confirmed"):
                print(f"[run {run_idx}] WARNING: delete cleanup not yet confirmed for {desktop.id}", file=sys.stderr)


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
    return summary


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--n", type=int, default=3, help="Number of rooms to create, drive (5 steps), and delete")
    ap.add_argument("--size", default="sealed-4x8")
    ap.add_argument("--keep-alive", action=argparse.BooleanOptionalAction, default=None)
    ap.add_argument("--max-spend-usd", type=float, default=0.10)
    ap.add_argument("--transport", choices=("auto", "native", "exec"), default="auto")
    ap.add_argument("--local-sim", action="store_true", help="Run against local loopback mock Cathedral server")
    ap.add_argument("--local-sim-native", action=argparse.BooleanOptionalAction, default=False, help="Enable native /desktop/* in --local-sim")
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
                keep_alive=args.keep_alive,
                max_spend_usd=args.max_spend_usd,
                transport=args.transport,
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

    report = {
        "mode": "local_sim" if args.local_sim else "live",
        "summary": summarize(runs),
        "runs": runs,
    }
    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(report, indent=2), encoding="utf-8")
        print(f"Wrote results to {out_path}")
    else:
        print(json.dumps(report["summary"], indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
