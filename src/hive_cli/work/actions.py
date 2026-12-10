"""Runner actions: a closed set, one parameter model per action.

Adding an action means one model here plus one entry in `ACTIONS`; the step
union in `models.py`, validation and the JSON Schema pick it up from there.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from .common import Duration, StepName


class ActionStepBase(BaseModel):
    """Fields every action step has. Actions run in the runner: no agent."""

    model_config = ConfigDict(extra="forbid")

    name: StepName
    timeout: Duration | None = None


class OpenPr(ActionStepBase):
    """Push the branch and open a pull request (draft by default)."""

    action: Literal["open_pr"]
    draft: bool = True
    title: str | None = Field(default=None, description="Jinja template")
    body: str | None = Field(default=None, description="Jinja template")


class MarkPrReady(ActionStepBase):
    """Take the pull request out of draft: the merge gate opens."""

    action: Literal["mark_pr_ready"]


ACTIONS: tuple[type[ActionStepBase], ...] = (OpenPr, MarkPrReady)

# Fields of an action step that are Jinja templates.
TEMPLATED_FIELDS: dict[str, tuple[str, ...]] = {
    "open_pr": ("title", "body"),
}


def action_names() -> list[str]:
    return [a.model_fields["action"].annotation.__args__[0] for a in ACTIONS]
