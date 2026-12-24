"""Dismissals on the forge store: a hive finding thread a person resolves
on GitHub, `hive work dismiss` and `undismiss`. FakeGitHub with recorded
response shapes, real git, FakeAgent; no network."""

# ruff: noqa: F811 (pytest fixtures imported from another test module)
from __future__ import annotations

import shutil

import pytest
from conftest import CycloptsTestRunner
from gh_fake import USERS
from test_work_github_reviews_run import (
    REF,
    ROUND_1,
    ReviewingAgent,
    gh,  # noqa: F401  (fixtures)
    repo,  # noqa: F401
    run,
    setup,
    thread_of,
)

from hive_cli.app import app
from hive_cli.config import reset_settings
from hive_cli.core.errors import HiveError
from hive_cli.services import work_github_app, work_local, work_ops, work_sources

LOOP = """
description: dismiss flow
steps:
  - {name: implement, agent: claude, prompt: "Do {{ ticket.title }}"}
  - {name: open, action: open_pr, title: "feat: {{ ticket.title }}"}
  - name: verify
    loop:
      max: 5
      stop_if_no_progress: true
      fix:
        resume: implement
        prompt: "Fix {% for f in findings %}{{ f.id }} {% endfor %}"
    steps:
      - {name: review, agent: codex, prompt: review it}
"""


def _cli(*args):
    return CycloptsTestRunner().invoke(app, ["work", *args])


def _status(report_or_dir) -> dict[str, str]:
    """Finding id -> status, from an artifact folder."""
    found = work_local.LocalStore(report_or_dir).all()
    return {f.id: f.status for _, f in work_ops.current_findings(found)}


def _store(repo, worktree):
    """A new process's store of the ticket, and its mirror folder."""
    src = work_sources.open_ticket(REF, repo)
    return src.store(worktree, "gh-7-add-greeting")


def _current(store) -> dict[str, str]:
    return {f.id: f.status for _, f in work_ops.current_findings(store.all())}


def _reads(gh) -> int:
    return gh.count("GRAPHQL", "^reviewThreads$")


@pytest.fixture
def done(repo, gh):
    """A finished run: its one review round left F1 on a line, F2 on the
    file, and F3 in the review body (no thread)."""
    setup(repo, "true")
    report = run(repo, ReviewingAgent(findings={"verify/review": ROUND_1}))
    assert report.finished == "done"
    return report


class TestResolvedOnGitHub:
    def test_the_store_and_the_mirror_read_it_dismissed(self, repo, gh, done):
        gh.resolve_as(thread_of(gh, "F1"), "alice")
        store, mirror = _store(repo, done.worktree)
        want = {"F1": "dismissed", "F2": "open", "F3": "open"}
        assert _current(store) == want
        assert _status(mirror) == want
        listed = _cli("findings", REF, "--status", "dismissed")
        assert "F1" in listed.output and "F2" not in listed.output

    def test_a_reader_cannot_dismiss(self, repo, gh, done):
        gh.resolve_as(thread_of(gh, "F1"), "mallory")
        store, mirror = _store(repo, done.worktree)
        assert _current(store)["F1"] == _status(mirror)["F1"] == "open"
        work_ops.dismiss(REF, "F1", repo)  # a person who runs hive can
        assert _current(_store(repo, done.worktree)[0])["F1"] == "dismissed"

    def test_opened_again_on_github_it_is_open(self, repo, gh, done):
        thread = thread_of(gh, "F1")
        gh.resolve_as(thread, "alice")
        # The mirror's artifact is written now: it must not keep "dismissed".
        shutil.rmtree(done.worktree / work_sources.MIRROR)
        assert _current(_store(repo, done.worktree)[0])["F1"] == "dismissed"
        thread.update(isResolved=False, resolvedBy=None)
        store, mirror = _store(repo, done.worktree)
        assert _current(store)["F1"] == _status(mirror)["F1"] == "open"
        assert not list(mirror.rglob("*dismissed.json"))

    def test_a_copy_without_the_worktree_has_it_too(self, repo, gh, done):
        gh.resolve_as(thread_of(gh, "F1"), "alice")
        shutil.rmtree(done.worktree)
        copy = work_sources.run_dir_of(REF, repo)
        assert copy.parent.name == "forge-copies"
        assert _status(copy) == {"F1": "dismissed", "F2": "open", "F3": "open"}

    def test_threads_are_read_once_per_head(self, repo, gh, done):
        src = work_sources.open_ticket(REF, repo)
        store, _ = src.store(done.worktree, "gh-7-add-greeting")
        before = _reads(gh)
        store.all()
        gh.resolve_as(thread_of(gh, "F1"), "alice")
        assert _current(store)["F1"] == "open"
        assert _reads(gh) == before + 1
        gh.origin = None  # the head is what the pull request says now
        gh.pulls[0]["head"]["sha"] = "f" * 40
        src.forge._prs.clear()  # as after a push
        assert _current(store)["F1"] == "dismissed"
        assert _reads(gh) == before + 2

    def test_a_marker_of_no_recorded_result_is_left_out(self, repo, gh, done):
        """A comment's text names the key; it never becomes a file path."""
        thread = thread_of(gh, "F1")
        root = thread["comments"]["nodes"][0]
        root["body"] = root["body"].replace("verify/review", "../../out")
        gh.resolve_as(thread, "alice")
        store, mirror = _store(repo, done.worktree)
        assert _current(store)["F1"] == "open"
        assert not list(done.worktree.rglob("*dismissed.json"))

    def test_without_reviews_nothing_is_read(self, repo, gh, done):
        gh.resolve_as(thread_of(gh, "F1"), "alice")
        cfg = repo / ".hive.local.yml"
        cfg.write_text(cfg.read_text().replace("reviews: true", "reviews: false"))
        reset_settings()
        before = _reads(gh)
        store, _ = _store(repo, done.worktree)
        assert _current(store)["F1"] == "open"
        assert _reads(gh) == before
        with pytest.raises(HiveError, match="work.forge_reports.reviews"):
            work_ops.dismiss(REF, "F1", repo)


def test_threads_hive_retired_are_no_dismissals(repo, gh):
    setup(repo, "false")
    agent = ReviewingAgent(findings={"verify/review": lambda n: [ROUND_1[0]]})
    report = run(repo, agent)
    assert [t["isResolved"] for t in gh.all_threads(12)] == [True, True, False]
    store, mirror = _store(repo, report.worktree)
    found = [a for a in store.all() if a.meta.step == "verify/review"]
    assert [a.meta.findings[0].status for a in found] == ["open"] * 3
    assert not list(mirror.rglob("*dismissed.json"))


class TestCommands:
    def test_dismiss_replies_and_resolves(self, repo, gh, done):
        out = _cli("dismiss", REF, "F1", "--reason", "not ours")
        assert out.exit_code == 0, out.output
        assert out.output.startswith("Dismissed F1 of verify/review (round 1, ")
        thread = thread_of(gh, "F1")
        root, reply = thread["comments"]["nodes"]
        assert gh.resolved() == gh.replied() == [thread["id"]]
        assert gh.minimized() == []
        assert reply["body"].startswith("<!-- hive:dismissed ")
        assert "not ours" in reply["body"]
        mirror = done.worktree / work_sources.MIRROR
        (record,) = mirror.rglob("*.dismissed.json")
        assert "not ours" in record.read_text()
        store, _ = _store(repo, done.worktree)
        assert _current(store)["F1"] == _status(mirror)["F1"] == "dismissed"
        assert "not ours" in record.read_text()  # the sync kept it

    def test_undismiss_opens_the_thread(self, repo, gh, done):
        gh.resolve_as(thread_of(gh, "F1"), "alice")
        mirror = _store(repo, done.worktree)
        mirror[0].all()
        assert _status(mirror[1])["F1"] == "dismissed"
        out = _cli("undismiss", REF, "F1")
        assert out.exit_code == 0, out.output
        assert gh.unresolved() == [thread_of(gh, "F1")["id"]]
        assert _status(mirror[1])["F1"] == "open"
        assert _current(_store(repo, done.worktree)[0])["F1"] == "open"
        with pytest.raises(HiveError, match="F1 of verify/review is not dismissed"):
            work_ops.undismiss(REF, "F1", repo)

    def _as_app(self, gh, monkeypatch):
        """The commands act as the GitHub App; its resolves name nobody."""
        from github_app_fake import app_gh

        client = app_gh(gh)
        monkeypatch.setattr(work_github_app, "gh", lambda *a, **kw: client)
        for item in [c for cs in gh.comments.values() for c in cs]:
            item["user"] = dict(USERS[gh.me])
        author = gh.reply({"comments": {"nodes": []}}, "", gh.me)["author"]
        thread_of(gh, "F1")["comments"]["nodes"][0]["author"] = author

    def test_a_failed_unresolve_can_be_tried_again(self, repo, gh, done, monkeypatch):
        """The reply stays visible until the thread is open: in app mode it
        is the only sign of the dismissal."""
        self._as_app(gh, monkeypatch)
        work_ops.dismiss(REF, "F1", repo)
        thread = thread_of(gh, "F1")
        assert thread["resolvedBy"] is None
        mirror = done.worktree / work_sources.MIRROR
        gh.fail_ops = {"unresolveReviewThread"}
        with pytest.raises(HiveError):
            work_ops.undismiss(REF, "F1", repo)
        assert thread["isResolved"] and gh.minimized() == []
        assert _status(mirror)["F1"] == "dismissed"
        gh.fail_ops = set()
        work_ops.undismiss(REF, "F1", repo)
        assert not thread["isResolved"] and len(gh.minimized()) == 1
        assert _status(mirror)["F1"] == "open"

    def test_a_reply_that_stays_visible_is_reported(self, repo, gh, done):
        work_ops.dismiss(REF, "F1", repo)
        gh.fail_ops = {"minimizeComment"}
        with pytest.raises(HiveError, match="is open again, but hive could not") as exc:
            work_ops.undismiss(REF, "F1", repo)
        assert "hide that reply on GitHub" in exc.value.hint
        assert not thread_of(gh, "F1")["isResolved"]
        assert _status(done.worktree / work_sources.MIRROR)["F1"] == "open"

    def test_a_failed_mirror_still_hides_the_reply(self, repo, gh, done, monkeypatch):
        """The mirror is written last: GitHub is already consistent when a
        read-only mirror folder fails."""
        from hive_cli.services import work_dismiss

        work_ops.dismiss(REF, "F1", repo)

        def read_only(*_a, **_kw):
            raise PermissionError("read-only mirror")

        monkeypatch.setattr(work_dismiss, "delete_local", read_only)
        with pytest.raises(PermissionError):
            work_ops.undismiss(REF, "F1", repo)
        assert not thread_of(gh, "F1")["isResolved"]
        assert len(gh.minimized()) == 1

    def test_both_work_without_a_worktree(self, repo, gh, done):
        shutil.rmtree(done.worktree)
        work_ops.dismiss(REF, "F1", repo)
        assert thread_of(gh, "F1")["isResolved"]
        work_ops.undismiss(REF, "F1", repo)
        assert not thread_of(gh, "F1")["isResolved"]
        assert not done.worktree.exists()

    def test_a_finding_without_a_thread(self, repo, gh, done):
        with pytest.raises(HiveError) as exc:
            work_ops.dismiss(REF, "F3", repo)
        assert str(exc.value) == "F3 of verify/review has no review thread on #12"
        assert "placed in the review body has none" in exc.value.hint
        assert gh.resolved() == []

    def test_no_open_pull_request(self, repo, gh, done):
        gh.pulls[0]["state"] = "closed"
        with pytest.raises(HiveError, match="has no open pull request"):
            work_ops.dismiss(REF, "F1", repo)

    def test_resolved_by_a_person_already(self, repo, gh, done):
        gh.resolve_as(thread_of(gh, "F1"), "alice")
        with pytest.raises(HiveError, match="F1 of verify/review is dismissed already"):
            work_ops.dismiss(REF, "F1", repo)
        assert gh.replied() == []

    def test_a_thread_a_bot_resolved_can_be_dismissed(self, repo, gh, done):
        gh.resolve_as(thread_of(gh, "F1"), "ci-bot[bot]")
        store, _ = _store(repo, done.worktree)
        assert _current(store)["F1"] == "open"
        work_ops.dismiss(REF, "F1", repo)
        assert _current(_store(repo, done.worktree)[0])["F1"] == "dismissed"

    def test_a_status_the_step_reported_is_not_undone(self, repo, gh):
        setup(repo, "true")
        own = [{**ROUND_1[0], "status": "dismissed"}]
        run(repo, ReviewingAgent(findings={"verify/review": own}))
        with pytest.raises(HiveError, match="was not dismissed with hive work"):
            work_ops.undismiss(REF, "F1", repo)


class Looping(ReviewingAgent):
    """The reviewer fails with F1 and F2 twice, then passes."""

    def __init__(self):
        two = ROUND_1[:2]
        super().__init__(findings={"verify/review": lambda n: two if n <= 2 else []})

    def __call__(self, runner, argv, *, env, **kw):
        n = len([c for c in self.calls if c["step"] == "verify/review"]) + 1
        self.verdicts = {"verify/review": "fail" if n <= 2 else "pass"}
        return super().__call__(runner, argv, env=env, **kw)


@pytest.mark.parametrize("dismissed", [True, False])
def test_a_stopped_loop_goes_on_once_a_person_resolved_the_thread(
    repo,
    gh,
    dismissed,
):
    """work_restart.plan reads the same overlay: with a dismissal the loop
    goes on at round 3, without one the block restarts."""
    setup(repo, "true")
    (repo / ".hive" / "workflows" / "t.yml").write_text(LOOP)
    agent = Looping()
    first = run(repo, agent)
    assert (first.finished, first.reason) == ("needs-human", "verify: no progress")
    (thread,) = [
        t
        for t in gh.all_threads(12)
        if not t["isResolved"] and '"id":"F1"' in t["comments"]["nodes"][0]["body"]
    ]
    if dismissed:
        gh.resolve_as(thread, "alice")
    second = run(repo, agent)
    assert second.finished == "done"
    epochs = {m.epoch for m in second.artifacts if m.step == "verify/review"}
    assert epochs == ({1} if dismissed else {1, 2})
    if dismissed:
        last = [c for c in agent.calls if c["step"] == "verify/fix"][-1]
        prompt = last["argv"][last["argv"].index("-p") + 1]
        assert "F2" in prompt and "F1" not in prompt
