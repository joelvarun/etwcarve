"""Carve the smallest ETW filter that still delivers a target event set.

An ETW session can shape a manifest provider with exactly three knobs: a
level, a MatchAnyKeyword mask and a MatchAllKeyword mask. Given the events you
actually want, choosing those three to minimise everything else is a covering
problem over the provider manifest. Two of the three knobs have closed forms;
the third is an NP-hard hitting set and is solved exactly with a MILP.
"""
from __future__ import annotations

import collections
from dataclasses import dataclass

import numpy as np
from scipy.optimize import Bounds, LinearConstraint, milp
from scipy.sparse import coo_matrix

from .model import MASK64, Filter, bits_of, delivers

#: Ordered from most collateral to least. The first three are what the shipped
#: collectors can express; the last two need MatchAllKeyword, which only the
#: raw ETW API accepts.
STRATEGIES = ("all-keywords", "union", "exact-any-only", "union+all", "exact")


@dataclass
class Plan:
    strategy: str
    provider: str
    filt: Filter
    delivered: int
    collateral: int
    missing: int
    weighted_collateral: float
    proven_optimal: bool = False

    @property
    def precision(self) -> float:
        return 0.0 if not self.delivered else 1.0 - self.collateral / self.delivered


def named_universe(provider) -> int:
    """The keyword bits the provider gives a name in its manifest.

    Manifest compilers reserve the top keyword bits for channels and never
    name them, so two things follow. An engineer reading the keyword table out
    of ``wevtutil gp`` cannot ask for an unnamed bit, which is what keeps the
    manual baseline honest here: ORing the raw event keywords would drag in a
    channel bit, and a channel bit matches every event on the channel.

    The second consequence is in ``max_match_all``.
    """
    out = 0
    for mask in provider.keyword_names:
        out |= mask
    return out


def unused_bit(provider) -> int:
    """A keyword bit no event in this provider declares, or bit 0."""
    used = 0
    for ev in provider.events:
        used |= ev.keywords
    free = [b for b in range(64) if not used >> b & 1]
    return 1 << free[0] if free else 1


def min_level(targets) -> int:
    """Lemma 1. The smallest feasible session level.

    The delivered set is monotone in the session level, so the smallest level
    that keeps every target is optimal. An event declaring level 0 ignores
    level filtering, so it never constrains the choice. Session level 0 means
    "every level", so level 1 is the tightest non-trivial setting.
    """
    levels = [ev.level for ev in targets if ev.level > 0]
    return max(levels) if levels else 1


def max_match_all(targets, provider, allow_reserved: bool = False) -> int:
    """Lemma 2. The largest safe MatchAllKeyword.

    MatchAllKeyword passes an event only when every bit of the mask is present
    in the event keyword, so the delivered set shrinks monotonically as bits
    are added. Every target with a non-zero keyword must contain the whole
    mask, which bounds the mask by the intersection of the target keywords;
    that bound is itself feasible, therefore optimal. The bound does not
    mention MatchAnyKeyword, so the two knobs decouple.

    The mask is then clipped to the named keyword bits, because a provider is
    free to inspect MatchAllKeyword in its own enable callback and some do.
    Microsoft-Windows-Kernel-File on this machine goes completely silent when
    MatchAllKeyword carries its channel bit, which the manifest does declare
    on every one of its events: 1415 events with the bit cleared, 0 with it
    set. Clipping costs nothing measurable, because a channel bit is present
    on every event of that channel and so excludes nothing by itself. Pass
    ``allow_reserved=True`` to keep the unnamed bits and discriminate between
    the channels of a multi-channel provider.
    """
    masks = [ev.keywords for ev in targets if ev.keywords]
    if not masks:
        return 0
    out = MASK64
    for mask in masks:
        out &= mask
    return out if allow_reserved else out & named_universe(provider)


def _split(provider, targets):
    keys = {ev.key for ev in targets}
    return [ev for ev in provider.events if ev.key not in keys]


def _weighted(events, weights):
    if weights is None:
        return {ev.key: 1.0 for ev in events}
    return {
        ev.key: float(weights.get(ev.key, weights.get(ev.id, 1.0))) for ev in events
    }


def evaluate(provider, targets, filt: Filter, weights=None) -> Plan:
    others = _split(provider, targets)
    w = _weighted(others, weights)
    collateral = [ev for ev in others if delivers(ev, filt)]
    hit = sum(1 for ev in targets if delivers(ev, filt))
    return Plan(
        strategy="given",
        provider=provider.name,
        filt=filt,
        delivered=hit + len(collateral),
        collateral=len(collateral),
        missing=len({ev.key for ev in targets}) - hit,
        weighted_collateral=sum(w[ev.key] for ev in collateral),
    )


def _candidate_bits(targets) -> list[int]:
    union = 0
    for ev in targets:
        union |= ev.keywords
    return bits_of(union)


def _collateral_masks(others, level, match_all, cand_mask, weights):
    """Group reachable collateral by the part of its keyword we can control."""
    w = _weighted(others, weights)
    forced = 0.0
    groups = collections.Counter()
    for ev in others:
        if level and ev.level and ev.level > level:
            continue
        if ev.keywords == 0:
            forced += w[ev.key]
            continue
        if ev.keywords & match_all != match_all:
            continue
        reachable = ev.keywords & cand_mask
        if reachable:
            groups[reachable] += w[ev.key]
    return forced, groups


def plan_all_keywords(provider, targets, weights=None) -> Plan:
    """What every collector does by default: no keyword mask, no level cap."""
    plan = evaluate(provider, targets, Filter(0, 0, 0), weights)
    plan.strategy = "all-keywords"
    return plan


def plan_union(provider, targets, weights=None, use_match_all=False) -> Plan:
    """The manual recipe: OR the named keywords of the events you want."""
    level = min_level(targets)
    any_mask = 0
    for ev in targets:
        any_mask |= ev.keywords
    named = named_universe(provider)
    if any_mask & named:
        any_mask &= named
    if any_mask == 0:
        any_mask = unused_bit(provider)
    all_mask = max_match_all(targets, provider) if use_match_all else 0
    plan = evaluate(provider, targets, Filter(level, any_mask, all_mask), weights)
    plan.strategy = "union+all" if use_match_all else "union"
    return plan


def plan_greedy(provider, targets, weights=None, use_match_all=True) -> Plan:
    """Greedy hitting set: repeatedly take the cheapest collateral-per-target bit."""
    level = min_level(targets)
    all_mask = max_match_all(targets, provider) if use_match_all else 0
    need = [ev.keywords for ev in targets if ev.keywords]
    if not need:
        plan = evaluate(provider, targets,
                        Filter(level, unused_bit(provider), all_mask), weights)
        plan.strategy = "greedy"
        return plan
    cand = _candidate_bits(targets)
    cand_mask = 0
    for b in cand:
        cand_mask |= 1 << b
    _, groups = _collateral_masks(
        _split(provider, targets), level, all_mask, cand_mask, weights
    )
    chosen, uncovered, paid = 0, list(need), set()
    while uncovered:
        best, best_score = None, None
        for b in cand:
            if chosen >> b & 1:
                continue
            gain = sum(1 for m in uncovered if m >> b & 1)
            if not gain:
                continue
            cost = sum(wt for m, wt in groups.items() if m >> b & 1 and m not in paid)
            score = cost / gain
            if best_score is None or score < best_score:
                best, best_score = b, score
        if best is None:
            break
        chosen |= 1 << best
        paid |= {m for m in groups if m >> best & 1}
        uncovered = [m for m in uncovered if not m >> best & 1]
    plan = evaluate(provider, targets, Filter(level, chosen, all_mask), weights)
    plan.strategy = "greedy"
    return plan


def plan_exact(provider, targets, weights=None, time_limit=30.0,
               use_match_all=True) -> Plan:
    """Exact minimum-collateral filter.

    Level and MatchAllKeyword come from the two lemmas above. What is left is
    to pick a MatchAnyKeyword that hits every target keyword mask while
    minimising the weight of the non-target events whose keyword it also
    touches: a weighted red-blue hitting set, solved here as a MILP with one
    binary per candidate keyword bit and one binary per reachable collateral
    group. Bits outside the union of the target keywords are excluded because
    setting one can only admit collateral, never cover a target.
    """
    level = min_level(targets)
    all_mask = max_match_all(targets, provider) if use_match_all else 0
    label = "exact" if use_match_all else "exact-any-only"
    need = sorted({ev.keywords for ev in targets if ev.keywords})
    if not need:
        plan = evaluate(provider, targets,
                        Filter(level, unused_bit(provider), all_mask), weights)
        plan.strategy, plan.proven_optimal = label, True
        return plan
    cand = _candidate_bits(targets)
    slot = {b: i for i, b in enumerate(cand)}
    cand_mask = 0
    for b in cand:
        cand_mask |= 1 << b
    _, groups = _collateral_masks(
        _split(provider, targets), level, all_mask, cand_mask, weights
    )
    gmasks = sorted(groups)
    n_bits, n_grp = len(cand), len(gmasks)
    cost = np.concatenate([np.zeros(n_bits), np.array([groups[m] for m in gmasks])])
    rows, cols, vals, lo, hi = [], [], [], [], []
    row = 0
    for mask in need:
        for b in bits_of(mask):
            rows.append(row)
            cols.append(slot[b])
            vals.append(1.0)
        lo.append(1.0)
        hi.append(np.inf)
        row += 1
    for j, mask in enumerate(gmasks):
        for b in bits_of(mask):
            rows.append(row)
            cols.append(slot[b])
            vals.append(1.0)
            rows.append(row)
            cols.append(n_bits + j)
            vals.append(-1.0)
            lo.append(-np.inf)
            hi.append(0.0)
            row += 1
    matrix = coo_matrix((vals, (rows, cols)), shape=(row, n_bits + n_grp))
    res = milp(
        c=cost,
        constraints=LinearConstraint(matrix, lo, hi),
        integrality=np.ones(n_bits + n_grp),
        bounds=Bounds(0, 1),
        options={"time_limit": time_limit},
    )
    if not res.success:
        plan = plan_greedy(provider, targets, weights, use_match_all)
        plan.strategy = label
        return plan
    any_mask = 0
    for b, i in slot.items():
        if res.x[i] > 0.5:
            any_mask |= 1 << b
    plan = evaluate(provider, targets, Filter(level, any_mask, all_mask), weights)
    plan.strategy = label
    plan.proven_optimal = res.status == 0
    return plan


PLANNERS = {
    "all-keywords": plan_all_keywords,
    "union": plan_union,
    "exact-any-only": lambda p, t, w=None: plan_exact(p, t, w, use_match_all=False),
    "union+all": lambda p, t, w=None: plan_union(p, t, w, use_match_all=True),
    "greedy": plan_greedy,
    "exact": plan_exact,
}


def plan_all_strategies(provider, targets, weights=None) -> dict:
    return {name: PLANNERS[name](provider, targets, weights) for name in STRATEGIES}
