"""GitHubReviewForge's side of dismissals: which resolved threads count,
dismiss, unresolve. The fake GitHub, recorded response shapes, no network."""

# ruff: noqa: F811 (pytest fixtures imported from another test module)
from __future__ import annotations

import pytest
from test_services_work_github_reviews import (
    KEY,
    PR,
    _app_forge,
    _c,
    _f,
    _forge,
    _thread,
    gh,  # noqa: F401  (a fixture)
)
from test_services_work_github_reviews import TestRetire as _Retire

from hive_cli.work import review


class TestDismissThreads:
    _seen = _Retire._seen

    def test_a_dismissal_replies_then_resolves_and_minimizes_nothing(
        self, gh, monkeypatch
    ):
        seen, forge = self._seen(monkeypatch)
        forge.dismiss_threads([_thread("T1", _c("C1"))], 'say "no"')
        assert seen == [
            "mutation {\n"
            "  a0: addPullRequestReviewThreadReply(input: {pullRequestReviewThreadId: "
            '"T1", body: "say \\"no\\""}) { comment { id } }\n'
            '  r1: resolveReviewThread(input: {threadId: "T1"}) { thread { id } }\n'
            "}"
        ]

    def test_unresolve(self, gh, monkeypatch):
        seen, forge = self._seen(monkeypatch)
        forge.unresolve([_thread("T1")])
        assert seen == [
            "mutation {\n"
            '  u0: unresolveReviewThread(input: {threadId: "T1"}) { thread { id } }\n'
            "}"
        ]
        forge.unresolve([_thread(f"T{n}") for n in range(60)])
        assert [q.count("unresolveReviewThread") for q in seen] == [1, 50, 10]

    def test_threads_say_who_resolved_and_what_is_minimized(self, gh):
        """The fake answers only the fields the query asks for."""
        body = review.finding_comment(KEY, _f("F1"))
        by_alice, retired, by_bot = (
            gh.thread(12, "feature.py", 2, body, "octo") for _ in range(3)
        )
        gh.resolve_as(by_alice, "alice")
        gh.resolve_as(by_bot, "ci-bot[bot]")
        forge = _forge()
        forge.retire([t for t in forge.threads(PR) if t.id == retired["id"]])
        got = [
            (t.resolved, t.resolved_by, t.comments[0].minimized)
            for t in forge.threads(PR)
        ]
        assert got == [(True, "alice", False), (True, "octo", True), (True, "", False)]
        assert review.forge_dismissals(forge.threads(PR)) == {(*KEY, "F1")}

    def _finding_thread(self, gh, login="octo"):
        body = review.finding_comment(KEY, _f("F1"))
        return gh.thread(12, "feature.py", 2, body, login)

    def test_only_a_writers_resolve_is_a_dismissal(self, gh):
        """mallory can read the repo and opened the pull request, so GitHub
        lets them resolve its threads."""
        t = self._finding_thread(gh)
        gh.resolve_as(t, "mallory")
        assert review.forge_dismissals(_forge().threads(PR)) == set()
        t.update(isResolved=False, resolvedBy=None)
        gh.resolve_as(t, "alice")
        assert review.forge_dismissals(_forge().threads(PR)) == {(*KEY, "F1")}

    def test_only_hives_finding_threads_ask_about_the_resolver(self, gh):
        t = gh.thread(12, "feature.py", 2, "lint says no", "ci-bot[bot]")
        gh.resolve_as(t, "bob")
        _forge().threads(PR)
        assert gh.count("GET", "/collaborators/") == 0

    @pytest.mark.parametrize("app", [False, True])
    def test_a_thread_someone_else_resolved_first(self, gh, app):
        """GitHub keeps the first resolver, so hive opens the thread and
        resolves it itself."""
        forge = _app_forge(gh) if app else _forge()
        t = self._finding_thread(gh, gh.me)
        gh.resolve_as(t, "mallory")
        forge.dismiss_threads(forge.threads(PR), review.dismissed_body(KEY, "F1", ""))
        assert t["isResolved"]
        assert review.forge_dismissals(forge.threads(PR)) == {(*KEY, "F1")}

    @pytest.mark.parametrize("app", [False, True])
    def test_a_bot_never_restores_an_undone_dismissal(self, gh, app):
        forge = _app_forge(gh) if app else _forge()
        t = self._finding_thread(gh, gh.me)
        body = review.dismissed_body(KEY, "F1", "")
        forge.dismiss_threads(forge.threads(PR), body)
        before = forge.threads(PR)
        forge.unresolve(before)
        forge.hide_dismissals(before)
        root, reply = t["comments"]["nodes"]
        assert gh.minimized() == [reply["id"]] and not root["isMinimized"]
        gh.resolve_as(t, "ci-bot[bot]")
        assert review.forge_dismissals(forge.threads(PR)) == set()
        forge.dismiss_threads(forge.threads(PR), body)  # and dismissed again
        assert review.forge_dismissals(forge.threads(PR)) == {(*KEY, "F1")}

    def test_a_dismissed_reply_on_a_later_comment_page(self, gh):
        """In app mode the reply is the only sign of the dismissal."""
        forge = _app_forge(gh)
        gh.comment_page_size = 2
        t = self._finding_thread(gh, gh.me)
        for n in range(4):
            gh.reply(t, f"hm {n}", "alice")
        forge.threads(PR)
        assert gh.count("GRAPHQL", "^comments ") == 0  # open: nothing to look for
        forge.dismiss_threads(forge.threads(PR), review.dismissed_body(KEY, "F1", ""))
        (thread,) = forge.threads(PR)
        assert len(thread.comments) == 6
        assert gh.count("GRAPHQL", "^comments ") == 2
        assert review.forge_dismissals([thread]) == {(*KEY, "F1")}

    def test_dismiss_and_unresolve_against_the_fake(self, gh):
        t = gh.thread(
            12, "feature.py", 2, review.finding_comment(KEY, _f("F1")), "octo"
        )
        forge = _forge()
        forge.dismiss_threads(forge.threads(PR), review.dismissed_body(KEY, "F1", ""))
        assert t["isResolved"] and gh.minimized() == []
        assert review.forge_dismissals(forge.threads(PR)) == {(*KEY, "F1")}
        forge.unresolve(forge.threads(PR))
        assert not t["isResolved"] and gh.unresolved() == [t["id"]]
        assert review.forge_dismissals(forge.threads(PR)) == set()


def test_an_app_reads_its_own_dismissal_though_resolved_by_is_empty(gh):
    """GitHub's `resolvedBy` is a User: null when the app's bot resolved."""
    forge = _app_forge(gh)
    gh.thread(12, "feature.py", 2, review.finding_comment(KEY, _f("F1")), gh.me)
    forge.dismiss_threads(forge.threads(PR), review.dismissed_body(KEY, "F1", "no"))
    (thread,) = forge.threads(PR)
    assert thread.resolved and thread.resolved_by == ""
    assert review.forge_dismissals([thread]) == {(*KEY, "F1")}
