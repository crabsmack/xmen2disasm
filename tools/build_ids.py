"""Key the game repo's runners by what they were built from, not by their bytes.

Measured in a sibling port (2026-12-01): the same sources built in two directories gave two MSVC runners
286 bytes apart (same size; /Brepro makes a rebuild in place identical, not one elsewhere), and a
cache keyed by the runner's bytes then re-ran everything in every new checkout. phase.py's phase
5-7 caches key traces by content_rev(), which hashed the runner; the game repo has several
clones (XMen2Recomp, -p7, -ws, ...), each its own build.

After a good `xmen2check.py build`, register() records each runner under the content key of its
inputs: both repos' tracked files (git's index: blob hashes by relative path, so a CRLF checkout
is the same content), the relevant uncommitted and untracked files by content, the engine
submodule's (and its submodules') commits, and the build dir's compiler and settings. The first
runner registered for those inputs is the canonical one (same name and size required); a later
build of the same inputs anywhere is keyed as it. The registry is the main checkout's
build/build_ids.json, shared by every worktree of this repo.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sys
from pathlib import Path

import ledger   # tools/ledger.py: the git helper, main_checkout, relevant()

_SHA: dict[tuple[str, int, int], str] = {}


def file_sha(p: Path) -> str | None:
    try:
        st = p.stat()
    except OSError:
        return None
    k = (str(p), st.st_size, st.st_mtime_ns)
    if k not in _SHA:
        h = hashlib.sha1()
        with open(p, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        _SHA[k] = h.hexdigest()
    return _SHA[k]


def registry_path() -> Path:
    return ledger.main_checkout() / "build" / "build_ids.json"


def _repo_parts(repo: Path, prefix: str) -> list[str]:
    parts = []
    staged = ledger._git(repo, "ls-files", "-s") or ""
    for line in staged.splitlines():   # "<mode> <sha> <stage>\t<path>"
        meta, _, rel = line.partition("\t")
        if ledger.relevant([rel]):
            parts.append(f"{prefix}{rel}={meta.split()[1]}")
    st = ledger._git(repo, "status", "--porcelain", "--untracked-files=normal", "--ignore-submodules=all") or ""
    for ln in st.splitlines():
        rel = ln[3:].split(" -> ")[-1].strip('"')
        p = repo / rel
        if ledger.relevant([rel]) and p.is_file():
            parts.append(f"{prefix}{rel}~{hashlib.sha1(p.read_bytes().replace(b'\r\n', b'\n')).hexdigest()}")
    return parts


def inputs_key(game: Path, build: Path) -> str:
    parts = ["xmen2-build-inputs-1", sys.platform, *_repo_parts(game, "")]
    eng = game / "segagenesisrecomp"
    if eng.is_dir():
        parts += _repo_parts(eng, "segagenesisrecomp/")
    cache = build / "CMakeCache.txt"
    if cache.is_file():
        text = cache.read_text(errors="replace")
        root = game.resolve().as_posix()
        parts += sorted(f"{k}={v.strip()}" for k, t, v in
                        re.findall(r"^([A-Za-z_][A-Za-z0-9_]*):(BOOL|STRING|FILEPATH)=(.*)$", text, re.M)
                        if not (t == "FILEPATH" and not k.startswith("CMAKE_")) and "_DIR" not in k
                        and k != "CMAKE_INSTALL_PREFIX" and root not in v.replace("\\", "/"))
    for f in sorted((build / "CMakeFiles").glob("*/CMake*Compiler.cmake")):
        parts += [l for l in f.read_text(errors="replace").splitlines()
                  if re.match(r"set\(CMAKE_\w+_COMPILER_(ID|VERSION|ARCHITECTURE_ID) ", l)]
    return hashlib.sha1("\n".join(parts).encode()).hexdigest()


def _locked(fn):
    """fn(registry dict) -> result, under a lock file beside the registry, written back atomically."""
    p = registry_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p.with_suffix(".lock"), "a+") as lk:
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
            reg = json.loads(p.read_text(encoding="utf-8")) if p.is_file() else {}
        except ValueError:
            reg = {}
        reg.setdefault("inputs", {})
        reg.setdefault("alias", {})
        out = fn(reg)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(reg, indent=1), encoding="utf-8")
        os.replace(tmp, p)
        return out


def register(game: Path, build: Path, exes: list[Path]) -> dict[str, str]:
    """After a good build: {exe name: the SHA-1 it is keyed by}. Never raises."""
    try:
        key = inputs_key(game, build)
    except Exception:   # noqa: BLE001
        return {}

    def put(reg: dict) -> dict[str, str]:
        out = {}
        for exe in exes:
            sha = file_sha(exe)
            if not sha:
                continue
            k = hashlib.sha1(f"{key}|{exe.name}".encode()).hexdigest()
            first = reg["inputs"].setdefault(k, {"sha1": sha, "size": exe.stat().st_size, "name": exe.name})
            canon = first["sha1"] if first["size"] == exe.stat().st_size and first["name"] == exe.name else sha
            if canon != sha:
                reg["alias"][sha] = canon
            out[exe.name] = canon
        return out
    try:
        return _locked(put)
    except Exception:   # noqa: BLE001
        return {}


def canonical(exe: Path) -> str | None:
    """The SHA-1 a runner is keyed by: its build's canonical one when registered, else its own."""
    sha = file_sha(exe)
    if sha is None:
        return None
    p = registry_path()
    try:
        reg = json.loads(p.read_text(encoding="utf-8")) if p.is_file() else {}
    except ValueError:
        reg = {}
    return (reg.get("alias") or {}).get(sha, sha)
