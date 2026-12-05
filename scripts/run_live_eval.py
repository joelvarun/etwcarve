"""Measure, carve, then capture for real and count what each filter delivered.

Three phases:

1. Measure. One capture with every keyword enabled builds the emission
   profile for this machine: how many events each descriptor actually
   produced under the workload.
2. Carve. Each strategy picks a filter for each scenario, the weighted ones
   using the profile from phase 1.
3. Verify. One real capture per strategy per repetition, under the same fixed
   workload, counting how many target and collateral events arrived.

Strategy order is rotated between repetitions so a machine that drifts over
the run does not hand one strategy a quieter minute than another.
"""
from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "examples"))

import workload                                                   # noqa: E402
from etwcarve import carve, manifest                              # noqa: E402
from etwcarve.capture import count_events, split_counts           # noqa: E402
from etwcarve.capture import weights_for                          # noqa: E402
from etwcarve.model import Filter                                 # noqa: E402
from etwcarve.select import describe, select                      # noqa: E402
from etwcarve.session import TraceSession                         # noqa: E402

SESSION = "etwcarve-eval"


def capture(pairs, etl, iterations):
    """Run one capture and return (tally, workload stats, session stats)."""
    with TraceSession(SESSION, etl, buffer_kb=256, min_buffers=64,
                      max_buffers=1024) as sess:
        for provider, filt in pairs:
            sess.enable(provider.guid, filt)
        time.sleep(0.3)
        stats = workload.run(iterations)
        session_stats = sess.stop()
    tally = count_events(etl)
    os.remove(etl)
    return tally, stats, session_stats


def load_scenarios(path, provs):
    scenarios = json.load(open(path, encoding="utf-8"))
    for s in scenarios:
        if s["provider"] not in provs:
            raise SystemExit("provider not on this machine: " + s["provider"])
        s["_provider"] = provs[s["provider"]]
        s["_targets"] = select(s["_provider"], s["select"])
        s["_target_ids"] = sorted({e.id for e in s["_targets"]})
        print("%-26s %s" % (s["name"], describe(s["_provider"], s["_targets"])))
    if len({s["provider"] for s in scenarios}) != len(scenarios):
        raise SystemExit("one session cannot give a provider two filters; "
                         "give every scenario a distinct provider")
    return scenarios


def summarise(runs, strategy, pick):
    vals = [pick(r) for r in runs if r["strategy"] == strategy]
    return int(statistics.median(vals)) if vals else 0


def main() -> int:
    ap = argparse.ArgumentParser(description="etwcarve live evaluation")
    ap.add_argument("--cache", default="_cache/manifests.json")
    ap.add_argument("--scenarios", default="examples/scenarios.json")
    ap.add_argument("--out", default="docs/live_results.json")
    ap.add_argument("--iterations", type=int, default=60)
    ap.add_argument("--reps", type=int, default=3)
    ap.add_argument("--etl-dir", default="_etl")
    args = ap.parse_args()

    provs = manifest.index(manifest.load_or_harvest(args.cache))
    scenarios = load_scenarios(args.scenarios, provs)
    os.makedirs(args.etl_dir, exist_ok=True)

    print("\nphase 1: measuring the emission profile with every keyword on")
    tally, wl, _ = capture([(s["_provider"], Filter(0, 0, 0)) for s in scenarios],
                           os.path.join(args.etl_dir, "profile.etl"),
                           args.iterations)
    print("  workload=%s" % wl)
    print("  events=%d lost=%d bytes=%d"
          % (tally["processed"], tally["lost"], tally["etl_bytes"]))
    for s in scenarios:
        s["_weights"] = weights_for(s["_provider"], tally["counts"])
        fired = [v for v in s["_weights"].values() if v > 1]
        print("  %-26s %7d events over %3d of %3d descriptors"
              % (s["name"], int(sum(fired)), len(fired), len(s["_weights"])))

    print("\nphase 2: carving")
    plans = {}
    for s in scenarios:
        for name in carve.STRATEGIES:
            plan = carve.PLANNERS[name](s["_provider"], s["_targets"], s["_weights"])
            if plan.missing:
                raise SystemExit("strategy %s dropped %d target descriptors"
                                 % (name, plan.missing))
            plans[(s["name"], name)] = plan
            print("  %-26s %-15s %s  predicted %4d descriptors / %8d events"
                  % (s["name"], name, plan.filt, plan.collateral,
                     int(plan.weighted_collateral)))

    print("\nphase 3: capturing with each filter, %d repetitions" % args.reps)
    runs = []
    for rep in range(args.reps):
        shift = rep % len(carve.STRATEGIES)
        order = list(carve.STRATEGIES[shift:]) + list(carve.STRATEGIES[:shift])
        for name in order:
            tally, _, ss = capture(
                [(s["_provider"], plans[(s["name"], name)].filt) for s in scenarios],
                os.path.join(args.etl_dir, "verify.etl"), args.iterations)
            row = {"rep": rep, "strategy": name,
                   "etl_bytes": tally["etl_bytes"],
                   "total_events": tally["processed"],
                   "lost": tally["lost"] + ss.get("events_lost", 0),
                   "scenarios": {}}
            for s in scenarios:
                on, off = split_counts(tally["counts"], s["_provider"].guid,
                                       s["_target_ids"])
                row["scenarios"][s["name"]] = {"targets": on, "collateral": off}
            runs.append(row)
            print("  rep%d %-15s total=%7d bytes=%9d lost=%d  %s"
                  % (rep, name, row["total_events"], row["etl_bytes"], row["lost"],
                     " ".join("%s=%d+%d" % (s["name"][:4],
                                            row["scenarios"][s["name"]]["targets"],
                                            row["scenarios"][s["name"]]["collateral"])
                              for s in scenarios)))
    return report(args, scenarios, plans, runs)


def report(args, scenarios, plans, runs):
    out = {
        "iterations": args.iterations,
        "reps": args.reps,
        "strategies": list(carve.STRATEGIES),
        "scenarios": [],
        "session_totals": {
            n: {"events": summarise(runs, n, lambda r: r["total_events"]),
                "etl_bytes": summarise(runs, n, lambda r: r["etl_bytes"])}
            for n in carve.STRATEGIES},
        "runs": runs,
    }
    for s in scenarios:
        entry = {
            "name": s["name"], "question": s["question"],
            "provider": s["provider"], "target_ids": s["_target_ids"],
            "target_descriptors": len(s["_targets"]),
            "provider_descriptors": len(s["_provider"].events),
            "plans": {}, "measured": {},
        }
        for n in carve.STRATEGIES:
            plan = plans[(s["name"], n)]
            entry["plans"][n] = {
                "level": plan.filt.level,
                "match_any": "0x%016x" % plan.filt.match_any,
                "match_all": "0x%016x" % plan.filt.match_all,
                "collateral_descriptors": plan.collateral,
                "predicted_collateral_events": plan.weighted_collateral,
                "proven_optimal": plan.proven_optimal,
            }
            entry["measured"][n] = {
                "targets": summarise(
                    runs, n, lambda r, k=s["name"]: r["scenarios"][k]["targets"]),
                "collateral": summarise(
                    runs, n, lambda r, k=s["name"]: r["scenarios"][k]["collateral"]),
            }
        out["scenarios"].append(entry)

    os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
    with open(args.out, "w", encoding="utf-8") as fh:
        json.dump(out, fh, indent=2)

    print("\nmedian measured collateral events per scenario")
    print("  %-26s" % "scenario"
          + "".join("%14s" % n for n in carve.STRATEGIES))
    for e in out["scenarios"]:
        print("  %-26s" % e["name"]
              + "".join("%14d" % e["measured"][n]["collateral"]
                        for n in carve.STRATEGIES))
    print("  %-26s" % "session total events"
          + "".join("%14d" % out["session_totals"][n]["events"]
                    for n in carve.STRATEGIES))
    print("  %-26s" % "session etl bytes"
          + "".join("%14d" % out["session_totals"][n]["etl_bytes"]
                    for n in carve.STRATEGIES))
    worst = max(r["lost"] for r in runs)
    print("\nmax events lost in any capture: %d" % worst)
    print("wrote", args.out)
    return 1 if worst else 0


if __name__ == "__main__":
    raise SystemExit(main())
