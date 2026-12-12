"""Typed signals of a human state (`on:`): which one fires now. Pure.

A source that reads signals (GitHub) gathers the facts once per check:
the issue's labels, its `labeled` events and the reviews of the ticket's
newest pull request, each with who did it. Only people with write access
count; hive's own account never does. A signal fires on an event at or
after the moment the ticket entered the state (`since`), so an approval
from an earlier round never moves it again.

Read now: `issue_label`, `pr_review`. Not yet: `pr_label`, `project_field`.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class LabelEvent:
    """Someone added a label to the issue; `created` is ISO 8601, UTC."""

    label: str
    login: str
    writer: bool
    hive: bool
    created: str


@dataclass(frozen=True)
class Review:
    """A review of the PR; `state` lowercased: approved, changes_requested,
    commented, dismissed."""

    state: str
    login: str
    writer: bool
    hive: bool
    submitted: str


@dataclass(frozen=True)
class Facts:
    """Events and reviews oldest first, in the order the platform lists them."""

    labels: tuple[str, ...] = ()
    events: tuple[LabelEvent, ...] = ()
    reviews: tuple[Review, ...] = ()


UNREAD = frozenset({"pr_label", "project_field"})


def _type(signal: Any) -> str:
    return str(signal["type"] if isinstance(signal, Mapping) else signal.type)


def _field(signal: Any, name: str) -> Any:
    return signal[name] if isinstance(signal, Mapping) else getattr(signal, name)


def unread(on: Mapping[str, Any]) -> list[str]:
    """The signal types in `on` that hive does not read yet."""
    return sorted({_type(s) for s in on.values()} & UNREAD)


def _counts(who: LabelEvent | Review, since: str | None, when: str) -> bool:
    return who.writer and not who.hive and (since is None or when >= since)


def _review_fires(want: str, facts: Facts, since: str | None) -> str | None:
    """The login whose latest review is `want`, made since `since`."""
    latest: dict[str, Review] = {}
    for review in facts.reviews:
        if review.writer and not review.hive and review.state != "commented":
            latest[review.login] = review  # a later review replaces theirs
    for login, review in latest.items():
        if review.state == want and _counts(review, since, review.submitted):
            return login
    return None


def _label_fires(label: str, facts: Facts, since: str | None) -> str | None:
    if label not in facts.labels:
        return None
    for event in reversed(facts.events):
        if event.label == label and _counts(event, since, event.created):
            return event.login
    return None


def fired(
    on: Mapping[str, Any], facts: Facts, since: str | None
) -> tuple[str, str] | None:
    """(target, reason) of the first signal in `on` that fires, else None.
    Raises ValueError for a signal type that is not read yet."""
    for target, signal in on.items():
        kind = _type(signal)
        if kind in UNREAD:
            raise ValueError(f"{kind} signals are not read yet")
        if kind == "pr_review":
            state = _field(signal, "state")
            login = _review_fires(state, facts, since)
            what = "approved" if state == "approved" else "got changes requested"
            if login:
                return target, f"PR {what} by @{login}"
        elif kind == "issue_label":
            label = _field(signal, "label")
            login = _label_fires(label, facts, since)
            if login:
                return target, f"label {label} added by @{login}"
    return None


def describe(target: str, signal: Any) -> str:
    """One signal in words, for the note on the issue."""
    kind = _type(signal)
    if kind == "pr_review":
        state = _field(signal, "state").replace("_", " ")
        return f"{target} when a writer's review of the PR is {state}"
    if kind == "issue_label":
        return f"{target} when a writer adds the label `{_field(signal, 'label')}`"
    return f"{target} on a {kind} signal"
