"""Machine-wide slots for CPU-bound runners, shared by every check suite on the machine.

Kept identical in behaviour (directory, file names, locking, the quiet lease) to the copy the other
suites on this machine use, so all of them share one pool.

Why (2026-12-01): several projects' check suites run on one machine at once, and each sized its
pool as if the machine were idle (cores less two). Two suites together slowed both and pushed a
timing check past its bound. One pool for the machine instead: a runner holds a slot for its
lifetime, and there are as many slots as the machine has physical cores less two, whoever asks.

A slot is a lock file under a per-user directory outside every repo (%LOCALAPPDATA%\\dkit\\slots,
else ~/.cache/dkit/slots; DKIT_SLOTS_DIR overrides, for tests), locked with the OS's byte-range lock
(msvcrt / fcntl): it is released when its holder exits, crashes or is killed, so no stale slot
outlives a process. Waiting polls every half second; the first wait of a stretch is logged.

    with slot(log=print):
        subprocess.run(runner)
    with slot(n=4, log=print):          # a group: four peers that must start together
        start_peers(env={**os.environ, HELD_ENV: "1"})   # each peer's own slot() is then a no-op
    with quiet("timing", log=print):    # a timing run holds the machine (below)
        measure()
    held_here()        # slots this process holds now (load.py subtracts them)

DKIT_SLOTS=N sets the count; DKIT_SLOTS=0 turns slots off (no waiting, no files). DKIT_SLOT_HELD=1
(HELD_ENV) in a runner's environment: the process that started it holds its slot (set it only on
the runner itself, never on a tool that starts pools of runners).

Before a slot is taken the machine must have room for the run: tools/room.py, on by default (DKIT_ROOM=0 turns it
off). DKIT_SLOT_ADMIT, when set, is a further condition, asked first.

Hooks set by "module:attribute" (each unset by default; a hook that fails to
import or raises admits, logged: never a new failure mode):
- DKIT_SLOT_ADMIT: admit(n, footprint_gb) -> (ok, why), asked before any slot is taken; while it
  says no the slot waits (polled every DKIT_SLOT_ADMIT_POLL_S, 5 s; one log line per reason, not per
  changing number). A runner already holding its slot is never touched.
- DKIT_SLOT_SIZER: size(kind, n, guess_gb) -> (gb, why[, ...]), the footprint of n runners of a
  kind (`slot(kind=...)`) from measured peaks. Without it, or without a kind: `slot(gb=...)`, else
  DKIT_SLOT_GB per slot (1.5 GB), said to be a guess in the waiting line.
- DKIT_SLOT_WAITMARK: a class Mark(what) with begin()/end(), opened while a slot or the quiet lease
  waits, so a bound above this process can leave the wait out of its own time.

The quiet lease: a run that measures time on a quiet machine takes `quiet(label)`, an exclusive
lease in this directory (quiet.lock, an OS lock: gone with its holder; quiet.json names it). While
it is held no new slot is granted to any runner of any project (a group gathering its slots lets
them go and waits whole), except to the holder's own tree (its token, DKIT_QUIET_TOKEN, inherited
by what it starts); runners already holding a slot finish on their own. The holder then waits for
the other slots to drain (each held slot names its holder in slot-NN.owner), bounded by
DKIT_QUIET_DRAIN_S (3,600 s; past it the run measures anyway, logged, and the load meter reports
what still ran), and measures. Two quiet runs take turns. By hand:
    python tools/slots.py status                                   the slots held, the lease
    python tools/slots.py quiet --hold [--for 12h] [--label why]   a background holder; prints its token
    python tools/slots.py quiet --release                          releases a hand-held lease
    python tools/slots.py --selftest                               a planted lease a second runner must wait behind
"""
from __future__ import annotations

import json
import os
import random
import re
import sys
import threading
import time
from pathlib import Path

HELD_ENV = "DKIT_SLOT_HELD"
ADMIT_ENV = "DKIT_SLOT_ADMIT"
SIZER_ENV = "DKIT_SLOT_SIZER"
WAITMARK_ENV = "DKIT_SLOT_WAITMARK"
GB_ENV = "DKIT_SLOT_GB"
QUIET_ENV = "DKIT_QUIET_TOKEN"
DRAIN_ENV = "DKIT_QUIET_DRAIN_S"
DIR_ENV = "DKIT_SLOTS_DIR"
QUIET_LOOKS = 5
_lock = threading.Lock()
_here = {"held": 0, "waited_log": 0.0}
_tls = threading.local()
_count_cache: list[int] = []


def slots_dir() -> Path:
    if os.environ.get(DIR_ENV):
        return Path(os.environ[DIR_ENV])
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


def held_by_thread() -> bool:
    """True when this thread is inside a slot (room.hold: its work was admitted with it)."""
    return getattr(_tls, "n", 0) > 0


def parent_holds() -> bool:
    """True when the process that started this one took this process's slot already (HELD_ENV)."""
    return os.environ.get(HELD_ENV, "") == "1"


def _hook(env: str):
    """The attribute a "module:attribute" spec in `env` names, None when unset; raises when it can't be loaded."""
    spec = os.environ.get(env, "")
    if not spec:
        return None
    import importlib
    mod, _, attr = spec.partition(":")
    return getattr(importlib.import_module(mod), attr)


def _room():
    """room.py beside this file (the package's, or a copy's), or None when it is missing or turned off."""
    try:
        if __package__:
            from . import room
        else:
            import room
        return room if room.on() else None
    except ImportError:
        return None


def _mark(what: str):
    """A Mark(what) from DKIT_SLOT_WAITMARK (begin()/end()), or None (unset or unloadable)."""
    try:
        cls = _hook(WAITMARK_ENV)
        return cls(what) if cls is not None else None
    except Exception:   # noqa: BLE001 (a missing mark: the wait is simply unmarked, as before)
        return None


def _take_one(d: Path, n: int):
    for i in range(n):
        f = open(d / f"slot-{i:02d}.lock", "a+b")
        if _try_lock(f):
            try:   # who holds it: the quiet lease's drain counts the slots not of its own tree
                Path(f.name).with_suffix(".owner").write_text(
                    json.dumps({"pid": os.getpid(), "token": os.environ.get(QUIET_ENV, "")}), encoding="utf-8")
            except OSError:
                pass
            return f
        f.close()
    return None


# --- the quiet lease ---------------------------------------------------------------------------
def _locked_by_other(p: Path) -> bool:
    if not p.exists():
        return False
    with open(p, "a+b") as f:
        if _try_lock(f):
            _unlock(f)
            return False
        return True


def quiet_holder() -> dict | None:
    """The quiet lease's holder ({"pid", "label", "token", "since", "by_hand"}) while one holds it, else None."""
    d = slots_dir()
    # A look takes the lock for an instant, so two looks at once each see "held": a lease nobody has (30 waiting
    # threads saw 35 in 8 minutes, 2026-12-17). So no lock is touched unless a holder's quiet.json is there (it is
    # written right after the lock; a slot granted in between is one the drain waits for), and one left by a
    # killed holder is a lease only if the lock is held at every look again.
    if not (d / "quiet.json").exists():
        return None
    for k in range(QUIET_LOOKS):
        if not _locked_by_other(d / "quiet.lock"):
            return None
        if k + 1 < QUIET_LOOKS:
            time.sleep(random.uniform(0.005, 0.02))
    try:
        info = json.loads((d / "quiet.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        info = {}
    return info if isinstance(info, dict) and info else {"label": "(starting)", "token": "", "pid": None}


def quiet_blocks() -> dict | None:
    """The holder when a quiet lease held by another tree blocks this process's new slots, else None."""
    h = quiet_holder()
    if h is None:
        return None
    tok = os.environ.get(QUIET_ENV, "")
    return None if tok and tok == h.get("token") else h


def describe(h: dict) -> str:
    age = time.time() - float(h.get("since") or time.time())
    return f"{h.get('label', '?')}, pid {h.get('pid')}, {age / 60:.0f} min" + (", by hand" if h.get("by_hand") else "")


def others_held(token: str = "") -> int:
    """Slots held now by processes outside the tree of `token` (and not by this process)."""
    d, busy = slots_dir(), 0
    for i in range(count()):
        p = d / f"slot-{i:02d}.lock"
        if not _locked_by_other(p):
            continue
        try:
            o = json.loads(p.with_suffix(".owner").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            o = {}
        if (token and o.get("token") == token) or o.get("pid") == os.getpid():
            continue
        busy += 1
    return busy


class quiet:
    """Hold the machine's quiet lease for the block (the module doc): no new slot for other trees, then wait for
    theirs to drain (bounded), then measure. Nested (this tree already holds it: DKIT_QUIET_TOKEN): a no-op.
    self.drain says what the wait was: {"waited_s", "others_at_start", "others_at_end", "bounded"}."""

    def __init__(self, label: str, log=None, drain_s: float | None = None, poll_s: float = 1.0,
                 wait_s: float = 24 * 3600, by_hand: bool = False):
        self.label, self.log, self.poll_s, self.wait_s, self.by_hand = label, log, poll_s, wait_s, by_hand
        self.drain_s = drain_s if drain_s is not None else float(os.environ.get(DRAIN_ENV, "3600"))
        self.f = None
        self.token = ""
        self.nested = False
        self.drain: dict = {}
        self._prev: str | None = None

    def _say(self, m: str) -> None:
        if self.log:
            self.log(f"[quiet] {self.label}: {m}")

    def __enter__(self) -> "quiet":
        if count() <= 0:
            return self
        tok = os.environ.get(QUIET_ENV, "")
        h = quiet_holder()
        if tok and h is not None and h.get("token") == tok:
            self.nested, self.token = True, tok
            return self
        d = slots_dir()
        d.mkdir(parents=True, exist_ok=True)
        f = open(d / "quiet.lock", "a+b")
        t0, said, mark = time.monotonic(), False, None
        while not _try_lock(f):
            if not said:
                self._say(f"another quiet run holds the lease ({describe(quiet_holder() or {})}); waiting for its end")
                said, mark = True, _mark("the quiet lease")
                if mark is not None:
                    mark.begin()
            if time.monotonic() - t0 > self.wait_s:
                f.close()
                raise TimeoutError(f"the quiet lease not freed in {self.wait_s / 3600:.0f} h")
            time.sleep(self.poll_s)
        if mark is not None:
            mark.end()
        self.f = f
        self.token = f"{os.getpid()}-{time.time_ns()}"
        try:
            (d / "quiet.release").unlink()
        except OSError:
            pass
        tmp = d / f".quiet.{os.getpid()}.tmp"
        tmp.write_text(json.dumps({"pid": os.getpid(), "label": self.label, "token": self.token, "since": time.time(),
                                   "by_hand": self.by_hand}), encoding="utf-8")
        os.replace(tmp, d / "quiet.json")
        self._prev = os.environ.get(QUIET_ENV)
        os.environ[QUIET_ENV] = self.token
        # the drain: the slots other trees hold finish on their own; none is granted meanwhile
        t1 = time.monotonic()
        n0 = k = others_held(self.token)
        if n0:
            self._say(f"lease taken: no new slot for other runners; waiting for the {n0} they hold to finish "
                      f"(bound {self.drain_s:.0f} s, {DRAIN_ENV})")
            mark = _mark("a quiet run's drain")
            if mark is not None:
                mark.begin()
            while k and time.monotonic() - t1 < self.drain_s:
                time.sleep(self.poll_s)
                k = others_held(self.token)
            if mark is not None:
                mark.end()
        w = time.monotonic() - t1
        self.drain = {"waited_s": round(w, 1), "others_at_start": n0, "others_at_end": k, "bounded": bool(k)}
        if k:
            self._say(f"drain bound reached ({w:.0f} s) with {k} slot(s) of other runners still held: measuring "
                      f"anyway (the load meter reports what ran beside it)")
        elif n0:
            self._say(f"drained in {w:.0f} s: the machine is quiet")
        else:
            self._say("lease taken: no other runner holds a slot")
        return self

    def env(self) -> dict:
        """The token for a child's environment built apart from os.environ (its runners then take their slots)."""
        return {QUIET_ENV: self.token} if self.token else {}

    def __exit__(self, *exc) -> None:
        if self.nested or self.f is None:
            return
        d = slots_dir()
        try:
            info = json.loads((d / "quiet.json").read_text(encoding="utf-8"))
            if info.get("token") == self.token:
                (d / "quiet.json").unlink()
        except (OSError, ValueError):
            pass
        _unlock(self.f)
        self.f.close()
        self.f = None
        if self._prev is None:
            os.environ.pop(QUIET_ENV, None)
        else:
            os.environ[QUIET_ENV] = self._prev
        self._say("lease released")


# --- slots -------------------------------------------------------------------------------------
class slot:
    """Hold `n` machine slots for the block (waits until they are free). No-op when slots are off,
    or when the parent holds this process's slot (HELD_ENV).

    n > 1 is a group: runners that must start together (a netplay session's peers, each waiting
    for the others; one started minutes late fails the session). A group takes the machine's group
    gate (another lock file) and then its slots one at a time, so two groups never each hold half of
    what they need; single slots never take the gate and finish on their own, so a group waits at
    most for them. A group larger than the machine takes every slot. Never ask for a group while
    holding a slot in the same thread of work: it may wait for itself.

    gb / kind size the run for DKIT_SLOT_ADMIT (the module doc); self.quiet_waited is the time spent
    behind another tree's quiet lease."""

    def __init__(self, log=None, poll_s: float = 0.5, n: int = 1, gb: float | None = None, kind: str | None = None):
        self.log, self.poll_s, self.want, self.gb, self.kind = log, poll_s, max(1, n), gb, kind
        self.files: list = []
        self.quiet_waited = 0.0
        self.commit: float | None = None      # the run's promised memory, where measured (size())
        self.req = None                       # what room.py admitted
        self.counted = False
        self.mark = _mark("a machine slot")

    def size(self, want: int) -> tuple[float, str]:
        """(the GB `want` runners of this kind take, why): gb= as given; else DKIT_SLOT_SIZER for the kind;
        else DKIT_SLOT_GB x want, said to be a guess."""
        if self.gb is not None:
            return self.gb, "given"
        guess = float(os.environ.get(GB_ENV, "1.5"))
        self.commit = None
        if self.kind:
            try:
                sizer = _hook(SIZER_ENV)
                if sizer is not None:
                    r = sizer(self.kind, want, guess)
                    self.commit = float(r[3]) if len(r) > 3 and r[3] else None
                    return float(r[0]), f"{self.kind}: {r[1]}"
                room = _room()
                if room is not None:
                    gb, self.commit, why = room.size(self.kind, want, guess)
                    if "guessed" not in why:
                        return gb, why
                    self.commit = None
            except Exception:   # noqa: BLE001 (a sizer missing or failing: the guess, named as one)
                pass
        return guess * want, f"{guess:g} GB x {want} guessed ({GB_ENV})"

    def _waiting(self) -> None:
        if self.mark is not None:
            self.mark.begin()

    def _admit(self, want: int) -> None:
        """Wait until DKIT_SLOT_ADMIT's check admits `want` slots (the module doc)."""
        try:
            check = _hook(ADMIT_ENV)
        except Exception as e:   # noqa: BLE001 (a missing check admits: never a new failure mode)
            if self.log:
                self.log(f"  (machine slots: admission {os.environ.get(ADMIT_ENV)} unavailable "
                         f"({type(e).__name__}): admitted)")
            return
        if check is None:
            return
        gb, gwhy = self.size(want)
        said = ""
        while True:
            try:
                ok, why = check(want, gb)
            except Exception as e:   # noqa: BLE001
                ok, why = True, f"admission check failed ({type(e).__name__}): admitted"
            if ok:
                if said and self.log:
                    self.log(f"  (machine slots: admitted: {why})")
                return
            self._waiting()
            key = re.sub(r"[\d.]+", "#", why)   # one line per reason, not per changing number (13.2 GB, 13.3 GB...)
            if self.log and key != said:
                self.log(f"  (machine slots: {why}; waiting; the run's size {gwhy})")
            said = key
            time.sleep(float(os.environ.get("DKIT_SLOT_ADMIT_POLL_S", "5")))

    def _admit_room(self, want: int) -> None:
        """Wait until the machine has room (room.py: RAM, promised memory, CPU, who goes first). Any failure admits."""
        room = _room()
        if room is None:
            return
        try:
            gb, gwhy = self.size(want)
            req = room.Ask(gb, self.commit, self.kind or Path(sys.argv[0] or "?").name)
        except Exception:   # noqa: BLE001 (never a new failure mode)
            return
        said = ""
        try:
            while True:
                try:
                    if said:   # a sibling that finished meanwhile may have measured this kind
                        gb, gwhy = self.size(want)
                        req.ram, req.commit = gb, self.commit if self.commit is not None else gb * room.COMMIT_PER_RAM
                    ok, why = req.ask(held_anywhere())
                except Exception as e:   # noqa: BLE001
                    ok, why = True, f"room check failed ({type(e).__name__}): admitted"
                if ok:
                    self.req = req
                    if said and self.log:
                        self.log(f"  (machine room: admitted: {why})")
                    return
                self._waiting()
                key = re.sub(r"[\d.]+", "#", why)
                if self.log and key != said:
                    self.log(f"  (machine room: {why}; waiting; the run's size {gwhy})")
                said = key
                time.sleep(float(os.environ.get("DKIT_SLOT_ADMIT_POLL_S", "5")))
        finally:
            try:
                req.end()
            except Exception:   # noqa: BLE001
                pass

    def _wait(self, t0: float, n: int, logged: bool, what: str) -> bool:
        self._waiting()
        if self.log and not logged and what:
            with _lock:
                quiet_log = time.monotonic() - _here["waited_log"] < 60
                _here["waited_log"] = time.monotonic()
            if not quiet_log:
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
        try:
            self._enter(n)
            _tls.n = getattr(_tls, "n", 0) + 1
            self.counted = True
            return self
        finally:
            if self.mark is not None:
                self.mark.end()

    def _enter(self, n: int) -> "slot":
        d = slots_dir()
        d.mkdir(parents=True, exist_ok=True)
        want = min(self.want, n)
        self._admit(want)
        self._admit_room(want)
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
            q_said, q_t0 = None, None
            while len(self.files) < want:
                # another tree's quiet run holds the machine: no new slot; a group lets what it gathered go,
                # so the quiet run's drain never waits on a half-gathered group
                q = quiet_blocks()
                if q is not None:
                    if self.files:
                        self._release()
                    if q_t0 is None:
                        q_t0 = time.monotonic()
                    if self.log and q.get("token") != q_said:
                        self.log(f"  (machine slots: a quiet run holds the machine ({describe(q)}); waiting)")
                        q_said = q.get("token")
                    self._wait(t0, n, True, "")
                    continue
                if q_t0 is not None:
                    self.quiet_waited += time.monotonic() - q_t0
                    q_t0 = None
                f = _take_one(d, n)
                if f is not None:
                    self.files.append(f)
                    with _lock:
                        _here["held"] += 1
                    if quiet_blocks() is not None:   # a lease taken between the look and the take: let it go
                        self._release()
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
        if self.counted:
            _tls.n = max(0, getattr(_tls, "n", 0) - 1)
            self.counted = False
        if self.req is not None:
            self.req.done()
            self.req = None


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


# --- by hand: status, quiet --hold / --release -------------------------------------------------
def _seconds(s: str) -> float:
    s = s.strip().lower()
    mult = {"h": 3600.0, "m": 60.0, "s": 1.0}.get(s[-1:], None)
    return float(s[:-1]) * mult if mult else float(s)


def _spawn_hidden(cmd: list[str], env: dict | None = None):
    """A background process with no window and no console on the screen (CREATE_NO_WINDOW, a new group; out of the
    caller's job where it may, so closing the caller's shell leaves it be). Never DETACHED_PROCESS: a detached
    launcher's real interpreter gets a new console, which Windows Terminal shows."""
    import subprocess
    kw = dict(stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True, env=env)
    if sys.platform != "win32":
        return subprocess.Popen(cmd, start_new_session=True, **kw)
    base = 0x08000000 | 0x00000200   # CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP
    try:
        return subprocess.Popen(cmd, creationflags=base | 0x01000000, **kw)   # | CREATE_BREAKAWAY_FROM_JOB
    except OSError:
        return subprocess.Popen(cmd, creationflags=base, **kw)


def cli_status(out=print) -> int:
    h = quiet_holder()
    out(f"machine slots: {count()} ({slots_dir()}); held now {held_anywhere()}")
    if h is None:
        out("quiet lease: free")
    else:
        out(f"quiet lease: held ({describe(h)}); other runners' slots still held: {others_held(h.get('token', ''))}")
    return 0


def cli_hold(for_s: float, label: str, out=print) -> int:
    h = quiet_holder()
    if h is not None:
        out(f"quiet lease already held ({describe(h)}); not taken")
        return 1
    p = _spawn_hidden([sys.executable, "-I", str(Path(__file__).resolve()), "quiet", "--serve", "--for", str(for_s),
                       "--label", label], env=dict(os.environ))
    t0 = time.monotonic()
    while time.monotonic() - t0 < 20:
        h = quiet_holder()
        if h is not None and h.get("by_hand") and h.get("label") == label:
            ends = f"{for_s / 3600:.1f} h" if for_s >= 3600 else f"{for_s / 60:.0f} min"
            out(f"quiet lease held by hand ({describe(h)}; ends by itself in {ends}). No new machine slot "
                f"is granted meanwhile; a run of your own passes with {QUIET_ENV}={h.get('token')}. "
                f"Release: python tools/slots.py quiet --release")
            return 0
        if p.poll() is not None:
            break
        time.sleep(0.1)
    out(f"the holder did not take the lease (rc {p.poll()})")
    return 1


def cli_serve(for_s: float, label: str) -> int:
    with quiet(label, drain_s=0, by_hand=True) as q:
        rel = slots_dir() / "quiet.release"
        t0 = time.monotonic()
        while time.monotonic() - t0 < for_s:
            try:
                if rel.read_text(encoding="utf-8").strip() == q.token:
                    rel.unlink()
                    break
            except OSError:
                pass
            time.sleep(0.5)
    return 0


def cli_release(out=print) -> int:
    h = quiet_holder()
    if h is None:
        out("quiet lease: not held")
        return 0
    if not h.get("by_hand"):
        out(f"quiet lease held by a run ({describe(h)}), not by hand: it is released when that run ends")
        return 1
    (slots_dir() / "quiet.release").write_text(h.get("token", ""), encoding="utf-8")
    t0 = time.monotonic()
    while time.monotonic() - t0 < 15:
        if quiet_holder() is None:
            out("quiet lease released")
            return 0
        time.sleep(0.1)
    out("the holder did not release within 15 s")
    return 1


# --- the selftest: a planted lease a second runner must wait behind ----------------------------
def _child(out: str, hold_s: float, n: int) -> int:
    with slot(n=n, poll_s=0.05):
        Path(out).write_text(json.dumps({"got": time.time()}), encoding="utf-8")
        time.sleep(hold_s)
    return 0


def selftest() -> dict:
    """Runners in processes of their own against a planted lease, in a temporary slots dir."""
    import subprocess
    import tempfile
    c: dict[str, bool] = {}
    info: dict = {}
    names = (DIR_ENV, "DKIT_SLOTS", ADMIT_ENV, SIZER_ENV, WAITMARK_ENV, HELD_ENV, QUIET_ENV, DRAIN_ENV)
    saved = {k: os.environ.get(k) for k in names}
    me = str(Path(__file__).resolve())
    procs: list = []
    with tempfile.TemporaryDirectory() as td:
        try:
            for k in (ADMIT_ENV, SIZER_ENV, WAITMARK_ENV, HELD_ENV, QUIET_ENV, DRAIN_ENV):
                os.environ.pop(k, None)
            os.environ.update({DIR_ENV: str(Path(td) / "slots"), "DKIT_SLOTS": "3"})
            nw = 0x08000000 if sys.platform == "win32" else 0

            def runner(name: str, hold: float, n: int = 1, token: str = ""):
                env = dict(os.environ)
                env.pop(QUIET_ENV, None)
                if token:
                    env[QUIET_ENV] = token
                f = Path(td) / f"{name}.json"
                procs.append(subprocess.Popen([sys.executable, "-I", me, "_child", str(f), str(hold), str(n)],
                                              env=env, creationflags=nw))
                return f

            def got(f: Path, within: float) -> float | None:
                t0 = time.monotonic()
                while True:
                    try:
                        return json.loads(f.read_text(encoding="utf-8"))["got"]
                    except (OSError, ValueError, KeyError):
                        if time.monotonic() - t0 >= within:
                            return None
                        time.sleep(0.05)

            # 1. a foreign runner holds a slot; the quiet run takes the lease and waits for it to drain
            fa = runner("a", 2.0)
            c["runner_a_started"] = got(fa, 20) is not None
            lines: list[str] = []
            with quiet("planted timing", log=lines.append, drain_s=20, poll_s=0.05) as q:
                info["drain"] = dict(q.drain)
                c["drain_waited_for_a"] = q.drain["others_at_start"] == 1 and q.drain["others_at_end"] == 0 \
                    and q.drain["waited_s"] >= 0.5 and not q.drain["bounded"] and any("drained in" in l for l in lines)
                c["holder_named"] = (quiet_holder() or {}).get("label") == "planted timing"
                # 2. a second runner (another tree) must wait behind the lease; the holder's own tree is granted
                fb = runner("b", 0.0)
                fg = runner("g", 0.0, n=2)          # a group: gathers nothing while it waits
                fc = runner("c", 0.0, token=q.token)
                c["own_tree_granted"] = got(fc, 20) is not None
                time.sleep(1.5)   # the planted second runner's chance to (wrongly) start; judged below
                c["second_runner_waits"] = got(fb, 0) is None and got(fg, 0) is None
                c["waiters_hold_nothing"] = others_held(q.token) == 0
                with quiet("nested", poll_s=0.05) as q2:
                    c["nested_noop"] = q2.nested and q2.token == q.token
                released = time.time()
            tb, tg = got(fb, 20), got(fg, 20)
            info["second_runner_after_release_s"] = None if tb is None else round(tb - released, 2)
            c["second_runner_after_release"] = tb is not None and tb >= released - 0.05 and tg is not None
            c["lease_freed"] = quiet_holder() is None and QUIET_ENV not in os.environ
            # 3. the drain is bounded: a long runner, a short bound: measured anyway, said so
            fd = runner("d", 4.0)
            got(fd, 20)
            lines = []
            with quiet("planted bound", log=lines.append, drain_s=0.3, poll_s=0.05) as q:
                c["drain_bounded"] = q.drain["bounded"] and q.drain["others_at_end"] == 1 and \
                    any("drain bound reached" in l for l in lines)
            # 4. by hand: hold, a runner waits, a run's lease can't be released by hand, release
            out: list[str] = []
            c["hand_hold"] = cli_hold(60, "planted hand hold", out.append) == 0 and \
                bool((quiet_holder() or {}).get("by_hand"))
            fe = runner("e", 0.0)
            time.sleep(1.0)   # the waiting runner's chance; judged below
            c["hand_hold_blocks"] = got(fe, 0) is None
            c["hand_release"] = cli_release(out.append) == 0 and got(fe, 20) is not None
            with quiet("a run's lease", poll_s=0.05):
                c["run_lease_not_released_by_hand"] = cli_release(out.append) == 1
            info["hand"] = out
        finally:
            for p in procs:
                try:
                    p.wait(timeout=30)
                except subprocess.TimeoutExpired:
                    p.kill()   # only the PIDs this selftest started
            for k, v in saved.items():
                os.environ.pop(k, None)
                if v is not None:
                    os.environ[k] = v
    return {"ok": all(c.values()), "cases": c, "info": info}


def main(argv: list[str] | None = None) -> int:
    import argparse
    argv = sys.argv[1:] if argv is None else argv
    if argv and argv[0] == "_child":
        return _child(argv[1], float(argv[2]), int(argv[3]))
    ap = argparse.ArgumentParser(prog="slots.py", description="machine-wide runner slots and the quiet lease")
    ap.add_argument("--selftest", action="store_true")
    sub = ap.add_subparsers(dest="cmd")
    sub.add_parser("status", help="the slots held and the quiet lease")
    qp = sub.add_parser("quiet", help="the quiet lease by hand")
    g = qp.add_mutually_exclusive_group(required=True)
    g.add_argument("--hold", action="store_true", help="take it in a background holder (no new slot for any runner)")
    g.add_argument("--release", action="store_true", help="release a hand-held lease")
    g.add_argument("--status", action="store_true")
    g.add_argument("--serve", action="store_true", help=argparse.SUPPRESS)
    qp.add_argument("--for", dest="for_", default="12h", help="a hand hold ends by itself after this (default 12h)")
    qp.add_argument("--label", default="held by hand")
    a = ap.parse_args(argv)
    if a.selftest:
        r = selftest()
        print(json.dumps(r))
        return 0 if r["ok"] else 1
    if a.cmd == "status" or (a.cmd == "quiet" and a.status):
        return cli_status()
    if a.cmd == "quiet":
        if a.serve:
            return cli_serve(_seconds(a.for_), a.label)
        if a.hold:
            return cli_hold(_seconds(a.for_), a.label)
        return cli_release()
    ap.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
