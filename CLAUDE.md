# CLAUDE.md — xmen2disasm

Publication tier: public (public since 2026-10-24: nothing personal in files, messages or history).

Byte-matching disassembly of **X-Men 2: Clone Wars** (Sega Genesis, USA/Europe,
SHA-1 `61409e6cf6065ab67d8952b891d8edcf47777193`), built with The Macro Assembler
AS (Sonic Retro's toolchain). This repo is the hub of a five-phase project toward a PC
port, with two enhancement phases after it (6, 7): [docs/ROADMAP.md](docs/ROADMAP.md) has the phases, their order, where each one's
work lives, and the decisions on record. Every phase has a measured definition of done
and a checker: phase 1 `uv run tools/progress.py` ([docs/DONE.md](docs/DONE.md)),
phases 2-7 `uv run tools/phase.py N` ([docs/phases/](docs/phases/)).

**Status (2026-10-15): phase 1 complete, 16/16 criteria pass. Phase 3 complete (5/5): the
compiler is Apple MPW C 3.3, `-mbg off -b` ([docs/COMPILER.md](docs/COMPILER.md);
`uv run tools/cc.py --match FILE.c` checks C against the ROM).** Phase 2 complete (10/10):
the recomp in the game repo (XMen2Recomp, published as xmen2-pc) equals the reference on every TAS and corpus frame and the
user verified the Release build (2026-10-15). Phase 4 (2026-10-17): every one of the 3,621
functions is hand-written C and verified (D4), the game links no generated code and equals it
on the whole corpus (D6), and the user played the hand-C build (D8, on Linux): **phase 4 complete, 9/9 (2026-10-20,
engine 22ed7f6)** ([docs/phases/P4-decomp.md](docs/phases/P4-decomp.md), decisions 1-13). Phase 5's
criteria (P0-P9, [docs/phases/P5-port.md](docs/phases/P5-port.md)) were approved 2026-10-20 with
rulings R1-R7. **Phase 5 complete, 10/10 (2026-10-21)**: the native port has no 68000 left, keeps game memory
in host byte order, equals the reference on the whole corpus and every TAS framebuffer, and ships as
ROM-free Windows and Linux packages; the user played the Windows package (P8, `port-verified`,
2026-10-21). **Phases 6 and 7 (2026-10-21; phase 6 approved with rulings R1-R7, phase 7 with
R1-R10):** enhancements on the port, each an option off by default ([docs/phases/P6-enhance.md](docs/phases/P6-enhance.md):
two-player full rate, high frame rate, widescreen; [docs/phases/P7-multiplayer.md](docs/phases/P7-multiplayer.md):
savestates, rollback netplay, four players, a second sound machine for players 3-4's music parts;
kickoff measurements in docs/phases/P7-kickoff.md). **Phase 6 (2026-10-22):** the three options
are built (`--options`, `xmen2.ini`, F9/F10), E4's probes by `--flip-scan`; E1-E5 pass and the user
gave E6's `enhancements-verified` line 2026-10-22. R8 (2026-10-22): `widescreen=16:9` is
presentation only by default (a render camera; the game's state checked equal to 4:3 with
`--game-rows`), `widescreen=16:9-gameplay` is R6's mode; E2/E5 measure both. **Phase 7 at 6/7 (2026-10-25, XMen2Recomp a75623b):**
savestates, rollback netplay (LAN, hub, ICE), four players and the second sound machine are built;
R12 (2026-10-23): online, the presentation-only 16:9 view is each seat's own (the digest leaves the
picture's state out). M4 passes 46/46 since R11 was built (2026-10-25); M6 waits on the playtest
(every seat on the same build, then the user's `multiplayer-verified:` line). Run
`phase.py 6`/`7` against a snapshot worktree (`XMEN2_RECOMP`, LESSONS.md "Phase 6"); the corpus reaches
only Siberia and the attract demos in the native machine, `tools/ws_warp.py --all` every stage.
`uv run tools/phase.py status` shows every phase. **Public release:** MIT, with XMen2Recomp
published as xmen2-pc. **Nothing personally identifying goes into these repos, history
included:** no names (write "the user"), no local paths, machine details or the user's other
projects, no `Claude-Session:` commit trailers, author `crabsmack`, commit times in UTC
(`.claude/settings.json` sets `TZ=UTC`; outside Claude, prefix `TZ=UTC git commit`). Notes about
this machine (where the toolchains, kits and checkouts live) belong in an untracked
`CLAUDE.local.md`.

**Start of every session:** `uv run tools/setup.py` (idempotent: ROM, emulator,
build, runs, Ghidra), then read `docs/QUESTIONS.md` (apply any answers the user wrote there),
`docs/ROADMAP.md`, the current phase's criteria doc and
progress (`docs/PROGRESS.md` / `docs/progress/PN.md`), and the relevant parts of
`docs/NOTES.md`. **At a phase kickoff (P0) or before a parallel round, also read
[docs/LESSONS.md](docs/LESSONS.md)**: the measured retrospective of phases 0-4 and the
kickoff checklist (harness speed gates, day-one debug features, criteria and worker setup).

## The one rule

**The tree must always rebuild byte-identical.** `uv run tools/build.py` is the
ONLY build path; exit 0 means SHA-1 match. Never run `asw`/`p2bin` directly,
never edit `xmen2.bin`, never change the expected hash. A change that doesn't
build byte-identical is not done: fix it or revert it. Hooks enforce this,
including a build gate on `git commit`.

The ROM is copyrighted: `xmen2.bin` is gitignored and must never be committed,
pasted, or uploaded. The user supplies their own dump.

## Layout

| Path | What |
|---|---|
| `xmen2.asm` | Main file: preamble, then address-ordered `include`s and `incrom` spans |
| `src/header.asm` / `src/jumptable.asm` | Vectors + ROM header + `$200` params / the 2,631-entry A5 jump table |
| `src/f/XXXXXX.asm` | One file per function, named by START ADDRESS (stable across renames) |
| `src/ram.asm` | A5-world global names (`g_Name = -$XXXX ; $FFxxxx: what`) |
| `config/seeds.txt` | Extra verified code entry points + evidence |
| `emu/` | Emulator harness: cores, `xmen2emu.py`, `corpus.py`, TAS + scenarios, committed coverage |
| `docs/` | DONE (criteria), PROGRESS (generated), NOTES (shared findings), reviews/, RECOMP_HANDOFF |

`incrom $START,$LEN` = bytes copied straight from the original ROM, the honest
marker for "not yet understood". A `Name:` line right before an `incrom` makes it
labelled data.

## Tools (all `uv run tools/<x>.py`)

| Command | Use |
|---|---|
| `build.py` | Build + verify + progress summary |
| `progress.py` | Every definition-of-done criterion, PASS/FAIL; writes docs/PROGRESS.md |
| `xref.py NAME` / `xref.py --todo` | Callers, callees, globals, data, **runtime info + screenshot**; naming queue |
| `decomp.py decomp NAME...` | Ghidra pseudo-C (A5 globals resolved to RAM, jump-table calls named). `decomp.py sync` after renames |
| `peek.py ADDR` | Raw capstone disassembly at any address + which file holds it |
| `rename.py OLD NEW ...` / `rename.py --global -0x38A6 g_Name "comment"` | Rename labels / name an A5 global everywhere |
| `header.py Name "purpose" --in .. --out .. --evidence ..` / `--batch f.jsonl` | Write the documented function header (N2) |
| `label_data.py START LEN Name "format + evidence"` / `--batch FILE` | Name a raw data span; numeric refs become the label |
| `datamap.py [--at ADDR \| --reader Func]` | Who reads each unlabelled data span at runtime (reader logs), plus jt/code refs |
| `label_strings.py --refs [--read]` | Label C strings (`Str_`) at referenced / runtime-read raw addresses |
| `switches.py [--convert-cases]` | MPW switch tables -> symbolic `Sw_` `dc.w` tables; converts unreached case code |
| `symbolize.py` | Numeric operands into code or labelled data -> labels (S3; also repairs merges) |
| `dataitems.py [--at ADDR]` | Unlabelled raw ROM split into data items (at jt/operand targets) with readers, DMA destinations, jt users |
| `autolabel.py [--static] [--dry-run]` | Label data items from that evidence (read items; `--static`: never-read items from how code uses their jt slot) |
| `sublabel.py ADDR Name "comment"` | Label a piece inside an already-labelled blob (code then refers to it by name, not Parent+$off) |
| `extend_thunks.py [--labelled]` | Append the still-raw `jmp d(a5)` steps of AI scripts (count word + thunk table) |
| `unknowns.py` | Regenerate the NOTES "Unknown (S5)" list from the coverage report |
| `fix_stale.py` | Replace sub_/loc_ names that no longer exist (after rebasing over others' renames) |
| `coverage.py [--list N] [--convert]` | Runtime truth vs. disassembly; `--convert` turns runtime-proven code into source |
| `convert.py ADDR... --evidence "..."` | Raw bytes -> verified code from evidence (also batch: `--entries-file`) |
| `candidates.py` | Unverified jump-table entries that trace cleanly as code |
| `handoff.py` | Export build/recomp/ for phase 2 |
| `decomp_queue.py [-n N] [--module M] [--stats]` | Phase 4: next functions to write as C (leaves first), how each must be verified, progress per module |
| `port_queue.py [-n N] [--criterion P3\|P4\|P5] [--stats]` | Phase 5: what still ties the C to the 68000 (the native object scan), widest symbols first, then files |
| `cc.py FILE.c` / `cc.py --match config/compiler/match/ADDR.c` | Compile C with MPW C 3.3 (headless, under mps) / prove it byte-identical to the ROM function |
| `build.py --from-c [--recomp ROOT] [--corrupt ADDR[:OFF]]` | The ROM linked from the game repo's 3,047 matched C functions (opt-in; the asm build stays the gate). ~20 s with `build/cc_objs` warm, ~8 min cold; `--corrupt` is the negative test |
| `fromc.py --check` / `fromc.py --infer-segments` | Every C module equal to the ROM / re-derive `config/link/segments.txt` (the code segments the linker's jt reroutes imply) |
| `cc_libmatch.py [--scan ID]` / `mpwobj.py FILE.o` | Library fingerprint per candidate toolchain / dump an MPW object file |
| `explore.py` / `split.py --force` | Initial discovery/split. **Never re-split** a tree with hand edits (hook-blocked) |

Mutating tools rebuild and roll back on failure. A refusal or rollback means the
hypothesis was wrong, not that the tool is broken.

## Emulator (runtime evidence)

`emu/xmen2emu.py` runs BizHawk 2.4's Genesis Plus GX (the core the TASVideos movie
was recorded on, so the TAS syncs to the final boss) headless at ~1,200 fps, logging
every executed instruction, every ROM byte read as data, and DMA sources.

```
uv run emu/xmen2emu.py shot --from-frame 12000 --out x.png     # what's on screen at a frame (+ registers)
uv run emu/xmen2emu.py script emu/corpus/scenarios/foo.txt --name scenario-foo
uv run emu/corpus.py                                            # (re)run the standard corpus
```
- Screenshots are evidence: `xref.py` shows the TAS frame where a function first runs
  and the nearest PNG. Read it to see what the game is doing then.
- RAM snapshots every 60 TAS frames: `emu/runs/tas/ram/` (68000 byte order).
- New input paths (menus, a character, 2-player, game over) = a scenario file in
  `emu/corpus/scenarios/` (format in `emu/corpus.py`; a first line `@tas N` starts from
  TAS frame N), then `uv run emu/corpus.py` and `uv run tools/coverage.py --convert`.
  Commit the scenario and the new `emu/coverage/*.gz`.
- Every run also writes `emu/coverage/<run>.readers.txt.gz`: for each ROM data span read
  (or DMA'd), the functions/PCs that read it first. `tools/datamap.py` turns these into
  per-span evidence for naming data. Needs a core built after this change
  (`uv run emu/build_core.py biz`); older cores just skip the file.

## What we know about the binary

Full, current list: `docs/NOTES.md`. The essentials:
- **C/C++ from a classic Macintosh compiler.** `link.w a6,#N ... unlk a6 / rts` frames,
  args at `8(a6)`, `$C(a6)`... (pushed right-to-left, caller pops), result in d0,
  d3-d7/a2-a4 callee-saved.
- **A5 = $000200, constant.** `-d(a5)` is a RAM global at `($200-d) & $FFFFFF`
  (`-$38A6(a5)` = `$FFC95A`). `+d(a5)` with `d = $22+8i` is jump-table entry i;
  `jsr d(a5)` comments show the target, and `pea d(a5)` passes a function pointer.
- ~1,000 jump-table entries point at DATA (or `jmp` thunk tables). Never assume a
  jt target is a function.
- Virtual calls: `movea.l (a4),a0 / movea.l $72(a0),a1 / jsr (a1)` (vtable at object offset 0).
- 25 instructions are `dc.w ... ; insn: <text>` because AS can't encode them identically.
  They count as code. Leave them.

Hardware: VDP data/control `$C00000/$C00004`, Z80 bus `$A11100`, reset `$A11200`,
I/O `$A10000-$A1001F`, TMSS `$A14000`, work RAM `$FF0000-$FFFFFF`.

## Naming conventions

- Functions `Module_Verb` (`Title_Init`, `VDP_SetReg`); globals `g_Name`; data
  `Str_`/`Tbl_`/`Art_`/`Pal_`/`Map_`/`Snd_`/`Lvl_` prefixes; vtables `Tbl_<Class>_vtable`.
- Two jump-table entries at one address need two names (`cc.py` takes entry names from
  `src/jumptable.asm`; e.g. `Nem_DecodeMasked`, `Tbl_FluxBomb*Strong`), and the C must use the
  name of the entry it calls through.
- Header for every function: `; Name - one-line purpose`, then In/Out/Evidence lines.
- Unsure after real effort: `unk_<Module>_XXXXXX` plus a header saying what is
  known (≤5% allowed). Never a confident-sounding guess: wrong names spread.

## Long checks: never measure the same code twice (2026-12-01)

The user's rules for every project's long suites, applied here:
- **The ledger.** Every `phase.py N` run (2-7) writes a line with both repos' commits, the game
  repo's engine and any uncommitted files to the main checkout's `build/ledger.jsonl`, shared by
  every worktree. The progress page names the commits. `uv run tools/ledger.py [--rev R --game-rev G]`
  shows APPLIES / STALE: no relevant file changed since, in either repo. Docs, Markdown and agent
  files are inert; `docs/presentation_ref.json` is not. A C/C++ source changed in its comments
  only (every line keeping its number) is inert too, committed or not. A release or a new session reads it before
  re-running anything, and reruns only what is STALE.
- **Sized to the change.** Phases 5-7 take an hour or more. Per batch, run the game repo's gate and
  the criteria the batch can change. Run the full `phase.py N` at the end of a run of batches,
  before a merge others build on, and before a release. A commit that changes no code, checker or
  build input gets no new measurement.
- **Shared caches.** `build/phase_cache.json` is the main checkout's, merged under a lock. Runners
  are keyed by their build's inputs (`tools/build_ids.py`, registered after each
  `xmen2check.py build`), so a rebuild in another clone or directory of the same sources reuses
  every result.
- **One machine pool.** Each `pmap` job holds a machine-wide slot (`tools/slots.py`, shared with
  the other suites on this machine) and first waits until RAM, promised memory and CPU have room for it
  (`tools/room.py`; `python tools/room.py status`), so never lower `PHASE_JOBS` for memory; a phase 7 netplay session holds one per seat, taken as a group
  (`slot(n=seats)`), so two sessions never each hold half of what they need. E4's render p99 and M3's late frames are measured with the machine's load
  (`tools/load.py`) and Windows' servicing in their window (`tools/servicing.py`, 2026-12-21: update
  and Store installs, Defender scans, shadow copies, driver installs). A miss while other work used
  at least an eighth of the CPUs, or with servicing beside it, is NOT COUNTED: neither a pass nor a
  fail (phase.py exits 3 when nothing else fails), never a clean pass in the ledger; rerun alone.
- **Timing on demand** (2026-12-22). `uv run tools/phase.py timing` (~4 min, alone on the machine under the
  quiet lease) is the strict render p99 and late-frame check, and keeps this machine's baseline; E4 is a
  smoke against it and says "timing due" when a pacing file changed since. Run it then, and before a release.
- **Measured capacity** (2026-12-22). `JOBS` and each job's memory come from the game repo's
  `tools/capacity.py` (`uv run tools/capacity.py measure` there, once per machine); `PHASE_JOBS` overrides.
- **Background priority** (2026-12-21). `tools/build.py`'s import lowers every tool that imports it
  (and phase.py, cc.py, decomp.py, the emu scripts directly) to CPU below normal, I/O and memory
  low, inherited by everything they start (`tools/priority.py`; `uv run tools/priority.py` checks
  it). `XMEN2_PRIORITY=normal` turns it off for a timing that must not yield.
- **Not ready, not recorded.** Without the game repo or its engine checked out, `phase.py` exits 2
  and records nothing.
- **Submodules on their pins** (2026-12-02). A fast-forward landing moves a pin, not the submodule's
  checkout: XMen2Recomp's main checkout sat two engine pins behind for a month. Before measuring,
  `phase.py` checks every submodule of both repos (recursively): behind its pin and clean, it is
  checked out at the pin; behind with local edits, or the pin not fetched, it exits 2; ahead, it is
  measured as it is and the ledger records it as uncommitted. XMen2Recomp's main checkout also sets
  `submodule.recurse=true`, so landings move its checkouts.

## Autonomous mode ("work through phase N until it's done")

**Phases 2-7**: loop until `uv run tools/phase.py N` exits 0, as in
[docs/ROADMAP.md](docs/ROADMAP.md) "Working a phase autonomously": first failing criterion
in table order, batches of ~5 items, notes + a measurement sized to the change (above) + commit + push (every repo
touched) after each green batch. The phase's doc under `docs/phases/` says where its work
and notes live and what to do first; skill `/first-divergence` for trace mismatches
(K5/K6/K8, D1/D2/D6, P2); phase 4's per-function loop is `/decomp-function` with
`uv run tools/decomp_queue.py` as the queue; phase 5's per-batch loop is `/port-batch` with
`uv run tools/port_queue.py`, gated by XMen2Recomp's `tools/gate.py`; phase 6's is `/enhance-batch`,
with `phase.py 6`'s first failing criterion as the queue and the doc's "The contract" built before
each feature; phase 7's is `/multiplayer-batch`, the same way with `phase.py 7`. Criteria that need the user (K10, C4's `user_ack`, D0/P0/E0/M0 approvals,
P6, D8, P8, E6, M6): never write those lines yourself, and **never stop to ask either**. The user starts
these runs and leaves, so queue the question in [docs/QUESTIONS.md](docs/QUESTIONS.md) with the
default you are taking, and keep working (ROADMAP.md step 4). Read QUESTIONS.md at session start. Never weaken a check in
`tools/phase.py` or a contract tool it calls; changing a criterion needs the user's
approval, recorded in the phase doc. E4/E5/M4's presentation reference (the game repo's
`docs/presentation_ref.json`, phase.py "pictures only the port makes") is accepted with
`uv run tools/phase.py accept-presentation --reason "..."` only for a change the work meant to
make, after looking at frame dumps of the first differing sync it names; a change nobody meant (an
engine bump, a refactor meant to keep the pixels) is a bug to find, never a reference to accept.

**Phase 1** (complete; for reference). Loop until `uv run tools/progress.py` exits 0:
1. `uv run tools/progress.py` and take the **first failing criterion**, in table
   order. Work it in batches of ~5 items (functions, spans, scenarios).
2. Use the matching skill: R2/S2/S3 → `/find-code`; N1/N2/N3 → `/disasm-function`;
   S4/S5 → `label_data.py` with the coverage report's spans; R4 → write scenario
   files (screenshots tell you if the inputs did what you meant); R5 → explain in
   NOTES; N4 → `/review-names`.
3. After each green batch: append findings to `docs/NOTES.md`, run `progress.py`
   (refreshes PROGRESS.md), commit, push. Done means pushed.
4. Stuck on an item after a real attempt: record what was tried in NOTES "Open
   questions", move to the next item, come back with more context later.
5. When progress.py is all PASS, run one more full review sample (`/review-names`)
   and stop. Report phase 1 complete and that phase 2 can start.

Never weaken a check in `progress.py`/`coverage.py`/`build.py` to make it pass.
Changing a criterion needs the user's approval.

## Parallel mode (orchestrator + workers)

- Up to 3-4 workers, each in its own git worktree (`uv run tools/setup.py` there),
  each owning a disjoint **address range** (e.g. 512 KB quarter of the ROM) for
  naming/labelling. One worker can own a criterion instead (e.g. R4 scenarios).
- Workers rebase on `origin/main` before every commit, push after each batch, and
  keep **global renames in their own small commits** (they touch callers in other
  ranges). If a rebase conflicts in a file outside your range, take theirs, re-run
  your tool command, and rebuild.
- Shared files (`xmen2.asm`, `src/jumptable.asm`, `src/ram.asm`, `docs/NOTES.md`)
  change line-by-line through the tools. Keep edits to them minimal and rebase often.
- Every worker appends to `docs/NOTES.md`. That's how they share understanding.
- The orchestrator runs `progress.py` between rounds, reassigns ranges and
  criteria, and launches the review agent (N4), which must not review its own names.

What phase 1 learned running ~16 agents this way (2026-10-14):
- **Rebuild after every rebase, before pushing.** A textually clean rebase can still leave
  stale `sub_/loc_` names that another worker renamed meanwhile (main was broken twice
  this way). `uv run tools/fix_stale.py` repairs them in code, comments and NOTES.
- Gate pushes on `grep -q "^OK: byte-identical"`, not on "OK or FAIL appears".
- The scratchpad directory is shared by all agents: prefix every temp file per worker.
- `docs/PROGRESS.md` is rewritten by every `progress.py` run: discard it before rebasing
  unless you mean to commit it. In a worktree without `emu/runs/tas` H2 fails locally;
  don't commit that table.
- Useful split: range workers for N1/N2 (about 2k tokens per function), then a dedicated
  globals worker (N3), data-label and header-audit workers once ranges finish, and
  reviewers last. Mass-generated headers (class-slot templates) and auto data labels were
  the weak spots reviews found; audit them by rule (empty overrides, sprite type byte,
  animation step counts) before reviewing.
