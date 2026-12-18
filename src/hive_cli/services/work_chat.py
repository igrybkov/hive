"""A chat session takes an interactive state: `hive work take`, `hive work
done --ticket`, `hive work release`. The `/hive-workflow` skill (shipped
in `work/plugin/`) calls these; it holds no state of its own.

`take` runs the ticket like `hive work <ticket>` does, under the claim, but
runs no step: it stops where the current state's interactive step waits,
renders that step's prompt as a step would get it, and hands the claim to
the chat. A chat claim's owner has no pid (`<host>:chat:<take id>`), so
only its expiry ends it (`work_local.claim_stale`): the `take` process is
gone at once, and no runner takes the state meanwhile. `done` and
`release` name the take id, so a chat whose take was taken over (`take
--force`) cannot record its late result under the new take.

`done --ticket` records the chat's result as the step's artifact (stamped
like any step, after hive commits the worktree), then gives the claim
back. The next run (`hive work <ticket> --headless`) reads it and moves on.
`--session` names the chat's Claude session: kept when `claude --resume`
finds it from the worktree, so a later take of the state names it.
`release` gives the claim back with nothing recorded.

A GitHub ticket (`#10`, `gh:owner/repo#10`) works the same way: its claim
is a marker comment that `done` and `release` find by owner from their
own process. `take` provisions the ticket's worktree; `done` and
`release` need it. Each entry point binds the workflow's states on the
source before it reads the ticket, so its state label and the answers in
its replies read right.
"""

from __future__ import annotations

import os
import re
import shlex
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Literal

from ..agents import run_claude
from ..agents import runners as agent_runners
from ..core import hostid
from ..core.errors import HiveError
from ..work import engine, skills, states
from ..work.artifacts import Artifact, ArtifactMeta, Finding
from ..work.models import DONE
from ..work.ports import Claim, ClaimTaken
from . import (
    work_commits,
    work_events,
    work_local,
    work_open,
    work_restart,
    work_run,
    work_sessions,
    work_states,
    work_states_board,
    work_states_vars,
    work_steps,
)

PLUGIN_DIR = Path(__file__).resolve().parent.parent / "work" / "plugin"
CHAT = "chat"  # Claim.extra["mode"] of a chat session's claim
# A person at a chat may take hours; an abandoned take blocks the state
# this long (or until `hive work release`).
CHAT_TTL = 8 * 60 * 60
# The chat runs in Claude Code: the prompt's slash command is Claude's form.
CHAT_AGENT = "claude"


def plugin_dir() -> Path:
    """The plugin folder for `claude --plugin-dir`."""
    return PLUGIN_DIR


def is_chat(claim: Claim | None) -> bool:
    return bool(claim) and claim.extra.get("mode") == CHAT  # type: ignore[union-attr]


def chat_owner(take_id: str) -> str:
    return f"{hostid.this_host()}:{CHAT}:{take_id}"


def take_id_of(claim: Claim) -> str:
    return claim.owner.rpartition(f":{CHAT}:")[2]


@dataclass(frozen=True)
class Taken:
    ticket: str
    workflow: str
    state: str
    step: str  # the artifact step: <state>@<visit>/<path>
    kind: str
    round: int
    attempt: int
    worktree: Path
    prompt: str
    epoch: int = 1
    fingerprint: str | None = None
    again: bool = False  # a chat session had taken it already
    take_id: str = ""  # `done` and `release` name it
    # the step's session in the state's earlier visit (a chat runs a new one)
    resumes: str | None = None

    def extra(self) -> dict[str, str]:
        out = {
            "mode": CHAT,
            "workflow": self.workflow,
            "kind": self.kind,
            "round": str(self.round),
            "attempt": str(self.attempt),
            "epoch": str(self.epoch),
            "worktree": str(self.worktree),
        }
        if self.fingerprint:
            out["fingerprint"] = self.fingerprint
        return out


class Take:
    """`work_run.Options.chat`: picks the paused interactive step and hands
    the claim over at the end of the run."""

    def __init__(self, extra: Mapping[str, str] | None = None) -> None:
        self.taken: Taken | None = None
        self.extra = dict(extra or {})  # more Claim.extra (a tab pane's marks)

    def busy(self, paths: list[str]) -> str:
        return f"{', '.join(paths)} run first: a take runs no step"

    def paused(self, env: Any, store: Any, runs: list, marks: Any) -> None:
        if not runs:
            return
        run = runs[0]
        # A chat is a new session: the prompt is not a resume's.
        env = replace(env, carried={})
        vars_ = work_steps.step_vars(env, run)
        ctx = work_steps.step_context(env, run, vars_)
        self.taken = Taken(
            ticket=env.ticket_ref,
            workflow=env.workflow,
            state=store.state,
            step=store.prefix + run.path,
            kind=run.kind,
            round=run.round,
            attempt=run.attempt,
            worktree=env.worktree,
            prompt=_inline_workflow_skill(
                env.workflow_folder,
                work_steps.build_prompt(env, run, CHAT_AGENT, ctx),
            ),
            epoch=marks.epoch,
            fingerprint=marks.prints.get(run.path),
            resumes=None if work_steps.resume_id(env, run) else _earlier(store, run),
        )

    def hand_over(self, claims: Any, claim: Claim) -> bool:
        if self.taken is None:
            return False
        t = self.taken = replace(self.taken, take_id=uuid.uuid4().hex[:12])
        extra = {**t.extra(), **self.extra}
        claims.hand_over(claim, chat_owner(t.take_id), t.step, CHAT_TTL, extra)
        return True


def _earlier(view: Any, run: Any) -> str | None:
    """The step's Claude session in the state's newest earlier visit (a
    chat's, whatever agent the workflow names for the step: a runner
    resumes only its own agent's sessions)."""
    if (run.round, run.attempt) != (1, 1):
        return None
    split = states.split_artifact_step(view.prefix + run.path)
    if split is None:
        return None
    state, visit, path = split
    agents = {path: CHAT_AGENT}
    return work_states_vars.carried(view.store, state, visit, agents).get(path)


def _inline_workflow_skill(folder: Path | None, prompt: str) -> str:
    """A prompt that starts with a skill of the workflow folder: the chat
    does not load the workflow's plugin, so send the skill's text instead."""
    name = skills.slash_name(prompt)
    skills_dir = folder / "skills" if folder else None
    if not name or ":" in name or skills_dir is None:
        return prompt
    body = skills.skill_body(name, [skills_dir])
    if body is None:
        return prompt
    args, _, tail = prompt.strip()[len(name) + 1 :].partition("\n")
    path = skills_dir / name / "SKILL.md"
    body = render_skill(body, args.strip(), path.parent)
    return (
        f"Follow the workflow skill `{name}` ({path}). This chat does not "
        f"load it, so its text follows.\n\n{body}\n\n"
        f"--- end of skill `{name}` ---\n"
        f"Skill arguments: {args.strip() or '(none)'}\n{tail}"
    )


# One pass, so a substituted value is never expanded again.
_PLACEHOLDER = re.compile(
    r"(\$\{CLAUDE_SKILL_DIR\})|\$ARGUMENTS\[(\d+)\]|(\$ARGUMENTS)(?!\w)|\$(\d+)(?!\w)"
)


def render_skill(body: str, args: str, skill_dir: Path) -> str:
    """Claude Code's skill substitutions, which the chat's own skill loader
    would make: `${CLAUDE_SKILL_DIR}`, `$ARGUMENTS`, `$ARGUMENTS[N]`, `$N`.
    `${CLAUDE_SESSION_ID}` stays: hive does not know the chat's session."""
    try:
        words = shlex.split(args)
    except ValueError:
        words = args.split()

    def value(match: re.Match[str]) -> str:
        if match[1]:
            return str(skill_dir)
        if match[3]:
            return args
        index = int(match[2] or match[4])
        return words[index] if index < len(words) else ""

    return _PLACEHOLDER.sub(value, body)


def _open(ref: str, main_repo: Path, take: bool = False) -> work_open.Opened:
    """A take provisions the forge store's worktree; done and release need
    the take's worktree. A local ref never checks it."""
    hint = f"take its interactive state first: `hive work take {ref}`"
    local = ref.startswith("local:")
    return work_open.open_run(
        ref, main_repo, provision=take, missing="" if take or local else hint
    )


def _bound(t: work_open.Opened, model: Any) -> Any:
    """The ticket read again with the workflow's states bound on its source
    (a GitHub ticket's state is the label of one of them)."""
    work_states_board.bind(t.tickets, model)
    return t.tickets.get(t.ticket.id)


def _check_takeable(ref: str, model: Any, view: Any, pipeline: Any) -> None:
    """Refuse, before any claim, a state the chat cannot take now."""
    state = view.state
    if state == DONE:
        raise HiveError(f"{ref} is done")
    metas = [a.meta for a in view.all()]
    asked = (
        engine.open_questions(pipeline, metas, answers=view.answers())
        if pipeline
        else []
    )
    if asked:
        q = asked[0]
        raise HiveError(
            f"{ref} waits for an answer: {q.step} asked: {q.question}",
            hint=f'answer it with `hive work answer {ref} "<answer>"`',
        )
    if states.is_human(model, state):
        moves = ", ".join(states.allowed_moves(model, state)) or "none"
        raise HiveError(
            f"{ref} is in {state}: {state} waits for a person (moves: {moves})",
            hint=f"see it with `hive work show {ref}`, then `hive work move` "
            "or `hive work comment`",
        )
    headless = f"run `hive work {ref} --headless`"
    if not states.is_interactive(model, state):
        raise HiveError(f"{ref} is in {state}, a headless state", hint=headless)
    if work_states.interactive_waits(model, view):
        return
    runs = engine.advance(pipeline, metas, answers=view.answers()).runs
    mode = pipeline.defaults.mode
    first = [
        r for r in runs if (getattr(r.step, "mode", None) or mode) != "interactive"
    ]
    if first:
        names = ", ".join(r.path for r in first)
        raise HiveError(f"{names} of {state} run first", hint=headless)
    raise HiveError(f"no interactive step of {state} waits now", hint=headless)


def take(
    ref: str,
    main_repo: Path,
    opts: work_run.Options,
    force: bool = False,
    extra: Mapping[str, str] | None = None,
) -> Taken:
    """Hand the current state's waiting interactive step to a chat session.
    A live take of another chat is taken over only with `force`; an expired
    one always. `extra`: more for the claim's extra (a tab pane's marks,
    `work_tab_panes.pane_marks`)."""
    t = _open(ref, main_repo, take=True)
    _, model = work_run.load_workflow(t.ticket, main_repo, opts, t.store.all())
    if model.states is None:
        raise HiveError(
            "a chat session takes interactive states: this workflow has no states",
            hint=f"continue it with `hive work {t.ticket.ref}`",
        )
    held = t.claims.read()
    again = held is not None and is_chat(held)
    if held is not None and again:
        if not (force or t.claims.stale(held)):
            raise HiveError(
                f"{t.ticket.ref} is taken by a chat session (step {held.step})",
                hint=f"take it over with `hive work take {t.ticket.ref} --force`: "
                "that chat's `hive work done` is then refused",
            )
        t.claims.release(held)
    view, pipeline = work_states.current_view(t.store, model, _bound(t, model))
    _check_takeable(t.ticket.ref, model, view, pipeline)
    chat = Take(extra)
    # Runners given: no startup checks. The chat runs the step, not its agent.
    runners = opts.runners or agent_runners.RUNNERS
    report = work_run.run(
        t.ticket.ref, main_repo, replace(opts, chat=chat, runners=runners)
    )
    if chat.taken is None:
        raise HiveError(f"nothing to take in {t.ticket.ref}: {report.reason}")
    t.tickets.set_state(t.ticket.id, chat.taken.state, marker="in-progress")
    return replace(chat.taken, again=again)


@dataclass(frozen=True)
class Finished:
    ticket: str
    step: str
    outcome: str
    state: str  # where the ticket is now


def _chat_claim(t: work_open.Opened, take_id: str) -> Claim:
    claim = work_sessions.last_claim(t.claims)  # an expired take is still ours
    ref = t.ticket.ref
    if claim is None:
        raise HiveError(
            f"no chat session took {ref}",
            hint=f"take its interactive state first: `hive work take {ref}`",
        )
    if not is_chat(claim):
        raise HiveError(
            f"{ref} is run by {claim.owner}, not by a chat session",
            hint=f"take its interactive state with `hive work take {ref}`",
        )
    if take_id_of(claim) != take_id:
        raise HiveError(
            f"take {take_id} of {ref} has ended: another chat took {claim.step} over",
            hint=f"see who works on it with `hive work status`; take it back "
            f"with `hive work take {ref} --force`",
        )
    return claim


def _artifact(ref: str, claim: Claim, outcome: str, body: str, **kw: Any) -> Artifact:
    x = claim.extra
    meta = ArtifactMeta(
        ticket=ref,
        workflow=x["workflow"],
        step=claim.step,
        kind=x["kind"],  # type: ignore[arg-type]
        round=int(x["round"]),
        attempt=int(x["attempt"]),
        outcome=outcome,  # type: ignore[arg-type]
        epoch=int(x.get("epoch", "1")),
        fingerprint=x.get("fingerprint"),
        **kw,
    )
    return Artifact(meta=meta, body=body)


def finish(
    ref: str,
    main_repo: Path,
    verdict: Literal["pass", "fail"],
    take_id: str,
    summary: str = "",
    findings: list[Finding] | None = None,
    move: str | None = None,
    session: str | None = None,
) -> Finished:
    """Record the chat's result of the step it took, then give the claim
    back. hive commits the worktree first, as after any agent step.
    `session`: the chat's Claude session id (see `_chat_session`)."""
    t = _open(ref, main_repo)
    claim = _chat_claim(t, take_id)
    # Ours, under this process, while we write: a runner cannot take it.
    owner = work_local.owner_id(f"done-{os.getpid()}")
    mine = t.claims.hand_over(claim, owner, claim.step, work_local.CLAIM_TTL, {})
    try:
        # A retry after the result was stored (settling failed) settles only.
        artifact = _recorded(t, claim) or _record(
            t, claim, verdict, summary, findings, move, session
        )
        state = _settle(t, claim, mine, main_repo)
    except BaseException:
        # Back to the same take: the chat fixes the cause and runs done again.
        t.claims.hand_over(mine, claim.owner, claim.step, CHAT_TTL, claim.extra)
        raise
    t.claims.release(mine)
    # After the release: a coordinator that reruns on this finds it free.
    work_events.after_chat(t.ticket.ref, artifact.meta, state, claim.step)
    return Finished(t.ticket.ref, claim.step, artifact.meta.outcome, state)


def _recorded(t: work_open.Opened, claim: Claim) -> Artifact | None:
    """The take's result, when an earlier `done` of it stored one."""
    x = claim.extra
    slot = (claim.step, int(x["round"]), int(x["attempt"]))
    for artifact in t.store.all():
        m = artifact.meta
        if (m.step, m.round, m.attempt) == slot:
            return artifact
    return None


def _record(
    t: work_open.Opened,
    claim: Claim,
    verdict: str,
    summary: str,
    findings: list[Finding] | None,
    move: str | None,
    session: str | None = None,
) -> Artifact:
    """Commit the worktree, then store the chat's result as the step's
    artifact. A failed commit or push stores nothing: the take stays for a
    retry."""
    body = f"## Summary\n\n{summary.strip()}\n" if summary.strip() else ""
    body += "\nRan in a chat session.\n"
    worktree = Path(claim.extra["worktree"])
    artifact = _artifact(
        t.ticket.ref, claim, verdict, body,
        findings=findings or [], move=(move or "").strip() or None,
        **_chat_session(session, worktree, t.push is not None),
    )  # fmt: skip
    failed = work_commits.commit_changes(
        worktree, work_commits.commit_message([artifact])
    )
    if failed:
        raise HiveError(
            f"hive could not commit the chat's work in {worktree}: {failed}",
            hint="fix the cause (for example unlock the signing agent), then "
            "run the same `hive work done` again",
        )
    if t.push:  # the next state may run on another host
        try:
            t.push(worktree)
        except HiveError as exc:
            raise HiveError(
                f"hive committed the chat's work in {worktree} but could not "
                f"push it: {exc}",
                hint="fix the cause (for example the remote's access), then run "
                "the same `hive work done` again",
            ) from exc
    artifact.meta.tree = work_restart.tree_stamp(worktree)
    try:
        t.store.put(artifact)
    except FileExistsError as exc:
        raise HiveError(f"{claim.step} was recorded already") from exc
    return artifact


def _chat_session(session: str | None, worktree: Path, shared: bool) -> dict[str, Any]:
    """ArtifactMeta fields for the chat's session: always agent=claude; the
    session id only when it is a UUID that `claude --resume` finds from the
    worktree (Claude scopes sessions to their project folder); its host on a
    shared store."""
    out: dict[str, Any] = {"agent": CHAT_AGENT}
    try:
        sid = str(uuid.UUID((session or "").strip()))
    except ValueError:
        return out
    if run_claude.has_session(worktree, sid, os.environ):
        out["session_id"] = sid
        if shared:
            out["host"] = hostid.this_host()
    return out


def _settle(t: work_open.Opened, claim: Claim, mine: Claim, main_repo: Path) -> str:
    """Apply the state's transition if the chat's step ended its visit;
    the ticket's state after it."""
    opts = work_run.Options(workflow=claim.extra["workflow"])
    found = t.store.all()
    source, model = work_run.load_workflow(t.ticket, main_repo, opts, found)
    ticket = _bound(t, model)
    beat = work_local.Heartbeat(t.claims, mine)
    moved = work_states.settle(t.store, model, ticket, t.tickets, source.name, beat)
    state = moved or ticket.state or ticket.status
    t.tickets.set_state(ticket.id, state)
    return state


def release(ref: str, main_repo: Path, take_id: str) -> str:
    """Give a chat session's claim back with nothing recorded; the step it
    took. The state waits for a chat or a pane again."""
    t = _open(ref, main_repo)
    claim = _chat_claim(t, take_id)
    # Ours while we clear the marker: a takeover meanwhile is refused here.
    owner = work_local.owner_id(f"release-{os.getpid()}")
    try:
        mine = t.claims.hand_over(claim, owner, claim.step, work_local.CLAIM_TTL, {})
    except ClaimTaken as exc:
        raise HiveError(
            f"take {take_id} of {t.ticket.ref} has ended: {exc}",
            hint="see who works on it with `hive work status`",
        ) from exc
    try:
        ticket = _released_ticket(t, claim, main_repo)
        took = states.split_artifact_step(claim.step)
        state = ticket.state or (took[0] if took else ticket.status)
        t.tickets.set_state(ticket.id, state)
    finally:
        t.claims.release(mine)
    return claim.step


def _released_ticket(t: work_open.Opened, claim: Claim, main_repo: Path) -> Any:
    """The ticket now; a platform ticket with its workflow's states bound."""
    if not hasattr(t.tickets, "bind_states"):
        return t.tickets.get(t.ticket.id)
    opts = work_run.Options(workflow=claim.extra["workflow"])
    _, model = work_run.load_workflow(t.ticket, main_repo, opts, t.store.all())
    return _bound(t, model)
