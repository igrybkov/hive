"""The state history of a `states:` ticket. Pure.

Every state change is a record in the artifact store: an artifact of kind
`state` at step STATE_STEP, its attempt the record's sequence number, its
`state_move` the change. The ticket's platform state (a local ticket's
frontmatter `status:`) is the truth; the records say how it got there:

- `start`: the ticket entered the workflow.
- `agent`: a state's outcome moved it (`capped` when the visit cap did).
- `human`: a person moved it. The runner writes this record when the
  platform state differs from the last record's target.
- `check`: a startup check failed before the state ran, or hive could not
  commit a visit's work; it went to needs-human, and its visit is not over.
  It also leaves by `check` when its steps ran out of tries on usage or
  rate limits only. A rerun takes such a ticket (or one with held work) back
  to that visit by `check` too.

A visit is one run of a state's pipeline, keyed `<state>@<visit>/` in the
store. Entering a state opens a new visit when its last visit ended with an
outcome; a visit that a person (or a failed startup check) moved the ticket
out of halfway continues when the ticket comes back. The visit cap counts
entries since a person last moved the ticket, that move included.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable

from .artifacts import Artifact, ArtifactMeta, StateMove

STATE_STEP = "@state"  # not a valid step name, so it never collides


class Ledger:
    """The records of one ticket, oldest first."""

    def __init__(self, metas: Iterable[ArtifactMeta]):
        records = sorted(
            (m for m in metas if m.kind == "state" and m.state_move),
            key=lambda m: m.attempt,
        )
        self.seq = records[-1].attempt if records else 0
        self.moves: list[StateMove] = [m.state_move for m in records if m.state_move]
        # When the ticket entered its current state (ISO 8601, UTC): signals
        # count from then on.
        self.entered: str | None = records[-1].created if records else None

    @property
    def last(self) -> StateMove | None:
        return self.moves[-1] if self.moves else None

    def visits(self) -> dict[str, int]:
        """State -> entries since a person last moved the ticket (the input
        of `states.next_state`). A `check` move is a detour of one visit
        (to needs-human and back), not an entry."""
        start = 0
        for index, move in enumerate(self.moves):
            if move.by == "human":
                start = index
        out: dict[str, int] = {}
        for move in self.moves[start:]:
            if move.by != "check":
                out[move.to] = out.get(move.to, 0) + 1
        return out

    def visit_for(self, state: str, again: bool = False, human: bool = False) -> int:
        """The visit entering `state` now runs: the last one again when the
        ticket is still there, or when a person moved it out halfway; else
        the next one. `again`: the state's outcome sent it back to itself,
        so its visit ended: the next one. `human`: a human state, whose
        visit any move out ends."""
        last = self.last
        if again and last is not None and last.to == state:
            return last.visit + 1
        for index in range(len(self.moves) - 1, -1, -1):
            move = self.moves[index]
            if move.to != state:
                continue
            after = self.moves[index + 1] if index + 1 < len(self.moves) else None
            if after is None or (not human and after.by in ("human", "check")):
                return move.visit
            return move.visit + 1
        return 1

    def visit_of(self, state: str) -> int | None:
        """The visit of the newest move into `state`; None if it never entered."""
        for move in reversed(self.moves):
            if move.to == state:
                return move.visit
        return None

    def comments_floor(self, is_agent: Callable[[str], bool]) -> int:
        """Comments up to this number went to an earlier agent state: the
        count when the ticket last entered an agent state before now. An
        entry whose visit never ran (`--from` took the ticket back to an
        earlier visit of that state at once, by a person) does not count."""
        moves = self.moves
        for index in range(len(moves) - 2, -1, -1):
            move, after = moves[index], moves[index + 1]
            skipped = after.by == "human" and after.from_ == move.to == after.to
            if is_agent(move.to) and not skipped:
                return move.comments
        return 0

    def record(
        self,
        ticket: str,
        workflow: str,
        move: StateMove,
        why: str,
        created: str | None = None,
    ) -> Artifact:
        """The next record (store it; a FileExistsError means another runner
        wrote this sequence number first). `created`: when the move
        happened, if earlier than now (a person's label change)."""
        extra = {"created": created} if created else {}
        meta = ArtifactMeta(
            **extra,
            ticket=ticket,
            workflow=workflow,
            step=STATE_STEP,
            kind="state",
            round=1,
            attempt=self.seq + 1,
            outcome="pass",
            state_move=move,
        )
        frm = move.from_ or "(start)"
        return Artifact(meta=meta, body=f"## Summary\n\n{frm} -> {move.to}: {why}\n")
