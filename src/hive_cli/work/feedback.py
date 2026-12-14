"""What hive reads from and writes to a ticket's conversation, for a
`states:` workflow on a platform (GitHub). Pure.

A `Remark` is one platform comment. `writer`: its author has write access
(and the comment is not a bot's or a stray marked one); `hive`: hive's own
marked comment; `answer`: a `hive:answer` comment by hive's account or a
writer. Only writers count:

- feedback: writers' comments, minus the replies used as an answer, go to
  the next agent state like local comments (`state.comments`);
- answers: the writers' replies after a question comment answer it. They
  count once the newest is `quiet` seconds old, or once a later hive
  question or state comment closes the window. An `answer` comment joins
  the replies and closes the window at once. Claim, status and artifact
  comments never close it: each run posts a new claim comment.

hive posts three kinds of comment here: `question`, marker data `{"keys":
[...]}` (the artifact keys of every question a run paused on, in one
comment, so parallel steps share one answer window and one reply answers
them all); `state`, data `{"key": seq}` (the record's sequence number);
and `answer`, data `{"key": [step, round, attempt]}` (`hive work answer`:
its text and the replies before it answer every key of the question
comment that asked that key, even after a state comment closed its
window, and admission (`settled`) counts every key it answers this way;
an answer never answers another question comment).
`posted` finds the first two, so neither is posted twice.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from . import comments as codec
from . import states
from .ports import Comment

SUMMARY_LIMIT = 4000
_CLOSERS = frozenset({"question", "state"})
Key = tuple[str, int, int]


@dataclass(frozen=True)
class Remark:
    id: int
    login: str
    writer: bool
    hive: bool
    body: str
    created: str  # ISO 8601, UTC
    answer: bool = False  # a `hive:answer` comment by hive's account or a writer


def _marker(remark: Remark) -> tuple[str, Any] | None:
    return codec.read_marker(remark.body) if remark.hive or remark.answer else None


def _said(remark: Remark) -> str:
    return f"@{remark.login}: {codec.without_marker(remark.body).strip()}"


def feedback(
    remarks: Iterable[Remark], skip: frozenset[int] = frozenset()
) -> list[Comment]:
    """Writers' comments as ticket comments, oldest first; `skip`: ids used
    as answers."""
    out = [
        Comment(r.id, f"@{r.login}: {r.body.strip()}", r.created)
        for r in remarks
        if r.writer and not r.hive and r.id not in skip
    ]
    return sorted(out, key=lambda c: c.number)


def _seconds(created: str) -> float:
    return datetime.fromisoformat(created).timestamp()


def _keys(data: Any) -> list[tuple[str, int, int]]:
    """The question keys in a question comment's marker data."""
    out = []
    for item in data.get("keys") or () if isinstance(data, dict) else ():
        try:
            step, round_, attempt = item
            out.append((str(step), int(round_), int(attempt)))
        except TypeError, ValueError:
            continue
    return out


def answers(
    remarks: Iterable[Remark], *, quiet: float, now: float
) -> tuple[dict[Key, str], frozenset[int]]:
    """(answer by question key, the ids of the replies used)."""
    ordered = sorted(remarks, key=lambda r: r.id)
    out, used = _in_windows(ordered, quiet=quiet, now=now)
    _late_answers(ordered, out, used)
    return out, frozenset(used)


def _in_windows(
    ordered: list[Remark], *, quiet: float, now: float
) -> tuple[dict[Key, str], set[int]]:
    """Answers inside question windows: (answer by key, reply ids used)."""
    out: dict[Key, str] = {}
    used: set[int] = set()
    for index, remark in enumerate(ordered):
        keys = _question_keys(remark)
        if not keys:
            continue
        replies, closed = _window(ordered[index + 1 :], keys)
        if not replies:
            continue
        if closed or now - _seconds(replies[-1].created) >= quiet:
            text = "\n\n".join(_said(r) for r in replies)
            out.update(dict.fromkeys(keys, text))
            used |= {r.id for r in replies}
    return out, used


def _question_keys(remark: Remark) -> list[tuple[str, int, int]]:
    found = _marker(remark)
    return _keys(found[1]) if found and found[0] == "question" else []


def _answer_key(remark: Remark) -> tuple[str, int, int] | None:
    found = _marker(remark)
    if not (found and found[0] == "answer" and isinstance(found[1], dict)):
        return None
    keys = _keys({"keys": [found[1].get("key")]})
    return keys[0] if keys else None


def _late_answers(
    ordered: list[Remark], out: dict[Key, str], used: set[int]
) -> dict[int, frozenset[Key]]:
    """Answer comments outside their question's window (a state comment
    closed it: the ticket moved away and back, and the same question is
    open again, not posted twice). The key names the question comment;
    the answer answers its keys that have none yet. Returns, by answer
    comment id, the keys it answered."""
    asked: list[list[Key]] = []
    resolved: dict[int, frozenset[Key]] = {}
    for remark in ordered:
        if keys := _question_keys(remark):
            asked.append(keys)
            continue
        key = _answer_key(remark)
        if key is None or key in out or remark.id in used:
            continue
        group = next((g for g in reversed(asked) if key in g), None)
        if group is not None:
            fresh = frozenset(k for k in group if k not in out)
            out.update(dict.fromkeys(fresh, _said(remark)))
            used.add(remark.id)
            resolved[remark.id] = fresh
    return resolved


def _window(
    after: list[Remark], keys: list[tuple[str, int, int]]
) -> tuple[list[Remark], bool]:
    """The writers' replies up to the next hive question or state comment,
    or up to and with an answer comment for one of `keys`; and whether one
    closed the window. An answer for another question is skipped."""
    replies = []
    for remark in after:
        found = _marker(remark)
        if found and found[0] == "answer":
            if _answer_key(remark) in keys:
                return [*replies, remark], True
            continue
        if found and found[0] in _CLOSERS:
            return replies, True
        if remark.writer and not remark.hive:
            replies.append(remark)
    return replies, False


@dataclass(frozen=True)
class Waits:
    """What the ticket waits on, as far as admission knows: its state now,
    that state's current visit, and the exact question keys open in it
    (`open_keys`). None: not known; a plain workflow gives none."""

    state: str | None = None
    visit: int | None = None
    keys: frozenset[Key] | None = None

    def wants(self, key: Key) -> bool:
        """Would a run take an answer to this question key now?"""
        if self.keys is not None:
            return key in self.keys
        if self.state is None:
            return True
        split = states.split_artifact_step(key[0])
        if split is None:
            return True
        return split[0] == self.state and self.visit in (None, split[1])


def open_keys(metas: Iterable[Any], state: str, visit: int) -> frozenset[Key] | None:
    """The questions the visit waits on, from its artifacts: the newest
    attempt of each (step, round) of the newest epoch, when it asked. None
    when none is on record."""
    prefix = f"{state}@{visit}/"
    mine = [m for m in metas if m.step.startswith(prefix)]
    epoch = max((m.epoch for m in mine), default=1)
    newest: dict[tuple[str, int], Any] = {}
    for m in mine:
        slot = (m.step, m.round)
        if m.epoch == epoch and (
            slot not in newest or m.attempt > newest[slot].attempt
        ):
            newest[slot] = m
    keys = frozenset(
        (m.step, m.round, m.attempt)
        for m in newest.values()
        if m.outcome == "needs_input"
    )
    return keys or None


def settled(
    remarks: Iterable[Remark],
    *,
    quiet: float,
    now: float,
    state: str | None = None,
    visit: int | None = None,
    keys: frozenset[Key] | None = None,
) -> bool:
    """Did writers reply to hive's newest question, the newest reply at
    least `quiet` seconds ago, or did an answer comment close it? (A later
    state comment: nothing is asked, unless an answer after it answers a
    question late; every key of its group it answers counts.)

    `state`: the ticket's state now, `visit` its current visit, `keys` the
    questions open in it, each when known (`Waits`). Only a question the
    ticket waits on counts: an answer to another one (another visit, or an
    earlier question of this one) would not start it. A newest question
    the ticket does not wait on means the list lags behind the newest
    state note or question: not yet."""
    waits = Waits(state, visit, keys)
    ordered = sorted(remarks, key=lambda r: r.id)
    for index in range(len(ordered) - 1, -1, -1):
        found = _marker(ordered[index])
        if not (found and found[0] in _CLOSERS):
            continue
        if found[0] != "question":
            return _late_after(ordered, index, quiet=quiet, now=now, waits=waits)
        asked = _keys(found[1])
        if asked and not any(waits.wants(k) for k in asked):
            return False
        # Only an answer closes it here.
        replies, closed = _window(ordered[index + 1 :], asked)
        return bool(replies) and (
            closed or now - _seconds(replies[-1].created) >= quiet
        )
    return False


def _late_after(
    ordered: list[Remark],
    index: int,
    *,
    quiet: float,
    now: float,
    waits: Waits,
) -> bool:
    """An answer after the newest state comment that answers, late, a
    question the ticket waits on (it moved away and back): a run would take
    it. Every key the answer resolved counts, not only the one its marker
    names: a late answer fills the rest of its question group."""
    out, used = _in_windows(ordered, quiet=quiet, now=now)
    late = _late_answers(ordered, out, used)
    # No window reaches past a state comment: every answer after it is late.
    return any(waits.wants(k) for r in ordered[index + 1 :] for k in late.get(r.id, ()))


def replies(remarks: Iterable[Remark]) -> frozenset[int]:
    """The ids of every writer's reply in a question's window, answered or
    not yet: an answer, never feedback as well."""
    ordered = sorted(remarks, key=lambda r: r.id)
    out: set[int] = set()
    for index, remark in enumerate(ordered):
        if keys := _question_keys(remark):
            out |= {r.id for r in _window(ordered[index + 1 :], keys)[0]}
    return frozenset(out)


def posted(remarks: Iterable[Remark], kind: str, key: Any) -> bool:
    """Did hive post a comment of this kind and key? For `question`, `key`
    is a list of question keys: posted when every one is in some question
    comment."""
    asked: set[tuple[str, int, int]] = set()
    for remark in remarks:
        found = _marker(remark)
        if found and found[0] == kind and isinstance(found[1], dict):
            if kind != "question" and found[1].get("key") == key:
                return True
            asked |= set(_keys(found[1]))
    wanted = _keys({"keys": key}) if kind == "question" else []
    return bool(wanted) and set(wanted) <= asked


Question = tuple[tuple[str, int, int] | list, str, list[str]]  # key, text, options


def question_body(questions: list[Question]) -> str:
    """One comment for every question a run paused on."""
    keys = [list(key) for key, _, _ in questions]
    lines = [codec.marker("question", {"keys": keys})]
    for key, question, options in questions:
        lines += [f"**hive work asks** (step `{key[0]}`):", "", question.strip(), ""]
        if options:
            lines += ["Options: " + ", ".join(f"`{o}`" for o in options), ""]
    lines.append("Reply in a comment; the run goes on once the replies are quiet.")
    return "\n".join(lines) + "\n"


def answer_body(key: tuple[str, int, int], text: str) -> str:
    """`hive work answer`'s comment: it answers the question at once."""
    return f"{codec.marker('answer', {'key': list(key)})}\n{text.strip()}\n"


def summary_of(body: str) -> str | None:
    """The text after an artifact's `## Summary` heading, cut to fit."""
    _, found, rest = body.partition("## Summary")
    if not found:
        return None
    text = rest.strip()
    if len(text) > SUMMARY_LIMIT:
        text = text[:SUMMARY_LIMIT].rstrip() + "\n\n…(cut)"
    return text or None


def state_note(
    seq: int, frm: str, to: str, why: str, summary: str | None, needs: str
) -> str:
    """The one comment per state change: the decision and what comes next."""
    parts = [f"{codec.marker('state', {'key': seq})}\n**{frm} → {to}**: {why}"]
    if summary:
        parts.append(summary)
    parts.append(f"Next: {needs}")
    return "\n\n".join(parts) + "\n"


def needs(
    to: str,
    *,
    human: bool,
    done: bool,
    moves: list[str],
    signals: list[str],
    label_of: Callable[[str], str],
) -> str:
    """What the state `to` needs, in words."""
    if done:
        return "nothing; the ticket is done."
    if not human:
        return f"hive runs {to}."
    ways = []
    if moves:
        labels = ", ".join(f"`{label_of(m)}` ({m})" for m in moves)
        ways.append(f"a person with write access sets the label {labels}")
    ways += signals
    return f"{to} waits: " + "; or ".join(ways) + "." if ways else f"{to} waits."
