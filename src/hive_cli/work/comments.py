"""Forge comment codec: what `hive work` writes into ticket and PR comments.

Pure text in, text out; no forge calls. Every comment hive owns starts with
a hidden marker, `<!-- hive:<kind> {json} -->`, so the runner finds its own
comments. An artifact's text goes in a `<details>` block; one that does not
fit in a comment (65,536 characters, wrapper included) is split into
numbered parts that are joined again on read.
"""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Iterable
from typing import Any

from .artifacts import Artifact, ArtifactMeta

LIMIT = 65_536  # GitHub's longest comment body, in characters
VERSION = 1
_MARKER = re.compile(r"\A<!-- hive:(?P<kind>[a-z_]+) (?P<data>.*?) -->", re.DOTALL)
_CLOSE = "\n\n</details>\n"


def _json(data: Any) -> str:
    """JSON that cannot end the HTML comment it sits in."""
    text = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    return text.replace("&", "\\u0026").replace("<", "\\u003c").replace(">", "\\u003e")


def marker(kind: str, data: Any) -> str:
    return f"<!-- hive:{kind} {_json(data)} -->"


def read_marker(body: str) -> tuple[str, Any] | None:
    """(kind, data) of a comment that starts with a hive marker, else None."""
    match = _MARKER.match(body)
    if not match:
        return None
    try:
        return match["kind"], json.loads(match["data"])
    except ValueError:
        return None


def without_marker(body: str) -> str:
    """The text after a leading hive marker (the body itself if none)."""
    match = _MARKER.match(body)
    return body[match.end() :] if match else body


# ---------------------------------------------------------------------------
# Artifacts
# ---------------------------------------------------------------------------


def _title(meta: ArtifactMeta, part: int, parts: int) -> str:
    title = f"{meta.step} · round {meta.round}, attempt {meta.attempt}: {meta.outcome}"
    return f"{title} (part {part}/{parts})" if parts > 1 else title


# The frontmatter travels in the text, hidden in an HTML comment, so it
# splits over parts like the body does (findings can be long).
_META_OPEN, _META_CLOSE = "<!-- hive:meta ", " -->\n"


def _head(
    artifact: Artifact, lens: tuple[int, int], part: int, parts: int, wid: str
) -> str:
    m = artifact.meta
    data: dict[str, Any] = {
        "v": VERSION,
        "key": [m.step, m.round, m.attempt],
        "w": wid,  # one id per write: parts of two writes never mix
        "part": part,
        "parts": parts,
    }
    if part == 1:
        data["meta_len"], data["body_len"] = lens
    summary = _title(m, part, parts)
    return f"{marker('artifact', data)}\n<details><summary>{summary}</summary>\n\n"


def _chunks(
    artifact: Artifact, text: str, lens: tuple[int, int], parts: int, wid: str
) -> list[str]:
    out, pos, part = [], 0, 1
    while pos < len(text) or part == 1:
        head = _head(artifact, lens, part, parts, wid)
        room = LIMIT - len(head) - len(_CLOSE)
        if room <= 0:
            raise ValueError("artifact metadata does not fit in one comment")
        out.append(head + text[pos : pos + room] + _CLOSE)
        pos += room
        part += 1
    return out


def _lf(text: str) -> str:
    return text.replace("\r\n", "\n")


def encode_artifact(
    artifact: Artifact, log: str | None, write_id: str | None = None
) -> list[str]:
    """Comment bodies for one artifact (and its log), in part order. Line
    ends are LF: what a forge sends back must decode to the same text."""
    wid = write_id or uuid.uuid4().hex[:8]
    artifact, log = normalize(artifact, log)
    meta = artifact.meta.model_dump(by_alias=True, exclude_none=True)
    head = f"{_META_OPEN}{_json(meta)}{_META_CLOSE}"
    text = head + artifact.body + (log or "")
    lens = (len(head), len(artifact.body) if log is not None else -1)
    parts = 1
    while True:  # the part count is in every head; settle it
        out = _chunks(artifact, text, lens, parts, wid)
        if len(out) == parts:
            return out
        parts = len(out)


def normalize(artifact: Artifact, log: str | None) -> tuple[Artifact, str | None]:
    """The artifact as a forge gives it back: LF line ends."""
    body = _lf(artifact.body)
    return artifact.model_copy(update={"body": body}), None if log is None else _lf(log)


def artifact_key(body: str) -> tuple[str, int, int] | None:
    found = read_marker(body)
    if not found or found[0] != "artifact":
        return None
    try:
        step, round_, attempt = found[1]["key"]
        return str(step), int(round_), int(attempt)
    except KeyError, TypeError, ValueError:
        return None


def _content(body: str) -> str | None:
    """The text inside <details>. Tolerates CRLF and a dropped last newline."""
    body = _lf(body)
    start = body.find("</summary>\n\n")
    close = _CLOSE if body.endswith(_CLOSE) else _CLOSE.rstrip("\n")
    if start < 0 or not body.endswith(close):
        return None
    return body[start + len("</summary>\n\n") : -len(close)]


def _part(body: str) -> tuple[tuple, int, int, dict, str] | None:
    """(key, part, parts, marker data, content) of one artifact comment."""
    found = read_marker(body)
    key = artifact_key(body)
    content = _content(body)
    if not found or key is None or content is None:
        return None
    data = found[1]
    part, parts = data.get("part"), data.get("parts")
    if not (isinstance(part, int) and isinstance(parts, int) and 1 <= part <= parts):
        return None
    return key, part, parts, data, content


def _join(parts: dict[int, tuple[dict, str]]) -> tuple[Artifact, str | None] | None:
    first = parts.get(1)
    if not first or not isinstance(first[0].get("meta_len"), int):
        return None
    total = first[0]["parts"]
    if sorted(parts) != list(range(1, total + 1)):
        return None  # a part is missing: not readable yet
    text = "".join(parts[i][1] for i in range(1, total + 1))
    head, text = text[: first[0]["meta_len"]], text[first[0]["meta_len"] :]
    if not (head.startswith(_META_OPEN) and head.endswith(_META_CLOSE)):
        return None
    try:
        raw = json.loads(head[len(_META_OPEN) : -len(_META_CLOSE)])
        meta = ArtifactMeta.model_validate(raw)
    except ValueError:  # bad JSON, or a ValidationError
        return None
    body_len = first[0].get("body_len", -1)
    if body_len < 0:
        return Artifact(meta=meta, body=text), None
    return Artifact(meta=meta, body=text[:body_len]), text[body_len:]


def decode_artifacts(
    found: Iterable[tuple[int, str]],
) -> list[tuple[Artifact, str | None]]:
    """Artifacts from (comment id, body) pairs, in any order. Parts join
    only within one write. A key written twice keeps its oldest complete
    write; damaged or partial writes are skipped."""
    writes: dict[tuple, dict[int, tuple[dict, str]]] = {}  # (key, write id)
    for _, body in sorted(found, key=lambda item: item[0]):
        got = _part(body)
        if got is None:
            continue
        key, part, _, data, content = got
        writes.setdefault((key, data.get("w")), {}).setdefault(part, (data, content))
    out: dict[tuple, tuple[Artifact, str | None]] = {}
    for (key, _), parts in writes.items():  # oldest write first
        if key not in out:
            joined = _join(parts)
            if joined:
                out[key] = joined
    return list(out.values())


# ---------------------------------------------------------------------------
# The run's status comment
# ---------------------------------------------------------------------------


def status_body(run_id: str, metas: Iterable[ArtifactMeta]) -> str:
    """One status comment per run: each step's latest outcome."""
    latest: dict[str, ArtifactMeta] = {}
    for m in sorted(metas, key=lambda m: (m.round, m.attempt)):
        latest[m.step] = m
    rows = [
        f"| {m.step} | {m.round} | {m.attempt} | {m.outcome} |"
        for m in sorted(latest.values(), key=lambda m: m.created)
    ]
    table = "\n".join(
        ["| Step | Round | Attempt | Outcome |", "|---|---|---|---|", *rows]
    )
    head = marker("status", {"run": run_id})
    return f"{head}\n**hive work** run `{run_id}`\n\n{table}\n"
