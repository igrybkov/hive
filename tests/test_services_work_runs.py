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


# ---------------------------------------------------------------------------
# picker_view: badges and local tickets for the worktree picker
# ---------------------------------------------------------------------------


def _view(repo, worktrees=()):
    import threading

    return work_runs.picker_view(repo, list(worktrees), threading.Event())


def test_picker_view_badges_a_local_ticket_with_workflow_state_and_step(
    temp_git_repo, root
):
    _tickets(root).create("S", "x")
    _tickets(root).set_status("1", "in-progress")
    _put(root, "1", "development@1/implement", created="2026-01-01T00:00:00Z")
    view = _view(temp_git_repo)
    badge = view.badge("local:1")
    assert (badge.workflow, badge.state, badge.step) == (
        "dev",
        "development",
        "implement",
    )
    assert badge.marker == "" and badge.runner is False
    assert view.badge("LOCAL:1") == badge  # refs compare casefolded


def test_picker_view_live_runner_claim_is_running_and_stoppable(temp_git_repo, root):
    _tickets(root).create("Run", "x")
    _tickets(root).claims("1").acquire(work_local.owner_id("r1"), "implement", 60)
    badge = _view(temp_git_repo).badge("local:1")
    assert (badge.marker, badge.runner) == ("running", True)


def test_picker_view_live_run_shows_the_claims_steps_not_the_last_artifact(
    temp_git_repo, root
):
    _tickets(root).create("Run", "x")
    _tickets(root).set_status("1", "in-progress")
    _put(root, "1", "development@1/implement")
    claims = _tickets(root).claims("1")
    claim = claims.acquire(work_local.owner_id("r1"), "start", 60)
    assert _view(temp_git_repo).badge("local:1").step == ""  # starting: no step yet
    claims.renew(claim, 60, step="verify/checks/test, verify/checks/review")
    badge = _view(temp_git_repo).badge("local:1")
    assert badge.step == "verify/checks/test, verify/checks/review"
    assert badge.state == "development"


def test_picker_view_chat_take_shows_its_state_and_step(temp_git_repo, root):
    import dataclasses
    import socket

    _tickets(root).create("Chat", "x")
    _put(root, "1", "plan")
    claims = _tickets(root).claims("1")
    claim = claims.acquire(f"{socket.gethostname()}:chat:t1", "design@2/write", 60)
    claims._write(dataclasses.replace(claim, extra={"mode": "chat"}))
    badge = _view(temp_git_repo).badge("local:1")
    assert (badge.state, badge.step) == ("design", "write")


def test_picker_view_chat_take_is_in_chat_and_not_stoppable(temp_git_repo, root):
    import dataclasses
    import socket

    _tickets(root).create("Chat", "x")
    claims = _tickets(root).claims("1")
    claim = claims.acquire(f"{socket.gethostname()}:chat:t1", "plan", 60)
    claims._write(dataclasses.replace(claim, extra={"mode": "chat"}))
    badge = _view(temp_git_repo).badge("local:1")
    assert (badge.marker, badge.runner) == ("in-chat", False)


def test_picker_view_needs_input_carries_question_and_options(temp_git_repo, root):
    _tickets(root).create("Q", "x")
    _tickets(root).set_status("1", "needs-input", workflow="dev")
    _put(
        root,
        "1",
        "review",
        "needs_input",
        question="Which DB?",
        options=["pg", "sqlite"],
    )
    badge = _view(temp_git_repo).badge("local:1")
    assert badge.marker == "needs-input"
    assert (badge.question, badge.options) == ("Which DB?", ("pg", "sqlite"))
    assert badge.question_step == "review"


@pytest.mark.parametrize("status", ["needs-human", "failed"])
def test_picker_view_needs_human_and_failed_markers(temp_git_repo, root, status):
    _tickets(root).create("H", "x")
    _tickets(root).set_status("1", status)
    _put(root, "1", "implement", "fail")
    assert _view(temp_git_repo).badge("local:1").marker == status


def test_picker_view_has_session_when_an_artifact_names_one(temp_git_repo, root):
    _tickets(root).create("S", "x")
    _put(root, "1", "implement")
    assert _view(temp_git_repo).badge("local:1").has_session is False
    _put(root, "1", "review", agent="claude", session_id="abc")
    assert _view(temp_git_repo).badge("local:1").has_session is True


def test_picker_view_lists_not_done_local_tickets_with_their_prefix(
    temp_git_repo, root
):
    _tickets(root).create("One", "x")
    _tickets(root).create("Two", "x")
    _tickets(root).set_status("2", "done")
    view = _view(temp_git_repo)
    assert [(t.ref, t.title, t.prefix) for t in view.tickets] == [
        ("local:1", "One", "local-1-")
    ]
    assert view.ref_of("local-2-two") == "local:2"  # done still maps its branch
    assert view.badge("local:1") is None  # no run folder: no badge


def test_picker_view_is_none_without_tickets_or_runs(temp_git_repo):
    assert _view(temp_git_repo) is None


def test_picker_view_is_none_on_a_broken_work_config(temp_git_repo, root, monkeypatch):
    from hive_cli.core.errors import HiveError
    from hive_cli.services import work_local as wl

    _tickets(root).create("One", "x")

    def broken(*a, **k):
        raise HiveError("bad work config")

    monkeypatch.setattr(wl.LocalTickets, "list", broken)
    assert _view(temp_git_repo) is None


def test_picker_view_spawns_nothing_for_a_local_only_repo(
    temp_git_repo, root, fake_proc
):
    _tickets(root).create("One", "x")
    _put(root, "1", "implement")
    assert _view(temp_git_repo).badge("local:1") is not None
    assert fake_proc.calls == []


def _gh_put(root, name, step, outcome="pass", **kw):
    meta = ArtifactMeta(
        ticket="gh:acme/widgets#12",
        workflow=kw.pop("workflow", "dev"),
        step=step,
        kind=kw.pop("kind", "agent"),
        round=1,
        attempt=1,
        outcome=outcome,
        **kw,
    )
    work_local.LocalStore(root / "runs" / name).put(Artifact(meta=meta, body=""))


@pytest.fixture
def origin(monkeypatch):
    from hive_cli.services import work_sources, work_stops

    calls = []

    def origin_repo(repo):
        calls.append(repo)
        return "acme/widgets"

    monkeypatch.setattr(work_sources, "origin_repo", origin_repo)
    monkeypatch.setattr(work_stops, "local_runners", lambda cancel=None: {})
    return calls


def test_picker_view_github_run_folder_badge(temp_git_repo, root, origin):
    _gh_put(root, "gh-acme--widgets-12", "implement", "fail")
    _gh_put(root, "gh-other--repo-3", "implement")  # another repo's run
    view = _view(temp_git_repo)
    assert view.origin == "acme/widgets"
    badge = view.badge("gh:acme/widgets#12")
    assert (badge.workflow, badge.step, badge.marker) == ("dev", "implement", "failed")
    assert view.ref_of("gh-12-fix") == "gh:acme/widgets#12"
    assert len(view.badges) == 1
    assert len(origin) == 1


def test_picker_view_github_needs_input(temp_git_repo, root, origin):
    _gh_put(root, "gh-acme--widgets-12", "review", "needs_input", question="Why?")
    badge = _view(temp_git_repo).badge("gh:acme/widgets#12")
    assert (badge.marker, badge.question) == ("needs-input", "Why?")


def test_picker_view_github_question_clears_once_its_step_resumes(
    temp_git_repo, root, origin
):
    """A GitHub answer is an issue comment: no answer file here."""
    name = "gh-acme--widgets-12"
    _gh_put(root, name, "review", "needs_input", question="Why?",
            created="2026-01-01T00:00:00Z")  # fmt: skip
    meta = ArtifactMeta(
        ticket="gh:acme/widgets#12", workflow="dev", step="review", kind="agent",
        round=1, attempt=2, outcome="pass", created="2026-01-01T00:05:00Z",
    )  # fmt: skip
    work_local.LocalStore(root / "runs" / name).put(Artifact(meta=meta, body=""))
    badge = _view(temp_git_repo).badge("gh:acme/widgets#12")
    assert (badge.marker, badge.question) == ("", "")


def test_picker_view_github_pr_ready_marker(temp_git_repo, root, origin, monkeypatch):
    monkeypatch.setattr(
        work_runs, "_ready_steps", lambda name, repo, cache: {("", "publish")}
    )
    _gh_put(root, "gh-acme--widgets-12", "publish", kind="action")
    assert _view(temp_git_repo).badge("gh:acme/widgets#12").marker == "pr-ready"


def test_picker_view_unloadable_workflow_gives_no_pr_marker(
    temp_git_repo, root, origin
):
    _gh_put(root, "gh-acme--widgets-12", "publish", kind="action", workflow="nope")
    assert _view(temp_git_repo).badge("gh:acme/widgets#12").marker == ""


def test_picker_view_github_running_from_a_runner_socket(
    temp_git_repo, root, origin, monkeypatch
):
    from hive_cli.services import work_stops

    monkeypatch.setattr(
        work_stops, "local_runners", lambda cancel=None: {"gh:acme/widgets#12": 42}
    )
    _gh_put(root, "gh-acme--widgets-12", "implement")
    badge = _view(temp_git_repo).badge("gh:acme/widgets#12")
    assert (badge.marker, badge.runner) == ("running", True)


def test_picker_view_forge_mirror_in_the_worktree(
    temp_git_repo, root, origin, tmp_path, monkeypatch
):
    from hive_cli.config import reset_settings

    (temp_git_repo / ".hive.yml").write_text(
        "work:\n  artifacts:\n    backend: forge\n"
    )
    monkeypatch.chdir(temp_git_repo)
    reset_settings()
    wt = tmp_path / "wt"
    meta = ArtifactMeta(
        ticket="gh:acme/widgets#12", workflow="dev", step="plan", kind="agent",
        round=1, attempt=1, outcome="pass",
    )  # fmt: skip
    work_local.LocalStore(wt / ".work" / "artifacts").put(Artifact(meta=meta, body=""))
    try:
        view = _view(temp_git_repo, [("gh-12-fix", wt), ("feature", tmp_path)])
    finally:
        reset_settings()
    assert view.badge("gh:acme/widgets#12").step == "plan"


def test_picker_view_never_touches_the_network(
    temp_git_repo, root, origin, monkeypatch
):
    from hive_cli.services import work_github, work_sources

    def boom(*a, **k):
        raise AssertionError("network")

    monkeypatch.setattr(work_sources, "_forge_copy", boom)
    monkeypatch.setattr(work_sources, "run_dir_of", boom)
    monkeypatch.setattr(work_github, "Gh", boom)
    _tickets(root).create("One", "x")
    _gh_put(root, "gh-acme--widgets-12", "implement")
    assert _view(temp_git_repo).badge("gh:acme/widgets#12") is not None


def test_picker_view_stops_when_cancelled(temp_git_repo, root):
    import threading

    _tickets(root).create("One", "x")
    cancel = threading.Event()
    cancel.set()
    assert work_runs.picker_view(temp_git_repo, [], cancel) is None


def test_ref_of_branch_local_gh_and_local_1_vs_12():
    prefixes = (("local-1-", "local:1"), ("local-12-", "local:12"))
    of = work_runs.ref_of_branch
    assert of("local-1-x", None, prefixes) == "local:1"
    assert of("local-12-y", None, prefixes) == "local:12"
    assert of("feature", "o/r", prefixes) is None
    assert of("gh-10-fix", "o/r", prefixes) == "gh:o/r#10"
    assert of("gh-10-fix", None, prefixes) is None


# ---------------------------------------------------------------------------
# workflow_choice
# ---------------------------------------------------------------------------


@pytest.fixture
def workflows(temp_git_repo, monkeypatch):
    from hive_cli.work import lookup

    monkeypatch.setattr(lookup, "list_all", lambda repo: {"default": [], "bugfix": []})
    return temp_git_repo


def test_workflow_choice_local_label_mapping(workflows, root):
    from hive_cli.config import reset_settings

    _tickets(root).create("Bug", "x", labels=("bug",))
    (workflows / ".hive.yml").write_text("work:\n  workflow_by_label: {bug: bugfix}\n")
    reset_settings()
    try:
        choice = work_runs.workflow_choice("local:1", workflows)
    finally:
        reset_settings()
    assert choice.default == "bugfix" and "bug" in choice.reason
    assert choice.names == ("default", "bugfix") and choice.fixed is False


def test_workflow_choice_fixed_when_the_ticket_has_a_workflow(workflows, root):
    _tickets(root).create("One", "x")
    _tickets(root).set_status("1", "in-progress", workflow="bugfix")
    choice = work_runs.workflow_choice("local:1", workflows)
    assert (choice.default, choice.fixed) == ("bugfix", True)


def test_workflow_choice_github_is_decided_at_start(workflows):
    choice = work_runs.workflow_choice("gh:o/r#3", workflows)
    assert (choice.default, choice.fixed) == ("", False)
    assert work_runs.workflow_choice("gh:o/r#3", workflows, ran="dev").fixed is True


def test_workflow_choice_one_workflow_is_fixed(temp_git_repo, monkeypatch):
    from hive_cli.work import lookup

    monkeypatch.setattr(lookup, "list_all", lambda repo: {"default": []})
    assert work_runs.workflow_choice("gh:o/r#3", temp_git_repo).fixed is True
