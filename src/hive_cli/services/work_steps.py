"""Run one `hive work` step and turn what happened into an artifact.

Kinds: agent (and a loop's fixer), shell, action. Agents never write
artifacts or commit: `hive work done` leaves a note in the worktree outbox,
and after the process exits this module reads it, builds the artifact, and
commits the agent's changes.
"""

from __future__ import annotations

import json
import os
import shutil
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ..agents import headless, run_codex, run_copilot
from ..agents.runner import (
    AgentEvent,
    AgentRunner,
    StepRequest,
    StepResult,
    StopStep,
    clean_env,
)
from ..core import proc
from ..core.errors import HiveError
from ..work import skills, templates
from ..work.artifacts import Artifact, ArtifactMeta, Finding, Outcome
from ..work.common import parse_duration
from ..work.engine import RunStep
from ..work.models import Defaults
from ..work.preamble import DEFAULT_PREAMBLE
from . import handoffs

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
    sessions: dict[str, str] = field(default_factory=dict)  # step path -> id


def outbox_path(worktree: Path, step: str, round_: int, attempt: int) -> Path:
    name = step.replace("/", "__")
    return worktree / OUTBOX / f"{name}.{round_}-{attempt}.json"


def _search(env: StepEnv) -> list[Path]:
    return templates.search_paths(env.workflow_folder)


def _context(env: StepEnv, run: RunStep, step_vars: dict[str, str]) -> dict:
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
            "findings": [x.model_dump() for x in f.findings],
        }
        for f in run.feedback
    ]
    ctx["findings"] = [x.model_dump() for f in run.feedback for x in f.findings]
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


def translate_slash(prompt: str, agent: str, skill_dirs: list[Path]) -> str:
    """`/name args` in the form each agent understands."""
    name = skills.slash_name(prompt)
    if not name:
        return prompt
    rest = prompt.strip()[len(name) + 1 :]
    if agent == "codex":
        return f"${name}{rest}"
    if agent == "copilot":
        body = skills.skill_body(name, skill_dirs)
        return f"{body}\n{rest.strip()}" if body else prompt
    return prompt


def build_prompt(env: StepEnv, run: RunStep, agent: str, ctx: dict) -> str:
    preamble = _render(env, _preamble(env), ctx)
    prompt = _render(env, _prompt_text(env, run.step), ctx)
    if skills.slash_name(prompt):
        dirs = skills.search_dirs(
            agent,
            workflow_dir=env.workflow_folder,
            repo_root=env.worktree,
            home=Path.home(),
        )
        # A slash command only expands at the very start of the prompt.
        return f"{translate_slash(prompt, agent, dirs).rstrip()}\n\n{preamble}"
    return f"{preamble}\n{prompt}"


def step_vars(env: StepEnv, run: RunStep) -> dict[str, str]:
    step = run.step
    agent = getattr(step, "agent", None) or env.defaults.agent or "claude"
    model = getattr(step, "model", None) or env.defaults.model or ""
    if run.kind == "fix" and run.resume:
        agent = env.step_agents.get(run.resume, agent)
    mode = getattr(step, "mode", None) or env.defaults.mode or "headless"
    name = run.path.rsplit("/", 1)[-1]
    return {"name": name, "agent": agent, "model": model, "mode": mode}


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


def missing_skill(env: StepEnv, prompt: str, agent: str) -> str | None:
    """The `/name` a prompt starts with, when the agent cannot see it."""
    name = skills.slash_name(prompt)
    if not name:
        return None
    seen = skills.resolves(
        name, agent, workflow_dir=env.workflow_folder, repo_root=env.worktree
    )
    return None if seen else name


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
        return AgentOutcome("error", f"Agent stopped ({why}).{last}", result.error_kind)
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


def _skill_missing_artifact(
    env: StepEnv, run: RunStep, agent: str, name: str
) -> Artifact:
    body = (
        f"## Summary\n\nSkill `/{name}` is not visible to {agent}. "
        "The step did not start.\n"
    )
    meta = _meta(env, run, "error", agent=agent, error_kind="startup")
    return Artifact(meta=meta, body=body)


def last_message_path(worktree: Path, step: str, round_: int, attempt: int) -> Path:
    """Codex's -o file: one per step, so parallel steps never share it."""
    name = step.replace("/", "__")
    return worktree / ".work" / "last-message" / f"{name}.{round_}-{attempt}.txt"


def _request(
    env: StepEnv, run: RunStep, runner: AgentRunner, prompt: str, ctx: dict, model: str
) -> StepRequest:
    outbox = outbox_path(env.worktree, run.path, run.round, run.attempt)
    outbox.unlink(missing_ok=True)
    last = last_message_path(env.worktree, run.path, run.round, run.attempt)
    last.parent.mkdir(parents=True, exist_ok=True)
    step_env = {
        k: _render(env, v, ctx) for k, v in getattr(run.step, "env", {}).items()
    }
    allowed = clean_env(
        os.environ, runner.env_allow, {**_work_env(env, run, outbox), **step_env}
    )
    return StepRequest(
        worktree=env.worktree,
        prompt=prompt,
        model=model or None,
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
) -> StepResult:
    def on_event(event: AgentEvent) -> None:
        env.on_event(run.path, event)
        check(event)

    return env.launch(
        runner,
        argv,
        cwd=env.worktree,
        env=req.env,
        timeout=_timeout(env, run.step),
        on_event=on_event,
    )


def _merge(first: StepResult, second: StepResult) -> StepResult:
    """The nudge's result, with the first run's spend added in."""
    second.session_id = second.session_id or first.session_id
    second.cost_usd = (
        None
        if first.cost_usd is None and second.cost_usd is None
        else (first.cost_usd or 0.0) + (second.cost_usd or 0.0)
    )
    if first.premium_requests is not None or second.premium_requests is not None:
        second.premium_requests = (first.premium_requests or 0.0) + (
            second.premium_requests or 0.0
        )
    for key, value in first.tokens.items():
        second.tokens[key] = second.tokens.get(key, 0) + value
    return second


def _iso(epoch: float | None) -> str | None:
    if epoch is None:
        return None
    stamp = datetime.fromtimestamp(epoch, UTC).replace(microsecond=0)
    return stamp.isoformat().replace("+00:00", "Z")


def run_agent(env: StepEnv, run: RunStep) -> tuple[Artifact, str | None]:
    """An agent step or a fixer: launch, wait, ingest the outbox. The runner
    commits afterwards (work_run), once per batch of parallel steps."""
    vars_ = step_vars(env, run)
    agent = vars_["agent"]
    runner = env.runners[agent]
    ctx = _context(env, run, vars_)
    rendered = _render(env, _prompt_text(env, run.step), ctx)
    missing = missing_skill(env, rendered, agent)
    if missing:
        return _skill_missing_artifact(env, run, agent, missing), None
    prompt = build_prompt(env, run, agent, ctx)
    req = _request(env, run, runner, prompt, ctx, vars_["model"])
    _prepare_worktree(env, agent)
    check = init_check(_required_skill(rendered))
    resume_id = env.sessions.get(run.resume) if run.resume else None
    argv = (
        runner.resume_argv(req, resume_id, prompt, headless=True)
        if resume_id
        else runner.headless_argv(req)
    )
    result = _launch(env, run, runner, req, argv, check)
    session_id = result.session_id or resume_id or req.session_id
    outbox = Path(req.env["HIVE_WORK_OUTBOX"])
    note = read_outbox(outbox)
    if _needs_nudge(note, result, session_id):
        assert session_id  # _needs_nudge checked it
        again = runner.resume_argv(req, session_id, NUDGE, headless=True)
        result = _merge(result, _launch(env, run, runner, req, again, lambda e: None))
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
        error_kind=got.error_kind if got.outcome == "error" else None,
        retry_at=_iso(result.retry_at) if got.outcome == "error" else None,
        cost_usd=result.cost_usd,
        premium_requests=result.premium_requests,
        tokens=result.tokens,
        findings=findings,
        question=(note or {}).get("question"),
        options=(note or {}).get("options", []),
    )
    body = f"## Summary\n\n{got.summary.strip()}\n" if got.summary else ""
    return Artifact(meta=meta, body=body), None


def first_line(text: str) -> str:
    for line in text.splitlines():
        line = line.strip(" #")
        if line:
            return line[:72]
    return ""


def summary_of(artifact: Artifact) -> str:
    return artifact.body.split("## Summary", 1)[-1].split("\n## ", 1)[0].strip()


def commit_changes(worktree: Path, message: str) -> str | None:
    """The runner commits after agent steps; agents never do. No changes, no
    commit. Uses the user's git identity and signing. Returns git's error
    text when `add` or `commit` fails, else None."""
    git = ["git", "-C", str(worktree)]
    added = proc.run([*git, "add", "-A"], timeout=60)
    if not added.ok:
        return (added.stderr or added.stdout).strip() or "git add failed"
    if proc.run([*git, "diff", "--cached", "--quiet"], timeout=60).ok:
        return None
    done = proc.run([*git, "commit", "-q", "-m", message], timeout=120)
    if not done.ok:
        return (done.stderr or done.stdout).strip() or "git commit failed"
    return None


def commit_message(done: list[Artifact]) -> str:
    """One step: `<path>: <summary line>`. A parallel batch: the block path
    and every step name, so one commit records the whole block."""
    if len(done) == 1:
        a = done[0]
        return f"{a.meta.step}: {first_line(summary_of(a)) or a.meta.outcome}"
    paths = [a.meta.step for a in done]
    parents = {p.rpartition("/")[0] for p in paths}
    block = parents.pop() if len(parents) == 1 else ""
    names = ", ".join(p.removeprefix(f"{block}/") if block else p for p in paths)
    return f"{block}: {names}" if block else names


def commit_batch(worktree: Path, done: list[Artifact]) -> None:
    """Commit what a batch of agent steps changed. Never retried unsigned:
    on failure every agent step of the batch becomes an error (and retries
    with backoff); the changes stay in the worktree for the next commit."""
    agents = [a for a in done if a.meta.kind in ("agent", "fix")]
    if not agents:
        return
    failed = commit_changes(worktree, commit_message(agents))
    if not failed:
        return
    for artifact in agents:
        artifact.meta.outcome = "error"
        artifact.meta.error_kind = "commit"
        artifact.body += f"\n## Commit failed\n\n```\n{failed}\n```\n"


def run_shell(env: StepEnv, run: RunStep) -> tuple[Artifact, str]:
    step = run.step
    ctx = _context(env, run, step_vars(env, run))
    line = _render(env, step.shell, ctx, shell=True)
    flags = ["-o", "pipefail"] if step.pipefail else []
    extra = {k: _render(env, v, ctx) for k, v in step.env.items()}
    extra.update(_work_env(env, run, None))
    result = proc.run(
        ["bash", *flags, "-c", f"{{ {line}\n}} 2>&1"],
        cwd=env.worktree,
        timeout=_timeout(env, step),
        env={**os.environ, **extra},
    )
    log = result.stdout
    tail = "\n".join(log.splitlines()[-TAIL_LINES:])
    code = result.returncode
    if code == 124:
        outcome: Outcome = "error"
    else:
        outcome = "pass" if code in step.exit_codes else "fail"
    body = f"## Summary\n\n`{line}` exited {code}.\n\n```\n{tail}\n```\n"
    return Artifact(meta=_meta(env, run, outcome, exit_code=code), body=body), log


def run_action(env: StepEnv, run: RunStep) -> tuple[Artifact, None]:
    """Actions need a forge. With none, record a skip so a local run can end
    at a branch plus a report."""
    body = f"## Summary\n\nSkipped `{run.step.action}`: no forge is configured.\n"
    return Artifact(meta=_meta(env, run, "pass"), body=body), None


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


def startup_checks(
    agents: set[str], parent_env: Mapping[str, str], which=shutil.which
) -> list[str]:
    """Fail fast before any step runs. Returns warnings; raises HiveError."""
    warnings = []
    for agent in sorted(agents):
        if not which(agent):
            raise HiveError(
                f"{agent} is not on PATH, and this workflow uses it",
                hint=f"install {agent}, or pick a workflow without it",
            )
    if "claude" in agents and parent_env.get("ANTHROPIC_API_KEY"):
        warnings.append(
            "ANTHROPIC_API_KEY is set. hive does not pass it to Claude, so the "
            "run uses your subscription."
        )
    if "copilot" in agents:
        problem = run_copilot.token_problem(parent_env)
        if problem:
            raise HiveError(
                problem,
                hint="unset it to use `copilot login`, or make a fine-grained "
                'PAT with only the "Copilot Requests" permission',
            )
    if "codex" in agents:
        warnings += _codex_version()
    return warnings


def _codex_version() -> list[str]:
    result = proc.run(["codex", "--version"], timeout=15)
    version = run_codex.parse_version(result.stdout)
    shown = ".".join(map(str, version)) if version else "unknown"
    if version and version < run_codex.SUPPORTED_MIN:
        raise HiveError(
            f"codex {shown} is too old for hive work",
            hint="need 0.169.0 or newer: exec must skip untrusted .codex/ config",
        )
    if version != run_codex.TESTED:
        return [f"codex {shown} is not the tested version (0.175.0); continuing"]
    return []
