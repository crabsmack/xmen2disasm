"""Background priority for every tool here, and everything it starts.

    import priority; priority.lower_priority()   # tools/build.py does it on import, so every tool that imports it is covered

This process goes to CPU priority below normal, I/O and memory priority low. Windows gives a
below-normal process's children its class, so phase.py's runners and sessions, cc.py's compilers
under the emulator, the corpus's emulator runs and MSBuild all yield to the user's own work and
still take every idle core. The game repo's tools/common.py does the same for its tools.

Why (the user, 2026-12-21): the machine's desktop slowed to a crawl at 100% CPU while the tools ran
at normal priority. XMEN2_PRIORITY=normal turns it off, for a timing that must not be preempted by
the user's own work (phase.py's timings are reported "not counted" under other work's load instead:
tools/load.py, tools/servicing.py). Elsewhere than Windows it does nothing.
"""
from __future__ import annotations

import os
import sys

BELOW_NORMAL_PRIORITY_CLASS = 0x00004000
_done = [False]


def lower_priority() -> bool:
    """Lower this process (once; later calls do nothing). True when it was lowered."""
    if _done[0]:
        return True
    if sys.platform != "win32" or os.environ.get("XMEN2_PRIORITY", "").lower() == "normal":
        return False
    # MSBuild's reused worker nodes keep the class of the build that started them (a normal one ran a
    # later build's compilers at normal priority): fresh nodes, gone after the build
    os.environ["MSBUILDDISABLENODEREUSE"] = "1"
    import ctypes
    from ctypes import wintypes
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.GetCurrentProcess.restype = wintypes.HANDLE
    h = wintypes.HANDLE(k32.GetCurrentProcess())
    k32.SetPriorityClass(h, BELOW_NORMAL_PRIORITY_CLASS)
    io = ctypes.c_ulong(1)                      # IoPriorityLow
    ctypes.WinDLL("ntdll").NtSetInformationProcess(h, 33, ctypes.byref(io), 4)   # ProcessIoPriority

    class _MemPrio(ctypes.Structure):
        _fields_ = [("MemoryPriority", wintypes.ULONG)]
    mp = _MemPrio(2)                            # MEMORY_PRIORITY_LOW
    k32.SetProcessInformation(h, 0, ctypes.byref(mp), ctypes.sizeof(mp))   # ProcessMemoryPriority
    _done[0] = True
    return True


def priority_class(pid: int | None = None) -> int | None:
    """The Windows priority class of a process (this one by default), or None."""
    if sys.platform != "win32":
        return None
    import ctypes
    from ctypes import wintypes
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenProcess.restype = wintypes.HANDLE
    if pid is None:
        k32.GetCurrentProcess.restype = wintypes.HANDLE
        return k32.GetPriorityClass(wintypes.HANDLE(k32.GetCurrentProcess())) or None
    h = k32.OpenProcess(0x1000, False, pid)     # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return None
    try:
        return k32.GetPriorityClass(wintypes.HANDLE(h)) or None
    finally:
        k32.CloseHandle(wintypes.HANDLE(h))


# a process that imports what phase.py imports (tools/build.py lowers on import), then reports its own
# class and that of a child it starts
_PROBE = ("import subprocess, sys; sys.path.insert(0, sys.argv[1]); import phase, priority; "
          "c = subprocess.run([sys.executable, '-c', 'import sys; sys.path.insert(0, sys.argv[1]); import priority; "
          "print(priority.priority_class())', sys.argv[1]], capture_output=True, text=True).stdout.strip(); "
          "print(priority.priority_class(), c)")


def selfcheck() -> int:
    """From this process (not lowered: running priority.py itself doesn't lower), start a process on
    phase.py's import path and check it and its child came up below normal; with XMEN2_PRIORITY=normal,
    that both kept this process's class. Exit code 0 when both hold."""
    import subprocess
    if sys.platform != "win32":
        print("priority: not Windows, nothing to check")
        return 0
    here = os.path.dirname(os.path.abspath(__file__))
    mine = priority_class()
    out = {}
    for name, env in (("default", {k: v for k, v in os.environ.items() if k != "XMEN2_PRIORITY"}),
                      ("XMEN2_PRIORITY=normal", {**os.environ, "XMEN2_PRIORITY": "normal"})):
        r = subprocess.run([sys.executable, "-c", _PROBE, here], capture_output=True, text=True, env=env)
        vals = r.stdout.split()
        out[name] = tuple(int(v) for v in vals) if r.returncode == 0 and len(vals) == 2 else None
        if out[name] is None:
            print(f"priority: the {name} probe failed: {r.stderr.strip()[-400:]}")
    b = BELOW_NORMAL_PRIORITY_CLASS
    ok = out["default"] == (b, b) and out["XMEN2_PRIORITY=normal"] == (mine, mine) and mine != b
    fmt = lambda t: "failed" if t is None else f"process 0x{t[0]:X}, its child 0x{t[1]:X}"
    print(f"priority: this process 0x{mine or 0:X}; phase.py's import path: {fmt(out['default'])}; "
          f"with XMEN2_PRIORITY=normal: {fmt(out['XMEN2_PRIORITY=normal'])} (below normal = 0x{b:X})"
          + ("" if mine != b else "; this process already runs below normal: start the check from a normal one")
          + f" -> {'ok' if ok else 'FAIL'}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(selfcheck())


