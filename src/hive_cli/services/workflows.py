"""`hive work` workflow use-cases: list, validate, and the dry-run preview.

`preview` is what `hive work config <ticket>` shows: which workflow a ticket
gets and why, every validation issue, and every template rendered against
the live ticket, without running anything.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

from .. import git
from ..config import get_settings
from ..core.errors import HiveError
from ..git import worktree_paths
from ..work import lookup, render
from ..work import validate as wf_validate
from ..work.lookup import WorkflowSource
from ..work.render import Rendered, RepoVars, TicketVars
from ..work.validate import LoadedWorkflow
from . import tickets, work_sources

_REPO_IN_URL = re.compile(r"github\.com/(?P<repo>[^/]+/[^/]+)/issues/")


def list_workflows(repo_root: Path | None) -> dict[str, list[WorkflowSource]]:
    return lookup.list_all(repo_root)


def validate(path: Path | None, repo_root: Path | None) -> list[LoadedWorkflow]:
    """Validate one workflow file/folder, or (no path) every visible workflow."""
    if path is not None:
        if not path.exists():
            raise HiveError(f"no such workflow file or folder: {path}")
        return [
            wf_validate.load_workflow(
                wf_validate.source_from_path(path), repo_root=repo_root
            )
        ]
    winners = [srcs[0] for srcs in lookup.list_all(repo_root).values()]
    return [wf_validate.load_workflow(s, repo_root=repo_root) for s in winners]


def ticket_branch(ticket: TicketVars, main_repo: Path) -> str:
    """The branch a run of this ticket uses (see work_sources.ticket_branch)."""
    return work_sources.ticket_branch(
        ticket.source, ticket.ref, ticket.id, ticket.title, main_repo
    )


def ticket_vars(view: tickets.TicketView) -> TicketVars:
    repo = view.ref.repo
    if not repo:
        match = _REPO_IN_URL.search(view.url)
        repo = match["repo"] if match else None
    ref = f"gh:{repo.lower()}#{view.ref.number}" if repo else f"#{view.ref.number}"
    return TicketVars(
        id=str(view.ref.number),
        ref=ref,
        title=view.title,
        body=view.body,
        url=view.url,
        labels=tuple(view.labels),
        source="github",
    )


@dataclass
class Preview:
    ticket: TicketVars
    choice: lookup.Choice
    sources: list[WorkflowSource]  # winner first; empty when not found
    loaded: LoadedWorkflow | None = None
    rendered: list[Rendered] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return (
            self.loaded is not None
            and self.loaded.ok
            and all(r.error is None for r in self.rendered)
        )


def preview(ref: str, main_repo: Path, workflow: str | None = None) -> Preview:
    """Choose, validate and render the workflow for a ticket."""
    view = tickets.show(tickets.parse_ref(ref), main_repo)
    ticket = ticket_vars(view)
    choice = lookup.choose(
        workflow, ticket.labels, get_settings().work.checked().workflow_by_label
    )
    sources = list(lookup.candidates(choice.name, main_repo))
    result = Preview(ticket, choice, sources)
    if not sources:
        return result
    result.loaded = wf_validate.load_workflow(sources[0], repo_root=main_repo)
    if result.loaded.model is None:
        return result
    repo = RepoVars(
        root=str(main_repo),
        default_branch=git.get_default_branch(main_repo),
        worktree=str(
            worktree_paths.compute_worktree_path(
                ticket_branch(ticket, main_repo), main_repo
            )
        ),
    )
    base = render.base_context(ticket, repo, sources[0])
    result.rendered = render.render_all(result.loaded.model, sources[0], base)
    return result
