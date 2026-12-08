"""What has been measured, at which code state, and whether it still applies.

    uv run tools/ledger.py                          # each phase's last result vs both repos' HEAD
    uv run tools/ledger.py --rev REV --game-rev REV # judged for a release's commits
    uv run tools/ledger.py --json

For this repo's two-repo checks: a result here
depends on this repo (the disassembly, the references, the checker) AND the game repo
(XMen2Recomp: the port, its engine submodule). The user (2026-12-01): "a record of what we've
already run per code state, commit, hash etc. so a new session can tell what has already been run
and something like 'publish a new release' will not re run all of the tests the work session did".

One JSON line per measurement in the main checkout's build/ledger.jsonl (every worktree of this
repo reads and writes the same file): when, kind, name, both repos' commits (the game repo's with
its engine's), the relevant files uncommitted in either, ok, a summary. tools/phase.py writes one
after every run of phases 2-7; its progress pages name both commits.

"Still applies": no commit since, in either repo, changed a file that can change a result. Inert:
docs/** (but docs/presentation_ref.json, the E4/E5/M4 reference), Markdown, .claude/, .agents/,
.codex/, .github/. A change of the engine submodule's commit is a change of the game repo. A C/C++
source whose change is to its comments only, every line keeping its number, is inert too
(`comment_only`), committed or not; the reason line names it.
"""
from __future__ import annotations

import argparse
import datetime
import fnmatch
import json
import re
import subprocess
import sys
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
INERT = ["docs/**", "*.md", "**/*.md", ".claude/**", ".agents/**", ".codex/**", ".github/**", ".gitignore",
         ".gitattributes", "backlog*.md"]
RELEVANT = ["docs/presentation_ref.json"]
_lock = threading.Lock()


def _git(repo: Path, *a: str) -> str | None:
    r = subprocess.run(["git", *a], cwd=repo, capture_output=True, text=True, errors="replace",
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return r.stdout if r.returncode == 0 else None


def main_checkout() -> Path:
    out = (_git(ROOT, "rev-parse", "--path-format=absolute", "--git-common-dir") or "").strip()
    return Path(out).parent if out else ROOT


def path() -> Path:
    return main_checkout() / "build" / "ledger.jsonl"


def relevant(files: list[str]) -> list[str]:
    out = []
    for f in files:
        f = f.strip().replace("\\", "/")
        if f and (any(fnmatch.fnmatch(f, g) for g in RELEVANT)
                  or not any(fnmatch.fnmatch(f, g) or (g.endswith("/**") and f.startswith(g[:-2])) for g in INERT)):
            out.append(f)
    return out


# C and C++ sources: a change to their comments alone changes no result. Why (2026-12-06): a one-line
# comment fix in a C header made three phase records stale in another port of the same shape,
# though the rebuilt runner was byte-identical. The user: "don't force a rebuild on comment only
# changes, or whatever you think is best". The build itself is not skipped (a compiler reads the
# changed file); its runner comes out the same, so its cached results are found by its bytes.
C_SOURCES = (".c", ".h", ".cc", ".cpp", ".cxx", ".hh", ".hpp", ".hxx", ".inl")


def strip_c_comments(text: str) -> str | None:
    """`text` with each C/C++ comment read as the compiler does, one space, keeping the line breaks
    it held (every line keeps its number: `__LINE__` can reach a binary), and trailing blanks
    dropped. None when the text has what this reader does not follow (a raw string literal, a //
    comment continued by a backslash): such a file is never called comment-only."""
    text = text.replace("\r\n", "\n")
    if re.search(r'(?<![A-Za-z0-9_])(?:u8|[uUL])?R"', text):
        return None
    out: list[str] = []
    i, n = 0, len(text)
    while i < n:
        c = text[i]
        if c in "\"'":
            j = i + 1
            while j < n and text[j] != c and text[j] != "\n":
                j += 2 if text[j] == "\\" else 1
            out.append(text[i:j + 1])
            i = j + 1
        elif text.startswith("//", i):
            j = text.find("\n", i)
            j = n if j < 0 else j
            if text[i:j].endswith("\\"):
                return None
            out.append(" ")
            i = j
        elif text.startswith("/*", i):
            j = text.find("*/", i + 2)
            if j < 0:
                return None
            out.append(" " + "\n" * text.count("\n", i, j))
            i = j + 2
        else:
            j = i
            while j < n and text[j] not in "\"'/":
                j += 1
            if j == i:          # a lone '/'
                j = i + 1
            out.append(text[i:j])
            i = j
    lines = "".join(out).split("\n")
    # blank lines at the end move no line: a comment added there is comment-only too
    return "\n".join(ln if ln.rstrip(" \t").endswith("\\") else ln.rstrip(" \t") for ln in lines).rstrip("\n")


def comment_only(repo: Path, f: str, a: str, b: str | None = None) -> bool:
    """True when C/C++ file `f` of `repo` at commit `a` and at commit `b` (None: the working tree)
    differ in their comments only (strip_c_comments). Anything else, an added or deleted file, is
    False."""
    if not f.lower().endswith(C_SOURCES):
        return False

    def blob(rev: str) -> str | None:
        r = subprocess.run(["git", "show", f"{rev}:{f}"], cwd=repo, capture_output=True,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return r.stdout.decode("utf-8", "replace") if r.returncode == 0 else None

    old = blob(a)
    if b is None:
        try:
            new = (repo / f).read_bytes().decode("utf-8", "replace")
        except OSError:
            return False
    else:
        new = blob(b)
    if old is None or new is None:
        return False
    so, sn = strip_c_comments(old), strip_c_comments(new)
    return so is not None and so == sn


def _dirty(repo: Path) -> list[str]:
    st = _git(repo, "status", "--porcelain", "--untracked-files=normal") or ""
    files = relevant([ln[3:].split(" -> ")[-1].strip('"') for ln in st.splitlines() if len(ln) > 3])
    return [f for f in files if not comment_only(repo, f, "HEAD")]


def state(game: Path | None) -> dict:
    """Both repos' code state: {"rev", "dirty", "game_rev", "engine_rev", "game_dirty"}."""
    s = {"rev": (_git(ROOT, "rev-parse", "HEAD") or "").strip() or None, "dirty": _dirty(ROOT)}
    if game and game.is_dir():
        s["game_rev"] = (_git(game, "rev-parse", "HEAD") or "").strip() or None
        s["engine_rev"] = (_git(game / "segagenesisrecomp", "rev-parse", "HEAD") or "").strip() or None
        s["game_dirty"] = _dirty(game) + [f"segagenesisrecomp/{f}" for f in _dirty(game / "segagenesisrecomp")]
    return s


def note(kind: str, name: str, ok: bool, summary: str, game: Path | None = None, **extra) -> dict | None:
    """Append one measurement; never raises (a ledger failure must not fail a check)."""
    try:
        e = {"when": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
             "kind": kind, "name": name, **state(game), "ok": bool(ok), "summary": summary,
             "game_repo": str(game) if game else None, **extra}
        f = path()
        f.parent.mkdir(parents=True, exist_ok=True)
        with _lock, open(f, "a", encoding="utf-8") as out:
            out.write(json.dumps(e) + "\n")
        return e
    except Exception:   # noqa: BLE001
        return None


def _since(repo: Path, old: str, new: str) -> tuple[bool | None, list[str], int, list[str]]:
    """(ok, relevant files changed, commits, C/C++ files changed in comments only) from old to new
    in repo; ok None when git can't tell."""
    if _git(repo, "merge-base", "--is-ancestor", old, new) is None:
        return None, [], 0, []
    changed = relevant((_git(repo, "diff", "--name-only", old, new) or "").splitlines())
    comments = [f for f in changed if comment_only(repo, f, old, new)]
    changed = [f for f in changed if f not in comments]
    n = len((_git(repo, "rev-list", f"{old}..{new}") or "").split())
    return not changed, changed, n, comments


def applies(e: dict, rev: str = "HEAD", game_rev: str = "HEAD", game: Path | None = None) -> tuple[bool | None, str]:
    if e.get("dirty") or e.get("game_dirty"):
        return False, f"measured with uncommitted changes ({', '.join((e.get('dirty') or []) + (e.get('game_dirty') or []))[:120]})"
    why = []
    for repo, old, new, label in ((ROOT, e.get("rev"), rev, "this repo"),
                                  (game or Path(e.get("game_repo") or ""), e.get("game_rev"), game_rev, "game repo")):
        if not old:
            continue
        target = (_git(repo, "rev-parse", new) or "").strip()
        if not target:
            return None, f"{label}: {new} is not a commit there"
        ok, changed, n, comments = _since(repo, old, target)
        if ok is None:
            return None, f"{label}: {old[:7]} is not an ancestor of {target[:7]}"
        if not ok:
            return False, f"{label}: {len(changed)} files changed since: {', '.join(changed[:4])}"
        also = f" ({len(comments)} changed in comments only: {', '.join(comments[:3])})" if comments else ""
        why.append((f"{label} +{n} commits" if n else f"{label} same commit") + also)
    if e.get("engine_rev") and game:
        eng = (_git(game / "segagenesisrecomp", "rev-parse", "HEAD") or "").strip()
        if game_rev == "HEAD" and eng and eng != e["engine_rev"]:
            return False, f"the engine moved: {e['engine_rev'][:7]} -> {eng[:7]}"
    return True, "; ".join(why) + " (none changing code, checkers or build inputs)"


def latest() -> list[dict]:
    last: dict[tuple, dict] = {}
    f = path()
    for line in (f.read_text(encoding="utf-8", errors="replace").splitlines() if f.is_file() else []):
        try:
            e = json.loads(line)
        except ValueError:
            continue
        last[(e.get("kind"), e.get("name"))] = e
    return [last[k] for k in sorted(last, key=lambda k: (k[0] != "phase", str(k[1])))]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--rev", default="HEAD", help="this repo's commit to judge against")
    ap.add_argument("--game-rev", default="HEAD", help="the game repo's commit to judge against")
    ap.add_argument("--game", help="the game repo (default: each entry's own)")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    rows = []
    for e in latest():
        game = Path(a.game) if a.game else (Path(e["game_repo"]) if e.get("game_repo") else None)
        ok, why = applies(e, a.rev, a.game_rev, game)
        rows.append({**e, "applies": ok, "why": why})
    if a.json:
        print(json.dumps(rows, indent=1))
        return 0
    if not rows:
        print(f"nothing measured yet ({path()})")
    for r in rows:
        mark = {True: "APPLIES", False: "STALE  ", None: "?      "}[r["applies"]]
        at = f"{(r.get('rev') or '?')[:7]} + game {(r.get('game_rev') or '-')[:7]}"
        print(f"{mark} {r['kind']} {r['name']}: {'ok' if r['ok'] else 'FAIL'} {r['summary']} (at {at}, {r['when']}) -- {r['why']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
