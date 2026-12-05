"""Render docs/before_after.png from the measured live results."""
from __future__ import annotations

import argparse
import json
import os

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt                                   # noqa: E402
from matplotlib.ticker import FuncFormatter                       # noqa: E402

SURFACE = "#fcfcfb"
INK = "#0b0b0b"
INK_2 = "#52514e"
MUTED = "#898781"
GRID = "#e1e0d9"
AXIS = "#c3c2b7"

#: One hue, light to dark, so the ramp reads as progressively tighter
#: filtering. Validated as an ordinal ramp against the light surface.
RAMP = ["#86b6ef", "#5598e7", "#2a78d6", "#184f95"]

ORDER = ["all-keywords", "union", "exact-any-only", "exact"]
LABELS = {
    "all-keywords": "collector default, no keyword mask",
    "union": "manual union of the named keywords",
    "exact-any-only": "exact MatchAny, the best a collector can set",
    "exact": "exact MatchAny and MatchAll, etwcarve",
}
SHORT = {
    "all-keywords": "collector\ndefault",
    "union": "manual\nunion",
    "exact-any-only": "exact\nMatchAny",
    "exact": "exact\nboth masks",
}


def thousands(value, _pos):
    if value >= 1000:
        return "%gk" % (value / 1000)
    return "%d" % value


def style(ax):
    ax.set_facecolor(SURFACE)
    for side in ("top", "right"):
        ax.spines[side].set_visible(False)
    for side in ("left", "bottom"):
        ax.spines[side].set_color(AXIS)
        ax.spines[side].set_linewidth(1.0)
    ax.tick_params(colors=MUTED, labelsize=9, length=0)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--results", default="docs/live_results.json")
    ap.add_argument("--out", default="docs/before_after.png")
    args = ap.parse_args()
    res = json.load(open(args.results, encoding="utf-8"))

    names = [s["name"] for s in res["scenarios"]]
    collateral = {
        k: [s["measured"][k]["collateral"] for s in res["scenarios"]]
        for k in ORDER
    }
    totals = [res["session_totals"][k]["events"] for k in ORDER]

    fig = plt.figure(figsize=(13.4, 6.6), facecolor=SURFACE, dpi=170)
    grid = fig.add_gridspec(1, 2, width_ratios=[2.45, 1.0], wspace=0.22,
                            left=0.175, right=0.975, top=0.80, bottom=0.14)
    ax = fig.add_subplot(grid[0, 0])
    bx = fig.add_subplot(grid[0, 1])
    style(ax)
    style(bx)

    # ---- panel A: collateral events per scenario, one bar per strategy
    span, gap = 0.80, 0.035
    height = (span - gap * (len(ORDER) - 1)) / len(ORDER)
    centres = range(len(names))
    for i, key in enumerate(ORDER):
        offset = i * (height + gap) - span / 2 + height / 2
        ax.barh([c + offset for c in centres], collateral[key], height=height,
                color=RAMP[i], label=LABELS[key], zorder=3)
        for c, value in zip(centres, collateral[key]):
            ax.text(value + max(max(collateral["all-keywords"]), 1) * 0.008,
                    c + offset, "{:,}".format(value), va="center", ha="left",
                    fontsize=8.4, color=INK_2, zorder=4)
    ax.set_yticks(list(centres))
    ax.set_yticklabels([
        "%s\n%s" % (s["name"], s["provider"].replace("Microsoft-Windows-", ""))
        for s in res["scenarios"]], fontsize=9.2, color=INK)
    ax.invert_yaxis()
    ax.set_xlim(0, max(max(collateral["all-keywords"]), 1) * 1.14)
    ax.xaxis.set_major_formatter(FuncFormatter(thousands))
    ax.xaxis.grid(True, color=GRID, linewidth=1.0, zorder=0)
    ax.set_axisbelow(True)
    ax.set_xlabel("collateral events captured (median of %d repetitions)"
                  % res["reps"], fontsize=9.4, color=INK_2, labelpad=8)
    ax.legend(loc="lower right", bbox_to_anchor=(1.0, 0.04),
              frameon=False, fontsize=9.0, labelcolor=INK_2,
              handlelength=1.0, handleheight=1.0, labelspacing=0.9)

    # ---- panel B: whole-session event count
    bars = bx.bar(range(len(ORDER)), totals,
                  color=RAMP, width=0.68, zorder=3)
    for rect, value in zip(bars, totals):
        bx.text(rect.get_x() + rect.get_width() / 2,
                value + max(totals) * 0.018, "{:,}".format(value),
                ha="center", va="bottom", fontsize=9, color=INK)
    bx.set_xticks(range(len(ORDER)))
    bx.set_xticklabels([SHORT[k] for k in ORDER],
                       fontsize=8.6, color=INK)
    bx.set_ylim(0, max(totals) * 1.14)
    bx.yaxis.set_major_formatter(FuncFormatter(thousands))
    bx.yaxis.grid(True, color=GRID, linewidth=1.0, zorder=0)
    bx.set_axisbelow(True)
    bx.set_xlabel("events written to the whole trace session",
                  fontsize=9.4, color=INK_2, labelpad=8)

    cut = 100 * (1 - sum(collateral["exact"]) / sum(collateral["all-keywords"]))
    fig.text(0.012, 0.945,
             "ETW trace collateral: what the session carries that you did not ask for",
             fontsize=14.5, color=INK, fontweight="semibold")
    fig.text(0.012, 0.887,
             "Four scenarios, same fixed workload, real captures on one Windows 11 "
             "machine. Every strategy delivered every target event;",
             fontsize=9.8, color=INK_2)
    fig.text(0.012, 0.850,
             "only the collateral differs. Solving for both keyword masks removes "
             "%.1f%% of the collateral the collector default records." % cut,
             fontsize=9.8, color=INK_2)

    os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
    fig.savefig(args.out, facecolor=SURFACE)
    print("wrote %s  (collateral %d -> %d, %.1f%% cut)"
          % (args.out, sum(collateral["all-keywords"]),
             sum(collateral["exact"]), cut))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
