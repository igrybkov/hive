"""work/signals.py: which `on:` signal of a human state fires. Pure."""

from __future__ import annotations

import pytest

from hive_cli.work.models import IssueLabel, PrReview
from hive_cli.work.signals import Facts, LabelEvent, Review, fired, unread

APPROVED = {"done": PrReview(type="pr_review", state="approved")}
SINCE = "2026-12-10T09:00:00Z"


def _review(state="approved", login="alice", writer=True, hive=False, at="09:30"):
    return Review(state, login, writer, hive, f"2026-12-10T{at}:00Z")


def test_a_pr_approval_by_a_writer_fires():
    facts = Facts(reviews=(_review(),))
    assert fired(APPROVED, facts, SINCE) == ("done", "PR approved by @alice")


def test_a_pr_approval_by_a_reader_or_by_hive_does_not_fire():
    reader = _review(login="mallory", writer=False)
    hive = _review(login="octo", hive=True)
    assert fired(APPROVED, Facts(reviews=(reader, hive)), SINCE) is None


def test_an_approval_before_the_ticket_entered_the_state_does_not_fire():
    facts = Facts(reviews=(_review(at="08:00"),))
    assert fired(APPROVED, facts, SINCE) is None
    assert fired(APPROVED, facts, None) is not None


def test_a_writers_later_changes_requested_cancels_their_approval():
    facts = Facts(reviews=(_review(), _review("changes_requested", at="09:40")))
    assert fired(APPROVED, facts, SINCE) is None
    commented = Facts(reviews=(_review(), _review("commented", at="09:40")))
    assert fired(APPROVED, commented, SINCE) is not None


def test_issue_label_needs_a_writer_a_fresh_event_and_the_label_still_on():
    on = {"done": IssueLabel(type="issue_label", label="ship")}
    fresh = LabelEvent("ship", "alice", True, False, "2026-12-10T09:30:00Z")
    old = LabelEvent("ship", "alice", True, False, "2026-12-10T08:00:00Z")
    reader = LabelEvent("ship", "mallory", False, False, "2026-12-10T09:30:00Z")
    hit = fired(on, Facts(("ship",), (fresh,)), SINCE)
    assert hit == ("done", "label ship added by @alice")
    assert fired(on, Facts((), (fresh,)), SINCE) is None  # removed again
    assert fired(on, Facts(("ship",), (old,)), SINCE) is None
    assert fired(on, Facts(("ship",), (reader,)), SINCE) is None


def test_pr_label_and_project_field_are_not_read_yet():
    on = {
        "done": {"type": "pr_label", "label": "ship"},
        "x": {"type": "project_field", "field": "Status", "value": "Done"},
        "y": {"type": "pr_review", "state": "approved"},
    }
    assert unread(on) == ["pr_label", "project_field"]
    with pytest.raises(ValueError, match="not read yet"):
        fired(on, Facts(), SINCE)
