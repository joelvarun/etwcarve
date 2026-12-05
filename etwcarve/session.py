"""A real ETW trace session, driven through advapi32 with ctypes.

This exists because the common collectors cannot express what the solver
computes. ``logman``, ``xperf`` and ``wpr`` all accept a MatchAnyKeyword and a
level, and none of them accept a MatchAllKeyword, even though the ETW runtime
has honoured one since Vista. Going straight to StartTraceW plus
EnableTraceEx2 gives access to all three knobs.
"""
from __future__ import annotations

import ctypes
import os
import uuid
from ctypes import POINTER, Structure, byref, c_char, c_void_p, sizeof, wintypes

from .model import Filter

advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)

WNODE_FLAG_TRACED_GUID = 0x00020000
EVENT_TRACE_FILE_MODE_SEQUENTIAL = 0x00000001
EVENT_TRACE_CONTROL_STOP = 1
EVENT_TRACE_CONTROL_QUERY = 0
EVENT_CONTROL_CODE_ENABLE_PROVIDER = 1
ENABLE_TRACE_PARAMETERS_VERSION_2 = 2
ERROR_ALREADY_EXISTS = 183
ERROR_WMI_INSTANCE_NOT_FOUND = 4201


class GUID(Structure):
    _fields_ = [
        ("Data1", wintypes.DWORD),
        ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD),
        ("Data4", c_char * 8),
    ]

    @classmethod
    def from_string(cls, text: str) -> "GUID":
        u = uuid.UUID(text)
        d1, d2, d3, *_ = u.fields
        return cls(d1, d2, d3, u.bytes[8:])


class WNODE_HEADER(Structure):
    _fields_ = [
        ("BufferSize", wintypes.ULONG),
        ("ProviderId", wintypes.ULONG),
        ("HistoricalContext", ctypes.c_ulonglong),
        ("TimeStamp", ctypes.c_longlong),
        ("Guid", GUID),
        ("ClientContext", wintypes.ULONG),
        ("Flags", wintypes.ULONG),
    ]


class EVENT_TRACE_PROPERTIES(Structure):
    _fields_ = [
        ("Wnode", WNODE_HEADER),
        ("BufferSize", wintypes.ULONG),
        ("MinimumBuffers", wintypes.ULONG),
        ("MaximumBuffers", wintypes.ULONG),
        ("MaximumFileSize", wintypes.ULONG),
        ("LogFileMode", wintypes.ULONG),
        ("FlushTimer", wintypes.ULONG),
        ("EnableFlags", wintypes.ULONG),
        ("AgeLimit", wintypes.LONG),
        ("NumberOfBuffers", wintypes.ULONG),
        ("FreeBuffers", wintypes.ULONG),
        ("EventsLost", wintypes.ULONG),
        ("BuffersWritten", wintypes.ULONG),
        ("LogBuffersLost", wintypes.ULONG),
        ("RealTimeBuffersLost", wintypes.ULONG),
        ("LoggerThreadId", wintypes.HANDLE),
        ("LogFileNameOffset", wintypes.ULONG),
        ("LoggerNameOffset", wintypes.ULONG),
    ]


class ENABLE_TRACE_PARAMETERS(Structure):
    _fields_ = [
        ("Version", wintypes.ULONG),
        ("EnableProperty", wintypes.ULONG),
        ("ControlFlags", wintypes.ULONG),
        ("SourceId", GUID),
        ("EnableFilterDesc", c_void_p),
        ("FilterDescCount", wintypes.ULONG),
    ]


advapi32.StartTraceW.argtypes = [
    POINTER(ctypes.c_ulonglong), wintypes.LPCWSTR, POINTER(EVENT_TRACE_PROPERTIES)
]
advapi32.StartTraceW.restype = wintypes.ULONG
advapi32.ControlTraceW.argtypes = [
    ctypes.c_ulonglong, wintypes.LPCWSTR, POINTER(EVENT_TRACE_PROPERTIES), wintypes.ULONG
]
advapi32.ControlTraceW.restype = wintypes.ULONG
advapi32.EnableTraceEx2.argtypes = [
    ctypes.c_ulonglong, POINTER(GUID), wintypes.ULONG, ctypes.c_ubyte,
    ctypes.c_ulonglong, ctypes.c_ulonglong, wintypes.ULONG,
    POINTER(ENABLE_TRACE_PARAMETERS),
]
advapi32.EnableTraceEx2.restype = wintypes.ULONG

_NAME_CHARS = 1024


def _properties(session: str, etl_path: str, buffer_kb: int, min_buffers: int,
                max_buffers: int):
    """Allocate EVENT_TRACE_PROPERTIES with both name buffers appended."""
    head = sizeof(EVENT_TRACE_PROPERTIES)
    logfile_off = head
    logger_off = head + _NAME_CHARS * 2
    total = logger_off + _NAME_CHARS * 2
    raw = (c_char * total)()
    props = ctypes.cast(raw, POINTER(EVENT_TRACE_PROPERTIES)).contents
    props.Wnode.BufferSize = total
    props.Wnode.Flags = WNODE_FLAG_TRACED_GUID
    props.Wnode.ClientContext = 1  # QueryPerformanceCounter timestamps
    props.BufferSize = buffer_kb
    props.MinimumBuffers = min_buffers
    props.MaximumBuffers = max_buffers
    props.LogFileMode = EVENT_TRACE_FILE_MODE_SEQUENTIAL
    props.FlushTimer = 1
    props.LogFileNameOffset = logfile_off
    props.LoggerNameOffset = logger_off
    ctypes.memmove(
        ctypes.addressof(raw) + logfile_off,
        ctypes.create_unicode_buffer(etl_path, _NAME_CHARS),
        _NAME_CHARS * 2,
    )
    return raw, props


class TraceSession:
    """Start a file-backed ETW session, enable providers, stop it.

    Requires administrator rights, which is an ETW requirement and not
    something this wrapper can work around.
    """

    def __init__(self, name: str, etl_path: str, buffer_kb: int = 64,
                 min_buffers: int = 16, max_buffers: int = 256):
        self.name = name
        self.etl_path = os.path.abspath(etl_path)
        self.buffer_kb = buffer_kb
        self.min_buffers = min_buffers
        self.max_buffers = max_buffers
        self.handle = ctypes.c_ulonglong(0)
        self._raw = None

    def __enter__(self) -> "TraceSession":
        self.start()
        return self

    def __exit__(self, *exc) -> None:
        self.stop()

    def start(self) -> None:
        stop_stale(self.name)
        os.makedirs(os.path.dirname(self.etl_path), exist_ok=True)
        if os.path.exists(self.etl_path):
            os.remove(self.etl_path)
        self._raw, props = _properties(
            self.name, self.etl_path, self.buffer_kb, self.min_buffers,
            self.max_buffers,
        )
        rc = advapi32.StartTraceW(byref(self.handle), self.name, byref(props))
        if rc != 0:
            raise OSError(rc, "StartTraceW failed for %r: %s"
                          % (self.name, ctypes.FormatError(rc).strip()))

    def enable(self, provider_guid: str, filt: Filter) -> None:
        params = ENABLE_TRACE_PARAMETERS()
        params.Version = ENABLE_TRACE_PARAMETERS_VERSION_2
        guid = GUID.from_string(provider_guid)
        rc = advapi32.EnableTraceEx2(
            self.handle, byref(guid), EVENT_CONTROL_CODE_ENABLE_PROVIDER,
            filt.level, filt.match_any, filt.match_all, 0, byref(params),
        )
        if rc != 0:
            raise OSError(rc, "EnableTraceEx2 failed for %s: %s"
                          % (provider_guid, ctypes.FormatError(rc).strip()))

    def stats(self) -> dict:
        raw, props = _properties(self.name, self.etl_path, self.buffer_kb,
                                 self.min_buffers, self.max_buffers)
        rc = advapi32.ControlTraceW(self.handle, None, byref(props),
                                    EVENT_TRACE_CONTROL_QUERY)
        if rc != 0:
            return {}
        return {
            "buffers_written": props.BuffersWritten,
            "events_lost": props.EventsLost,
            "log_buffers_lost": props.LogBuffersLost,
        }

    def stop(self) -> dict:
        if not self.handle.value:
            return {}
        raw, props = _properties(self.name, self.etl_path, self.buffer_kb,
                                 self.min_buffers, self.max_buffers)
        rc = advapi32.ControlTraceW(self.handle, None, byref(props),
                                    EVENT_TRACE_CONTROL_STOP)
        self.handle = ctypes.c_ulonglong(0)
        if rc not in (0, ERROR_WMI_INSTANCE_NOT_FOUND):
            raise OSError(rc, "ControlTraceW(STOP) failed: %s"
                          % ctypes.FormatError(rc).strip())
        return {
            "buffers_written": props.BuffersWritten,
            "events_lost": props.EventsLost,
            "etl_bytes": os.path.getsize(self.etl_path)
            if os.path.exists(self.etl_path) else 0,
        }


def stop_stale(name: str) -> None:
    """Tear down a leftover session with this name, if any."""
    raw, props = _properties(name, os.path.join(os.environ.get("TEMP", "."),
                                                "etwcarve-stale.etl"), 64, 8, 64)
    advapi32.ControlTraceW(0, name, byref(props), EVENT_TRACE_CONTROL_STOP)
