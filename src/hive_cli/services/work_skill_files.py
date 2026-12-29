"""Filesystem work for `hive work skill`: digest a skill copy, and clean up
after an interrupted install. No printing.

Ctrl+C between the two renames of work_skill._write_copy keeps its hidden
staging folder, which holds the previous copy. The next install puts that
copy back (target missing) or deletes it (target present), but only when the
folder's layout and digests prove that hive made it. `preview` tells `status`
what the next install would do; `purge` deletes, for `remove`, every staging
folder that holds only untouched hive copies."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

from ..core import paths

# tempfile.mkdtemp's random part.
_RANDOM = r"[a-z0-9_]{8}"
MARKER = ".hive-skill.json"  # in every copy hive writes
# Names the digest and the copy skip: hive's marker and Finder/Python litter.
# Any other file, hidden or not, counts, so a user's .notes marks the copy
# modified instead of being deleted with a stale copy.
IGNORED = frozenset({MARKER, ".DS_Store", "__pycache__"})


@dataclass(frozen=True)
class Leftover:
    target: Path  # the skill folder the staging dir belonged to
    staging: Path  # the hidden folder the install left
    # "restored" (to `target`) | "deleted" | "left" (untouched); preview() uses
    # the same values for what recover() would do.
    action: str


def staging_prefix(t: Path) -> str:
    """The mkdtemp prefix of the staging dirs for target `t`."""
    return f".{t.name}."


def tree_digest(root: Path) -> str:
    """sha256 over sorted relative paths and bytes; `IGNORED` names skipped."""
    h = hashlib.sha256()
    files = sorted(
        p
        for p in root.rglob("*")
        if p.is_file() and IGNORED.isdisjoint(p.relative_to(root).parts)
    )
    for p in files:
        rel = p.relative_to(root).as_posix()
        h.update(rel.encode() + b"\0")
        h.update(p.read_bytes() + b"\0")
    return "sha256:" + h.hexdigest()


def _modes(root: Path) -> dict[Path, int]:
    """Every path under `root` with its own mode, links not followed. Unlike
    rglob, a folder or an entry hive cannot read raises OSError."""
    out: dict[Path, int] = {}
    todo = [root]
    while todo:
        folder = todo.pop()
        for name in os.listdir(folder):
            p = folder / name
            out[p] = p.lstat().st_mode
            if stat.S_ISDIR(out[p]):
                todo.append(p)
    return out


def _untouched_copy(folder: Path) -> bool:
    """`folder` holds what hive wrote and nothing else: its digest is the one
    in its marker, and the digest covers every other file."""
    marker = folder / MARKER
    modes = _modes(folder)
    # Never open a marker that is no regular file: a FIFO would block.
    if not stat.S_ISREG(modes.pop(marker, 0)):
        return False
    for p, mode in modes.items():
        if p.name in IGNORED or not (stat.S_ISREG(mode) or stat.S_ISDIR(mode)):
            return False
    recorded = json.loads(marker.read_text())["digest"]
    return recorded == tree_digest(folder)


def _parts(staging: Path) -> set[str]:
    """Which of `old` and `new` are in `staging`; empty when anything else
    is, or when there is a symlink at any depth."""
    if staging.is_symlink() or any(map(stat.S_ISLNK, _modes(staging).values())):
        return set()
    names = {p.name for p in staging.iterdir()}
    return names if names <= {"old", "new"} else set()


def _proves(check: Callable[[Path], bool], staging: Path) -> bool:
    """`check(staging)`; a folder hive cannot read proves nothing."""
    try:
        return check(staging)
    except OSError, ValueError, KeyError, TypeError:
        return False


def _restorable(staging: Path) -> bool:
    """Target missing: the state between the two renames. `old` may hold
    edits, since a restore keeps them."""
    return _parts(staging) == {"old", "new"} and _untouched_copy(staging / "new")


def _deletable(staging: Path) -> bool:
    """Hive wrote every file in `staging`, and none was edited."""
    parts = _parts(staging)
    return bool(parts) and all(_untouched_copy(staging / name) for name in parts)


def _candidates(t: Path) -> list[Path]:
    """Folders next to `t` with a staging dir's name, newest first."""
    if not t.parent.is_dir():
        return []
    pattern = re.compile(re.escape(staging_prefix(t)) + _RANDOM)
    found = [p for p in t.parent.iterdir() if pattern.fullmatch(p.name) and p.is_dir()]
    return sorted(found, key=lambda p: (p.lstat().st_mtime, p.name), reverse=True)


def _delete(staging: Path) -> None:
    # `new` first: with `new` gone, a half deleted `old` is never restored.
    for name in ("new", "old"):
        if paths.present(staging / name):
            shutil.rmtree(staging / name)
    staging.rmdir()  # fails, rather than deletes, if something else came in


def _pick_restore(t: Path, found: list[Path]) -> Path | None:
    """The staging dir whose `old` goes back to `t`: the newest one that
    proves restorable, and only while nothing is at `t`."""
    if paths.present(t):
        return None
    return next((p for p in found if _proves(_restorable, p)), None)


def recover(t: Path) -> Iterator[Leftover]:
    """Clean up after an interrupted install at `t`. Target missing: the
    newest previous copy moves back. Then every folder that holds only files
    hive wrote is deleted. A folder hive cannot prove it made stays as it is.
    A generator: a restore is reported before the deletes, which may fail.
    Raises OSError; the caller wraps it."""
    found = _candidates(t)
    restored = _pick_restore(t, found)
    if restored is not None:
        os.replace(restored / "old", t)
        yield Leftover(t, restored, "restored")
    for staging in found:
        if not paths.present(t) or not _proves(_deletable, staging):
            yield Leftover(t, staging, "left")
            continue
        _delete(staging)
        if staging != restored:
            yield Leftover(t, staging, "deleted")


def preview(t: Path) -> list[Leftover]:
    """What `recover(t)` would do now, in the same order; changes nothing.
    Raises OSError; the caller wraps it."""
    found = _candidates(t)
    restored = _pick_restore(t, found)
    out = [] if restored is None else [Leftover(t, restored, "restored")]
    has_target = restored is not None or paths.present(t)
    for staging in found:
        if staging == restored:
            continue  # recover deletes its remains without a second record
        ok = has_target and _proves(_deletable, staging)
        out.append(Leftover(t, staging, "deleted" if ok else "left"))
    return out


def purge(t: Path) -> Iterator[Leftover]:
    """For `hive work skill remove`: delete each staging dir next to `t` that
    holds only untouched hive copies, whatever is at `t`. Never restores;
    every other folder stays as it is and is reported as "left".
    A generator. Raises OSError; the caller wraps it."""
    for staging in _candidates(t):
        if not _proves(_deletable, staging):
            yield Leftover(t, staging, "left")
            continue
        _delete(staging)
        yield Leftover(t, staging, "deleted")
