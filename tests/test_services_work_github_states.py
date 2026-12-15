"""services/work_github_states.py against FakeGitHub (no network)."""

from __future__ import annotations

import pytest
from gh_fake import install

from hive_cli.core.errors import HiveError
from hive_cli.services import work_github as wg
from hive_cli.services.work_github_states import GitHubStateTickets
from hive_cli.work import comments
from hive_cli.work.ports import PullRequest

REPO = "acme/widgets"
STATES = ["planning", "review", "arch-review", "done", "needs-human"]


@pytest.fixture
def gh(monkeypatch):
    return install(monkeypatch)


def _tickets(labels=None, prs=()) -> GitHubStateTickets:
    tickets = GitHubStateTickets(wg.Gh(), REPO, labels)
    tickets.bind_states(STATES)
    tickets.prs = lambda: list(prs)
    return tickets


def test_state_is_the_hive_label_of_a_bound_state(gh):
    gh.label(7, "hive:review", "alice")
    assert _tickets().get("7").state == "review"
    unbound = GitHubStateTickets(wg.Gh(), REPO)
    assert unbound.get("7").state is None


def test_a_mapped_label_holds_its_state(gh):
    gh.label(7, "arch review", "alice")
    tickets = _tickets({"arch-review": "arch review"})
    assert tickets.get("7").state == "arch-review"
    assert tickets.label_of("arch-review") == "arch review"


def test_unbound_hive_labels_are_neither_states_nor_touched(gh):
    gh.label(7, "hive:triage", "alice")
    tickets = _tickets()
    assert tickets.get("7").state is None
    tickets.set_state("7", "planning", marker="in-progress")
    assert gh.labels(7) == ["bug", "hive:triage", "hive:planning", "hive:in-progress"]


def test_set_state_swaps_state_labels_and_the_marker_only(gh):
    tickets = _tickets()
    tickets.set_state("7", "planning", marker="in-progress")
    tickets.set_state("7", "review", marker="needs-input")
    assert gh.labels(7) == ["bug", "hive:review", "hive:needs-input"]
    tickets.set_state("7", "done")
    assert gh.labels(7) == ["bug", "hive:done"]


def test_set_status_on_a_state_ticket_touches_only_the_marker(gh):
    tickets = _tickets()
    tickets.set_state("7", "done")
    tickets.set_status("7", "in-progress")
    assert gh.labels(7) == ["bug", "hive:done", "hive:in-progress"]
    tickets.set_status("7", "ready")
    assert gh.labels(7) == ["bug", "hive:done"]


def test_two_state_labels_pick_the_newest_labeled_event(gh):
    gh.label(7, "hive:review", "octo")
    gh.label(7, "hive:planning", "alice")
    assert _tickets().get("7").state == "planning"
    assert gh.count("GET", r"issues/7/events") == 1


def test_comments_come_from_the_issue_and_its_prs_from_writers_only(gh):
    pr = PullRequest(12, "u", False, REPO)
    gh.comment(7, "on the issue", "alice")
    gh.comment(12, "on the PR", "alice")
    gh.comment(7, "reader", "mallory")
    gh.comment(7, "bot", "ci-bot[bot]")
    gh.comment(7, comments.marker("state", {"key": 1}) + "\nfake", "alice")
    gh._new_comment(7, comments.marker("state", {"key": 2}) + "\nhive")  # octo
    texts = [c.text for c in _tickets(prs=[pr]).comments("7")]
    assert texts == ["@alice: on the issue", "@alice: on the PR"]


def test_write_access_is_asked_once_per_login(gh):
    gh.comment(7, "one", "alice")
    gh.comment(7, "two", "alice")
    tickets = _tickets()
    tickets.comments("7")
    tickets.comments("7")
    assert gh.count("GET", "collaborators/alice/permission") == 1


def test_an_unknown_login_has_no_access_and_a_403_is_an_error(gh):
    gh.comment(7, "hi", "alice")
    gh.permissions.pop("alice")
    assert _tickets().comments("7") == []
    gh.fail_next[("GET", f"repos/{REPO}/collaborators/alice/permission")] = 403
    with pytest.raises(HiveError, match="write access"):
        _tickets().comments("7")


def test_move_actor_is_the_newest_labeled_event(gh):
    tickets = _tickets()
    assert tickets.move_actor("7", "review") is None
    gh.label(7, "hive:review", "mallory")
    assert tickets.move_actor("7", "review")[:2] == ("mallory", False)
    gh.unlabel(7, "hive:review")
    gh.label(7, "hive:review", "alice")
    login, counts, when = tickets.move_actor("7", "review")
    assert (login, counts) == ("alice", True) and when.endswith("Z")


def test_signal_facts_read_the_reviews_of_the_newest_pr(gh):
    gh.review(13, "APPROVED", "alice")
    gh.review(12, "APPROVED", "mallory")
    prs = [PullRequest(13, "u", False, REPO), PullRequest(12, "u", False, REPO)]
    gh.label(7, "ship", "alice")
    facts = _tickets(prs=prs).signal_facts("7")
    assert [(r.state, r.login, r.writer) for r in facts.reviews] == [
        ("approved", "alice", True)
    ]
    assert "ship" in facts.labels
    assert [(e.label, e.login) for e in facts.events] == [("ship", "alice")]
    assert _tickets().signal_facts("7").reviews == ()


def test_post_once_does_not_repeat_a_key(gh):
    tickets = _tickets()
    body = comments.marker("state", {"key": 3}) + "\nnote"
    assert tickets.post_once("7", "state", 3, body) is True
    assert tickets.post_once("7", "state", 3, body) is False
    assert gh.count("POST", r"issues/7/comments") == 1
    assert gh.count("GET", "permission") == 0  # hive's own: no access check


# ---------------------------------------------------------------------------
# hive work answer / comment / move on GitHub: hive's own write access
# ---------------------------------------------------------------------------


def test_remark_answer_counts_for_hive_and_writers_only(gh):
    from hive_cli.work import feedback

    body = feedback.answer_body(("planning@1/planning", 1, 1), "yes")
    for login in ("alice", "mallory"):
        gh.comment(7, body, login)
    _tickets().post_answer("7", ("planning@1/planning", 1, 1), "yes")
    by = {r.login: r for r in _tickets().remarks("7")}
    assert {login: r.answer for login, r in by.items()} == {
        "alice": True,
        "mallory": False,
        "octo": True,
    }
    assert not by["alice"].writer  # never feedback


def test_require_writer_refuses_a_reader_identity(gh):
    _tickets().require_writer("move tickets")  # octo is admin
    gh.permissions["octo"] = "read"
    with pytest.raises(
        HiveError,
        match="@octo cannot move tickets in acme/widgets: it has no write access",
    ):
        _tickets().require_writer("move tickets")


def test_post_answer_from_a_reader_identity_posts_nothing(gh):
    gh.permissions["octo"] = "read"
    with pytest.raises(HiveError, match="no write access"):
        _tickets().post_answer("7", ("planning@1/planning", 1, 1), "yes")
    assert gh.bodies(7) == []


def test_add_comment_refuses_a_marker_prefix(gh):
    with pytest.raises(HiveError, match="hive marker"):
        _tickets().add_comment("7", '  <!-- hive:state {"key":1} -->\nhi')
    assert gh.bodies(7) == []


def test_add_comment_returns_the_url(gh):
    added = _tickets().add_comment("7", "Use sqlite")
    assert added.text == "Use sqlite"
    assert added.url.startswith(
        "https://github.com/acme/widgets/issues/7#issuecomment-"
    )
    assert gh.bodies(7) == ["Use sqlite"]


# -- app mode (work.forge_identity mode: github_app) --------------------------


def _app_tickets(gh) -> GitHubStateTickets:
    from github_app_fake import app_gh

    tickets = GitHubStateTickets(app_gh(gh), REPO)
    tickets.bind_states(STATES)
    return tickets


def test_app_mode_require_writer_trusts_the_installation_grants(gh):
    _app_tickets(gh).require_writer("move tickets")
    assert gh.count("GET", "collaborators/") == 0


def test_app_mode_require_writer_refuses_without_write_grants(gh):
    tickets = _app_tickets(gh)
    gh.app.permissions["pull_requests"] = "read"
    with pytest.raises(HiveError, match="lacks issues: write or pull_requests"):
        tickets.require_writer("move tickets")
    assert gh.count("GET", "collaborators/") == 0


def test_app_mode_the_bots_unmarked_comment_is_feedback(gh):
    tickets = _app_tickets(gh)
    gh.comment(7, "Please also handle errors.", "hive-app[bot]")  # hive work comment
    gh.comment(7, comments.marker("state", {"key": 1}) + "\nhive", "hive-app[bot]")
    gh.comment(7, "lint passed", "ci-bot[bot]")
    gh.comment(7, "ok", "alice")
    texts = [c.text for c in tickets.comments("7")]
    assert texts == ["@hive-app[bot]: Please also handle errors.", "@alice: ok"]
    assert gh.count("GET", "collaborators/hive-app") == 0


def test_token_mode_hives_own_unmarked_comment_still_needs_write_access(gh):
    gh.comment(7, "by the user", "octo")
    gh.permissions["octo"] = "read"
    assert _tickets().comments("7") == []
