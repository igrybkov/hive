"""The runner's commits: agents never commit, `hive work` does.

After a batch of steps ends, everything the agents changed is committed once,
with the user's git identity and signing. A parallel block is one batch, so
it makes one commit that names every step.
"""

from __future__ import annotations

from pathlib import Path

from ..core import proc
from ..work.artifacts import Artifact


def first_line(text: str) -> str:
    for line in text.splitlines():
        line = line.strip(" #")
        if line:
            return line[:72]
    return ""


def summary_of(artifact: Artifact) -> str:
    return artifact.body.split("## Summary", 1)[-1].split("\n## ", 1)[0].strip()


def commit_changes(worktree: Path, message: str) -> str | None:
    """The runner commits after agent steps; agents never do. No changes, no
    commit. Uses the user's git identity and signing. Returns git's error
    text when `add` or `commit` fails, else None."""
    git = ["git", "-C", str(worktree)]
    added = proc.run([*git, "add", "-A"], timeout=60)
    if not added.ok:
        return (added.stderr or added.stdout).strip() or "git add failed"
    if proc.run([*git, "diff", "--cached", "--quiet"], timeout=60).ok:
        return None
    done = proc.run([*git, "commit", "-q", "-m", message], timeout=120)
    if not done.ok:
        return (done.stderr or done.stdout).strip() or "git commit failed"
    return None


def commit_message(done: list[Artifact]) -> str:
    """One step: `<path>: <summary line>`. A parallel batch: the block path
    and every step name, so one commit records the whole block."""
    if len(done) == 1:
        a = done[0]
        return f"{a.meta.step}: {first_line(summary_of(a)) or a.meta.outcome}"
    paths = [a.meta.step for a in done]
    parents = {p.rpartition("/")[0] for p in paths}
    block = parents.pop() if len(parents) == 1 else ""
    names = ", ".join(p.removeprefix(f"{block}/") if block else p for p in paths)
    return f"{block}: {names}" if block else names


def commit_batch(
    worktree: Path, done: list[Artifact], stopped: list[str] | None = None
) -> None:
    """Commit what a batch of agent steps changed. Never retried unsigned:
    on failure every agent step of the batch becomes an error (and retries
    with backoff); the changes stay in the worktree for the next commit.

    `stopped`: steps of the batch that a stop cut short. They share the
    worktree, so their half-done edits cannot be split off: the message
    says they are in this commit."""
    agents = [a for a in done if a.meta.kind in ("agent", "fix")]
    if not agents:
        return
    message = commit_message(agents)
    if stopped:
        names = ", ".join(stopped)
        message += f"\n\nAlso holds unfinished work of {names} (stopped)."
    failed = commit_changes(worktree, message)
    if not failed:
        return
    for artifact in agents:
        artifact.meta.outcome = "error"
        artifact.meta.error_kind = "commit"
        artifact.body += f"\n## Commit failed\n\n```\n{failed}\n```\n"
