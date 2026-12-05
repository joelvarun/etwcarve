"""Carve one scenario per task group across every publisher on the machine.

This is the breadth result. It needs no privileges and no capture: it counts
event descriptors, which is exactly computable from the manifests. The live
harness in run_live_eval.py is what turns descriptor counts into measured
event counts for a handful of scenarios.
"""
from __future__ import annotations

import argparse
import json
import os
import random
import statistics
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from etwcarve import carve, manifest       # noqa: E402
from etwcarve.select import select         # noqa: E402

BASE = "all-keywords"


def scenarios_for(provider, per_provider, rng):
    tasks = sorted({ev.task for ev in provider.events if ev.task})
    if not tasks:
        return []
    if len(tasks) > per_provider:
        tasks = rng.sample(tasks, per_provider)
    out = []
    for task in tasks:
        try:
            out.append((task, select(provider, {"tasks": [task]})))
        except Exception:
            continue
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description="etwcarve corpus evaluation")
    ap.add_argument("--cache", default="_cache/manifests.json")
    ap.add_argument("--out", default="docs/corpus_results.json")
    ap.add_argument("--per-provider", type=int, default=3)
    ap.add_argument("--min-events", type=int, default=8)
    ap.add_argument("--seed", type=int, default=20261205)
    args = ap.parse_args()

    provs = manifest.load_or_harvest(args.cache)
    rng = random.Random(args.seed)
    rows, started = [], time.time()
    for provider in provs:
        if len(provider.events) < args.min_events or not provider.keyword_names:
            continue
        for task, targets in scenarios_for(provider, args.per_provider, rng):
            plans = carve.plan_all_strategies(provider, targets)
            if any(p.missing for p in plans.values()):
                continue
            rows.append({
                "provider": provider.name,
                "task": provider.task_label(task),
                "targets": len(targets),
                "descriptors": len(provider.events),
                "collateral": {n: plans[n].collateral for n in carve.STRATEGIES},
                "proven_optimal": plans["exact"].proven_optimal,
                "match_all": plans["exact"].filt.match_all,
            })
        if len(rows) % 500 < args.per_provider and rows:
            print("  %5d scenarios, %.0fs" % (len(rows), time.time() - started),
                  flush=True)

    print("\n%d scenarios over %d publishers in %.1fs"
          % (len(rows), len({r["provider"] for r in rows}), time.time() - started))
    assert all(r["proven_optimal"] for r in rows), "a MILP did not prove optimality"

    def reduction(better, worse):
        vals = [1 - r["collateral"][better] / r["collateral"][worse]
                for r in rows if r["collateral"][worse] > 0]
        return {"mean": statistics.mean(vals), "median": statistics.median(vals),
                "n": len(vals)}

    summary = {
        "scenarios": len(rows),
        "publishers": len({r["provider"] for r in rows}),
        "descriptors_considered": sum(r["descriptors"] for r in rows),
        "totals": {n: sum(r["collateral"][n] for r in rows) for n in carve.STRATEGIES},
        "vs_all_keywords": {n: reduction(n, BASE) for n in carve.STRATEGIES[1:]},
        "vs_union": {n: reduction(n, "union") for n in carve.STRATEGIES[2:]},
        "exact_beats_union": sum(
            1 for r in rows if r["collateral"]["exact"] < r["collateral"]["union"]),
        "exact_beats_best_any_only": sum(
            1 for r in rows
            if r["collateral"]["exact"] < r["collateral"]["exact-any-only"]),
        "match_all_nonzero": sum(1 for r in rows if r["match_all"]),
        "zero_collateral": {
            n: sum(1 for r in rows if r["collateral"][n] == 0)
            for n in carve.STRATEGIES},
    }
    print("\ntotal collateral descriptors across every scenario")
    for n in carve.STRATEGIES:
        print("  %-16s %9d" % (n, summary["totals"][n]))
    print("\nmean reduction against %s" % BASE)
    for n, v in summary["vs_all_keywords"].items():
        print("  %-16s mean %5.1f%%  median %5.1f%%" % (n, 100 * v["mean"],
                                                        100 * v["median"]))
    print("\nmean reduction against the manual union")
    for n, v in summary["vs_union"].items():
        print("  %-16s mean %5.1f%%  median %5.1f%%" % (n, 100 * v["mean"],
                                                        100 * v["median"]))
    print("\nexact strictly beats the union on         %d of %d scenarios"
          % (summary["exact_beats_union"], len(rows)))
    print("exact strictly beats the best any-only on %d of %d scenarios"
          % (summary["exact_beats_best_any_only"], len(rows)))
    print("scenarios where MatchAllKeyword is usable  %d of %d"
          % (summary["match_all_nonzero"], len(rows)))
    print("scenarios carved to zero collateral        %d of %d"
          % (summary["zero_collateral"]["exact"], len(rows)))

    os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
    with open(args.out, "w", encoding="utf-8") as fh:
        json.dump({"summary": summary, "rows": rows}, fh,
                  separators=(",", ":"))
    print("\nwrote", args.out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
