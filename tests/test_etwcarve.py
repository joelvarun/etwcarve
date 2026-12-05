"""Tests for etwcarve. Nothing here needs administrator rights or a capture."""
from __future__ import annotations

import itertools
import os
import random
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from etwcarve import carve                                        # noqa: E402
from etwcarve.capture import parse_summary, split_counts, weights_for  # noqa: E402
from etwcarve.manifest import parse_publisher, read_publisher     # noqa: E402
from etwcarve.model import EventDesc, Filter, Provider, delivers  # noqa: E402
from etwcarve.select import SelectionError, select                # noqa: E402

CHANNEL = 1 << 63


def make_provider(events, named):
    return Provider(
        name="Test-Provider",
        guid="11111111-2222-3333-4444-555555555555",
        events=[EventDesc(id=i + 1, version=0, level=lvl, task=i + 1, opcode=0,
                          channel=16, keywords=kw)
                for i, (kw, lvl) in enumerate(events)],
        keyword_names={m: "KW_%d" % m for m in named},
        task_names={i + 1: "Task%d" % (i + 1) for i in range(len(events))},
    )


# --------------------------------------------------------------------------
# filter semantics


def test_session_level_zero_means_every_level():
    ev = EventDesc(1, 0, 5, 1, 0, 16, 0x1)
    assert delivers(ev, Filter(level=0, match_any=0x1, match_all=0))
    assert not delivers(ev, Filter(level=4, match_any=0x1, match_all=0))


def test_event_level_zero_ignores_the_level_filter():
    ev = EventDesc(1, 0, 0, 1, 0, 16, 0x1)
    assert delivers(ev, Filter(level=1, match_any=0x1, match_all=0))


def test_match_any_zero_means_every_keyword():
    ev = EventDesc(1, 0, 4, 1, 0, 16, 0x8)
    assert delivers(ev, Filter(level=4, match_any=0, match_all=0))


def test_zero_keyword_event_always_passes_the_keyword_filters():
    ev = EventDesc(1, 0, 4, 1, 0, 16, 0)
    assert delivers(ev, Filter(level=4, match_any=0x1, match_all=0xFF))


def test_match_all_requires_every_bit():
    ev = EventDesc(1, 0, 4, 1, 0, 16, 0x3)
    assert delivers(ev, Filter(4, 0x1, 0x3))
    assert not delivers(ev, Filter(4, 0x1, 0x7))


# --------------------------------------------------------------------------
# the two closed forms


def test_min_level_is_the_largest_target_level():
    targets = [EventDesc(1, 0, 2, 1, 0, 16, 1), EventDesc(2, 0, 5, 2, 0, 16, 1)]
    assert carve.min_level(targets) == 5


def test_min_level_ignores_level_zero_targets():
    assert carve.min_level([EventDesc(1, 0, 0, 1, 0, 16, 1)]) == 1


def test_max_match_all_is_the_target_intersection():
    prov = make_provider([(0x3, 4), (0x5, 4)], named=[0x1, 0x2, 0x4])
    assert carve.max_match_all(prov.events, prov) == 0x1


def test_max_match_all_clips_unnamed_bits():
    prov = make_provider([(CHANNEL | 0x3, 4), (CHANNEL | 0x3, 4)],
                         named=[0x1, 0x2])
    assert carve.max_match_all(prov.events, prov) == 0x3
    assert carve.max_match_all(prov.events, prov, allow_reserved=True) == CHANNEL | 0x3


def test_max_match_all_is_zero_without_keyword_bearing_targets():
    prov = make_provider([(0, 4), (0x1, 4)], named=[0x1])
    assert carve.max_match_all([prov.events[0]], prov) == 0


# --------------------------------------------------------------------------
# optimality, checked against brute force


def brute_force(provider, targets, weights, allow_reserved=False):
    """Minimum achievable collateral weight over every expressible filter.

    Enumerates every level, every MatchAnyKeyword over the bits any event in
    the provider declares, and every MatchAllKeyword over the bits the solver
    is allowed to use. Only tractable for the small synthetic providers here,
    which is the point: it is an independent check on the two lemmas and the
    MILP rather than a second implementation of them.
    """
    used = 0
    for ev in provider.events:
        used |= ev.keywords
    bits = [b for b in range(64) if used >> b & 1]
    named = carve.named_universe(provider)
    all_bits = [b for b in bits if allow_reserved or named >> b & 1]
    levels = sorted({ev.level for ev in provider.events} | {0, 1})
    target_keys = {ev.key for ev in targets}
    others = [ev for ev in provider.events if ev.key not in target_keys]
    best = None
    for level in levels:
        for n_any in range(len(bits) + 1):
            for any_combo in itertools.combinations(bits, n_any):
                any_mask = sum(1 << b for b in any_combo)
                for n_all in range(len(all_bits) + 1):
                    for all_combo in itertools.combinations(all_bits, n_all):
                        filt = Filter(level, any_mask, sum(1 << b for b in all_combo))
                        if not all(delivers(ev, filt) for ev in targets):
                            continue
                        cost = sum(weights.get(ev.id, 1.0) for ev in others
                                   if delivers(ev, filt))
                        if best is None or cost < best:
                            best = cost
    return best


@pytest.mark.parametrize("seed", range(25))
def test_exact_matches_brute_force(seed):
    rng = random.Random(seed)
    n_bits = rng.randint(2, 4)
    named = [1 << b for b in range(n_bits)]
    events = []
    for _ in range(rng.randint(3, 7)):
        kw = 0
        for b in range(n_bits):
            if rng.random() < 0.5:
                kw |= 1 << b
        if kw and rng.random() < 0.7:
            kw |= CHANNEL
        events.append((kw, rng.choice([2, 4, 5])))
    prov = make_provider(events, named)
    targets = rng.sample(prov.events, rng.randint(1, max(1, len(prov.events) - 1)))
    weights = {ev.id: rng.choice([0.5, 1.0, 10.0, 500.0]) for ev in prov.events}
    plan = carve.plan_exact(prov, targets, weights)
    assert plan.missing == 0
    assert plan.proven_optimal
    assert plan.weighted_collateral == pytest.approx(
        brute_force(prov, targets, weights))


def test_exact_is_never_worse_than_the_other_strategies():
    rng = random.Random(99)
    for _ in range(40):
        named = [1 << b for b in range(4)]
        events = [(rng.randrange(1, 16) | CHANNEL, 4) for _ in range(rng.randint(4, 9))]
        prov = make_provider(events, named)
        targets = rng.sample(prov.events, rng.randint(1, 3))
        weights = {ev.id: rng.choice([0.5, 1.0, 50.0]) for ev in prov.events}
        plans = carve.plan_all_strategies(prov, targets, weights)
        assert all(p.missing == 0 for p in plans.values())
        best = plans["exact"].weighted_collateral
        for name, plan in plans.items():
            assert best <= plan.weighted_collateral + 1e-9, name


def test_every_strategy_keeps_every_target():
    prov = make_provider([(CHANNEL | 0x3, 4), (CHANNEL | 0x5, 2),
                          (CHANNEL | 0x1, 5), (0, 4)], named=[0x1, 0x2, 0x4])
    for targets in ([prov.events[0]], [prov.events[3]], prov.events[:2]):
        for name, plan in carve.plan_all_strategies(prov, targets).items():
            assert plan.missing == 0, name


# --------------------------------------------------------------------------
# selectors


def test_select_by_task_name_and_id():
    prov = make_provider([(0x1, 4), (0x2, 4), (0x4, 4)], named=[0x1, 0x2, 0x4])
    assert [e.id for e in select(prov, {"tasks": ["Task2"]})] == [2]
    assert [e.id for e in select(prov, {"ids": [1, 3]})] == [1, 3]
    assert [e.id for e in select(prov, {"task_re": "Task[13]"})] == [1, 3]


def test_select_rejects_an_unknown_task():
    prov = make_provider([(0x1, 4)], named=[0x1])
    with pytest.raises(SelectionError):
        select(prov, {"tasks": ["NoSuchTask"]})


def test_select_rejects_an_empty_match():
    prov = make_provider([(0x1, 4)], named=[0x1])
    with pytest.raises(SelectionError):
        select(prov, {"ids": [999]})


# --------------------------------------------------------------------------
# manifest parsing


SAMPLE = """\
name: Test-Provider
guid: 11111111-2222-3333-4444-555555555555
keywords:
  keyword:
    name: KW_PROCESS
    mask: 10
    message:
  keyword:
    name: KW_THREAD
    mask: 20
    message:
tasks:
  task:
    name: ProcessStart
    value: 1
    message:
events:
  event:
    value: 1
    version: 0
    opcode: 1
    channel: 16
    level: 4
    task: 1
    keywords: 0x8000000000000010
    message: 100
  event:
    value: 2
    version: 1
    opcode: 2
    channel: 16
    level: 5
    task: 1
    keywords: 0x8000000000000020
    message: 101
"""


def test_keyword_masks_parse_as_hex_and_levels_as_decimal():
    guid, keywords, events, tasks = parse_publisher(SAMPLE)
    assert guid == "11111111-2222-3333-4444-555555555555"
    assert [k["mask"] for k in keywords] == ["10", "20"]
    assert [e["level"] for e in events] == ["4", "5"]
    assert [t["name"] for t in tasks] == ["ProcessStart"]


@pytest.mark.skipif(os.name != "nt", reason="needs wevtutil")
def test_reads_a_real_publisher_off_this_machine():
    prov = read_publisher("Microsoft-Windows-Kernel-Process")
    assert prov is not None
    assert prov.keyword_names[0x10] == "WINEVENT_KEYWORD_PROCESS"
    assert prov.task_names[1] == "ProcessStart"
    start = [e for e in prov.events if e.id == 1]
    assert start and all(e.keywords & 0x10 for e in start)


# --------------------------------------------------------------------------
# trace summary parsing


SUMMARY = """\
Files Processed:
\tx.etl
Total Buffers Processed 17
Total Events  Processed 326
Total Events  Lost      2
+------------------------------------------------------------------+
|Event Count   Event Name           Event ID        Version   Guid |
+------------------------------------------------------------------+
|          2   EventTrace           0               2               {68fdd900-4a3e-11d1-84f4-0000f80464e3}|
|        163   Microsoft-Windows-Kernel-Process  1               4               {22fb2cd6-0e7b-422b-a0c7-2fad1fd0e716}|
|        161   Some Provider With Spaces  2               2               {22fb2cd6-0e7b-422b-a0c7-2fad1fd0e716}|
"""


def test_summary_parsing_drops_the_session_header_rows():
    out = parse_summary(SUMMARY)
    assert out["processed"] == 326
    assert out["lost"] == 2
    assert out["counts"] == {
        ("22fb2cd6-0e7b-422b-a0c7-2fad1fd0e716", 1, 4): 163,
        ("22fb2cd6-0e7b-422b-a0c7-2fad1fd0e716", 2, 2): 161,
    }
    on, off = split_counts(out["counts"],
                           "{22FB2CD6-0E7B-422B-A0C7-2FAD1FD0E716}", [1])
    assert (on, off) == (163, 161)


def test_weights_floor_unobserved_descriptors():
    prov = make_provider([(0x1, 4), (0x2, 4)], named=[0x1, 0x2])
    counts = {(prov.guid, 1, 0): 500}
    weights = weights_for(prov, counts, floor=0.5)
    assert weights == {1: 500.0, 2: 0.5}
