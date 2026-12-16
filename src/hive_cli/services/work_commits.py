"""The runner's commits: agents never commit, `hive work` does.

After a batch of steps ends, everything the agents changed is committed once,
with the user's git identity and signing. A parallel block is one batch, so
it makes one commit that names every step. A commit is never retried
unsigned: when it fails, the steps keep their results (`hold`) and the
runner retries the commit alone (work_publish).

With a store shared across hosts (s3 and GitHub tickets), each commit is
pushed before its results are stored, and a run first brings its branch up
to the remote's (`sync_branch`): the next step may run on another host.
A push that fails after the commit is held like a failed commit
(`push_error` marks its text).
"""

from __future__ import annotations

from pathlib import Path

from ..core import proc
from ..core.errors import HiveError
from ..git import worktree_paths
from ..work.artifacts import COMMIT, Artifact
from . import work_checks

GIT_TIMEOUT = 60.0


def first_line(text: str) -> str:
    for line in text.splitlines():
        line = line.strip(" #")
        if line:
            return line[:72]
    return ""


LINE_MAX = 160  # room for git's two lines
GIT_SAYS = ("error:", "fatal:")  # git's own lines, lowercase


def error_line(text: str) -> str:
    """Why a commit failed, in one line: git's own `error:`/`fatal:` lines
    (prefix dropped, joined by " / "), else the pre-commit hook that Failed,
    else the last non-empty line. Hook output comes first, so the first line
    is usually a hook that passed."""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    said = [
        line.split(":", 1)[1].strip() for line in lines if line.startswith(GIT_SAYS)
    ]
    if said:
        return " / ".join(said)[:LINE_MAX]
    failed = next((line for line in lines if line.endswith("Failed")), None)
    return (failed or (lines[-1] if lines else ""))[:LINE_MAX]


def headline(error: str) -> str:
    """One line for a failed commit or push, for progress and reasons."""
    if error.startswith(PUSH_FAILED):
        return first_line(error.removeprefix(PUSH_FAILED))
    return error_line(error)


def summary_of(artifact: Artifact) -> str:
    return artifact.body.split("## Summary", 1)[-1].split("\n## ", 1)[0].strip()


def commit_changes(worktree: Path, message: str) -> str | None:
    """The runner commits after agent steps; agents never do. No changes, no
    commit. Uses the user's git identity and signing. Returns git's error
    text when `add` or `commit` fails, else None."""
    git = ["git", "-C", str(worktree)]
    env = work_checks.git_env(worktree)  # hooks run here: no secrets
    added = proc.run([*git, "add", "-A"], timeout=60, env=env)
    if not added.ok:
        return (added.stderr or added.stdout).strip() or "git add failed"
    if proc.run([*git, "diff", "--cached", "--quiet"], timeout=60, env=env).ok:
        return None
    done = proc.run([*git, "commit", "-q", "-m", message], timeout=120, env=env)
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


AGENT_KINDS = ("agent", "fix")
# What git and the signing programs print when signing fails: gpg, ssh-keygen,
# 1Password's ssh agent, and an agent that refused or was locked.
SIGNING_SIGNS = (
    "1password",
    "gpg",
    "ssh-keygen",
    "failed to fill whole buffer",
    "failed to sign",
    "couldn't sign",
    "signing failed",
    "agent refused operation",
)
SIGNING_FAILED = "commit signing failed: unlock your signing agent, then rerun"
PUSH_FAILED = "push failed: "


def push_error(detail: str) -> str:
    """A push's error, marked for failure_reason."""
    return PUSH_FAILED + detail


def batch_message(done: list[Artifact], stopped: list[str]) -> str | None:
    """The commit message for what a batch of agent steps changed; None
    when the batch ran no agent step (nothing of theirs to commit).

    `stopped`: steps of the batch that a stop cut short. They share the
    worktree, so their half-done edits cannot be split off: the message
    says they are in this commit."""
    agents = [a for a in done if a.meta.kind in AGENT_KINDS]
    if not agents:
        return None
    message = commit_message(agents)
    if stopped:
        message += f"\n\nAlso holds unfinished work of {', '.join(stopped)} (stopped)."
    return message


def hold(artifacts: list[Artifact], error: str) -> list[Artifact]:
    """The batch's commit failed: each agent step's result becomes a COMMIT
    error that keeps its outcome (`kept_outcome`; an error keeps its kind in
    `kept_error_kind`), so the run retries the commit, never the agent, even
    for an agent that errored after editing files. Its own error handling
    runs once the work is committed. The changes stay staged in the
    worktree. Returns the held artifacts."""
    held = [a for a in artifacts if a.meta.kind in AGENT_KINDS]
    for artifact in held:
        artifact.meta.kept_outcome = artifact.meta.outcome
        artifact.meta.kept_error_kind = artifact.meta.error_kind
        artifact.meta.outcome = "error"
        artifact.meta.error_kind = COMMIT
        artifact.body += f"\n## Commit failed\n\n```\n{error}\n```\n"
    return held


def signing_failed(error: str) -> bool:
    text = error.lower()
    return any(sign in text for sign in SIGNING_SIGNS)


def failure_reason(error: str) -> str:
    """Why a run that could not commit needs a person. Never retried
    unsigned: the person unlocks the agent (or fixes the hook) and reruns."""
    line = headline(error)
    if error.startswith(PUSH_FAILED):
        return (
            f"hive committed the step's work but could not push it: {line}; "
            "fix the cause, then rerun"
        )
    if signing_failed(error):
        return f"{SIGNING_FAILED} (git: {line})"
    return f"hive could not commit the step's work: {line}; fix the cause, then rerun"


def _git(cwd: Path, *args: str) -> proc.Result:
    env = work_checks.git_env(cwd)
    return proc.run(["git", *args], cwd=cwd, timeout=GIT_TIMEOUT, env=env)


def _ancestor(cwd: Path, older: str, newer: str) -> bool:
    return _git(cwd, "merge-base", "--is-ancestor", older, newer).ok


def _must(result: proc.Result, what: str) -> None:
    if not result.ok:
        detail = (result.stderr or result.stdout).strip()
        raise HiveError(f"could not {what}: {detail or 'git failed'}")


def fetch_prefix(main_repo: Path, prefix: str, remote: str = "origin") -> list[str]:
    """The branches `remote` holds now that start with `prefix` (a ticket's
    branches), fetched, so a branch another host pushed is found by its
    prefix. Sorted; empty when there are none."""
    heads = sorted(_remote_heads(main_repo, remote, f"{prefix}*"))
    if heads:
        refspec = f"+refs/heads/{prefix}*:refs/remotes/{remote}/{prefix}*"
        _must(
            _git(main_repo, "fetch", "-q", remote, refspec),
            f"fetch {prefix}* from {remote}",
        )
    return heads


def _remote_heads(main_repo: Path, remote: str, pattern: str) -> list[str]:
    found = _git(main_repo, "ls-remote", "--heads", remote, f"refs/heads/{pattern}")
    _must(found, f"ask {remote} for {pattern}")
    return [
        line.split("refs/heads/", 1)[1]
        for line in found.stdout.splitlines()
        if "refs/heads/" in line
    ]


def _clean(worktree: Path) -> bool:
    """No staged or unstaged change to a tracked file (untracked files stay)."""
    status = _git(worktree, "status", "--porcelain", "--untracked-files=no")
    _must(status, f"read the status of {worktree}")
    return not status.stdout.strip()


def sync_branch(
    main_repo: Path, branch: str, prefix: str | None = None, remote: str = "origin"
) -> None:
    """Bring `branch` to the remote's, where another host pushed newer
    commits. Run it under the ticket's claim. `prefix`: the ticket's branch
    prefix; the remote holding the ticket under another branch name is an
    error. Never drops a local commit the remote lacks, or a change in the
    worktree."""
    heads = _remote_heads(main_repo, remote, f"{prefix}*" if prefix else branch)
    if branch not in heads:
        if heads:  # pushed under an older title, after this run named its branch
            names = ", ".join(heads)
            raise HiveError(
                f"{remote} holds this ticket's work on {names}, not {branch}",
                hint="run it again: the next run takes that branch",
            )
        return  # not pushed yet: nothing to take
    theirs = f"refs/remotes/{remote}/{branch}"
    fetched = _git(main_repo, "fetch", "-q", remote, f"+refs/heads/{branch}:{theirs}")
    _must(fetched, f"fetch {branch} from {remote}")
    ours = f"refs/heads/{branch}"
    if not _git(main_repo, "rev-parse", "--verify", "-q", ours).ok:
        return  # a new worktree starts from the remote's branch
    if _ancestor(main_repo, theirs, ours):
        return  # ours has every commit already
    _move(main_repo, branch, theirs, remote)


def _move(main_repo: Path, branch: str, theirs: str, remote: str) -> None:
    ours = f"refs/heads/{branch}"
    # Ours may be the default branch it started from: no commit of its own.
    own = _git(main_repo, "rev-list", "--count", ours, "--not", f"--remotes={remote}")
    _must(own, f"compare {branch} with {remote}")
    if own.stdout.strip() != "0":
        raise HiveError(
            f"{branch} has commits here and on {remote} that the other lacks",
            hint=f"merge or rebase {branch} onto {remote}/{branch} by hand",
        )
    wt = worktree_paths.compute_worktree_path(branch, main_repo)
    if not wt.is_dir():
        _must(_git(main_repo, "update-ref", ours, theirs), f"move {branch} to {theirs}")
        return
    if not _clean(wt):  # a reset could lose a staged or unstaged edit
        raise HiveError(
            f"{wt} has uncommitted changes, and {remote} has newer commits on {branch}",
            hint="commit, stash or drop the changes, then run it again",
        )
    if taken := _in_the_way(wt, theirs):  # git would overwrite an ignored file
        raise HiveError(
            f"{remote}/{branch} adds {', '.join(taken)}, and {wt} has untracked or "
            "ignored files there",
            hint="move those files away, then run it again",
        )
    _must(_git(wt, "reset", "-q", "--keep", theirs), f"move {branch} to {theirs}")


def _changes(worktree: Path, target: str) -> tuple[list[str], set[str]]:
    """The paths `target` adds, and the paths it removes, against HEAD."""
    diff = _git(
        worktree, "diff", "--name-status", "--no-renames", "--diff-filter=AD",
        "-z", "HEAD", target,
    )  # fmt: skip
    _must(diff, f"compare HEAD with {target}")
    fields = diff.stdout.split("\0")
    pairs = list(zip(fields[0::2], fields[1::2]))
    return [p for k, p in pairs if k == "A"], {p for k, p in pairs if k == "D"}


def _entry(spot: Path) -> bool:
    """`spot` is there and is not a folder: a file, a symlink, a pipe, a
    socket or a device."""
    return spot.is_symlink() or (spot.exists() and not spot.is_dir())


def _local(worktree: Path, spot: Path, removed: set[str]) -> bool:
    """`spot` holds content HEAD does not track: an entry that is not one
    of the tracked paths `target` removes, or a folder with one."""
    if _entry(spot):
        return spot.relative_to(worktree).as_posix() not in removed
    if spot.is_dir():
        return any(
            _local(worktree, inner, removed)
            for inner in spot.rglob("*")
            if _entry(inner)
        )
    return False


def _in_the_way(worktree: Path, target: str) -> list[str]:
    """Paths `target` adds where the worktree already has untracked or
    ignored content: at the path, or a file where it needs a folder. A
    clean tracked file or folder that `target` replaces is not in the way."""
    added, removed = _changes(worktree, target)
    taken = []
    for path in added:
        here = worktree / path
        parents = list(here.parents)[: len(Path(path).parts) - 1]  # inside
        if _local(worktree, here, removed) or any(
            _entry(p) and _local(worktree, p, removed) for p in parents
        ):
            taken.append(path)
    return taken
