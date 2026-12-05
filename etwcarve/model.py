"""Event descriptors and the exact ETW manifest-provider filter predicate."""
from __future__ import annotations

from dataclasses import dataclass, field

MASK64 = (1 << 64) - 1

#: ETW treats a session level of 0 as "every level".
LEVEL_ALL = 0


@dataclass(frozen=True)
class EventDesc:
    """One event descriptor as declared in a publisher manifest."""

    id: int
    version: int
    level: int
    task: int
    opcode: int
    channel: int
    keywords: int

    @property
    def key(self) -> tuple[int, int]:
        return (self.id, self.version)


@dataclass
class Provider:
    name: str
    guid: str
    events: list[EventDesc]
    keyword_names: dict[int, str] = field(default_factory=dict)
    task_names: dict[int, str] = field(default_factory=dict)

    def keyword_label(self, mask: int) -> str:
        """Render a mask as named keywords plus a hex remainder."""
        parts, rest = [], mask
        for bit_mask, name in sorted(self.keyword_names.items(), reverse=True):
            if bit_mask and rest & bit_mask == bit_mask:
                parts.append(name)
                rest &= ~bit_mask
        if rest:
            parts.append(hex(rest))
        return " | ".join(parts) if parts else "0"

    def task_label(self, task: int) -> str:
        return self.task_names.get(task, "task:%d" % task)


@dataclass(frozen=True)
class Filter:
    """A session-side filter: exactly the knobs EnableTraceEx2 accepts."""

    level: int
    match_any: int
    match_all: int

    def __str__(self) -> str:
        return "level=%d any=0x%016x all=0x%016x" % (
            self.level,
            self.match_any,
            self.match_all,
        )


def delivers(ev: EventDesc, f: Filter) -> bool:
    """Exact manifest-provider filter test used by the ETW runtime.

    Three rules, in the order the runtime applies them:

    1. Level. A session level of 0 means every level. Otherwise the event is
       dropped unless ``event.level <= session.level``. An event level of 0
       means the event ignores level filtering.
    2. MatchAnyKeyword. A session MatchAnyKeyword of 0 means every keyword.
       An event keyword of 0 always passes the keyword filters.
    3. MatchAllKeyword. Applied only when MatchAnyKeyword is non-zero and the
       event keyword is non-zero: every bit of MatchAllKeyword must be present
       in the event keyword.
    """
    if f.level != LEVEL_ALL and ev.level != 0 and ev.level > f.level:
        return False
    if ev.keywords == 0 or f.match_any == 0:
        return True
    if ev.keywords & f.match_any == 0:
        return False
    return ev.keywords & f.match_all == f.match_all


def delivered_set(events, f: Filter):
    return [ev for ev in events if delivers(ev, f)]


def bits_of(mask: int) -> list[int]:
    return [b for b in range(64) if mask >> b & 1]


def mask_of(bits) -> int:
    m = 0
    for b in bits:
        m |= 1 << b
    return m
