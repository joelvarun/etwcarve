"""Command line entry point."""
from __future__ import annotations

import argparse
import json
import os
import sys
import time

from . import carve, emit, manifest
from .capture import count_events, split_counts, weights_for
from .model import Filter
from .select import select
from .session import TraceSession


def _load(args):
    return manifest.index(manifest.load_or_harvest(args.cache))


def _provider(args, provs):
    try:
        return provs[args.provider]
    except KeyError:
        matches = [n for n in provs if args.provider.lower() in n.lower()]
        hint = ("\n  did you mean: " + "\n                ".join(matches[:8])
                if matches else "")
        raise SystemExit("no publisher named %r on this machine%s"
                         % (args.provider, hint)) from None


def _selector(args) -> dict:
    spec: dict = {}
    if args.ids:
        spec["ids"] = args.ids
    if args.tasks:
        spec["tasks"] = args.tasks
    if args.task_re:
        spec["task_re"] = args.task_re
    if not spec:
        raise SystemExit("give targets with --ids, --tasks or --task-re")
    return spec


def _weights(args, provider):
    if not args.profile:
        return None
    blob = json.load(open(args.profile, encoding="utf-8"))
    counts = blob.get(provider.name)
    if counts is None:
        raise SystemExit("%s holds no profile for %s"
                         % (args.profile, provider.name))
    return {int(k): float(v) for k, v in counts.items()}


def cmd_providers(args) -> int:
    provs = _load(args)
    rows = sorted(provs.values(), key=lambda p: -len(p.events))
    pat = (args.grep or "").lower()
    shown = 0
    for p in rows:
        if pat and pat not in p.name.lower():
            continue
        print("%6d events %3d keywords  %s"
              % (len(p.events), len(p.keyword_names), p.name))
        shown += 1
        if args.limit and shown >= args.limit:
            break
    print("\n%d of %d publishers on this machine, %d event descriptors total"
          % (shown, len(provs), sum(len(p.events) for p in provs.values())))
    return 0


def cmd_show(args) -> int:
    provs = _load(args)
    p = _provider(args, provs)
    print("%s\nguid %s" % (p.name, p.guid))
    print("\nnamed keywords")
    for mask, name in sorted(p.keyword_names.items()):
        print("  0x%016x  %s" % (mask, name))
    print("\n%-6s %-3s %-4s %-32s %s" % ("id", "ver", "lvl", "task", "keywords"))
    for ev in sorted(p.events, key=lambda e: (e.id, e.version)):
        print("  %-6d %-3d %-4d %-32s %s"
              % (ev.id, ev.version, ev.level, p.task_label(ev.task)[:32],
                 p.keyword_label(ev.keywords)))
    return 0


def cmd_carve(args) -> int:
    provs = _load(args)
    p = _provider(args, provs)
    targets = select(p, _selector(args))
    weights = _weights(args, p)
    print("%s\n%d target descriptors out of %d, ids %s"
          % (p.name, len(targets), len(p.events),
             ",".join(str(i) for i in sorted({e.id for e in targets}))))
    unit = "events" if weights else "descriptors"
    print("\n%-16s %-6s %-20s %-20s %12s %7s"
          % ("strategy", "level", "MatchAnyKeyword", "MatchAllKeyword",
             "collateral", "proven"))
    plans = carve.plan_all_strategies(p, targets, weights)
    for name in carve.STRATEGIES:
        plan = plans[name]
        cost = plan.weighted_collateral if weights else plan.collateral
        print("%-16s %-6d 0x%016x   0x%016x   %12d %7s"
              % (name, plan.filt.level, plan.filt.match_any, plan.filt.match_all,
                 int(cost), "yes" if plan.proven_optimal else ""))
    best = plans["exact"]
    base = plans["all-keywords"].weighted_collateral if weights \
        else plans["all-keywords"].collateral
    chosen = best.weighted_collateral if weights else best.collateral
    print("\ncollateral %s: %d with every keyword on, %d carved"
          % (unit, int(base), int(chosen)))
    if base:
        print("reduction: %.1f%%" % (100 * (1 - chosen / base)))
    # A collector that cannot express MatchAllKeyword must be handed the
    # plan that was solved without it. Rendering the full plan with the
    # mask dropped would be a third filter that nothing solved for.
    rendered = best
    if emit.loses_match_all(args.emit, best.filt):
        rendered = plans["exact-any-only"]
    print("\n--- %s ---" % args.emit)
    print(emit.render(p, rendered.filt, args.emit))
    if rendered is not best:
        cost = rendered.weighted_collateral if weights else rendered.collateral
        print("\nwarning: %s cannot set MatchAllKeyword, so this command is the"
              "\n  MatchAnyKeyword-only plan instead: %d collateral %s rather"
              "\n  than %d. Use --emit c or --emit python for the full filter."
              % (args.emit, int(cost), unit, int(chosen)))
    return 0


def cmd_measure(args) -> int:
    provs = _load(args)
    chosen = [_provider(argparse.Namespace(provider=n), provs)
              for n in args.providers]
    etl = os.path.abspath(args.etl)
    print("capturing %d publishers with every keyword on for %.0fs"
          % (len(chosen), args.seconds))
    print("run the workload you care about now")
    with TraceSession(args.session, etl, buffer_kb=256, min_buffers=64,
                      max_buffers=1024) as sess:
        for p in chosen:
            sess.enable(p.guid, Filter(0, 0, 0))
        time.sleep(args.seconds)
        stats = sess.stop()
    tally = count_events(etl)
    if tally["lost"] or stats.get("events_lost"):
        print("warning: %d events lost, the profile understates volume"
              % (tally["lost"] + stats.get("events_lost", 0)))
    profile = {}
    for p in chosen:
        weights = weights_for(p, tally["counts"], floor=args.floor)
        profile[p.name] = {str(k): v for k, v in weights.items()}
        fired = [v for v in weights.values() if v > args.floor]
        print("  %-48s %8d events over %3d of %3d descriptors"
              % (p.name[:48], int(sum(fired)), len(fired), len(weights)))
    with open(args.out, "w", encoding="utf-8") as fh:
        json.dump(profile, fh, indent=2, sort_keys=True)
    print("total %d events, %d bytes, profile written to %s"
          % (tally["processed"], tally["etl_bytes"], args.out))
    if not args.keep_etl:
        os.remove(etl)
    return 0


def cmd_session(args) -> int:
    provs = _load(args)
    p = _provider(args, provs)
    targets = select(p, _selector(args))
    weights = _weights(args, p)
    plan = carve.plan_exact(p, targets, weights)
    etl = os.path.abspath(args.etl)
    print("%s\n%s\ncapturing for %.0fs" % (p.name, plan.filt, args.seconds))
    with TraceSession(args.session, etl, buffer_kb=256, min_buffers=64,
                      max_buffers=1024) as sess:
        sess.enable(p.guid, plan.filt)
        time.sleep(args.seconds)
        stats = sess.stop()
    tally = count_events(etl)
    on, off = split_counts(tally["counts"], p.guid, {e.id for e in targets})
    print("captured %d target events and %d collateral events into %s (%d bytes)"
          % (on, off, etl, stats.get("etl_bytes", 0)))
    if tally["lost"]:
        print("warning: %d events lost" % tally["lost"])
    return 0


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="etwcarve",
        description="Carve the smallest ETW filter that still delivers the "
                    "events you asked for.")
    ap.add_argument("--cache", default=manifest.DEFAULT_CACHE,
                    help="manifest cache, harvested on first use")
    sub = ap.add_subparsers(dest="command", required=True)

    p = sub.add_parser("providers", help="list the publishers on this machine")
    p.add_argument("--grep", help="substring filter on the publisher name")
    p.add_argument("--limit", type=int, default=40)
    p.set_defaults(func=cmd_providers)

    p = sub.add_parser("show", help="dump one publisher's keywords and events")
    p.add_argument("provider")
    p.set_defaults(func=cmd_show)

    p = sub.add_parser("carve", help="solve for a filter and print it")
    p.add_argument("provider")
    p.add_argument("--ids", type=int, nargs="+", help="target event ids")
    p.add_argument("--tasks", nargs="+", help="target task names")
    p.add_argument("--task-re", help="target tasks matching this regex")
    p.add_argument("--profile", help="volume profile from etwcarve measure")
    p.add_argument("--emit", default="logman",
                   choices=sorted(emit.RENDERERS), help="collector to render for")
    p.set_defaults(func=cmd_carve)

    p = sub.add_parser("measure", help="build a volume profile (needs admin)")
    p.add_argument("providers", nargs="+")
    p.add_argument("--seconds", type=float, default=10.0)
    p.add_argument("--out", default="profile.json")
    p.add_argument("--etl", default="etwcarve-profile.etl")
    p.add_argument("--session", default="etwcarve-measure")
    p.add_argument("--floor", type=float, default=0.5,
                   help="weight for descriptors that never fired")
    p.add_argument("--keep-etl", action="store_true")
    p.set_defaults(func=cmd_measure)

    p = sub.add_parser("session", help="capture with the carved filter (needs admin)")
    p.add_argument("provider")
    p.add_argument("--ids", type=int, nargs="+")
    p.add_argument("--tasks", nargs="+")
    p.add_argument("--task-re")
    p.add_argument("--profile")
    p.add_argument("--seconds", type=float, default=10.0)
    p.add_argument("--etl", default="carved.etl")
    p.add_argument("--session", default="etwcarve")
    p.set_defaults(func=cmd_session)
    return ap


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except OSError as exc:
        if getattr(exc, "winerror", None) == 5 or exc.errno == 13:
            print("access denied: ETW sessions need an elevated prompt",
                  file=sys.stderr)
            return 2
        raise


if __name__ == "__main__":
    raise SystemExit(main())
