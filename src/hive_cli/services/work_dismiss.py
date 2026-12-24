"""Dismissal records: `hive work dismiss` sets one finding aside, `hive
work undismiss` takes that back.

A record sits beside the artifact it is about, written once:

    <step path>/<round>-<attempt>.<hash>.dismissed.json        the first
    <step path>/<round>-<attempt>.<hash>.2.undismissed.json    then undone
    <step path>/<round>-<attempt>.<hash>.3.dismissed.json      and again

with JSON `{"id", "at", "reason"}` and <hash> = sha256(finding id)[:16].
Finding ids are an agent's free text, so they never name a path: the hash
does, and the id inside must hash to it. The names match none of the
artifact, log or answer patterns. Per finding the highest number wins: odd
is a dismissal, even an undismissal. Clocks never decide. The stores'
`all()` overlay the result (artifacts.with_dismissed), so every reader sees
those findings as `dismissed`.

The s3 store keeps every record in the bucket and mirrors them, so gate
steps (no S3 keys) and other hosts see them too. The local store deletes
the records of a finding to undo a dismissal. On the forge store a
dismissal is a resolved review thread (work_github_dismiss); its mirror
gets first records that match (`sync_local`).
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
from collections.abc import Collection, Iterable, Iterator
from pathlib import Path

from ..work.artifacts import Dismissal

SUFFIX = ".dismissed.json"
UNDO_SUFFIX = ".undismissed.json"
_NAME = re.compile(
    r"(?P<round>\d+)-(?P<attempt>\d+)\.(?P<hash>[0-9a-f]{16})"
    r"(?:\.(?P<seq>[1-9]\d*))?\.(?P<kind>dismissed|undismissed)\.json"
)
Key = tuple[str, int, int]  # (step, round, attempt)
Record = tuple[Dismissal, int]  # (the finding, n); odd n: dismissed


def id_hash(finding_id: str) -> str:
    return hashlib.sha256(finding_id.encode("utf-8")).hexdigest()[:16]


def _suffix(seq: int) -> str:
    return SUFFIX if seq % 2 else UNDO_SUFFIX


def rel_path(key: Key, finding_id: str, seq: int = 1) -> str:
    step, round_, attempt = key
    number = f".{seq}" if seq > 1 else ""
    name = f"{round_}-{attempt}.{id_hash(finding_id)}{number}{_suffix(seq)}"
    return f"{step}/{name}"


def record(finding_id: str, reason: str, at: str) -> str:
    return json.dumps({"id": finding_id, "at": at, "reason": reason}) + "\n"


def read_record(rel: str, text: str) -> Record | None:
    """The record a file holds; None when its name or content is not one (a
    damaged file, an id that does not match the name, a number that does
    not go with its kind)."""
    step, _, name = rel.rpartition("/")
    match = _NAME.fullmatch(name)
    if not step or not match:
        return None
    try:
        data = json.loads(text)
    except ValueError:
        return None
    fid = data.get("id") if isinstance(data, dict) else None
    if not isinstance(fid, str):
        return None
    key, seq = (
        (step, int(match["round"]), int(match["attempt"])),
        int(match["seq"] or 1),
    )
    if rel_path(key, fid, seq) != rel:
        return None
    return (*key, fid), seq


def newest(records: Iterable[Record]) -> set[Dismissal]:
    """The findings whose newest record is a dismissal."""
    last: dict[Dismissal, int] = {}
    for mark, seq in records:
        last[mark] = max(seq, last.get(mark, 0))
    return {mark for mark, seq in last.items() if seq % 2}


def next_seq(records: Iterable[Record], mark: Dismissal) -> int:
    """The number of this finding's next record; 1 when it has none."""
    return 1 + max((seq for m, seq in records if m == mark), default=0)


def record_paths(run_dir: Path) -> list[Path]:
    """The files of a run folder named like a record. A step's name may end
    in a record's suffix, so folders match the glob too: they are not."""
    if not run_dir.is_dir():
        return []
    return [
        path
        for path in run_dir.rglob("*dismissed.json")
        if _NAME.fullmatch(path.name) and path.is_file()
    ]


def _files(run_dir: Path) -> Iterator[tuple[Path, Record | None]]:
    """Every record file of a run folder; None for a bad one."""
    for path in record_paths(run_dir):
        rel = path.relative_to(run_dir).as_posix()
        try:
            yield path, read_record(rel, path.read_text("utf-8"))
        except OSError, UnicodeDecodeError:
            yield path, None


def marks(run_dir: Path) -> set[Dismissal]:
    """What is dismissed in a run folder. Never raises: a bad file is
    skipped."""
    return newest(rec for _, rec in _files(run_dir) if rec is not None)


def put_local(run_dir: Path, key: Key, finding_id: str, text: str) -> None:
    """Write a first record; FileExistsError when it is there already."""
    path = run_dir / rel_path(key, finding_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(text)


def delete_local(run_dir: Path, key: Key, finding_id: str) -> None:
    """Delete every record of a finding; FileNotFoundError when none."""
    mark = (*key, finding_id)
    found = [path for path, rec in _files(run_dir) if rec and rec[0] == mark]
    if not found:
        raise FileNotFoundError(run_dir / rel_path(key, finding_id))
    for path in found:
        path.unlink(missing_ok=True)


def sync_local(run_dir: Path, want: Collection[Dismissal]) -> None:
    """Make a forge mirror (or copy) hold a first record for each finding in
    `want` and no other record: its dismissals live on the forge. A record
    that is there already keeps its reason."""
    kept = set()
    for path, rec in _files(run_dir):
        if rec is not None and rec[1] == 1 and rec[0] in want:
            kept.add(rec[0])
        else:
            path.unlink(missing_ok=True)
    for step, round_, attempt, fid in set(want) - kept:
        with contextlib.suppress(FileExistsError):  # another process was first
            put_local(run_dir, (step, round_, attempt), fid, record(fid, "", ""))
