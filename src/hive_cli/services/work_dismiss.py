"""Dismissal records: `hive work dismiss` sets one finding aside.

A record sits beside the artifact it is about, written once:

    <step path>/<round>-<attempt>.<sha256(finding id)[:16]>.dismissed.json

with JSON `{"id", "at", "reason"}`. Finding ids are an agent's free text,
so they never name a path: the hash does, and the id inside must hash to
it. The name matches none of the artifact, log or answer patterns. The
stores' `all()` overlay the records (artifacts.with_dismissed), so every
reader sees those findings as `dismissed`. The s3 store keeps records in
the bucket and mirrors them, so gate steps (no S3 keys) and other hosts
see them too.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path

from ..work.artifacts import Dismissal

SUFFIX = ".dismissed.json"
_NAME = re.compile(
    r"(?P<round>\d+)-(?P<attempt>\d+)\.(?P<hash>[0-9a-f]{16})\.dismissed\.json"
)


def id_hash(finding_id: str) -> str:
    return hashlib.sha256(finding_id.encode("utf-8")).hexdigest()[:16]


def rel_path(key: tuple[str, int, int], finding_id: str) -> str:
    step, round_, attempt = key
    return f"{step}/{round_}-{attempt}.{id_hash(finding_id)}{SUFFIX}"


def record(finding_id: str, reason: str, at: str) -> str:
    return json.dumps({"id": finding_id, "at": at, "reason": reason}) + "\n"


def read(rel: str, text: str) -> Dismissal | None:
    """The dismissal a record holds; None when its name or content is not
    one (a damaged file, an id that does not match the name)."""
    step, _, name = rel.rpartition("/")
    match = _NAME.fullmatch(name)
    if not step or not match:
        return None
    try:
        data = json.loads(text)
    except ValueError:
        return None
    fid = data.get("id") if isinstance(data, dict) else None
    if not isinstance(fid, str) or id_hash(fid) != match["hash"]:
        return None
    return step, int(match["round"]), int(match["attempt"]), fid


def marks(run_dir: Path) -> set[Dismissal]:
    """Every dismissal in a run folder. Never raises: a bad file is skipped."""
    if not run_dir.is_dir():
        return set()
    out = set()
    for path in run_dir.rglob(f"*{SUFFIX}"):
        try:
            mark = read(path.relative_to(run_dir).as_posix(), path.read_text("utf-8"))
        except OSError, UnicodeDecodeError:
            continue
        if mark is not None:
            out.add(mark)
    return out


def put_local(
    run_dir: Path, key: tuple[str, int, int], finding_id: str, text: str
) -> None:
    """Write a record once; FileExistsError when it is there already."""
    path = run_dir / rel_path(key, finding_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(text)
