"""Workflow schema: pydantic models are the one source of truth.

A workflow is a tree. The root is a `steps:` block. Each child is a block
(`steps:` or `parallel:`) or a step, and the key decides which: `prompt` /
`prompt_file` (agent step), `shell`, `action`, `steps`, `parallel`. There is
no `type:` field. Every model forbids unknown keys.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal, Union, get_args

from pydantic import BaseModel, ConfigDict, Discriminator, Field, Tag, model_validator

from .actions import ACTIONS
from .common import (
    AgentName,
    Duration,
    Effort,
    EffortLevel,
    ExitCode,
    Mode,
    OnExhausted,
    StepName,
)

# Keys that decide a step's kind, in the order errors list them.
KIND_KEYS: tuple[str, ...] = (
    "prompt",
    "prompt_file",
    "shell",
    "action",
    "steps",
    "parallel",
)
# `prompt` and `prompt_file` are one kind (agent).
_KIND_OF = {
    "prompt": "agent",
    "prompt_file": "agent",
    "shell": "shell",
    "action": "action",
    "steps": "steps",
    "parallel": "parallel",
}


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class CommonSettings(_Strict):
    """Fields agent and shell steps share."""

    timeout: Duration | None = None
    env: dict[str, str] = Field(
        default_factory=dict, description="Values are Jinja templates (not quoted)"
    )
    context: list[str] = Field(
        default_factory=list,
        description="Repo path globs the step should read; Jinja templates",
    )


class AgentSettings(CommonSettings):
    """Fields only agent steps (and `defaults:`) set."""

    agent: AgentName | None = None
    model: str | None = None
    effort: Effort | None = None
    mode: Mode | None = None


class Defaults(AgentSettings):
    """`defaults:` at the root: applied to every step that leaves a field unset."""


class Fix(_Strict):
    """The fixer a loop runs once per failed round, with the feedback batch."""

    resume: str | None = Field(
        default=None,
        description="Resume this earlier agent step's session instead of a new one",
    )
    agent: AgentName | None = None
    model: str | None = None
    # Allowed with `resume`: effort is set per run, not kept in the session.
    effort: Effort | None = None
    prompt: str | None = None
    prompt_file: str | None = None

    @model_validator(mode="after")
    def _one_prompt(self) -> Fix:
        if (self.prompt is None) == (self.prompt_file is None):
            raise ValueError("fix needs exactly one of 'prompt' or 'prompt_file'")
        if self.resume and (self.agent or self.model):
            raise ValueError("fix.resume reuses that step's agent and model")
        return self


class Loop(_Strict):
    max: int = Field(ge=1, le=20, description="Rounds, including the first")
    stop_if_no_progress: bool = False
    on_exhausted: OnExhausted = "needs-human"
    fix: Fix | None = None


class AgentStep(AgentSettings):
    name: StepName
    prompt: str | None = Field(default=None, description="Jinja template")
    prompt_file: str | None = Field(
        default=None, description="Path in the workflow folder; Jinja template"
    )
    resume: Literal["self"] | None = Field(
        default=None,
        description="self: in a loop, continue this step's own session from the "
        "previous round instead of starting fresh",
    )


class ShellStep(CommonSettings):
    name: StepName
    shell: str = Field(description="Jinja template; outputs are shell-quoted")
    exit_codes: list[ExitCode] = Field(default_factory=lambda: [0], min_length=1)
    pipefail: bool = True
    retry_flaky: int = Field(default=0, ge=0, le=5)


ActionStep = Annotated[
    Union[tuple(ACTIONS)],  # noqa: UP007 - a runtime tuple needs Union[...]
    Field(discriminator="action"),
]


class StepsBlock(_Strict):
    name: StepName
    steps: list[Step] = Field(min_length=1)
    loop: Loop | None = None


class ParallelBlock(_Strict):
    name: StepName
    parallel: list[Step] = Field(min_length=1)
    loop: Loop | None = None


def found_kind_keys(value: Any) -> list[str]:
    """The kind-deciding keys present in a raw step mapping."""
    if not isinstance(value, dict):
        return []
    return [k for k in KIND_KEYS if k in value]


def step_kind(value: Any) -> str | None:
    """Discriminator: the step's kind tag, or None when it has 0 or 2+ kinds."""
    if isinstance(value, BaseModel):
        value = value.model_dump()
    kinds = {_KIND_OF[k] for k in found_kind_keys(value)}
    if len(kinds) != 1 or len(found_kind_keys(value)) != 1:
        return None
    return kinds.pop()


Step = Annotated[
    Annotated[AgentStep, Tag("agent")]
    | Annotated[ShellStep, Tag("shell")]
    | Annotated[ActionStep, Tag("action")]
    | Annotated[StepsBlock, Tag("steps")]
    | Annotated[ParallelBlock, Tag("parallel")],
    Discriminator(
        step_kind,
        custom_error_type="step_kind",
        custom_error_message="a step needs exactly one of: " + ", ".join(KIND_KEYS),
    ),
]

STEP_TAGS = frozenset({"agent", "shell", "action", "steps", "parallel"})


class Workflow(_Strict):
    """The root of a workflow file (`<name>.yml` or `<name>/workflow.yml`)."""

    model_config = ConfigDict(extra="forbid")

    description: str | None = None
    defaults: Defaults = Field(default_factory=Defaults)
    steps: list[Step] = Field(min_length=1)
    loop: Loop | None = None


def agent_of(step: Any, defaults: Defaults) -> str:
    """The agent a step (or fixer) runs: its own, else the default."""
    return getattr(step, "agent", None) or defaults.agent or "claude"


def model_of(step: Any, defaults: Defaults) -> str:
    """The model a step (or fixer) runs: its own; else `defaults.model`, but
    only for the default agent, because a model name means nothing to
    another agent's CLI. "" leaves the choice to the agent."""
    own = getattr(step, "model", None)
    if own:
        return own
    if agent_of(step, defaults) == (defaults.agent or "claude"):
        return defaults.model or ""
    return ""


def agent_steps(workflow: Workflow) -> dict[str, AgentStep]:
    """Every agent step by its slash path."""
    out: dict[str, AgentStep] = {}

    def walk(steps: list[Any], prefix: str) -> None:
        for step in steps:
            path = f"{prefix}{step.name}"
            if isinstance(step, AgentStep):
                out[path] = step
            for key in ("steps", "parallel"):
                walk(getattr(step, key, None) or [], f"{path}/")

    walk(workflow.steps, "")
    return out


def step_agents(workflow: Workflow) -> dict[str, str]:
    """Agent step path -> the agent it runs."""
    steps = agent_steps(workflow).items()
    return {path: agent_of(step, workflow.defaults) for path, step in steps}


def step_models(workflow: Workflow) -> dict[str, str]:
    """Agent step path -> the model it runs ("" : the agent's choice)."""
    steps = agent_steps(workflow).items()
    return {path: model_of(step, workflow.defaults) for path, step in steps}


EFFORT_LEVELS: tuple[str, ...] = get_args(EffortLevel)
# Levels an agent's CLI lacks -> the level hive sends instead. The runners
# keep the same table (agents/ cannot import work/); a test pins the two.
EFFORT_FALLBACK: dict[str, dict[str, str]] = {"codex": {"max": "xhigh"}}


def effort_of(step: Any, defaults: Defaults, round_: int | None) -> str:
    """The effort level a step (or fixer) runs at in loop round `round_`
    (None: not in a loop, so the first level). Its own `effort`, else
    `defaults.effort` for every agent: unlike a model name, the levels mean
    the same to each CLI. A resumed fixer uses its own or the default, not
    the resumed step's. A list holds one level per round; the last repeats.
    "" leaves the choice to the agent."""
    levels = getattr(step, "effort", None) or defaults.effort
    if not levels:
        return ""
    return levels[min((round_ or 1) - 1, len(levels) - 1)]


def effort_sent(agent: str, level: str) -> str:
    """The level hive passes to `agent`'s CLI for `level`."""
    return EFFORT_FALLBACK.get(agent, {}).get(level, level)


StepsBlock.model_rebuild()
ParallelBlock.model_rebuild()
Workflow.model_rebuild()
