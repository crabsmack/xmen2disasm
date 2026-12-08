"""Machine-wide slots for CPU-bound runners, shared by every project on the machine.

Kept identical in behaviour (directory, file names, locking) to the copy the other suites on
this machine use, so all of them share one pool.

Why (2026-12-01): several projects' check suites run on one machine at once, and each sized its
pool as if the machine were idle (cores less two). Two suites together slowed both and pushed a
timing check past its bound. One pool for the machine instead: a runner holds a slot for its
lifetime, and there are as many slots as the machine has physical cores less two, whoever asks.

A slot is a lock file under a per-user directory outside every repo (%LOCALAPPDATA%\\dkit\\slots,
else ~/.cache/dkit/slots), locked with the OS's byte-range lock (msvcrt / fcntl): it is released
when its holder exits, crashes or is killed, so no stale slot outlives a process. Waiting polls
every half second; the first wait of a stretch is logged.

    with slot(log=print):
        subprocess.run(runner)
    with slot(n=4, log=print):          # a group: four peers that must start together
        start_peers(env={**os.environ, HELD_ENV: "1"})   # each peer's own slot() is then a no-op
    held_here()        # slots this process holds now (the load meter subtracts them)

DKIT_SLOTS=N sets the count; DKIT_SLOTS=0 turns slots off (no waiting, no files). DKIT_SLOT_HELD=1
(HELD_ENV) in a runner's environment: the process that started it holds its slot (set it only on
the runner itself, never on a tool that starts pools of runners).
"""
from __future__ import annotations

import os
import sys
import threading
import time
from pathlib import Path

HELD_ENV = "DKIT_SLOT_HELD"
_lock = threading.Lock()
_here = {"held": 0, "waited_log": 0.0}
_count_cache: list[int] = []


def slots_dir() -> Path:
    base = os.environ.get("LOCALAPPDATA") if sys.platform == "win32" else None
    return Path(base) / "dkit" / "slots" if base else Path.home() / ".cache" / "dkit" / "slots"


def physical_cores() -> int:
    """Physical cores (processor group 0 on Windows), else the logical count."""
    if sys.platform == "win32":
        try:
            import ctypes
            from ctypes import wintypes
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            n = wintypes.DWORD(0)
            k32.GetLogicalProcessorInformationEx(0, None, ctypes.byref(n))
            buf = ctypes.create_string_buffer(n.value)
            if n.value and k32.GetLogicalProcessorInformationEx(0, buf, ctypes.byref(n)):
                raw, off, cores = buf.raw, 0, 0
                while off < n.value:
                    size = int.from_bytes(raw[off + 4:off + 8], "little")
                    if size <= 0:
                        break
                    cores += 1
                    off += size
                if cores:
                    return cores
        except (OSError, AttributeError):
            pass
    else:
        try:
            seen = set()
            cur = {}
            with open("/proc/cpuinfo") as f:
                for line in f:
                    if not line.strip():
                        if cur:
                            seen.add((cur.get("physical id"), cur.get("core id")))
                        cur = {}
                    elif ":" in line:
                        k, v = line.split(":", 1)
                        cur[k.strip()] = v.strip()
            if cur:
                seen.add((cur.get("physical id"), cur.get("core id")))
            if len(seen) > 1 or (seen and None not in next(iter(seen))):
                return len(seen)
        except OSError:
            pass
    return os.cpu_count() or 2


def count() -> int:
    """The machine's slots: DKIT_SLOTS, else physical cores less two (at least 1)."""
    env = os.environ.get("DKIT_SLOTS")
    if env is not None and env.strip() != "":
        return max(0, int(env))
    if not _count_cache:
        _count_cache.append(max(1, physical_cores() - 2))
    return _count_cache[0]


def _try_lock(f) -> bool:
    try:
        if sys.platform == "win32":
            import msvcrt
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False


def _unlock(f) -> None:
    try:
        if sys.platform == "win32":
            import msvcrt
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(f.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass


def held_here() -> int:
    """Slots this process holds now."""
    with _lock:
        return _here["held"]


def parent_holds() -> bool:
    """True when the process that started this one took this process's slot already (HELD_ENV)."""
    return os.environ.get(HELD_ENV, "") == "1"


def _take_one(d: Path, n: int):
    for i in range(n):
        f = open(d / f"slot-{i:02d}.lock", "a+b")
        if _try_lock(f):
            return f
        f.close()
    return None


class slot:
    """Hold `n` machine slots for the block (waits until they are free). No-op when slots are off,
    or when the parent holds this process's slot (HELD_ENV).

    n > 1 is a group: runners that must start together (a netplay session's peers, each waiting
    for the others; one started minutes late fails the session). A group takes the machine's group
    gate (another lock file) and then its slots one at a time, so two groups never each hold half of
    what they need; single slots never take the gate and finish on their own, so a group waits at
    most for them. A group larger than the machine takes every slot. Never ask for a group while
    holding a slot in the same thread of work: it may wait for itself."""

    def __init__(self, log=None, poll_s: float = 0.5, n: int = 1):
        self.log, self.poll_s, self.want = log, poll_s, max(1, n)
        self.files: list = []

    def _wait(self, t0: float, n: int, logged: bool, what: str) -> bool:
        if self.log and not logged:
            with _lock:
                quiet = time.monotonic() - _here["waited_log"] < 60
                _here["waited_log"] = time.monotonic()
            if not quiet:
                self.log(f"  (machine slots: {what}, by this or other projects; waiting)")
        time.sleep(self.poll_s)
        if time.monotonic() - t0 > 24 * 3600:
            self._release()
            raise TimeoutError("no machine slot freed in 24 h")
        return True

    def __enter__(self) -> "slot":
        n = count()
        if n <= 0 or parent_holds():
            return self
        d = slots_dir()
        d.mkdir(parents=True, exist_ok=True)
        want = min(self.want, n)
        t0 = time.monotonic()
        gate = None
        logged = False
        if want > 1:
            while gate is None:
                g = open(d / "group.lock", "a+b")
                if _try_lock(g):
                    gate = g
                else:
                    g.close()
                    logged = self._wait(t0, n, logged, "another group is gathering its slots")
        try:
            logged = False
            while len(self.files) < want:
                f = _take_one(d, n)
                if f is not None:
                    self.files.append(f)
                    with _lock:
                        _here["held"] += 1
                    continue
                logged = self._wait(t0, n, logged, f"all {n} held" if want == 1 else
                                    f"{len(self.files)} of the {want} this group needs")
        except BaseException:
            self._release()
            raise
        finally:
            if gate is not None:
                _unlock(gate)
                gate.close()
        return self

    def _release(self) -> None:
        for f in self.files:
            _unlock(f)
            f.close()
            with _lock:
                _here["held"] -= 1
        self.files = []

    def __exit__(self, *exc) -> None:
        self._release()


def held_anywhere() -> int:
    """Slots held now by any process (this one's included): a probe for reports, not for decisions."""
    n, busy = count(), 0
    d = slots_dir()
    for i in range(n):
        p = d / f"slot-{i:02d}.lock"
        if not p.exists():
            continue
        with open(p, "a+b") as f:
            if _try_lock(f):
                _unlock(f)
            else:
                busy += 1
    return busy
