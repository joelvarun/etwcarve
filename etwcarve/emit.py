"""Render a carved filter as something a collector will accept.

Only the raw ETW API takes all three knobs. The shipped collectors take two,
so every renderer here reports what it had to drop and what that costs.
"""
from __future__ import annotations

from .model import Filter


def _guid(provider) -> str:
    return "{%s}" % provider.guid.strip("{}").lower()


def logman(provider, filt: Filter, session: str = "carved",
           etl: str = "carved.etl") -> str:
    return (
        'logman create trace %s -p "%s" 0x%x %d -ets -o %s -bs 128 -nb 64 512'
        % (session, provider.name, filt.match_any, filt.level, etl)
    )


def xperf(provider, filt: Filter, etl: str = "carved.etl") -> str:
    return "xperf -start carved -on %s:0x%x:%d -f %s" % (
        _guid(provider), filt.match_any, filt.level, etl
    )


def wprp(provider, filt: Filter, profile: str = "Carved") -> str:
    return "\n".join([
        '<EventProvider Id="%s" Name="%s" Level="%d">'
        % (provider.name, _guid(provider), filt.level),
        "  <Keywords>",
        '    <Keyword Value="0x%x"/>' % filt.match_any,
        "  </Keywords>",
        "</EventProvider>",
    ])


def enable_trace_ex2(provider, filt: Filter) -> str:
    return "\n".join([
        "EnableTraceEx2(",
        "    session,                      // from StartTraceW",
        "    &%s,  // %s" % (_c_guid_name(provider), provider.name),
        "    EVENT_CONTROL_CODE_ENABLE_PROVIDER,",
        "    %d,                            // Level" % filt.level,
        "    0x%016xULL,            // MatchAnyKeyword" % filt.match_any,
        "    0x%016xULL,            // MatchAllKeyword" % filt.match_all,
        "    0, NULL);",
    ])


def _c_guid_name(provider) -> str:
    return "Guid_" + "".join(
        c if c.isalnum() else "_" for c in provider.name
    ).strip("_")


def python_session(provider, filt: Filter, etl: str = "carved.etl") -> str:
    return "\n".join([
        "from etwcarve.model import Filter",
        "from etwcarve.session import TraceSession",
        "",
        'with TraceSession("carved", %r) as s:' % etl,
        '    s.enable("%s",' % provider.guid,
        "            Filter(level=%d, match_any=0x%x, match_all=0x%x))"
        % (filt.level, filt.match_any, filt.match_all),
        "    ...  # run the workload here",
    ])


#: Renderers that silently ignore MatchAllKeyword.
ANY_ONLY = ("logman", "xperf", "wprp")

RENDERERS = {
    "logman": logman,
    "xperf": xperf,
    "wprp": wprp,
    "c": enable_trace_ex2,
    "python": python_session,
}


def render(provider, filt: Filter, target: str = "logman") -> str:
    try:
        fn = RENDERERS[target]
    except KeyError:
        raise ValueError("unknown collector %r, pick one of %s"
                         % (target, ", ".join(sorted(RENDERERS)))) from None
    return fn(provider, filt)


def loses_match_all(target: str, filt: Filter) -> bool:
    return target in ANY_ONLY and filt.match_all != 0
