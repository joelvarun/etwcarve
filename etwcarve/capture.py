"""Count what an ETW trace file actually contains.

``tracerpt -summary`` emits an exact per-event-descriptor tally and is present
on every Windows install, so it is used as the ground truth for what a filter
really delivered.
"""
from __future__ import annotations

import os
import re
import subprocess
import tempfile

_ROW = re.compile(
    r"^\|\s*(\d+)\s+(.*?)\s+(\d+)\s+(\d+)\s+\{([0-9A-Fa-f\-]{36})\}\s*\|$"
)
_TOTAL = re.compile(r"^Total Events\s+(Processed|Lost)\s+(\d+)")
#: The session itself writes header records under this GUID.
ETW_HEADER_GUID = "68fdd900-4a3e-11d1-84f4-0000f80464e3"


def parse_summary(text: str) -> dict:
    counts, processed, lost = {}, 0, 0
    for line in text.splitlines():
        m = _TOTAL.match(line.strip())
        if m:
            if m.group(1) == "Processed":
                processed = int(m.group(2))
            else:
                lost = int(m.group(2))
            continue
        m = _ROW.match(line.rstrip())
        if not m:
            continue
        count, _, eid, version, guid = m.groups()
        guid = guid.lower()
        if guid == ETW_HEADER_GUID:
            continue
        key = (guid, int(eid), int(version))
        counts[key] = counts.get(key, 0) + int(count)
    return {"counts": counts, "processed": processed, "lost": lost}


def count_events(etl_path: str) -> dict:
    """Run tracerpt over an .etl and return per-descriptor counts."""
    work = tempfile.mkdtemp(prefix="etwcarve-")
    summary = os.path.join(work, "summary.txt")
    report = os.path.join(work, "report.xml")
    proc = subprocess.run(
        ["tracerpt", os.path.abspath(etl_path), "-summary", summary,
         "-report", report, "-f", "XML", "-y"],
        capture_output=True, text=True, errors="replace",
    )
    if not os.path.exists(summary):
        raise RuntimeError("tracerpt produced no summary: %s" % proc.stdout.strip())
    with open(summary, encoding="utf-8", errors="replace") as fh:
        out = parse_summary(fh.read())
    out["etl_bytes"] = os.path.getsize(etl_path)
    for name in (summary, report):
        try:
            os.remove(name)
        except OSError:
            pass
    try:
        os.rmdir(work)
    except OSError:
        pass
    return out


def weights_for(provider, counts: dict, floor: float = 0.5) -> dict:
    """Turn a measured tally into per-event-id weights for the solver.

    Counts are aggregated by event id, not by (id, version): a trace carries
    whatever version the running binary emits, which need not be the newest
    version the manifest declares.

    Descriptors that never fired get ``floor`` rather than zero. Zero would
    let the solver admit an unbounded number of unseen descriptors for free,
    which is a bad bet on a machine whose workload later changes. A floor
    below one keeps measured volume dominant while still breaking ties toward
    the smaller event surface.
    """
    guid = provider.guid.strip("{}").lower()
    seen: dict[int, float] = {}
    for (g, eid, _version), n in counts.items():
        if g == guid:
            seen[eid] = seen.get(eid, 0.0) + n
    return {ev.id: seen.get(ev.id, floor) for ev in provider.events}


def split_counts(counts: dict, guid: str, target_ids) -> tuple[int, int]:
    """Split a tally for one provider into (target events, collateral events).

    Matching is on event id alone: a trace carries the id and version that the
    provider emitted, and a target selected by id covers all of its versions.
    """
    guid = guid.strip("{}").lower()
    want = {int(i) for i in target_ids}
    on, off = 0, 0
    for (g, eid, _version), n in counts.items():
        if g != guid:
            continue
        if eid in want:
            on += n
        else:
            off += n
    return on, off
