"""Done when (ticket local:6): a full run against recorded GitHub responses
posts reviews, resolves hive's own threads, never resolves the user's, and
marks the PR ready only after the gate passes.

Real git (a worktree, commits, pushes to a bare `origin`); GitHub is
FakeGitHub behind `gh api`, its PR files computed from that origin. No
network, no real agent.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from gh_fake import install
from test_work_run import FakeAgent

from hive_cli.agents.runners import RUNNERS
from hive_cli.config import reset_settings
from hive_cli.services import work_run
from hive_cli.work import review

REF = "gh:acme/widgets#7"
WORKFLOW = """
description: reviews flow
steps:
  - {name: implement, agent: claude, prompt: "Do {{ ticket.title }}"}
  - {name: open, action: open_pr, title: "feat: {{ ticket.title }}"}
  - name: verify
    loop:
      max: 3
      fix: {resume: implement, prompt: "Fix it"}
    steps:
      - {name: review, agent: claude, prompt: "Review it"}
      - {name: gate, shell: "GATE"}
  - {name: ready, action: mark_pr_ready}
"""
ROUND_1 = [
    {"id": "F1", "path": "feature.py", "line": 1, "severity": "major",
     "category": "bug", "body": "This prints the wrong thing."},
    {"id": "F2", "path": "feature.py", "line": 40, "severity": "minor",
     "body": "Line 40 is not in the diff."},
    {"id": "F3", "path": "other.py", "line": 3, "severity": "minor",
     "body": "A file outside the PR."},
]  # fmt: skip


class ReviewingAgent(FakeAgent):
    """FakeAgent whose agent steps also report findings (per call number)."""

    def __init__(self, findings=None, on_call=None, **kw):
        super().__init__(**kw)
        self.findings = findings or {}
        self.on_call = on_call or {}

    def __call__(self, runner, argv, *, cwd, env, timeout, on_event, **kw):
        step = env["HIVE_WORK_STEP"]
        n = len([c for c in self.calls if c["step"] == step]) + 1
        if hook := self.on_call.get((step, n)):
            hook()
        if step == "@fix":
            (Path(cwd) / "threads.txt").write_text("done\n")
        result = super().__call__(
            runner, argv, cwd=cwd, env=env, timeout=timeout, on_event=on_event, **kw
        )
        found = self.findings.get(step)
        found = found(n) if callable(found) else found
        out = Path(env["HIVE_WORK_OUTBOX"])
        if found and out.is_file():
            import json

            note = json.loads(out.read_text())
            out.write_text(json.dumps({**note, "findings": found}))
        return result


@pytest.fixture
def repo(repo_with_origin, isolated_worktrees, monkeypatch):
    repo = repo_with_origin
    subprocess.run(["git", "config", "commit.gpgsign", "false"], cwd=repo, check=True)
    (repo / ".hive" / "workflows").mkdir(parents=True)
    monkeypatch.chdir(repo)
    return repo


def setup(repo: Path, gate: str, backend: str = "forge") -> None:
    wf = WORKFLOW.replace("GATE", gate)
    (repo / ".hive" / "workflows" / "t.yml").write_text(wf)
    (repo / ".hive.local.yml").write_text(
        f"work:\n  artifacts:\n    backend: {backend}\n"
        "  forge_reports:\n    reviews: true\n    checks: true\n"
    )
    reset_settings()


def origin_of(repo: Path) -> str:
    out = subprocess.run(["git", "remote", "get-url", "origin"], cwd=repo,
                         capture_output=True, text=True, check=True)  # fmt: skip
    return out.stdout.strip()


@pytest.fixture
def gh(monkeypatch, repo):
    fake = install(monkeypatch)
    fake.origin = origin_of(repo)
    return fake


def head(path: Path | str, ref: str = "HEAD") -> str:
    out = subprocess.run(["git", "-C", str(path), "rev-parse", ref],
                         capture_output=True, text=True, check=True)  # fmt: skip
    return out.stdout.strip()


def run(repo, agent, **kw):
    opts = work_run.Options(
        workflow="t", runners=RUNNERS, launch=agent, sleep=lambda s: None, **kw
    )
    return work_run.run(REF, repo, opts)


def contexts(gh, context: str) -> list[str]:
    return [s["state"] for s in gh.statuses if s["context"] == context]


def thread_of(gh, fid: str) -> dict:
    (t,) = [
        t
        for t in gh.all_threads(12)
        if f'"id":"{fid}"' in t["comments"]["nodes"][0]["body"]
    ]
    return t


def test_full_run_posts_reviews_resolves_its_own_threads_and_waits_for_the_gate(
    repo, gh
):
    setup(repo, "test -f fixed.txt")  # fails until the loop's fixer ran

    def people_comment():
        """Mid-run: alice opens a thread, replies to an agent thread, and
        the user (octo, hive's own account) opens an unmarked thread."""
        gh.thread(12, "feature.py", 1, "Please rename this.", "alice")
        gh.thread(12, "feature.py", 1, "Use a constant here.", "octo")
        gh.reply(thread_of(gh, "F2"), "Line 40 is fine as is.", "alice")

    agent = ReviewingAgent(
        findings={"verify/review": lambda n: ROUND_1 if n == 1 else []},
        on_call={("verify/review", 2): people_comment},
    )
    report = run(repo, agent)
    assert report.finished == "done"
    assert [c["step"] for c in agent.calls] == [
        "implement", "verify/review", "verify/fix", "verify/review",
    ]  # fmt: skip

    # Round 1: one COMMENT review; F1 on its line, F2 on the file, F3 in the body.
    (posted,) = gh.review_posts
    assert posted["event"] == "COMMENT"
    assert [(c["path"], c["line"]) for c in posted["comments"]] == [("feature.py", 1)]
    assert [c["path"] for c in gh.file_comments] == ["feature.py"]
    assert "`other.py:3` **minor** A file outside the PR." in posted["body"]
    assert review.posted_key(posted["body"]) == ("verify/review", 1, 1)

    # Round 2 passed with no findings: hive's round 1 thread is resolved and
    # its comment minimized; every thread a person touched stays open.
    f1 = thread_of(gh, "F1")
    assert gh.resolved() == [f1["id"]]
    assert gh.minimized() == [f1["comments"]["nodes"][0]["id"]]
    for t in gh.all_threads(12):
        if t is not f1:
            assert not t["isResolved"], t["comments"]["nodes"][0]["body"]

    # The fix commit was pushed before the round 2 statuses; they sit on it.
    worktree_head = head(report.worktree)
    assert head(gh.origin, "refs/heads/gh-7-add-greeting") == worktree_head
    gate = [s for s in gh.statuses if s["context"] == "hive/verify/gate"]
    assert [s["state"] for s in gate] == ["failure", "success"]
    assert gate[-1]["sha"] == worktree_head
    assert posted["commit_id"] == gate[0]["sha"]  # the head when round 1 posted
    assert contexts(gh, "hive/verify/review") == ["success", "success"]

    # Ready only after the passing gate's status.
    ready = gh.calls.index(("GRAPHQL", "markPullRequestReadyForReview"))
    assert ready > gate[-1]["at"]
    assert gh.pulls[0]["draft"] is False


def test_an_exhausted_loop_leaves_the_pr_draft_and_the_last_threads_open(repo, gh):
    setup(repo, "false")
    one = [ROUND_1[0]]
    agent = ReviewingAgent(findings={"verify/review": lambda n: one})
    report = run(repo, agent)
    assert report.finished == "needs-human"
    assert gh.count("GRAPHQL", "markPullRequestReadyForReview") == 0
    assert gh.pulls[0]["draft"] is True
    assert len(gh.review_posts) == 3  # one per round
    threads = gh.all_threads(12)
    assert [t["isResolved"] for t in threads] == [True, True, False]
    assert contexts(gh, "hive/verify/gate") == ["failure"] * 3


def test_a_rerun_posts_no_review_twice(repo, gh):
    """A new process posts no review again; it sets the same statuses on the
    same commit again (GitHub keeps the latest per context: harmless)."""
    setup(repo, "true")
    agent = ReviewingAgent(findings={"verify/review": [ROUND_1[0]]})
    assert run(repo, agent).finished == "done"
    calls, before = len(gh.calls), {_status(s) for s in gh.statuses}
    assert len(gh.review_posts) == 1
    assert run(repo, ReviewingAgent()).finished == "done"
    assert len(gh.review_posts) == 1
    assert not any(m == "POST" and "/reviews" in p for m, p in gh.calls[calls:])
    assert {_status(s) for s in gh.statuses} == before


def _status(s: dict) -> tuple[str, str, str]:
    return (s["sha"], s["context"], s["state"])


def test_a_rerun_after_a_commit_by_hand_neither_pushes_it_nor_marks_it(repo, gh):
    setup(repo, "true")
    report = run(repo, ReviewingAgent())
    assert report.finished == "done"
    pushed = head(gh.origin, "refs/heads/gh-7-add-greeting")
    (report.worktree / "mine.txt").write_text("by hand\n")
    subprocess.run(["git", "add", "mine.txt"], cwd=report.worktree, check=True)
    subprocess.run(["git", "commit", "-qm", "by hand"], cwd=report.worktree, check=True)
    mine = head(report.worktree)
    assert run(repo, ReviewingAgent()).finished == "done"
    assert head(gh.origin, "refs/heads/gh-7-add-greeting") == pushed
    assert not any(s["sha"] == mine for s in gh.statuses)
    gate = [s for s in gh.statuses if s["context"] == "hive/verify/gate"]
    assert gate and all(s["sha"] == pushed for s in gate)


def test_a_step_that_changed_nothing_puts_no_status_on_the_shared_base(repo, gh):
    """`plan` runs on main's commit and edits nothing: its result is about a
    commit every ticket based on main shares, so it gets no status there."""
    setup(repo, "true")
    wf = repo / ".hive" / "workflows" / "t.yml"
    wf.write_text(
        wf.read_text().replace(
            "steps:\n  - {name: implement",
            'steps:\n  - {name: plan, shell: "true"}\n  - {name: implement',
            1,
        )
    )
    base = head(gh.origin, "refs/heads/main")
    report = run(repo, ReviewingAgent())
    assert report.finished == "done"
    assert any(m.step == "plan" and m.tree == base for m in report.artifacts)
    assert not any(s["sha"] == base for s in gh.statuses)
    assert "hive/plan" not in {s["context"] for s in gh.statuses}
    assert "hive/verify/gate" in {s["context"] for s in gh.statuses}


def test_thread_replies_name_the_commit_before_resolving(repo, gh):
    setup(repo, "test -f fixed.txt")
    with (repo / ".hive.local.yml").open("a") as fh:
        fh.write("    thread_replies: true\n")
    reset_settings()
    agent = ReviewingAgent(
        findings={"verify/review": lambda n: ROUND_1 if n == 1 else []},
        on_call={
            ("verify/review", 2): lambda: gh.thread(12, "feature.py", 1, "Hm.", "alice")
        },
    )
    report = run(repo, agent)
    assert report.finished == "done"
    sha = head(report.worktree)[:12]
    ours = [thread_of(gh, "F1"), thread_of(gh, "F2")]
    for t in ours:
        root, reply = t["comments"]["nodes"]
        assert t["isResolved"]
        assert reply["author"]["login"] == "octo"
        assert reply["body"].startswith("<!-- hive:reply ")
        assert f"Reviewed again at `{sha}` (verify/review, round 2)" in reply["body"]
        assert not reply["isMinimized"] and root["isMinimized"]
        replied = gh.calls.index(("GRAPHQL", f"reply {t['id']}"))
        assert replied < gh.calls.index(("GRAPHQL", f"resolve {t['id']}"))
    (alice,) = [t for t in gh.all_threads(12) if t not in ours]
    assert len(alice["comments"]["nodes"]) == 1 and not alice["isResolved"]
    assert sorted(gh.replied()) == sorted(t["id"] for t in ours)
