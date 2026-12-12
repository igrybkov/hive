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
        value = value.model_dump(exclude_none=True)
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


# --- States -----------------------------------------------------------------
# A workflow with `states:` is a set of states; a ticket is in one at a time.
# An agent state runs a step pipeline (as a `steps:` workflow does) and its
# outcome picks the next state. A human state waits for a person or a
# platform signal. `done` and `needs-human` are built in.

DONE = "done"
NEEDS_HUMAN = "needs-human"
BUILTIN_STATES: tuple[str, ...] = (DONE, NEEDS_HUMAN)

StateName = Annotated[
    str,
    Field(
        min_length=1,
        pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]*$",
        description="A state of this workflow, or a built-in one: done, needs-human",
    ),
]
MaxVisits = Annotated[int, Field(ge=1, le=20)]


class IssueLabel(_Strict):
    """The issue has this label."""

    type: Literal["issue_label"]
    label: str = Field(min_length=1)


class PrLabel(_Strict):
    """The ticket's pull request has this label."""

    type: Literal["pr_label"]
    label: str = Field(min_length=1)


class PrReview(_Strict):
    """A review of the ticket's pull request ends in this state."""

    type: Literal["pr_review"]
    state: Literal["approved", "changes_requested"]


class ProjectField(_Strict):
    """A GitHub Projects field of the issue has this value."""

    type: Literal["project_field"]
    field: str = Field(min_length=1)
    value: str = Field(min_length=1)


SIGNALS: tuple[type[BaseModel], ...] = (IssueLabel, PrLabel, PrReview, ProjectField)
SIGNAL_TAGS = frozenset(s.model_fields["type"].annotation.__args__[0] for s in SIGNALS)
Signal = Annotated[
    Union[SIGNALS],  # noqa: UP007 - a runtime tuple needs Union[...]
    Field(discriminator="type"),
]


class Verdicts(_Strict):
    """`on:` of an agent state: the next state by the pipeline's verdict."""

    pass_: StateName = Field(alias="pass")
    fail: StateName | None = Field(
        default=None, description="Unset: a failed pipeline goes to needs-human"
    )


_ROUTES = ("next", "on", "moves")


class _Routing(_Strict):
    """How an agent state picks the next state: exactly one of these."""

    next: StateName | None = None
    on: Verdicts | None = None
    moves: list[StateName] | None = Field(
        default=None,
        min_length=1,
        description="The agent picks one with `hive work done --move <state>`",
    )
    max_visits: MaxVisits | None = Field(
        default=None,
        description="Entries into this state from another agent state before "
        "on_cap applies; default: the workflow's",
    )
    on_cap: StateName | None = Field(
        default=None,
        description="Where to go at the visit cap; default: the workflow's",
    )

    @model_validator(mode="after")
    def _one_route(self) -> _Routing:
        routes = [k for k in _ROUTES if getattr(self, k) is not None]
        if len(routes) != 1:
            raise ValueError("an agent state needs exactly one of: next, on, moves")
        if getattr(self, "name", None) is not None:
            raise ValueError("a state takes its name from its key: remove name")
        return self


class AgentState(_Routing, AgentStep):
    """A state that is one agent step."""

    model_config = ConfigDict(
        extra="forbid",
        # Keeps the forms apart in the JSON Schema: `{next: x}` alone is a
        # PassState, never an AgentState.
        json_schema_extra={
            "anyOf": [{"required": ["prompt"]}, {"required": ["prompt_file"]}]
        },
    )

    name: StepName | None = None

    @model_validator(mode="after")
    def _one_prompt(self) -> AgentState:
        if (self.prompt is None) == (self.prompt_file is None):
            raise ValueError("an agent state needs exactly one of: prompt, prompt_file")
        return self


class ShellState(_Routing, ShellStep):
    """A state that is one shell step."""

    name: StepName | None = None


class StepsState(_Routing, StepsBlock):
    """A state that runs a `steps:` pipeline."""

    name: StepName | None = None


class ParallelState(_Routing, ParallelBlock):
    """A state that runs a `parallel:` block."""

    name: StepName | None = None


class PassState(_Strict):
    """A state with no work: it moves on at once."""

    next: StateName


class HumanState(_Strict):
    """hive does nothing here: a person moves the ticket, or a signal does."""

    human: Literal[True]
    moves: list[StateName] = Field(default_factory=list)
    on: dict[StateName, Signal] = Field(
        default_factory=dict,
        description="Target state -> the platform signal that moves the ticket there",
    )

    @model_validator(mode="after")
    def _has_exit(self) -> HumanState:
        if not self.moves and not self.on:
            raise ValueError("a human state needs moves or on signals")
        return self


# Keys that decide a state's kind, in the order errors list them. An action
# runs inside a state's `steps:`, never as a state by itself.
STATE_KIND_KEYS: tuple[str, ...] = (
    *(k for k in KIND_KEYS if k != "action"),
    "human",
    "next",
)
_PASS_KEYS = frozenset({"next"})


def state_kind(value: Any) -> str | None:
    """Discriminator: human, pass (only `next:`), or the step kind of an
    agent state. None for an action (actions run inside `steps:`) or a
    mapping with 0 or 2+ kinds."""
    if isinstance(value, BaseModel):
        return _STATE_TAG_OF.get(type(value))
    if not isinstance(value, dict):
        return None
    if "human" in value:
        return "human"
    if not found_kind_keys(value):
        return "pass" if set(value) <= _PASS_KEYS and value else None
    kind = step_kind(value)
    return None if kind == "action" else kind


State = Annotated[
    Annotated[AgentState, Tag("agent")]
    | Annotated[ShellState, Tag("shell")]
    | Annotated[StepsState, Tag("steps")]
    | Annotated[ParallelState, Tag("parallel")]
    | Annotated[PassState, Tag("pass")]
    | Annotated[HumanState, Tag("human")],
    Discriminator(
        state_kind,
        custom_error_type="state_kind",
        custom_error_message="a state needs exactly one of: "
        + ", ".join(STATE_KIND_KEYS),
    ),
]
STATE_MODELS: dict[str, type[BaseModel]] = {
    "agent": AgentState,
    "shell": ShellState,
    "steps": StepsState,
    "parallel": ParallelState,
    "pass": PassState,
    "human": HumanState,
}
_STATE_TAG_OF = {model: tag for tag, model in STATE_MODELS.items()}
STATE_TAGS = frozenset(STATE_MODELS)
_STATES_ONLY = ("start", "max_visits", "on_cap")


class Workflow(_Strict):
    """The root of a workflow file (`<name>.yml` or `<name>/workflow.yml`).

    Either `steps:` (one pipeline: today's workflows) or `states:`."""

    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={
            "oneOf": [{"required": ["steps"]}, {"required": ["states"]}]
        },
    )

    description: str | None = None
    defaults: Defaults = Field(default_factory=Defaults)
    steps: list[Step] | None = Field(default=None, min_length=1)
    loop: Loop | None = None
    states: dict[StateName, State] | None = Field(
        default=None,
        min_length=1,
        description="State name -> state; the first is the start unless start: says",
    )
    start: StateName | None = None
    max_visits: MaxVisits | None = Field(
        default=None,
        description="Entries into an agent state from another agent state "
        "before on_cap applies (default 3)",
    )
    on_cap: StateName | None = Field(
        default=None,
        description="Where the visit cap sends a ticket (default needs-human)",
    )

    @model_validator(mode="after")
    def _steps_or_states(self) -> Workflow:
        if (self.steps is None) == (self.states is None):
            raise ValueError("a workflow needs exactly one of: steps, states")
        if self.states is not None and self.loop is not None:
            raise ValueError("loop: goes inside a state with states:")
        if self.steps is not None:
            extra = [k for k in _STATES_ONLY if getattr(self, k) is not None]
            if extra:
                raise ValueError(f"{', '.join(extra)} only works with states:")
        return self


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


def _walk_agents(node: Any, path: str, out: dict[str, AgentStep]) -> None:
    """`node` and every step under it, by slash path (`path` is node's)."""
    if isinstance(node, AgentStep):
        out[path] = node
    for key in ("steps", "parallel"):
        for child in getattr(node, key, None) or []:
            _walk_agents(child, f"{path}/{child.name}" if path else child.name, out)


def agent_steps(workflow: Workflow) -> dict[str, AgentStep]:
    """Every agent step by its slash path; in a states workflow, paths start
    at the state's name."""
    out: dict[str, AgentStep] = {}
    if workflow.states is None:
        _walk_agents(workflow, "", out)
    for name, state in (workflow.states or {}).items():
        _walk_agents(state, name, out)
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
