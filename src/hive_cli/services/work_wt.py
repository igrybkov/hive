"""A worktree's active `hive work` run, and ending it before a delete.

"Active" means a run on this host: a live claim held by a runner (its
pid) or by a chat's take, or a GitHub ticket's runner that answers on its
stop socket (`work_stops.runner_of`). A GitHub ticket with no runner
socket costs one read of the issue's claim comments. A claim another host
holds never blocks a local delete, and a stale claim does not count.
"""

from __future__ import annotations

import os
import re
import signal
import socket
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..core import paths
from ..core.errors import HiveError
from ..work import render
from . import (
    work_chat,
    work_control,
    work_github,
    work_github_claims,
    work_local,
    work_sources,
    work_stops,
)

_GH_BRANCH = re.compile(r"^gh-(\d+)-")
WAIT_STEP = 0.2


@dataclass(frozen=True)
class ActiveRun:
    ref: str
    branch: str
    step: str
    pid: int | None  # a runner
    take_id: str | None  # a chat's take
    # The pid came from a runner's own socket or a local claim. A GitHub
    # claim is an issue comment: its pid is signalled only through
    # work_control.stop, which asks the runner to confirm it.
    confirmed: bool = True


class ClaimCheckError(HiveError):
    """The ticket's claim could not be read (GitHub is down): an active run
    may be there."""


def ticket_of_branch(branch: str, main_repo: Path) -> str | None:
    """The ticket a branch belongs to: `gh-<n>-…` is origin's issue n, a
    local ticket's prefix names it. Scoped `gh-<repo>-<n>-` branches are
    not mapped."""
    if match := _GH_BRANCH.match(branch):
        origin = work_sources.origin_repo(main_repo)
        return f"gh:{origin}#{match[1]}" if origin else None
    _, tickets = work_sources.local_sources(main_repo)
    for ticket in tickets.list():
        if branch.startswith(render.branch_prefix("local", ticket.id)):
            return ticket.ref
    return None


def _elsewhere(claim: Any, worktree: Path) -> bool:
    """A chat's take recorded in another worktree (another clone on this
    host): deleting `worktree` leaves it alone."""
    took = claim.extra.get("worktree")
    if not took:
        return False
    return Path(took).resolve() != worktree.resolve()


def _of_claim(
    ref: str, branch: str, claims: Any, worktree: Path, confirmed: bool = True
) -> ActiveRun | None:
    """The run a live claim on this host names: a chat's take in this
    worktree, or a runner."""
    claim = claims.read()
    if claim is None or claims.stale(claim):
        return None
    host = socket.gethostname()
    if work_chat.is_chat(claim) or f":{work_chat.CHAT}:" in claim.owner:
        owner_host, _, take = claim.owner.partition(f":{work_chat.CHAT}:")
        if owner_host != host or _elsewhere(claim, worktree):
            return None
        return ActiveRun(ref, branch, claim.step, None, take)
    parts = work_local.owner_parts(claim.owner)
    if parts is None or parts[0] != host:
        return None
    return ActiveRun(ref, branch, claim.step, parts[1], None, confirmed)


def _local(ref: str, branch: str, main_repo: Path, worktree: Path) -> ActiveRun | None:
    _, tickets = work_sources.local_sources(main_repo)
    claims = tickets.claims(ref.removeprefix("local:"))
    return _of_claim(ref, branch, claims, worktree)


def github_claims(ref: str, main_repo: Path) -> Any:
    """The issue's claims (a GitHub read). Tests replace this."""
    repo, _, number = ref.removeprefix("gh:").rpartition("#")
    return work_github_claims.GitHubClaims(work_github.Gh(main_repo), repo, int(number))


def _github(ref: str, branch: str, main_repo: Path, worktree: Path) -> ActiveRun | None:
    """A runner that answers on its stop socket (no network); else the
    issue's claim: a chat's take on this host (a pane's interactive step
    has no stop socket), or a runner no socket confirms."""
    folder = paths.hive_runtime_dir() / "work"
    for sock in sorted(folder.glob("*.sock")) if folder.is_dir() else ():
        if sock.name.startswith("tab-"):
            continue
        found = work_stops.runner_of(sock.stem)
        if found and found[0].casefold() == ref.casefold():
            return ActiveRun(ref, branch, "", found[1], None)
    try:
        claims = github_claims(ref, main_repo)
        return _of_claim(ref, branch, claims, worktree, confirmed=False)
    except HiveError as exc:
        raise ClaimCheckError(
            f"could not read the claim of {ref}: {exc}", hint=exc.hint
        ) from exc


def active_run(branch: str, main_repo: Path, worktree: Path) -> ActiveRun | None:
    """The run on this host that works in `branch`'s worktree, if any.
    `worktree`: the worktree's real path (git's list), not where a new one
    would go: a chat's take there counts after `worktrees.parent_dir`
    changed."""
    ref = ticket_of_branch(branch, main_repo)
    if ref is None:
        return None
    if ref.startswith("local:"):
        return _local(ref, branch, main_repo, worktree)
    return _github(ref, branch, main_repo, worktree)


def end_run(
    active: ActiveRun,
    main_repo: Path,
    *,
    wait_s: float = 30.0,
    alive: Callable[[int], bool] = work_local.pid_alive,
    sleep: Callable[[float], Any] | None = None,
    stop: Callable[..., Any] | None = None,
    release: Callable[..., Any] | None = None,
    kill: Callable[[int, int], None] | None = None,
) -> None:
    """Give a chat's take back, or stop the runner and wait for it to exit
    (it releases its own claim). Raises HiveError when it does not."""
    if active.take_id:
        (release or work_chat.release)(active.ref, main_repo, active.take_id)
        return
    assert active.pid is not None  # a runner without a take
    kill = kill or os.kill
    if active.ref.startswith("local:"):
        (stop or work_control.stop)(active.ref, main_repo)
    elif not active.confirmed:  # only a runner that confirms it gets a signal
        (stop or work_control.stop)(active.ref, main_repo, kill=kill)
    else:  # the stop socket told us its pid; the forge needs no call for it
        kill(active.pid, signal.SIGUSR1)
    nap = sleep or time.sleep
    for _ in range(int(wait_s / WAIT_STEP)):
        if not alive(active.pid):
            return
        nap(WAIT_STEP)
    if alive(active.pid):
        raise HiveError(
            f"the run of {active.ref} (pid {active.pid}) did not stop within "
            f"{wait_s:g} s, so nothing was deleted",
            hint=f"try again, or check it with `hive work status {active.ref}`",
        )
