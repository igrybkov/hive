"""services/work_runs.py: local runs in flight, as status board rows."""

from __future__ import annotations

import pytest

from hive_cli.services import work_local, work_runs
from hive_cli.work.artifacts import Artifact, ArtifactMeta


@pytest.fixture
def root(temp_git_repo):
    return work_local.work_root(temp_git_repo)


def _tickets(root):
    return work_local.LocalTickets(root / "tickets")


def _put(root, tid, step, outcome="pass", round_=1, attempt=1, **kw):
    meta = ArtifactMeta(
        ticket=f"local:{tid}",
        workflow="dev",
        step=step,
        kind="agent",
        round=round_,
        attempt=attempt,
        outcome=outcome,
        **kw,
    )
    work_local.LocalStore(root / "runs" / tid).put(Artifact(meta=meta, body=""))


def test_in_flight_lists_local_tickets_in_flight_with_step_round_cost_and_question(
    temp_git_repo, root
):
    tickets = _tickets(root)
    tickets.create("Idle", "x")
    tickets.create("Busy", "y")
    tickets.set_status("2", "needs-input", workflow="dev")
    _put(root, "2", "implement", cost_usd=0.5, created="2026-01-01T00:00:00Z")
    _put(
        root,
        "2",
        "review",
        "needs_input",
        round_=2,
        cost_usd=0.25,
        question="Which DB?",
        created="2026-01-01T00:01:00Z",
    )
    (row,) = work_runs.in_flight(temp_git_repo)
    assert (row.ticket, row.title, row.workflow) == ("local:2", "Busy", "dev")
    assert (row.step, row.round, row.outcome) == ("review", 2, "needs_input")
    assert row.cost_usd == 0.75
    assert row.question == "Which DB?"
    assert row.running is False


def test_a_live_claim_puts_a_ready_ticket_in_flight(temp_git_repo, root):
    _tickets(root).create("Run", "x")
    claims = _tickets(root).claims("1")
    claims.acquire(work_local.owner_id("r1"), "implement", 60)
    (row,) = work_runs.in_flight(temp_git_repo)
    assert row.running is True


def test_a_states_artifact_shows_state_and_step(temp_git_repo, root):
    _tickets(root).create("S", "x")
    _tickets(root).set_status("1", "in-progress")
    _put(root, "1", "development@1/implement")
    (row,) = work_runs.in_flight(temp_git_repo)
    assert (row.state, row.step) == ("development", "implement")


def test_done_ticket_is_not_in_flight(temp_git_repo, root):
    _tickets(root).create("Done", "x")
    _tickets(root).set_status("1", "done")
    assert work_runs.in_flight(temp_git_repo) == []


def test_answered_question_is_not_pending(temp_git_repo, root):
    _tickets(root).create("Q", "x")
    _tickets(root).set_status("1", "needs-input")
    _put(root, "1", "review", "needs_input", question="Which?")
    work_local.LocalStore(root / "runs" / "1").put_answer("review", 1, 1, "pg")
    (row,) = work_runs.in_flight(temp_git_repo)
    assert row.question == ""


def test_no_work_folder_is_no_rows(temp_git_repo):
    assert work_runs.in_flight(temp_git_repo) == []
