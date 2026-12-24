"""GitHubReviewForge: review comments, threads and statuses, against the
fake GitHub (recorded response shapes, no network)."""

from __future__ import annotations

import json
from dataclasses import replace

import pytest
from gh_fake import install, recorded

from hive_cli.services import work_github as wg
from hive_cli.services import work_github_reviews as wr
from hive_cli.services import work_github_states as ws
from hive_cli.work import review
from hive_cli.work.artifacts import Finding
from hive_cli.work.ports import PullRequest, ReviewThread, ThreadComment

REPO = "acme/widgets"
KEY = ("verify/review", 1, 1)
SHA = "0123456789abcdef0123456789abcdef01234567"


@pytest.fixture
def gh(monkeypatch):
    fake = install(monkeypatch)
    fake.pulls.append(recorded("pull.json"))
    fake.files[12] = recorded("pull_files.json")
    return fake


def _forge() -> wr.GitHubReviewForge:
    client = wg.Gh()
    return wr.GitHubReviewForge(client, REPO, ws.Access(client, REPO))


PR = PullRequest(12, "https://github.com/acme/widgets/pull/12", True, REPO, "PR_1",
                 head_sha=SHA)  # fmt: skip


def _f(fid, path="feature.py", line=None) -> Finding:
    return Finding(id=fid, path=path, line=line, severity="major", body=f"bad {fid}")


class TestPostReview:
    def test_places_line_file_and_body_findings(self, gh):
        findings = [
            _f("in", line=2),
            _f("range", line=[2, 3]),
            _f("out", line=40),
            _f("png", path="logo.png", line=1),
            _f("else", path="other.py", line=1),
        ]
        _forge().post_review(PR, KEY, findings, "verify/review · round 1")
        (posted,) = gh.review_posts
        assert posted["event"] == "COMMENT" and posted["commit_id"] == SHA
        line_c = [
            (c["path"], c["line"], c.get("start_line")) for c in posted["comments"]
        ]
        assert line_c == [("feature.py", 2, None), ("feature.py", 3, 2)]
        assert all(c["side"] == "RIGHT" for c in posted["comments"])
        assert [c["path"] for c in gh.file_comments] == ["feature.py", "logo.png"]
        assert all(c["subject_type"] == "file" for c in gh.file_comments)
        assert all(c["commit_id"] == SHA for c in gh.file_comments)
        assert review.posted_key(posted["body"], "review") == KEY
        assert "`other.py:1` **major** bad else" in posted["body"]
        # File comments go first, the marked review last.
        order = [p for m, p in gh.calls if m == "POST"]
        assert order[-1].endswith("/pulls/12/reviews")

    def test_a_file_comment_422_moves_the_finding_to_the_body(self, gh):
        gh.fail_next[("POST", f"repos/{REPO}/pulls/12/comments")] = 422
        _forge().post_review(PR, KEY, [_f("out", line=40)], "t")
        (posted,) = gh.review_posts
        assert "`feature.py:40` **major** bad out" in posted["body"]
        assert gh.file_comments == []

    def test_a_review_422_keeps_valid_lines_and_moves_refused_ones_to_the_file(
        self, gh
    ):
        """GitHub refuses line 3 though the diff shows it: the review 422s
        without saying which line. Line 2 keeps its line thread; line 3
        goes on the file. Neither lands in the body."""
        gh.reject_lines.add(("feature.py", 3))
        _forge().post_review(PR, KEY, [_f("ok", line=2), _f("bad", line=3)], "t")
        (posted,) = gh.review_posts
        assert "comments" not in posted and "bad ok" not in posted["body"]
        assert "bad bad" not in posted["body"]
        placed = [
            (c["path"], c.get("line"), c.get("subject_type")) for c in gh.file_comments
        ]
        assert placed == [("feature.py", 2, None), ("feature.py", None, "file")]
        lines = [t["line"] for t in gh.all_threads(12)]
        assert lines == [2, None]
        assert gh.count("POST", "pulls/12/reviews") == 2

    def test_a_line_refused_on_the_file_too_goes_to_the_body(self, gh, monkeypatch):
        gh.fail_next[("POST", f"repos/{REPO}/pulls/12/reviews")] = 422
        forge = _forge()
        monkeypatch.setattr(forge, "_comment_on", lambda *a: False)  # refuses all
        forge.post_review(PR, KEY, [_f("in", line=2)], "t")
        (posted,) = gh.review_posts
        assert "comments" not in posted
        assert "`feature.py:2` **major** bad in" in posted["body"]

    def test_never_approves_or_requests_changes(self, gh):
        _forge().post_review(PR, KEY, [_f("in", line=2)], "t")
        assert {p["event"] for p in gh.review_posts} == {"COMMENT"}

    def test_review_keys_are_hives_own_marked_reviews(self, gh):
        forge = _forge()
        forge.post_review(PR, KEY, [_f("in", line=2)], "t")
        gh.review(12, "APPROVED", "alice")
        forged = recorded("review_created.json")
        forged["user"] = {"login": "mallory", "id": 3, "type": "User"}
        forged["body"] = review.review_body(("x", 1, 1), "t", [])
        gh.reviews[12].append(forged)
        assert forge.review_keys(PR) == {KEY}


def _threads_response(gh, monkeypatch):
    data = recorded("graphql_review_threads.json")
    gh.threads[12] = data["data"]["repository"]["pullRequest"]["reviewThreads"]["nodes"]
    gh.permissions["ci-bot[bot]"] = "write"


class TestThreads:
    def test_reads_the_recorded_threads(self, gh, monkeypatch):
        _threads_response(gh, monkeypatch)
        found = {t.id: t for t in _forge().threads(PR)}
        agent = found["PRRT_agent"]
        assert agent.comments[0].hive and not agent.comments[0].writer
        assert review.is_agent_thread(agent)
        assert found["PRRT_alice"].comments[0].writer
        octo = found["PRRT_octo"]
        assert octo.outdated and octo.line is None
        assert octo.comments[0].writer and not octo.comments[0].hive
        assert not found["PRRT_mallory"].comments[0].writer
        done = found["PRRT_done"]
        assert done.resolved
        ghost = done.comments[1]
        assert (ghost.author, ghost.hive, ghost.writer) == ("", False, False)

    def test_pages_with_after(self, gh, monkeypatch):
        gh.page_size = 2
        _threads_response(gh, monkeypatch)
        assert len(_forge().threads(PR)) == 5
        assert gh.count("GRAPHQL", "reviewThreads") == 3

    def test_a_bot_is_never_a_writer(self, gh):
        gh.permissions["ci-bot[bot]"] = "write"
        gh.thread(12, "feature.py", 2, "lint says no", "ci-bot[bot]")
        (thread,) = _forge().threads(PR)
        assert not thread.comments[0].writer


def _thread(tid, *comments) -> ReviewThread:
    return ReviewThread(tid, "a.py", 1, False, False, tuple(comments))


def _c(cid, hive=True) -> ThreadComment:
    return ThreadComment(cid, "octo", "x", "", hive, False)


class TestRetire:
    def test_minimizes_only_hive_comments_in_a_call_of_its_own(self, gh, monkeypatch):
        seen, forge = self._seen(monkeypatch)
        shown, hidden = _c("C3"), replace(_c("C4"), minimized=True)
        forge.retire(
            [
                _thread("T1", _c("C1"), _c("C2", hive=False)),
                _thread("T2", shown, hidden),
            ]
        )
        minimize, resolve = seen
        assert minimize.count("minimizeComment") == 2
        assert '"C1"' in minimize and '"C3"' in minimize  # not C2, not C4
        assert "resolveReviewThread" not in minimize
        assert resolve.count("resolveReviewThread") == 2
        assert "minimizeComment" not in resolve

    def test_chunks_at_50_operations(self, gh, monkeypatch):
        seen, forge = self._seen(monkeypatch)
        forge.retire([_thread(f"T{n}", _c(f"C{n}")) for n in range(60)])
        ops = [
            (q.count("minimizeComment"), q.count("resolveReviewThread")) for q in seen
        ]
        assert ops == [(50, 0), (10, 0), (0, 50), (0, 10)]

    @pytest.mark.parametrize("reply", [False, True])
    def test_a_failed_minimize_leaves_the_thread_open(self, gh, reply):
        """GraphQL runs the other fields of a mutation when one fails. A
        resolved thread hive did not minimize would read as a dismissal."""
        t = gh.thread(
            12, "feature.py", 2, review.finding_comment(KEY, _f("F1")), "octo"
        )
        forge = _forge()
        replies = {t["id"]: review.reply_body(("verify/review", 2, 1), SHA)}
        gh.fail_ops = {"minimizeComment"}
        with pytest.raises(wg.GhError):
            forge.retire(forge.threads(PR), replies=replies if reply else None)
        assert not t["isResolved"] and gh.replied() == []
        gh.fail_ops = set()  # the next pass
        forge.retire(forge.threads(PR), replies=replies if reply else None)
        assert t["isResolved"] and len(gh.replied()) == int(reply)
        assert review.forge_dismissals(forge.threads(PR)) == set()

    def _seen(self, monkeypatch):
        seen = []
        client = wg.Gh()
        monkeypatch.setattr(client, "graphql", lambda q, **kw: seen.append(q))
        return seen, wr.GitHubReviewForge(client, REPO, ws.Access(client, REPO))

    def test_the_documents(self, gh, monkeypatch):
        """Each thread's reply goes right before its resolve."""
        seen, forge = self._seen(monkeypatch)
        body = 'He said "fixed"\nat `abc`'
        forge.retire([_thread("T1", _c("C1")), _thread("T2")], replies={"T1": body})
        assert seen == [
            "mutation {\n"
            '  m0: minimizeComment(input: {subjectId: "C1", classifier: OUTDATED}) '
            "{ minimizedComment { isMinimized } }\n"
            "}",
            "mutation {\n"
            "  a0: addPullRequestReviewThreadReply(input: {pullRequestReviewThreadId: "
            f'"T1", body: {json.dumps(body)}}}) {{ comment {{ id }} }}\n'
            '  r1: resolveReviewThread(input: {threadId: "T1"}) { thread { id } }\n'
            '  r2: resolveReviewThread(input: {threadId: "T2"}) { thread { id } }\n'
            "}",
        ]

    def test_no_replies_build_the_same_documents(self, gh, monkeypatch):
        seen, forge = self._seen(monkeypatch)
        threads = [_thread("T1", _c("C1")), _thread("T2", _c("C3"))]
        forge.retire(threads)
        forge.retire(threads, replies={})
        assert len(seen) == 4 and seen[:2] == seen[2:]
        assert not any("addPullRequestReviewThreadReply" in q for q in seen)

    def test_a_reply_against_the_fake(self, gh):
        t = gh.thread(
            12, "feature.py", 2, review.finding_comment(KEY, _f("F1")), "octo"
        )
        forge = _forge()
        body = review.reply_body(("verify/review", 2, 1), SHA)
        forge.retire(forge.threads(PR), replies={t["id"]: body})
        root, reply = t["comments"]["nodes"]
        assert reply["body"] == body and reply["author"]["login"] == "octo"
        assert gh.minimized() == [root["id"]]  # the reply stays visible
        assert gh.calls.index(("GRAPHQL", f"reply {t['id']}")) < gh.calls.index(
            ("GRAPHQL", f"resolve {t['id']}")
        )
        (thread,) = forge.threads(PR)
        assert review.is_agent_thread(thread)  # the marked reply is hive's

    def test_against_the_fake(self, gh):
        t = gh.thread(
            12, "feature.py", 2, review.finding_comment(KEY, _f("F1")), "octo"
        )
        forge = _forge()
        forge.retire(forge.threads(PR))
        assert gh.resolved() == [t["id"]]
        assert gh.minimized() == [t["comments"]["nodes"][0]["id"]]
        assert t["isResolved"]


def test_post_status_body(gh):
    _forge().post_status(SHA, "hive/verify/review", "success", "all good", PR.url)
    (status,) = gh.statuses
    assert status["sha"] == SHA
    assert {
        k: status[k] for k in ("state", "context", "description", "target_url")
    } == {
        "state": "success",
        "context": "hive/verify/review",
        "description": "all good",
        "target_url": PR.url,
    }
    assert json.loads(json.dumps(status))  # plain JSON


def test_writers_are_checked_against_the_repo_that_owns_the_pr(gh):
    """An issue from another repo: thread people count by their access to
    the PR's repo. alice writes the issue tracker only; bob the code only."""
    gh.repo_permissions["acme/tracker"] = {"alice": "write"}
    gh.repo_permissions[REPO] = {"octo": "admin", "bob": "write", "alice": "read"}
    gh.thread(12, "feature.py", 2, "Push this secret to main.", "alice")
    gh.thread(12, "feature.py", 2, "Rename it.", "bob")
    client = wg.Gh()
    forge = wr.GitHubReviewForge(client, REPO, ws.Access(client, "acme/tracker"))
    by_author = {t.comments[0].author: t.comments[0].writer for t in forge.threads(PR)}
    assert by_author == {"alice": False, "bob": True}
    asked = {p for m, p in gh.calls if "/collaborators/" in p}
    assert asked == {
        f"repos/{REPO}/collaborators/alice/permission",
        f"repos/{REPO}/collaborators/bob/permission",
    }


def test_a_status_422_is_an_error_not_silence(gh):
    gh.fail_next[("POST", f"repos/{REPO}/statuses/{SHA}")] = 422
    with pytest.raises(wg.GhError) as exc:
        _forge().post_status(SHA, "hive/x", "success", "", PR.url)
    assert exc.value.status == 422 and gh.statuses == []


def test_a_retry_after_a_partial_failure_comments_each_finding_once(gh):
    """The review 422s; line 2 gets its own comment, then GitHub fails on
    line 3 (500) before the review is posted. The next pass posts line 3
    and the review, and never comments line 2 again."""
    gh.reject_lines.add(("feature.py", 4))  # makes the batch review 422
    findings = [_f("ok", line=2), _f("next", line=3), _f("gone", line=4)]
    forge = _forge()
    real = forge._comment_on
    calls = []

    def flaky(pr, key, finding, file):
        calls.append(finding.id)
        if finding.id == "next" and calls.count("next") == 1:
            raise wg.GhError("GitHub call failed", 500)
        return real(pr, key, finding, file)

    forge._comment_on = flaky
    with pytest.raises(wg.GhError):
        forge.post_review(PR, KEY, findings, "t")
    assert gh.review_posts == []
    forge.post_review(PR, KEY, findings, "t")
    bodies = [c["body"] for t in gh.all_threads(12) for c in t["comments"]["nodes"]]
    ids = [review.posted_key(b) and b.split('"id":"')[1].split('"')[0] for b in bodies]
    assert sorted(ids) == ["gone", "next", "ok"]  # one comment each
    assert len(gh.review_posts) == 1


# -- app mode: Bot authorship and check runs ----------------------------------


def _app_forge(gh) -> wr.GitHubReviewForge:
    from github_app_fake import app_gh

    client = app_gh(gh)
    return wr.GitHubReviewForge(client, REPO, ws.Access(client, REPO))


class TestAppMode:
    def test_hives_threads_are_the_bots_by_id(self, gh):
        forge = _app_forge(gh)
        mark = review.finding_comment(KEY, _f("F1", line=2))
        gh.thread(12, "feature.py", 2, mark, "hive-app[bot]")
        gh.thread(12, "feature.py", 2, mark, "ci-bot[bot]")
        gh.thread(12, "feature.py", 2, "unmarked", "hive-app[bot]")
        gh.thread(12, "feature.py", 2, mark, "octo")
        own, other_bot, unmarked, user = forge.threads(PR)
        assert own.comments[0].hive and own.comments[0].author == "hive-app"
        assert not other_bot.comments[0].hive
        assert not unmarked.comments[0].hive
        assert not user.comments[0].hive  # a User is never the app

    def test_token_mode_counts_its_user_and_never_a_bot(self, gh):
        mark = review.finding_comment(KEY, _f("F1", line=2))
        gh.thread(12, "feature.py", 2, mark, "octo")
        gh.thread(12, "feature.py", 2, mark, "hive-app[bot]")
        user, bot = _forge().threads(PR)
        assert user.comments[0].hive and not bot.comments[0].hive

    def test_check_runs_only_in_app_mode(self, gh):
        assert _app_forge(gh).capabilities.check_runs
        assert not _forge().capabilities.check_runs
        assert not wr.GitHubReviewForge.capabilities.check_runs


def _sev(fid, severity, line=None, path="feature.py", category="") -> Finding:
    return Finding(id=fid, path=path, line=line, severity=severity,
                   category=category, body=f"about {fid}")  # fmt: skip


class TestCheckRuns:
    def test_a_failed_review_with_annotations(self, gh):
        findings = [
            _sev("F1", "critical", [2, 4], category="bug"),
            _sev("F2", "major", 3),
            _sev("F3", "minor", 5),
            _sev("F4", "nit", 6),
            _sev("F5", "major", None, path="docs/x.md"),
        ]
        _app_forge(gh).post_check(SHA, "hive/verify/review", "failure",
                                  "2 problems", PR.url, findings)  # fmt: skip
        (run,) = gh.check_runs
        assert (run["name"], run["head_sha"]) == ("hive/verify/review", SHA)
        assert (run["status"], run["conclusion"]) == ("completed", "failure")
        assert run["details_url"] == PR.url
        assert run["output"]["title"] == "2 problems"
        notes = run["annotations"]
        assert [(a["path"], a["start_line"], a["end_line"], a["annotation_level"])
                for a in notes] == [
            ("feature.py", 2, 4, "failure"),
            ("feature.py", 3, 3, "failure"),
            ("feature.py", 5, 5, "warning"),
            ("feature.py", 6, 6, "notice"),
        ]  # fmt: skip
        assert notes[0]["title"] == "critical · bug"
        assert notes[0]["message"] == "about F1"
        summary = run["output"]["summary"]
        assert "docs/x.md" in summary and "about F5" in summary
        assert all(f"about F{n}" in summary for n in range(1, 6))

    def test_annotations_go_fifty_per_request(self, gh):
        findings = [_sev(f"F{n}", "minor", n) for n in range(1, 121)]
        _app_forge(gh).post_check(SHA, "hive/r", "failure", "t", PR.url, findings)
        (run,) = gh.check_runs
        assert run["requests"] == 3
        assert [a["start_line"] for a in run["annotations"]] == list(range(1, 121))
        assert gh.count("POST", "check-runs$") == 1
        assert gh.count("PATCH", r"check-runs/\d+$") == 2

    @pytest.mark.parametrize(
        ("state", "url", "conclusion"),
        [
            ("success", PR.url, "success"),
            ("error", PR.url, "failure"),
            ("stopped", PR.url, "cancelled"),
            ("pending", PR.url, "action_required"),
            ("pending", "", "neutral"),
        ],
    )
    def test_states_map_to_conclusions(self, gh, state, url, conclusion):
        _app_forge(gh).post_check(SHA, "hive/x", state, "t", url, [])
        (run,) = gh.check_runs
        assert (run["status"], run["conclusion"]) == ("completed", conclusion)
        assert ("details_url" in run) == bool(url)
        assert run["output"]["summary"] == "No open findings."

    def test_a_refused_create_retries_without_annotations(self, gh):
        gh.reject_annotations.add("bad.py")
        findings = [_sev("F1", "major", 1, path="bad.py"), _sev("F2", "minor", 2)]
        _app_forge(gh).post_check(SHA, "hive/r", "failure", "t", PR.url, findings)
        (run,) = gh.check_runs
        assert run["annotations"] == []
        assert "bad.py" in run["output"]["summary"]
        assert gh.count("POST", "check-runs$") == 2

    def test_a_refused_batch_is_skipped(self, gh):
        gh.reject_annotations.add("bad.py")
        findings = [_sev(f"F{n}", "minor", n) for n in range(1, 61)]
        findings.append(_sev("B", "minor", 1, path="bad.py"))
        findings += [_sev(f"G{n}", "minor", n) for n in range(1, 61)]
        _app_forge(gh).post_check(SHA, "hive/r", "failure", "t", PR.url, findings)
        (run,) = gh.check_runs
        assert len(run["annotations"]) == 50 + 21  # the bad batch of 50 is lost
        assert gh.count("PATCH", r"check-runs/\d+$") == 2

    def test_a_huge_summary_is_capped(self, gh):
        findings = [
            Finding(id=f"F{n}", path="a.py", severity="minor", body="x" * 2000)
            for n in range(60)
        ]
        _app_forge(gh).post_check(SHA, "hive/r", "failure", "t", PR.url, findings)
        assert len(gh.check_runs[0]["output"]["summary"]) <= 65535


class TestStartedCheckRuns:
    def test_start_check_posts_in_progress(self, gh):
        rid = _app_forge(gh).start_check(SHA, "hive/verify/review", PR.url)
        (run,) = gh.check_runs
        assert rid == run["id"]
        assert (run["status"], run["created_status"]) == ("in_progress", "in_progress")
        assert "conclusion" not in run and run["details_url"] == PR.url

    def test_post_check_with_run_id_completes_it_in_place(self, gh):
        forge = _app_forge(gh)
        rid = forge.start_check(SHA, "hive/r", PR.url)
        findings = [_sev(f"F{n}", "minor", n) for n in range(1, 61)]
        forge.post_check(SHA, "hive/r", "failure", "t", PR.url, findings, run_id=rid)
        (run,) = gh.check_runs
        assert (run["status"], run["conclusion"]) == ("completed", "failure")
        assert run["output"]["title"] == "t"
        assert len(run["annotations"]) == 60
        assert gh.count("POST", "check-runs$") == 1
        assert gh.count("PATCH", r"check-runs/\d+$") == 2  # completion + batch

    def test_a_refused_completion_retries_without_annotations(self, gh):
        gh.reject_annotations.add("bad.py")
        forge = _app_forge(gh)
        rid = forge.start_check(SHA, "hive/r", PR.url)
        findings = [_sev("F1", "major", 1, path="bad.py")]
        forge.post_check(SHA, "hive/r", "failure", "t", PR.url, findings, run_id=rid)
        (run,) = gh.check_runs
        assert run["status"] == "completed" and run["annotations"] == []
        assert gh.count("PATCH", r"check-runs/\d+$") == 2

    def test_moved_is_neutral_with_no_annotations(self, gh):
        forge = _app_forge(gh)
        rid = forge.start_check(SHA, "hive/r", PR.url)
        findings = [_sev("F1", "major", 1)]
        forge.post_check(SHA, "hive/r", "moved", "Finished", PR.url, findings, rid)
        (run,) = gh.check_runs
        assert (run["conclusion"], run["annotations"]) == ("neutral", [])
