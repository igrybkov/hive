"""Which tickets a headless worker (`hive work next`, `loop`, `resume`)
may pick up, local or GitHub.

- a `steps:` workflow: a ready ticket (on GitHub, one with `hive:ready`);
- a `states:` workflow: a ticket in an agent state that is not
  interactive, with no hive marker on it; a ticket in no state of its
  workflow starts there, so it needs to be ready as above;
- a needs-input ticket whose question has a settled reply, where the
  source can tell (`answered`, GitHub). A local ticket's answer comes
  through `hive work answer`, which continues the run itself.

Never in progress, failed, done or needs-human, and never a human or an
interactive state: those wait for a person or a chat. A workflow that is
missing or invalid falls back to "ready", so the run reports the error.

The workflow is chosen the way a run chooses it (`work_run.load_workflow`):
the override, the ticket's own, the one its run recorded in its artifacts
(`recorded_workflow`, GitHub), then `work.workflow_by_label`. A GitHub
ticket's state is its workflow's state whose label it has; with two, the
one added last (as a run reads it), and none while GitHub does not list
which came last.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from ..config import get_settings
from ..work import lookup, states
from ..work import validate as wf_validate
from ..work.models import BUILTIN_STATES, Workflow
from ..work.ports import Ticket
from .work_github import LABEL_PREFIX

NEVER = frozenset({"in-progress", "failed", "done", "needs-human", "closed"})
READY_LABEL = LABEL_PREFIX + "ready"
UNSURE = "\0unsure"  # two state labels, and GitHub does not list the order
MARKERS: tuple[str, ...] = (
    READY_LABEL,
    LABEL_PREFIX + "in-progress",
    LABEL_PREFIX + "needs-input",
)


def _load(name: str, main_repo: Path) -> Workflow | None:
    source = lookup.find(name, main_repo)
    if source is None:
        return None
    try:
        loaded = wf_validate.load_workflow(source, repo_root=main_repo)
    except Exception:  # a broken file: the run says what is wrong
        return None
    return loaded.model if loaded.ok else None


class Picker:
    """`picker(ticket)`: may a headless worker take this ticket now?"""

    def __init__(self, main_repo: Path, source: Any, workflow: str | None = None):
        self.main_repo = main_repo
        self.source = source
        self.workflow = workflow  # --workflow: wins, as in a run
        self.by_label = get_settings().work.checked().workflow_by_label
        self.label_of: Callable[[str], str] | None = getattr(source, "label_of", None)
        self._models: dict[str, Workflow | None] = {}

    def _model(self, name: str) -> Workflow | None:
        if name not in self._models:
            self._models[name] = _load(name, self.main_repo)
        return self._models[name]

    def model_for(self, ticket: Ticket) -> Workflow | None:
        """The workflow a run of the ticket would load."""
        name = self.workflow or ticket.workflow
        recorded = getattr(self.source, "recorded_workflow", None)
        if not name and recorded is not None:
            name = recorded(ticket)
        return self._model(lookup.choose(name, ticket.labels, self.by_label).name)

    def state_of(self, ticket: Ticket, model: Workflow) -> str | None:
        """The ticket's state in `model`; None when it holds none of them,
        UNSURE when GitHub does not list which of two labels came last."""
        names = [*(model.states or {}), *BUILTIN_STATES]
        if self.label_of is None:
            return ticket.state if ticket.state in names else None
        held = {self.label_of(n): n for n in names if self.label_of(n) in ticket.labels}
        if len(held) < 2:
            return next(iter(held.values()), None)
        newest = getattr(self.source, "newest_label", None)
        label = newest(ticket.id, list(held)) if newest else None
        return held[label] if label in held else UNSURE

    def _ready(self, ticket: Ticket) -> bool:
        if ticket.status != "ready":
            return False
        # On GitHub, an issue with no hive status label reads as ready too.
        return self.label_of is None or READY_LABEL in ticket.labels

    def __call__(self, ticket: Ticket) -> bool:
        if ticket.status in NEVER:
            return False
        model = self.model_for(ticket)
        if model is None or model.states is None:
            return ticket.status != "needs-input" and self._ready(ticket)
        state = self.state_of(ticket, model)
        if state == UNSURE:
            return False  # a run would refuse it too, until GitHub lists it
        if ticket.status == "needs-input":
            # Only in a headless state: an interactive one pauses again at
            # once, with the same settled reply still open.
            answered = getattr(self.source, "answered", None)
            here = state or states.start_state(model)
            return (
                answered is not None
                and states.pickable(model, here)
                and answered(ticket.id, here)
            )
        if state is None:  # it enters the workflow at the start
            return self._ready(ticket) and states.pickable(
                model, states.start_state(model)
            )
        return states.pickable(model, state)


def _models(main_repo: Path) -> list[Workflow]:
    """Every workflow `lookup` finds that loads and has states."""
    out = []
    for name in lookup.list_all(main_repo):
        model = _load(name, main_repo)
        if model is not None and model.states is not None:
            out.append(model)
    return out


def search_labels(main_repo: Path, label_of: Callable[[str], str]) -> list[str]:
    """The labels a backlog search asks for: hive's markers, and the label
    of every headless agent state of every workflow."""
    out: list[str] = list(MARKERS)
    for model in _models(main_repo):
        for name in model.states or {}:
            label = label_of(name)
            if states.pickable(model, name) and label not in out:
                out.append(label)
    return out


def state_labels(main_repo: Path, label_of: Callable[[str], str]) -> frozenset[str]:
    """The labels of every state of every workflow (not the built-ins,
    whose labels are hive's status labels too)."""
    return frozenset(
        label_of(name) for model in _models(main_repo) for name in model.states or {}
    )
