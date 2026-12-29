"""Run one `hive work` step and turn what happened into an artifact.

Kinds: agent (and a loop's fixer), shell, action. Agents never write
artifacts or commit: `hive work done` leaves a note in the worktree outbox,
and after the process exits this module reads it, builds the artifact, and
commits the agent's changes.
"""

from __future__ import annotations

import json
import os
import time
import uuid
from collections.abc import Callable, Mapping
from contextlib import nullcontext
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ..agents import headless, run_codex
from ..agents.runner import (
    AgentEvent,
    AgentRunner,
    StepRequest,
    StepResult,
    StopStep,
    add_spend,
    clean_env,
)
from ..core import proc
from ..core.cancel import Cancel, CancelGroup
from ..core.errors import HiveError
from ..work import skills, templates
from ..work.artifacts import STOPPED, Artifact, ArtifactMeta, Finding, Outcome
from ..work.common import parse_duration
from ..work.engine import RunStep
from ..work.models import Defaults, agent_of, effort_of, model_of
from ..work.ports import Forge
from ..work.preamble import DEFAULT_PREAMBLE
from . import handoffs, work_actions, work_checks, work_sessions

OUTBOX = ".work/outbox"
DEFAULT_TIMEOUT = 30 * 60
TAIL_LINES = 200

Launch = Callable[..., StepResult]


@dataclass
class StepEnv:
    """What every step of one run shares."""

    ticket_ref: str
    workflow: str
    workflow_folder: Path
    worktree: Path
    main_repo: Path
    run_id: str
    defaults: Defaults
    base_ctx: dict[str, Any]
    runners: Mapping[str, AgentRunner]
    launch: Launch = headless.run
    on_event: Callable[[str, AgentEvent], None] = lambda step, event: None
    run_dir: Path | None = None  # where this ticket's artifacts live
    preamble_file: Path | None = None  # a folder workflow's preamble.md
    step_agents: dict[str, str] = field(default_factory=dict)  # path -> agent
    artifacts_ctx: dict[str, Any] = field(default_factory=dict)
    # Other states' and earlier visits' artifacts, under the current ones.
    retained_ctx: dict[str, Any] = field(default_factory=dict)
    sessions: dict[str, str] = field(default_factory=dict)  # step path -> id
    step_models: dict[str, str] = field(default_factory=dict)  # agent step path
    detached: proc.Detached = field(default_factory=proc.Detached)  # shell steps
    clock: Callable[[], float] = time.time
    cancel: Cancel | None = None  # `hive work stop`: kills running agents
    stops: CancelGroup | None = None  # `hive work stop --step`: one step each
    forge: Forge | None = None  # None: actions record a skip
    branch: str = ""
    shell_env_deny: tuple[str, ...] = ()  # env globs shell steps never get
    shared: bool = False  # the store is shared across hosts: push each commit
    # A state's earlier visit: step path -> its session, for a first try.
    carried: dict[str, str] = field(default_factory=dict)
    # A dead runner's step -> its session: continued once (work_sessions).
    crashed: dict[str, str] = field(default_factory=dict)
    # A step's session before its agent starts (the claim records it).
    on_session: Callable[[str, str], None] = lambda step, session: None
    reports: Any = None  # work_reports.ForgeReports, one per run


def outbox_path(worktree: Path, step: str, round_: int, attempt: int) -> Path:
    name = step.replace("/", "__")
    return worktree / OUTBOX / f"{name}.{round_}-{attempt}.json"


def _search(env: StepEnv) -> list[Path]:
    return templates.search_paths(env.workflow_folder)


def step_context(env: StepEnv, run: RunStep, step_vars: dict[str, str]) -> dict:
    ctx = dict(env.base_ctx)
    ctx["step"] = step_vars
    ctx["artifacts"] = env.artifacts_ctx
    if run.loop_max:
        ctx["loop"] = {"round": run.round, "max": run.loop_max}
    ctx["feedback"] = [
        {
            "step": f.step,
            "kind": f.kind,
            "summary": f.summary,
            "log_path": "",
            "findings": [x.model_dump() for x in f.shown],
        }
        for f in run.feedback
    ]
    ctx["findings"] = [x.model_dump() for f in run.feedback for x in f.shown]
    if run.threads:  # `hive work fix`: review threads (untrusted text)
        ctx["threads"] = [asdict(t) for t in run.threads]
    pr = work_actions.pr_context(env.forge, env.branch)
    if pr:
        ctx["pr"] = pr
    return ctx


def _render(env: StepEnv, text: str, ctx: dict, *, shell: bool = False) -> str:
    return templates.render(text, ctx, shell=shell, search=_search(env))


def _preamble(env: StepEnv) -> str:
    if env.preamble_file and env.preamble_file.is_file():
        return env.preamble_file.read_text(encoding="utf-8")
    return DEFAULT_PREAMBLE


def _prompt_text(env: StepEnv, step: Any) -> str:
    if getattr(step, "prompt", None) is not None:
        return step.prompt
    return (env.workflow_folder / step.prompt_file).read_text(encoding="utf-8")


def build_prompt(
    env: StepEnv,
    run: RunStep,
    agent: str,
    ctx: dict,
    step_env: Mapping[str, str] | None = None,
) -> str:
    preamble = _render(env, _preamble(env), ctx)
    prompt = _render(env, _prompt_text(env, run.step), ctx)
    if skills.slash_name(prompt):
        dirs = skills.search_dirs(
            agent,
            workflow_dir=env.workflow_folder,
            repo_root=env.worktree,
            home=Path.home(),
            environ={**os.environ, **(step_env or {})},
        )
        # A slash command only expands at the very start of the prompt.
        return f"{skills.translate_slash(prompt, agent, dirs).rstrip()}\n\n{preamble}"
    return f"{preamble}\n{prompt}"


resume_id = work_sessions.resume_id


def step_vars(env: StepEnv, run: RunStep) -> dict[str, str]:
    step = run.step
    agent = agent_of(step, env.defaults)
    model = model_of(step, env.defaults)
    if run.kind == "fix" and run.resume:  # the resumed session's agent and model
        agent = env.step_agents.get(run.resume, agent)
        model = env.step_models.get(run.resume, model)
    mode = getattr(step, "mode", None) or env.defaults.mode or "headless"
    name = run.path.rsplit("/", 1)[-1]
    resumed = "true" if resume_id(env, run) else ""
    round_ = None if run.loop_max is None else run.round
    effort = effort_of(step, env.defaults, round_)
    return dict(
        name=name, agent=agent, model=model, effort=effort, mode=mode, resumed=resumed
    )


def _timeout(env: StepEnv, step: Any) -> int:
    value = getattr(step, "timeout", None) or env.defaults.timeout
    return parse_duration(value) if value else DEFAULT_TIMEOUT


def _work_env(env: StepEnv, run: RunStep, outbox: Path | None) -> dict[str, str]:
    out = {
        "HIVE_WORK_RUN": env.run_id,
        "HIVE_WORK_TICKET": env.ticket_ref,
        "HIVE_WORK_STEP": run.path,
        "HIVE_WORK_ROUND": str(run.round),
        "HIVE_WORK_ATTEMPT": str(run.attempt),
    }
    if outbox:
        out["HIVE_WORK_OUTBOX"] = str(outbox)
    if env.run_dir:
        out["HIVE_WORK_DIR"] = str(env.run_dir)
    return out


PLUGIN_MANIFEST = ".claude-plugin/plugin.json"
CODEX_SKILLS = ".agents/skills"


def plugin_dirs(env: StepEnv, agent: str) -> tuple[Path, ...]:
    """A workflow folder with skills/ becomes a plugin for Claude and Copilot
    (the manifest is written if missing). Codex has no flag: its skills are
    linked into the worktree instead (see _link_codex_skills)."""
    skills_dir = env.workflow_folder / "skills"
    if agent == "codex" or not skills_dir.is_dir():
        return ()
    manifest = env.workflow_folder / PLUGIN_MANIFEST
    if not manifest.is_file():
        manifest.parent.mkdir(parents=True, exist_ok=True)
        manifest.write_text(
            json.dumps({"name": env.workflow, "version": "0.0.0"}, indent=2) + "\n",
            encoding="utf-8",
        )
    return (env.workflow_folder,)


def _link_codex_skills(env: StepEnv) -> None:
    skills_dir = env.workflow_folder / "skills"
    if not skills_dir.is_dir():
        return
    target = env.worktree / CODEX_SKILLS
    for skill in sorted(p for p in skills_dir.iterdir() if p.is_dir()):
        link = target / skill.name
        if link.is_symlink() or link.exists():
            continue  # a repo skill with that name wins; never overwrite
        target.mkdir(parents=True, exist_ok=True)
        link.symlink_to(skill.resolve(), target_is_directory=True)
        handoffs.exclude_from_git(env.worktree, f"{CODEX_SKILLS}/{skill.name}")


def _prepare_worktree(env: StepEnv, agent: str) -> None:
    handoffs.exclude_from_git(env.worktree, ".work/")
    if agent == "codex":
        rules = env.worktree / run_codex.RULES_FILE
        rules.parent.mkdir(parents=True, exist_ok=True)
        rules.write_text(run_codex.RULES, encoding="utf-8")
        handoffs.exclude_from_git(env.worktree, run_codex.RULES_FILE)
        _link_codex_skills(env)


def missing_skill(
    env: StepEnv, prompt: str, agent: str, step_env: dict[str, str]
) -> str | None:
    """Why the agent cannot run the `/name` a prompt starts with, or None.
    `step_env` (the step's rendered `env:`) wins over hive's environment. A
    CLAUDE_CONFIG_DIR the step sets must expand even without a `/name`."""
    name = skills.slash_name(prompt)
    if not name and skills.CLAUDE_CONFIG_ENV not in step_env:
        return None
    environ = {**os.environ, **step_env}
    try:
        if agent == "claude":  # before resolves(), which passes plugin names
            skills.claude_config_dir(environ)
        seen = not name or skills.resolves(
            name,
            agent,
            workflow_dir=env.workflow_folder,
            repo_root=env.worktree,
            environ=environ,
        )
    except HiveError as exc:  # a CLAUDE_CONFIG_DIR that does not expand
        return str(exc).rstrip(".")
    return None if seen else f"Skill `/{name}` is not visible to {agent}"


def _meta(env: StepEnv, run: RunStep, outcome: Outcome, **kw: Any) -> ArtifactMeta:
    return ArtifactMeta(
        ticket=env.ticket_ref,
        workflow=env.workflow,
        step=run.path,
        kind=run.kind,
        round=run.round,
        attempt=run.attempt,
        outcome=outcome,
        **kw,
    )


def read_outbox(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except OSError, ValueError:
        return None


NUDGE = "You stopped without calling `hive work done`. Call it now."


@dataclass(frozen=True)
class AgentOutcome:
    outcome: Outcome
    summary: str
    error_kind: str | None = None


def agent_outcome(
    note: dict | None, result: StepResult, runner: AgentRunner
) -> AgentOutcome:
    """The outcome rule. In order: a `hive work done` note wins; then errors
    that fail the same way every time (no retries); then any other error
    (non-zero exit, no final result event, a failure in the stream); a clean
    exit without a note is `fail` (the caller nudges the agent once first)."""
    if note:
        verdict = note.get("verdict")
        if verdict == "ask":
            return AgentOutcome("needs_input", note.get("question", ""))
        return AgentOutcome(
            "pass" if verdict == "pass" else "fail", note.get("summary", "")
        )
    last = f"\n\nLast message:\n{result.final_text}" if result.final_text else ""
    if result.error_kind == "startup":
        return AgentOutcome(
            "error", f"Startup check failed: {result.final_text}", "startup"
        )
    if result.exit_code in runner.fatal_exit_codes:
        why = f"{runner.name} rejected its arguments (exit {result.exit_code})."
        return AgentOutcome("error", why + last, "bad_flag")
    if result.exit_code != 0 or result.failed or not result.got_result:
        why = result.error_kind or (
            f"exit {result.exit_code}" if result.exit_code else "no result event"
        )
        said = f": {result.error_text}" if result.error_text else "."
        return AgentOutcome(
            "error", f"Agent stopped ({why}){said}{last}", result.error_kind
        )
    return AgentOutcome(
        "fail", f"The agent exited without running `hive work done`.{last}"
    )


def _needs_nudge(note: dict | None, result: StepResult, session_id: str | None) -> bool:
    clean = result.exit_code == 0 and result.got_result and not result.failed
    return note is None and clean and bool(session_id)


def _required_skill(prompt: str) -> str | None:
    return skills.slash_name(prompt)


def init_check(required_skill: str | None) -> Callable[[AgentEvent], None]:
    """Stop the step as soon as the agent reports its setup (Claude's
    `system/init`) without a skill the prompt needs."""

    def check(event: AgentEvent) -> None:
        if event.kind != "session" or event.skills is None or not required_skill:
            return
        names = set(event.skills)
        if required_skill in names or any(
            n.endswith(f":{required_skill}") for n in names
        ):
            return
        raise StopStep(f"skill /{required_skill} is not loaded in the agent session")

    return check


def _not_started_artifact(env: StepEnv, run: RunStep, agent: str, why: str) -> Artifact:
    body = f"## Summary\n\n{why}. The step did not start.\n"
    meta = _meta(env, run, "error", agent=agent, error_kind="startup")
    return Artifact(meta=meta, body=body)


def last_message_path(worktree: Path, step: str, round_: int, attempt: int) -> Path:
    """Codex's -o file: one per step, so parallel steps never share it."""
    name = step.replace("/", "__")
    return worktree / ".work" / "last-message" / f"{name}.{round_}-{attempt}.txt"


def _step_env(env: StepEnv, run: RunStep, ctx: dict) -> dict[str, str]:
    return {k: _render(env, v, ctx) for k, v in getattr(run.step, "env", {}).items()}


def _request(
    env: StepEnv,
    run: RunStep,
    runner: AgentRunner,
    prompt: str,
    step_env: dict[str, str],
    vars_: dict,
) -> StepRequest:
    outbox = outbox_path(env.worktree, run.path, run.round, run.attempt)
    outbox.unlink(missing_ok=True)
    last = last_message_path(env.worktree, run.path, run.round, run.attempt)
    last.parent.mkdir(parents=True, exist_ok=True)
    allowed = clean_env(
        os.environ,
        runner.env_allow,
        {**_work_env(env, run, outbox), **step_env},
        grant=work_checks.auth_grants(runner.name),
        deny=work_checks.secret_env(),
    )
    return StepRequest(
        worktree=env.worktree,
        prompt=prompt,
        model=vars_["model"] or None,
        effort=vars_["effort"] or None,
        session_id=str(uuid.uuid4()) if runner.presets_session_id else None,
        env=runner.filter_env(allowed),
        output_file=last,
        plugin_dirs=plugin_dirs(env, runner.name),
    )


def _launch(
    env: StepEnv,
    run: RunStep,
    runner: AgentRunner,
    req: StepRequest,
    argv: list[str],
    check,
    stderr_log: Path,
) -> StepResult:
    def on_event(event: AgentEvent) -> None:
        env.on_event(run.path, event)
        check(event)

    stderr_log.parent.mkdir(parents=True, exist_ok=True)
    return env.launch(
        runner,
        argv,
        cwd=env.worktree,
        env=req.env,
        timeout=_timeout(env, run.step),
        on_event=on_event,
        stderr_log=stderr_log,
        cancel=env.cancel,
    )


STDERR_TAIL = 40


def stderr_path(worktree: Path, step: str, round_: int, attempt: int, tag: str) -> Path:
    name = step.replace("/", "__")
    return worktree / ".work" / "logs" / f"{name}.{round_}-{attempt}.{tag}.stderr"


def _read_logs(paths: list[Path]) -> str:
    parts = []
    for path in paths:
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if text.strip():
            parts.append(f"[{path.name}]\n{text.rstrip()}")
    return "\n".join(parts)


def _stderr_section(log: str) -> str:
    """The tail of the agent's stderr, for a step that did not pass: the
    only trace of a CLI that quits before its stream starts."""
    if not log:
        return ""
    tail = "\n".join(log.splitlines()[-STDERR_TAIL:])
    return f"\n## Agent stderr (last {STDERR_TAIL} lines)\n\n```\n{tail}\n```\n"


def _iso(epoch: float | None, now: float) -> str | None:
    # A reset time that is not in the future would never be waited for: store
    # none, so a usage limit gets a guessed wait (engine.LIMIT_GUESSES of
    # them) and a rate limit the error backoff.
    if epoch is None or epoch <= now:
        return None
    stamp = datetime.fromtimestamp(epoch, UTC).replace(microsecond=0)
    return stamp.isoformat().replace("+00:00", "Z")


def run_agent(env: StepEnv, run: RunStep) -> tuple[Artifact, str | None]:
    """An agent step or a fixer: launch, wait, ingest the outbox. The runner
    commits afterwards (work_run), once per batch of parallel steps."""
    vars_ = step_vars(env, run)
    agent = vars_["agent"]
    runner = env.runners[agent]
    ctx = step_context(env, run, vars_)
    rendered = _render(env, _prompt_text(env, run.step), ctx)
    # Rendered once: a second render may differ (a random filter, an include).
    step_env = _step_env(env, run, ctx)
    problem = missing_skill(env, rendered, agent, step_env)
    if problem:
        return _not_started_artifact(env, run, agent, problem), None
    prompt = build_prompt(env, run, agent, ctx, step_env)
    req = _request(env, run, runner, prompt, step_env, vars_)
    _prepare_worktree(env, agent)
    check = init_check(_required_skill(rendered))
    argv, resumed = work_sessions.agent_argv(env, run, runner, req)
    if known := resumed or req.session_id:
        env.on_session(run.path, known)
    logs = [stderr_path(env.worktree, run.path, run.round, run.attempt, "run")]
    result = _launch(env, run, runner, req, argv, check, logs[0])
    session_id = result.session_id or resumed or req.session_id
    outbox = Path(req.env["HIVE_WORK_OUTBOX"])
    note = read_outbox(outbox)
    if _needs_nudge(note, result, session_id):
        assert session_id  # _needs_nudge checked it
        again = runner.resume_argv(req, session_id, NUDGE, headless=True)
        logs.append(
            stderr_path(env.worktree, run.path, run.round, run.attempt, "nudge")
        )
        second = _launch(env, run, runner, req, again, lambda e: None, logs[-1])
        result = add_spend(result, second)
        note = read_outbox(outbox)
    if session_id:
        env.sessions[run.path] = session_id
    got = agent_outcome(note, result, runner)
    findings = [Finding.model_validate(f) for f in (note or {}).get("findings", [])]
    meta = _meta(
        env,
        run,
        got.outcome,
        agent=agent,
        model=vars_["model"] or None,
        session_id=session_id,
        exit_code=result.exit_code,
        auth=result.auth,
        error_kind=got.error_kind if got.outcome == "error" else None,
        retry_at=_iso(result.retry_at, env.clock()) if got.outcome == "error" else None,
        cost_usd=result.cost_usd,
        premium_requests=result.premium_requests,
        tokens=result.tokens,
        findings=findings,
        question=(note or {}).get("question"),
        options=(note or {}).get("options", []),
        move=(note or {}).get("move"),
    )
    body = f"## Summary\n\n{got.summary.strip()}\n" if got.summary else ""
    log = _read_logs(logs)
    if got.outcome in ("fail", "error"):
        body += _stderr_section(log)
    return Artifact(meta=meta, body=body), log or None


def run_shell(env: StepEnv, run: RunStep) -> tuple[Artifact, str]:
    step = run.step
    ctx = step_context(env, run, step_vars(env, run))
    line = _render(env, step.shell, ctx, shell=True)
    flags = ["-o", "pipefail"] if step.pipefail else []
    extra = {k: _render(env, v, ctx) for k, v in step.env.items()}
    extra.update(_work_env(env, run, None))
    # Its own owner, so a stop of this step kills this command only.
    owner = proc.Detached() if env.cancel is not None else env.detached
    with env.cancel.on_set(owner.close) if env.cancel else nullcontext():
        result = proc.run(
            ["bash", *flags, "-c", f"{{ {line}\n}} 2>&1"],
            cwd=env.worktree,
            timeout=_timeout(env, step),
            # The deny list holds for the step's own env too.
            env=work_checks.shell_env({**os.environ, **extra}, env.shell_env_deny),
            detach=True,  # no terminal: a test that reads keys fails, never waits
            owner=owner,
        )
    log = result.stdout
    tail = "\n".join(log.splitlines()[-TAIL_LINES:])
    code = result.returncode
    if env.cancel is not None and env.cancel.is_set():  # killed by a stop
        meta = _meta(env, run, "error", exit_code=code, error_kind=STOPPED)
        return Artifact(meta=meta, body="## Summary\n\nStopped.\n"), log
    if code == 124:
        outcome: Outcome = "error"
    else:
        outcome = "pass" if code in step.exit_codes else "fail"
    body = f"## Summary\n\n`{line}` exited {code}.\n\n```\n{tail}\n```\n"
    return Artifact(meta=_meta(env, run, outcome, exit_code=code), body=body), log


def run_action(env: StepEnv, run: RunStep) -> tuple[Artifact, None]:
    """Actions run through the forge (work_actions); with none, a skip."""
    ctx = step_context(env, run, step_vars(env, run))
    got = work_actions.execute(
        env.forge,
        run.step,
        worktree=env.worktree,
        branch=env.branch,
        base=env.base_ctx["repo"]["default_branch"],
        render=lambda text: _render(env, text, ctx),
    )
    body = f"## Summary\n\n{got.summary}\n"
    return Artifact(meta=_meta(env, run, got.outcome), body=body), None


def execute(env: StepEnv, run: RunStep) -> tuple[Artifact, str | None]:
    try:
        if run.kind in ("agent", "fix"):
            return run_agent(env, run)
        if run.kind == "shell":
            return run_shell(env, run)
        return run_action(env, run)
    except templates.RenderError as exc:
        body = f"## Summary\n\nA template failed to render: {exc}\n"
        return Artifact(meta=_meta(env, run, "fail"), body=body), None
