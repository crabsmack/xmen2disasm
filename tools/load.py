"""How busy the machine was during a timed stage, apart from the stage's own runners.

The same meter the other suites on this machine use, with this repo's tools/slots.py.

Why (2026-12-01): a timing check failed while another project's jobs used the machine, and passed
rerun alone. The user: "when there's contention with other work, don't let timings block". A
timing is recorded with the load it was measured under, and a slow time measured under load is
reported, not failed (`under_load`).

The meter samples once a second: busy logical CPUs from the system's idle/kernel/user times
(GetSystemTimes; /proc/stat elsewhere), less the runners this process holds machine slots for
(slots.held_here(), one CPU each). Its result: {"busy": mean busy CPUs, "others": mean CPUs busy
with other work, "cpus": logical CPUs, "samples": n, "seconds": metered seconds}. When the
stage's runners are in other processes (a tool that starts the game), less_own() takes their
measured CPU time (process_cpu_seconds) off instead.
"""
from __future__ import annotations

import os
import sys
import threading
import time

import slots   # tools/slots.py (tools/ is on sys.path when run as a tool)

# a timing counts as measured under load when other work used at least this many logical CPUs
# on average: an eighth of the machine, at least 2 (DKIT_LOAD_CPUS overrides)
def threshold(cpus: int | None = None) -> float:
    env = os.environ.get("DKIT_LOAD_CPUS")
    if env:
        return float(env)
    return max(2.0, (cpus or os.cpu_count() or 8) / 8)


def _times() -> tuple[int, int] | None:
    """(idle, total) CPU time since boot, in the system's units, or None."""
    try:
        if sys.platform == "win32":
            import ctypes
            from ctypes import wintypes
            idle, kern, user = wintypes.FILETIME(), wintypes.FILETIME(), wintypes.FILETIME()
            if not ctypes.windll.kernel32.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kern), ctypes.byref(user)):
                return None
            v = lambda ft: (ft.dwHighDateTime << 32) | ft.dwLowDateTime
            return v(idle), v(kern) + v(user)   # kernel time includes idle time
        with open("/proc/stat") as f:
            vals = [int(x) for x in f.readline().split()[1:]]
        return vals[3] + (vals[4] if len(vals) > 4 else 0), sum(vals)
    except (OSError, AttributeError, ValueError):
        return None


class Meter:
    def __init__(self, interval_s: float = 1.0, per_slot: float = 1.0):
        """per_slot: CPUs each slot this process holds stands for (1: a runner each; phase 7's
        sessions hold one slot per seat, as a group, since slot groups)."""
        self.per_slot = per_slot
        self.interval_s = interval_s
        self.cpus = os.cpu_count() or 1
        self._busy: list[float] = []
        self._others: list[float] = []
        self._stop = threading.Event()
        self._t: threading.Thread | None = None
        self.result: dict = {}

    def _run(self) -> None:
        prev = _times()
        while not self._stop.wait(self.interval_s):
            cur = _times()
            if prev is None or cur is None:
                prev = cur
                continue
            di, dt = cur[0] - prev[0], cur[1] - prev[1]
            prev = cur
            if dt <= 0:
                continue
            busy = self.cpus * (1 - di / dt)
            self._busy.append(busy)
            self._others.append(max(0.0, busy - self.per_slot * slots.held_here()))

    def __enter__(self) -> "Meter":
        self._t0 = time.monotonic()
        self._t = threading.Thread(target=self._run, daemon=True)
        self._t.start()
        return self

    def __exit__(self, *exc) -> None:
        self._stop.set()
        if self._t:
            self._t.join(timeout=5)
        n = len(self._busy)
        self.result = {"busy": round(sum(self._busy) / n, 1) if n else None,
                       "others": round(sum(self._others) / n, 1) if n else None,
                       "cpus": self.cpus, "samples": n, "seconds": round(time.monotonic() - self._t0, 1)}


def less_own(result: dict, own_cpu_seconds: float | None) -> dict:
    """A Meter result whose own runners ran in other processes, not under slots this process holds
    (a checker that starts a tool that starts the game): `others` = busy less the runners' measured
    CPU time over the metered seconds (process_cpu_seconds). Unknown own time: unchanged."""
    out = dict(result)
    if own_cpu_seconds is None or result.get("busy") is None or not result.get("seconds"):
        return out
    out["own"] = round(own_cpu_seconds / result["seconds"], 1)
    out["others"] = round(max(0.0, result["busy"] - out["own"]), 1)
    return out


def process_cpu_seconds(proc) -> float | None:
    """User + kernel CPU seconds of a finished subprocess.Popen (Windows: GetProcessTimes on its
    handle, valid until the Popen is collected), else None."""
    if sys.platform != "win32":
        return None
    try:
        import ctypes
        from ctypes import wintypes
        c, e, k, u = (wintypes.FILETIME() for _ in range(4))
        h = wintypes.HANDLE(int(proc._handle))
        if not ctypes.windll.kernel32.GetProcessTimes(h, ctypes.byref(c), ctypes.byref(e), ctypes.byref(k),
                                                      ctypes.byref(u)):
            return None
        v = lambda ft: (ft.dwHighDateTime << 32) | ft.dwLowDateTime
        return (v(k) + v(u)) / 1e7
    except (OSError, AttributeError, TypeError, ValueError):
        return None


def under_load(measured: dict | None) -> float | None:
    """Other work's mean CPUs during a measurement when that reached the threshold, else None."""
    load = (measured or {}).get("load") or {}
    others = load.get("others")
    if others is None:
        return None
    return others if others >= threshold(load.get("cpus")) else None


def note(measured: dict | None) -> str:
    """' (measured under load: other work ~N CPUs)' or ''."""
    o = under_load(measured)
    return f" (measured under load: other work ~{o:.0f} of {(measured or {}).get('load', {}).get('cpus')} CPUs)" if o else ""
