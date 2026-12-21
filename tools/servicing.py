"""Windows servicing the machine during a timed run: the load tools/load.py's CPU meter can't see.

    import servicing
    events = servicing.during(t0, t1)       # time.time() values -> ['06:50:30Z WindowsUpdateClient 19', ...]
    uv run tools/servicing.py [--hours 24]  # self-check: canned events, then what the logs hold for the last N hours

Why (the rule, 2026-12-21, from another project's overnight timing runs): Windows services a machine it
finds idle. Within minutes of an away window starting, an idle machine had Windows Update downloading,
Store apps installing with their shadow copies, Defender's scheduled scan and a registry hive
reorganized; timings failed on single long frames while the averaged CPU meter read a few busy CPUs,
and passed rerun at midday. Short, disk-bound work disappears in an average. So a timed stage
reads the event logs for its own window, and a time over its bound with servicing beside it is
reported "not counted" (rerun alone), like one measured under other work's load; under its bound it
still passes.

Each kind is listed by what it logs when it works, not only when it fails: a shadow copy that succeeds
logs no Volsnap event, only VSS 8231 ("creation initiated") in the Application log (a scheduled
snapshot froze a run for 13 s and the detector, reading only Volsnap, missed it). A driver install
(UserPnp 20001/20003) is servicing too: one mid-run reset the GPU under a netplay session. Task
Scheduler's own tasks leave no event unless its operational log is on, so the list can't be complete:
an empty list is "nothing seen", not "nothing ran". Each query is `wevtutil qe` (~0.1 s), Windows only.
"""
from __future__ import annotations

import argparse
import re
import subprocess
import sys
import time

# log -> {provider: event ids, or None for any}
SERVICING: dict[str, dict[str, set[int] | None]] = {
    "System": {
        "Microsoft-Windows-WindowsUpdateClient": {19, 20, 43, 44},   # an update (Store apps too) installed / failed / started / downloading
        "Volsnap": None,                                              # shadow copies (any event)
        "Microsoft-Windows-Kernel-General": {15},                     # a registry hive reorganized
        "Microsoft-Windows-UserPnp": {20001, 20003},                  # a driver installed / its service added
    },
    "Microsoft-Windows-Windows Defender/Operational": {
        "Microsoft-Windows-Windows Defender": {1000, 1001, 1002},     # a scan started / finished / stopped
    },
    # a shadow copy that succeeds: VSS 8231 is its only trace (8224, VSS's idle shutdown, is not servicing)
    "Application": {"VSS": {8231}},
}


def _events(xml: str, wanted: dict[str, set[int] | None]) -> list[tuple[str, str]]:
    """(full SystemTime, 'HH:MM:SSZ provider id') of the events of `wanted` in wevtutil's XML."""
    out = []
    for ev in re.findall(r"<Event[ >].*?</Event>", xml, re.S):
        p = re.search(r"<Provider Name='([^']+)'", ev)
        i = re.search(r"<EventID[^>]*>(\d+)</EventID>", ev)
        t = re.search(r"SystemTime='([0-9-]+T([0-9:]{8})[^']*)'", ev)
        if not p or not i or p.group(1) not in wanted:
            continue
        ids = wanted[p.group(1)]
        if ids is None or int(i.group(1)) in ids:
            out.append((t.group(1) if t else "",
                        f"{t.group(2) if t else '?'}Z {p.group(1).replace('Microsoft-Windows-', '')} {i.group(1)}"))
    return out


def events_in(xml: str, wanted: dict[str, set[int] | None]) -> list[str]:
    """The events of `wanted` in wevtutil's XML: ['HH:MM:SSZ provider id', ...] in the XML's order."""
    return [label for _t, label in _events(xml, wanted)]


def during(t0: float, t1: float) -> list[str]:
    """Windows' servicing events between two time.time() values, oldest first; [] off Windows, for an
    empty window, or when a log can't be read (a note, never a reason to fail)."""
    if sys.platform != "win32" or t1 <= t0:
        return []
    a = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(t0))
    b = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(t1 + 1))
    q = f"*[System[TimeCreated[@SystemTime>='{a}.000Z' and @SystemTime<='{b}.000Z']]]"
    out: list[tuple[str, str]] = []
    for log, wanted in SERVICING.items():
        try:   # the timeout guards a hung query; it is not a bound on anything measured
            r = subprocess.run(["wevtutil", "qe", log, f"/q:{q}", "/f:xml"], capture_output=True, text=True,
                               timeout=60, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except (OSError, subprocess.SubprocessError):
            continue
        out += _events(r.stdout or "", wanted)
    return [label for _t, label in sorted(out)]


def note(events: list[str]) -> str:
    """' (Windows servicing the machine meanwhile: ...)' or ''."""
    if not events:
        return ""
    return f" (Windows servicing the machine meanwhile: {'; '.join(events[:4])}{'; ...' if len(events) > 4 else ''})"


class Window:
    """`with servicing.Window() as w:` around a timed stage; then w.events() reads the logs for its
    wall-clock window (only asked when a time is over its bound: an event read costs ~0.5 s)."""

    def __enter__(self) -> "Window":
        self.t0, self.t1 = time.time(), None
        return self

    def __exit__(self, *exc) -> None:
        self.t1 = time.time()

    def events(self) -> list[str]:
        return during(self.t0, self.t1 or time.time())


def selfcheck(hours: float) -> int:
    """Canned wevtutil XML of every kind (and kinds that are not servicing) must read as expected; then
    the real logs over the last `hours` are read and printed. Exit 1 only when a canned case fails."""
    def ev(p: str, i: int, t: str, q: str = "") -> str:
        return (f"<Event xmlns='x'><System><Provider Name='{p}' Guid='{{0}}'/><EventID{q}>{i}</EventID>"
                f"<TimeCreated SystemTime='2026-12-15T{t}.1Z'/></System></Event>")
    system = "".join((ev("Microsoft-Windows-WindowsUpdateClient", 19, "06:50:30"),
                      ev("Volsnap", 25, "06:50:31", " Qualifiers='49158'"),
                      ev("Microsoft-Windows-WindowsUpdateClient", 31, "06:50:32"),       # not servicing
                      ev("Service Control Manager", 7040, "06:50:33"),                   # not servicing
                      ev("Microsoft-Windows-Kernel-General", 15, "06:50:34"),
                      ev("Microsoft-Windows-Kernel-General", 16, "06:50:35"),            # not servicing
                      ev("Microsoft-Windows-UserPnp", 20003, "06:50:36")))
    app = ev("VSS", 8231, "08:41:50", " Qualifiers='0'") + ev("VSS", 8224, "08:41:51", " Qualifiers='0'")
    defender = ev("Microsoft-Windows-Windows Defender", 1000, "09:00:00") + ev("Microsoft-Windows-Windows Defender", 2010, "09:00:01")
    cases = {
        "system": events_in(system, SERVICING["System"]) == [
            "06:50:30Z WindowsUpdateClient 19", "06:50:31Z Volsnap 25", "06:50:34Z Kernel-General 15", "06:50:36Z UserPnp 20003"],
        "vss_success": events_in(app, SERVICING["Application"]) == ["08:41:50Z VSS 8231"],
        "defender_scan": events_in(defender, SERVICING["Microsoft-Windows-Windows Defender/Operational"])
        == ["09:00:00Z Windows Defender 1000"],
        "note": note(["a"]).startswith(" (Windows servicing") and note([]) == "",
        "empty_window": during(10.0, 5.0) == [],
    }
    for k, v in cases.items():
        print(f"{'ok  ' if v else 'FAIL'} {k}")
    t1 = time.time()
    t0 = t1 - hours * 3600
    t = time.time()
    got = during(t0, t1)
    kinds: dict[str, int] = {}
    for e in got:
        k = e.split(" ", 1)[1]
        kinds[k] = kinds.get(k, 0) + 1
    print(f"the last {hours:g} h ({time.strftime('%Y-%m-%d %H:%M', time.gmtime(t0))} to "
          f"{time.strftime('%H:%M', time.gmtime(t1))} UTC, read in {time.time() - t:.1f} s): {len(got)} servicing events"
          + (f"; by kind: {', '.join(f'{k} x{n}' for k, n in sorted(kinds.items()))}" if kinds else "")
          + (f"; first {got[0]}, last {got[-1]}" if got else ("" if sys.platform == "win32" else " (not Windows)")))
    return 0 if all(cases.values()) else 1


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--hours", type=float, default=24.0, help="the real logs' window to read (default 24)")
    sys.exit(selfcheck(ap.parse_args().hours))
