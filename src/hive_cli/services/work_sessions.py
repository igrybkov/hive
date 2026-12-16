"""Which agent session a step launch continues.

- An answer resumes the step's own session (`ANSWER`).
- A dead runner's step continues the session it had (`crashed_session`,
  `CONTINUE`): the runner stopped (a crash, a reboot) while the agent
  worked, so the newest conversation of this very attempt is there.
- `resume: self` (engine-picked), a fixer's `resume`, or, in a step's
  first try, its session from the state's earlier visit (`resume_id`).
- Otherwise a new session.

`StepBeat` keeps each running step's session in the claim, recorded
before launch too, so `crashed_session` can continue every one.

`work_steps` is imported only for type checking: it imports this module.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from ..agents.runner import AgentEvent, AgentRunner, StepRequest
from ..core import hostid
from ..work.artifacts import Artifact
from ..work.engine import RunStep
from ..work.ports import Claim
from . import work_local

if TYPE_CHECKING:
    from .work_steps import StepEnv

ANSWER = """\
The user answered your question:

{answer}

Continue the step. End it with `hive work done` (or `hive work ask` again).
"""
CONTINUE = (
    "hive restarted this step: its runner stopped (a crash or a reboot) while "
    "you worked on it. Check what you already did in the worktree, finish the "
    "step, and end it with `hive work done` (or `hive work ask`)."
)


def resume_id(env: StepEnv, run: RunStep) -> str | None:
    """The session to continue: `resume: self`'s (engine-picked), fix.resume's,
    or, in a step's first try, its session from the state's earlier visit."""
    if run.resume_session:
        return run.resume_session
    if run.resume:
        return env.sessions.get(run.resume)
    return env.carried.get(run.path) if (run.round, run.attempt) == (1, 1) else None


def agent_argv(
    env: StepEnv, run: RunStep, runner: AgentRunner, req: StepRequest
) -> tuple[list[str], str | None]:
    """The launch argv, and the session it resumes (None: a new session).
    An answer resumes the step's own session (no session: start over, answer
    included). Then a dead runner's session of this step, once (`crashed`).
    Otherwise `resume_id` picks it."""
    if run.answer is not None:
        message = ANSWER.format(answer=run.answer)
        own = env.sessions.get(run.path)
        if own:
            return runner.resume_argv(req, own, message, headless=True), own
        fresh = replace(req, prompt=f"{req.prompt}\n\n{message}")
        return runner.headless_argv(fresh), None
    crashed = env.crashed.pop(run.path, None)
    if crashed:
        return runner.resume_argv(req, crashed, CONTINUE, headless=True), crashed
    session = resume_id(env, run)
    if session:
        return runner.resume_argv(req, session, req.prompt, headless=True), session
    return runner.headless_argv(req), None


SESSIONS = "sessions"  # Claim.extra: {running step path: its session}, JSON


def _claimed_sessions(claim: Claim) -> dict[str, str]:
    """The claim's {step: session} for the steps it names, a step named
    `start` too. A claim written without the map (one step) gives
    `session_id` for that step; never for the `start` placeholder a run
    acquires its claim with."""
    steps = [p for p in claim.step.split(", ") if p]
    try:
        stored = json.loads(claim.extra.get(SESSIONS) or "{}")
    except ValueError:
        stored = {}
    if not isinstance(stored, dict):
        stored = {}
    found = {p: str(stored[p]) for p in steps if stored.get(p)}
    if not found and len(steps) == 1 and steps[0] != "start" and claim.session_id:
        found = {steps[0]: claim.session_id}
    return found


def crashed_session(
    claim: Claim | None, artifacts: Iterable[Artifact], host: str | None = None
) -> dict[str, str]:
    """{step path: session id} of each step a dead runner of this host was
    running (`StepBeat` keeps the map in the claim); {} otherwise. A session
    that a stored artifact has is a finished try's: not carried."""
    if claim is None:
        return {}
    parts = work_local.owner_parts(claim.owner)
    if parts is None or not hostid.is_here(parts[0], host):
        return {}
    stored = {a.meta.session_id for a in artifacts if a.meta.session_id}
    return {p: s for p, s in _claimed_sessions(claim).items() if s not in stored}


def last_claim(claims: Any) -> Claim | None:
    """The ticket's claim, dead ones too: a crashed runner's or an expired
    take's. A GitHub ticket's `read()` shows only live claims, so it asks
    `held()` (the oldest claim nobody replaced); a claim file is read whole."""
    held = getattr(claims, "held", None)
    return held() if held is not None else claims.read()


class StepBeat(work_local.Heartbeat):
    """A Heartbeat that keeps, in its claim, the session of each step the
    claim names (`SESSIONS` in `extra`), so a resume after a crash or a
    reboot continues each one (`crashed_session`). `session_id` names a
    session only when the claim names one step: the latest reported session
    of parallel steps may be a sibling's."""

    def __init__(self, *args: Any, **kw: Any) -> None:
        super().__init__(*args, **kw)
        self.by_step: dict[str, str] = {}
        self.steps: list[str] = []

    def on_event(self, step: str, event: AgentEvent) -> None:
        if event.kind == "session" and event.session_id:
            with self._lock:
                self.by_step[step] = event.session_id
        super().on_event(step, event)

    def session(self, step: str, session_id: str) -> None:
        """A step's session, known before its agent starts (a preset id, a
        resumed one): some agents report it only at the end. Raises when
        the claim is lost: the agent must not start then."""
        self.on_event(step, AgentEvent("session", session_id=session_id))
        self.check()

    def _extra(self) -> dict[str, str]:
        extra = {k: v for k, v in self.claim.extra.items() if k != SESSIONS}
        running = {p: self.by_step[p] for p in self.steps if p in self.by_step}
        if running:
            extra[SESSIONS] = json.dumps(running, sort_keys=True)
        return extra

    def renew(self, **changes: str | None) -> None:
        with self._lock:
            if changes.get("step"):
                self.steps = str(changes["step"]).split(", ")
                if "session_id" not in changes:
                    one = len(self.steps) == 1
                    changes["session_id"] = (
                        self.by_step.get(self.steps[0]) if one else None
                    )
            # The store writes the extra of the claim it is given.
            self.claim = replace(self.claim, extra=self._extra())
            super().renew(**changes)

    def _retake(self) -> None:
        """Take the expired claim back, then put this beat's session map on
        it again: the store returns its stored copy, whose map may miss a
        session reported meanwhile."""
        super()._retake()
        if self.lost is None:
            self.claim = replace(self.claim, extra=self._extra())
