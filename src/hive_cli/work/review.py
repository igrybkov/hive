"""Findings on a pull request, and its review threads: pure rules.

What `work_reports` posts after each loop pass, and what `hive work fix`
hands to the fixer. No forge calls here; the adapters
(services/work_github_reviews.py, services/work_gitea_reviews.py) do the
I/O. Where a forge cannot resolve threads (Forgejo, older Gitea), hive's
won't-fix review carries a `hive:retired` marker naming them.

hive's review comments start with a marker naming the result they come
from (`hive:finding {"key": [step, round, attempt], "id": "F1"}`), and so
does the review body (`hive:review {"key": [...]}`). Keys are full store
paths (a `states:` run's `<state>@<visit>/...` included).

A thread is an *agent thread* only when hive's account wrote every comment
in it, each with a hive marker, and the first one is a finding. Any other
comment (a writer's reply, the user's own unmarked comment) makes it a
person's thread: hive never resolves or minimizes those.

A hive finding thread that a writer resolved, and whose first comment is
not minimized, is a person's dismissal of that finding
(`forge_dismissals`): when hive retires a thread it always minimizes its
own comments there.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from . import comments, engine, states
from .artifacts import (
    COMMIT,
    FATAL_ERRORS,
    RECORD_KINDS,
    STOPPED,
    Artifact,
    ArtifactMeta,
    Dismissal,
    Finding,
)
from .models import Fix, ParallelBlock, StepsBlock, Workflow
from .ports import Key, ReviewThread, ThreadComment

FIX_STEP = "@fix"  # `hive work fix`: not a valid step name, like @restart
THREAD_TEXT = 4000  # characters of one thread the fixer gets at most
DESCRIPTION = 140  # GitHub's longest commit status description
_HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")


# ---------------------------------------------------------------------------
# Markers and bodies
# ---------------------------------------------------------------------------


def finding_marker(key: Key, finding: Finding) -> str:
    return comments.marker("finding", {"key": list(key), "id": finding.id})


def finding_comment(key: Key, finding: Finding) -> str:
    category = f" · {finding.category}" if finding.category else ""
    head = f"**{finding.severity}**{category}"
    return f"{finding_marker(key, finding)}\n{head}\n\n{finding.body}"


def reply_body(key: Key, sha: str) -> str:
    """hive's reply on a thread it retires: which commit the newer result
    `key` reviewed. Its `hive:reply` marker keeps the thread hive's own."""
    head = comments.marker("reply", {"key": list(key)})
    return (
        f"{head}\nReviewed again at `{sha[:12]}` ({key[0]}, round {key[1]}), so "
        "hive resolved this thread. A problem that is still there has a new "
        "comment.\n"
    )


def dismissed_body(key: Key, finding_id: str, reason: str) -> str:
    """hive's reply when a person dismisses a finding (`hive work dismiss`)."""
    head = comments.marker("dismissed", {"key": list(key), "id": finding_id})
    why = f": {reason.strip()}" if reason.strip() else "."
    return f"{head}\nDismissed with `hive work dismiss`{why}\n"


def _where(finding: Finding) -> str:
    line = finding.line
    if isinstance(line, list):
        return f"{finding.path}:{line[0]}-{line[1]}"
    return f"{finding.path}:{line}" if line else finding.path


def review_body(key: Key, title: str, unplaced: Sequence[Finding]) -> str:
    """The review's body: its marker, a title, and the findings that have no
    place on the diff."""
    head = comments.marker("review", {"key": list(key)})
    lines = [head, title]
    if unplaced:
        lines.append("")
        lines += [f"- `{_where(f)}` **{f.severity}** {f.body}" for f in unplaced]
    return "\n".join(lines) + "\n"


def retired_marker(ids: Sequence[str]) -> str:
    """Where a forge cannot resolve threads (Forgejo, older Gitea): the
    marker of hive's won't-fix review, naming the threads it retires."""
    return comments.marker("retired", {"threads": [str(i) for i in ids]})


def retired_ids(body: str) -> set[str]:
    """The thread ids a `hive:retired` marker names; empty for other text."""
    found = comments.read_marker(body)
    if not found or found[0] != "retired" or not isinstance(found[1], dict):
        return set()
    ids = found[1].get("threads")
    return {str(i) for i in ids} if isinstance(ids, list) else set()


def retired_body(threads: Sequence[ReviewThread]) -> str:
    """hive's won't-fix review body: the marker, why, and each thread."""
    lines = [
        retired_marker([t.id for t in threads]),
        "Won't fix: a newer round of the same review replaced these threads.",
    ]
    for t in threads:
        where = f"{t.path}:{t.line}" if t.line else t.path
        root = t.comments[0].body if t.comments else ""
        text = comments.without_marker(root).strip()
        first = text.splitlines()[0] if text else ""
        lines.append(f"- `{where}` {first}".rstrip())
    return "\n".join(lines) + "\n"


def posted_key(body: str, kind: str | None = None) -> Key | None:
    """The key of a `hive:review` or `hive:finding` marker (only `kind`'s
    when given); None for any other text."""
    found = comments.read_marker(body)
    if not found or found[0] not in ("review", "finding"):
        return None
    if kind and found[0] != kind:
        return None
    key = (found[1] or {}).get("key") if isinstance(found[1], dict) else None
    if not (isinstance(key, list) and len(key) == 3):
        return None
    step, round_, attempt = key
    if not (isinstance(step, str) and isinstance(round_, int)):
        return None
    if not isinstance(attempt, int):
        return None
    return (step, round_, attempt)


# ---------------------------------------------------------------------------
# Placing findings on the diff
# ---------------------------------------------------------------------------


def right_lines(patch: str) -> set[int]:
    """The new-file line numbers a unified diff patch shows (added and
    context lines): where a review comment may sit."""
    out: set[int] = set()
    line = 0
    for text in patch.splitlines():
        hunk = _HUNK.match(text)
        if hunk:
            line = int(hunk[1])
        elif text.startswith(("+", " ")) and line:
            out.add(line)
            line += 1
    return out


def _diff_path(section: list[str]) -> str | None:
    """The new path of one file's section of a full diff (the old one for
    a deletion)."""
    old = None
    for text in section:
        if text.startswith("rename to "):
            return text.removeprefix("rename to ")
        if text.startswith("+++ b/"):
            return text.removeprefix("+++ b/")
        if text.startswith("--- a/"):
            old = text.removeprefix("--- a/")
    if old is not None:
        return old
    head = section[0].removeprefix("diff --git ") if section else ""
    _, sep, right = head.partition(" b/")
    return right if sep else None


def diff_files(diff: str) -> dict[str, set[int] | None]:
    """A pull request's full diff (`git diff`'s format) as `place` takes it:
    each file and its new-side lines. A file with no new lines to comment
    on (deleted, binary, mode only) is None."""
    out: dict[str, set[int] | None] = {}
    sections: list[list[str]] = []
    for text in diff.splitlines():
        if text.startswith("diff --git "):
            sections.append([text])
        elif sections:
            sections[-1].append(text)
    for section in sections:
        path = _diff_path(section)
        if path is None:
            continue
        hunks = any(_HUNK.match(t) for t in section)
        deleted = "+++ /dev/null" in section
        out[path] = right_lines("\n".join(section)) if hunks and not deleted else None
    return out


@dataclass(frozen=True)
class Placement:
    line: list[Finding] = field(default_factory=list)  # on diff lines
    file: list[Finding] = field(default_factory=list)  # on the file
    body: list[Finding] = field(default_factory=list)  # in the review body


def span(finding: Finding) -> tuple[int, int] | None:
    line = finding.line
    if line is None:
        return None
    return (line[0], line[1]) if isinstance(line, list) else (line, line)


def place(
    findings: Iterable[Finding], files: Mapping[str, set[int] | None]
) -> Placement:
    """Where each finding goes. `files`: the pull request's files and their
    diff lines (None: in the diff without a patch, a binary or huge file).
    Every line of a finding in the diff: a line comment. The file in the
    diff otherwise: a file comment. The file not in the diff: the body."""
    out = Placement()
    for finding in findings:
        if finding.path not in files:
            out.body.append(finding)
            continue
        lines, where = files[finding.path], span(finding)
        inside = (
            lines is not None
            and where is not None
            and all(n in lines for n in range(where[0], where[1] + 1))
        )
        (out.line if inside else out.file).append(finding)
    return out


# ---------------------------------------------------------------------------
# Threads
# ---------------------------------------------------------------------------


def base_path(step: str) -> str:
    """A step path without its state visit: `dev@2/verify/review` gives
    `dev/verify/review`; a plain path stays."""
    split = states.split_artifact_step(step)
    return f"{split[0]}/{split[2]}" if split else step


def is_agent_thread(thread: ReviewThread) -> bool:
    if not thread.comments:
        return False
    root = thread.comments[0]
    if posted_key(root.body, "finding") is None:
        return False
    return all(c.hive for c in thread.comments)


def superseded(
    threads: Iterable[ReviewThread], latest: Mapping[str, Key]
) -> list[ReviewThread]:
    """Unresolved agent threads that a newer result of the same step
    replaced: `latest` maps a base path to its newest pass/fail result."""
    out = []
    for thread in threads:
        if thread.resolved or not is_agent_thread(thread):
            continue
        key = posted_key(thread.comments[0].body, "finding")
        assert key is not None  # is_agent_thread checked it
        newest = latest.get(base_path(key[0]))
        if newest is not None and newest != key:
            out.append(thread)
    return out


def finding_of(thread: ReviewThread) -> Dismissal | None:
    """(step, round, attempt, finding id) of a thread hive started with a
    finding comment; None for any other thread."""
    root = thread.comments[0] if thread.comments else None
    key = posted_key(root.body, "finding") if root and root.hive else None
    if root is None or key is None:
        return None
    data = (comments.read_marker(root.body) or ("", {}))[1]
    fid = data.get("id")
    return (*key, fid) if isinstance(fid, str) else None


def says_dismissed(comment: ThreadComment) -> bool:
    """hive's reply of a `hive work dismiss` (dismissed_body)."""
    found = comments.read_marker(comment.body) if comment.hive else None
    return found is not None and found[0] == "dismissed"


def forge_dismissals(threads: Iterable[ReviewThread]) -> set[Dismissal]:
    """Findings a person set aside on the forge: hive's finding threads that
    a writer resolved (a pull request's author may resolve without write
    access: that is none). An app's own resolve names nobody, so there
    `hive work dismiss` shows by its marked reply; an undismiss minimizes
    that reply. Anyone may have replied. A minimized first comment means
    hive retired the thread: not a dismissal."""
    out = set()
    for thread in threads:
        mark = finding_of(thread)
        if mark is None or not thread.resolved or thread.comments[0].minimized:
            continue
        by_hive = not thread.resolved_by and any(
            says_dismissed(c) and not c.minimized for c in thread.comments
        )
        if thread.resolver_writes or by_hive:
            out.add(mark)
    return out


def finding_threads(
    threads: Iterable[ReviewThread], key: Key, finding_id: str
) -> list[ReviewThread]:
    """hive's threads of this finding."""
    return [t for t in threads if finding_of(t) == (*key, finding_id)]


def _age(meta: ArtifactMeta) -> tuple:
    """Sorts results of one step, oldest first. `created` has whole seconds,
    so the state visit, epoch, round and attempt settle a tie."""
    split = states.split_artifact_step(meta.step)
    visit = split[1] if split else 0
    return (meta.created, visit, meta.epoch, meta.round, meta.attempt)


def predecessor(metas: Iterable[ArtifactMeta], new: ArtifactMeta) -> Key | None:
    """The result `new` replaces on the forge: the newest earlier result of
    the same step, in any visit of its state (base_path). Restart and state
    records replace nothing, and nothing replaces them."""
    if new.kind in RECORD_KINDS:
        return None
    base = base_path(new.step)
    older = [
        m
        for m in metas
        if m.key != new.key and m.kind not in RECORD_KINDS and base_path(m.step) == base
    ]
    return max(older, key=_age).key if older else None


def fixable(threads: Iterable[ReviewThread]) -> tuple[list[ReviewThread], int]:
    """(unresolved threads the fixer gets, how many were left out). A
    thread counts when hive or a writer started it (in token mode the
    user's own unmarked threads are a writer's); readers' and bots' never
    do. Who replied does not matter: thread_vars keeps only hive's and
    writers' comments."""
    counted, skipped = [], 0
    for thread in threads:
        if thread.resolved or not thread.comments:
            continue
        root = thread.comments[0]
        if root.hive or root.writer:
            counted.append(thread)
        else:
            skipped += 1
    return counted, skipped


@dataclass(frozen=True)
class ThreadVars:
    """A thread as the fixer's prompt shows it (`threads` in templates)."""

    number: int
    path: str
    line: int | None
    author: str
    outdated: bool
    text: str


def thread_vars(threads: Sequence[ReviewThread]) -> tuple[ThreadVars, ...]:
    out = []
    for number, thread in enumerate(threads, 1):
        parts = [
            f"{c.author}: {comments.without_marker(c.body).strip()}"
            for c in thread.comments
            # A reader's reply never reaches an agent. Nor does hive's
            # dismissed reply: in an open thread, that was undone since.
            if (c.hive or c.writer) and not says_dismissed(c)
        ]
        text = "\n".join(parts)
        if len(text) > THREAD_TEXT:
            text = text[: THREAD_TEXT - 1] + "…"
        root = thread.comments[0].author if thread.comments else ""
        out.append(
            ThreadVars(number, thread.path, thread.line, root, thread.outdated, text)
        )
    return tuple(out)


# ---------------------------------------------------------------------------
# `hive work fix`
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FixRequest:
    threads: tuple[ThreadVars, ...]
    loop_top: str  # the top-level step whose block reruns after the fix


def _loops(steps: Sequence[Any], prefix: str) -> Iterable[tuple[str, Any]]:
    for step in steps:
        path = f"{prefix}{step.name}"
        if isinstance(step, (StepsBlock, ParallelBlock)):
            if step.loop and step.loop.fix:
                yield path, step.loop.fix
            children = step.steps if isinstance(step, StepsBlock) else step.parallel
            yield from _loops(children, f"{path}/")


def fix_loop(workflow: Workflow) -> tuple[str, str, Fix] | None:
    """(top-level step, loop path, its fixer) of the workflow's first loop
    with a `fix:`; a workflow-level loop has path ""."""
    if workflow.loop and workflow.loop.fix and workflow.steps:
        return workflow.steps[0].name, "", workflow.loop.fix
    for path, fix in _loops(workflow.steps or [], ""):
        return path.split("/", 1)[0], path, fix
    return None


def fix_step(
    workflow: Workflow, metas: Iterable[ArtifactMeta], req: FixRequest
) -> engine.RunStep:
    """The fixer's run for `hive work fix`: path @fix, a new round each time."""
    found = fix_loop(workflow)
    if found is None:
        raise ValueError("the workflow has no loop with fix:")
    fix = found[2]
    rounds = [m.round for m in metas if m.step == FIX_STEP]
    resume = engine.agent_paths(workflow).get(fix.resume) if fix.resume else None
    return engine.RunStep(
        FIX_STEP,
        "fix",
        fix,
        max(rounds, default=0) + 1,
        1,
        resume=resume,
        threads=req.threads,
    )


def next_attempt(metas: Iterable[ArtifactMeta], run: engine.RunStep) -> int:
    """The attempt after every recorded one of this run's step and round."""
    done = [m.attempt for m in metas if (m.step, m.round) == (run.path, run.round)]
    return max(done, default=0) + 1


def fix_after(
    metas: Iterable[ArtifactMeta], run: engine.RunStep, error_retries: int
) -> tuple[str, str]:
    """What follows the @fix run's newest attempt: ("done", ""), ("retry",
    ""), or ("stop", why). The same rules as a step in a block: errors retry
    up to `error_retries`; a usage limit with no reset time has its own
    budget (engine.out_of_tries); one with a reset, or a stop, does not
    count. Fatal errors and held commits go to a person. @fix is in no block,
    so a question would never be asked: that goes to a person too."""
    tries = sorted(
        (m for m in metas if (m.step, m.round) == (run.path, run.round)),
        key=lambda m: m.attempt,
    )
    if not tries:
        return "stop", "no result"
    last = tries[-1]
    if last.outcome in ("pass", "fail"):
        return "done", ""
    if last.outcome == "needs_input":
        return "stop", f"the fixer asked: {last.question or 'a question'}"
    if last.error_kind == COMMIT and last.kept_outcome:
        return "stop", engine.COMMIT_HELD
    if last.error_kind in FATAL_ERRORS:
        return "stop", f"{last.error_kind} error, not retried"
    why = engine.out_of_tries(tries, error_retries)
    return ("retry", "") if why is None else ("stop", why)


# ---------------------------------------------------------------------------
# Commit statuses
# ---------------------------------------------------------------------------

_STATES = {"pass": "success", "fail": "failure", "error": "error"}


def check_state(artifact: Artifact) -> str:
    """status_of's state, but "stopped" for a stopped step: a check run
    tells it apart (cancelled)."""
    meta = artifact.meta
    if meta.outcome == "error" and meta.error_kind == STOPPED:
        return "stopped"
    return status_of(artifact)[0]


def status_of(artifact: Artifact) -> tuple[str, str]:
    """(state, description) of a step's commit status."""
    meta = artifact.meta
    if meta.outcome == "error" and meta.error_kind == STOPPED:
        return "error", "stopped"
    state = _STATES.get(meta.outcome, "pending")
    summary = artifact.body.split("## Summary", 1)[-1].strip()
    first = next((ln.strip() for ln in summary.splitlines() if ln.strip()), "")
    text = first or meta.outcome
    if len(text) > DESCRIPTION:
        text = text[: DESCRIPTION - 1] + "…"
    return state, text
