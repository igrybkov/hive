"""`hive work gh:owner/repo#N --headless` end to end, against a fake GitHub.

Real git: a worktree, the runner's commits, and a push to a local bare
`origin`. GitHub is FakeGitHub (gh_fake.py), behind `gh api`. No network.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from dataclasses import replace
from pathlib import Path

import pytest
from conftest import CycloptsTestRunner
from gh_fake import install
from test_work_run import FakeAgent

from hive_cli.agents.runners import RUNNERS
from hive_cli.app import app
from hive_cli.config import reset_settings
from hive_cli.core.errors import HiveError
from hive_cli.services import tickets as ticket_refs
from hive_cli.services import (
    work_github,
    work_github_claims,
    work_run,
    work_sources,
    workflows,
)
from hive_cli.work import comments

REF = "gh:acme/widgets#7"
WORKFLOW = """
description: forge flow
steps:
  - {name: implement, agent: claude, prompt: "Do {{ ticket.title }}"}
  - {name: open, action: open_pr, title: "feat: {{ ticket.title }}"}
  - {name: check, shell: "test -f feature.py && test {{ pr.number }} = 12"}
  - {name: ready, action: mark_pr_ready}
"""


@pytest.fixture
def repo(repo_with_origin, isolated_worktrees, monkeypatch):
    repo = repo_with_origin
    subprocess.run(["git", "config", "commit.gpgsign", "false"], cwd=repo, check=True)
    wf = repo / ".hive" / "workflows"
    wf.mkdir(parents=True)
    (wf / "t.yml").write_text(WORKFLOW)
    monkeypatch.chdir(repo)
    return repo


def _backend(repo: Path, backend: str) -> None:
    (repo / ".hive.local.yml").write_text(
        f"work:\n  artifacts:\n    backend: {backend}\n"
    )
    reset_settings()


@pytest.fixture
def gh(monkeypatch):
    return install(monkeypatch)


def _run(repo, agent, ref=REF):
    opts = work_run.Options(
        workflow="t", runners=RUNNERS, launch=agent, sleep=lambda s: None
    )
    return work_run.run(ref, repo, opts)


def _markers(gh, number: int, kind: str) -> list:
    out = []
    for body in gh.bodies(number):
        found = comments.read_marker(body)
        if found and found[0] == kind:
            out.append(found[1])
    return out


def test_forge_run_opens_a_draft_pr_then_marks_it_ready(repo, gh):
    _backend(repo, "forge")
    agent = FakeAgent()
    report = _run(repo, agent)
    assert (report.finished, report.branch) == ("done", "gh-7-add-greeting")
    assert report.ticket.ref == REF
    # The PR: opened as a draft from the pushed branch, then marked ready.
    (pull,) = gh.pulls
    assert pull["title"] == "feat: Add greeting"
    assert pull["body"] == "Closes https://github.com/acme/widgets/issues/7\n"
    assert pull["head"]["ref"] == "gh-7-add-greeting"
    assert pull["draft"] is False
    assert gh.count("GRAPHQL", "markPullRequestReadyForReview") == 1
    pushed = subprocess.run(
        ["git", "ls-remote", "origin", "gh-7-add-greeting"],
        cwd=repo,
        capture_output=True,
        text=True,
    )
    assert pushed.stdout.strip()
    # Artifacts: the ticket before the PR existed, the PR after.
    keys = lambda n: [d["key"][0] for d in _markers(gh, n, "artifact")]  # noqa: E731
    assert keys(7) == ["implement"]
    assert keys(pull["number"]) == ["open", "check", "ready"]
    # Once the PR existed, the run still saw implement: it ran once only.
    assert [c["step"] for c in agent.calls] == ["implement"]
    # Labels: hive's moved to done; the user's stayed.
    assert gh.labels(7) == ["bug", "hive:done"]
    # The claim was released; one status comment for the run.
    assert _markers(gh, 7, "claim") == [{}]
    (status,) = [b for b in gh.bodies(7) if b.startswith("<!-- hive:status")]
    assert "| ready | 1 | 1 | pass |" in status
    # Agents read the local mirror, which holds every artifact.
    mirror = report.worktree / work_sources.MIRROR
    assert (mirror / "implement" / "1-1.md").is_file()
    assert (mirror / "ready" / "1-1.md").is_file()
    status = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=report.worktree,
        capture_output=True,
        text=True,
    )
    assert status.stdout == ""  # the mirror is git-excluded


def test_pr_stays_draft_when_the_gate_fails(repo, gh):
    _backend(repo, "forge")
    wf = repo / ".hive" / "workflows" / "t.yml"
    wf.write_text(WORKFLOW.replace("test -f feature.py &&", "false &&"))
    report = _run(repo, FakeAgent())
    assert report.finished != "done"
    assert gh.pulls[0]["draft"] is True
    assert gh.count("GRAPHQL", "markPullRequestReadyForReview") == 0
    assert "ready" not in {m.step for m in report.artifacts}


def test_trimmed_comment_bodies_do_not_rerun_steps(repo, gh):
    _backend(repo, "forge")
    gh.mangle = lambda body: body.rstrip("\n")
    agent = FakeAgent()
    assert _run(repo, agent).finished == "done"
    assert [c["step"] for c in agent.calls] == ["implement"]


def test_unreadable_comments_stop_the_run_instead_of_looping(repo, gh):
    _backend(repo, "forge")
    gh.mangle = lambda body: body.replace("<!-- hive:artifact", "<!-- x")
    agent = FakeAgent()
    with pytest.raises(HiveError, match="cannot read them back"):
        _run(repo, agent)
    assert [c["step"] for c in agent.calls] == ["implement"]
    assert gh.labels(7)[-1] == "hive:ready"


def test_logs_stay_in_the_mirror(repo, gh):
    _backend(repo, "forge")
    report = _run(repo, FakeAgent())
    mirror = report.worktree / work_sources.MIRROR
    assert (mirror / "check" / "1-1.log").is_file()
    assert not any("<!-- hive:log" in b for b in gh.bodies(12))
    assert all(d.get("body_len", -1) == -1 for d in _markers(gh, 12, "artifact"))


def test_rerun_of_a_finished_forge_run_writes_nothing_new(repo, gh):
    _backend(repo, "forge")
    _run(repo, FakeAgent())
    artifacts = len(_markers(gh, 7, "artifact")) + len(_markers(gh, 12, "artifact"))
    agent = FakeAgent()
    report = _run(repo, agent)
    assert report.finished == "done" and agent.calls == []
    assert len(gh.pulls) == 1
    again = len(_markers(gh, 7, "artifact")) + len(_markers(gh, 12, "artifact"))
    assert again == artifacts


def test_crash_after_open_pr_reuses_the_pr(repo, gh, monkeypatch):
    """The PR exists but its artifact was never written: no second PR."""
    _backend(repo, "forge")
    real_put = work_github.ForgeStore.put

    def put(self, artifact, log=None):
        if artifact.meta.step == "open":
            raise KeyboardInterrupt  # stopped right after open_pr
        return real_put(self, artifact, log)

    monkeypatch.setattr(work_github.ForgeStore, "put", put)
    with pytest.raises(KeyboardInterrupt):
        _run(repo, FakeAgent())
    assert gh.labels(7) == ["bug", "hive:ready"]
    monkeypatch.setattr(work_github.ForgeStore, "put", real_put)
    report = _run(repo, FakeAgent())
    assert report.finished == "done" and len(gh.pulls) == 1
    (opened,) = [m for m in report.artifacts if m.step == "open"]
    assert opened.outcome == "pass"


def test_local_store_with_a_github_ticket(repo, gh):
    _backend(repo, "local")
    report = _run(repo, FakeAgent())
    assert report.finished == "done" and gh.pulls[0]["draft"] is False
    assert _markers(gh, 7, "artifact") == [] and _markers(gh, 12, "artifact") == []
    assert {m.step for m in report.artifacts} == {"implement", "open", "check", "ready"}


def test_claimed_ticket_blocks_a_second_runner(repo, gh):
    _backend(repo, "forge")
    claims = work_github_claims.GitHubClaims(work_github.Gh(), "acme/widgets", 7)
    claims.acquire("elsewhere:1:r0", "implement", 600)
    with pytest.raises(HiveError, match="claimed by elsewhere:1:r0"):
        _run(repo, FakeAgent())


def test_forge_store_needs_a_forge_ticket(repo, gh):
    _backend(repo, "forge")
    with pytest.raises(HiveError, match="needs a forge ticket"):
        _run(repo, FakeAgent(), ref="local:1")


def test_bare_number_needs_a_github_origin(repo, gh):
    with pytest.raises(HiveError, match="origin is not a GitHub repository"):
        _run(repo, FakeAgent(), ref="#7")


def test_cli_runs_a_github_ticket(repo, gh, monkeypatch):
    _backend(repo, "forge")
    monkeypatch.setattr(work_run.work_steps.headless, "run", FakeAgent())
    monkeypatch.setattr(work_run.work_checks, "startup_checks", lambda agents, env: [])
    result = CycloptsTestRunner().invoke(
        app, ["work", REF, "--workflow", "t", "--headless"]
    )
    assert result.exit_code == 0, result.output
    assert gh.pulls and gh.labels(7)[-1] == "hive:done"


def test_config_and_run_use_the_same_branch(repo, fake_gh):
    issue = {
        "number": 7,
        "title": "Add greeting",
        "state": "OPEN",
        "url": "https://github.com/acme/widgets/issues/7",
        "body": "Say hi.",
        "labels": [],
        "comments": [],
    }
    fake_gh.script(["gh", "issue", "view"], stdout=json.dumps(issue))
    preview = workflows.preview(REF, repo, "t")
    ticket = work_github.GitHubTickets._ticket(
        work_github.GitHubTickets(work_github.Gh(), "acme/widgets"),
        {"number": 7, "title": "Add greeting"},
    )
    branch = workflows.ticket_branch(preview.ticket, repo)
    assert branch == work_run.branch_for(ticket, repo) == "gh-7-add-greeting"
    assert ticket_refs.parse_ref(REF).repo == "acme/widgets"


def test_renamed_issue_keeps_its_branch_and_pr(repo, gh):
    _backend(repo, "forge")
    _run(repo, FakeAgent())
    gh.issues[7]["title"] = "Say hello to everyone"
    report = _run(repo, FakeAgent())
    assert report.branch == "gh-7-add-greeting"
    assert report.finished == "done" and len(gh.pulls) == 1


def test_an_issue_of_another_repo_gets_its_own_branch(repo, monkeypatch):
    monkeypatch.setattr(work_sources, "origin_repo", lambda root: "acme/widgets")
    same = work_sources.ticket_branch("github", REF, "7", "Add greeting", repo)
    other = work_sources.ticket_branch(
        "github", "gh:Other/Lib#7", "7", "Add greeting", repo
    )
    assert same == "gh-7-add-greeting"
    assert other == f"gh-{work_sources.repo_scope('other/lib')}-7-add-greeting"


def test_repo_encodings_never_collide():
    a, b = "foo-bar/baz", "foo/bar-baz"
    assert work_sources.repo_key(a) != work_sources.repo_key(b)
    assert work_sources.repo_key("Foo/Bar") == "foo--bar"
    prefixes = [
        f"gh-{work_sources.repo_scope(r)}-12-" for r in (a, b, "foo/bar-baz-12")
    ]
    assert not any(x != y and y.startswith(x) for x in prefixes for y in prefixes)


def test_ticket_ref_case_does_not_split_a_run(repo, gh):
    _backend(repo, "forge")
    first = _run(repo, FakeAgent(), ref="gh:Acme/Widgets#7")
    assert first.ticket.ref == REF and first.finished == "done"
    agent = FakeAgent()
    again = _run(repo, agent, ref=REF)
    assert again.finished == "done" and agent.calls == []
    assert len(gh.pulls) == 1


def test_switching_workflows_is_refused(repo, gh):
    _backend(repo, "forge")
    _run(repo, FakeAgent())
    wf = repo / ".hive" / "workflows"
    (wf / "t2.yml").write_text(WORKFLOW)
    opts = work_run.Options(
        workflow="t2", runners=RUNNERS, launch=FakeAgent(), sleep=lambda s: None
    )
    with pytest.raises(HiveError, match="results from workflow t, not t2"):
        work_run.run(REF, repo, opts)
    # Checked under the claim, before any write: labels stay, claim freed.
    assert gh.labels(7)[-1] == "hive:done"
    assert _markers(gh, 7, "claim") == [{}]


def _retake_fails(monkeypatch):
    """GitHub stays down after the lease ran out: it cannot be taken back."""

    def retake(self, claim, ttl):
        raise HiveError("could not take this ticket's claim back: HTTP 502")

    monkeypatch.setattr(work_github_claims.GitHubClaims, "retake", retake)


def test_a_lease_that_lapses_during_a_step_publishes_nothing(repo, gh, monkeypatch):
    """GitHub failed every renewal, so the last confirmed lease ran out
    while the step ran: the runner commits and posts nothing."""
    _backend(repo, "forge")

    def renew_fails(self, claim, ttl, **changes):
        return replace(claim, expires=time.time() - 1)  # kept, then lapsed

    monkeypatch.setattr(work_github_claims.GitHubClaims, "renew", renew_fails)
    _retake_fails(monkeypatch)
    with pytest.raises(HiveError, match="claim expired"):
        _run(repo, FakeAgent())
    assert _markers(gh, 7, "artifact") == []
    assert gh.labels(7)[-1] == "hive:in-progress"
    log = subprocess.run(
        ["git", "log", "--all", "--format=%s"], cwd=repo, capture_output=True, text=True
    )
    assert "implement: did implement" not in log.stdout


def test_a_lost_claim_commits_and_publishes_nothing(repo, gh):
    _backend(repo, "forge")

    class Hijacked(FakeAgent):
        def __call__(self, runner, argv, *, cwd, env, timeout, on_event, **kw):
            # Another runner takes the ticket while this step runs.
            (claim,) = [c for c in gh.comments[7] if "hive:claim" in c["body"]]
            claim["body"] = claim["body"].replace(env["HIVE_WORK_RUN"], "other-run")
            return super().__call__(
                runner, argv, cwd=cwd, env=env, timeout=timeout, on_event=on_event, **kw
            )

    with pytest.raises(HiveError, match="stopped: claim was taken over"):
        _run(repo, Hijacked())
    assert _markers(gh, 7, "artifact") == []
    assert gh.labels(7)[-1] == "hive:in-progress"  # the new holder's to change
    log = subprocess.run(
        ["git", "log", "--all", "--format=%s"], cwd=repo, capture_output=True, text=True
    )
    assert "implement: did implement" not in log.stdout


def test_label_failure_at_start_still_releases_the_claim(repo, gh):
    _backend(repo, "forge")
    gh.fail_next[("POST", "repos/acme/widgets/issues/7/labels")] = 500
    with pytest.raises(HiveError, match="HTTP 500"):
        _run(repo, FakeAgent())
    assert _markers(gh, 7, "claim") == [{}]


def test_final_label_is_written_before_the_claim_is_released(repo, gh):
    _backend(repo, "forge")
    _run(repo, FakeAgent())
    labels = [i for i, (m, p) in enumerate(gh.calls) if p.endswith("/labels")]
    patches = [i for i, (m, p) in enumerate(gh.calls) if m == "PATCH"]
    assert labels[-1] < patches[-1]  # the release is the last write
    assert _markers(gh, 7, "claim") == [{}]


@pytest.mark.parametrize("backend", ["local", "forge"])
def test_show_reads_a_github_runs_artifacts_on_this_machine(repo, gh, backend):
    """The local store's run folder, or the forge store's mirror in the
    ticket's worktree: no GitHub call."""
    _backend(repo, backend)
    _run(repo, FakeAgent())
    calls = len(gh.calls)
    runner = CycloptsTestRunner()
    for ref in (REF, "gh:Acme/Widgets#7"):
        result = runner.invoke(app, ["work", "show", ref])
        assert result.exit_code == 0, result.output
        assert "implement" in result.output
    assert len(gh.calls) == calls


def test_show_of_a_forge_run_without_a_worktree_here_reads_its_comments(repo, gh):
    """A fresh clone: no worktree, no mirror. The artifacts come from the
    issue's and the PR's comments, and GitHub is only read."""
    _backend(repo, "forge")
    _run(repo, FakeAgent())
    mirrors = list((Path(repo).parent / ".worktrees").rglob(".work/artifacts"))
    assert mirrors
    for mirror in mirrors:
        shutil.rmtree(mirror)
    writes = len([m for m, _ in gh.calls if m != "GET"])
    result = CycloptsTestRunner().invoke(app, ["work", "show", REF])
    assert result.exit_code == 0, result.output
    assert "implement" in result.output
    assert len([m for m, _ in gh.calls if m != "GET"]) == writes


def test_each_forge_read_gets_its_own_copy(repo, gh):
    """Two reads at once never delete each other's copy; a copy older
    than COPY_TTL goes."""
    _backend(repo, "forge")
    first = work_sources.run_dir_of(REF, repo)
    second = work_sources.run_dir_of(REF, repo)
    assert first != second and first.is_dir() and second.is_dir()
    old = time.time() - work_sources.COPY_TTL - 1
    os.utime(first, (old, old))
    work_sources.run_dir_of(REF, repo)
    assert not first.exists() and second.is_dir()


def test_show_of_a_fresh_forge_ticket_lists_nothing(repo, gh):
    _backend(repo, "forge")
    result = CycloptsTestRunner().invoke(app, ["work", "show", REF])
    assert result.exit_code == 0, result.output


def test_a_lease_that_lapses_before_the_final_label_leaves_it(repo, gh, monkeypatch):
    _backend(repo, "forge")
    real_renew = work_github_claims.GitHubClaims.renew

    def renew(self, claim, ttl, **changes):
        if changes:  # between batches: fine
            return real_renew(self, claim, ttl, **changes)
        return replace(claim, expires=time.time() - 1)  # the last one lapses

    monkeypatch.setattr(work_github_claims.GitHubClaims, "renew", renew)
    _retake_fails(monkeypatch)
    with pytest.raises(HiveError, match="claim expired"):
        _run(repo, FakeAgent())
    assert gh.labels(7)[-1] == "hive:in-progress"  # never relabelled late


def test_a_lapsed_lease_that_is_still_ours_is_taken_back(repo, gh, monkeypatch):
    """The machine slept past the lease and nobody took the ticket: the run
    takes its claim back and goes on (work_local.Heartbeat)."""
    _backend(repo, "forge")
    real_renew = work_github_claims.GitHubClaims.renew

    def renew(self, claim, ttl, **changes):
        if changes:
            return real_renew(self, claim, ttl, **changes)
        return replace(claim, expires=time.time() - 1)  # asleep past the lease

    monkeypatch.setattr(work_github_claims.GitHubClaims, "renew", renew)
    monkeypatch.setattr(work_github_claims, "READ_BACK_WAITS", (0.0, 0.0, 0.0))
    lines: list[str] = []
    opts = work_run.Options(
        workflow="t", runners=RUNNERS, launch=FakeAgent(), sleep=lambda s: None,
        progress=lines.append,
    )  # fmt: skip
    report = work_run.run(REF, repo, opts)
    assert report.finished == "done"
    assert any("took it back" in line for line in lines)


def test_status_shows_only_results_that_count(repo, gh, monkeypatch):
    _backend(repo, "forge")
    _run(repo, FakeAgent())
    posted: list[str] = []
    real = work_github.ForgeStore.put_status
    monkeypatch.setattr(
        work_github.ForgeStore,
        "put_status",
        lambda self, run_id, text: (posted.append(text), real(self, run_id, text)),
    )
    opts = work_run.Options(
        workflow="t",
        runners=RUNNERS,
        launch=FakeAgent(),
        sleep=lambda s: None,
        restart_from="open",
    )
    work_run.run(REF, repo, opts)
    first = posted[0]  # before the restarted steps ran again
    assert "| implement |" in first
    assert "| ready |" not in first and "| check |" not in first


def test_watch_polls_a_forge_run_from_a_clone_without_its_worktree(repo, gh):
    """`hive work watch` on another clone: no worktree, no mirror. The
    snapshot reads the issue's and the PR's comments, read only."""
    from hive_cli.services import work_watch

    _backend(repo, "forge")
    _run(repo, FakeAgent())
    shutil.rmtree(Path(repo).parent / ".worktrees")
    subprocess.run(["git", "worktree", "prune"], cwd=repo, check=True)
    writes = len([m for m, _ in gh.calls if m != "GET"])
    ref, snap = work_watch.snapshot(REF, repo)
    assert ref == REF
    steps = {m.step: m.outcome for m in snap.metas}
    assert steps["implement"] == "pass" and steps["ready"] == "pass"
    assert len([m for m, _ in gh.calls if m != "GET"]) == writes
