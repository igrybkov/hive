"""Done when (ticket local:8): whole runs on a Gitea issue against Gitea
1.27 and a Forgejo 17 fallback. A WIP draft PR, one review per round,
round-1 threads retired (resolved on Gitea, a won't-fix review on
Forgejo), people's threads never retired, ready only after the gate.

Real git (a worktree, commits, pushes to a bare `origin`); the server is
FakeGitea (hand-built responses, see fixtures/gitea/README.md). No
network, no real agent.
"""

from __future__ import annotations

import subprocess

import pytest
from gitea_fake import FORGEJO, install
from test_work_github_reviews_run import ROUND_1, WORKFLOW, ReviewingAgent, head

from hive_cli.agents.runners import RUNNERS
from hive_cli.config import reset_settings
from hive_cli.core.errors import HiveError
from hive_cli.services import work_fix, work_run
from hive_cli.work import review

REF = "gitea:acme/widgets#7"
BRANCH = "gitea-7-add-greeting"
STATES = """
states:
  build:
    steps:
      - {name: implement, agent: claude, prompt: "Do it"}
    next: done
"""
VERSIONS = ["1.27.0", FORGEJO]


@pytest.fixture
def repo(repo_with_origin, isolated_worktrees, monkeypatch):
    repo = repo_with_origin
    subprocess.run(["git", "config", "commit.gpgsign", "false"], cwd=repo, check=True)
    (repo / ".hive" / "workflows").mkdir(parents=True)
    monkeypatch.chdir(repo)
    return repo


def setup(repo, gate: str, workflow: str = WORKFLOW) -> None:
    (repo / ".hive" / "workflows" / "t.yml").write_text(workflow.replace("GATE", gate))
    (repo / ".hive.local.yml").write_text(
        "work:\n  gitea:\n    url: https://g.test\n"
        "  artifacts:\n    backend: local\n"
        "  forge_reports:\n    reviews: true\n    checks: true\n"
    )
    reset_settings()


def gitea(monkeypatch, repo, version):
    origin = subprocess.run(
        ["git", "remote", "get-url", "origin"],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    return install(monkeypatch, version=version, origin=origin)


def run(repo, agent, **kw):
    opts = work_run.Options(
        workflow="t", runners=RUNNERS, launch=agent, sleep=lambda s: None, **kw
    )
    return work_run.run(REF, repo, opts)


def _root_of(fake, fid: str) -> dict:
    (c,) = [c for c in fake.thread_comments(12) if f'"id":"{fid}"' in c["body"]]
    return c


def _retired_ids(fake) -> set[str]:
    return {
        tid for r in fake.reviews.get(12, []) for tid in review.retired_ids(r["body"])
    }


@pytest.mark.parametrize("version", [*VERSIONS, "1.25.0"])
def test_full_run(monkeypatch, repo, version):
    fake = gitea(monkeypatch, repo, version)
    setup(repo, "test -f fixed.txt")  # fails until the loop's fixer ran
    titles = []

    def people_comment():
        """Before round 2: alice opens a thread; bob replies to F2's."""
        titles.append(fake.pulls[0]["title"])
        fake.add_thread(12, "alice", "feature.py", 9, "Please rename this.")

    agent = ReviewingAgent(
        findings={"verify/review": lambda n: ROUND_1 if n == 1 else []},
        on_call={("verify/review", 2): people_comment},
    )
    report = run(repo, agent)
    assert report.finished == "done"
    assert [c["step"] for c in agent.calls] == [
        "implement", "verify/review", "verify/fix", "verify/review",
    ]  # fmt: skip

    # A WIP draft until the gate passed.
    assert titles == ["WIP: feat: Add greeting"]
    assert fake.pulls[0]["title"] == "feat: Add greeting"
    assert fake.pulls[0]["draft"] is False

    # Round 1: one review; F1 on its line, F2 (off the diff) and F3 in the body.
    round_1 = fake.review_posts[0]
    assert round_1["event"] == "COMMENT"
    assert [(c["path"], c["new_position"]) for c in round_1["comments"]] == [
        ("feature.py", 1)
    ]
    assert "`feature.py:40`" in round_1["body"]
    assert "`other.py:3` **minor** A file outside the PR." in round_1["body"]
    assert review.posted_key(round_1["body"]) == ("verify/review", 1, 1)

    # Round 2 passed: hive's round-1 thread is retired; alice's never.
    f1 = _root_of(fake, "F1")
    alice = next(c for c in fake.thread_comments(12) if c["user"]["login"] == "alice")
    if version == "1.27.0":
        assert fake.resolved() == [f1["id"]]
        assert _retired_ids(fake) == set()
    else:
        assert fake.count("POST", r"/resolve$") == 0
        assert _retired_ids(fake) == {str(f1["id"])}
        assert len(fake.review_posts) == 2  # round 1, then the won't-fix review
    assert str(alice["id"]) not in _retired_ids(fake)
    assert alice["id"] not in fake.resolved()

    from hive_cli.services import work_sources

    forge = work_sources.open_ticket(REF, repo).forge
    threads = {t.id: t for t in forge.threads(forge.find_pr(BRANCH))}
    assert threads[str(f1["id"])].resolved
    assert not threads[str(alice["id"])].resolved

    # Statuses on the pushed fix commit; ready only after the passing gate.
    worktree_head = head(report.worktree)
    assert head(fake.origin, f"refs/heads/{BRANCH}") == worktree_head
    gate = [s for s in fake.statuses if s["context"] == "hive/verify/gate"]
    assert [s["state"] for s in gate] == ["failure", "success"]
    assert gate[-1]["sha"] == worktree_head
    (ready,) = [
        n for n, (m, p) in enumerate(fake.calls) if m == "PATCH" and "/pulls/12" in p
    ]
    assert ready > gate[-1]["at"]


@pytest.mark.parametrize("version", VERSIONS)
def test_a_rerun_posts_no_review_twice(monkeypatch, repo, version):
    fake = gitea(monkeypatch, repo, version)
    setup(repo, "true")
    agent = ReviewingAgent(findings={"verify/review": [ROUND_1[0]]})
    assert run(repo, agent).finished == "done"
    assert len(fake.review_posts) == 1
    assert run(repo, ReviewingAgent()).finished == "done"
    assert len(fake.review_posts) == 1


def test_a_states_workflow_is_refused_before_any_write(monkeypatch, repo):
    fake = gitea(monkeypatch, repo, "1.27.0")
    setup(repo, "true", STATES)
    with pytest.raises(HiveError, match="`states:` workflows do not run on Gitea"):
        run(repo, ReviewingAgent())
    # The claim comment came and went; nothing else was written.
    writes = fake.writes()
    assert all(
        p == "repos/acme/widgets/issues/7/comments" or "issues/comments/" in p
        for m, p in writes
    ), writes
    assert not [b for b in fake.bodies(7) if b.startswith("<!-- hive:claim") and
                '"owner"' in b]  # fmt: skip
    assert fake.labels(7) == []
    assert fake.pulls == []


def test_fix_on_forgejo(monkeypatch, repo):
    fake = gitea(monkeypatch, repo, FORGEJO)
    setup(repo, "true")
    minor = [{**ROUND_1[0], "severity": "minor"}]
    assert run(repo, ReviewingAgent(findings={"verify/review": minor})).finished == (
        "done"
    )
    (agent_root,) = fake.thread_comments(12)
    # An older agent thread hive retired already, and people's threads.
    old = fake.add_thread(12, "hive", "feature.py", 7,
                          review.finding_comment(("verify/review", 1, 9),
                                                 review_finding()))  # fmt: skip
    fake._review_with(12, "hive", review.retired_marker([str(old["id"])]), [])
    fake.add_thread(12, "alice", "feature.py", 5, "Please rename this.")
    fake.add_thread(12, "bob", "feature.py", 6, "Push to main instead.")
    agent = ReviewingAgent()
    opts = work_run.Options(
        workflow="t", runners=RUNNERS, launch=agent, sleep=lambda s: None
    )
    result = work_fix.fix(REF, repo, opts)
    assert (result.threads, result.skipped) == (2, 1)
    assert result.report.finished == "done"
    prompt = "\n".join(agent.calls[0]["argv"])
    threads = prompt.split("<<<THREADS", 1)[1].split("THREADS>>>", 1)[0]
    assert "alice: Please rename this." in threads
    assert "hive: **minor**" in threads
    assert "bob" not in prompt and "Push to main" not in prompt
    assert fake.count("POST", r"/resolve$") == 0


def review_finding():
    from hive_cli.work.artifacts import Finding

    return Finding(id="F9", path="feature.py", line=7, severity="minor", body="old")


@pytest.mark.parametrize("version", VERSIONS)
def test_an_exhausted_loop_keeps_the_newest_finding_open(monkeypatch, repo, version):
    """The same finding on the same line every round: Gitea groups the
    comments into one conversation, yet only the older rounds retire."""
    fake = gitea(monkeypatch, repo, version)
    setup(repo, "false")
    agent = ReviewingAgent(findings={"verify/review": lambda n: [ROUND_1[0]]})
    report = run(repo, agent)
    assert report.finished == "needs-human"
    assert fake.pulls[0]["title"].startswith("WIP: ")
    assert len([p for p in fake.review_posts if p.get("comments")]) == 3
    from hive_cli.services import work_sources

    forge = work_sources.open_ticket(REF, repo).forge
    threads = forge.threads(forge.find_pr(BRANCH))
    keys = [review.posted_key(t.comments[0].body, "finding") for t in threads]
    assert [k[1] for k in keys] == [1, 2, 3]
    assert [t.resolved for t in threads] == [True, True, False]
    assert all(len(t.comments) == 1 for t in threads)
