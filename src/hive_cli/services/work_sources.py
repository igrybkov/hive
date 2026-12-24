"""Which adapters a `hive work` run uses: ticket source, claims, artifact
store and forge, chosen from the ticket ref and `work.artifacts.backend`.

    local:<id>             local tickets and claims; no forge; `local` or
                           `s3` store
    gh:owner/repo#N, #N, N GitHub tickets and claims; GitHub forge;
                           `local`, `forge` or `s3` store
    gitea:owner/repo#N     Gitea or Forgejo tickets and claims; Gitea
                           forge; `local` store (work_gitea_sources.py)

A GitHub ticket's run folder (and its s3 key) is `gh-<owner>--<repo>-<N>`
(`run_name`), so it never meets `local:<N>` in one folder or bucket.

A GitHub ticket's store also takes answers from the issue's reply
comments (`TicketAnswers`) on a `states:` workflow, and posts
`hive work answer`'s `hive:answer` comment there. `github_backlog`
builds the GitHub source for backlog mode (`--source github`).

Every `Gh` client comes from `work_github_app.gh`: gh's own login, or
the GitHub App of `work.forge_identity` (one installation per client).

The `forge` store keeps a mirror in `<worktree>/.work/artifacts/`. It is a
cache, the forge is the truth. Agents read the mirror (`hive work findings`
inside a step) without any forge credentials. It holds the artifacts as
recorded, and a dismissal record for each finding dismissed on the PR.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import shutil
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from .. import git
from ..config import get_settings
from ..core import hostid
from ..core.cancel import Cancel
from ..core.errors import HiveError
from ..git import github, worktree_paths
from ..work import artifacts as art
from ..work import render
from ..work.common import parse_duration
from ..work.ports import ClaimStore, Forge, StoreCapabilities, Ticket, TicketSource
from . import (
    handoffs,
    work_commits,
    work_dismiss,
    work_github,
    work_github_app,
    work_github_backlog,
    work_github_claims,
    work_github_reviews,
    work_github_states,
    work_local,
    work_pick,
    work_s3,
    work_s3_lock,
)
from . import tickets as ticket_refs

MIRROR = ".work/artifacts"
REF_HINT = "use local:<id>, gh:owner/repo#N, #N, N or gitea:owner/repo#N"
COPY_TTL = 3600.0  # seconds a `show` copy of forge artifacts is kept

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
        for a in self.primary.records():  # an undismissed finding reads open
            self._keep(a, None)
        work_dismiss.sync_local(self.mirror.run_dir, self.primary.marks)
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


class HostSessions:
    """A store shared across hosts. An agent session lives in one host's
    agent state, so a session another host recorded reads as none: no
    selector (an answer, `resume: self`, fix.resume, an earlier visit)
    tries to resume it, and the step starts a new session."""

    def __init__(self, inner: Any):
        self.inner = inner

    def all(self) -> list[art.Artifact]:
        return [
            a
            if not a.meta.host or hostid.is_here(a.meta.host) or not a.meta.session_id
            else a.model_copy(
                update={"meta": a.meta.model_copy(update={"session_id": None})}
            )
            for a in self.inner.all()
        ]

    def elsewhere(self) -> dict[str, str]:
        """step -> the host of its newest session recorded on another host."""
        found = sorted(self.inner.all(), key=lambda a: a.meta.created)
        return {
            a.meta.step: a.meta.host
            for a in found
            if a.meta.session_id and a.meta.host and not hostid.is_here(a.meta.host)
        }

    def __getattr__(self, name: str) -> Any:
        return getattr(self.inner, name)


class TicketAnswers:
    """A GitHub ticket's store: on a `states:` run (states bound), answers
    also come from writers' reply comments to hive's question comments,
    once quiet (work/feedback.py). Asked once per instance (one run), and
    again after `put_answer` posts a `hive:answer` comment, which closes
    the question's reply window at once: one answer answers every key of
    that question comment (`answers_together`)."""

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

    @property
    def capabilities(self) -> StoreCapabilities:
        bound = bool(getattr(self.tickets, "bound", False))
        return replace(self.inner.capabilities, answers_together=bound)

    def put_answer(self, step: str, round_: int, attempt: int, text: str) -> None:
        """On a states run, post the answer on the issue. Outside one (a
        plain steps run) there is no question comment to answer."""
        if not getattr(self.tickets, "bound", False):
            raise HiveError(work_github.REPLY_ON_GITHUB)
        self.tickets.post_answer(self.ticket_id, (step, round_, attempt), text)
        self._answers = None  # read it back: it closes the window at once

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
    # The store is shared across hosts (s3 with GitHub tickets): the next
    # step may run elsewhere, so commits are pushed and branches synced.
    shared: bool = False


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


def run_name(repo: str, number: int | str) -> str:
    """A GitHub ticket's run folder name, and its id in the s3 store."""
    return f"gh-{repo_key(repo)}-{number}"


def _s3_github(
    repo: str, number: int | str, root: Path, cache: dict | None = None
) -> tuple[work_s3.S3Store, Path]:
    """A GitHub ticket's s3 store (probed) and its mirror, the run folder.
    `cache`: one store per ticket, so each pass reads new objects only."""
    run_dir = root / "runs" / run_name(repo, number)
    if cache is not None and number in cache:
        return cache[number], run_dir
    s3 = get_settings().work.checked().artifacts.s3
    if s3 is None:  # ArtifactsConfig refuses backend s3 without one
        raise HiveError("backend 's3' needs an 's3:' block with a bucket")
    store = work_s3.open_store(s3, run_name(repo, number), run_dir, os.environ)
    if cache is not None:
        cache[number] = store
    return store, run_dir


def github_repo(ref: str, main_repo: Path) -> tuple[str, str | None]:
    """(the repo a GitHub ref names, origin's GitHub repo or None)."""
    try:
        parsed = ticket_refs.parse_ref(ref)
    except HiveError:
        raise HiveError(f"not a ticket reference: {ref!r}", hint=REF_HINT) from None
    origin = origin_repo(main_repo)
    repo = canonical(parsed.repo) if parsed.repo else origin
    if not repo:
        raise HiveError(
            f"#{parsed.number}: origin is not a GitHub repository",
            hint="name the repo: gh:owner/repo#N",
        )
    return repo, origin


def _github(text: str, main_repo: Path) -> Sources:
    repo, origin = github_repo(text, main_repo)
    ref = ticket_refs.parse_ref(text)
    backend, root = _backend(main_repo)
    cfg = get_settings().work.checked()
    gh = work_github_app.gh(main_repo, repo, origin)
    labels = {state: s.label for state, s in cfg.state_labels.items()}
    tickets = work_github_states.GitHubStateTickets(gh, repo, labels)
    forge = work_github_reviews.GitHubReviewForge(gh, origin or repo, tickets.access)
    quiet = parse_duration(cfg.answer_quiet_period)

    def store(wt: Path, branch: str):
        tickets.prs = lambda: forge.prs(branch)
        inner, run_dir = _github_store(wt, branch)
        return TicketAnswers(inner, tickets, str(ref.number), quiet), run_dir

    def _github_store(wt: Path, branch: str):
        if backend == "s3":
            inner, run_dir = _s3_github(repo, ref.number, root)
            return HostSessions(inner), run_dir
        if backend == "local":
            run_dir = root / "runs" / run_name(repo, ref.number)
            return work_local.LocalStore(run_dir), run_dir
        from . import work_github_dismiss  # it imports this module

        marks = work_github_dismiss.for_branch(forge, branch)
        primary = work_github.ForgeStore(
            gh, repo, ref.number, lambda: forge.prs(branch),
            minimize=cfg.forge_reports.minimize_outdated,
            dismissals=marks.marks if marks else None,
        )  # fmt: skip
        mirror = wt / MIRROR
        handoffs.exclude_from_git(wt, ".work/")  # never commit the mirror
        return MirroredStore(primary, work_local.LocalStore(mirror)), mirror

    return Sources(
        ticket=tickets.get(str(ref.number)),
        tickets=tickets,
        # Claims have their own client: renewing a claim is never guarded.
        claims=work_github_claims.GitHubClaims(
            work_github_app.gh(main_repo, repo, origin), repo, ref.number
        ),
        forge=forge,
        store=store,
        guard=lambda fn: setattr(gh, "guard", fn),
        shared=backend == "s3",
    )


def github_backlog(
    main_repo: Path,
    *,
    cancel: Cancel | None = None,
    warn: Callable[[str], None] = lambda line: None,
) -> work_github_backlog.GitHubBacklog:
    """origin's issues as a backlog source; with the s3 store, its admission
    lease in the bucket (opened on the first admission, waits end on
    `cancel`, a bucket without If-Match `warn`s)."""
    cfg = get_settings().work.checked()
    if cfg.artifacts.s3 is not None:  # a bad bucket or no keys: say so before claiming
        work_s3.probe(
            work_s3.make_client(cfg.artifacts.s3, os.environ), cfg.artifacts.s3
        )
    repo = origin_repo(main_repo)
    if not repo:
        raise HiveError(
            "--source github: origin is not a GitHub repository",
            hint="run it in a clone of the GitHub repo whose issues to take",
        )
    gh = work_github_app.gh(main_repo, repo)
    overrides = {state: s.label for state, s in cfg.state_labels.items()}
    tickets = work_github_states.GitHubStateTickets(gh, repo, overrides)
    s3_cache: dict = {}  # ticket id -> its s3 store, for the backlog's life
    pause = (cancel or Cancel()).wait

    def lock() -> work_s3_lock.S3AdmissionLock | None:
        s3cfg = cfg.artifacts.s3
        if cfg.artifacts.backend != "s3" or s3cfg is None:
            return None
        return work_s3_lock.open_lock(
            s3cfg, os.environ, repo_key(repo), pause=pause, warn=warn
        )

    return work_github_backlog.GitHubBacklog(
        gh,
        repo,
        tickets,
        claims_gh=work_github_app.gh(main_repo, repo),
        search_labels=work_pick.search_labels(main_repo, tickets.label_of),
        state_labels=work_pick.state_labels(main_repo, tickets.label_of),
        quiet=parse_duration(cfg.answer_quiet_period),
        history=lambda ticket: _history(gh, repo, ticket, main_repo, s3_cache),
        lock=lock,
        warn=warn,
    )


def _history(
    gh: work_github.Gh,
    repo: str,
    ticket: Ticket,
    main_repo: Path,
    s3_cache: dict | None = None,
) -> list[art.ArtifactMeta]:
    """A GitHub ticket's artifacts (their metas: the recorded workflow and
    the state records), read from the store its runs use: the local run
    folder, the bucket (s3: a fresh pod has an empty run folder), or
    (forge) the issue's comments and those of its branch's pull requests,
    as a run reads them."""
    backend, root = _backend(main_repo)
    if backend == "forge":
        branch = ticket_branch("github", ticket.ref, ticket.id, ticket.title, main_repo)
        forge = work_github.GitHubForge(gh, origin_repo(main_repo) or repo)
        store: Any = work_github.ForgeStore(
            gh, repo, int(ticket.id), lambda: forge.prs(branch)
        )
    elif backend == "s3":
        store = _s3_github(repo, ticket.id, root, s3_cache)[0]
    else:
        store = work_local.LocalStore(root / "runs" / run_name(repo, ticket.id))
    return [a.meta for a in store.all()]


def github_history(ticket: Ticket, main_repo: Path) -> list[art.ArtifactMeta]:
    """A GitHub ticket's artifact metas, read only (`_history`): no worktree
    needed, so a run on another machine shows from any clone."""
    repo = canonical(ticket.ref.removeprefix("gh:").partition("#")[0])
    return _history(work_github_app.gh(main_repo, repo), repo, ticket, main_repo)


def _scope(ref: str, main_repo: Path) -> str:
    """An issue from a repo other than origin names that repo in its branch."""
    if ref.startswith("gitea:"):
        from . import work_gitea_sources  # it imports this module

        return work_gitea_sources.scope(ref, main_repo)
    if not ref.startswith("gh:"):
        return ""
    repo = canonical(ref.removeprefix("gh:").partition("#")[0])
    origin = origin_repo(main_repo)
    return repo_scope(repo) if origin and repo != origin else ""


def ticket_branch(
    source: str, ref: str, ticket_id: str, title: str, main_repo: Path,
    shared: bool = False,
) -> str:  # fmt: skip
    """The ticket's branch. A branch that already starts with the ticket's
    prefix wins, so renaming an issue keeps its branch, worktree and PR. An
    issue from a repo other than origin has that repo in the prefix.
    `shared`: another host may have pushed it under an older title, so a
    branch origin holds now wins over a local one (a guess an earlier run
    made before that push)."""
    scope = _scope(ref, main_repo)
    prefix = render.branch_prefix(source, ticket_id, scope)
    if shared and (published := work_commits.fetch_prefix(main_repo, prefix)):
        return published[0]
    found = sorted(b for b in git.get_all_branches(main_repo) if b.startswith(prefix))
    return found[0] if found else render.branch_name(source, ticket_id, title, scope)


def sync_ticket_branch(ticket: Ticket, main_repo: Path, branch: str) -> None:
    """Under the claim: bring the ticket's branch to origin's (work_commits)."""
    prefix = render.branch_prefix(
        ticket.source, ticket.id, _scope(ticket.ref, main_repo)
    )
    work_commits.sync_branch(main_repo, branch, prefix)


def run_dir_of(ref: str, main_repo: Path) -> Path:
    """Where a GitHub ticket's artifacts are files on this machine: the run
    folder (`local` store, or the `s3` store's mirror), or the mirror in the
    ticket's worktree (`forge` store), with no GitHub call. A forge ticket
    with no worktree here (a fresh clone, a run elsewhere) is read from its
    comments into a copy. A Gitea ticket's is always the run folder."""
    if ref.startswith("gitea:"):
        from . import work_gitea_sources  # it imports this module

        return work_gitea_sources.run_dir_of(ref, main_repo)
    repo, _ = github_repo(ref, main_repo)
    number = ticket_refs.parse_ref(ref).number
    backend, root = _backend(main_repo)
    if backend != "forge":
        return root / "runs" / run_name(repo, number)
    branch = ticket_branch("github", f"gh:{repo}#{number}", str(number), "", main_repo)
    mirror = worktree_paths.compute_worktree_path(branch, main_repo) / MIRROR
    if mirror.is_dir():
        return mirror
    return _forge_copy(repo, number, main_repo, root / "forge-copies")


def _forge_copy(repo: str, number: int, main_repo: Path, under: Path) -> Path:
    """The forge artifacts of an issue and its branch's pull requests,
    written into a folder of this call's own under `under` (read only on
    GitHub). Copies older than COPY_TTL are removed, never a fresh one,
    so a concurrent reader keeps its copy."""
    origin = origin_repo(main_repo)
    gh = work_github_app.gh(main_repo, repo, origin)
    issue = gh.api("GET", f"repos/{repo}/issues/{number}")
    ref = f"gh:{repo}#{number}"
    title = issue.get("title") or ""
    branch = ticket_branch("github", ref, str(number), title, main_repo)
    from . import work_github_dismiss  # it imports this module

    access = work_github_states.Access(gh, repo)
    forge = work_github_reviews.GitHubReviewForge(gh, origin or repo, access)
    marks = work_github_dismiss.for_branch(forge, branch)
    store = work_github.ForgeStore(
        gh, repo, number, lambda: forge.prs(branch),
        dismissals=marks.marks if marks else None,
    )  # fmt: skip
    under.mkdir(parents=True, exist_ok=True)
    for old in under.iterdir():
        with contextlib.suppress(OSError):  # another call may remove it first
            if old.stat().st_mtime < time.time() - COPY_TTL:
                shutil.rmtree(old, ignore_errors=True)
    copy = Path(tempfile.mkdtemp(prefix=f"gh-{repo_key(repo)}-{number}-", dir=under))
    local = work_local.LocalStore(copy)
    store.all()
    for artifact in store.records():
        local.put(artifact, store.log(*artifact.meta.key))
    work_dismiss.sync_local(copy, store.marks)
    return copy


def open_ticket(ref: str, main_repo: Path) -> Sources:
    """The adapters for a ticket ref, with the ticket read once."""
    if ref.startswith("local:"):
        return _local(ref.removeprefix("local:"), main_repo)
    if ref.startswith("gitea:"):
        from . import work_gitea_sources  # it imports this module

        return work_gitea_sources.sources(ref, main_repo)
    return _github(ref, main_repo)
