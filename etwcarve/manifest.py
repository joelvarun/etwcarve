"""Read ETW publisher manifests off the local machine.

Everything comes from ``wevtutil``, which is present on every Windows install
and needs no privileges. ``wevtutil gp <name> /ge:true`` prints the publisher
metadata plus one record per declared event, including the event keyword mask
and level, which is all the filter algebra needs, alongside the symbolic
keyword and task names, so targets can be named rather than numbered.

The ``/gm:true`` flag is deliberately not used. It resolves message strings,
but those strings are multi-line and their indented lines are
indistinguishable from the key/value records around them, which silently
truncated 7796 of 56059 event descriptors on this machine.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
from concurrent.futures import ThreadPoolExecutor

from .model import EventDesc, Provider

_FIELD = re.compile(r"^(\s*)(\w+):\s*(.*?)\s*$")
DEFAULT_CACHE = os.path.join(
    os.environ.get("LOCALAPPDATA", os.path.expanduser("~")), "etwcarve", "manifests.json"
)


def _to_int(text: str, default: int = 0) -> int:
    """Decimal unless 0x-prefixed. Levels, ids, tasks and opcodes print decimal.

    Verified against the manifests on this machine: Office declares a level
    named wls:Verbose100 whose value prints as 100, and event ids run past
    62000, which would overflow the USHORT field if the field were hex.
    """
    text = (text or "").strip()
    if not text:
        return default
    try:
        return int(text, 16) if text.lower().startswith("0x") else int(text)
    except ValueError:
        return default


def _to_mask(text: str) -> int:
    """Keyword masks print as hex with no 0x prefix.

    Verified the same way: every declared mask on this machine is a single bit
    read as hex (1, 2, 4, 8, 10, 20, ... 8000000000000) and none of them is a
    power of two read as decimal.
    """
    text = (text or "").strip()
    if not text:
        return 0
    try:
        return int(text, 16)
    except ValueError:
        return 0


def list_publishers() -> list[str]:
    out = subprocess.run(
        ["wevtutil", "ep"], capture_output=True, text=True, errors="replace"
    ).stdout
    return [line.strip() for line in out.splitlines() if line.strip()]


def parse_publisher(text: str):
    """Parse ``wevtutil gp /ge:true`` text output.

    The format is a two-space-per-level indented key/value tree. A line whose
    value is empty opens a new record inside the current top-level section.
    """
    guid, section, record = "", "", None
    keywords, events, tasks = [], [], []
    for line in text.splitlines():
        m = _FIELD.match(line)
        if not m or not line.strip():
            continue
        indent, key, val = len(m.group(1)), m.group(2), m.group(3)
        if indent == 0:
            section, record = key, None
            if key == "guid":
                guid = val
        elif indent == 2 and val == "":
            record = {}
            if section == "keywords" and key == "keyword":
                keywords.append(record)
            elif section == "events" and key == "event":
                events.append(record)
            elif section == "tasks" and key == "task":
                tasks.append(record)
        elif record is not None and indent >= 4:
            record[key] = val
    return guid, keywords, events, tasks


def read_publisher(name: str, timeout: float = 30.0) -> Provider | None:
    try:
        proc = subprocess.run(
            ["wevtutil", "gp", name, "/ge:true"],
            capture_output=True, text=True, errors="replace", timeout=timeout,
        )
    except (subprocess.TimeoutExpired, OSError):
        return None
    if proc.returncode != 0 or not proc.stdout.strip():
        return None
    guid, keywords, events, tasks = parse_publisher(proc.stdout)
    descs = [
        EventDesc(
            id=_to_int(e.get("value")),
            version=_to_int(e.get("version")),
            level=_to_int(e.get("level")),
            task=_to_int(e.get("task")),
            opcode=_to_int(e.get("opcode")),
            channel=_to_int(e.get("channel")),
            keywords=_to_int(e.get("keywords")),
        )
        for e in events
        if "value" in e
    ]
    if not descs:
        return None
    return Provider(
        name=name,
        guid=guid,
        events=descs,
        keyword_names={
            _to_mask(k.get("mask")): k["name"] for k in keywords if k.get("name")
        },
        task_names={
            _to_int(t.get("value")): t["name"] for t in tasks if t.get("name")
        },
    )


def _sweep(names, workers, progress):
    found = {}
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for i, prov in enumerate(pool.map(read_publisher, names)):
            if prov is not None:
                found[prov.name] = prov
            if progress and i % 100 == 0:
                progress(i, len(names), len(found))
    return found


def harvest(names=None, workers: int = 8, passes: int = 1, progress=None):
    """Read every publisher.

    There is no completeness marker in the ``wevtutil`` output, so a truncated
    answer cannot be detected from a single read. ``passes`` sweeps more than
    once and keeps the longest answer per publisher; the names that differed
    between sweeps are left on ``harvest.disagreed``. Two full sweeps on this
    machine agreed on all 926 publishers and all 56059 descriptors, so one
    pass is the default.
    """
    names = list(names) if names is not None else list_publishers()
    best: dict[str, Provider] = {}
    disagreed = set()
    for _ in range(max(1, passes)):
        for name, prov in _sweep(names, workers, progress).items():
            prior = best.get(name)
            if prior is None:
                best[name] = prov
            elif len(prov.events) != len(prior.events):
                disagreed.add(name)
                if len(prov.events) > len(prior.events):
                    best[name] = prov
    harvest.disagreed = sorted(disagreed)
    return [best[n] for n in sorted(best)]


def save(providers, path: str) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    blob = [
        {
            "name": p.name,
            "guid": p.guid,
            "keywords": [{"mask": m, "name": n} for m, n in p.keyword_names.items()],
            "tasks": [{"value": v, "name": n} for v, n in p.task_names.items()],
            "events": [vars(e) for e in p.events],
        }
        for p in providers
    ]
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(blob, fh, separators=(",", ":"))


def load(path: str = DEFAULT_CACHE) -> list[Provider]:
    with open(path, encoding="utf-8") as fh:
        blob = json.load(fh)
    return [
        Provider(
            name=p["name"],
            guid=p.get("guid", ""),
            events=[EventDesc(**e) for e in p["events"]],
            keyword_names={k["mask"]: k["name"] for k in p.get("keywords", [])},
            task_names={t["value"]: t["name"] for t in p.get("tasks", [])},
        )
        for p in blob
    ]


def load_or_harvest(path: str = DEFAULT_CACHE, progress=None) -> list[Provider]:
    if os.path.exists(path):
        return load(path)
    providers = harvest(progress=progress)
    save(providers, path)
    return providers


def index(providers) -> dict[str, Provider]:
    return {p.name: p for p in providers}
