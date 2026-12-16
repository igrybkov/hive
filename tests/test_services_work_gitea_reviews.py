"""Gitea's review side: findings as one PR review, threads built from
every review, version-aware retire (resolve on Gitea 1.26+, a won't-fix
review on Forgejo 17 and older Gitea), commit statuses.

FakeGitea stands in for the server (no network); the PR's diff, head and
commits come from a real bare origin.
"""

from __future__ import annotations

import subprocess

import pytest
from gitea_fake import FORGEJO, install

from hive_cli.services import work_gitea, work_gitea_reviews, work_github_states
from hive_cli.services.work_gitea_api import GiteaApi
from hive_cli.work import comments, review
from hive_cli.work.artifacts import Finding
from hive_cli.work.ports import ForgeApiError

REPO = "acme/widgets"
BRANCH = "gitea-7-add-greeting"
KEY = ("verify/review", 1, 1)
NEWER = ("verify/review", 2, 1)


def finding(fid, path="feature.py", line=1, body="bad") -> Finding:
    return Finding(id=fid, path=path, line=line, severity="major", body=body)


@pytest.fixture
def repo(repo_with_origin):
    subprocess.run(["git", "config", "commit.gpgsign", "false"],
                   cwd=repo_with_origin, check=True)  # fmt: skip
    return repo_with_origin


def setup(monkeypatch, repo, version="1.27.0"):
    origin = subprocess.run(
        ["git", "remote", "get-url", "origin"],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    fake = install(monkeypatch, version=version, origin=origin)
    subprocess.run(["git", "checkout", "-qb", BRANCH], cwd=repo, check=True)
    (repo / "feature.py").write_text("".join(f"line {n}\n" for n in range(1, 6)))
    subprocess.run(["git", "add", "feature.py"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "feat"], cwd=repo, check=True)
    api = GiteaApi("https://g.test", "dummy-token")
    access = work_github_states.Access(api, REPO, work_gitea.GITEA_WRITE)
    forge = work_gitea_reviews.GiteaReviewForge(api, REPO, access)
    forge.push(repo, BRANCH)
    pr = forge.open_pr(BRANCH, "main", "feat: x", "", True)
    return fake, forge, pr


@pytest.fixture
def gitea(monkeypatch, repo):
    return setup(monkeypatch, repo)


class TestPostReview:
    def test_one_comment_review(self, gitea):
        fake, forge, pr = gitea
        forge.post_review(
            pr, KEY,
            [finding("F1", line=2), finding("F2", line=40),
             finding("F3", path="other.py", line=3)],
            "Review: 3 findings",
        )  # fmt: skip
        (posted,) = fake.review_posts
        assert posted["event"] == "COMMENT"
        assert posted["commit_id"] == pr.head_sha
        (line,) = posted["comments"]
        assert line["path"] == "feature.py"
        assert line["new_position"] == 2
        assert "line" not in line and "side" not in line
        assert review.posted_key(line["body"], "finding") == KEY
        assert review.posted_key(posted["body"], "review") == KEY
        assert "`feature.py:40`" in posted["body"]
        assert "`other.py:3`" in posted["body"]

    def test_a_span_comments_its_last_line(self, gitea):
        fake, forge, pr = gitea
        forge.post_review(pr, KEY, [finding("F1", line=[2, 4])], "t")
        assert fake.review_posts[0]["comments"][0]["new_position"] == 4

    def test_a_refused_review_goes_again_with_everything_in_the_body(self, gitea):
        fake, forge, pr = gitea
        fake.reject_reviews = 1
        forge.post_review(pr, KEY, [finding("F1", line=2)], "t")
        (posted,) = fake.review_posts
        assert "comments" not in posted or not posted["comments"]
        assert "`feature.py:2`" in posted["body"]
        assert fake.count("POST", r"/reviews$") == 2

    def test_a_server_error_is_not_retried(self, gitea):
        fake, forge, pr = gitea
        fake.fail_next[("POST", f"repos/{REPO}/pulls/{pr.number}/reviews")] = 500
        with pytest.raises(ForgeApiError):
            forge.post_review(pr, KEY, [finding("F1", line=2)], "t")
        assert fake.count("POST", r"/reviews$") == 1

    def test_review_keys_counts_hives_marked_reviews_only(self, gitea):
        fake, forge, pr = gitea
        forge.post_review(pr, KEY, [finding("F1")], "t")
        body = comments.marker("review", {"key": list(NEWER)}) + "\nfake"
        fake._review_with(pr.number, "alice", body, [])
        fake._review_with(pr.number, "hive", "no marker", [])
        assert forge.review_keys(pr) == {KEY}


class TestThreads:
    def test_comments_on_one_line_are_one_thread(self, gitea):
        fake, forge, pr = gitea
        forge.post_review(pr, KEY, [finding("F1", line=2), finding("F2", line=3)], "t")
        root = fake.thread_comments(pr.number)[0]
        fake.reply(pr.number, root, "alice", "Not sure about this.")
        threads = forge.threads(pr)
        assert [len(t.comments) for t in threads] == [2, 1]
        first = threads[0]
        assert first.id == str(root["id"])
        assert first.path == "feature.py"
        assert first.line == 2
        assert not first.resolved
        assert not first.outdated
        assert [c.author for c in first.comments] == ["hive", "alice"]

    def test_who_is_who(self, gitea):
        fake, forge, pr = gitea
        for who in ("alice", "bob", "owner", "ci-bot", "hive"):
            fake.add_thread(pr.number, who, "feature.py", 1 + len(who) % 5, who)
        forge.post_review(pr, KEY, [finding("F1", line=5)], "t")
        flags = {
            c.author + ("+marker" if c.hive else ""): (c.hive, c.writer)
            for t in forge.threads(pr)
            for c in t.comments
        }
        assert flags == {
            "alice": (False, True),
            "bob": (False, False),
            "owner": (False, True),
            "ci-bot": (False, False),
            "hive": (False, True),  # hive's account, unmarked: the user's own
            "hive+marker": (True, False),
        }

    def test_a_resolver_means_resolved(self, gitea):
        fake, forge, pr = gitea
        root = fake.add_thread(pr.number, "alice", "feature.py", 1, "hm")
        root["resolver"] = {"id": 2, "login": "alice", "type": "User"}
        assert forge.threads(pr)[0].resolved

    def test_hives_retired_review_resolves_until_someone_replies(self, gitea):
        fake, forge, pr = gitea
        forge.post_review(pr, KEY, [finding("F1", line=2)], "t")
        root = fake.thread_comments(pr.number)[0]
        body = review.retired_marker([str(root["id"])]) + "\nWon't fix"
        fake._review_with(pr.number, "hive", body, [])
        assert forge.threads(pr)[0].resolved
        fake.reply(pr.number, root, "alice", "Please keep this open.")
        assert not forge.threads(pr)[0].resolved

    def test_someone_elses_retired_marker_does_nothing(self, gitea):
        fake, forge, pr = gitea
        forge.post_review(pr, KEY, [finding("F1", line=2)], "t")
        root = fake.thread_comments(pr.number)[0]
        body = review.retired_marker([str(root["id"])])
        fake._review_with(pr.number, "alice", body, [])
        assert not forge.threads(pr)[0].resolved


def _round_1_threads(fake, forge, pr):
    forge.post_review(pr, KEY, [finding("F1", line=2), finding("F2", line=3)], "t")
    threads = forge.threads(pr)
    return review.superseded(threads, {"verify/review": NEWER})


class TestRetire:
    def test_gitea_1_27_resolves_each_thread(self, gitea):
        fake, forge, pr = gitea
        old = _round_1_threads(fake, forge, pr)
        assert len(old) == 2
        forge.retire(old[:1])
        forge.retire(old[1:])
        assert fake.resolved() == [int(t.id) for t in old]
        assert fake.count("GET", r"^version$") == 1
        assert len(fake.review_posts) == 1  # round 1's only
        assert all(t.resolved for t in forge.threads(pr))

    def test_replies_are_ignored(self, gitea):
        fake, forge, pr = gitea
        old = _round_1_threads(fake, forge, pr)
        n = len(fake.calls)
        forge.retire(old, replies={t.id: "why" for t in old})
        calls = fake.calls[n:]
        assert fake.resolved() == [int(t.id) for t in old]
        assert not any("why" in str(c) for c in calls)

    @pytest.mark.parametrize("version", ["1.25.0", FORGEJO])
    def test_no_resolve_posts_one_wont_fix_review(self, monkeypatch, repo, version):
        fake, forge, pr = setup(monkeypatch, repo, version)
        old = _round_1_threads(fake, forge, pr)
        forge.retire(old)
        assert fake.count("POST", r"/resolve$") == 0
        assert len(fake.review_posts) == 2
        retired = fake.review_posts[-1]
        assert retired["event"] == "COMMENT"
        assert not retired.get("comments")
        assert review.retired_ids(retired["body"]) == {t.id for t in old}
        assert "Won't fix" in retired["body"]
        threads = forge.threads(pr)
        assert all(t.resolved for t in threads)
        # A retired thread is never retired again.
        assert review.superseded(threads, {"verify/review": NEWER}) == []

    def test_a_live_finding_on_the_same_line_keeps_the_root_open(self, gitea):
        """Gitea resolves a whole conversation from its first comment: while
        round 2's finding on that line is open, round 1 is retired by marker."""
        fake, forge, pr = gitea
        forge.post_review(pr, KEY, [finding("F1", line=2)], "t")
        forge.post_review(pr, NEWER, [finding("F1", line=2)], "t")
        old = review.superseded(forge.threads(pr), {"verify/review": NEWER})
        root = fake.thread_comments(pr.number)[0]
        assert [t.id for t in old] == [str(root["id"])]
        forge.retire(old)
        assert fake.resolved() == []
        assert review.retired_ids(fake.review_posts[-1]["body"]) == {old[0].id}
        assert not root.get("resolver")
        assert [t.resolved for t in forge.threads(pr)] == [True, False]

    def test_the_root_is_resolved_once_nothing_in_it_stays_open(self, gitea):
        fake, forge, pr = gitea
        forge.post_review(pr, KEY, [finding("F1", line=2)], "t")
        forge.post_review(pr, NEWER, [finding("F1", line=2)], "t")
        newest = {"verify/review": ("verify/review", 3, 1)}  # round 3 passed
        old = review.superseded(forge.threads(pr), newest)
        root, later = fake.thread_comments(pr.number)
        assert [t.id for t in old] == [str(root["id"]), str(later["id"])]
        forge.retire(old)
        assert fake.resolved() == [root["id"]]  # never a non-root id
        assert review.retired_ids(fake.review_posts[-1]["body"]) == {str(later["id"])}
        assert all(t.resolved for t in forge.threads(pr))

    def test_retiring_the_last_open_part_resolves_the_root(self, gitea):
        fake, forge, pr = gitea
        forge.post_review(pr, KEY, [finding("F1", line=2)], "t")
        forge.post_review(pr, NEWER, [finding("F1", line=2)], "t")
        forge.retire(review.superseded(forge.threads(pr), {"verify/review": NEWER}))
        newest = {"verify/review": ("verify/review", 3, 1)}
        old = review.superseded(forge.threads(pr), newest)
        root, later = fake.thread_comments(pr.number)
        assert [t.id for t in old] == [str(later["id"])]
        forge.retire(old)
        assert fake.resolved() == [root["id"]]
        assert all(t.resolved for t in forge.threads(pr))

    def test_a_failed_resolve_marks_nothing_so_the_next_pass_retries(self, gitea):
        fake, forge, pr = gitea
        forge.post_review(pr, KEY, [finding("F1", line=2)], "t")
        forge.post_review(pr, NEWER, [finding("F1", line=2)], "t")
        forge.retire(review.superseded(forge.threads(pr), {"verify/review": NEWER}))
        posts = len(fake.review_posts)
        root, later = fake.thread_comments(pr.number)
        newest = {"verify/review": ("verify/review", 3, 1)}
        resolve = f"repos/{REPO}/pulls/comments/{root['id']}/resolve"
        fake.fail_next[("POST", resolve)] = 500
        with pytest.raises(ForgeApiError):
            forge.retire(review.superseded(forge.threads(pr), newest))
        assert len(fake.review_posts) == posts  # round 2 not marked
        again = review.superseded(forge.threads(pr), newest)
        assert [t.id for t in again] == [str(later["id"])]
        forge.retire(again)
        assert root.get("resolver")
        assert all(t.resolved for t in forge.threads(pr))

    def test_nothing_to_retire_asks_nothing(self, gitea):
        fake, forge, pr = gitea
        before = len(fake.calls)
        forge.retire([])
        assert fake.calls[before:] == []


class TestStatusesAndCommits:
    def test_post_status(self, gitea):
        fake, forge, pr = gitea
        forge.post_status(pr.head_sha, "hive/verify/gate", "failure", "nope", "u")
        (s,) = fake.statuses
        assert s == {"state": "failure", "context": "hive/verify/gate",
                     "description": "nope", "target_url": "u",
                     "sha": pr.head_sha, "at": s["at"]}  # fmt: skip

    def test_pr_commits(self, gitea, repo):
        fake, forge, pr = gitea
        head = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=repo,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        assert forge.pr_commits(pr) == {head}


def test_capabilities():
    caps = work_gitea_reviews.GiteaReviewForge.capabilities
    assert caps.line_comments and caps.thread_resolve and caps.commit_statuses
    assert not caps.check_runs


class TestPure:
    def c(self, cid, path="a.py", pos=1, orig=0, at="2026-12-14T10:00:00Z", **kw):
        return {"id": cid, "path": path, "position": pos, "original_position": orig,
                "created_at": at, "user": {"id": 2}, **kw}  # fmt: skip

    def test_conversations(self):
        groups = work_gitea_reviews.conversations(
            [self.c(5), self.c(3), self.c(4, pos=2), self.c(6, orig=1, pos=0)]
        )
        assert [[c["id"] for c in g] for g in groups] == [[3, 5], [4], [6]]

    def test_retired_since_keeps_hives_newest(self):
        reviews = [
            {"id": 1, "user": {"id": 1}, "submitted_at": "2026-12-14T10:00:01Z",
             "body": review.retired_marker(["3"])},
            {"id": 2, "user": {"id": 1}, "submitted_at": "2026-12-14T10:00:05Z",
             "body": review.retired_marker(["3", "4"])},
            {"id": 3, "user": {"id": 2}, "submitted_at": "2026-12-14T10:00:09Z",
             "body": review.retired_marker(["9"])},
        ]  # fmt: skip
        assert work_gitea_reviews.retired_since(reviews, 1) == {
            "3": "2026-12-14T10:00:05Z",
            "4": "2026-12-14T10:00:05Z",
        }

    def test_is_resolved(self):
        group = [self.c(3, at="2026-12-14T10:00:00Z")]
        assert not work_gitea_reviews.is_resolved(group, {})
        assert work_gitea_reviews.is_resolved(group, {"3": "2026-12-14T10:00:01Z"})
        later = [*group, self.c(4, at="2026-12-14T11:00:00+01:00")]
        assert work_gitea_reviews.is_resolved(later, {"3": "2026-12-14T10:00:01Z"})
        later = [*group, self.c(4, at="2026-12-14T10:00:02Z")]
        assert not work_gitea_reviews.is_resolved(later, {"3": "2026-12-14T10:00:01Z"})
        resolved = [self.c(3, resolver={"id": 2})]
        assert work_gitea_reviews.is_resolved(resolved, {})


class TestSegments:
    def c(self, cid, user=1, key=None, body="text"):
        if key is not None:
            body = review.finding_comment(key, finding("F1"))
        return {"id": cid, "user": {"id": user}, "body": body}

    def split(self, *items):
        parts = work_gitea_reviews.segments(list(items), 1)
        return [[c["id"] for c in p] for p in parts]

    def test_each_rounds_finding_starts_a_thread(self):
        assert self.split(self.c(1, key=KEY), self.c(2, key=NEWER)) == [[1], [2]]

    def test_replies_stay_with_the_thread_they_follow(self):
        got = self.split(
            self.c(1, key=KEY), self.c(2, user=2), self.c(3, key=NEWER),
            self.c(4, user=2),
        )  # fmt: skip
        assert got == [[1, 2], [3, 4]]

    def test_the_same_result_again_stays_in_its_thread(self):
        assert self.split(self.c(1, key=KEY), self.c(2, key=KEY)) == [[1, 2]]

    def test_someone_elses_marker_starts_nothing(self):
        assert self.split(self.c(1, key=KEY), self.c(2, user=2, key=NEWER)) == [[1, 2]]

    def test_hives_finding_after_a_persons_comment_is_its_own_thread(self):
        assert self.split(self.c(1, user=2), self.c(2, key=KEY)) == [[1], [2]]


def test_a_person_resolving_the_conversation_resolves_every_thread(gitea):
    fake, forge, pr = gitea
    forge.post_review(pr, KEY, [finding("F1", line=2)], "t")
    forge.post_review(pr, NEWER, [finding("F1", line=2)], "t")
    root = fake.thread_comments(pr.number)[0]
    assert [t.resolved for t in forge.threads(pr)] == [False, False]
    root["resolver"] = {"id": 2, "login": "alice", "type": "User"}
    assert [t.resolved for t in forge.threads(pr)] == [True, True]
    root["resolver"] = {"id": 1, "login": "hive", "type": "User"}  # hive's resolve
    assert [t.resolved for t in forge.threads(pr)] == [True, False]
