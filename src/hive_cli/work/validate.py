"""Load a workflow and report every problem in one pass.

Schema errors come from pydantic (`issues.from_validation_error`). The
cross-field checks here walk the raw YAML, so they still run when the schema
fails elsewhere: unique step names, `fix.resume`, `resume: self` (only in
a loop body), `prompt_file` paths,
`/skill` prompts and every template.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from ..core.errors import HiveError
from . import skills, templates, validate_states
from .actions import TEMPLATED_FIELDS
from .issues import Issue, format_path, from_validation_error
from .lookup import WorkflowSource
from .models import Workflow, effort_sent, step_kind
from .yamlpos import Located, Path_, Pos, YamlSyntaxError, load

PREAMBLE_FILE = "preamble.md"
DEFAULT_AGENT = "claude"


@dataclass
class LoadedWorkflow:
    source: WorkflowSource
    located: Located | None = None
    model: Workflow | None = None
    issues: list[Issue] = field(default_factory=list)
    # Do not fail validation; shown next to the result.
    warnings: list[Issue] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.model is not None and not self.issues


def source_from_path(path: Path) -> WorkflowSource:
    """A WorkflowSource for an explicit file or folder (`hive work validate`)."""
    path = path.resolve()
    stem = path.name if path.is_dir() else path.stem
    return WorkflowSource(stem.removesuffix(".local"), "path", path)


@dataclass
class _Ctx:
    source: WorkflowSource
    located: Located
    repo_root: Path | None
    home: Path
    default_agent: str
    issues: list[Issue] = field(default_factory=list)
    warnings: list[Issue] = field(default_factory=list)
    # agent steps seen so far in document order: (slash path, name)
    agent_steps: list[tuple[str, str]] = field(default_factory=list)
    step_agents: dict[str, str] = field(default_factory=dict)  # slash -> agent
    loop_depth: int = 0
    default_effort: Any = None  # raw `defaults.effort`

    def add(self, path: Path_, message: str, **kw: Any) -> None:
        pos = kw.pop("pos", None) or self.located.value_pos(path)
        self.issues.append(
            Issue(self.source.file, pos, format_path(path), message, **kw)
        )


def _check_template(
    ctx: _Ctx, path: Path_, text: Any, *, shell: bool, file: Path | None = None
) -> None:
    if not isinstance(text, str):
        return
    search = templates.search_paths(ctx.source.folder)
    for problem in templates.check(text, shell=shell, search=search):
        if file is not None:
            pos = Pos(problem.line or 1, 1)
            ctx.issues.append(
                Issue(
                    file,
                    pos,
                    format_path(path),
                    problem.message,
                    problem.allowed,
                    problem.hint,
                )
            )
            continue
        message = problem.message
        if problem.line and problem.line > 1:
            message += f" (template line {problem.line})"
        ctx.add(path, message, allowed=problem.allowed, hint=problem.hint)


def _own_config_dir(item: dict, agent: str) -> str | None:
    """The CLAUDE_CONFIG_DIR a Claude step sets in its `env:`, or None."""
    env = item.get("env")
    own = env.get(skills.CLAUDE_CONFIG_ENV) if isinstance(env, dict) else None
    return own if agent == "claude" and isinstance(own, str) else None


def _is_template(text: str) -> bool:
    return any(mark in text for mark in ("{{", "{%", "{#"))


def _check_config_dir(ctx: _Ctx, path: Path_, item: dict, agent: str) -> None:
    """A step's own CLAUDE_CONFIG_DIR must expand, whatever its prompt is. A
    templated value is only known, and checked, when the step starts."""
    own = _own_config_dir(item, agent)
    if own is None or _is_template(own):
        return
    try:
        skills.claude_config_dir({skills.CLAUDE_CONFIG_ENV: own}, ctx.home)
    except HiveError as exc:
        ctx.add((*path, "env", skills.CLAUDE_CONFIG_ENV), str(exc))


def _check_skill(ctx: _Ctx, path: Path_, item: dict, agent: str, name: str) -> None:
    """The skill must be visible with the step's own CLAUDE_CONFIG_DIR, if it
    sets one. A templated value is unknown until the step starts, so that
    step's skill is only checked then (work_steps.missing_skill)."""
    own = _own_config_dir(item, agent)
    if own is not None and _is_template(own):
        return
    environ = None if own is None else {skills.CLAUDE_CONFIG_ENV: own}
    where: dict[str, Any] = {
        "workflow_dir": ctx.source.folder,
        "repo_root": ctx.repo_root,
        "home": ctx.home,
        "environ": environ,
    }
    try:
        if skills.resolves(name, agent, **where):
            return
    except HiveError as exc:
        if own is None:  # the shell's value; _check_config_dir reports the step's
            ctx.add((*path, "prompt"), str(exc))
        return
    ctx.add(
        (*path, "prompt"),
        f'skill "/{name}" is not visible to {agent}',
        hint=templates.did_you_mean(name, skills.known_names(agent, **where)),
    )


def _check_prompt(ctx: _Ctx, path: Path_, item: dict, agent: str) -> None:
    if "prompt" in item:
        prompt = item["prompt"]
        _check_template(ctx, (*path, "prompt"), prompt, shell=False)
        name = skills.slash_name(prompt) if isinstance(prompt, str) else None
        if name:
            _check_skill(ctx, path, item, agent, name)
    if "prompt_file" in item:
        rel = item["prompt_file"]
        if not isinstance(rel, str):
            return
        file = ctx.source.folder / rel
        if not file.is_file():
            ctx.add((*path, "prompt_file"), f'prompt_file "{rel}" not found')
            return
        _check_template(
            ctx,
            (*path, "prompt_file"),
            file.read_text(encoding="utf-8"),
            shell=False,
            file=file,
        )


def _check_settings(ctx: _Ctx, path: Path_, item: dict) -> None:
    env = item.get("env")
    if isinstance(env, dict):
        for key, value in env.items():
            _check_template(ctx, (*path, "env", key), value, shell=False)
    context = item.get("context")
    if isinstance(context, list):
        for index, value in enumerate(context):
            _check_template(ctx, (*path, "context", index), value, shell=False)


def _check_resume(ctx: _Ctx, path: Path_, resume: Any, before: int) -> None:
    if not isinstance(resume, str):
        return
    earlier = ctx.agent_steps[:before]
    matches = [p for p, name in earlier if resume in (p, name)]
    if len(matches) == 1:
        return
    fix_path = (*path, "loop", "fix", "resume")
    if not matches:
        names = [p for p, _ in earlier]
        ctx.add(
            fix_path,
            f'fix.resume "{resume}" is not an agent step that runs before this loop',
            allowed=tuple(names),
            hint=templates.did_you_mean(resume, names),
        )
    else:
        ctx.add(
            fix_path,
            f'fix.resume "{resume}" matches several steps; use the full path',
            allowed=tuple(matches),
        )


def _check_resume_self(ctx: _Ctx, path: Path_, item: dict) -> None:
    """`resume: self` continues the previous round's session: only a loop
    body has rounds."""
    if item.get("resume") == "self" and not ctx.loop_depth:
        ctx.add(
            (*path, "resume"),
            "resume: self only works on a step inside a loop body "
            "(outside a loop there is no earlier round to resume)",
            hint="move the step into a block with loop:, or remove resume",
        )


def _check_loop(ctx: _Ctx, path: Path_, loop: Any, agent_steps_before: int) -> None:
    if not isinstance(loop, dict) or not isinstance(loop.get("fix"), dict):
        return
    fix = loop["fix"]
    fix_path = (*path, "loop", "fix")
    _check_resume(ctx, path, fix.get("resume"), agent_steps_before)
    agent = fix.get("agent") or ctx.default_agent
    _check_prompt(ctx, fix_path, fix, agent if isinstance(agent, str) else "")
    _warn_effort(ctx, fix_path, _fixer_agent(ctx, fix, agent_steps_before), fix)


def _fixer_agent(ctx: _Ctx, fix: dict, before: int) -> str:
    """The agent a fixer runs: the resumed step's, else its own or the default."""
    resume = fix.get("resume")
    matches = [p for p, name in ctx.agent_steps[:before] if resume in (p, name)]
    if isinstance(resume, str) and len(matches) == 1:
        return ctx.step_agents.get(matches[0], ctx.default_agent)
    agent = fix.get("agent") or ctx.default_agent
    return agent if isinstance(agent, str) else ""


def _warn_effort(ctx: _Ctx, path: Path_, agent: str, item: dict) -> None:
    """A level the agent's CLI lacks runs at the nearest level it has."""
    own = item.get("effort")
    raw = own if own is not None else ctx.default_effort
    levels = [raw] if isinstance(raw, str) else raw if isinstance(raw, list) else []
    where = (*path, "effort") if own is not None else path
    source = "" if own is not None else " (from defaults.effort)"
    for level in dict.fromkeys(lv for lv in levels if isinstance(lv, str)):
        sent = effort_sent(agent, level)
        if sent == level:
            continue
        ctx.warnings.append(
            Issue(
                ctx.source.file,
                ctx.located.value_pos(where),
                format_path(where),
                f'{agent} runs "{level}" effort as "{sent}"{source}',
            )
        )


def _children(path: Path_, item: dict) -> Iterator[tuple[Path_, list]]:
    for key in ("steps", "parallel"):
        if isinstance(item.get(key), list):
            yield (*path, key), item[key]


def _walk_block(ctx: _Ctx, path: Path_, items: list, slash: str) -> None:
    first_at: dict[str, int] = {}
    for index, item in enumerate(items):
        item_path = (*path, index)
        if not isinstance(item, dict):
            continue
        name = item.get("name")
        if isinstance(name, str):
            if name in first_at:
                line = first_at[name]
                ctx.add(
                    (*item_path, "name"),
                    f'duplicate step name "{name}" (first at line {line})',
                )
            else:
                pos = ctx.located.value_pos((*item_path, "name"))
                first_at[name] = pos.line if pos else 0
        _walk_step(ctx, item_path, item, f"{slash}{name}" if name else slash)


def _walk_agent_step(ctx: _Ctx, path: Path_, item: dict, slash: str) -> None:
    agent = item.get("agent") or ctx.default_agent
    agent = agent if isinstance(agent, str) else ""
    _check_prompt(ctx, path, item, agent)
    _check_settings(ctx, path, item)
    _check_config_dir(ctx, path, item, agent)
    _check_resume_self(ctx, path, item)
    _warn_effort(ctx, path, agent, item)
    ctx.agent_steps.append((slash, slash.rsplit("/", 1)[-1]))
    ctx.step_agents[slash] = agent


def _walk_step(ctx: _Ctx, path: Path_, item: dict, slash: str) -> None:
    kind = step_kind(item)
    if kind == "agent":
        _walk_agent_step(ctx, path, item, slash)
    elif kind == "shell":
        _check_template(ctx, (*path, "shell"), item.get("shell"), shell=True)
        _check_settings(ctx, path, item)
    elif kind == "action":
        action = item.get("action")
        for key in TEMPLATED_FIELDS.get(action, ()) if isinstance(action, str) else ():
            _check_template(ctx, (*path, key), item.get(key), shell=False)
    elif kind in ("steps", "parallel"):
        before = len(ctx.agent_steps)
        has_loop = isinstance(item.get("loop"), dict)
        if has_loop and ctx.loop_depth:
            ctx.add(
                (*path, "loop"),
                "loops cannot nest: artifacts are keyed by a single round number",
            )
        ctx.loop_depth += has_loop
        for child_path, items in _children(path, item):
            _walk_block(ctx, child_path, items, f"{slash}/")
        ctx.loop_depth -= has_loop
        _check_loop(ctx, path, item.get("loop"), before)
        if kind == "parallel":
            _warn_parallel_editors(ctx, path, ctx.agent_steps[before:])


def _warn_parallel_editors(ctx: _Ctx, path: Path_, agents: list) -> None:
    """Parallel agent steps share one worktree and one commit."""
    if len(agents) < 2:
        return
    names = ", ".join(name for _, name in agents)
    ctx.warnings.append(
        Issue(
            ctx.source.file,
            ctx.located.value_pos((*path, "name")) or ctx.located.value_pos(path),
            format_path(path),
            f"{len(agents)} agent steps run at once in one worktree: {names}",
            hint="they may edit the same files; keep all but one to reviewing",
        )
    )


def _walk_states(ctx: _Ctx, states: dict) -> None:
    """Each state's pipeline on its own, as `states.state_pipeline` builds
    it: a `steps:` state is a root block; any other is one step named
    after the state."""
    for name, state in states.items():
        if not isinstance(state, dict) or state.get("human"):
            continue
        path: Path_ = ("states", name)
        ctx.agent_steps = []
        ctx.step_agents = {}
        if isinstance(state.get("steps"), list):
            ctx.loop_depth = int(isinstance(state.get("loop"), dict))
            _walk_block(ctx, (*path, "steps"), state["steps"], "")
            _check_loop(ctx, path, state.get("loop"), 0)
        elif step_kind(state) not in (None, "action"):
            ctx.loop_depth = 0
            _walk_step(ctx, path, state, str(name))
    ctx.loop_depth = 0


def _cross_checks(ctx: _Ctx) -> None:
    raw = ctx.located.data
    if isinstance(raw.get("defaults"), dict):
        _check_settings(ctx, ("defaults",), raw["defaults"])
    if isinstance(raw.get("steps"), list):
        ctx.loop_depth = int(isinstance(raw.get("loop"), dict))
        _walk_block(ctx, ("steps",), raw["steps"], "")
        _check_loop(ctx, (), raw.get("loop"), 0)
    if isinstance(raw.get("states"), dict):
        _walk_states(ctx, raw["states"])
        validate_states.check(raw, ctx.located, ctx.source.file, ctx.add, ctx.warnings)
    preamble = ctx.source.folder / PREAMBLE_FILE
    if ctx.source.is_folder and preamble.is_file():
        _check_template(
            ctx,
            (),
            preamble.read_text(encoding="utf-8"),
            shell=False,
            file=preamble,
        )


def load_workflow(
    source: WorkflowSource,
    *,
    repo_root: Path | None,
    home: Path | None = None,
) -> LoadedWorkflow:
    """Parse, validate and cross-check one workflow; never raises on bad input."""
    loaded = LoadedWorkflow(source)
    file = source.file
    try:
        text = file.read_text(encoding="utf-8")
    except OSError as exc:
        loaded.issues.append(Issue(file, None, "", f"cannot read: {exc.strerror}"))
        return loaded
    try:
        located = load(text)
    except YamlSyntaxError as exc:
        loaded.issues.append(Issue(file, exc.pos, "", f"YAML syntax: {exc}"))
        return loaded
    loaded.located = located
    for path, pos, message in located.problems:
        loaded.issues.append(Issue(file, pos, format_path(path), message))
    if not isinstance(located.data, dict):
        loaded.issues.append(
            Issue(
                file,
                Pos(1, 1),
                "",
                "a workflow must be a mapping with steps: or states:",
            )
        )
        return loaded
    try:
        model = Workflow.model_validate(located.data)
    except ValidationError as exc:
        loaded.issues += from_validation_error(exc, located, file)
        model = None
    defaults = located.data.get("defaults")
    default_agent = (
        defaults.get("agent") if isinstance(defaults, dict) else None
    ) or DEFAULT_AGENT
    ctx = _Ctx(
        source,
        located,
        repo_root,
        home or Path.home(),
        default_agent if isinstance(default_agent, str) else DEFAULT_AGENT,
    )
    if isinstance(defaults, dict):
        ctx.default_effort = defaults.get("effort")
    _cross_checks(ctx)
    loaded.issues += ctx.issues
    loaded.warnings = ctx.warnings
    loaded.issues.sort(
        key=lambda i: (str(i.file), (i.pos.line, i.pos.column) if i.pos else (0, 0))
    )
    loaded.model = model
    return loaded
