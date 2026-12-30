"""Pace managed Windows App Server launches while the RPC reader stays live."""

import ctypes as ct
import os
from pathlib import Path
import stat
import time


_MIB = 1 << 20
_MIN_SIZE = 64 * _MIB


def _catalog_size(home):
    if home is None:
        home = os.environ.get("CODEX_HOME") or Path.home() / ".codex"
    folder = Path(home).expanduser().absolute() / "cache" / "remote_plugin_catalog"
    for path in (*reversed(folder.parents), folder):
        info = path.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            return 0
    largest = 0
    with os.scandir(folder) as entries:
        for entry in entries:
            if not entry.name.lower().endswith(".json"):
                continue
            try:
                info = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            if stat.S_ISREG(info.st_mode) and not info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                largest = max(largest, info.st_size)
    return largest


class _Counters(ct.Structure):
    # PROCESS_MEMORY_COUNTERS_EX
    _fields_ = [("cb", ct.c_uint32), ("faults", ct.c_uint32),
                ("working_set_and_pool_and_pagefile", ct.c_size_t * 8),
                ("private", ct.c_size_t)]


class _Performance(ct.Structure):
    # PERFORMANCE_INFORMATION
    _fields_ = [("cb", ct.c_uint32), ("total", ct.c_size_t), ("limit", ct.c_size_t),
                ("peak", ct.c_size_t), ("physical", ct.c_size_t), ("available", ct.c_size_t),
                ("cache_and_kernel", ct.c_size_t * 4), ("page", ct.c_size_t),
                ("counts", ct.c_uint32 * 3)]


def _sampler(process):
    psapi = ct.WinDLL("psapi.dll")
    memory = psapi.GetProcessMemoryInfo
    memory.argtypes = (ct.c_void_p, ct.POINTER(_Counters), ct.c_uint32)
    memory.restype = ct.c_int
    performance = psapi.GetPerformanceInfo
    performance.argtypes = (ct.POINTER(_Performance), ct.c_uint32)
    performance.restype = ct.c_int

    def sample():
        counters = _Counters(cb=ct.sizeof(_Counters))
        system = _Performance(cb=ct.sizeof(_Performance))
        # Borrow Popen's handle. Never reopen by PID or close the owner's handle.
        if not memory(process._handle, ct.byref(counters), counters.cb):
            return None
        if not performance(ct.byref(system), system.cb) or not system.page or not system.limit:
            return None
        return (counters.private, system.available * system.page,
                max(0, system.limit - system.total) * system.page)

    return sample


def gate_for_process(process, home=None):
    if os.name != "nt" or not getattr(process, "_handle", None):
        return None
    try:
        size = _catalog_size(home)
        if size >= _MIN_SIZE:
            sample = _sampler(process)
            if sample() is not None:
                return PressureGate(size, sample)
    except (OSError, AttributeError, ValueError, RuntimeError, ct.ArgumentError):
        pass
    return None


class PressureGate:
    def __init__(self, size_bytes, sample, now=time.monotonic):
        self.size = size_bytes
        self.sample = sample
        self.now = now
        self.last = None
        self.turn_floor = None
        self.last_reply = None
        self.shortage = False

    def registered(self):
        # Setup work can start after the host returns a slow registration.
        self.last = self.now()

    def reply_delay(self, key, queued):
        """Pace distinct model continuations, never the individual reads of one tool group."""
        now = self.now()
        if self.last_reply and self.last_reply[0] == key and now - self.last_reply[1] < 0.4:
            return 0
        spacing = min(2.25, self.size / (180 * _MIB))
        ready = self.last_reply[1] + spacing if self.last_reply else now
        if self.last is not None:
            ready = max(ready, self.last + min(1.55, spacing * 0.8))
        if ready > now:
            return min(0.15, ready - now)
        # A worker that receives its files may immediately trigger another
        # catalog read. Defer briefly during a burst, even with ample free RAM.
        if self.turn_floor is not None and now < queued + 3:
            reading = self.sample()
            if reading and reading[0] - self.turn_floor >= self.size:
                return 0.15
        self.last_reply = (key, now)
        return 0

    def wait(self, method, deadline, pump):
        if self.size < _MIN_SIZE or method not in ("thread/start", "thread/resume", "turn/start"):
            return
        # A 357 MiB catalog produced about 800 MiB of temporary private commit.
        burst = self.size * 9 // 4
        # Leave headroom for a second transient in an already running turn
        # and for unrelated Desktop work. Never count future pagefile growth.
        required = burst + max(512 * _MIB, burst)
        scale = min(2.0, self.size / (357 * _MIB))
        interval = scale * (2.5 if method == "turn/start" else 1.7)
        start = self.now()
        ready = start if self.last is None else self.last + interval
        cutoff = min(deadline, start + 30)
        settle = start
        while self.now() < cutoff:
            reading = self.sample()
            now = self.now()
            if now >= cutoff:
                break
            # A failed read cannot clear a known shortage. A stable large
            # resident set alone may delay a launch but must not block it.
            busy = False
            if reading is not None:
                private, physical, commit = reading
                self.shortage = commit < required
                busy = private >= 2 * burst and physical < 2 * burst
                if method != "turn/start" and self.last is not None:
                    # Under paging the previous root may not yet have read its
                    # catalog, so its private counter alone can be misleading.
                    busy = busy or physical < burst
                if method == "turn/start":
                    # A sibling can load another catalog while the machine
                    # still has free RAM. Wait for a short quiet interval, but
                    # never require a turn to finish or a heap to shrink.
                    if self.turn_floor is None or private < self.turn_floor:
                        self.turn_floor = private
                    if private - self.turn_floor >= self.size:
                        settle = min(start + 3.9, now + 0.4)
            if method == "turn/start" and self.last_reply:
                # A file response can arrive during pump(). Give its consumer
                # space before the next launch without waiting for completion.
                ready = max(ready, min(start + 3.9, self.last_reply[1] + 1.45 * scale))
            target = max(ready, start + 6 if busy else settle)
            if not self.shortage and now >= target:
                if method == "turn/start" and reading is not None and now >= start + 3.9:
                    # A new, higher steady state must not stall every later turn.
                    self.turn_floor = private
                self.last = now
                return
            wake = min(cutoff, now + 0.25)
            pump(min(wake, target) if now < target else wake)
        raise TimeoutError(f"Memory admission timed out for {method}")
