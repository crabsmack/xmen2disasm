"""Measure a phase's definition of done (docs/ROADMAP.md); write docs/progress/PN.md.

    uv run tools/phase.py 2            # phase 2 (recomp); also 3, 4, 5, 6 and 7
    uv run tools/phase.py 2 --fresh    # ignore cached trace results
    uv run tools/phase.py 2 --json
    uv run tools/phase.py 5 --draft    # measure past an unapproved kickoff (D0/P0); never exits 0
    uv run tools/phase.py timing       # the strict timings, alone on the machine (below)
    uv run tools/phase.py 1            # = tools/progress.py
    uv run tools/phase.py status       # last recorded result of every phase

Exit 0 only when every criterion of the phase passes. The first failing criterion is the
autonomous loop's next job. Exit 3 when none fails but a timing over its bound was NOT COUNTED
(measured beside other work or while Windows serviced the machine: UNCOUNTED below): neither a pass
nor a fail, rerun the phase alone. Criteria live in docs/phases/PN-*.md; this file is their
measurement. Never weaken a check here to make it pass: changing a criterion needs the
user's approval, recorded in the phase doc.

`timing` (2026-12-22, the user's ruling: long timing runs when needed, not in every gate) holds the
machine's quiet lease, plays the TAS at 144 Hz and one two-seat session alone, judges them by the
strict bounds and keeps them as this machine's baseline; the phases' own timings are then a smoke
against that baseline. Run it when pacing or render code changed and before a public release.

Phases 2 and 4-7 run contract commands in the game repo ($XMEN2_RECOMP, default
XMen2Recomp next to the main checkout; contract in docs/phases/P2-recomp.md) and
compare their traces against this repo's reference runs (emu/runs/<run>/frames.csv).
"""
from __future__ import annotations

import argparse
import contextlib
import csv
import itertools
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import tomllib
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path

if sys.argv[1:2] == ["timing"]:
    os.environ["XMEN2_PRIORITY"] = "normal"   # a timing must not yield to the user's own work (tools/priority.py)
import build
import priority

priority.lower_priority()   # background priority for the phase and every runner it starts (build's import did it too)
ROOT = build.ROOT
COMPARED = ["ram_crc32", "vram_crc32", "cram_crc32", "vsram_crc32"]
REPORTED = ["z80_crc32"]
BOOT_FRAMES = 600
MIN_FPS = 120.0
LIB_ROUTINES = ["Mem_Copy", "Mem_Set", "Math_LMul", "Math_LDivS", "Math_LModS",
                "Math_DivModS", "Math_DivModU"]
FAMILIES = ["mpw-c", "mpw-sc", "think-c", "symantec-cpp", "codewarrior-68k"]
POLICIES = ["matching-for-unexecuted", "matching-all", "functional"]
LINT_RULES = ["registers", "raw_addresses", "raw_offsets", "cross_function_goto"]
ROM_EXT = re.compile(r"\.(bin|gen|smd)$", re.I)
DATE = r"\d{4}-\d{2}-\d{2}"
DOCS = {2: "P2-recomp.md", 3: "P3-compiler.md", 4: "P4-decomp.md", 5: "P5-port.md",
        6: "P6-enhance.md", 7: "P7-multiplayer.md"}
PHASE_NAMES = {1: "disassembly", 2: "recomp", 3: "compiler", 4: "decomp", 5: "port",
               6: "enhancements", 7: "multiplayer"}

Result = tuple[str, bool, str]


# --- locations ---------------------------------------------------------------------------

def main_checkout() -> Path:
    r = subprocess.run(["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
                       cwd=ROOT, capture_output=True, text=True)
    return Path(r.stdout.strip()).parent if r.returncode == 0 else ROOT


def recomp_root() -> Path:
    return Path(os.environ.get("XMEN2_RECOMP") or main_checkout().parent / "XMen2Recomp")


def public(detail: str) -> str:
    """A detail as docs/progress publishes it: the checkouts' local directories become repo names."""
    for base, name in ((recomp_root(), "XMen2Recomp"), (ROOT, "xmen2disasm"), (main_checkout(), "xmen2disasm")):
        for s in {str(base), str(base).replace("\\", "/"), str(base).replace("/", "\\")}:
            detail = detail.replace(s, name)
    return detail


# A timing over its bound measured while other work used the machine (tools/load.py, the user's rule of
# 2026-12-01: "when there's contention with other work, don't let timings block") or while Windows was
# servicing it (tools/servicing.py, 2026-12-21: updates, Store installs, Defender scans, shadow copies,
# driver installs) is neither a pass nor a fail: the criterion doesn't fail on it, its detail carries
# this mark with what was beside it, it prints as NOT COUNTED, and the ledger never records the run as
# a clean pass. Under its bound a timing passes whatever ran beside it. Upper case: prose never writes it.
UNCOUNTED = "NOT COUNTED"

# A criterion whose measured part passes and that waits only for the user's own word (M6's playtest
# line) isn't a failure of the work (2026-12-22: three of the six phase 7 records read as failed for
# nothing else). It prints as UNSIGNED, is never counted as a pass, and the ledger names it.
UNSIGNED = "UNSIGNED"


def signature(text: str, key: str) -> bool | None:
    """The user's `key: YYYY-MM-DD` line: True, None when there is no such line, False for one with
    no real date or a future one."""
    lines = re.findall(rf"^{re.escape(key)}:[ \t]*(\S*)", text, re.M)
    if not lines:
        return None
    try:
        return max(date.fromisoformat(x) for x in lines) <= date.today()
    except ValueError:
        return False


def uncounted(text: str) -> str:
    """text marked not counted: '<text>, NOT COUNTED: rerun alone'."""
    return f"{text}, {UNCOUNTED}: rerun alone"


def verdict(ok: bool, detail: str) -> str:
    """PASS, FAIL, NOT COUNTED (a criterion that passed only because a timing over its bound was not
    counted) or UNSIGNED (it waits only for the user's word)."""
    return "FAIL" if not ok else UNCOUNTED if UNCOUNTED in detail else UNSIGNED if UNSIGNED in detail else "PASS"


def timing_beside(meter: dict, window) -> tuple[str, str]:
    """For a timing over its bound: (why it is not counted, '' when it counts). Other work's load
    first (load.note), else Windows' servicing events in the stage's window (servicing.Window)."""
    import load
    if load.under_load({"load": meter}):
        return "load", load.note({"load": meter})
    import servicing
    ev = window.events()
    return ("servicing", servicing.note(ev)) if ev else ("", "")


def longest_hold(results: list[tuple[str, dict]]) -> str:
    """The longest wait after a correction in a plan's sessions: until the other seats' inputs lead by enough again
    a seat predicts nothing (`xmen2check.py netplay` reports each seat's `cushion`; judge_waits judges them)."""
    held = [(s["cushion"].get("max_ms") or 0, s["cushion"].get("over") or 0, f"{n} seat {s.get('seat')}")
            for n, r in results for s in r.get("seats") or [] if s.get("cushion")]
    if not held:
        return "waits after corrections not reported"
    ms, _over, who = max(held)
    over = sum(o for _ms, o, _who in held)
    return (f"longest wait after a correction {ms} ms" + (f" ({who})" if ms else "")
            + (f", {over} over 3 s" if over else ""))


def judge_waits(seats: list[dict]) -> tuple[str, bool, str]:
    """A session's waits after corrections over 3 s, by the user's rule of 2026-12-26 (P7-multiplayer.md M3):
    (the slow ones, whether every seat had one, the ones at full speed), '' for none. Slow: more than 1% of the
    wait's ticks lost, or its speed not shown (xmen2check.py cushion_holds). A seat's own fails the session; one
    every seat had may be the machine's (shared_waits); one at full speed is reported."""
    slow, even = [], []
    for s in seats:
        c = s.get("cushion") or {}
        long = c.get("long")
        if long is None:   # a report without the speeds
            long = [{"ms": c.get("max_ms"), "lost": None, "slow": True}] if c.get("over") else []
        for w in long:
            lost = "its speed not shown" if w.get("lost") is None else f"{w['lost']:.1%} of its ticks lost"
            (slow if w.get("slow") else even).append((s.get("seat"), f"seat {s.get('seat')} waited {w.get('ms')} ms, {lost}"))
    return ("; ".join(t for _s, t in slow), len({s for s, _t in slow}) == len(seats), "; ".join(t for _s, t in even))


def shared_waits(results: list[tuple[str, dict]], meter: dict) -> tuple[bool, list[str]]:
    """-> (fails, notes) of a plan's long waits that failed no session by themselves: slow ones every seat of a
    session shared fail unless other work loaded the machine (then not counted); full-speed ones are named."""
    import load
    notes = [f"at full speed, {n} {r['waits_even']}" for n, r in results if r.get("waits_even")]
    held = [f"{n}: {r['waits_shared']}" for n, r in results if r.get("waits_shared")]
    if not held:
        return False, notes
    loaded = bool(load.under_load({"load": meter}))
    text = f"every seat waited after a correction with the game slow, {held[0]}"
    return not loaded, notes + [uncounted(text + load.note({"load": meter})) if loaded else text]


def runs_dir() -> Path:
    here = ROOT / "emu" / "runs"
    return here if (here / "tas" / "frames.csv").exists() else main_checkout() / "emu" / "runs"


def functions() -> list[dict]:
    with open(ROOT / "build" / "recomp" / "functions.csv", newline="") as f:
        return list(csv.DictReader(f))


_RUNS: list[str] = []


def corpus_runs() -> list[str]:
    if not _RUNS:
        sys.path.insert(0, str(ROOT / "emu"))
        import corpus  # noqa: E402
        _RUNS.extend(n for n, _ in corpus.corpus())
    return _RUNS


# --- subprocess helpers ------------------------------------------------------------------

def git(repo: Path, *args: str) -> str:
    if not repo.is_dir():
        return ""
    r = subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True)
    return r.stdout.strip() if r.returncode == 0 else ""


def uv_run(cwd: Path, *args: str, timeout: int = 7200) -> subprocess.CompletedProcess:
    uv = shutil.which("uv")
    cmd = [uv, "run", *args] if uv else [sys.executable, *args]
    env = {k: v for k, v in os.environ.items() if k != "VIRTUAL_ENV"}  # each repo uses its own .venv
    try:
        return subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout, env=env)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(cmd, 124, "", f"timeout after {timeout}s")


def parse_json(out: str):
    i = out.find("{")
    if i < 0:
        return None
    try:
        return json.loads(out[i:])
    except ValueError:
        return None


def contract(*args: str, timeout: int = 7200) -> tuple[dict | None, str]:
    """Run `tools/xmen2check.py ARGS --json` in the game repo -> (json, error)."""
    root = recomp_root()
    tool = root / "tools" / "xmen2check.py"
    if not tool.exists():
        return None, f"{tool} missing (contract: docs/phases/P2-recomp.md)"
    r = uv_run(root, "tools/xmen2check.py", *args, "--json", timeout=timeout)
    data = parse_json(r.stdout)
    if r.returncode != 0 or data is None:
        shown = " ".join(a for a in args if "/" not in a and "\\" not in a)  # paths only add noise
        # the whole output in a file, and the command's own last word (its sys.exit message:
        # 2026-10-24's cut one hid a crashed verify process) in the detail
        log = ROOT / "build" / "contract-failures" / f"{args[0]}-{os.getpid()}-{next(_FAILS)}.log"
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text(f"xmen2check.py {' '.join(args)}\nexit {r.returncode}\n--- stdout\n{r.stdout}\n--- stderr\n{r.stderr}",
                       encoding="utf-8")
        last = next((l.strip() for l in reversed(r.stderr.splitlines()) if l.strip()), "")
        tail = last or " ".join((r.stdout + r.stderr)[-300:].split())
        return None, f"xmen2check.py {shown} failed ({r.returncode}): {tail[:1500]} (output: {log})"
    return data, ""


_FAILS = itertools.count(1)


def build_contract(*args: str, timeout: int = 7200) -> tuple[dict | None, str]:
    """`xmen2check.py build ...`; on success, its runners are registered by their build's inputs
    (register_runners, tools/build_ids.py) before any check keys a result by them."""
    data, err = contract(*args, timeout=timeout)
    if data is not None and data.get("ok") is True:
        register_runners()
    return data, err


def gh_json(path: str, jq: str) -> str:
    r = subprocess.run(["gh", "api", path, "--jq", jq], capture_output=True, text=True)
    return r.stdout.strip() if r.returncode == 0 else ""


# --- trace comparison --------------------------------------------------------------------

def read_frames(path: Path, key: str = "frame") -> tuple[list[str], dict[int, dict[str, str]]]:
    with open(path, newline="") as f:
        rd = csv.DictReader(f)
        rows = {int(r[key]): r for r in rd}
        return list(rd.fieldnames or []), rows


_EXPORTED: dict[str, Path] = {}
_EXPORT_LOCK = threading.Lock()


def export_input(run: str, out_dir: Path) -> tuple[Path | None, str]:
    """A corpus run's input, exported once per phase.py process (under a lock, written beside and
    moved into place): the traces run on pmap's threads, and a re-export while another trace reads
    the file gave that trace a torn input (2026-10-22: E4's probe traces played all-zero pads, so
    their "flip" changed the picture at once and the probes chosen were wrong)."""
    out_dir.mkdir(parents=True, exist_ok=True)
    inp = out_dir / f"{run}.input"
    with _EXPORT_LOCK:
        if str(inp) in _EXPORTED and inp.exists():
            return inp, ""
        tmp = out_dir / f"{run}.input.tmp"
        e = uv_run(ROOT, "emu/export_input.py", run, "--out", str(tmp), timeout=600)
        if e.returncode != 0 or not tmp.exists():
            return None, f"export_input.py {run} failed: {(e.stdout + e.stderr)[-200:]}"
        os.replace(tmp, inp)
        _EXPORTED[str(inp)] = inp
    return inp, ""


# The corpus runs are independent traces (own output and runner directories): this many at once,
# as measured on this machine (the game repo's tools/capacity.py, 2026-12-22: its best throughput was
# at 24 of 32 threads, and all 32 were 13% slower), $PHASE_JOBS over it. Each waits for a machine slot and for
# room (tools/slots.py, tools/room.py: RAM, promised memory, CPU), so never lower PHASE_JOBS for memory: a fixed low
# value once slowed every stage 2.4x.
def _capacity():
    """The game repo's tools/capacity.py, or None (a checkout from before it)."""
    p = recomp_root() / "tools" / "capacity.py"
    if not p.is_file():
        return None
    import importlib.util
    spec = importlib.util.spec_from_file_location("capacity", p)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


CAPACITY = _capacity()
JOBS, JOBS_FROM = (CAPACITY.jobs() if CAPACITY else
                   (int(os.environ.get("PHASE_JOBS") or max(1, (os.cpu_count() or 2) - 2)),
                    "no tools/capacity.py in the game repo"))
CHECKER_GB = 0.1   # a job's Python side, beside its runner


def job_gb(kind: str = "trace") -> float:
    """What one job asks room for: its Python checker and its runner, at the runners' measured peak (0.3 GB
    unmeasured; 2026-10-24: 24 stepped-gen runners took 1.6 GB, 24 native 0.7 GB)."""
    return CHECKER_GB + CAPACITY.need(kind)[0] if CAPACITY else 0.3


def run_frames(run: str) -> int:
    """Frames a corpus run's exported input covers (the sum of its WAITs; 0 before the export)."""
    p = ROOT / "build" / "phase_traces" / f"{run}.input"
    if not p.exists():
        return 0
    return sum(int(m.group(1), 0) for m in re.finditer(r"^WAIT\s+(\S+)", p.read_text(), re.M))


_IN_JOB = threading.local()


def slotted(fn):
    """fn holding one of the machine's slots while it runs (tools/slots.py: one pool for every
    project's suites on this machine, 2026-12-01). A pmap inside a pmap job runs its jobs without
    slots: the outer job holds one, and inner jobs waiting on slots the outer ones hold would
    deadlock. A pmap started on a thread with `_IN_JOB.urgent` set (smoke()) takes none either: it is a few short
    runs whose point is to fail fast."""
    nested = getattr(_IN_JOB, "on", False) or getattr(_IN_JOB, "urgent", False)

    def run(item):
        import slots
        _IN_JOB.on = True
        try:
            if nested:
                return fn(item)
            with slots.slot(gb=job_gb(), log=lambda m: print(m, flush=True)):
                return fn(item)
        finally:
            _IN_JOB.on = False
    return run


def pmap(fn, items: list, jobs: int | None = None, cost_of=None, own_slots: bool = False) -> list:
    """fn over items on JOBS threads (or `jobs`; each runs a subprocess); results in the items' order.
    Corpus runs (names) start longest first, so the last to finish are short ones; cost_of(item)
    orders other items the same way. Each job holds a machine slot (slotted), unless own_slots: fn
    takes its own (phase 7's sessions: one slot per seat, as a group, in session())."""
    cost = {i: cost_of(i) if cost_of else run_frames(i) if isinstance(i, str) else 0 for i in items}
    gated = fn if own_slots else slotted(fn)
    with ThreadPoolExecutor(max_workers=max(1, min(JOBS, jobs or JOBS))) as ex:
        futs = {i: ex.submit(gated, i) for i in sorted(items, key=lambda i: -cost[i])}
        return [futs[i].result() for i in items]


def dir_tag(x: str) -> str:
    """One trace argument as part of an output directory name: a path's last part, flags without
    their dashes, values (phase 6: full_rate_2p=1, widescreen=16:9) with only name-safe characters."""
    x = Path(x).name if ("/" in x or "\\" in x) else x
    return re.sub(r"[^A-Za-z0-9_.=,-]", "_", x.strip("-"))


class Traces:
    """Runs contract traces for (run, mode, frames), compares with the reference, caches.

    The reference is the gpgx run's frames.csv (by frame), or with ref_sync a D1 sync.csv
    (by sync point; phase 4). timed_key=True caches by the last game-repo commit outside the
    hand-C tree (game/c, game/include, docs, and the bridge and runtime only the hand-C runners
    link: tools/bridge.py, game/runtime/handc_rt.cpp, asm_conv.cpp, verify.cpp; game/verify, the
    shadow tests' synthetic cases), for traces that don't build hand C."""

    def __init__(self, fresh: bool):
        # the main checkout's: every worktree of this repo reads and adds to one cache (2026-12-01:
        # a checkout-local cache started every worktree cold); save() merges under a lock
        self.cache_path = main_checkout() / "build" / "phase_cache.json"
        self.cache = {} if fresh or not self.cache_path.exists() else json.loads(self.cache_path.read_text(encoding="utf-8"))
        self._seen = dict(self.cache)   # what the file held: save() writes only entries set since
        root = recomp_root()
        head, engine = git(root, "rev-parse", "HEAD"), git(root / "segagenesisrecomp", "rev-parse", "HEAD")
        porcelain = git(root, "status", "--porcelain").splitlines()
        dirty = bool(porcelain)
        self.rev = None if dirty or not head else f"{head}:{engine}"
        hand_c = ("game/c", "game/include", "docs", "tools/bridge.py", "game/runtime/handc_rt.cpp",
                  "game/runtime/asm_conv.cpp", "game/runtime/verify.cpp", "game/verify")
        timed = git(root, "log", "-1", "--format=%H", "--", ".", *(f":(exclude){p}" for p in hand_c))
        # traces that don't build hand C only need the rest of the tree clean (C being written
        # in game/c meanwhile doesn't change them)
        dirty_timed = any(not re.match(r"..\s*\"?(game/c/|game/include/|game/verify/|docs/|tools/bridge\.py|"
                                       r"game/runtime/(handc_rt|asm_conv|verify)\.cpp)", l) for l in porcelain)
        self.rev_timed = None if dirty_timed or not timed else f"{timed}:{engine}"
        self.out_dir = ROOT / "build" / "phase_traces"
        self.lock = threading.RLock()   # traces run on pmap's threads; the cache is shared
        self.pre: dict[str, tuple[dict | None, str]] = {}   # prefetch()'s results by output directory

    def plain_out(self, run: str, mode: str, extra: tuple[str, ...]) -> Path:
        """plain()'s directory: flags other than --replay get their own (phase 5: --fb), so a variant
        never deletes the plain reference another criterion compares with (phase 6: and the values
        of the other flags, --options K=V...)"""
        return self.out_dir / "-".join([f"{run}-{mode}", *(dir_tag(x) for i, x in enumerate(extra)
                                                            if x != "--replay" and (i == 0 or extra[i - 1] != "--replay"))])

    def run_out(self, run: str, mode: str, extra: tuple[str, ...], frames: int | None) -> Path:
        """_run()'s directory: a cut run (--frames) gets its own, it never replaces the whole run's outputs"""
        return self.out_dir / "-".join([run, mode, *(dir_tag(x) for x in extra), *([f"f{frames}"] if frames else [])])

    def trace(self, out: Path, *args: str) -> tuple[dict | None, str]:
        """`trace ... --out OUT` (OUT cleared first), or prefetch()'s result for OUT."""
        with self.lock:
            pre = self.pre.pop(str(out), None)
        if pre is not None:
            return pre
        if out.exists():
            shutil.rmtree(out)
        return contract("trace", *args, "--out", str(out))

    def prefetch(self, runs: list[str], flags: tuple[str, ...], replay_of, rev_of, ref_of=None) -> None:
        """Native traces of many corpus runs as one `trace-group` (XMen2Recomp: runs whose pads start
        with the TAS's are played as branches of TAS runs, not from power-on; same files and JSON as a
        `trace` each): each lands in the directory plain() (or, with ref_of(run): the reference rows,
        run()) would trace it into, and that call takes it from self.pre instead of starting a trace.
        Runs whose call will hit the cache are left out; a run the group could not trace is traced
        alone by its own call."""
        todo = []
        for run in runs:
            extra = ("--replay", str(replay_of(run)), *flags)
            rev = rev_of(run)
            with self.lock:
                if ref_of is None:
                    hit = self.cache.get(f"{run}|native|plain|{' '.join(extra)}")
                    if hit and rev and hit.get("rev") == rev and Path(hit.get("csv", "")).exists():
                        continue
                    out = self.plain_out(run, "native", extra)
                else:
                    ref = ref_of(run)
                    if ref is None or not ref.exists():
                        continue
                    hit = self.cache.get(f"{run}|native|None|{' '.join(extra)}|{ref.stat().st_mtime_ns}")
                    if hit and rev and hit.get("rev") == rev:
                        continue
                    out = self.run_out(run, "native", extra, None)
            inp, _err = export_input(run, self.out_dir)
            if inp is not None:
                todo.append({"run": run, "input": str(inp), "replay": str(replay_of(run)), "out": str(out)})
        if len(todo) < 2:
            return
        for e in todo:
            if Path(e["out"]).exists():
                shutil.rmtree(e["out"])
        spec = self.out_dir / f"group-{os.getpid()}-{threading.get_ident()}.json"
        spec.write_text(json.dumps(todo), encoding="utf-8")
        tas = []
        if "tas" not in {e["run"] for e in todo}:
            inp, _err = export_input("tas", self.out_dir)
            try:
                tas = ["--tas-input", str(inp), "--tas-replay", str(replay_of("tas"))] if inp else []
            except KeyError:   # no TAS reference: every run plays alone
                tas = []
        r = uv_run(recomp_root(), "tools/xmen2check.py", "trace-group", "--runs", str(spec), "--jobs", str(JOBS),
                   *tas, *flags, "--json", timeout=6 * 3600)
        spec.unlink(missing_ok=True)
        data = parse_json(r.stdout) or {}
        with self.lock:
            for e in todo:
                res = (data.get("per_run") or {}).get(e["run"])
                if res is not None:
                    self.pre[e["out"]] = ((None, f"xmen2check.py trace-group, {e['run']}: {res['error']}")
                                          if "error" in res else (res, ""))

    def save(self) -> None:
        """Merge this run's new entries into the shared file under a lock (another checkout's run
        may have added its own meanwhile), written atomically."""
        with self.lock:
            fresh = {k: v for k, v in self.cache.items() if self._seen.get(k) is not v}
            self.cache_path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.cache_path.with_suffix(".lock"), "a+") as lk:
                lk.seek(0)
                if sys.platform == "win32":
                    import msvcrt
                    while True:
                        try:
                            msvcrt.locking(lk.fileno(), msvcrt.LK_LOCK, 1)
                            break
                        except OSError:
                            continue
                else:
                    import fcntl
                    fcntl.flock(lk, fcntl.LOCK_EX)
                try:
                    disk = json.loads(self.cache_path.read_text(encoding="utf-8")) if self.cache_path.exists() else {}
                except ValueError:
                    disk = {}
                disk.update(fresh)
                tmp = self.cache_path.with_suffix(f".{os.getpid()}.tmp")
                tmp.write_text(json.dumps(disk, indent=1), encoding="utf-8")
                os.replace(tmp, self.cache_path)
            self._seen.update(fresh)

    def run(self, run: str, mode: str, frames: int | None = None, extra: tuple[str, ...] = (),
            use_cache: bool = True, ref_sync: Path | None = None, timed_key: bool = False,
            rev: str | None = None) -> dict:
        """rev: the cache revision to use instead of the game repo's (phase 5: the runner's hash)."""
        ref = ref_sync or runs_dir() / run / "frames.csv"
        if not ref.exists():
            return {"ok": False, "detail": f"no reference {ref}" + ("" if ref_sync else " (run emu/corpus.py)")}
        key = f"{run}|{mode}|{frames}|{' '.join(extra)}|{ref.stat().st_mtime_ns}"
        rev = rev or (self.rev_timed if timed_key else self.rev)
        with self.lock:
            hit = self.cache.get(key)
        if use_cache and hit and rev and hit.get("rev") == rev:
            return hit
        res = self._run(run, mode, frames, extra, ref, ref_sync is not None)
        if rev:
            with self.lock:
                self.cache[key] = {**res, "rev": rev}
                self.save()
        return res

    def _run(self, run, mode, frames, extra, ref_csv, sync: bool) -> dict:
        if sync:
            ref = read_frames(ref_csv, "sync")[1]
        else:
            cols, ref = read_frames(ref_csv)
            lacking = [c for c in COMPARED + REPORTED if c not in cols]
            if lacking:
                return {"ok": False, "detail": f"reference {run} lacks {', '.join(lacking)} (K2)"}
        if not (recomp_root() / "tools" / "xmen2check.py").exists():
            return {"ok": False, "detail": "game repo has no tools/xmen2check.py (contract: P2-recomp.md)"}
        inp, err = export_input(run, self.out_dir)
        if inp is None:
            return {"ok": False, "detail": err}
        out = self.run_out(run, mode, extra, frames)
        args = ["--run", run, "--input", str(inp), "--mode", mode, *extra]
        if frames:
            args += ["--frames", str(frames)]
        stats, err = self.trace(out, *args)
        if stats is None:
            return {"ok": False, "detail": err}
        if sync:
            return self._compare_sync(ref, out / "sync.csv", stats, limit=frames)
        if not (out / "frames.csv").exists():
            return {"ok": False, "detail": f"trace wrote no {out / 'frames.csv'}"}
        got_cols, got = read_frames(out / "frames.csv")
        want = sorted(f for f in ref if frames is None or f <= frames)  # reference frames count from 1
        first = None
        for f in want:
            g = got.get(f)
            if g is None:
                first = (f, "frame missing from trace")
                break
            bad = [c for c in COMPARED if c not in g or g[c].lower() != ref[f][c].lower()]
            if bad:
                first = (f, ", ".join(bad))
                break
        detail = (f"{len(want)} frames equal" if first is None else f"first divergence frame {first[0]}: {first[1]}")
        for c in REPORTED:
            n = sum(1 for f in want if f in got and got[f].get(c, "").lower() != ref[f][c].lower())
            detail += f"; {c} differs on {n} frames (reported only)"
        return {"ok": first is None, "detail": detail, "stats": stats, "frames": len(want),
                "csv": str(out / "frames.csv")}

    def plain(self, run: str, mode: str, extra: tuple[str, ...] = (), timed_key: bool = False,
              rev: str | None = None, input_path: Path | None = None, use_cache: bool = True) -> dict:
        """A contract trace whose sync.csv is itself a reference (phase 4: stepped-gen), not
        compared with anything. Cached per revision like run(). input_path: an input file that is
        not a corpus run's export (phase 7's stage inputs; `run` then only names the trace)."""
        key = f"{run}|{mode}|plain|{' '.join(extra)}" + (f"|{input_path}" if input_path else "")
        rev = rev or (self.rev_timed if timed_key else self.rev)
        with self.lock:
            hit = self.cache.get(key)
        if use_cache and hit and rev and hit.get("rev") == rev and Path(hit.get("csv", "")).exists():
            return hit
        inp, err = (input_path, "") if input_path else export_input(run, self.out_dir)
        if inp is None:
            return {"ok": False, "detail": err}
        out = self.plain_out(run, mode, extra)
        stats, err = self.trace(out, "--run", run, "--input", str(inp), "--mode", mode, *extra)
        csv_path = out / "sync.csv"
        ok = stats is not None and csv_path.exists()
        res = {"ok": ok, "detail": err or f"{(stats or {}).get('sync_points')} sync points", "stats": stats,
               "csv": str(csv_path)}
        if rev and ok:
            with self.lock:
                self.cache[key] = {**res, "rev": rev}
                self.save()
        return res

    @staticmethod
    def _compare_sync(ref: dict[int, dict[str, str]], got_csv: Path, stats: dict, limit: int | None = None) -> dict:
        """Phase 4: every sync point of the reference, same index, same compared CRCs; no extras.
        limit (a run cut to its first N sync points, phase 5's smoke test): the reference's first N."""
        if not got_csv.exists():
            return {"ok": False, "detail": f"trace wrote no {got_csv}", "stats": stats}
        got = read_frames(got_csv, "sync")[1]
        if limit:   # the runner's first `limit` frames hold about that many sync points: compare those
            if not got or max(got) < limit - 1:
                return {"ok": False, "detail": f"cut run wrote {len(got)} sync points (asked {limit})", "stats": stats}
            ref = {s: r for s, r in ref.items() if s <= max(got)}
            got = {s: g for s, g in got.items() if s in ref}
        first = None
        for s in sorted(ref):
            g = got.get(s)
            if g is None:
                first = (s, "sync point missing from trace")
                break
            bad = [c for c in COMPARED if c not in g or g[c].lower() != ref[s][c].lower()]
            if bad:
                first = (s, ", ".join(bad))
                break
        if first is None and len(got) != len(ref):
            first = (max(ref, default=0) + 1, f"trace has {len(got)} sync points, reference {len(ref)}")
        detail = (f"{len(ref)} sync points equal" if first is None else
                  f"first divergence sync {first[0]} (reference frame {ref.get(first[0], {}).get('frame', '?')}): {first[1]}")
        return {"ok": first is None, "detail": detail, "stats": stats, "frames": len(ref), "csv": str(got_csv)}


def trace_criteria(cid_one: str, cid_all: str, cid_clean: str | None, mode: str, tr: Traces,
                   crit, extra: tuple[str, ...] = ()) -> None:
    """Whole TAS (cid_one), its fallback counters (cid_clean), every corpus run (cid_all)."""
    tas = tr.run("tas", mode, None, extra)
    crit(cid_one, tas["ok"], f"tas: {tas['detail']}")
    if cid_clean:
        s = tas.get("stats") or {}
        counts = {k: s.get(k) for k in ("dispatch_misses", "interp_instructions", "stub_hits")}
        ok = tas["ok"] and all(v == 0 for v in counts.values())
        crit(cid_clean, ok, ", ".join(f"{k} {v}" for k, v in counts.items()) if s else "no tas trace stats")
    bad = []
    runs = corpus_runs()
    for run, r in zip(runs, pmap(lambda run: tr.run(run, mode, None, extra), runs)):
        s = r.get("stats") or {}
        if not r["ok"] or s.get("dispatch_misses") or s.get("interp_instructions") or s.get("stub_hits"):
            bad.append(f"{run} ({r['detail'][:80]})")
    n = len(corpus_runs())
    crit(cid_all, not bad, f"{n - len(bad)}/{n} corpus runs equal" + (f"; first: {bad[0]}" if bad else ""))


# --- phase 2: recomp ---------------------------------------------------------------------

def phase2(crit, fresh: bool) -> None:
    root = recomp_root()
    probs = []
    if not (root / ".git").exists():
        probs.append(f"{root} is not a git repo")
    else:
        if "crabsmack/xmen2-pc" not in git(root, "remote", "get-url", "origin"):
            probs.append("origin is not crabsmack/xmen2-pc")
        mods = (root / ".gitmodules").read_text(encoding="utf-8") if (root / ".gitmodules").exists() else ""
        for want in ("crabsmack/segagenesisrecomp", "crabsmack/xmen2disasm"):
            if want not in mods:
                probs.append(f".gitmodules lacks {want}")
        roms = [p for p in git(root, "log", "--all", "--name-only", "--format=").splitlines() if ROM_EXT.search(p)]
        if roms:
            probs.append(f"ROM-like files in history: {roms[:3]}")
        if gh_json("repos/crabsmack/segagenesisrecomp/actions/permissions", ".enabled") != "false":
            probs.append("Actions not disabled on crabsmack/segagenesisrecomp")
    crit("K1", not probs, "; ".join(probs) or f"{root} set up")

    runs = corpus_runs()
    lacking = []
    for run in runs:
        p = runs_dir() / run / "frames.csv"
        cols = read_frames(p)[0] if p.exists() else []
        if any(c not in cols for c in COMPARED + REPORTED):
            lacking.append(run)
    exporter = (ROOT / "emu" / "export_input.py").exists()
    crit("K2", not lacking and exporter,
         f"{len(runs) - len(lacking)}/{len(runs)} reference runs have {'/'.join(COMPARED + REPORTED)}"
         + ("" if exporter else "; emu/export_input.py missing"))

    gen, err = contract("gen")
    if gen is None:
        crit("K3", False, err)
    else:
        made = {str(a).upper().zfill(6) for a in gen.get("functions", [])}
        missing = [f["addr"] for f in functions() if f["addr"] not in made]
        ok = gen.get("unsupported") == 0 and gen.get("validator_errors") == 0 and not missing
        crit("K3", ok, f"unsupported {gen.get('unsupported')}, validator errors {gen.get('validator_errors')}, "
                       f"functions missing {len(missing)}" + (f" (first {missing[0]})" if missing else ""))
    b, err = build_contract("build")
    if b is None:
        crit("K4", False, err)
    else:
        exe = Path(b.get("exe", ""))
        gen_dir = root / "build" / "generated"
        newest = max((p.stat().st_mtime for p in gen_dir.rglob("*.c")), default=0) if gen_dir.exists() else 0
        ok = b.get("ok") is True and b.get("config") == "Release" and exe.is_file() and exe.stat().st_mtime >= newest
        crit("K4", ok, f"{exe} ({b.get('config')})" + ("" if ok else ": missing, not Release, or older than generated C"))

    tr = Traces(fresh)
    boot = tr.run("tas", "recomp", BOOT_FRAMES)
    crit("K5", boot["ok"], f"first {BOOT_FRAMES} frames: {boot['detail']}")
    trace_criteria("K6", "K8", "K7", "recomp", tr, crit)
    tas = tr.run("tas", "recomp")
    fps = (tas.get("stats") or {}).get("fps") or 0
    crit("K9", tas["ok"] and fps >= MIN_FPS, f"{fps:.0f} fps uncapped (need {MIN_FPS:.0f})")
    uv_doc = root / "docs" / "USER_VERIFIED.md"
    ok = uv_doc.exists() and re.search(rf"^user-verified: {DATE}", uv_doc.read_text(encoding="utf-8"), re.M)
    crit("K10", bool(ok), "user-verified line present" if ok else f"no `user-verified: DATE` in {uv_doc} (ask the user)")


# --- phase 3: compiler -------------------------------------------------------------------

def load_toml(p: Path) -> dict | None:
    try:
        return tomllib.loads(p.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return None


def phase3(crit, fresh: bool) -> None:
    cdir = ROOT / "config" / "compiler"
    cands = (load_toml(cdir / "candidates.toml") or {}).get("candidate", [])
    probs = []
    for fam in FAMILIES:
        if not any(c.get("family") == fam for c in cands):
            probs.append(f"no {fam} candidate")
    for c in cands:
        if not all(c.get(k) for k in ("id", "family", "version", "status", "source")):
            probs.append(f"{c.get('id', '?')}: missing fields")
        elif c["status"] not in ("obtained", "unavailable"):
            probs.append(f"{c['id']}: status {c['status']}")
    obtained = [c["id"] for c in cands if c.get("status") == "obtained"]
    crit("C1", bool(cands) and not probs,
         "; ".join(probs[:4]) or f"{len(cands)} candidates, {len(obtained)} obtained")

    if not (ROOT / "tools" / "cc_libmatch.py").exists():
        crit("C2", False, "tools/cc_libmatch.py missing")
    else:
        r = uv_run(ROOT, "tools/cc_libmatch.py", "--json", timeout=3600)
        res = (parse_json(r.stdout) or {}).get("results", {})
        gaps = [f"{c}/{fn}" for c in obtained for fn in LIB_ROUTINES
                if res.get(c, {}).get(fn) not in ("exact", "differs", "absent")]
        exact = sorted({c for c in obtained if any(v == "exact" for v in res.get(c, {}).values())})
        crit("C2", bool(obtained) and r.returncode == 0 and not gaps,
             f"{len(obtained) * len(LIB_ROUTINES) - len(gaps)}/{len(obtained) * len(LIB_ROUTINES)} compared; "
             f"exact matches in: {', '.join(exact) or 'none'}" + (f"; missing {gaps[0]}" if gaps else ""))

    cc = ROOT / "tools" / "cc.py"
    st = uv_run(ROOT, "tools/cc.py", "--selftest", timeout=1800) if cc.exists() else None
    crit("C3", bool(st) and st.returncode == 0,
         "selftest ok" if st and st.returncode == 0 else ("tools/cc.py missing" if not st else (st.stdout + st.stderr)[-200:]))

    v = load_toml(cdir / "verdict.toml") or {}
    funcs = {f["addr"]: f["name"] for f in functions()}
    if v.get("verdict") == "identified":
        files = sorted((cdir / "match").glob("*.c")) if (cdir / "match").exists() else []
        failed, sw, vcall, mods = [], 0, 0, set()
        for f in files:
            addr = f.stem.upper()
            if addr not in funcs:
                failed.append(f"{f.name}: not a function start")
                continue
            r = uv_run(ROOT, "tools/cc.py", "--match", str(f), timeout=1800)
            if r.returncode != 0:
                failed.append(f"{f.name}: no match")
                continue
            asm = (ROOT / "src" / "f" / f"{addr}.asm").read_text(encoding="utf-8")
            sw += "\tjmp\tSw_" in asm
            vcall += bool(re.search(r"movea\.l\t\$[0-9A-F]+\(a0\),a1\n\tjsr\t\(a1\)", asm))
            mods.add(funcs[addr].split("_")[0])
        n = len(files) - len(failed)
        ok = bool(v.get("candidate")) and "flags" in v and n >= 20 and not failed and sw >= 2 and vcall >= 2 and len(mods) >= 5
        crit("C4", ok, f"identified {v.get('candidate')}: {n} matching (need 20), switch {sw}/2, vcall {vcall}/2, "
                       f"modules {len(mods)}/5" + (f"; {failed[0]}" if failed else ""))
    elif v.get("verdict") == "not-identified":
        unexplained = [c["id"] for c in cands if c.get("status") == "obtained" and not c.get("mismatch")]
        ack = re.fullmatch(DATE, str(v.get("user_ack", "")))
        crit("C4", not unexplained and bool(ack),
             f"not identified; unexplained candidates {unexplained or 'none'}; user_ack {'ok' if ack else 'missing'}")
    else:
        crit("C4", False, "config/compiler/verdict.toml has no verdict")
    doc = (ROOT / "docs" / "COMPILER.md").read_text(encoding="utf-8") if (ROOT / "docs" / "COMPILER.md").exists() else ""
    pol = str(v.get("decomp_policy") or "")
    crit("C5", pol in POLICIES and bool(v.get("reason")) and pol in doc,
         f"decomp_policy {pol}" + ("" if pol in doc else " (not explained in docs/COMPILER.md)"))


# --- phase 4: decomp ---------------------------------------------------------------------

def kickoff(cid: str, phase: int, crit) -> bool:
    t = (ROOT / "docs" / "phases" / DOCS[phase]).read_text(encoding="utf-8")
    ok = bool(re.search(rf"^approved: {DATE}", t, re.M)) and "DRAFT" not in t
    crit(cid, ok, "criteria approved" if ok else f"docs/phases/{DOCS[phase]} is a draft: revise it, then ask the user")
    return ok


def reviews(root: Path, total: int, need: float) -> tuple[bool, str]:
    reviewed = agree = disputes = 0
    for r in (root / "docs" / "reviews").glob("*.md") if (root / "docs" / "reviews").exists() else []:
        t = r.read_text(encoding="utf-8")
        vals = {k: int(m.group(1)) for k in ("reviewed", "agree", "open disputes")
                if (m := re.search(rf"^{k}:\s*(\d+)", t, re.M | re.I))}
        reviewed += vals.get("reviewed", 0)
        agree += vals.get("agree", 0)
        disputes += vals.get("open disputes", 0)
    ok = reviewed >= need * total and reviewed > 0 and agree / reviewed >= 0.9 and disputes == 0
    return ok, f"reviewed {reviewed} (need {int(need * total)}), agree {agree}, open disputes {disputes}"


COUNTERS = ("dispatch_misses", "interp_instructions", "stub_hits")


def unreachable_insns() -> dict[str, set[str]]:
    """P4-decomp.md "Unreachable instructions" (decision 10): function address -> the addresses of
    its instructions no state can execute (rows `| Name `$FUNC` | `$INSN` ... | why |`)."""
    t = (ROOT / "docs" / "phases" / DOCS[4]).read_text(encoding="utf-8")
    sec = t.split("### Unreachable instructions", 1)
    out: dict[str, set[str]] = {}
    if len(sec) < 2:
        return out
    for line in sec[1].splitlines()[1:]:
        if line.startswith("#"):
            break
        cells = [c for c in line.split("|")]
        if len(cells) < 4 or not re.search(r"\$[0-9A-F]{6}", cells[1]):
            continue
        fn = re.search(r"\$([0-9A-F]{6})", cells[1]).group(1)
        out.setdefault(fn, set()).update(re.findall(r"\$([0-9A-F]{6})", cells[2]))   # a function may have several rows
    return out


def function_coverage(funcs: list[dict]) -> dict[str, str]:
    """full / partial / never per function, from the committed corpus coverage (emu/coverage)."""
    import bisect
    import numpy as np
    import coverage
    exe, _runs = coverage.union("exec", 0x400000 // 16)
    bits = np.unpackbits(exe, bitorder="little")
    starts = sorted((int(f["addr"], 16), int(f["end"], 16), f["addr"]) for f in funcs)
    keys = [s for s, _e, _a in starts]
    seen: dict[str, list[int]] = {}
    for line in (ROOT / "build" / "recomp" / "code_addrs.txt").read_text().split():
        if line.startswith("#"):
            continue
        a = int(line, 16)
        i = bisect.bisect_right(keys, a) - 1
        if i < 0 or a >= starts[i][1]:
            continue
        s = seen.setdefault(starts[i][2], [0, 0])
        s[0] += 1
        s[1] += int(bits[a >> 1])
    out = {}
    for f in funcs:
        n, hit = seen.get(f["addr"], [0, 0])
        out[f["addr"]] = "never" if hit == 0 else ("full" if hit == n else "partial")
    return out


def cached_contract(tr: "Traces", key: str, *args: str, timeout: int = 7200,
                    rev: str | None = None) -> tuple[dict | None, str]:
    """A contract call cached per game-repo revision, like traces (for the slow `verify`), or per
    `rev` (phase 5: the hashes of what the call reads)."""
    rev = rev or tr.rev
    hit = tr.cache.get(key)
    if rev and hit and hit.get("rev") == rev:
        return hit["data"], ""
    data, err = contract(*args, timeout=timeout)
    if data is not None and rev:
        tr.cache[key] = {"data": data, "rev": rev}
        tr.save()
    return data, err


def sync_traces(tr: "Traces", mode: str, refs: dict[str, Path]) -> list[str]:
    """Stepped/handc traces of every corpus run against the same frame-synchronous runner with
    all generated code (`stepped-gen`; P4-decomp.md decision 5) -> failures. REFDIR (the run's D1
    trace) gives each sync point's reference frame for the input."""
    def one(run: str) -> str | None:
        if run not in refs:
            return f"{run} (no D1 sync reference)"
        extra = ("--replay", str(refs[run].parent))
        g = tr.plain(run, "stepped-gen", extra, timed_key=True)
        gs = g.get("stats") or {}
        if not g["ok"] or any(gs.get(k) != 0 for k in COUNTERS):
            return (f"{run} (stepped-gen: {g['detail'][:120]}; "
                    + ", ".join(f"{k} {gs.get(k)}" for k in COUNTERS) + ")")
        r = tr.run(run, mode, None, extra, ref_sync=Path(g["csv"]))
        s = r.get("stats") or {}
        if not r["ok"] or any(s.get(k) != 0 for k in COUNTERS):
            return f"{run} ({r['detail'][:160]}; " + ", ".join(f"{k} {s.get(k)}" for k in COUNTERS) + ")"
        return None
    return [b for b in pmap(one, corpus_runs()) if b]


def d1_refs(tr: "Traces", runs: list[str], rev: str | None = None) -> tuple[list[str], dict[str, Path], int | None]:
    """D1 (P4-decomp.md): the timed runner still equals gpgx on every run and writes the sync
    reference + replay log -> (failures, run -> its sync.csv, the TAS's stack_low). rev: cache
    revision (phase 5: the timed runner's hash); default the timed key of phase 4."""
    refs: dict[str, Path] = {}
    bad, stack_low = [], None

    def d1(run: str):
        r = tr.run(run, "recomp", None, ("--sync",), timed_key=True, rev=rev)
        sync = Path(r["csv"]).parent / "sync.csv" if r.get("csv") else None
        if r["ok"] and not (sync and sync.exists() and (sync.parent / "replay.bin").exists()):
            r = tr.run(run, "recomp", None, ("--sync",), use_cache=False, timed_key=True, rev=rev)  # outputs gone
            sync = Path(r["csv"]).parent / "sync.csv" if r.get("csv") else None
        return r, sync
    for run, (r, sync) in zip(runs, pmap(d1, runs)):
        s = r.get("stats") or {}
        rows = len(read_frames(sync, "sync")[1]) if sync and sync.exists() else 0
        if run == "tas":
            stack_low = s.get("stack_low")
        if not r["ok"] or any(s.get(k) != 0 for k in COUNTERS):
            bad.append(f"{run} ({r['detail'][:200]})")
        elif not rows or not (sync.parent / "replay.bin").exists() or s.get("stack_low") is None:
            bad.append(f"{run} (no sync rows, replay.bin or stack_low)")
        else:
            refs[run] = sync
    return bad, refs, stack_low


def d4_ledger(tr: "Traces", funcs: list[dict], runs: list[str], whole_game_ok: bool,
              ledger: str = "phase4_functions.json", verify_key: str = "verify|all",
              verify_rev: str | None = None) -> tuple[bool, str, dict | None]:
    """D4 (P4-decomp.md "Every function done"), the per-function ledger -> (ok, detail, lint).
    whole_game_ok: the whole-game comparisons that verify EntryPoint and the vectors (decision 12;
    phase 4: D2 and D6, phase 5: P1). Writes build/<ledger>."""
    root = recomp_root()
    by_addr = {f["addr"]: f["name"] for f in funcs}
    cov = function_coverage(funcs)
    errs = []
    h, err = contract("handc")
    errs += [err] if h is None else []
    handc = {str(k).upper().zfill(6): v for k, v in (h or {}).get("functions", {}).items()}
    # decisions 7, 8: fragments are done with the C that contains them; never-executed asm may verify
    frags = {str(k).upper().zfill(6): v for k, v in (h or {}).get("fragments", {}).items()}
    asm = {str(a).upper().zfill(6) for a in (h or {}).get("asm", [])}
    # decision 12: EntryPoint and the interrupt vectors are verified by the whole-game comparisons
    whole_game = {str(a).upper().zfill(6) for a in (h or {}).get("whole_game", [])}
    # decision 10: instructions the phase doc lists as unreachable count as covered
    unreachable = unreachable_insns()
    lint, err = contract("lint")
    errs += [err] if lint is None else []
    lint_files = (lint or {}).get("files", {})
    vres: dict[str, dict] = {}
    matched: set[str] = set()
    if handc:
        inputs = tr.out_dir / "inputs"
        for run in runs:
            if not (inputs / f"{run}.input").exists():
                _p, e = export_input(run, inputs)
                errs += [e] if e else []
        verify, err = cached_contract(tr, verify_key, "verify", "--inputs", str(inputs), timeout=6 * 3600,
                                      rev=verify_rev)
        errs += [err] if verify is None else []
        vres = {str(k).upper().zfill(6): v for k, v in (verify or {}).get("functions", {}).items()}
        r = uv_run(ROOT, "tools/cc.py", "--match-recomp", str(root), "--json", timeout=6 * 3600)
        mj = parse_json(r.stdout)
        if mj is None:
            errs.append(f"cc.py --match-recomp failed ({r.returncode}): {(r.stdout + r.stderr)[-160:]}")
        matched = {str(a).upper().zfill(6) for a in (mj or {}).get("matched", [])}
    led, counts = {}, dict.fromkeys(("in_c", "doc", "lint", "matched", "verified", "done"), 0)
    never_matched = 0
    for f in sorted(funcs, key=lambda f: f["addr"] in frags):   # fragments after their parents
        a = f["addr"]
        if a in frags:
            fr = frags[a]
            p = led.get(str(fr.get("parent") or "").upper().zfill(6)) or {}
            done = bool(fr.get("named")) and bool(p.get("done"))
            led[a] = {"name": by_addr[a], "coverage": cov[a], "fragment_of": fr.get("parent"),
                      "named_in_parent": bool(fr.get("named")), "in_c": done, "doc": done, "lint_clean": done,
                      "matched": False, "verify": None, "done": done,
                      "missing": [] if done else ["parent done" if fr.get("named") else "named in its parent's C"],
                      "needs": "parent"}
            for k in ("in_c", "doc", "lint", "verified", "done"):
                counts[k] += done
            continue
        e = handc.get(a) or {}
        in_c = bool(e) and e.get("name") == by_addr[a]
        doc = in_c and bool(e.get("doc"))
        lv = lint_files.get(f"game/c/{a}.c")
        lint_ok = in_c and lv is not None and all(v == 0 for v in lv.values())
        v = vres.get(a) or {}
        uncovered = v.get("uncovered")
        if a in unreachable and uncovered:
            unc = set(v.get("uncovered_pcs") or [])
            ran = sorted(unreachable[a] - unc)
            if ran or not unc:
                errs.append(f"${a}: listed unreachable but executed (or too many uncovered): {ran[:4]}")
            else:
                uncovered -= len(unreachable[a])
        shadow = ((cov[a] != "never" or a in asm) and v.get("calls_checked", 0) >= 1 and v.get("mismatches") == 0
                  and uncovered == 0)
        verified = in_c and (a in matched or shadow or (a in whole_game and whole_game_ok))
        done = in_c and doc and lint_ok and verified
        missing = [k for k, ok in (("c", in_c), ("doc", doc), ("lint", lint_ok), ("verified", verified)) if not ok]
        led[a] = {"name": by_addr[a], "coverage": cov[a], "in_c": in_c, "doc": doc, "lint_clean": lint_ok,
                  "matched": a in matched, "verify": v or None, "done": done, "missing": missing,
                  "needs": "match" if cov[a] == "never" else "match or verify"}
        for k, ok in (("in_c", in_c), ("doc", doc), ("lint", lint_ok), ("matched", a in matched),
                      ("verified", verified), ("done", done)):
            counts[k] += ok
        never_matched += cov[a] == "never" and a in matched
    (ROOT / "build").mkdir(exist_ok=True)
    (ROOT / "build" / ledger).write_text(json.dumps(led, indent=0), encoding="utf-8")
    n_never = sum(c == "never" for c in cov.values())
    mism = sum(1 for v in vres.values() if v.get("mismatches"))
    ok = counts["done"] == len(funcs) and not errs
    detail = (f"{counts['done']}/{len(funcs)} done; in C {counts['in_c']}, documented {counts['doc']}, "
              f"lint-clean {counts['lint']}, verified {counts['verified']} (matched {counts['matched']}, "
              f"never-executed matched {never_matched}/{n_never}), functions with mismatches {mism}"
              + (f"; {errs[0][:160]}" if errs else ""))
    return ok, detail, lint


def phase4(crit, fresh: bool, draft: bool = False) -> None:
    if not kickoff("D0", 4, crit) and not draft:
        return
    root = recomp_root()
    funcs = functions()
    tr = Traces(fresh)
    runs = corpus_runs()

    # D1: the timed runner still equals gpgx, and writes the sync reference + replay log
    bad, refs, stack_low = d1_refs(tr, runs)
    crit("D1", not bad, f"{len(runs) - len(bad)}/{len(runs)} runs equal gpgx with sync.csv + replay.bin"
                        f" (tas stack_low {stack_low})" + (f"; first: {bad[0]}" if bad else ""))

    # D2: the frame-synchronous stepped runner with hand C equals it with all generated code
    bad = sync_traces(tr, "stepped", refs)
    d2_ok = not bad
    crit("D2", not bad, f"{len(runs) - len(bad)}/{len(runs)} corpus runs equal at every sync point"
                        + (f"; first: {bad[0]}" if bad else ""))
    # D6 (reported in its place below) is computed here: decision 12 makes D4 depend on it
    b6, err6 = build_contract("build", "--handc")
    gen6 = (b6 or {}).get("generated_game_functions")
    built6 = b6 is not None and b6.get("ok") is True and gen6 == 0
    bad6 = sync_traces(tr, "handc", refs) if built6 else []
    d6_ok = built6 and not bad6

    # D3: types declared
    sys.path.insert(0, str(ROOT / "tools"))
    import classes  # noqa: E402
    import m68k  # noqa: E402
    class_names = {n.upper() for n, _p in classes.find_classes(m68k.load_rom()).values()}
    with open(ROOT / "build" / "recomp" / "ram_globals.csv", newline="") as f:
        global_names = {r["name"] for r in csv.DictReader(f)}
    types, err = contract("types")
    if types is None:
        crit("D3", False, err)
    else:
        ms = sorted(class_names - {str(s).upper() for s in types.get("structs", [])})
        mg = sorted(global_names - set(types.get("globals", [])))
        crit("D3", not ms and not mg, f"class structs missing {len(ms)}/{len(class_names)}, "
                                      f"globals missing {len(mg)}/{len(global_names)}"
                                      + (f" (first {(ms + mg)[0]})" if ms or mg else ""))

    # D4: every function done (the ledger)
    ok4, detail4, lint = d4_ledger(tr, funcs, runs, d2_ok and d6_ok)
    crit("D4", ok4, detail4)

    # D5: readable
    if lint is None or types is None:
        crit("D5", False, "lint or types contract failed")
    else:
        viol = lint.get("violations", {})
        badr = {k: viol.get(k) for k in LINT_RULES if viol.get(k) != 0}
        fields, unk = types.get("fields", 0), types.get("unk_fields", 0)
        ok = not badr and fields > 0 and unk <= 0.05 * fields
        crit("D5", ok, ("lint clean" if not badr else f"violations {badr}") + f"; unk fields {unk}/{fields} (max 5%)")

    # D6: hand C only (computed after D2)
    crit("D6", d6_ok,
         err6 or (f"generated game functions linked {gen6}" + (f" (first {b6.get('first')})" if gen6 else "")
                  + (f"; {len(runs) - len(bad6)}/{len(runs)} corpus runs equal" if built6 else "; build not ok")
                  + (f"; first: {bad6[0]}" if bad6 else "")))

    ok, detail = reviews(root, len(funcs), 0.05)
    crit("D7", ok, detail)
    uv_doc = root / "docs" / "USER_VERIFIED.md"
    ok = uv_doc.exists() and re.search(rf"^handc-verified: {DATE}", uv_doc.read_text(encoding="utf-8"), re.M)
    crit("D8", bool(ok), "handc-verified line present" if ok else f"no `handc-verified: DATE` in {uv_doc} (ask the user)")


# --- phase 5: port -----------------------------------------------------------------------

# Hardware addresses in the game's own sources (P5-port.md P4): the Z80 area and I/O
# ($A0xxxx-$A1xxxx, TMSS $A14000 included), the VDP and PSG ($C000xx)
HW_ADDR = re.compile(r"\b0x0*(A[01][0-9A-F]{4}|C000[0-1][0-9A-F])(?![0-9A-F])", re.I)
GAME_SRC = ("game/c", "game/include")   # the game's code: the object scan's and P4's scope
P5_IDS = [f"P{i}" for i in range(10)]
PACKAGES: dict[str, tuple[dict | None, str]] = {}   # phase5's package results, by platform
FB_COL = "fb_fnv1a64"   # trace --fb: the runner's own frame hash (FNV-1a 64) of fsync_render's frame
BENCH_GATES = (("clean_build_s", 300.0, "clean build"), ("corpus_check_total_s", 900.0, "full corpus check"))


class Stages:
    """phase.py 5 (and 6, 7) talks as it goes: each stage as it finishes, to stderr and
    build/phaseN.log (LESSONS.md: a silent 3-hour run hid a 1-minute failure)."""

    def __init__(self, phase: int = 5) -> None:
        self.t0 = time.monotonic()
        self.path = ROOT / "build" / f"phase{phase}.log"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(f"phase.py {phase}, {date.today().isoformat()}, game repo {recomp_root()}\n", encoding="utf-8")

    def __call__(self, msg: str) -> None:
        line = f"[{time.monotonic() - self.t0:7.1f}s] {msg}"
        print(line, file=sys.stderr, flush=True)
        with open(self.path, "a", encoding="utf-8") as f:
            f.write(line + "\n")


_SHA: dict[tuple[str, int, int], str] = {}


def file_sha(p: Path) -> str | None:
    """SHA-1 of a file, memoised by path, size and mtime (runner executables are tens of MB)."""
    try:
        st = p.stat()
    except OSError:
        return None
    k = (str(p), st.st_size, st.st_mtime_ns)
    if k not in _SHA:
        import hashlib
        h = hashlib.sha1()
        with open(p, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        _SHA[k] = h.hexdigest()
    return _SHA[k]


def runner_exe(name: str) -> Path:
    """A runner of the game repo's build tree ($XMEN2_BUILD, as its tools/common.py)."""
    b = recomp_root() / (os.environ.get("XMEN2_BUILD") or "build")
    return b / "Release" / f"{name}.exe" if sys.platform == "win32" else b / name


def register_runners() -> dict[str, str]:
    """After a good `xmen2check.py build`: each runner keyed by its build's inputs (tools/build_ids.py),
    so the same sources built in another clone or directory reuse every cached result."""
    import build_ids
    b = recomp_root() / (os.environ.get("XMEN2_BUILD") or "build")
    exes = sorted((b / "Release").glob("*.exe")) if sys.platform == "win32" else \
        [p for p in b.glob("XMen2*") if p.is_file() and os.access(p, os.X_OK)]
    return build_ids.register(recomp_root(), b, exes)


def content_rev(name: str, *reads: Path) -> str | None:
    """Phase 5's cache revision for a trace or verify: the runner executable that produced it, keyed
    by its build's inputs (tools/build_ids.py: the bytes differ by build directory), and the files
    it reads, so a commit that changes no code reruns nothing (LESSONS.md item 4). None (no
    caching) when the runner is missing."""
    import build_ids
    h = build_ids.canonical(runner_exe(name))
    if h is None:
        return None
    parts = [f"{name}:{h}"]
    for p in reads:
        files = sorted(q for q in p.rglob("*") if q.is_file()) if p.is_dir() else [p]
        parts += [f"{q.name}:{file_sha(q)}" for q in files]
    import hashlib
    return "exe:" + hashlib.sha1("|".join(parts).encode()).hexdigest()


def approved(phase: int) -> bool:
    t = (ROOT / "docs" / "phases" / DOCS[phase]).read_text(encoding="utf-8")
    return bool(re.search(rf"^approved: {DATE}", t, re.M)) and "DRAFT" not in t


def bench_gate(root: Path) -> tuple[bool, str]:
    """P0's harness gates, as XMen2Recomp tools/bench.py measured them (docs/bench.json)."""
    p = root / "docs" / "bench.json"
    if not p.exists():
        return False, "no docs/bench.json in the game repo (uv run tools/bench.py there)"
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
    except ValueError as e:
        return False, f"docs/bench.json unreadable: {e}"
    cc = d.get("corpus_check_s") or {}
    vals = {"clean_build_s": d.get("clean_build_s"), "corpus_check_total_s": cc.get("total_s")}
    mode = d.get("corpus_check_mode") or cc.get("mode")
    probs = [f"{what} {vals[k]} s (need < {lim:.0f})" for k, lim, what in BENCH_GATES
             if not isinstance(vals[k], (int, float)) or vals[k] >= lim]
    if d.get("parallel_build_dirs_ok") is not True:
        probs.append("two build dirs at once not shown")
    if mode != "native":
        probs.append(f"corpus check measured with --mode {mode} (P1 traces --mode native)")
    detail = (f"bench {d.get('date')}: clean build {vals['clean_build_s']} s, corpus check "
              f"{vals['corpus_check_total_s']} s ({mode}), parallel build dirs {d.get('parallel_build_dirs_ok')}")
    return not probs, detail + (f"; {'; '.join(probs)}" if probs else "")


def hardware_addresses(root: Path) -> list[str]:
    """file:line of every hardware address in the game's sources, comments not counted."""
    hits = []
    for top in GAME_SRC:
        for p in sorted((root / top).rglob("*")) if (root / top).exists() else []:
            if p.suffix.lower() not in (".c", ".h", ".cpp", ".hpp"):
                continue
            t = p.read_text(encoding="utf-8", errors="replace")
            t = re.sub(r"/\*.*?\*/", lambda m: re.sub(r"[^\n]", " ", m.group(0)), t, flags=re.S)
            for i, line in enumerate(t.splitlines(), 1):
                if HW_ADDR.search(line.split("//", 1)[0]):
                    hits.append(f"{p.relative_to(root).as_posix()}:{i}")
    return hits


def first_object(objects: dict, cat: str) -> str:
    """The first game object (by path) still needing `cat`, with one of its symbols."""
    for path in sorted(objects):
        o = objects[path]
        if path.startswith(GAME_SRC) and o.get(cat):
            syms = (o.get("symbols") or {}).get(cat) or ["?"]
            return f" (first {path}: {syms[0]})"
    return ""


SMOKE_FRAMES = 3000                                        # TAS runner frames the smoke traces play
SMOKE_RUNS = ("tas", "fuzz-01800-s1", "fuzz-01800-s2")     # its verify: a TAS process with two branches


def smoke(tr: "Traces") -> str | None:
    """_smoke without machine slots. Why (2026-12-02, the v1.7.0 gate): phase 7 starts its 76 D1
    reference runs on a thread as the smoke begins; with every job holding a slot (2026-12-01) they
    took all 14 and the smoke waited behind them, passing at 633 s instead of ~90 s: a broken runner
    would have been found ~9 minutes late. Its few runs now go past the pool."""
    _IN_JOB.urgent = True
    try:
        return _smoke(tr)
    finally:
        _IN_JOB.urgent = False


def _smoke(tr: "Traces") -> str | None:
    """The gates' first stage (LESSONS.md harness item 5, fail fast): minutes of what a broken runner,
    engine or harness fails first, so phase.py 5-7 (25-90 min) stop at once with the reason: a
    branched verify process; the native TAS against stepped-gen, plain, at 144 Hz (the present
    path) and with the state probe; the 16:9 view's game rows against the 4:3 view's. Its traces are
    cached like the others. None when it passes, else the first failure."""
    bad, refs, _low = d1_refs(tr, ["tas"], rev=content_rev("XMen2Recomp"))
    if "tas" not in refs:
        return f"no D1 reference for the TAS: {bad[0][:200] if bad else '?'}"
    rx = ("--replay", str(refs["tas"].parent))
    g = tr.plain("tas", "stepped-gen", rx, rev=content_rev("XMen2SteppedGen", refs["tas"]))
    if not g["ok"]:
        return f"stepped-gen TAS: {g['detail'][:200]}"
    rev = content_rev("XMen2Native", refs["tas"])
    inputs = tr.out_dir / "inputs"
    for run in SMOKE_RUNS:
        if not (inputs / f"{run}.input").exists():
            export_input(run, inputs)
    game = recomp_root() / "game"

    def check(name: str) -> str | None:
        if name == "verify":
            v, err = cached_contract(tr, "verify|smoke", "verify", "--inputs", str(inputs), "--runs", ",".join(SMOKE_RUNS),
                                     "--frames", str(SMOKE_FRAMES), "--out", str(tr.out_dir / "verify-smoke"),
                                     rev=content_rev("XMen2Verify", *(inputs / f"{r}.input" for r in SMOKE_RUNS),
                                                     game / "verify"))
            if v is None:
                return f"verify ({', '.join(SMOKE_RUNS)}, {SMOKE_FRAMES} frames): {err[:200]}"
            mism = sorted(a for a, f in (v.get("functions") or {}).items() if f.get("mismatches"))
            return f"verify: functions with mismatches {len(mism)}, first {mism[0]}" if mism else None
        if name == "16:9":   # E5's check, cut: game rows (the state less the picture's) as with 4:3
            inp, err = export_input("tas", tr.out_dir)
            if inp is None:
                return err
            rows = []
            for opts in ("widescreen=0", "widescreen=16:9"):
                out = tr.out_dir / f"smoke-tas-native-{dir_tag(opts)}"
                s, err = tr.trace(out, "--run", "tas", "--input", str(inp), "--mode", "native", *rx,
                                  "--frames", str(SMOKE_FRAMES), "--options", opts, "--game-rows")
                if s is None:
                    return f"native TAS {opts}: {err[:200]}"
                rows.append([r.get("game_crc32") for r in read_rows(out / "game.csv")])
            return None if rows[0] == rows[1] and rows[0] else "native TAS at 16:9: the game rows differ from 4:3"
        extra = {"native": (), "144 Hz": ("--options", "high_fps=144", "--present-log"),
                 "state probe": ("--state-probe", f"{M2_EVERY}:{M2_SPAN}")}[name]
        t = tr.run("tas", "native", SMOKE_FRAMES, (*rx, *extra), ref_sync=Path(g["csv"]), rev=rev)
        if not t["ok"]:
            return f"native TAS {name}: {t['detail'][:200]}"
        s = t.get("stats") or {}
        if any(s.get(k) != 0 for k in COUNTERS):
            return f"native TAS {name}: " + ", ".join(f"{k} {s.get(k)}" for k in COUNTERS)
        if name == "state probe":
            by: dict[tuple[str, str], dict[str, tuple]] = {}
            for r in read_rows(Path(t["csv"]).parent / "probe.csv"):
                by.setdefault((r["at"], r["pass"]), {})[r["sync"]] = tuple(r[c] for c in COMPARED + [FB_COL])
            ats = {a for a, _p in by}
            wrong = next((a for a in sorted(ats, key=int) if not by.get((a, "1")) or by.get((a, "1")) != by.get((a, "2"))), None)
            if not ats or wrong is not None:
                return "native TAS state probe: " + ("no save points" if not ats else f"save point {wrong} differs after the restore")
        return None

    out = pmap(check, ["verify", "native", "144 Hz", "state probe", "16:9"])
    return next((m for m in out if m), None)


def phase5(crit, fresh: bool, draft: bool = False) -> None:
    """P5-port.md. Computed cheapest first, failing fast; reported in table order."""
    say = Stages()
    res: dict[str, tuple[bool, str]] = {}

    def put(cid: str, ok: bool, detail: str) -> None:
        res[cid] = (bool(ok), detail)
        say(f"{verdict(ok, detail)}  {cid} {' '.join(detail.split())[:240]}")

    def report() -> None:
        for cid in P5_IDS:
            ok, detail = res.get(cid, (False, "not measured: an earlier stage failed (see build/phase5.log)"))
            crit(cid, ok, detail)

    root = recomp_root()
    ok_a = approved(5)
    ok_b, bench = bench_gate(root)
    put("P0", ok_a and ok_b, ("criteria approved" if ok_a else
                              f"docs/phases/{DOCS[5]} is a draft: revise it, then ask the user") + f"; {bench}")
    if not ok_a and not draft:
        crit("P0", *res["P0"])
        return

    # the object scan: P3, P4, P6 and half of P5, in minutes
    say("build --native (all runners, then the object scan)")
    b, err = build_contract("build", "--native", timeout=4 * 3600)
    if b is None or b.get("ok") is not True:
        why = err or f"build not ok (log {b.get('log')})"
        for cid in P5_IDS[1:8]:
            put(cid, False, f"native build failed: {why}")
        report()
        return
    objs, tot = b.get("objects") or {}, b.get("totals") or {}
    nfiles = tot.get("files") or {}

    def scan(cat: str) -> tuple[bool, str]:
        n = tot.get(cat)
        return n == 0, f"{cat} symbols in game objects: {n} ({nfiles.get(cat, '?')} files){first_object(objs, cat)}"
    put("P3", *scan("cpu68"))
    hw = hardware_addresses(root)
    ok_bus, d_bus = scan("bus")
    put("P4", ok_bus and not hw, f"{d_bus}; hardware addresses in {'/'.join(GAME_SRC)}: {len(hw)}"
                                 + (f" (first {hw[0]})" if hw else ""))
    ok_ram, d_ram = scan("emu_ram")
    link = b.get("link") or {}
    forbidden = link.get("forbidden")
    cats = link.get("categories") or {}
    put("P6", forbidden == [], f"68000 machine symbols the native executable defines: "
                               f"{len(forbidden) if forbidden is not None else '?'}"
                               + (f" {json.dumps(cats)}" if cats else "")
                               + (f" (first {forbidden[0].get('symbol')} in {forbidden[0].get('object')})"
                                  if forbidden else ""))

    # the smoke stage: minutes of what a broken runner fails first, before the long stages
    tr = Traces(fresh)
    say(f"smoke: verify ({', '.join(SMOKE_RUNS)}, {SMOKE_FRAMES} frames), the native TAS's first {SMOKE_FRAMES} "
        "frames plain, at 144 Hz, with the state probe and at 16:9")
    why = smoke(tr)
    if why:
        for cid in ("P1", "P5", "P7", "P2", "P8", "P9"):
            put(cid, False, f"not measured: the smoke stage failed: {why}")
        report()
        return
    say("smoke: pass")

    # P1: the corpus through the exporter, after a cut TAS run (a broken target fails in a minute)
    runs = corpus_runs()
    say(f"D1 references: {len(runs)} timed runs (cached by the timed runner's hash)")
    bad1, refs, _low = d1_refs(tr, runs, rev=content_rev("XMen2Recomp"))
    if bad1:
        say(f"D1: {len(bad1)} runs without a valid reference, first {bad1[0][:200]}")

    def pair(run: str, frames: int | None = None, extra: tuple[str, ...] = ()) -> tuple[dict, dict]:
        """stepped-gen (the reference rows) and native for one run."""
        rx = ("--replay", str(refs[run].parent), *extra)
        sync = refs[run]
        g = tr.plain(run, "stepped-gen", rx, rev=content_rev("XMen2SteppedGen", sync))
        if not g["ok"]:
            return g, {"ok": False, "detail": f"stepped-gen: {g['detail']}"}
        if extra:   # P7: both sides' rows, compared by the caller
            return g, tr.plain(run, "native", rx, rev=content_rev("XMen2Native", sync))
        n = tr.run(run, "native", frames, rx, ref_sync=Path(g["csv"]), rev=content_rev("XMen2Native", sync))
        return g, n

    def counters_bad(s: dict) -> str:
        return ", ".join(f"{k} {s.get(k)}" for k in COUNTERS if s.get(k) != 0)

    p1_ok, copied = False, {}
    if "tas" not in refs:
        put("P1", False, f"no D1 reference for the TAS: {bad1[0][:200] if bad1 else '?'}")
    else:
        say("P1 smoke: native TAS, first 600 sync points")
        _g, cut = pair("tas", 600)   # (not `smoke`: that is the smoke stage, called above)
        if not cut["ok"] or counters_bad(cut.get("stats") or {}):
            put("P1", False, f"smoke (TAS, 600 sync points): {cut['detail'][:200]} "
                             f"{counters_bad(cut.get('stats') or {})}")
        else:
            say(f"P1: native vs stepped-gen, {len(runs)} runs ({JOBS} at a time, longest first)")

            def one(run: str) -> tuple[str | None, dict]:
                if run not in refs:
                    return f"{run} (no D1 reference)", {}
                g, n = pair(run)
                s = n.get("stats") or {}
                gs = g.get("stats") or {}
                if not n["ok"] or counters_bad(s) or counters_bad(gs):
                    return f"{run} ({n['detail'][:160]}; {counters_bad(s) or counters_bad(gs)})", s
                return None, s
            # the native traces in one trace-group (fuzz runs branch from TAS runs), after the
            # stepped-gen references they are compared with
            have = [r for r in runs if r in refs]
            gs = dict(zip(have, pmap(lambda r: tr.plain(r, "stepped-gen", ("--replay", str(refs[r].parent)),
                                                        rev=content_rev("XMen2SteppedGen", refs[r])), have)))
            tr.prefetch(have, (), lambda r: refs[r].parent, lambda r: content_rev("XMen2Native", refs[r]),
                        ref_of=lambda r: Path(gs[r]["csv"]) if gs[r].get("ok") else None)
            out = pmap(one, runs)
            bad = [m for m, _s in out if m]
            copied = {run: (s.get("exported") or {}).get("copied_bytes") for run, (_m, s) in zip(runs, out)}
            p1_ok = not bad
            put("P1", p1_ok, f"{len(runs) - len(bad)}/{len(runs)} corpus runs equal at every sync point"
                             + (f"; first: {bad[0]}" if bad else ""))
    left = {r: c for r, c in copied.items() if c != 0}
    put("P5", ok_ram and bool(copied) and not left,
        f"{d_ram}; exporter copied bytes from emulated RAM on {len(left) if copied else '?'} runs"
        + (f" (tas {copied.get('tas')})" if copied else " (P1 not run)"))

    # P7: the frame rendered at every TAS sync point, platform renderer vs the engine's VDP
    if "tas" in refs:
        say("P7: framebuffers at every TAS sync point (--fb)")
        g, n = pair("tas", extra=("--fb",))
        if not (g["ok"] and n["ok"]):
            put("P7", False, f"traces: stepped-gen {g['detail'][:80]} / native {n['detail'][:80]}")
        else:
            fg, fn = read_frames(Path(g["csv"]), "sync")[1], read_frames(Path(n["csv"]), "sync")[1]
            first = next((s for s in sorted(fg) if not fg[s].get(FB_COL)
                          or fg[s][FB_COL] != (fn.get(s) or {}).get(FB_COL)), None)
            put("P7", first is None and bool(fg) and len(fn) == len(fg),
                f"{len(fg)} sync points with equal framebuffers" if first is None and len(fn) == len(fg) else
                f"framebuffers differ from sync point {first} ({len(fg)} / {len(fn)} rows)")
    else:
        put("P7", False, "no D1 reference for the TAS")

    # P2, the slowest: phase 4's ledger on these sources (verify cached by its runner and inputs);
    # before the packages, which a code change rarely breaks (newest risk first)
    say("P2: the D4 ledger (verify, cc.py --match-recomp)")
    inputs = tr.out_dir / "inputs"
    for run in runs:   # before hashing them for verify's cache revision
        if not (inputs / f"{run}.input").exists():
            export_input(run, inputs)
    game = root / "game"
    ok2, d2, _lint = d4_ledger(tr, functions(), runs, p1_ok, ledger="phase5_functions.json",
                               verify_key="verify|all|p5",
                               verify_rev=content_rev("XMen2Verify", inputs, game / "verify",
                                                      game / "xmen2.code_addrs.txt", game / "xmen2.functions.csv"))
    put("P2", ok2, d2)

    def package(platform: str) -> tuple[bool, str, dict | None]:
        pk, err = contract("package", "--platform", platform, timeout=3600)
        PACKAGES[platform] = (pk, err)   # phase 6's E6 reads the same packages
        if pk is None:
            return False, err, None
        ok = (pk.get("ok") is True and pk.get("platform") == platform and pk.get("rom_windows") == 0
              and Path(pk.get("zip", "")).is_file())
        return ok, (f"{platform} package {pk.get('zip')}: {len(pk.get('files') or [])} files, "
                    f"ROM windows {pk.get('rom_windows')}"), pk

    # P8: the ROM-free Windows package and the user's word
    say("P8: Windows package")
    ok8, d8, _pk = package("windows")
    uv_doc = root / "docs" / "USER_VERIFIED.md"
    word = uv_doc.exists() and re.search(rf"^port-verified: {DATE}", uv_doc.read_text(encoding="utf-8"), re.M)
    put("P8", ok8 and bool(word),
        d8 + ("; port-verified line present" if word else f"; no `port-verified: DATE` in {uv_doc} (ask the user)"))

    # P9 (R7: Linux at the end): the Linux package, and its native TAS trace equal to the reference
    say("P9: Linux package (WSL)")
    ok9, d9, pk9 = package("linux")
    if ok9:
        lin = Path((pk9 or {}).get("tas_sync") or "")
        g = (tr.plain("tas", "stepped-gen", ("--replay", str(refs["tas"].parent)),
                      rev=content_rev("XMen2SteppedGen", refs["tas"])) if "tas" in refs
             else {"ok": False, "detail": "no D1 reference for the TAS"})
        if not g["ok"] or not lin.is_file():
            ok9, d9 = False, d9 + f"; {'no Linux TAS sync.csv' if not lin.is_file() else g['detail']}"
        else:
            cmp = Traces._compare_sync(read_frames(Path(g["csv"]), "sync")[1], lin, {})
            ok9, d9 = cmp["ok"], d9 + f"; Linux TAS: {cmp['detail']}"
    put("P9", ok9, d9)
    report()


# --- phase 6: enhancements ---------------------------------------------------------------

P6_IDS = [f"E{i}" for i in range(7)]
P6_OPTIONS = ("full_rate_2p", "high_fps", "widescreen")
P6_WS_GAMEPLAY = "16:9-gameplay"   # R8's second mode: a value of widescreen (to 2026-12-22 widescreen_gameplay=1)
P6_ALL_OFF = "full_rate_2p=0,high_fps=0,widescreen=0"
P6_AUTO = ("high_fps", "widescreen",   # default auto (the user, 2026-10-30): the display's; no window: off
           "full_rate_2p")              # (the user, 2026-12-21): on when played; no window: off
E5_MODES = (("presentation", "widescreen=16:9"), ("gameplay", f"widescreen={P6_WS_GAMEPLAY}"))   # R8
E4_RATES = (120, 144)
E4_PROBES = 10                 # latency probes over the TAS's gameplay frames
E4_PROBE_FRAMES = 40           # a probe's flip must change the 60 Hz picture within these frames
E4_RENDER_P99_US = 6900        # one 144 Hz frame: `phase.py timing`'s bound, and E4's with no baseline
SMOKE_X = 3.0                  # E4's smoke: the render p99 at most this times the machine's own (timing_baseline)
# a change here is what `phase.py timing` measures (E4 says when one came after the baseline)
PACING_FILES = ("platform/native/present.cpp", "platform/native/machine.cpp", "platform/native/widescreen.cpp",
                "platform/native/players.cpp", "platform/native/main.cpp", "platform/native/host_sdl.cpp",
                "platform/native/shader.cpp", "platform/native/netplay.cpp", "segagenesisrecomp")
E4_MATCHED = 0.95              # interpolated share of the non-HUD sprites
E4_CTL_FRAMES = 6000           # the --sat-selftest negative control's TAS frames (pres_check, sat_bad)
# the latency search's runs start from TAS state files this far apart (xmen2check.py trace
# --save-states / --load-states); PHASE_E4_STATES=0: every one from power-on (the control)
E4_STATE_EVERY = 600 if os.environ.get("PHASE_E4_STATES", "1") != "0" else 0


def timing_baseline() -> tuple[dict, str]:
    """(this machine's last good `phase.py timing`, or {}; what to say of it)."""
    b = CAPACITY.known("timing") if CAPACITY else {}
    if not b.get("render_us_p99"):
        return {}, "no timing baseline on this machine: `phase.py timing`"
    root, rev = recomp_root(), str(b.get("game_rev") or "")
    said = f"baseline {b['render_us_p99']} us at {rev[:9]}"
    known = bool(rev) and bool(git(root, "rev-parse", "--verify", "--quiet", rev + "^{commit}"))
    since = git(root, "diff", "--name-only", rev, "--", *PACING_FILES).splitlines() if known else []
    if since or not known:
        said += (f"; timing due: {Path(since[0]).name} changed since" if since else "; timing due: its commit isn't here")
    return b, said


def read_rows(p: Path) -> list[dict[str, str]]:
    with open(p, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


# --- pictures only the port makes: the renderer's sprite table, the presentation reference -------
# (the user, 2026-11-19: "do both"). From 2026-10-24 the frames in between moved no sprite
# vertically and the 16:9 view hid no wrapped sprite (the port wrote the sprite table in VRAM, the
# renderer reads y, size and link from the VDP's internal copy), and every check passed: each
# checked intent (planned moves, planned times, counters from RAM), and the only pixel check (--fb)
# compares whole frames with the recomp runners, which have no frames in between, no 16:9 view and
# no players 3-4. Two checks since:
# - sat_bad: a run's renders all saw VRAM's sprite table (machine.cpp sat_check), and some were checked.
# - pres_check: the pictures of three runs (the TAS's frames in between at 144 Hz, the TAS in 16:9,
#   four players in scene 1) equal the game repo's docs/presentation_ref.json, digests per chunk of
#   PRES_CHUNK rows. A change fails until accepted (`phase.py accept-presentation --reason ...`
#   writes the last measured digests into the reference, to commit with the change); an unexpected
#   one (an engine bump, a refactor meant to keep the pixels) is a bug until a frame dump shows
#   otherwise. Windows only (the gate's machine): Linux's compiler could round an interpolation apart.
PRES_REF = "docs/presentation_ref.json"                       # in the game repo
PRES_CAND = ROOT / "build" / "presentation_candidate.json"   # the last measured digests
PRES_CHUNK = 1000
_pres_lock = threading.Lock()


def sat_bad(t: dict) -> str | None:
    """None when a trace's renders all saw VRAM's sprite table and there were some."""
    en = (t.get("stats") or {}).get("enhance") or {}
    n, m = en.get("sat_checks"), en.get("sat_cache_mismatch")
    if not n:
        return "no render checked by sat_check (enhance.sat_checks)"
    return None if m == 0 else f"sat_cache_mismatch {m} of {n} renders"


def pres_lines(t: dict, kind: str) -> list[str] | None:
    """A trace's picture rows: kind 'present' = present.csv as written (every displayed frame, its
    time and hash), 'fb' = sync.csv's sync and fb_fnv1a64 (the whole frames)."""
    if not t.get("ok"):
        return None
    d = Path(t.get("csv") or "").parent
    if kind == "present":
        p = d / "present.csv"
        return p.read_text(encoding="utf-8").splitlines()[1:] if p.is_file() else None
    p = d / "sync.csv"
    rows = read_rows(p) if p.is_file() else []
    return [f"{r['sync']},{(r.get(FB_COL) or '').lower()}" for r in rows] or None


def pres_digest(lines: list[str]) -> dict:
    import hashlib
    chunks = [lines[i:i + PRES_CHUNK] for i in range(0, len(lines), PRES_CHUNK)]
    return {"rows": len(lines), "digest": hashlib.sha1("\n".join(lines).encode()).hexdigest(),
            "chunks": [hashlib.sha1("\n".join(c).encode()).hexdigest()[:16] for c in chunks],
            "chunk_first": [c[0].split(",")[0] for c in chunks]}


def pres_ref() -> dict:
    p = recomp_root() / PRES_REF
    try:
        return json.loads(p.read_text(encoding="utf-8")).get("entries") or {}
    except (OSError, ValueError):
        return {}


def pres_check(name: str, lines: list[str] | None) -> str | None:
    """None when `name`'s picture rows equal the reference's; the digests go to PRES_CAND either way."""
    if not lines:
        return f"{name}: no picture rows"
    d = pres_digest(lines)
    with _pres_lock:
        try:
            cand = json.loads(PRES_CAND.read_text(encoding="utf-8")) if PRES_CAND.is_file() else {}
        except ValueError:
            cand = {}
        cand[name] = {**d, "head": git(recomp_root(), "rev-parse", "HEAD"), "measured": date.today().isoformat()}
        PRES_CAND.write_text(json.dumps(cand, indent=1), encoding="utf-8")
    ref = pres_ref().get(name)
    how = "uv run tools/phase.py accept-presentation --reason '...' if meant (docs/presentation_ref.json)"
    if not ref:
        return f"{name}: not in the game repo's {PRES_REF} ({how})"
    if ref.get("digest") == d["digest"]:
        return None
    i = next((k for k, (a, b) in enumerate(itertools.zip_longest(ref.get("chunks") or [], d["chunks"])) if a != b), 0)
    first = d["chunk_first"][i] if i < len(d["chunk_first"]) else None
    return (f"{name}: pictures differ from the reference from row {i * PRES_CHUNK + 1}"
            + (f" (sync {first})" if first else "") + f", {d['rows']} rows vs {ref.get('rows')}; {how}")


def pres_prefix_differs(name: str, lines: list[str] | None) -> bool:
    """A shorter run (the negative control) differs from the reference's first rows."""
    ref = pres_ref().get(name) or {}
    if not lines or not ref.get("chunks"):
        return False
    full = len(lines) // PRES_CHUNK
    d = pres_digest(lines[:full * PRES_CHUNK])
    return any(a != b for a, b in zip(ref["chunks"][:full], d["chunks"]))


def accept_presentation(reason: str) -> int:
    """The last measured digests (PRES_CAND) into the game repo's reference, each with the reason."""
    if not reason.strip():
        print("accept-presentation needs --reason (why the pictures changed, what was looked at)")
        return 2
    try:
        cand = json.loads(PRES_CAND.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        print(f"no {PRES_CAND}: run the phase (6 or 7) first")
        return 2
    head = git(recomp_root(), "rev-parse", "HEAD")
    stale = [n for n, c in cand.items() if c.get("head") != head]
    if stale:
        print(f"measured on another game repo commit than {head[:10]}: {', '.join(stale)}; run the phase again")
        return 2
    p = recomp_root() / PRES_REF
    try:
        doc = json.loads(p.read_text(encoding="utf-8")) if p.is_file() else {}
    except ValueError:
        doc = {}
    entries = doc.setdefault("entries", {})
    doc["about"] = ("The pictures only the port makes (xmen2disasm tools/phase.py pres_check): phase 6 E4/E5 "
                    "and phase 7 M4 fail when they change. Written by `phase.py accept-presentation`; commit "
                    "it with the change.")
    for n, c in sorted(cand.items()):
        was = entries.get(n, {}).get("digest")
        print(f"{n}: {'unchanged (its record kept)' if was == c['digest'] else 'new' if was is None else 'changed'}"
              f" ({c['rows']} rows)")
        if was != c["digest"]:
            entries[n] = {k: c[k] for k in ("rows", "digest", "chunks", "chunk_first")} | {
                "accepted": date.today().isoformat(), "head": head, "reason": reason.strip()}
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(doc, indent=1) + "\n", encoding="utf-8")
    print(f"wrote {p}")
    return 0


def same_sync(a: Path, b: Path, cols: list[str]) -> str | None:
    """None when two sync.csv files have the same sync points with equal, non-empty `cols`;
    else where they first differ."""
    if not (a.is_file() and b.is_file()):
        return f"no {b if a.is_file() else a}"
    ra, rb = read_frames(a, "sync")[1], read_frames(b, "sync")[1]
    for s in sorted(ra):
        g = rb.get(s)
        if g is None:
            return f"sync point {s} missing"
        bad = [c for c in cols if not ra[s].get(c) or ra[s][c].lower() != (g.get(c) or "").lower()]
        if bad:
            return f"sync point {s} differs ({', '.join(bad)})"
    return None if len(ra) == len(rb) else f"{len(rb)} sync points, {len(ra)} expected"


def first_change(base: list[dict[str, str]], probe: list[dict[str, str]]) -> float | None:
    """The display time of the first frame a probe run (--flip) shows differently from the
    unflipped run on the same present clock (None: no difference in the probe's frames)."""
    for x, y in zip(base, probe):
        if x.get(FB_COL) != y.get(FB_COL):
            return float(y["t_us"])
    return None


def phase6(crit, fresh: bool) -> None:
    """P6-enhance.md, measured as its "The contract" says. E1 is phase 5's whole measurement, so
    it runs first; then the option traces, each criterion on its own (one failing doesn't stop the
    others), in table order."""
    say = Stages(6)
    res: dict[str, tuple[bool, str]] = {}

    def put(cid: str, ok: bool, detail: str) -> None:
        res[cid] = (bool(ok), detail)
        say(f"{verdict(ok, detail)}  {cid} {' '.join(detail.split())[:240]}")

    def report() -> None:
        for cid in P6_IDS:
            ok, detail = res.get(cid, (False, "not measured: an earlier stage failed (see build/phase6.log)"))
            crit(cid, ok, detail)

    ok0 = approved(6)
    put("E0", ok0, "criteria approved" if ok0 else f"docs/phases/{DOCS[6]} is not approved")
    if not ok0:
        return report()

    # E1: phase 5's measurement on these sources (its own log: build/phase5.log)
    say("E1: phase 5's measurement (phase5(), log build/phase5.log)")
    p5: dict[str, tuple[bool, str]] = {}
    phase5(lambda c, ok, d: p5.__setitem__(c, (bool(ok), d)), fresh)
    need = [c for c in P5_IDS if c not in ("P0", "P8")]
    failing = [c for c in need if not p5.get(c, (False, ""))[0]]
    put("E1", not failing, f"phase 5's {'/'.join(need)}: " + (
        "all pass" if not failing else
        f"{len(failing)} failing, first {failing[0]}: {p5.get(failing[0], (False, 'not measured'))[1][:200]}"))

    tr = Traces(fresh)
    runs = corpus_runs()
    bad1, refs, _low = d1_refs(tr, runs, rev=content_rev("XMen2Recomp"))
    if "tas" not in refs:
        for cid in P6_IDS[2:6]:
            put(cid, False, f"no D1 reference for the TAS: {bad1[0][:200] if bad1 else '?'}")
        return report()
    no_ref = [r for r in runs if r not in refs]

    def rx(run: str) -> tuple[str, ...]:
        return ("--replay", str(refs[run].parent))

    def native(run: str, *extra: str, use_cache: bool = True) -> dict:
        """A native trace, not compared (its rows are compared by the caller)."""
        return tr.plain(run, "native", (*rx(run), *extra), rev=content_rev("XMen2Native", refs[run]), use_cache=use_cache)

    def vs_ref(run: str, *extra: str) -> dict:
        """A native trace compared with the reference rows (stepped-gen), as P1."""
        g = tr.plain(run, "stepped-gen", rx(run), rev=content_rev("XMen2SteppedGen", refs[run]))
        if not g["ok"]:
            return {"ok": False, "detail": f"stepped-gen: {g['detail']}"}
        return tr.run(run, "native", None, (*rx(run), *extra), ref_sync=Path(g["csv"]),
                      rev=content_rev("XMen2Native", refs[run]))

    def prefetch(*flags: str, compared: bool = False) -> None:
        """A stage's native traces of every run as one trace-group (fuzz runs branch from TAS runs);
        compared: vs_ref()'s (after the stepped-gen references, cached by their runner's hash)."""
        have = [r for r in runs if r in refs]
        gs = dict(zip(have, pmap(lambda r: tr.plain(r, "stepped-gen", rx(r), rev=content_rev("XMen2SteppedGen", refs[r])),
                                 have))) if compared else {}
        tr.prefetch(have, flags, lambda r: refs[r].parent, lambda r: content_rev("XMen2Native", refs[r]),
                    ref_of=(lambda r: Path(gs[r]["csv"]) if gs[r].get("ok") else None) if compared else None)

    def enh(t: dict) -> dict:
        return (t.get("stats") or {}).get("enhance") or {}

    def present(t: dict) -> list[dict[str, str]]:
        p = Path(t.get("csv") or "").parent / "present.csv"
        return read_rows(p) if t.get("ok") and p.is_file() else []

    def uneven(rows: list[dict[str, str]], hz: int) -> str | None:
        """E4's even frames (the user, 2026-10-30): between consecutive whole frames t0, t1, none
        in between, or n - 1 at t0 + i (t1 - t0) / n (+-1 us), n = round(hz (t1 - t0)). Before, the
        frames in between were an absolute hz clock's ticks: 120 presented 180 a second, bunched."""
        t0, between = None, []
        for r in rows:
            t = float(r["t_us"])
            if r.get("whole") != "1":
                between.append(t)
                continue
            if t0 is not None and between:
                n = max(1, round(hz * (t - t0) / 1e6))
                want = [t0 + i * (t - t0) / n for i in range(1, n)]
                if len(between) != len(want) or any(abs(a - b) > 1.0 for a, b in zip(between, want)):
                    return (f"sync {r['sync']}: {len(between)} frames between at "
                            f"{[round(x - t0) for x in between]} us, want {[round(x - t0) for x in want]}")
            t0, between = t, []
        return None

    def first_bad(out: list[str | None]) -> str:
        bad = [m for m in out if m]
        return (f"{len(runs) - len(bad) - len(no_ref)}/{len(runs)} corpus runs pass"
                + (f"; {len(no_ref)} without a D1 reference" if no_ref else "")
                + (f"; first: {bad[0]}" if bad else ""))

    # E2: the options, their defaults and the settings file; all off explicitly = no options
    say("E2: options --json, and the TAS with every option given off")
    o, err = contract("options")
    opts = (o or {}).get("options") or {}
    if o is None:
        put("E2", False, f"options contract: {err}")
    else:
        # off by default; high_fps and widescreen may be auto (the user, 2026-10-30): the display's,
        # off with no window, which the TAS comparison below shows (no options = all given off)
        wrong = [k for k in P6_OPTIONS
                 if (opts.get(k) or {}).get("default") not in (("0", "auto") if k in P6_AUTO else ("0",))]
        set_to = {k: next((v for v in (opts.get(k) or {}).get("values") or []
                           if v != (opts.get(k) or {}).get("default")), None) for k in P6_OPTIONS}
        if P6_WS_GAMEPLAY not in ((opts.get("widescreen") or {}).get("values") or []):
            wrong.append(f"widescreen has no value {P6_WS_GAMEPLAY}")
        read = o.get("from_settings") or {}
        unread = [k for k in P6_OPTIONS if set_to[k] is None or str(read.get(k)) != str(set_to[k])]
        a, b = native("tas", "--fb"), native("tas", "--fb", "--options", P6_ALL_OFF)
        diff = ((not a["ok"] and f"TAS without options: {a['detail'][:120]}")
                or (not b["ok"] and f"TAS with options off: {b['detail'][:120]}")
                or same_sync(Path(a["csv"]), Path(b["csv"]), COMPARED + [FB_COL]))
        put("E2", not wrong and not unread and not diff,
            (f"options missing or not off by default: {', '.join(wrong)}; " if wrong else f"the {len(P6_OPTIONS)} options, off by default; ")
            + (f"not read from the settings file: {', '.join(unread)}; " if unread else "read from the settings file; ")
            + (f"TAS with every option off: {diff}" if diff else "TAS with every option off: same rows and frames"))
    if o is None or any(k not in opts for k in P6_OPTIONS):
        for cid in ("E3", "E4", "E5"):
            put(cid, False, "the runner has no options yet (E2 first)")
    else:
        # E3: one-player runs unchanged; two-player runs at full rate
        say(f"E3: full_rate_2p off and on, {len(runs)} runs with --fb")

        def e3(run: str) -> str | None:
            if run not in refs:
                return None
            off, on = native(run, "--fb"), native(run, "--fb", "--options", "full_rate_2p=1")
            if not (off["ok"] and on["ok"]):
                return f"{run} ({'off' if not off['ok'] else 'on'}: {(off if not off['ok'] else on)['detail'][:140]})"
            e_off, e_on = enh(off), enh(on)
            if "two_player_frames" not in e_off:
                return f"{run} (no enhance counters)"
            if e_off["two_player_frames"] == 0:
                d = same_sync(Path(off["csv"]), Path(on["csv"]), COMPARED + [FB_COL])
                return f"{run} (one-player run changed: {d})" if d else None
            left = {k: e_on.get(k) for k in ("two_player_step_frames", "frame_tick_waits") if e_on.get(k) != 0}
            return f"{run} (two-player, option on: {left})" if left else None
        prefetch("--fb")
        prefetch("--fb", "--options", "full_rate_2p=1")
        out = pmap(e3, runs)
        put("E3", not any(out) and not no_ref, first_bad(out))

        # E4: presentation only, whole frames on time, interpolation coverage, speed, latency
        say(f"E4: high_fps {'/'.join(map(str, E4_RATES))} on {len(runs)} runs; the TAS frames; latency probes")

        def e4(run: str) -> str | None:
            if run not in refs:
                return None
            for hz in E4_RATES:
                t = vs_ref(run, "--options", f"high_fps={hz}", "--present-log")
                if not t["ok"]:
                    return f"{run} at {hz} Hz ({t['detail'][:160]})"
                rows = present(t)
                bad = "no present.csv" if not rows else uneven(rows, hz)
                if bad:
                    return f"{run} at {hz} Hz, frames not even ({bad})"
                bad = sat_bad(t)
                if bad:
                    return f"{run} at {hz} Hz ({bad})"
            return None
        for hz in E4_RATES:
            prefetch("--options", f"high_fps={hz}", "--present-log", compared=True)
        out = pmap(e4, runs)
        notes, ok4 = [first_bad(out)], not any(out) and not no_ref
        keep = ("--save-states", str(E4_STATE_EVERY)) if E4_STATE_EVERY else ()

        def producer(*flags: str) -> dict:
            """a TAS trace the latency runs start from: its state files (with E4_STATE_EVERY)"""
            t = native("tas", *flags, *keep)
            if keep and t.get("ok") and not (Path(t["csv"]).parent / "states" / "states.json").is_file():
                t = native("tas", *flags, *keep, use_cache=False)   # cached, but its states are gone
            return t

        def loads(t: dict) -> tuple[str, ...]:
            return ("--load-states", str(Path(t["csv"]).parent / "states")) if keep and t.get("ok") else ()
        t0 = time.monotonic()
        import load
        import servicing
        # the render p99 is a timing: measured with the machine's load and Windows' servicing in its window
        with load.Meter() as e4_meter, servicing.Window() as e4_window:
            fb, off_p, on, ctl = pmap(lambda k: (native("tas", "--fb") if k == 0 else producer("--present-log") if k == 1
                                                 else producer("--options", "high_fps=144", "--present-log") if k == 2
                                                 else native("tas", "--options", "high_fps=144", "--present-log", "--frames",
                                                             str(E4_CTL_FRAMES), "--sat-selftest")), [0, 1, 2, 3])
        say(f"E4: the TAS traces (--fb, the present log off and at 144 Hz{', with states' if keep else ''}) "
            f"{time.monotonic() - t0:.0f} s")
        load_off, load_on = loads(off_p), loads(on)
        p_off, p_on = present(off_p), present(on)
        if not (fb["ok"] and p_off and p_on):
            ok4 = False
            notes.append("TAS: " + ("no --fb trace" if not fb["ok"] else "no present.csv (--present-log) "
                                    + ("off" if not p_off else "at 144 Hz")))
        else:
            fbrows = read_frames(Path(fb["csv"]), "sync")[1]
            t_off = {int(r["sync"]): float(r["t_us"]) for r in p_off if r.get("whole") == "1"}
            wrong_fb = next((r["sync"] for r in p_on if r.get("whole") == "1"
                             and r.get(FB_COL, "").lower() != (fbrows.get(int(r["sync"])) or {}).get(FB_COL, "").lower()), None)
            late = next((r["sync"] for r in p_on if r.get("whole") == "1"
                         and abs(t_off.get(int(r["sync"]), -1e18) - float(r["t_us"])) > 1.0), None)
            pr = enh(on).get("present") or {}
            share = pr.get("sprites_matched", 0) / pr["sprites"] if pr.get("sprites") else 0.0
            p99 = pr.get("render_us_p99")
            odd = uneven(p_on, 144)
            # a timing over its bound while other work used the machine (the user, 2026-12-01) or while
            # Windows serviced it (2026-12-21) is not counted (UNCOUNTED): reported, not failed
            # a smoke (2026-12-22): against this machine's own baseline; the strict timing is `phase.py timing`
            base, base_said = timing_baseline()
            p99_max = min(E4_RENDER_P99_US, round(SMOKE_X * base["render_us_p99"])) if base else E4_RENDER_P99_US
            p99_beside = (timing_beside(e4_meter.result, e4_window) if p99 is not None and p99 >= p99_max
                          else ("", ""))
            ok4 &= (wrong_fb is None and late is None and odd is None and share >= E4_MATCHED and p99 is not None
                    and (p99 < p99_max or bool(p99_beside[0])))
            notes.append(("TAS whole frames equal P7's" if wrong_fb is None else f"TAS whole frame of sync {wrong_fb} differs from --fb")
                         + ("; on time" if late is None else f"; whole frame of sync {late} not at the 60 Hz time")
                         + ("; frames even" if odd is None else f"; TAS at 144 Hz, frames not even ({odd})")
                         + f"; {share:.1%} of sprites interpolated (need {E4_MATCHED:.0%}); "
                         + (uncounted(f"render p99 {p99} us (smoke < {p99_max}; {base_said}){p99_beside[1]}") if p99_beside[0]
                            else f"render p99 {p99} us (smoke < {p99_max}; {base_said})"))
            # what the share above can't see (it counts planned moves): the renderer's sprite table at
            # every render, the frames in between against the presentation reference, and the negative
            # control, the bug of 2026-10-24 (--sat-selftest), which both must catch
            sat_on = sat_bad(on)
            ref_on = pres_check("tas-144hz", pres_lines(on, "present"))
            ctl_en = (ctl.get("stats") or {}).get("enhance") or {}
            ctl_bad = (f"its run failed ({(ctl.get('detail') or '')[:100]})" if not ctl.get("ok")
                       else "sat_check saw no mismatch" if not ctl_en.get("sat_cache_mismatch")
                       else None if not pres_ref().get("tas-144hz")   # no reference: ref_on fails already
                       else "its pictures equal the reference's" if not pres_prefix_differs("tas-144hz", pres_lines(ctl, "present"))
                       else None)
            ok4 &= sat_on is None and ref_on is None and ctl_bad is None
            notes.append(("sprite table seen at every render" if sat_on is None else f"TAS at 144 Hz: {sat_on}")
                         + ("; frames in between equal the presentation reference" if ref_on is None else f"; {ref_on}")
                         + ("; negative control caught" if ctl_bad is None else f"; negative control (--sat-selftest): {ctl_bad}"))
            # latency: the C button flipped at 10 gameplay sync points, off and at 144 Hz. Each
            # probe is the first gameplay sync point at or after its evenly spread base point
            # (before the next one) where the flip changes the 60 Hz picture within 40 frames (the
            # user, 2026-10-21: the native TAS keeps pausing, where C shows nothing)
            play = sorted({int(r["sync"]) for r in p_off if r.get("gameplay") == "1"})
            bases = [i * len(play) // E4_PROBES for i in range(E4_PROBES)] if len(play) >= E4_PROBES else []

            def cut(n: int) -> tuple[str, ...]:
                return ("--frames", str(n + E4_PROBE_FRAMES), "--flip", str(n))

            def seen_off(n: int) -> float | None:
                return first_change(p_off, present(native("tas", "--present-log", *cut(n), *load_off)))

            # The search: one run per window, all at once (--flip-scan: each frame's flip from a
            # savestate, its rows those `--flip N --frames N+40` logs from there; --flip-scan-first:
            # the runner stops flipping at the first gameplay frame whose flip shows against its own
            # unflipped rows). The point is still chosen here, against the unflipped present log; a
            # run that stopped on a change this doesn't confirm is resumed after its last flip.
            # (2026-10-22: one TAS replay per candidate took hours where the TAS pauses; 2026-10-24:
            # 512-frame scans took ~13 min, one window's in series; this takes ~5, same points.)
            # The probes found are measured by their own --flip runs below, off and at 144 Hz.
            # Each of these runs starts from the state its TAS trace (off / at 144 Hz) saved last
            # before its first flipped frame (load_off / load_on; 2026-10-25), not from power-on.
            off_fb = {int(r["sync"]): r.get(FB_COL) for r in p_off}

            def scan(span: list[int]) -> tuple[int | None, str | None, int]:
                """The first frame of span whose flip changes the 60 Hz picture within the probe's
                frames, or why the scan run failed; and the last frame the run flipped."""
                t = native("tas", "--present-log", "--frames", str(span[-1] + 1 + E4_PROBE_FRAMES),
                           "--flip-scan", f"{span[0]}:{span[-1] + 1}:{E4_PROBE_FRAMES}", "--flip-scan-first", *load_off)
                f = Path(t.get("csv") or "").parent / "flip_scan.csv"
                if not (t.get("ok") and f.is_file()):
                    return (None, f"the flip scan of {span[0]}-{span[-1]} failed "
                                  f"({(t.get('detail') or 'no flip_scan.csv')[:120]})", span[-1])
                sr = read_rows(f)
                changed = {int(r["flip"]) for r in sr
                           if int(r["sync"]) in off_fb and r.get(FB_COL) != off_fb[int(r["sync"])]}
                return (next((n for n in span if n in changed), None), None,
                        max((int(r["flip"]) for r in sr), default=span[-1]))

            windows = [play[lo:bases[i + 1] if i + 1 < len(bases) else len(play)] for i, lo in enumerate(bases)]
            found: dict[int, int | None] = {}
            why: dict[int, str] = {}
            at = [0] * len(windows)
            t0, rounds = time.monotonic(), 0
            while pending := [i for i in range(len(windows)) if i not in found and at[i] < len(windows[i])]:
                rounds += 1
                spans = [windows[i][at[i]:] for i in pending]
                for i, span, (n, err, last) in zip(pending, spans, pmap(lambda k: scan(spans[k]), list(range(len(spans))))):
                    at[i] += sum(1 for m in span if m <= last)
                    if err or n is not None:
                        found[i] = n
                        why[i] = err or ""
            say(f"E4: the flip scans ({rounds} round{'s' if rounds != 1 else ''}{', from states' if keep else ''}) "
                f"{time.monotonic() - t0:.0f} s")
            probes, unseen = [], []
            for i, w in enumerate(windows):
                (probes.append(found[i]) if found.get(i) is not None else
                 unseen.append(f"syncs {w[0]}-{w[-1]}: " + (why.get(i) or "no flip there changes the 60 Hz picture")))

            def probe(n: int) -> str | None:
                b = native("tas", "--options", "high_fps=144", "--present-log", *cut(n), *load_on)
                ta, tb = seen_off(n), first_change(p_on, present(b))
                if ta is None:
                    return f"sync {n}: the flip scan saw a change its own run (--flip {n}) doesn't show"
                if tb is None:
                    return f"sync {n}: the flip changed nothing on screen at 144 Hz"
                return None if tb <= ta else f"sync {n}: first change at {tb:.0f} us at 144 Hz, {ta:.0f} us off"
            t0 = time.monotonic()
            late_probes = (unseen + [m for m in pmap(probe, probes) if m]) if bases else ["fewer than 10 gameplay sync points"]
            say(f"E4: the probes ({len(probes)}, off and at 144 Hz{', from states' if keep else ''}) {time.monotonic() - t0:.0f} s")
            ok4 &= not late_probes
            notes.append(f"latency: {E4_PROBES - len(late_probes) if bases else 0}/{E4_PROBES} probes no later"
                         + (f"; first: {late_probes[0]}" if late_probes else ""))
        put("E4", ok4, "; ".join(notes))

        # E5: widescreen on every run, in both of R8's modes: the wide columns, sprites, HUD, the
        # screens list; presentation only, the game's state as with widescreen off, and no bar
        # the render camera should have avoided
        say(f"E5: widescreen=16:9 (presentation only) and {P6_WS_GAMEPLAY}, on {len(runs)} runs")
        screens_toml = load_toml(recomp_root() / "game" / "widescreen_screens.toml")
        listed = {k: v for k, v in (screens_toml or {}).items() if isinstance(v, dict)}

        def game_rows(t: dict) -> list[str] | None:
            p = Path(t.get("csv") or "").parent / "game.csv"
            return [r.get("game_crc32", "") for r in read_rows(p)] if t.get("ok") and p.is_file() else None

        def e5(run: str) -> str | None:
            if run not in refs:
                return None
            for name, opts in E5_MODES:
                t = native(run, "--options", opts, *(("--game-rows",) if name == "presentation" else ()))
                if not t["ok"]:
                    return f"{run} {name} ({t['detail'][:160]})"
                ws = enh(t).get("ws")
                if not ws:
                    return f"{run} {name} (no ws counters)"
                keys = ("terrain_errors", "sprites_lost", "hud_misplaced") + (("bars_unneeded",) if name == "presentation" else ())
                bad = {k: ws.get(k) for k in keys if ws.get(k) != 0}
                if ws.get("gameplay_frames") and not ws.get("terrain_checks"):
                    bad["terrain_checks"] = 0
                for sid, mode in (ws.get("screens") or {}).items():
                    entry = listed.get(sid)
                    if not entry or entry.get("mode") != mode or not str(entry.get("why", "")).strip():
                        bad[f"screen {sid}"] = f"{mode}, listed {entry.get('mode') if entry else 'nowhere'}"
                        break
                if name == "presentation" and not bad:
                    off = native(run, "--options", "widescreen=0", "--game-rows")
                    a, b = game_rows(off), game_rows(t)
                    if a is None or b is None:
                        bad["game state"] = "no game.csv" + ("" if off["ok"] else f" (off: {off['detail'][:100]})")
                    elif a != b:
                        k = next((i for i, (x, y) in enumerate(zip(a, b)) if x != y), min(len(a), len(b)))
                        bad["game state"] = f"differs from widescreen off at row {k + 1} of {len(a)}"
                s = sat_bad(t)
                if s:
                    bad["sprite table"] = s
                if bad:
                    return f"{run} {name} ({bad})"
            return None
        if screens_toml is not None:
            for name, opts in E5_MODES:
                prefetch("--options", opts, *(("--game-rows",) if name == "presentation" else ()))
            prefetch("--options", "widescreen=0", "--game-rows")
        out = pmap(e5, runs) if screens_toml is not None else ["no game/widescreen_screens.toml"]
        # the 16:9 picture itself (the counters above come from the game's tables): the TAS's whole
        # frames in the presentation mode against the presentation reference (pres_check)
        ws_t = native("tas", "--options", E5_MODES[0][1], "--fb")
        ref_ws = sat_bad(ws_t) if ws_t.get("ok") else f"the TAS in 16:9 ({(ws_t.get('detail') or '')[:120]})"
        ref_ws = ref_ws or pres_check("tas-16x9", pres_lines(ws_t, "fb"))
        put("E5", not any(out) and not no_ref and ref_ws is None,
            (first_bad(out) if screens_toml is not None else out[0])
            + ("; the TAS's 16:9 pictures equal the presentation reference" if ref_ws is None else f"; {ref_ws}"))

    # E6: the packages phase 5 built, with the options, and the user's word
    notes, ok6 = [], True
    for platform in ("windows", "linux"):
        pk, err = PACKAGES.get(platform, (None, "not built (phase 5 stopped before its packages)"))
        ok = (pk is not None and pk.get("ok") is True and pk.get("rom_windows") == 0
              and all(k in ((pk.get("options") or {}).get("options") or {}) for k in P6_OPTIONS))
        ok6 &= ok
        notes.append(f"{platform}: " + (err[:120] if pk is None else
                                        f"ROM windows {pk.get('rom_windows')}, options "
                                        f"{'listed' if ok else 'missing'}"))
    uv_doc = recomp_root() / "docs" / "USER_VERIFIED.md"
    word = uv_doc.exists() and re.search(rf"^enhancements-verified: {DATE}", uv_doc.read_text(encoding="utf-8"), re.M)
    put("E6", ok6 and bool(word), "; ".join(notes) + ("; enhancements-verified line present" if word else
                                                       f"; no `enhancements-verified: DATE` in {uv_doc} (ask the user)"))
    report()


# --- phase 7: online play and four players ----------------------------------------------

P7_IDS = [f"M{i}" for i in range(7)]
M2_EVERY, M2_SPAN = 300, 60
# the negative control's runs play this many runner frames first, and the whole input only for a section
# they don't catch: a cut run is the whole one's prefix, so the verdict is the same (2026-10-26: every
# section caught by sync point 2,100, the TAS's runs 245 s each whole)
M2_CUT = 3000
SESSION =("--session", "1")
LINKS = {"clean": "latency=0,jitter=0,loss=0,seed=7",
         "mid": "latency=50,jitter=10,loss=2,seed=7",
         "bad": "latency=120,jitter=40,loss=10,seed=7"}
M3_SEALED = "full_rate_2p=1,widescreen=16:9,lives=inf"   # the host's game options (R10)
M3_SEAT_OWN = "high_fps=144,widescreen=0"                 # seat 1's own command line
M3_SEALED_GP = M3_SEALED.replace("16:9", P6_WS_GAMEPLAY)  # R12: with it the host's 16:9 view is sealed too
M3_F10 = "1:600"                                          # R12: seat 1 presses F10 (its own view, from the next screen)
# a host at 6-7 ticks a second from tick 280: it has no pads of its own as far as the guest's correction reaches and
# refuses it, so the guest must wait for them. With the wait off (the control) the correction is lost and the games
# part (2026-12-25: at tick 300, the first press after it)
M3_SLOW = ("scene1.input", ("--scene", "1"), 620, ("--slow", "0:140@280"))
M3_SLOW_OFF = ("--seat-env", "1:XMEN2_RB_RETRY_HOLD=0")
M3_LATE = 0.01            # late frames under `mid`, of a seat's frames
# M5's sessions run the game options a played game has by default (approved by the user 2026-12-21):
# full_rate_2p is `auto`, on in every played game and off headless, so a session with no options
# measured a game no player runs. A session shape runs the options a player's game runs with.
M5_PLAYED = "full_rate_2p=1"
M5_HOST = "players=4," + M5_PLAYED
# sessions at a time: each seat runs in real time, and 11 sessions at once (22 seats and a WSL one) made
# seats late that are on time alone (2026-10-22, w-clone: 38/3510 in the plan, 1-24/3512 alone). With
# the WSL build made before the sessions (2026-10-26), 8 at once (M5: 33 seats) left every `mid` seat
# as late as 4 at once did (at most 0.41% and 0.34%, of 1%): M3 430 -> 206 s, M5 187 -> 141 s
# That 8 is the measured bound. The machine's slots hold it lower on a smaller one: a session takes one
# per seat, as a group (tools/slots.py), so slots/2 two-seat or slots/4 four-seat ones run at once.
SESSION_JOBS = int(os.environ.get("PHASE_SESSION_JOBS") or 8)
LINK_COST = {"clean": 1.0, "mid": 1.03, "bad": 1.45}   # a session's wall time per frame, by link (2026-10-26)
M4_IN_PLAY = 0.50         # each player's in-play share of the gameplay frames
M4_DRAWN = 0.50           # drawn share of a player's in-play frames
M4_OFF_VIEW = 0.01        # outside the view, share of its in-play frames, over the original's (R11 (a))
MUSIC_SONGS = ((0x27,), (0x25,), (0x48, 0x47), (0x64, 0x6C))   # base songs with player parts
TWO_PLAYER_RUN = "scenario-options-menu"   # the corpus's only run with two players alive


def warp_scenes() -> tuple[dict[str, int], dict[str, int]] | None:
    """The stage starts of the game repo's tools/ws_warp.py --all: (WORLDS, LATER)."""
    import ast
    p = recomp_root() / "tools" / "ws_warp.py"
    if not p.is_file():
        return None
    found = {}
    for node in ast.parse(p.read_text(encoding="utf-8")).body:
        if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name) and node.targets[0].id in ("WORLDS", "LATER"):
            found[node.targets[0].id] = ast.literal_eval(node.value)
    return (found["WORLDS"], found["LATER"]) if len(found) == 2 else None


def read_digests(p: Path) -> dict[int, str]:
    return {int(r["sync"]): r["digest"].lower() for r in read_rows(p)} if p.is_file() else {}


def same_digests(want: Path, got: Path) -> str | None:
    """None when two digest.csv files have the same sync points and digests; else the first desync."""
    a, b = read_digests(want), read_digests(got)
    if not a:
        return f"no digests in {want}"
    for s in sorted(a):
        if b.get(s) != a[s]:
            return f"desync at sync point {s}" if s in b else f"sync point {s} missing"
    return None if len(a) == len(b) else f"{len(b)} sync points, {len(a)} expected"


def pads_kept(inp: Path, keep: int, out: Path) -> Path:
    """The input with every pad column after the first `keep` emptied (M4's silent check)."""
    lines = []
    for line in inp.read_text(encoding="utf-8").splitlines():
        parts = line.split()
        if parts and parts[0].upper() == "PADS":
            parts = parts[:1] + [p if i < keep else "0" for i, p in enumerate(parts[1:])]
            line = " ".join(parts)
        lines.append(line)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    return out


def input_cut(inp: Path, frames: int, out: Path) -> Path:
    """The input's first `frames` frames (its WAITs' sum cut there)."""
    lines, left = [], frames
    for line in inp.read_text(encoding="utf-8").splitlines():
        parts = line.split()
        if parts and parts[0].upper() == "WAIT":
            n = min(left, int(parts[1], 0))
            if n <= 0:
                break
            left -= n
            line = f"WAIT {n}"
        lines.append(line)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    return out


def phase7(crit, fresh: bool) -> None:
    """P7-multiplayer.md, measured as its "The contract" says. The new work's criteria first (M2-M5,
    each on its own), then M1 (phase 6's whole measurement, the long one that passes), then M6
    (which reads the packages phase 5 builds inside M1). Reported in table order."""
    say = Stages(7)
    res: dict[str, tuple[bool, str]] = {}

    def put(cid: str, ok: bool, detail: str) -> None:
        res[cid] = (bool(ok), detail)
        say(f"{verdict(ok, detail)}  {cid} {' '.join(detail.split())[:240]}")

    def report() -> None:
        for cid in P7_IDS:
            ok, detail = res.get(cid, (False, "not measured: an earlier stage failed (see build/phase7.log)"))
            crit(cid, ok, detail)

    ok0 = approved(7)
    put("M0", ok0, "criteria approved" if ok0 else f"docs/phases/{DOCS[7]} is not approved")
    if not ok0:
        return report()

    # build first: M2-M5 run the snapshot's runners before M1's phase 5 builds them (2026-10-22: they
    # measured the previous build's runner, which had no `players` option)
    say("build --native (the runners M2-M5 trace)")
    b, err = build_contract("build", "--native", timeout=4 * 3600)
    if b is None or b.get("ok") is not True:
        why = err or f"build not ok (log {b.get('log')})"
        for cid in P7_IDS[1:]:
            put(cid, False, f"native build failed: {why}")
        return report()

    tr = Traces(fresh)
    runs = corpus_runs()
    # beside the smoke stage: the other runs' D1 references (when the timed runner changed, ~4 min
    # after the smoke's TAS one), and the WSL build om-linux and M1's P9 use, so that no session
    # waits on it or plays beside it (2026-10-26: om-linux built it for 113 s beside three sessions)
    d1_rev = content_rev("XMen2Recomp")
    early_out: dict[str, tuple] = {}
    early = {"d1": threading.Thread(target=d1_refs, args=(tr, [r for r in runs if r != "tas"], d1_rev)),
             "wsl": threading.Thread(target=lambda: early_out.update(wsl=contract("native-build", "--wsl", timeout=3600)))}
    for t in early.values():
        t.start()
    say(f"smoke: as phase 5's (the native TAS's first {SMOKE_FRAMES} frames four ways, a branched verify)")
    why = smoke(tr)   # phase 5's, inside M1, then finds its traces cached
    early["d1"].join()
    if why:
        early["wsl"].join()
        for cid in P7_IDS[1:]:
            put(cid, False, f"not measured: the smoke stage failed: {why}")
        return report()
    say("smoke: pass")
    root = recomp_root()
    bad1, refs, _low = d1_refs(tr, runs, rev=d1_rev)
    no_ref = [r for r in runs if r not in refs]
    scenes = warp_scenes()
    mp_dir = root / "game" / "mp_inputs"

    def native(run: str, *extra: str) -> dict:
        """A corpus run's native trace under its D1 replay input (the traced machine)."""
        return tr.plain(run, "native", ("--replay", str(refs[run].parent), *extra),
                        rev=content_rev("XMen2Native", refs[run]))

    def played(name: str, inp: Path, *extra: str) -> dict:
        """A native trace of an input file by runner frame (no --replay), as a seat plays it."""
        return tr.plain(name, "native", extra, rev=content_rev("XMen2Native", inp), input_path=inp)

    def mp(t: dict) -> dict:
        return (t.get("stats") or {}).get("mp") or {}

    def probe_check(t: dict) -> str | None:
        """--state-probe's own outputs: pass 1 = pass 2 at every save point, the snapshot saved after a
        restore = the one restored, and a save point every M2_EVERY sync points."""
        out = Path(t.get("csv") or "").parent
        rows, snaps = out / "probe.csv", out / "probe_snap.csv"
        if not (rows.is_file() and snaps.is_file()):
            return f"no {rows.name} / {snaps.name}"
        by: dict[tuple[str, str], dict[str, dict[str, str]]] = {}
        for r in read_rows(rows):
            by.setdefault((r["at"], r["pass"]), {})[r["sync"]] = r
        ats = sorted({a for a, _p in by}, key=int)
        for a in ats:
            p1, p2 = by.get((a, "1"), {}), by.get((a, "2"), {})
            if not p1 or set(p1) != set(p2):
                return f"save point {a}: passes have {len(p1)} / {len(p2)} sync points"
            for s in sorted(p1, key=int):
                bad = [c for c in COMPARED + [FB_COL] if (p1[s].get(c) or "").lower() != (p2[s].get(c) or "").lower()
                       or not p1[s].get(c)]
                if bad:
                    return f"save point {a}: sync {s} differs after the restore ({', '.join(bad)})"
        n = (t.get("stats") or {}).get("sync_points") or 0
        need = len([k for k in range(M2_EVERY, n, M2_EVERY) if k + M2_SPAN <= n])
        if len(ats) < need:
            return f"{len(ats)} save points, {need} expected"
        sn = read_rows(snaps)
        wrong = next((r["at"] for r in sn if not r.get("saved_sha1") or r["saved_sha1"] != r.get("resaved_sha1")), None)
        if not sn or wrong is not None:
            return "no snapshot hashes" if not sn else f"save point {wrong}: the snapshot saved after the restore differs"
        return None

    # M2: savestates on every corpus run; the negative control per section
    say(f"M2: --state-probe {M2_EVERY}:{M2_SPAN} on {len(runs)} runs; the negative control")
    state_sections: dict[str, list[str]] = {}

    def m2(run: str) -> str | None:
        if run not in refs:
            return None
        a, b = native(run, "--fb"), native(run, "--fb", "--state-probe", f"{M2_EVERY}:{M2_SPAN}")
        if not (a["ok"] and b["ok"]):
            return f"{run} ({(a if not a['ok'] else b)['detail'][:160]})"
        state_sections[run] = ((b.get("stats") or {}).get("state") or {}).get("sections") or []
        if not state_sections[run]:
            return f"{run} (the trace reports no state sections)"
        d = same_sync(Path(a["csv"]), Path(b["csv"]), COMPARED + [FB_COL]) or probe_check(b)
        return f"{run} ({d})" if d else None
    have = [r for r in runs if r in refs]
    for flags in (("--fb",), ("--fb", "--state-probe", f"{M2_EVERY}:{M2_SPAN}")):   # one trace-group each
        tr.prefetch(have, flags, lambda r: refs[r].parent, lambda r: content_rev("XMen2Native", refs[r]))
    out2 = pmap(m2, runs)
    bad2 = [m for m in out2 if m]
    notes2 = [f"{len(runs) - len(bad2) - len(no_ref)}/{len(runs)} corpus runs restore exactly"
              + (f"; {len(no_ref)} without a D1 reference" if no_ref else "") + (f"; first: {bad2[0]}" if bad2 else "")]
    ok2 = not bad2 and not no_ref and bool(refs)
    tas_in, err_in = export_input("tas", tr.out_dir)
    sections = state_sections.get("tas") or []
    if tas_in is None or not sections:
        ok2 = False
        notes2.append("negative control: " + (err_in[:120] if tas_in is None else "no sections from the TAS's probe"))
    else:
        ctl = [("tas-session", tas_in, ("--options", "widescreen=16:9"))]
        s1 = mp_dir / "scene1.input"
        o, _e = contract("options")
        if "players" in ((o or {}).get("options") or {}) and s1.is_file():
            ctl.append(("mp-scene1", s1, ("--scene", "1", "--options", "players=4")))
        probe = ("--state-probe", f"{M2_EVERY}:{M2_SPAN}", "--fb")
        ctl.reverse()   # the short input first: a section it catches never plays the TAS

        def bad_run(t: dict) -> str | None:
            return t["detail"][:100] if not t["ok"] else probe_check(t)

        def control(secs: list[str], cut: tuple[str, ...]) -> tuple[str | None, list[str]]:
            """-> (the baseline's failure, the sections not caught): every control run cut to `cut`'s
            frames (or whole), after the same runs without --state-skip pass."""
            base = pmap(lambda k: bad_run(played(ctl[k][0], ctl[k][1], *SESSION, *ctl[k][2], *probe, *cut)),
                        list(range(len(ctl))))
            base_bad = next((f"{ctl[k][0]}: {b}" for k, b in enumerate(base) if b), None)
            if base_bad:
                return base_bad, secs

            def caught(sec: str) -> str | None:
                for n, i, x in ctl:
                    if bad_run(played(n, i, *SESSION, *x, *probe, "--state-skip", sec, *cut)):
                        return None
                return sec
            return None, [s for s in pmap(caught, secs) if s]
        base_bad, left = control(sections, ("--frames", str(M2_CUT)))
        missed = left
        if not base_bad and left:
            base_bad, missed = control(left, ())
        if base_bad:
            ok2 = False
            notes2.append(f"negative control: its baseline fails ({base_bad})")
        else:
            ok2 &= not missed
            notes2.append(f"negative control: {len(sections) - len(missed)}/{len(sections)} sections caught when left out"
                          + (f" ({len(left)} on the whole input)" if left else "")
                          + (f"; not caught: {', '.join(missed)}" if missed else ""))
    put("M2", ok2, "; ".join(notes2))

    # sessions (M3, M5): N seats over loopback against the offline session-machine trace
    off_locks: dict[str, threading.Lock] = {}

    def offline(inp: Path, host_opts: str = "", scene: tuple[str, ...] = ()) -> dict:
        """A session's offline reference: the session-machine trace of its input and game options."""
        opts = ("--options", host_opts) if host_opts else ()
        off_name = f"np-offline-{inp.stem}" + (f"-{dir_tag(host_opts)}" if host_opts else "")
        with tr.lock:
            lk = off_locks.setdefault(off_name, threading.Lock())
        with lk:   # shared by the sessions of one input, which run in parallel: one trace, then cache hits
            return played(off_name, inp, *SESSION, "--digest", *scene, *opts)

    def session(name: str, seats: int, inp: Path, link: str, host_opts: str = "", scene: tuple[str, ...] = (),
                extra: tuple[str, ...] = (), transport: str = "lan", cache: bool = True) -> dict:
        """-> {"err"} or {"seats", "offline", "data"}: every seat checked against the offline run."""
        opts = ("--options", host_opts) if host_opts else ()
        off = offline(inp, host_opts, scene)
        if not off["ok"]:
            return {"err": f"offline trace: {off['detail'][:140]}"}
        out = tr.out_dir / f"np-{name}"
        args = ("netplay", "--seats", str(seats), "--input", str(inp), *SESSION, *scene, *opts, *extra,
                "--link", LINKS[link], "--transport", transport, "--out", str(out))
        rev = content_rev("XMen2Native", inp) if cache else None
        with tr.lock:
            hit = tr.cache.get("|".join(args))
        if rev and hit and hit.get("rev") == rev:
            data, err = hit["data"], ""
        else:
            # the session's seats start together and wait for each other, so they take their machine
            # slots as one group (tools/slots.py, 2026-12-02): one slot per seat, never half of them
            # while another session holds the rest. run_plan's pmap holds none for this job (own_slots)
            # (a session started inside a job that holds a slot takes none: a group asked for while
            # holding a slot may wait for itself)
            import slots
            nested = getattr(_IN_JOB, "on", False) or getattr(_IN_JOB, "urgent", False)
            with (contextlib.nullcontext() if nested else slots.slot(n=seats, gb=job_gb("netplay"), log=lambda m: print(m, flush=True))):
                data, err = contract(*args, timeout=3600)
            if data is not None and rev and not judge_waits(data.get("seats") or [])[0]:   # a slow wait is measured again
                with tr.lock:
                    tr.cache["|".join(args)] = {"data": data, "rev": rev}
                    tr.save()
        if data is None:
            return {"err": err}
        st = data.get("seats") or []
        if len(st) != seats:
            return {"err": f"{len(st)} seats reported, {seats} asked"}
        offd = Path(off["csv"]).parent / "digest.csv"
        for s in st:
            if s.get("exit") != 0:
                return {"err": f"seat {s.get('seat')} exited {s.get('exit')}"}
            d = same_digests(offd, Path(s.get("digest_csv") or ""))
            if d:
                return {"err": f"seat {s.get('seat')} ({s.get('os')}): {d}"}
        host = next((s for s in st if s.get("seat") == 0), st[0])
        d = same_sync(Path(off["csv"]), Path(host.get("sync_csv") or ""), COMPARED)
        if d:
            return {"err": f"host rows: {d}"}
        slow, shared, even = judge_waits(st)   # last: a desync is the bigger news
        if slow and not shared:
            return {"err": f"after a correction {slow}", "seats": st}
        return {"seats": st, "data": data, "waits_shared": slow, "waits_even": even}

    def run_plan(plan: list[tuple[str, tuple, dict]]) -> list[tuple[str, dict]]:
        """The sessions of a plan in parallel (by index: pmap's items must be hashable), after all of
        their offline references: an offline trace runs unpaced, and one running beside a session's
        real-time seats made them late (2026-10-22: om-sealed seat 1 88/8349 late in the plan, 1/8346
        alone). Longest first (its offline run's sync points, by the link's pace), so the plan isn't
        left waiting on one long session started last (2026-10-26: M3's 254 s om-linux started 254 s in)."""
        offs = pmap(lambda i: offline(plan[i][1][2], plan[i][2].get("host_opts", ""), plan[i][2].get("scene", ())),
                    list(range(len(plan))))
        cost = [((o.get("stats") or {}).get("sync_points") or 0) * LINK_COST.get(plan[i][1][3], 1.0)
                for i, o in enumerate(offs)]
        return pmap(lambda i: (plan[i][0], session(*plan[i][1], **plan[i][2])), list(range(len(plan))),
                    jobs=SESSION_JOBS, cost_of=lambda i: cost[i], own_slots=True)

    def sessions_result(results: list[tuple[str, dict]]) -> tuple[list[str], int]:
        bad = [f"{n} ({r['err']})" for n, r in results if "err" in r]
        return bad, len(results) - len(bad)

    om_in, err_om = export_input(TWO_PLAYER_RUN, tr.out_dir)
    worlds = (scenes or ({}, {}))[0]

    early["wsl"].join()
    wsl, wsl_err = early_out.get("wsl") or (None, "not run")
    if wsl is None or wsl.get("ok") is not True:   # om-linux's own build then tries again and reports it
        say(f"the WSL build (started beside the smoke stage) failed: {(wsl_err or str(wsl))[:200]}")

    # M3: two players online
    say("M3: two-seat sessions (link profiles, world stage inputs, sealed options, Windows against Linux)")
    if om_in is None:
        put("M3", False, f"no {TWO_PLAYER_RUN} input: {err_om[:160]}")
    else:
        plan3: list[tuple[str, tuple, dict]] = [(f"om-{lk}", (f"om-{lk}", 2, om_in, lk), {}) for lk in ("clean", "mid", "bad")]
        missing3 = [] if scenes else ["no tools/ws_warp.py WORLDS/LATER in the game repo"]
        for w, n in worlds.items():
            f = mp_dir / f"scene{n}.input"
            if not f.is_file():
                missing3.append(f.name)
                continue
            plan3.append((f"w-{w}", (f"w-{w}", 2, f, "mid"), {"scene": ("--scene", str(n))}))
        plan3.append(("om-sealed", ("om-sealed", 2, om_in, "mid"),
                      {"host_opts": M3_SEALED, "extra": ("--seat-options", f"1:{M3_SEAT_OWN}")}))
        plan3.append(("om-sealed-gp", ("om-sealed-gp", 2, om_in, "mid"),
                      {"host_opts": M3_SEALED_GP, "extra": ("--seat-options", f"1:{M3_SEAT_OWN}")}))
        plan3.append(("om-f10", ("om-f10", 2, om_in, "bad"),
                      {"host_opts": "widescreen=16:9", "extra": ("--seat-f10", M3_F10)}))
        slow_in, slow_scene, slow_frames, slow = M3_SLOW
        if (mp_dir / slow_in).is_file():
            f = input_cut(mp_dir / slow_in, slow_frames, tr.out_dir / f"{Path(slow_in).stem}-cut{slow_frames}.input")
            plan3.append(("slow-host", ("slow-host", 2, f, "clean"), {"scene": slow_scene, "extra": slow}))
            plan3.append(("slow-host-control", ("slow-host-control", 2, f, "clean"),
                          {"scene": slow_scene, "extra": (*slow, *M3_SLOW_OFF)}))
        plan3.append(("om-linux", ("om-linux", 2, om_in, "mid"), {"extra": ("--linux-seats", "1"), "cache": False}))
        import load
        import servicing
        # late frames are a timing: measured with the load (a slot per seat) and Windows' servicing
        with load.Meter() as m3_meter, servicing.Window() as m3_window:
            out3 = run_plan(plan3)
        slow_ctl = dict(out3).get("slow-host-control")
        out3 = [(n, r) for n, r in out3 if n != "slow-host-control"]
        bad3, good3 = sessions_result(out3)
        notes3 = [f"{good3}/{len(out3)} sessions with 0 desyncs and the offline rows"]
        slow_bad = None
        if slow_ctl is not None:
            if "desync at" not in slow_ctl.get("err", ""):
                slow_bad = f"the slow host's control was not caught ({slow_ctl.get('err') or 'its seats are equal'})"
            elif not any(s.get("holds") for s in dict(out3)["slow-host"].get("seats", [])):
                slow_bad = "slow-host: no correction was refused and waited for, so it proves nothing"
            notes3.append(slow_bad or "the slow host's control caught")
        if missing3:
            notes3.append(f"stage inputs missing: {', '.join(missing3[:4])}")
        # every session but om-clean has latency; every one but om-clean, om-bad and om-f10 is under `mid`
        rolled = sum(s.get("rollbacks") or 0 for n, r in out3 if "seats" in r and n != "om-clean" for s in r["seats"])
        late = [f"{n} seat {s.get('seat')}: {s.get('late_frames')}/{s.get('frames')}"
                for n, r in out3 if "seats" in r and n not in ("om-clean", "om-bad", "om-f10", "slow-host") for s in r["seats"]
                if not s.get("frames") or (s.get("late_frames") or 0) > M3_LATE * s["frames"]]
        seal_bad = []
        # R10, R12: the host's game options on every seat; high_fps each seat's own, and the 16:9 view
        # too unless it is 16:9-gameplay: om-sealed's seat 1 keeps its 4:3, om-f10's seat 1 starts in
        # its own 4:3 (the default) and its F10 turns 16:9 on (om-sealed shows the host's isn't taken)
        for name, host, ws_own in (("om-sealed", M3_SEALED, ("16:9", "0")),
                                   ("om-sealed-gp", M3_SEALED_GP, (P6_WS_GAMEPLAY, P6_WS_GAMEPLAY)),
                                   ("om-f10", "widescreen=16:9", ("16:9", "16:9"))):
            sealed = dict(out3).get(name) or {}
            if "seats" not in sealed:
                continue
            want = {k: v for k, v in (kv.split("=", 1) for kv in host.split(",")) if k != "widescreen"}
            for s in sealed["seats"]:
                eff = s.get("options") or {}
                seat = s.get("seat")
                seal_bad += [f"{name} seat {seat} {k}={eff.get(k)}" for k, v in want.items() if str(eff.get(k)) != v]
                own = "144" if seat == 1 and name != "om-f10" else "0"
                if str(eff.get("high_fps")) != own:
                    seal_bad.append(f"{name} seat {seat} high_fps={eff.get('high_fps')} (its own is {own})")
                ws = ws_own[1 if seat == 1 else 0]
                if str(eff.get("widescreen")) != ws:
                    seal_bad.append(f"{name} seat {seat} widescreen={eff.get('widescreen')} (want {ws})")
        notes3.append(longest_hold(out3))
        waits3, waits3_notes = shared_waits(out3, m3_meter.result)
        notes3 += waits3_notes
        notes3.append(f"rollbacks under latency {rolled}" + (f"; late frames over {M3_LATE:.0%}: {late[0]}" if late else ""))
        # the user (2026-12-01): late frames measured while other work used the machine are reported,
        # not failed (v1.4.0's M3: 51/3,559 late under another project's load, <= 11 alone); so are
        # late frames while Windows serviced the machine (2026-12-21; UNCOUNTED)
        late_beside = timing_beside(m3_meter.result, m3_window) if late else ("", "")
        late_loaded = bool(late_beside[0])
        if late_loaded:
            notes3.append(uncounted(f"late frames{late_beside[1]}"))
        if seal_bad:
            notes3.append(f"options not sealed: {', '.join(seal_bad[:3])}")
        if bad3:
            notes3.append(f"first: {bad3[0]}")
        put("M3", not bad3 and not waits3 and not missing3 and not slow_bad and rolled > 0 and (not late or bool(late_loaded)) and not seal_bad,
            "; ".join(notes3))

    # M4: four players on one machine
    say("M4: the stage inputs with players 4 and 3; music; players 2 = the original")
    o, err_o = contract("options")
    if o is None or "players" not in ((o or {}).get("options") or {}):
        put("M4", False, f"options contract: {err_o[:160]}" if o is None else "the runner has no `players` option yet")
    elif not scenes:
        put("M4", False, "no tools/ws_warp.py WORLDS/LATER in the game repo (the stage starts)")
    else:
        files = [("boot", mp_dir / "boot.input", ())] + [
            (f"scene{n}", mp_dir / f"scene{n}.input", ("--scene", str(n))) for n in sorted({**scenes[0], **scenes[1]}.values())]
        missing4 = [f.name for _n, f, _s in files if not f.is_file()]

        def stage_run(item: tuple[str, Path, tuple[str, ...], int]) -> tuple[str | None, dict]:
            name, f, sc, players = item
            t = played(f"mp-{name}-p{players}", f, *SESSION, *sc, "--options", f"players={players}")
            if not t["ok"]:
                return f"{name} players {players} ({t['detail'][:140]})", {}
            c = mp(t)
            if "in_play" not in c or "hud_panels" not in c or "hud_tiles_wrong_at" not in c:
                return f"{name} players {players} (no mp counters, or no hud_missing_at / hud_panels / hud_tiles_wrong_at)", {}
            s = sat_bad(t)   # players.cpp ends the hardware's chain at slot 80 in the sprite table
            if s:
                return f"{name} players {players} ({s})", {}
            return None, c

        def m4(name: str, players: int, c: dict, c2: dict) -> str | None:
            """M4's bounds for a players 3-4 run `c`, with R11's (a) and (b) against the players 2 run
            `c2` of the same input."""
            gp = c.get("gameplay_frames") or 0
            l4 = lambda d, k: d.get(k) or [0] * 4  # noqa: E731
            # R11 (a): the larger of players 1-2's off-view shares in the players 2 run, plus 1%
            allow = max((l4(c2, "off_view")[i] / l4(c2, "in_play")[i]) if l4(c2, "in_play")[i] else 0.0
                        for i in range(2)) + M4_OFF_VIEW
            probs = []
            for i in range(players):
                ip = l4(c, "in_play")[i]
                if gp == 0 or ip < M4_IN_PLAY * gp:
                    probs.append(f"player {i + 1} in play {ip}/{gp}")
                    continue
                if l4(c, "drawn")[i] < M4_DRAWN * ip:
                    probs.append(f"player {i + 1} drawn {l4(c, 'drawn')[i]}/{ip}")
                if l4(c, "off_view")[i] > allow * ip:
                    probs.append(f"player {i + 1} off view {l4(c, 'off_view')[i]}/{ip} (allowed {allow:.1%})")
            # R11 (b): a missing panel counts only where the players 2 run draws that player's panel at
            # that frame, and not on the first frame of a stretch in play; players 3-4 have no panel in
            # the original, so theirs count wherever they miss (join frames aside)
            drawn: dict[int, list[tuple[int, int]]] = {}
            for p, a, b in c2.get("hud_panels") or []:
                drawn.setdefault(p, []).append((a, b))
            hud = [(fr, p) for fr, p, join in c.get("hud_missing_at") or []
                   if not join and (p > 2 or any(a <= fr <= b for a, b in drawn.get(p, ())))]
            if c.get("hud_lists_full") or c2.get("hud_lists_full"):
                probs.append("hud_missing_at / hud_panels / hud_tiles_wrong_at full (the runner's list cap)")
            if hud:
                probs.append(f"hud missing {len(hud)} (first: frame {hud[0][0]}, player {hud[0][1]})")
            # a player 1-2's panel drawn from tiles that aren't its panel (2026-10-27: player 2 joining
            # after a player 3-4 kept the "press start" tiles), a join's frames aside, in both runs
            tiles = [(fr, p, n) for n, d in ((players, c), (2, c2))
                     for fr, p, join in d.get("hud_tiles_wrong_at") or [] if not join]
            if tiles:
                probs.append(f"hud tiles wrong {len(tiles)} (first: frame {tiles[0][0]}, player {tiles[0][1]}, players {tiles[0][2]})")
            if c.get("sprites_dropped") != 0:
                probs.append(f"sprites_dropped {c.get('sprites_dropped')}")
            return f"{name} players {players} ({'; '.join(probs[:3])})" if probs else None
        items = [(n, f, s, p) for n, f, s in files if f.is_file() for p in (4, 3)]
        refs2 = [(n, f, s, 2) for n, f, s in files if f.is_file()]   # R11's references
        ran = pmap(stage_run, items + refs2)
        by2 = dict(zip((n for n, _f, _s, _p in refs2), ran[len(items):]))
        out4 = []
        for (n, _f, _s, p), (err, c) in zip(items, ran[:len(items)]):
            err2, c2 = by2[n]
            out4.append((err or (err2 and f"{err2} (R11's reference)") or m4(n, p, c, c2), c))
        bad4 = [m for m, _c in out4 if m]
        # music: the second machine on the songs with parts (players 4 runs), silent without players 3 and 4
        reached: set[int] = set()
        music_bad, silent_todo = [], []
        for (n, f, s, p), (_m, c) in zip(items, out4):
            if p != 4 or not c:
                continue
            songs = {int(str(k).lstrip("$"), 16): v for k, v in ((c.get("snd2") or {}).get("songs") or {}).items()}
            for sid, v in songs.items():
                if (v or {}).get("base_keyons") != 0:
                    music_bad.append(f"{n}: song ${sid:02X} base key-ons {(v or {}).get('base_keyons')}")
            hit = [sid for group in MUSIC_SONGS for sid in group if sid in songs]
            for sid in hit:
                if not (songs[sid] or {}).get("part_keyons"):
                    music_bad.append(f"{n}: song ${sid:02X} no part key-ons")
            reached |= set(hit)
            if hit:
                silent_todo.append((n, f, s))
        unreached = [f"${g[0]:02X}" for g in MUSIC_SONGS if not reached & set(g)]

        def silent(item: tuple[str, Path, tuple[str, ...]]) -> str | None:
            n, f, s = item
            t = played(f"mp-{n}-2pads", pads_kept(f, 2, tr.out_dir / "mp_inputs" / f"{n}-2pads.input"),
                       *SESSION, *s, "--options", "players=4")
            if not t["ok"]:
                return f"{n} with pads 3-4 empty ({t['detail'][:100]})"
            fr = (mp(t).get("snd2") or {}).get("frames")
            return None if fr == 0 else f"{n} with pads 3-4 empty: second machine ran {fr} frames"
        music_bad += [m for m in pmap(silent, silent_todo) if m]
        # players 2 explicit = no options, on the TAS
        two = "no D1 reference for the TAS"
        if "tas" in refs:
            a, b = native("tas", "--fb"), native("tas", "--fb", "--options", "players=2")
            two = ((not a["ok"] and f"TAS: {a['detail'][:100]}") or (not b["ok"] and f"TAS players=2: {b['detail'][:100]}")
                   or same_sync(Path(a["csv"]), Path(b["csv"]), COMPARED + [FB_COL])
                   or ((mp(b).get("snd2") or {}).get("frames") != 0 and "players=2 ran the second machine") or None)
        # players 3-4's sprites and HUD (drawn by the port, no reference anywhere else): scene 1 with
        # four players, its whole frames against the presentation reference (pres_check)
        s1 = mp_dir / "scene1.input"
        p4 = played("mp-scene1-p4-fb", s1, *SESSION, "--scene", "1", "--options", "players=4", "--fb")
        ref_p4 = (f"four players in scene 1 ({(p4.get('detail') or '')[:120]})" if not p4.get("ok") else sat_bad(p4)) \
            or pres_check("scene1-4p", pres_lines(p4, "fb"))
        put("M4", not bad4 and not missing4 and not music_bad and not unreached and two is None and ref_p4 is None,
            f"{len(items) - len(bad4)}/{len(items)} stage runs (players 4 and 3) pass"
            + (f"; stage inputs missing: {', '.join(missing4[:4])}" + (" ..." if len(missing4) > 4 else "") if missing4 else "")
            + (f"; first: {bad4[0]}" if bad4 else "")
            + (f"; songs with parts not reached: {', '.join(unreached)}" if unreached else "; every song with parts reached")
            + (f"; music: {music_bad[0]}" if music_bad else "")
            + (f"; players=2: {two}" if two else "; players=2 equals the original on the TAS")
            + ("; four players' pictures equal the presentation reference" if ref_p4 is None else f"; {ref_p4}"))

    # M5: four players online, and ICE
    say("M5: four-seat hub sessions on the stage inputs; a two-seat ICE session")
    plan5 = []
    missing5 = [] if scenes else ["no tools/ws_warp.py WORLDS/LATER"]
    for name, f, sc in [("boot", mp_dir / "boot.input", ())] + [
            (w, mp_dir / f"scene{n}.input", ("--scene", str(n))) for w, n in worlds.items()]:
        if not f.is_file():
            missing5.append(f.name)
            continue
        plan5.append((f"m5-{name}", (f"m5-{name}", 4, f, "mid"), {"host_opts": M5_HOST, "scene": sc, "transport": "hub"}))
    if om_in is not None:
        plan5.append(("ice-om", ("ice-om", 2, om_in, "clean"), {"host_opts": M5_PLAYED, "transport": "ice"}))
    else:
        missing5.append(f"{TWO_PLAYER_RUN} input")
    import load
    with load.Meter() as m5_meter:
        out5 = run_plan(plan5)
    bad5, good5 = sessions_result(out5)
    waits5, waits5_notes = shared_waits(out5, m5_meter.result)
    put("M5", not bad5 and not waits5 and not missing5 and bool(plan5),
        "; ".join([f"{good5}/{len(plan5)} sessions with 0 desyncs and the offline rows", longest_hold(out5), *waits5_notes])
        + (f"; missing: {', '.join(missing5[:4])}" if missing5 else "") + (f"; first: {bad5[0]}" if bad5 else ""))

    # M1: phase 6's measurement (it runs phase 5's, which builds the packages M6 reads)
    say("M1: phase 6's measurement (phase6(), log build/phase6.log)")
    p6: dict[str, tuple[bool, str]] = {}
    phase6(lambda c, ok, d: p6.__setitem__(c, (bool(ok), d)), fresh)
    need = [f"E{i}" for i in range(1, 6)]
    failing = [c for c in need if not p6.get(c, (False, ""))[0]]
    not_counted = [c for c in need if c not in failing and UNCOUNTED in p6.get(c, (False, ""))[1]]
    put("M1", not failing, f"phase 6's {'/'.join(need)}: " + (
        (uncounted(f"all pass but {'/'.join(not_counted)}, a timing over its bound beside other work or Windows' "
                   f"servicing") if not_counted else "all pass") if not failing else
        f"{len(failing)} failing, first {failing[0]}: {p6.get(failing[0], (False, 'not measured'))[1][:200]}"))

    # M6: the packages, with players and netplay, and the user's word
    notes, ok6 = [], True
    for platform in ("windows", "linux"):
        pk, err = PACKAGES.get(platform, (None, "not built (phase 5 stopped before its packages)"))
        has_players = "players" in ((pk or {}).get("options") or {}).get("options", {})
        transports = set(((pk or {}).get("netplay") or {}).get("transports") or [])
        ok = (pk is not None and pk.get("ok") is True and pk.get("rom_windows") == 0 and has_players
              and {"lan", "hub", "ice"} <= transports)
        ok6 &= ok
        notes.append(f"{platform}: " + (err[:120] if pk is None else
                                        f"ROM windows {pk.get('rom_windows')}, players {'listed' if has_players else 'missing'}, "
                                        f"netplay {'/'.join(sorted(transports)) or 'missing'}"))
    uv_doc = root / "docs" / "USER_VERIFIED.md"
    word = signature(uv_doc.read_text(encoding="utf-8") if uv_doc.exists() else "", "multiplayer-verified")
    put("M6", ok6 and word is not False, "; ".join(notes) + (
        "; multiplayer-verified line present" if word else
        f"; the `multiplayer-verified:` line in {uv_doc} has no valid date" if word is False else
        f"; {UNSIGNED}: no `multiplayer-verified: DATE` in {uv_doc} yet (the user's playtest)"))
    report()


# --- driver ------------------------------------------------------------------------------

def status() -> int:
    p1 = ROOT / "docs" / "PROGRESS.md"
    lines = []
    for n in range(1, 8):
        p = p1 if n == 1 else ROOT / "docs" / "progress" / f"P{n}.md"
        m = re.search(r"\*\*(\d+)/(\d+) pass\.\*\*", p.read_text(encoding="utf-8")) if p.exists() else None
        when = re.search(r"\((\d{4}-\d{2}-\d{2})\)", p.read_text(encoding="utf-8")) if p.exists() else None
        s = f"{m.group(1)}/{m.group(2)} pass" if m else "not measured yet"
        lines.append(f"phase {n} ({PHASE_NAMES[n]}): {s}" + (f" as of {when.group(1)}" if when else "")
                     + freshness(n))
    print("\n".join(lines))
    return 0


def freshness(n: int) -> str:
    """'; at abc1234 + game def5678, still applies' from the ledger's last run of phase n, or ''."""
    try:
        import ledger
        e = next((x for x in ledger.latest() if x.get("kind") == "phase" and x.get("name") == f"P{n}"), None)
        if not e:
            return ""
        ok, why = ledger.applies(e, game=recomp_root())
    except Exception:   # noqa: BLE001
        return ""
    at = f"; ledger: {e.get('summary')} at {(e.get('rev') or '?')[:7]}" + (
        f" + game {(e.get('game_rev') or '?')[:7]}" if e.get("game_rev") else "")
    return at + (", still applies" if ok else f", stale ({why})" if ok is False else f" ({why})")


def not_ready(phase: int) -> str | None:
    """Why this checkout can't measure `phase` (None: it can): the game repo or its engine missing."""
    if phase in (1, 3):
        return None
    root = recomp_root()
    if not (root / "tools" / "xmen2check.py").is_file():
        return f"no game repo at {root.name} (tools/xmen2check.py; $XMEN2_RECOMP)"
    eng = root / "segagenesisrecomp"
    if not (eng / "runner").is_dir():
        return f"{root.name}'s engine submodule is not checked out (git submodule update --init --recursive)"
    for repo, name in ((root, root.name), (ROOT, "xmen2disasm")):
        for rel in submodule_paths(repo):
            if (why := on_pin(repo, rel, f"{name}/{rel}")):
                return why
    return None


def submodule_paths(repo: Path) -> list[str]:
    gm = repo / ".gitmodules"
    if not gm.is_file():
        return []
    return re.findall(r"^\s*path\s*=\s*(.+?)\s*$", gm.read_text(errors="replace"), re.M)


def on_pin(repo: Path, rel: str, where: str) -> str | None:
    """The submodule at `rel` (and its own checked-out submodules) on the commit `repo` pins (its
    index), or why not (None: ready). Why (2026-12-02): landings fast-forward the main checkouts,
    which moves a pin but not the submodule's checkout; XMen2Recomp's engine sat on 2026-10-25's
    commit, two pins behind, its CPU core and xmen2disasm behind too, and a build there linked old
    engine code with new game code (2026-11-19). Behind the pin and clean: checked out at the pin
    (the pin contains it, nothing is lost). Behind with local edits, or the pin not fetched: not
    ready. Ahead or on another line: a deliberate move, measured as it is (the ledger records it as
    uncommitted)."""
    def g(cwd: Path, *a: str) -> subprocess.CompletedProcess:
        return subprocess.run(["git", *a], cwd=cwd, capture_output=True, text=True)
    sub = repo / rel
    if not (sub / ".git").exists():
        return None   # not checked out (an optional one): what needs it says so
    m = re.match(r"160000 ([0-9a-f]{40}) ", g(repo, "ls-files", "-s", "--", rel).stdout)
    head = g(sub, "rev-parse", "HEAD").stdout.strip()
    if m and head and head != m.group(1):
        pin = m.group(1)
        if g(sub, "cat-file", "-e", f"{pin}^{{commit}}").returncode:
            return f"{where} is at {head[:9]}; its pin {pin[:9]} isn't fetched (git submodule update --init --recursive)"
        behind = g(sub, "merge-base", "--is-ancestor", head, pin).returncode == 0
        edits = g(sub, "status", "--porcelain", "--ignore-submodules=all").stdout.strip()
        if behind and edits:
            return (f"{where} is at {head[:9]}, behind its pin {pin[:9]}, with local edits: commit or set "
                    "them aside, then git submodule update --init --recursive")
        if behind:
            r = g(repo, "submodule", "update", "--init", "--", rel)
            if r.returncode:
                return f"{where} is behind its pin {pin[:9]} and checking it out failed: {(r.stdout + r.stderr).strip()[-300:]}"
            print(f"prepare: {where} was at {head[:9]}, behind its pin {pin[:9]}: checked out the pin", flush=True)
        else:
            print(f"prepare: {where} is at {head[:9]}, not its pin {pin[:9]} (ahead or on another line): "
                  "measured as it is, recorded as uncommitted", flush=True)
    for inner in submodule_paths(sub):
        if (why := on_pin(sub, inner, f"{where}/{inner}")):
            return why
    return None


def phase_lock():
    """One phase.py run at a time in this checkout: they share build/ (phase_traces, the logs, the
    disassembly build). Waits for a running one (2026-10-24: a second checkout's run, or another
    build, once made phase 6 refuse "does not build byte-identical" while build.py passed seconds
    later). The file stays open (and locked) until the process ends."""
    p = ROOT / "build" / "phase.lock"
    p.parent.mkdir(parents=True, exist_ok=True)
    f = open(p, "a+")
    said = False
    while True:
        try:
            f.seek(0)
            if sys.platform == "win32":
                import msvcrt
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return f
        except OSError:
            if not said:
                print(f"waiting for another phase.py run in this checkout ({p})", file=sys.stderr, flush=True)
                said = True
            time.sleep(5)


def timing() -> int:
    """The strict timings, each alone on a quiet machine (`phase.py timing`, the module doc): the TAS's
    render p99 at 144 Hz under E4_RENDER_P99_US, and a two-seat session under `mid` with at most M3_LATE
    of each seat's frames late. A pass becomes this machine's baseline (capacity.json). Exit 0 pass,
    1 fail, 2 not ready, 3 not counted (other work or Windows' servicing beside a miss)."""
    import ledger
    import load
    import servicing
    import slots
    _lock = phase_lock()   # noqa: F841  (held until the process ends)
    why = not_ready(6) or ("" if CAPACITY else "the game repo has no tools/capacity.py to keep the baseline")
    if not why and not runner_exe("XMen2Native").is_file():
        why = "no XMen2Native: build it first (xmen2check.py build)"
    if why:
        print(f"not ready to measure: {why}; nothing recorded")
        return 2
    root, tr = recomp_root(), Traces(False)
    bad1, refs, _low = d1_refs(tr, ["tas"], rev=content_rev("XMen2Recomp"))
    tas_in, err = export_input("tas", tr.out_dir)
    om_in, err2 = export_input(TWO_PLAYER_RUN, tr.out_dir)
    if "tas" not in refs or tas_in is None or om_in is None:
        print(f"not ready to measure: {(bad1 or [err or err2])[0][:300]}; nothing recorded")
        return 2
    out = tr.out_dir / "timing"
    notes, missed, beside = [], [], ""
    with slots.quiet("phase.py timing", log=lambda m: print(m, flush=True)):
        # (each contract's runners are this tree's: the quiet token lets them take slots, and the
        # meter counts what this process holds as its own)
        with slots.slot(), load.Meter() as m1, servicing.Window() as w1:
            t, err = contract("trace", "--run", "tas", "--input", str(tas_in), "--mode", "native", "--replay",
                              str(refs["tas"].parent), "--options", "high_fps=144", "--present-log", "--out", str(out / "tas"))
        p99 = (((t or {}).get("enhance") or {}).get("present") or {}).get("render_us_p99")
        if p99 is None:
            print(f"FAIL  the TAS at 144 Hz: {err or 'no render_us_p99'}")
            return 1
        notes.append(f"render p99 {p99} us (< {E4_RENDER_P99_US})")
        if p99 >= E4_RENDER_P99_US:
            missed.append("render p99")
            beside = beside or timing_beside(m1.result, w1)[1]
        with slots.slot(n=2), load.Meter() as m2, servicing.Window() as w2:
            s, err = contract("netplay", "--seats", "2", "--input", str(om_in), *SESSION, "--link", LINKS["mid"],
                              "--transport", "lan", "--out", str(out / "om-mid"), timeout=3600)
        seats = (s or {}).get("seats") or []
        if len(seats) != 2 or any(x.get("exit") != 0 or not x.get("frames") for x in seats):
            print(f"FAIL  the two-seat session: {err or [x.get('exit') for x in seats]}")
            return 1
        late = max((x.get("late_frames") or 0) / x["frames"] for x in seats)
        notes.append(f"late frames {late:.2%} (<= {M3_LATE:.0%})")
        if late > M3_LATE:
            missed.append("late frames")
            beside = beside or timing_beside(m2.result, w2)[1]
    ok = not missed
    summary = "; ".join(notes) + (f"; over: {', '.join(missed)}{beside}" if missed else "")
    st = ledger.state(root)
    if ok:
        CAPACITY.note("timing", {"render_us_p99": p99, "late": round(late, 5), "game_rev": st.get("game_rev"),
                                 "dirty": bool(st.get("game_dirty"))})
    ledger.note("timing", "timing", ok, summary, game=root)
    print(f"{'PASS' if ok else UNCOUNTED if beside else 'FAIL'}  {summary}" + ("; kept as this machine's baseline" if ok else ""))
    return 0 if ok else 3 if beside else 1


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("phase", help="1-7, 'status', 'timing' (the strict timings, alone), or 'accept-presentation' (the last measured port-only "
                                  "pictures become the game repo's reference: pres_check)")
    ap.add_argument("--fresh", action="store_true", help="ignore cached trace results")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--draft", action="store_true",
                    help="phases 4, 5: measure every criterion even before D0/P0 is approved (it still fails)")
    ap.add_argument("--reason", default="", help="accept-presentation: why the pictures changed, what was looked at")
    args = ap.parse_args()
    if args.phase == "status":
        return status()
    if args.phase == "accept-presentation":
        return accept_presentation(args.reason)
    if args.phase == "timing":
        return timing()
    phase = int(args.phase)
    if phase == 1:
        return subprocess.run([sys.executable, str(ROOT / "tools" / "progress.py"),
                               *(["--json"] if args.json else [])], cwd=ROOT).returncode
    if phase not in DOCS:
        ap.error("phase must be 1-7 or status")
    print(f"jobs: {JOBS} ({JOBS_FROM}); each waits for a slot and for {job_gb():.2f} GB of room (tools/room.py status)",
          flush=True)
    res: list[Result] = []

    def crit(cid: str, ok: bool, detail: str) -> None:
        res.append((cid, bool(ok), detail))

    _lock = phase_lock()   # noqa: F841  (held until the process ends)
    if (why := not_ready(phase)):
        # a missing game repo or engine is setup, not the work's failure: nothing is measured or
        # recorded (2026-12-01: a check that measured an unready tree recorded failures it didn't have)
        print(f"not ready to measure: {why}; nothing recorded")
        return 2
    b = subprocess.run([sys.executable, str(ROOT / "tools" / "build.py"), "--quiet"], cwd=ROOT,
                       capture_output=True, text=True)
    if b.returncode != 0:
        tail = " ".join((b.stdout + b.stderr).split())[-800:]
        print(f"FAIL  disassembly does not build byte-identical (phase 1 rule); fix that first. build.py: {tail}")
        return 1
    if not (ROOT / "build" / "recomp" / "functions.csv").exists():
        subprocess.run([sys.executable, str(ROOT / "tools" / "handoff.py")], cwd=ROOT, capture_output=True)
    if phase in (4, 5):
        (phase4 if phase == 4 else phase5)(crit, args.fresh, args.draft)
    elif phase == 6:
        phase6(crit, args.fresh)
    elif phase == 7:
        phase7(crit, args.fresh)
    else:
        {2: phase2, 3: phase3}[phase](crit, args.fresh)

    # a criterion NOT COUNTED (UNCOUNTED) didn't fail, and isn't a pass either
    not_counted = [c for c, ok, d in res if verdict(ok, d) == UNCOUNTED]
    unsigned = [c for c, ok, d in res if verdict(ok, d) == UNSIGNED]
    passed = sum(verdict(ok, d) == "PASS" for _c, ok, d in res)
    good = bool(res) and passed + len(unsigned) == len(res)
    nc = (f", {len(not_counted)} NOT COUNTED ({' '.join(not_counted)}: a timing over its bound beside other work "
          f"or Windows' servicing; rerun alone)" if not_counted else "")
    nc += f", {len(unsigned)} UNSIGNED ({' '.join(unsigned)}: only the user's word is missing)" if unsigned else ""
    # every criterion's whole detail (the log and progress page shorten them)
    (ROOT / "build" / f"phase{phase}.json").write_text(
        json.dumps({"phase": phase, "date": date.today().isoformat(), "game_repo": str(recomp_root()),
                    "criteria": [{"id": c, "pass": ok, "verdict": verdict(ok, d), "detail": d} for c, ok, d in res]},
                   indent=1), encoding="utf-8")
    if args.json:
        print(json.dumps([{"id": c, "pass": ok, "verdict": verdict(ok, d), "detail": d} for c, ok, d in res], indent=1))
    else:
        for c, ok, d in res:
            print(f"{verdict(ok, d)}  {c:3} {d}")
        print(f"\n{passed}/{len(res)} criteria pass{nc}" + (" -- PHASE COMPLETE" if passed == len(res) else ""))
    draft = " --draft" if args.draft and phase in (4, 5) else ""
    # the ledger (tools/ledger.py): what was measured at which commits of both repos, so a new
    # session or a release can tell whether this result still applies
    import ledger
    game = recomp_root() if phase != 3 else None
    failing = [c for c, ok, _d in res if not ok]
    ledger.note("phase", f"P{phase}", good and not draft,
                f"{passed}/{len(res)} pass" + (f", failing {' '.join(failing)}" if failing else "")
                + (f", not counted {' '.join(not_counted)}" if not_counted else "")
                + (f", unsigned {' '.join(unsigned)}" if unsigned else ""), game=game,
                passed=passed, total=len(res), failing=failing, not_counted=not_counted, unsigned=unsigned,
                draft=bool(draft))
    st = ledger.state(game)
    dirty = (st.get("dirty") or []) + (st.get("game_dirty") or [])
    at = (f"Measured at `{(st.get('rev') or '?')[:10]}`"
          + (f" with the game repo at `{(st.get('game_rev') or '?')[:10]}` (engine `{(st.get('engine_rev') or '?')[:10]}`)"
             if game else "")
          + (f", with uncommitted changes ({', '.join(dirty[:4])}{' ...' if len(dirty) > 4 else ''})." if dirty
             else " (clean trees).")
          + " `uv run tools/ledger.py` says whether it still applies to later commits.")
    md = [f"# Phase {phase} ({PHASE_NAMES[phase]}) progress ({date.today().isoformat()})", "",
          f"Generated by `uv run tools/phase.py {phase}{draft}`; criteria in [{DOCS[phase]}](../phases/{DOCS[phase]})."
          + (" Measured past an unapproved kickoff." if draft else ""), "",
          at, "",
          "| | ID | Status |", "|---|---|---|"]
    md += [f"| {'❌' if not ok else '⚠️' if verdict(ok, d) != 'PASS' else '✅'} | {c} | {' '.join(public(d).split()).replace('|', '/')} |" for c, ok, d in res]
    md += ["", f"**{passed}/{len(res)} pass{nc}.**"]
    out = ROOT / "docs" / "progress" / f"P{phase}.md"
    out.parent.mkdir(exist_ok=True)
    out.write_text("\n".join(md) + "\n", encoding="utf-8", newline="\n")
    return 0 if good else 3 if res and not failing else 1


if __name__ == "__main__":
    raise SystemExit(main())
