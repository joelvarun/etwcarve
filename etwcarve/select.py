"""Pick target events out of a provider manifest.

A scenario names what you want to see, not the keyword bits that happen to
carry it. Selectors resolve to a concrete list of event descriptors so the
solver works on the real manifest rather than on guesses.
"""
from __future__ import annotations

import re


class SelectionError(ValueError):
    pass


def select(provider, spec: dict):
    """Resolve one selector dict against a provider.

    Recognised keys, intersected when more than one is given:

    ``ids``       list of event ids
    ``tasks``     list of task names or numbers
    ``task_re``   regular expression matched against the task name
    ``opcodes``   list of opcode numbers
    ``levels``    list of levels to keep
    ``max_level`` keep events at or below this level
    ``channels``  list of channel ids
    """
    events = list(provider.events)
    if "ids" in spec:
        want = {int(i) for i in spec["ids"]}
        events = [e for e in events if e.id in want]
    if "tasks" in spec:
        by_name = {n.lower(): v for v, n in provider.task_names.items()}
        want = set()
        for t in spec["tasks"]:
            if isinstance(t, int):
                want.add(t)
            elif str(t).lower() in by_name:
                want.add(by_name[str(t).lower()])
            else:
                raise SelectionError(
                    "%s declares no task named %r" % (provider.name, t)
                )
        events = [e for e in events if e.task in want]
    if "task_re" in spec:
        rx = re.compile(spec["task_re"], re.IGNORECASE)
        events = [e for e in events if rx.search(provider.task_label(e.task))]
    if "opcodes" in spec:
        want = {int(o) for o in spec["opcodes"]}
        events = [e for e in events if e.opcode in want]
    if "levels" in spec:
        want = {int(x) for x in spec["levels"]}
        events = [e for e in events if e.level in want]
    if "max_level" in spec:
        cap = int(spec["max_level"])
        events = [e for e in events if e.level == 0 or e.level <= cap]
    if "channels" in spec:
        want = {int(c) for c in spec["channels"]}
        events = [e for e in events if e.channel in want]
    if not events:
        raise SelectionError(
            "selector %r matched no event in %s" % (spec, provider.name)
        )
    return events


def describe(provider, events) -> str:
    tasks = sorted({provider.task_label(e.task) for e in events})
    ids = sorted({e.id for e in events})
    head = ", ".join(tasks[:4]) + (" and %d more" % (len(tasks) - 4) if len(tasks) > 4 else "")
    return "%d descriptors, ids %s%s, tasks: %s" % (
        len(events),
        ",".join(str(i) for i in ids[:6]),
        "..." if len(ids) > 6 else "",
        head or "none",
    )
