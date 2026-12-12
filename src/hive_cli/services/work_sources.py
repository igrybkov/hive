"""Which adapters a `hive work` run uses: ticket source, claims, artifact
store and forge, chosen from the ticket ref and `work.artifacts.backend`.

    local:<id>             local tickets and claims; no forge; `local` store
    gh:owner/repo#N, #N, N GitHub tickets and claims; GitHub forge;
                           `local` or `forge` store

A GitHub ticket's store also takes answers from the issue's reply
comments (`TicketAnswers`) on a `states:` workflow.

The `forge` store keeps a mirror in `<worktree>/.work/artifacts/`. It is a
cache, the forge is the truth. Agents read the mirror (`hive work findings`
inside a step) without any forge credentials.
"""

from __future__ import annotations

import hashlib
import os
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .. import git
from ..config import get_settings
from ..core.errors import HiveError
from ..git import github
from ..work import artifacts as art
from ..work import render
from ..work.common import parse_duration
from ..work.ports import ClaimStore, Forge, Ticket, TicketSource
from . import (
    handoffs,
    work_github,
    work_github_claims,
    work_github_states,
    work_local,
    work_s3,
)
from . import tickets as ticket_refs

MIRROR = ".work/artifacts"

# (worktree, branch) -> (store, run dir: where steps find artifacts as
# files). The store is an ArtifactStore with path_of(); put_status() too
# when its capabilities say so.
StoreFactory = Callable[[Path, str], tuple[Any, Path]]


class MirroredStore:
    """A remote store plus a local mirror of what it holds (and the logs)."""

    def __init__(self, primary: work_github.ForgeStore, mirror: work_local.LocalStore):
        self.primary = primary
        self.mirror = mirror
        self.capabilities = primary.capabilities

    def _keep(self, artifact: art.Artifact, log: str | None) -> None:
        m = artifact.meta
        if self.mirror.path_of(m.step, m.round, m.attempt).exists():
            return
        try:
            self.mirror.put(artifact, log=log)
        except FileExistsError:
            pass

    def put(self, artifact: art.Artifact, log: str | None = None) -> str:
        """Full logs stay in the mirror: on a forge, every comment notifies
        watchers, and the body already holds the log's tail."""
        where = self.primary.put(artifact)
        self._keep(artifact, log)
        return where

    def all(self) -> list[art.Artifact]:
        found = self.primary.all()
        for a in found:
            self._keep(a, None)
        return found

    def log(self, step: str, round_: int, attempt: int) -> str | None:
        return self.mirror.log(step, round_, attempt)

    def path_of(self, step: str, round_: int, attempt: int) -> Path:
        return self.mirror.path_of(step, round_, attempt)

    def answers(self) -> dict[tuple[str, int, int], str]:
        return self.primary.answers()

    def put_answer(self, step: str, round_: int, attempt: int, text: str) -> None:
        self.primary.put_answer(step, round_, attempt, text)

    def put_status(self, run_id: str, text: str) -> None:
        self.primary.put_status(run_id, text)


class TicketAnswers:
    """A GitHub ticket's store: on a `states:` run (states bound), answers
    also come from writers' reply comments to hive's question comments,
    once quiet (work/feedback.py). Asked once per instance (one run)."""

    def __init__(self, inner: Any, tickets: Any, ticket_id: str, quiet: float,
                 clock: Callable[[], float] = time.time):  # fmt: skip
        self.inner = inner
        self.tickets = tickets
        self.ticket_id = ticket_id
        self.quiet = quiet
        self.clock = clock
        self._answers: dict[tuple[str, int, int], str] | None = None

    def answers(self) -> dict[tuple[str, int, int], str]:
        own = self.inner.answers()
        if not getattr(self.tickets, "bound", False):
            return own  # a plain steps run: no extra calls
        if self._answers is None:
            self._answers = self.tickets.answers(
                self.ticket_id, self.quiet, self.clock()
            )
        return {**own, **self._answers}

    def put_answer(self, step: str, round_: int, attempt: int, text: str) -> None:
        raise HiveError(work_github.REPLY_ON_GITHUB)

    def __getattr__(self, name: str) -> Any:
        return getattr(self.inner, name)


@dataclass
class Sources:
    ticket: Ticket
    tickets: TicketSource
    claims: ClaimStore
    forge: Forge | None
    store: StoreFactory
    # guard(fn): call fn before every forge write (fn raises to stop it).
    guard: Callable[[Callable[[], None]], None] = lambda fn: None


def _backend(main_repo: Path) -> tuple[str, Path]:
    cfg = get_settings().work.checked()
    root = work_local.work_root(main_repo, cfg.artifacts.local_dir)
    return cfg.artifacts.backend, root


def local_sources(main_repo: Path) -> tuple[Path, work_local.LocalTickets]:
    """The local work folder and its tickets, whatever the artifact backend."""
    cfg = get_settings().work.checked()
    root = work_local.work_root(main_repo, cfg.artifacts.local_dir)
    return root, work_local.LocalTickets(root / "tickets")


def parse_local_ref(ref: str) -> str:
    if ref.startswith("local:"):
        return ref.removeprefix("local:")
    raise HiveError(
        f"{ref!r} is not a local ticket (use local:<id>)",
        hint="this command takes local tickets for now",
    )


def _local(ticket_id: str, main_repo: Path) -> Sources:
    backend, root = _backend(main_repo)
    if backend == "forge":
        raise HiveError(
            "the forge artifact store needs a forge ticket (gh:owner/repo#N)",
            hint="use backend: local or s3 for local tickets",
        )
    tickets = work_local.LocalTickets(root / "tickets")
    run_dir = root / "runs" / ticket_id
    return Sources(
        ticket=tickets.get(ticket_id),
        tickets=tickets,
        claims=tickets.claims(ticket_id),
        forge=None,
        store=lambda wt, branch: (local_store(ticket_id, run_dir), run_dir),
    )


def local_store(ticket_id: str, run_dir: Path):
    """The local folder, or s3 (probed here, before any step runs, so a bad
    bucket costs nothing; its mirror is checked later, under the claim)."""
    artifacts = get_settings().work.checked().artifacts
    if artifacts.backend == "s3" and artifacts.s3 is not None:
        return work_s3.open_store(artifacts.s3, ticket_id, run_dir, os.environ)
    return work_local.LocalStore(run_dir)


def origin_repo(main_repo: Path) -> str | None:
    """origin's GitHub repo, lowercased (see canonical)."""
    info = github.get_github_repo_info(main_repo)
    return canonical(f"{info[0]}/{info[1]}") if info else None


def canonical(repo: str) -> str:
    """GitHub names are case-insensitive: one spelling per repo, so refs,
    claims, stores and branches agree however the user typed it."""
    return repo.lower()


def repo_key(repo: str) -> str:
    """A repo as a file or branch name part: `owner--name`. Owners never
    contain `--`, so the first `--` always splits it back apart."""
    owner, _, name = canonical(repo).partition("/")
    return f"{owner}--{name}"


def repo_scope(repo: str) -> str:
    """A branch scope for an issue of another repo: `r<hash>`. Repo names
    may hold `-` and `--`, so only a fixed-length hash keeps one ticket's
    branch prefix from being the start of another's."""
    return "r" + hashlib.sha1(canonical(repo).encode()).hexdigest()[:8]


def _github(ref: ticket_refs.TicketRef, main_repo: Path) -> Sources:
    backend, root = _backend(main_repo)
    origin = origin_repo(main_repo)
    repo = canonical(ref.repo) if ref.repo else origin
    if not repo:
        raise HiveError(
            f"#{ref.number}: origin is not a GitHub repository",
            hint="name the repo: gh:owner/repo#N",
        )
    cfg = get_settings().work.checked()
    gh = work_github.Gh(main_repo)
    labels = {state: s.label for state, s in cfg.state_labels.items()}
    tickets = work_github_states.GitHubStateTickets(gh, repo, labels)
    forge = work_github.GitHubForge(gh, origin or repo)
    quiet = parse_duration(cfg.answer_quiet_period)

    def store(wt: Path, branch: str):
        tickets.prs = lambda: forge.prs(branch)
        inner, run_dir = _github_store(wt, branch)
        return TicketAnswers(inner, tickets, str(ref.number), quiet), run_dir

    def _github_store(wt: Path, branch: str):
        if backend == "s3":
            raise HiveError(
                "the s3 artifact store takes local tickets for now",
                hint="use backend: local or forge for GitHub tickets",
            )
        if backend == "local":
            run_dir = root / "runs" / f"gh-{repo_key(repo)}-{ref.number}"
            return work_local.LocalStore(run_dir), run_dir
        primary = work_github.ForgeStore(
            gh, repo, ref.number, lambda: forge.prs(branch)
        )
        mirror = wt / MIRROR
        handoffs.exclude_from_git(wt, ".work/")  # never commit the mirror
        return MirroredStore(primary, work_local.LocalStore(mirror)), mirror

    return Sources(
        ticket=tickets.get(str(ref.number)),
        tickets=tickets,
        # Claims have their own client: renewing a claim is never guarded.
        claims=work_github_claims.GitHubClaims(
            work_github.Gh(main_repo), repo, ref.number
        ),
        forge=forge,
        store=store,
        guard=lambda fn: setattr(gh, "guard", fn),
    )


def ticket_branch(
    source: str, ref: str, ticket_id: str, title: str, main_repo: Path
) -> str:
    """The ticket's branch. A branch that already starts with the ticket's
    prefix wins, so renaming an issue keeps its branch, worktree and PR. An
    issue from a repo other than origin has that repo in the prefix."""
    scope = ""
    if ref.startswith("gh:"):
        repo = canonical(ref.removeprefix("gh:").partition("#")[0])
        origin = origin_repo(main_repo)
        if origin and repo != origin:
            scope = repo_scope(repo)
    prefix = render.branch_prefix(source, ticket_id, scope)
    found = sorted(b for b in git.get_all_branches(main_repo) if b.startswith(prefix))
    return found[0] if found else render.branch_name(source, ticket_id, title, scope)


def open_ticket(ref: str, main_repo: Path) -> Sources:
    """The adapters for a ticket ref, with the ticket read once."""
    if ref.startswith("local:"):
        return _local(ref.removeprefix("local:"), main_repo)
    try:
        parsed = ticket_refs.parse_ref(ref)
    except HiveError:
        raise HiveError(
            f"not a ticket reference: {ref!r}",
            hint="use local:<id>, gh:owner/repo#N, #N or N",
        ) from None
    return _github(parsed, main_repo)
