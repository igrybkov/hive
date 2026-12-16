"""A ticket for a `hive work` command that is not a run: take, done,
release, answer's checks, approve, stop, attach, move, comment. Local or
GitHub (`#N`, `gh:owner/repo#N`), with the store its runs use
(work_sources), so what a command reads or writes is what runs read.

A GitHub ticket's store may live in its worktree (the `forge` store keeps
its mirror there), so the worktree path comes with it; the forge store
needs the worktree, and a caller that needs one on this machine (attach,
a chat's done) says so with `missing`.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..config import get_settings
from ..core.errors import HiveError
from ..git import worktree_paths
from ..work.ports import Ticket
from . import work_checks, work_sources, worktrees


@dataclass(frozen=True)
class Opened:
    ticket: Ticket
    tickets: Any  # LocalTickets | GitHubStateTickets
    store: Any  # the store its runs use; None when opened with store=False
    claims: Any  # LocalClaims | GitHubClaims
    push: Callable[[Path], None] | None = None  # shared store: push a commit
    worktree: Path | None = None  # GitHub: the ticket's worktree
    platform: bool = False  # a GitHub ref
    forge: Any = None  # GitHub: the ticket's forge (hive work fix)
    branch: str = ""  # GitHub: the ticket's branch


def open_run(
    ref: str,
    main_repo: Path,
    *,
    store: bool = True,
    provision: bool = False,
    missing: str = "",
) -> Opened:
    """A ticket for a command that is not a run (take, done, release,
    answer's checks, approve, stop, attach, move, comment). `store=False`:
    only the ticket, its source and claims. `provision`: make the worktree
    when the forge store needs it (it keeps its mirror there). `missing`:
    refuse a GitHub ticket with no worktree here, with this hint; with ""
    only the forge store refuses."""
    if ref.startswith("local:"):
        return _open_local(ref, main_repo, store)
    return _open_github(ref, main_repo, store, provision, missing)


def _open_local(ref: str, main_repo: Path, store: bool) -> Opened:
    root, tickets = work_sources.local_sources(main_repo)
    ticket = tickets.get(work_sources.parse_local_ref(ref))
    # The runner's store (s3 too), so what a command reads or writes is
    # what the runs read.
    runs = (
        work_sources.local_store(ticket.id, root / "runs" / ticket.id)
        if store
        else None
    )
    return Opened(ticket, tickets, runs, tickets.claims(ticket.id))


def _open_github(
    ref: str, main_repo: Path, store: bool, provision: bool, missing: str
) -> Opened:
    sources = work_sources.open_ticket(ref, main_repo)
    t = sources.ticket
    if not store:
        return Opened(t, sources.tickets, None, sources.claims, platform=True)
    branch = work_sources.ticket_branch(
        t.source, t.ref, t.id, t.title, main_repo, sources.shared
    )
    wt = worktree_paths.compute_worktree_path(branch, main_repo)
    forge_store = get_settings().work.checked().artifacts.backend == "forge"
    if not wt.is_dir():
        if forge_store and provision:
            env = work_checks.git_env(main_repo)  # hooks get no secrets
            wt = worktrees.provision(branch, main_repo, git_env=env)
        elif missing or forge_store:
            raise HiveError(
                f"no worktree for {t.ref} on this machine",
                hint=missing or f"continue it here first with `hive work {t.ref}`",
            )
    runs, _ = sources.store(wt, branch)
    push = None
    if sources.shared and sources.forge:
        forge = sources.forge
        push = lambda worktree: forge.push(worktree, branch)  # noqa: E731
    return Opened(t, sources.tickets, runs, sources.claims, push, wt, True,
                  sources.forge, branch)  # fmt: skip
