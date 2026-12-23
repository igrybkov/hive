"""advance(): the next actions for a run, from the workflow and its artifacts.

Pure: no files, processes or network. The run's position is never stored;
it is recomputed from the artifacts every time, so `advance` is re-entrant
and idempotent. Executors around it run the returned steps and write one
artifact per (step, round, attempt).

Rules:
- `steps:` runs children in order; a failed child ends the block.
- `parallel:` runs children at once and always waits for all of them.
- A loop runs its body; after a failed round it runs the fixer once with
  the feedback of every failed step, then runs the body again. It stops when
  the body passes, at `max`, or when `stop_if_no_progress` sees the same
  blocking problems again (no fewer, and each earlier one, by step and
  file, still there). Then `on_exhausted` applies. A finding a person
  dismissed (`hive work dismiss`) is not a problem and never reaches the
  fixer; the step's own outcome stays.
- `error` (crash, timeout, rate limit) retries the same round with
  attempt+1, up to `error_retries`, then the run needs a human. A usage
  limit never counts: one with a reset time is waited for; one with none has
  its own budget of LIMIT_GUESSES guessed waits (the runner spreads the wait
  cap over them), then the run needs a human. Deterministic errors
  (FATAL_ERRORS) go to a human at once, and so does a step whose work hive
  could not commit (COMMIT): its result is kept, never run again.
- A shell step that fails retries up to `retry_flaky` times first.
- `needs_input` waits for an answer; the answer comes back as attempt+1,
  which resumes the step's own session with the answer as the message. An
  attempt that carried it and errored (or was stopped) passes it on to the
  retry, so an answer is never lost on the way.
- A step stopped by `hive work stop` (error_kind STOPPED) runs again as
  attempt+1 when the run continues; stops never count as error retries.
- An agent step with `resume: self` in round 2+ gets the session of its
  newest earlier round that counts and ran the same agent
  (`RunStep.resume_session`); otherwise it starts fresh.
- A restart record (step RESTART_STEP, kind `restart`) starts a new epoch
  at a top-level step: from there on, only artifacts of that epoch or later
  count, so loops get their rounds back and error counts start over. Steps
  before it keep their results. A workflow-level loop restarts whole.
  Attempts keep counting across epochs, so no artifact key is reused.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any, Literal

from .actions import ActionStepBase
from .artifacts import (
    BLOCKING,
    COMMIT,
    FATAL_ERRORS,
    STOPPED,
    USAGE_LIMIT,
    ArtifactMeta,
    Finding,
)
from .models import (
    AgentStep,
    Defaults,
    Fix,
    Loop,
    ParallelBlock,
    ShellStep,
    StepsBlock,
    Workflow,
    agent_of,
)

Finish = Literal["done", "failed", "needs-human"]


@dataclass(frozen=True)
class Feedback:
    """What one failed step reports to the fixer."""

    step: str
    kind: str
    summary: str
    findings: tuple[Finding, ...] = ()

    @property
    def shown(self) -> tuple[Finding, ...]:
        """What a fixer gets: every finding but those a person dismissed."""
        return tuple(f for f in self.findings if f.status != "dismissed")


@dataclass(frozen=True)
class RunStep:
    path: str  # slash path; a loop's fixer is "<block>/fix"
    kind: str  # agent | shell | action | fix
    step: Any  # AgentStep | ShellStep | an action model | Fix
    round: int
    attempt: int
    loop_max: int | None = None
    feedback: tuple[Feedback, ...] = ()
    resume: str | None = None  # fixer: path of the agent step to resume
    resume_session: str | None = None  # `resume: self`: own earlier session id
    answer: str | None = None  # the user's answer to this step's question
    threads: tuple[Any, ...] = ()  # `hive work fix`: review.ThreadVars


@dataclass(frozen=True)
class Next:
    runs: tuple[RunStep, ...] = ()
    waiting: tuple[str, ...] = ()  # step paths waiting for an answer
    finished: Finish | None = None
    reason: str = ""
    exhausted: str = ""  # the path of the loop whose stop ended the run


@dataclass
class _State:
    status: Literal["passed", "failed", "pending", "stop"]
    runs: list[RunStep] = field(default_factory=list)
    waiting: list[str] = field(default_factory=list)
    feedback: list[Feedback] = field(default_factory=list)
    stop: Finish | None = None
    reason: str = ""
    exhausted: str = ""


COMMIT_HELD = (
    "hive could not commit its work; its result is kept: fix the cause "
    "(a locked signing agent?), then rerun"
)
RESTART_STEP = "@restart"  # not a valid step name, so it never collides


def _valid_from(workflow: Workflow, metas: Sequence[ArtifactMeta]) -> dict[str, int]:
    """Top-level step name -> the first epoch whose artifacts count."""
    names = [step.name for step in workflow.steps]
    valid = dict.fromkeys(names, 1)
    marks = sorted((m for m in metas if m.kind == "restart"), key=lambda m: m.epoch)
    for mark in marks:
        start = mark.restart_from
        known = start in names and not workflow.loop
        for name in names[names.index(start) if known else 0 :]:
            valid[name] = mark.epoch
    return valid


def current(
    workflow: Workflow, artifacts: Iterable[ArtifactMeta]
) -> list[ArtifactMeta]:
    """The artifacts that count: no restart records, nothing a restart dropped."""
    metas = list(artifacts)
    valid = _valid_from(workflow, metas)
    latest = max((m.epoch for m in metas if m.kind == "restart"), default=1)
    return [
        m
        for m in metas
        if m.kind != "restart" and m.epoch >= valid.get(m.step.split("/", 1)[0], latest)
    ]


class _Index:
    """Artifacts that count by (step, round), attempts in order; attempt
    numbers continue after every artifact, counted or not."""

    def __init__(self, workflow: Workflow, metas: Iterable[ArtifactMeta]):
        metas = list(metas)
        self.by_key: dict[tuple[str, int], list[ArtifactMeta]] = {}
        for meta in sorted(current(workflow, metas), key=lambda m: m.attempt):
            self.by_key.setdefault((meta.step, meta.round), []).append(meta)
        self.used: dict[tuple[str, int], int] = {}
        for meta in metas:
            key = (meta.step, meta.round)
            self.used[key] = max(self.used.get(key, 0), meta.attempt)

    def attempts(self, path: str, round_: int) -> list[ArtifactMeta]:
        return self.by_key.get((path, round_), [])

    def next_attempt(self, path: str, round_: int) -> int:
        return self.used.get((path, round_), 0) + 1


def _kind(step: Any) -> str:
    if isinstance(step, AgentStep):
        return "agent"
    if isinstance(step, ShellStep):
        return "shell"
    if isinstance(step, ActionStepBase):
        return "action"
    return "fix"


def _feedback(meta: ArtifactMeta, body_summary: str) -> Feedback:
    return Feedback(meta.step, meta.kind, body_summary, tuple(meta.findings))


@dataclass
class _Run:
    """One evaluation of the tree."""

    index: _Index
    summaries: dict[tuple[str, int, int], str]
    answers: Mapping[tuple[str, int, int], str]
    error_retries: int
    agent_paths: dict[str, str]  # step name and path -> path, for fix.resume
    defaults: Defaults

    def leaf(
        self,
        step: Any,
        path: str,
        round_: int,
        loop: Loop | None,
        extra: dict[str, Any] | None = None,
    ) -> _State:
        tries = self.index.attempts(path, round_)
        run = RunStep(
            path,
            _kind(step),
            step,
            round_,
            self.index.next_attempt(path, round_),
            loop.max if loop else None,
            **(extra or {}),
        )
        if not tries:
            return _State("pending", runs=[run])
        last = tries[-1]
        if last.outcome == "pass":
            return _State("passed")
        if last.outcome == "needs_input":
            answer = self.answers.get(last.key)
            if answer is None:
                return _State("pending", waiting=[path])
            return _State("pending", runs=[replace(run, answer=answer)])
        if last.outcome == "error" and last.error_kind == COMMIT and last.kept_outcome:
            return _State("stop", stop="needs-human", reason=f"{path}: {COMMIT_HELD}")
        if last.outcome == "error" and last.error_kind in FATAL_ERRORS:
            return _State(
                "stop",
                stop="needs-human",
                reason=f"{path}: {last.error_kind} error, not retried",
            )
        if last.outcome == "error":
            why = out_of_tries(tries, self.error_retries)
            if why is None:
                answer = _undelivered(tries, self.answers)
                return _State("pending", runs=[replace(run, answer=answer)])
            return _State("stop", stop="needs-human", reason=f"{path}: {why}")
        flaky = getattr(step, "retry_flaky", 0)
        fails = sum(1 for m in tries if m.outcome == "fail")
        if fails <= flaky:
            return _State("pending", runs=[run])
        summary = self.summaries.get(last.key, "")
        return _State("failed", feedback=[_feedback(last, summary)])

    def node(self, step: Any, prefix: str, round_: int, loop: Loop | None) -> _State:
        path = f"{prefix}{step.name}"
        if isinstance(step, (StepsBlock, ParallelBlock)):
            if step.loop:
                return self.loop_block(step, path, step.loop)
            return self.body(step, path, round_, loop)
        return self.leaf(step, path, round_, loop, self.own_session(step, path, round_))

    def own_session(self, step: Any, path: str, round_: int) -> dict[str, Any] | None:
        """`resume: self`: the session of the newest earlier round, from
        artifacts that count. An earlier round always ended in pass or fail,
        so a crashed attempt is never resumed. A session of another agent
        (the workflow changed) is skipped."""
        if not isinstance(step, AgentStep) or step.resume != "self":
            return None
        agent = agent_of(step, self.defaults)
        for earlier in range(round_ - 1, 0, -1):
            for meta in reversed(self.index.attempts(path, earlier)):
                if meta.session_id and meta.agent in (None, agent):
                    return {"resume_session": meta.session_id}
        return None

    def body(self, block: Any, path: str, round_: int, loop: Loop | None) -> _State:
        prefix = f"{path}/" if path else ""
        if isinstance(block, ParallelBlock):
            states = [self.node(c, prefix, round_, loop) for c in block.parallel]
            return _merge_parallel(states)
        for child in block.steps:
            state = self.node(child, prefix, round_, loop)
            if state.status != "passed":
                return state
        return _State("passed")

    def loop_block(self, block: Any, path: str, loop: Loop) -> _State:
        previous: _Problems | None = None
        for round_ in range(1, loop.max + 1):
            state = self.body(block, path, round_, loop)
            if state.status != "failed":
                return state
            problems = _Problems(
                _problem_count(state.feedback), _problem_keys(state.feedback)
            )
            done = _exhaustion(loop, round_, problems, previous)
            if done:
                return _exhausted(loop, path, state, done)
            previous = problems
            if loop.fix:
                fix = self.fixer(loop.fix, path, round_, loop, state.feedback)
                if fix.status in ("pending", "stop"):
                    return fix
        raise AssertionError("unreachable: the last round always exhausts")

    def fixer(
        self,
        fix: Fix,
        path: str,
        round_: int,
        loop: Loop,
        feedback: list[Feedback],
    ) -> _State:
        fix_path = f"{path}/fix" if path else "fix"
        extra = {
            "feedback": tuple(feedback),
            "resume": self.agent_paths.get(fix.resume) if fix.resume else None,
        }
        state = self.leaf(fix, fix_path, round_, loop, extra)
        # A fixer that reports `fail` still hands over to the next round:
        # the checks decide.
        return _State("passed") if state.status == "failed" else state


def _undelivered(
    tries: Sequence[ArtifactMeta], answers: Mapping[tuple[str, int, int], str]
) -> str | None:
    """An answer whose delivery never ended normally: every attempt since
    the question errored or was stopped. It goes with the next retry."""
    for meta in reversed(tries):
        if meta.outcome == "needs_input":
            return answers.get(meta.key)
        if meta.outcome != "error":
            return None
    return None


def counts_as_error(meta: ArtifactMeta) -> bool:
    """An error that uses up a retry. A usage limit is a wait (on its own
    budget when it named no reset), and a stop is the user's call: neither
    counts."""
    if meta.error_kind == COMMIT and meta.kept_outcome:
        return False  # its kept result is recorded again once committed
    if meta.error_kind in (STOPPED, USAGE_LIMIT):
        return False
    return meta.outcome == "error" and not meta.retry_at


def guessed_limit(meta: ArtifactMeta) -> bool:
    """A usage limit that named no reset time: hive guesses its wait."""
    limited = meta.outcome == "error" and meta.error_kind == USAGE_LIMIT
    return limited and not meta.retry_at


def out_of_tries(tries: Sequence[ArtifactMeta], error_retries: int) -> str | None:
    """Why a step whose last try errored stops, or None to try it again."""
    if (errors := sum(map(counts_as_error, tries))) > error_retries:
        return f"still failing with errors after {errors} tries"
    if (guesses := sum(map(guessed_limit, tries))) > LIMIT_GUESSES:
        return f"usage limit with no reset time after {guesses} tries"
    return None


BACKOFF = (30.0, 120.0, 300.0)  # seconds before the 1st, 2nd, 3rd+ re-run
LIMIT_WAIT = 1800.0  # a usage limit that named no reset: wait this long (capped)
LIMIT_GUESSES = 12  # guessed waits per step: 6h (the default cap) / LIMIT_WAIT

Runs = Iterable[tuple[str, int]]


def _tries(path: str, round_: int, metas: list[ArtifactMeta]) -> list[ArtifactMeta]:
    return sorted(
        (m for m in metas if (m.step, m.round) == (path, round_)),
        key=lambda m: m.attempt,
    )


def _guessed(tries: list[ArtifactMeta]) -> bool:
    """The last try is a usage limit that named no reset time."""
    return bool(tries) and guessed_limit(tries[-1])


def _wait_after(tries: list[ArtifactMeta], limit_wait: float) -> float:
    if _guessed(tries):
        return limit_wait  # not an error, but still a wait
    if not tries or not counts_as_error(tries[-1]):
        return 0.0
    counted = sum(1 for m in tries if counts_as_error(m))
    return BACKOFF[min(counted - 1, len(BACKOFF) - 1)]


def backoff(
    runs: Runs, metas: Iterable[ArtifactMeta], limit_wait: float = LIMIT_WAIT
) -> float:
    """Seconds to wait before re-running steps (path, round) whose last
    attempt was a counted error. A usage limit with a reset time waits for
    it instead, so it does not count here; one that named no reset does not
    count either, but waits `limit_wait`."""
    metas = list(metas)
    return max(
        (_wait_after(_tries(p, r, metas), limit_wait) for p, r in runs), default=0.0
    )


def unknown_limit(runs: Runs, metas: Iterable[ArtifactMeta]) -> bool:
    """Some run's last try is a usage limit that named no reset time."""
    metas = list(metas)
    return any(_guessed(_tries(p, r, metas)) for p, r in runs)


def agent_pauses(metas: Iterable[ArtifactMeta], now: float) -> dict[str, float]:
    """Agents waiting for a usage limit to reset: agent -> reset (epoch s).
    The limit belongs to the account, so it pauses every step of that agent."""
    out: dict[str, float] = {}
    for m in metas:
        if m.outcome == "error" and m.retry_at and m.agent:
            at = datetime.fromisoformat(m.retry_at.replace("Z", "+00:00")).timestamp()
            if at > now:
                out[m.agent] = max(out.get(m.agent, 0.0), at)
    return out


def _merge_parallel(states: Sequence[_State]) -> _State:
    stops = [s for s in states if s.status == "stop"]
    if stops:
        return stops[0]
    runs = [r for s in states for r in s.runs]
    waiting = [w for s in states for w in s.waiting]
    if runs or waiting:
        return _State("pending", runs=runs, waiting=waiting)
    failed = [f for s in states if s.status == "failed" for f in s.feedback]
    if failed:
        return _State("failed", feedback=failed)
    return _State("passed")


def _problem_count(feedback: Sequence[Feedback]) -> int:
    """Blocking findings, or 1 for a failed step that reported none (0 when
    a person dismissed every blocking one it had)."""
    total = 0
    for item in feedback:
        blocking = sum(1 for f in item.findings if f.blocking)
        total += blocking or (0 if _set_aside(item.findings) else 1)
    return total


@dataclass(frozen=True)
class _Problems:
    """A failed round's blocking problems: how many, and where."""

    count: int
    keys: frozenset[tuple[str, str]]

    def stalled_since(self, before: _Problems) -> bool:
        """No fewer problems than the round before, and none of its gone."""
        return self.count >= before.count and self.keys >= before.keys


def _problem_keys(feedback: Sequence[Feedback]) -> frozenset[tuple[str, str]]:
    """(step, file) of each blocking finding; (step, "") for a failed step
    that reported none (none when a person dismissed every blocking one).
    Finding ids are a reviewer's own per round: never matched."""
    keys: set[tuple[str, str]] = set()
    for item in feedback:
        found = {(item.step, f.path) for f in item.findings if f.blocking}
        if not found and not _set_aside(item.findings):
            found = {(item.step, "")}
        keys |= found
    return frozenset(keys)


def _set_aside(findings: Sequence[Finding]) -> bool:
    """A blocking-severity finding was dismissed."""
    return any(
        f.status == "dismissed" and f.severity in BLOCKING and not f.needs_decision
        for f in findings
    )


def _exhaustion(
    loop: Loop, round_: int, problems: _Problems, previous: _Problems | None
) -> str | None:
    """Why a failed round ends the loop, or None to fix and go again."""
    if round_ == loop.max:
        return f"failed {loop.max} rounds"
    if (
        loop.stop_if_no_progress
        and previous is not None
        and problems.stalled_since(previous)
    ):
        return "no progress"
    return None


def _exhausted(loop: Loop, path: str, state: _State, why: str) -> _State:
    if loop.on_exhausted == "fail":
        return state  # the loop block fails like any failed block
    return _State(
        "stop",
        feedback=state.feedback,
        stop="needs-human",
        reason=f"{path or 'workflow'}: {why}",
        exhausted=path or "workflow",
    )


def agent_paths(workflow: Workflow) -> dict[str, str]:
    """Agent step name and slash path -> slash path (for fix.resume)."""
    out: dict[str, str] = {}

    def walk(steps: Sequence[Any], prefix: str) -> None:
        for step in steps:
            path = f"{prefix}{step.name}"
            if isinstance(step, AgentStep):
                out.setdefault(step.name, path)
                out[path] = path
            for key in ("steps", "parallel"):
                children = getattr(step, key, None)
                if isinstance(children, list):
                    walk(children, f"{path}/")

    walk(workflow.steps, "")
    return out


def advance(
    workflow: Workflow,
    artifacts: Iterable[ArtifactMeta],
    *,
    summaries: dict[tuple[str, int, int], str] | None = None,
    answers: Mapping[tuple[str, int, int], str] | None = None,
    error_retries: int = 3,
) -> Next:
    """What to do next. `summaries` maps artifact keys to the feedback text a
    fixer gets (the artifact body's summary); missing keys mean "".
    `answers` maps the key of a `needs_input` artifact to the user's answer."""
    run = _Run(
        _Index(workflow, artifacts),
        summaries or {},
        answers or {},
        error_retries,
        agent_paths(workflow),
        workflow.defaults,
    )
    if workflow.loop:
        state = run.loop_block(workflow, "", workflow.loop)
    else:
        state = run.body(workflow, "", 1, None)
    if state.status == "passed":
        return Next(finished="done", reason="every step passed")
    if state.status == "failed":
        failed = ", ".join(f.step for f in state.feedback)
        return Next(finished="failed", reason=f"failed: {failed}")
    if state.status == "stop":
        return Next(finished=state.stop, reason=state.reason, exhausted=state.exhausted)
    return Next(runs=tuple(state.runs), waiting=tuple(state.waiting))


def frontier(
    workflow: Workflow,
    artifacts: Iterable[ArtifactMeta],
    *,
    error_retries: int = 3,
    answers: Mapping[tuple[str, int, int], str] | None = None,
) -> str | None:
    """The top-level step where the run stands (the first one that has not
    passed), or None when every step passed."""
    run = _Run(
        _Index(workflow, artifacts),
        {},
        answers or {},
        error_retries,
        agent_paths(workflow),
        workflow.defaults,
    )
    if workflow.loop:
        state = run.loop_block(workflow, "", workflow.loop)
        return None if state.status == "passed" else workflow.steps[0].name
    for step in workflow.steps:
        if run.node(step, "", 1, None).status != "passed":
            return step.name
    return None


def open_questions(
    workflow: Workflow,
    artifacts: Iterable[ArtifactMeta],
    *,
    answers: Mapping[tuple[str, int, int], str] | None = None,
    error_retries: int = 3,
) -> list[ArtifactMeta]:
    """The questions the run waits on now: the counted `needs_input`
    attempt of each step in `advance(...).waiting`. A question a restart
    dropped, or one that is answered, is not open."""
    metas = list(artifacts)
    nxt = advance(workflow, metas, answers=answers, error_retries=error_retries)
    latest: dict[str, ArtifactMeta] = {}
    # Within the counted epoch, rounds only grow: the newest is the current.
    for meta in sorted(current(workflow, metas), key=lambda m: (m.round, m.attempt)):
        latest[meta.step] = meta
    return [latest[path] for path in nxt.waiting if path in latest]
