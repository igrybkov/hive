"""GitHub adapters for `hive work`, against a fake GitHub (no network)."""

from __future__ import annotations

import os

import pytest
from gh_fake import install

from hive_cli.core.errors import HiveError
from hive_cli.services import work_github as wg
from hive_cli.work import comments
from hive_cli.work.artifacts import Artifact, ArtifactMeta
from hive_cli.work.ports import PullRequest

REPO = "acme/widgets"


@pytest.fixture
def gh(monkeypatch):
    return install(monkeypatch)


def _meta(step="implement", round_=1, attempt=1, outcome="pass") -> ArtifactMeta:
    return ArtifactMeta(
        ticket=f"gh:{REPO}#7",
        workflow="t",
        step=step,
        kind="agent",
        round=round_,
        attempt=attempt,
        outcome=outcome,
    )


class TestTickets:
    def test_get_maps_an_issue(self, gh):
        ticket = wg.GitHubTickets(wg.Gh(), REPO).get("7")
        assert ticket.ref == "gh:acme/widgets#7"
        assert (ticket.title, ticket.body, ticket.status) == (
            "Add greeting",
            "Say hi.",
            "ready",
        )
        assert ticket.url == "https://github.com/acme/widgets/issues/7"
        assert ticket.source == "github" and ticket.labels == ("bug",)

    def test_missing_issue_is_a_hive_error(self, gh):
        with pytest.raises(HiveError, match="HTTP 404"):
            wg.GitHubTickets(wg.Gh(), REPO).get("99")

    def test_status_swaps_only_hive_labels_and_creates_the_label(self, gh):
        tickets = wg.GitHubTickets(wg.Gh(), REPO)
        tickets.set_status("7", "in-progress")
        assert gh.labels(7) == ["bug", "hive:in-progress"]
        assert "hive:in-progress" in gh.repo_labels  # created after a 422
        tickets.set_status("7", "done")
        assert gh.labels(7) == ["bug", "hive:done"]
        assert tickets.get("7").status == "done"
        assert gh.count("PUT", ".") == 0  # never replace all labels

    def test_status_takes_the_workflow_and_stores_only_the_label(self, gh):
        tickets = wg.GitHubTickets(wg.Gh(), REPO)
        tickets.set_status("7", "in-progress", workflow="t")
        assert gh.labels(7) == ["bug", "hive:in-progress"]
        assert tickets.get("7").workflow is None  # the artifacts name it

    def test_status_already_set_makes_no_write(self, gh):
        tickets = wg.GitHubTickets(wg.Gh(), REPO)
        tickets.set_status("7", "failed")
        before = len(gh.calls)
        tickets.set_status("7", "failed")
        assert gh.calls[before:] == [("GET", "repos/acme/widgets/issues/7")]

    def test_list_filters_by_status_and_skips_pull_requests(self, gh):
        gh.issues[8] = {**gh.issues[7], "number": 8, "pull_request": {}}
        tickets = wg.GitHubTickets(wg.Gh(), REPO)
        assert [t.id for t in tickets.list()] == ["7"]
        assert tickets.list("done") == []


OTHER_USER = {"login": "mallory", "id": 666, "type": "User"}


def _store(prs=()):
    return wg.ForgeStore(wg.Gh(), REPO, 7, lambda: list(prs))


class TestForgeStore:
    def test_artifacts_go_to_the_ticket_then_the_pr_and_read_from_both(self, gh):
        prs: list[PullRequest] = []
        store = wg.ForgeStore(wg.Gh(), REPO, 7, lambda: prs)
        where = store.put(Artifact(meta=_meta(), body="## Summary\n\nok\n"), "log1")
        assert "issues/7#issuecomment-" in where
        prs.append(PullRequest(12, "u", True, REPO))
        store.put(Artifact(meta=_meta("review"), body="## Summary\n\nfine\n"))
        assert len(gh.bodies(7)) == 1 and len(gh.bodies(12)) == 1
        again = wg.ForgeStore(wg.Gh(), REPO, 7, lambda: prs)
        assert sorted(a.meta.step for a in again.all()) == ["implement", "review"]
        assert again.log("implement", 1, 1) == "log1"

    def test_closed_and_older_prs_still_count(self, gh):
        old = PullRequest(12, "u", False, REPO, open=False)
        _store([old]).put(Artifact(meta=_meta("review")))
        new = PullRequest(13, "u", True, REPO)
        assert [a.meta.step for a in _store([new, old]).all()] == ["review"]

    def test_put_refuses_a_key_that_exists(self, gh):
        _store().put(Artifact(meta=_meta()))
        with pytest.raises(FileExistsError):
            _store().put(Artifact(meta=_meta()))

    def test_huge_body_is_split_into_parts(self, gh):
        _store().put(Artifact(meta=_meta(), body="z" * 140_000))
        bodies = gh.bodies(7)
        assert len(bodies) == 3 and all(len(b) <= 65_536 for b in bodies)
        (got,) = _store().all()
        assert got.body == "z" * 140_000

    def test_a_lagging_list_still_shows_our_own_writes(self, gh):
        store = _store()
        store.put(Artifact(meta=_meta()), "log")
        gh.hide_comments = True
        assert [a.meta.step for a in store.all()] == ["implement"]
        with pytest.raises(FileExistsError):
            store.put(Artifact(meta=_meta()))

    def test_a_write_github_cannot_give_back_is_an_error(self, gh):
        gh.mangle = lambda body: body.replace("<!-- hive:", "<!-- other:")
        with pytest.raises(HiveError, match="cannot read them back"):
            _store().put(Artifact(meta=_meta()))

    def test_a_write_whose_content_changed_is_an_error(self, gh):
        gh.mangle = lambda body: body.replace("all good", "all bad")
        with pytest.raises(HiveError, match="cannot read them back as written"):
            _store().put(Artifact(meta=_meta(), body="## Summary\n\nall good\n"))

    def test_our_write_wins_over_what_the_list_says(self, gh):
        store = _store()
        store.put(Artifact(meta=_meta(), body="mine"))
        gh.comments[7][0]["body"] = gh.comments[7][0]["body"].replace("mine", "edit")
        assert [a.body for a in store.all()] == ["mine"]

    def test_other_comments_are_ignored(self, gh):
        gh._new_comment(7, "a human comment")
        gh._new_comment(7, "<!-- hive:artifact {broken -->")
        assert _store().all() == []

    def test_markers_from_other_accounts_are_ignored(self, gh):
        (forged,) = comments.encode_artifact(Artifact(meta=_meta(outcome="pass")), None)
        gh._new_comment(7, forged, user=OTHER_USER)
        assert _store().all() == []

    def test_artifacts_of_another_ticket_are_ignored(self, gh):
        meta = _meta().model_copy(update={"ticket": "gh:acme/widgets#8"})
        (other,) = comments.encode_artifact(Artifact(meta=meta), None)
        gh._new_comment(7, other)
        assert _store().all() == []

    def test_status_comment_is_one_per_run_edited_in_place(self, gh):
        store = _store()
        store.put_status("r1", comments.status_body("r1", [_meta()]))
        store.put_status("r1", comments.status_body("r1", [_meta(outcome="fail")]))
        _store().put_status("r1", comments.status_body("r1", []))
        store.put_status("r2", comments.status_body("r2", []))
        assert len(gh.bodies(7)) == 2

    def test_put_answer_points_to_the_issue(self, gh):
        store = _store()
        assert store.answers() == {}
        with pytest.raises(HiveError, match="reply to the question comment"):
            store.put_answer("implement", 1, 1, "yes")
        assert gh.bodies(7) == []

    def test_status_comment_of_another_account_is_never_edited(self, gh):
        gh._new_comment(7, comments.status_body("r1", []), user=OTHER_USER)
        _store().put_status("r1", comments.status_body("r1", [_meta()]))
        assert len(gh.bodies(7)) == 2 and gh.count("PATCH", ".") == 0


def _minimizing(prs=None):
    prs = [] if prs is None else prs
    return wg.ForgeStore(wg.Gh(), REPO, 7, lambda: prs, minimize=True)


def _put(store, step="implement", round_=1, attempt=1, **kw):
    return store.put(Artifact(meta=_meta(step, round_, attempt), **kw))


def _nodes(gh, key, number=7) -> list[str]:
    """The node ids of one artifact's comments, in part order."""
    return [
        c["node_id"]
        for c in gh.comments[number]
        if comments.artifact_key(c["body"]) == key
    ]


def _mutations(gh) -> list[str]:
    calls = [a[4] for a in gh.argvs if a[2] == "graphql"]
    return [q for q in calls if "minimizeComment" in q]


class TestMinimize:
    def test_off_by_default_minimizes_nothing(self, gh):
        store = _store()
        _put(store)
        _put(store, round_=2)
        assert gh.minimized() == []
        assert gh.count("GRAPHQL", ".") == 0

    def test_a_newer_result_minimizes_its_predecessor_once(self, gh):
        store = _minimizing()
        _put(store)
        _put(store, attempt=2)
        _put(store, round_=2)
        first, second = ("implement", 1, 1), ("implement", 1, 2)
        assert gh.minimized() == _nodes(gh, first) + _nodes(gh, second)
        assert len(_mutations(gh)) == 2

    def test_every_part_of_a_split_result_is_minimized(self, gh):
        store = _minimizing()
        _put(store, body="z" * 140_000)
        _put(store, round_=2)
        parts = _nodes(gh, ("implement", 1, 1))
        assert len(parts) == 3 and gh.minimized() == parts
        (query,) = _mutations(gh)
        assert "m2:" in query

    def test_at_most_fifty_per_mutation(self, gh):
        ids = [gh.comment(7, "x")["node_id"] for _ in range(51)]
        wg.minimize_outdated(wg.Gh(), ids)
        assert gh.minimized() == ids
        assert [q.count("minimizeComment(") for q in _mutations(gh)] == [50, 1]

    def test_another_step_and_records_are_left_alone(self, gh):
        store = _minimizing()
        _put(store, "review")
        _put(store)
        for n in (1, 2):
            meta = _meta("@state", n).model_copy(update={"kind": "state"})
            store.put(Artifact(meta=meta))
        assert gh.minimized() == []

    def test_a_new_process_reads_node_ids_from_github(self, gh):
        _put(_minimizing())
        _put(_minimizing(), round_=2)
        assert gh.minimized() == _nodes(gh, ("implement", 1, 1))

    def test_ticket_then_pr_comments_are_both_minimized(self, gh):
        prs: list[PullRequest] = []
        store = _minimizing(prs)
        _put(store)
        prs.append(PullRequest(12, "u", True, REPO))
        _put(store, round_=2)
        on_ticket = _nodes(gh, ("implement", 1, 1))
        assert len(on_ticket) == 1 and gh.minimized() == on_ticket
        _put(store, round_=3)
        on_pr = _nodes(gh, ("implement", 2, 1), 12)
        assert len(on_pr) == 1 and gh.minimized() == on_ticket + on_pr

    def test_our_own_node_ids_survive_a_lagging_list(self, gh):
        store = _minimizing()
        _put(store)
        gh.hide_comments = True
        store.all()
        _put(store, round_=2)
        assert gh.minimized() == _nodes(gh, ("implement", 1, 1))

    def test_a_failed_minimize_never_fails_the_put(self, gh):
        store = _minimizing()
        gh.fail_graphql = 502
        assert _put(store) and _put(store, round_=2)
        assert "HTTP 502" in store.minimize_error
        keys = [("implement", 1, 1), ("implement", 2, 1)]
        assert [a.meta.key for a in store.all()] == keys

    def test_a_lost_claim_still_stops_the_run(self, gh):
        client = wg.Gh()
        store = wg.ForgeStore(client, REPO, 7, list, minimize=True)
        _put(store)
        seen = []

        def guard():
            seen.append(1)
            if len(seen) == 2:  # the comment's write, then the mutation's
                raise HiveError("claim lost")

        client.guard = guard
        with pytest.raises(HiveError, match="claim lost"):
            _put(store, round_=2)


class TestForge:
    def test_find_open_and_mark_ready(self, gh):
        forge = wg.GitHubForge(wg.Gh(), REPO)
        assert forge.find_pr("gh-7-add-greeting") is None
        pr = forge.open_pr("gh-7-add-greeting", "main", "T", "B", draft=True)
        assert (pr.number, pr.draft, pr.url) == (
            12,
            True,
            "https://github.com/acme/widgets/pull/12",
        )
        assert gh.pulls[0]["base"]["ref"] == "main"
        assert forge.find_pr("gh-7-add-greeting") == pr  # cached, no call
        assert gh.count("GET", "pulls") == 1
        assert forge.prs("gh-7-add-greeting") == [pr]
        forge.mark_ready(pr)
        assert gh.pulls[0]["draft"] is False
        assert forge.find_pr("gh-7-add-greeting").draft is False

    def test_find_pr_asks_by_owner_and_branch(self, gh):
        gh._open_pull(
            {"title": "x", "body": "", "draft": True, "head": "b1", "base": "main"}
        )
        found = wg.GitHubForge(wg.Gh(), REPO).find_pr("b1")
        assert found is not None and found.number == 12
        assert (
            "GET",
            "repos/acme/widgets/pulls?head=acme%3Ab1&state=all&per_page=100",
        ) in gh.calls

    def test_find_pr_skips_closed_prs_but_prs_lists_them(self, gh):
        pull = gh._open_pull(
            {"title": "x", "body": "", "draft": True, "head": "b1", "base": "main"}
        )
        pull["state"] = "closed"
        forge = wg.GitHubForge(wg.Gh(), REPO)
        assert forge.find_pr("b1") is None
        assert [p.number for p in forge.prs("b1")] == [12]

    def test_push_failure_is_a_hive_error(self, tmp_path):
        forge = wg.GitHubForge(wg.Gh(), REPO, remote="nowhere")
        with pytest.raises(HiveError, match="could not push b1 to nowhere"):
            forge.push(tmp_path, "b1")


def test_a_push_refreshes_the_known_pr(gh, repo_with_origin):
    forge = wg.GitHubForge(wg.Gh(), REPO)
    gh._open_pull(
        {"title": "x", "body": "", "draft": True, "head": "main", "base": "main"}
    )
    assert forge.find_pr("main").head_sha == gh.pulls[0]["head"]["sha"]
    gh.pulls[0]["head"]["sha"] = "f" * 40  # what GitHub says after the push
    forge.push(repo_with_origin, "main")
    assert forge.find_pr("main").head_sha == "f" * 40


def test_status_keeps_hive_labels_that_are_not_states(gh):
    gh.issues[7]["labels"].append({"name": "hive:triage"})
    gh.repo_labels.add("hive:triage")
    wg.GitHubTickets(wg.Gh(), REPO).set_status("7", "done")
    assert gh.labels(7) == ["bug", "hive:triage", "hive:done"]


def test_a_pull_request_is_not_a_ticket(gh):
    gh.issues[9] = {**gh.issues[7], "number": 9, "pull_request": {"url": "x"}}
    with pytest.raises(HiveError, match="is a pull request, not an issue"):
        wg.GitHubTickets(wg.Gh(), REPO).get("9")


def test_the_guard_runs_before_every_write_and_can_stop_it(gh):
    gh_client = wg.Gh()
    calls = []

    def guard():
        calls.append(1)
        if len(calls) > 1:
            raise HiveError("lease over")

    gh_client.guard = guard
    store = wg.ForgeStore(gh_client, REPO, 7, lambda: [])
    store.all()  # reads are never guarded
    assert calls == []
    with pytest.raises(HiveError, match="lease over"):
        store.put(Artifact(meta=_meta(), body="z" * 140_000))  # 3 parts
    assert len(gh.bodies(7)) == 1  # the second part was never sent


def test_a_graphql_query_is_not_guarded_and_a_mutation_is(gh):
    gh_client = wg.Gh()
    calls = []
    gh_client.guard = lambda: calls.append(1)
    gh.pulls.append({"number": 12, "node_id": "PR_1", "draft": True})
    gh_client.graphql("\n  query($number: Int!) { reviewThreads }", ints={"number": 12})
    assert calls == []
    gh_client.graphql(wg._READY, id="PR_1")
    assert calls == [1]


def test_graphql_sends_ints_with_capital_f(monkeypatch):
    seen = []

    def run(argv, **kw):
        seen.append(list(argv))
        return wg.proc.Result(tuple(argv), 0, "{}", "")

    monkeypatch.setattr(wg.proc, "run", run)
    wg.Gh().graphql("query { x }", ints={"number": 12}, owner="acme")
    assert seen[0][3:] == [
        "-f",
        "query=query { x }",
        "-f",
        "owner=acme",
        "-F",
        "number=12",
    ]


HIDDEN = ("GITHUB_TOKEN", "GH_HOST", "HIVE_WORK_APP_KEY", "GH_ENTERPRISE_TOKEN")


class StubIdentity:
    """A GhIdentity that renews its token on every call (t1, t2, ...); a
    renewal revokes the older token. As FakeGitHub's `app`, only `tokens`
    (the valid one) authenticates."""

    hidden = ("HIVE_WORK_APP_KEY",)

    def __init__(self):
        self.calls = 0
        self.tokens: list[str] = []

    def token(self) -> str:
        self.calls += 1
        self.tokens = [f"t{self.calls}"]
        return self.tokens[0]

    def viewer(self) -> dict:
        return {"login": "hive-app[bot]", "id": 6, "type": "Bot"}

    def writes(self) -> bool:
        return True


class TestIdentity:
    def test_token_mode_passes_no_env_to_gh(self, gh):
        tickets = wg.GitHubTickets(wg.Gh(), REPO)
        tickets.get("7")
        tickets.set_status("7", "in-progress")
        assert gh.envs and all(env is None for env in gh.envs)

    def test_app_mode_puts_the_current_token_in_gh_env_only(self, gh, monkeypatch):
        for name in HIDDEN:
            monkeypatch.setenv(name, "x")
        monkeypatch.delenv("GH_TOKEN", raising=False)
        identity = StubIdentity()
        gh.app = identity  # a stale (revoked) token would get HTTP 401
        client = wg.Gh(identity=identity)
        assert client.app
        client.api("GET", f"repos/{REPO}/issues/7")
        client.api("POST", f"repos/{REPO}/issues/7/comments", {"body": "hi"})
        assert identity.calls == 2  # asked per call: the current token
        for names in gh.envs:
            assert {"GH_TOKEN", "PATH"} <= names
            assert not set(HIDDEN) & names
        assert not any("t1" in arg or "t2" in arg for argv in gh.argvs for arg in argv)
        assert "GH_TOKEN" not in os.environ

    def test_app_mode_viewer_comes_from_the_identity(self, gh):
        client = wg.Gh(identity=StubIdentity())
        assert (client.viewer_id(), client.viewer_login()) == (6, "hive-app[bot]")
        assert gh.count("GET", "^user$") == 0

    def test_a_real_app_identity_against_the_fakes(self, gh):
        from github_app_fake import app_gh

        client = app_gh(gh)
        store = wg.ForgeStore(client, REPO, 7, list)
        store.put(Artifact(meta=_meta(), body="## Summary\nok\n"))
        assert [a.meta.step for a in wg.ForgeStore(client, REPO, 7, list).all()] == [
            "implement"
        ]
        assert gh.comments[7][-1]["user"]["login"] == "hive-app[bot]"
        assert gh.app.count("POST", "app/installations/") == 1
