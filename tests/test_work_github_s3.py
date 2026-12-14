"""The s3 artifact store with GitHub tickets, against FakeGitHub and FakeS3.

A GitHub ticket's artifacts live under `<prefix>/gh-<owner>--<repo>-<N>/`,
so they never share keys with `local:<N>`. Answers come from the issue's
reply comments, and a fresh pod (an empty run folder) reads the workflow a
run recorded from the bucket. No network, no boto3, no real agents.
"""

from __future__ import annotations

import os
import re
import shutil
import socket
import stat
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fake_s3 import FakeS3, use_s3
from gh_fake import install
from test_work_run import FakeAgent

from hive_cli.agents.runners import RUNNERS
from hive_cli.config import reset_settings
from hive_cli.core.errors import HiveError
from hive_cli.services import (
    work_commits,
    work_local,
    work_run,
    work_s3,
    work_sources,
)
from hive_cli.work import comments

STATES = Path(__file__).parent / "fixtures" / "work" / "states"
REPO = "acme/widgets"
CONFIG = """\
work:
  artifacts:
    backend: s3
    s3: {bucket: b, prefix: hive/}
  workflow_by_label:
    "wf:chat": ghchat
"""


@pytest.fixture
def repo(repo_with_origin, isolated_worktrees, monkeypatch):
    repo = repo_with_origin
    subprocess.run(["git", "config", "commit.gpgsign", "false"], cwd=repo, check=True)
    wf = repo / ".hive" / "workflows"
    wf.mkdir(parents=True)
    shutil.copy(STATES / "ghboard.yml", wf / "default.yml")
    shutil.copy(STATES / "ghchat.yml", wf / "ghchat.yml")
    monkeypatch.chdir(repo)
    monkeypatch.setattr(work_sources, "origin_repo", lambda main_repo: REPO)
    return repo


@pytest.fixture
def gh(monkeypatch):
    return install(monkeypatch)


@pytest.fixture
def s3(repo, monkeypatch):
    bucket = FakeS3()
    use_s3(repo, monkeypatch, bucket, CONFIG, ".hive.local.yml")
    return bucket


def _opts(agent, **kw):
    kw.setdefault("headless", True)
    kw.setdefault("sleep", lambda s: None)
    return work_run.Options(runners=RUNNERS, launch=agent, **kw)


def _run(repo, number: int, agent, **kw) -> work_run.RunReport:
    return work_run.run(f"gh:{REPO}#{number}", repo, _opts(agent, **kw))


def _ago(minutes: int) -> str:
    when = datetime.now(UTC).replace(microsecond=0) - timedelta(minutes=minutes)
    return when.isoformat().replace("+00:00", "Z")


def _claims(gh, number: int) -> list:
    out = []
    for body in gh.bodies(number):
        found = comments.read_marker(body)
        if found and found[0] == "claim" and found[1]:
            out.append(found[1])
    return out


def test_a_github_run_keeps_its_artifacts_in_the_bucket(repo, gh, s3):
    agent = FakeAgent()
    assert _run(repo, 7, agent).state == "review"
    keys = [k for k in s3.keys() if ".hive-probe" not in k]
    assert keys and all(k.startswith("hive/gh-acme--widgets-7/") for k in keys)
    assert "hive/gh-acme--widgets-7/planning@1/planning/1-1.md" in keys
    mirror = work_local.work_root(repo) / "runs" / "gh-acme--widgets-7"
    assert (mirror / "planning@1" / "planning" / "1-1.md").is_file()
    assert agent.calls
    for call in agent.calls:  # names only
        assert not [k for k in call["env"] if k.startswith("AWS_")]


def test_local_and_github_tickets_with_one_number_never_share_keys(repo, gh, s3):
    (repo / ".hive" / "workflows" / "t.yml").write_text(
        "steps:\n  - {name: implement, agent: claude, prompt: do it}\n"
    )
    root = work_local.work_root(repo)
    work_local.LocalTickets(root / "tickets").create("Local one", "Do it.")
    gh.add_issue(1, "GitHub one")
    assert work_run.run("local:1", repo, _opts(FakeAgent(), workflow="t")).finished
    assert _run(repo, 1, FakeAgent()).state == "review"
    local = {k for k in s3.keys() if k.startswith("hive/1/")}
    github = {k for k in s3.keys() if k.startswith("hive/gh-acme--widgets-1/")}
    assert local and github and not local & github


def test_answers_on_s3_come_from_the_issue(repo, gh, s3):
    gh.add_issue(8, "Pick a db")
    asked = _run(repo, 8, FakeAgent(verdicts={"planning": "ask"}))
    assert asked.waiting == ("planning",)
    store = work_sources.open_ticket(f"gh:{REPO}#8", repo).store(
        asked.worktree, asked.branch
    )[0]
    with pytest.raises(HiveError, match="reply to the question comment"):
        store.put_answer("planning@1/planning", 1, 1, "yes")
    assert store.runner_only_env == ("AWS_",)  # shell steps get no AWS_ names
    assert callable(store.check_mirror)
    gh.comment(8, "Use sqlite", "alice", created=_ago(10))
    agent = FakeAgent()
    assert _run(repo, 8, agent).state == "review"  # the reply was the answer
    assert [c["step"] for c in agent.calls] == ["planning"]


def test_a_fresh_pod_reads_the_recorded_workflow_from_the_bucket(repo, gh, s3):
    wf = repo / ".hive" / "workflows"
    (wf / "default.yml").write_text(
        "steps:\n  - {name: implement, agent: claude, prompt: do it}\n"
    )
    shutil.copy(STATES / "ghboard.yml", wf / "custom.yml")
    assert _run(repo, 7, FakeAgent(), workflow="custom").state == "review"
    shutil.rmtree(work_local.work_root(repo) / "runs" / "gh-acme--widgets-7")
    reset_settings()
    source = work_sources.github_backlog(repo)
    assert source.recorded_workflow(source.get("7")) == "custom"


def test_the_backlog_reads_only_new_objects_on_each_pass(repo, gh, s3):
    assert _run(repo, 7, FakeAgent()).state == "review"
    source = work_sources.github_backlog(repo)
    ticket = source.get("7")
    assert source.recorded_workflow(ticket) == "default"
    gets = sum(1 for op, _ in s3.calls if op == "get")
    source.refresh()  # the next pass
    assert source.recorded_workflow(ticket) == "default"
    assert sum(1 for op, _ in s3.calls if op == "get") == gets


def test_a_bucket_that_overwrites_is_refused_for_a_github_ticket(repo, gh, monkeypatch):
    use_s3(repo, monkeypatch, FakeS3("ignore"), CONFIG, ".hive.local.yml")
    agent = FakeAgent()
    with pytest.raises(HiveError, match="cannot hold hive work artifacts"):
        _run(repo, 7, agent)
    assert agent.calls == []
    assert _claims(gh, 7) == []
    assert "hive:in-progress" not in gh.labels(7)


def test_a_loop_on_a_bucket_that_overwrites_fails_before_claiming(
    repo, gh, monkeypatch
):
    from hive_cli.services import work_backlog

    use_s3(repo, monkeypatch, FakeS3("ignore"), CONFIG, ".hive.local.yml")
    gh.label(7, "hive:ready", "octo")
    agent = FakeAgent()
    with pytest.raises(HiveError, match="cannot hold hive work artifacts"):
        work_backlog.ticket_source("github", repo)  # before any search
    with pytest.raises(HiveError, match="cannot hold hive work artifacts"):
        work_backlog.run_loop(repo, 1, _opts(agent), source="github", poll=0)
    assert agent.calls == []
    assert _claims(gh, 7) == []
    assert "hive:in-progress" not in gh.labels(7)


class _Planner(FakeAgent):
    """Planning writes a tracked file, so its commit has to reach the next host."""

    def __call__(self, runner, argv, *, cwd, env, **kw):
        if env["HIVE_WORK_STEP"] == "planning":
            (Path(cwd) / "plan.md").write_text("the plan\n")
        return super().__call__(runner, argv, cwd=cwd, env=env, **kw)


def _clone(repo, tmp_path, host: str) -> Path:
    """Another host's clone of origin, as it is now."""
    origin = subprocess.run(
        ["git", "remote", "get-url", "origin"],
        cwd=repo, capture_output=True, text=True, check=True,
    ).stdout.strip()  # fmt: skip
    clone = tmp_path / host / "widgets"
    subprocess.run(["git", "clone", "-q", origin, str(clone)], check=True)
    for args in (
        ("config", "commit.gpgsign", "false"),
        ("config", "user.email", "pod@example.com"),
        ("config", "user.name", "Pod"),
    ):
        subprocess.run(["git", *args], cwd=clone, check=True)
    shutil.copytree(repo / ".hive", clone / ".hive")
    shutil.copy(repo / ".hive.local.yml", clone / ".hive.local.yml")
    return clone


def _become(clone, tmp_path, monkeypatch, host: str) -> Path:
    """Run as that host: its own work folder and hostname; the same GitHub
    and the same bucket."""
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / host / "data"))
    monkeypatch.setattr(work_s3, "probe_cache", lambda: clone / "probes.json")
    monkeypatch.setattr(socket, "gethostname", lambda: host)
    monkeypatch.chdir(clone)
    reset_settings()
    return clone


def _pod(repo, tmp_path, monkeypatch, host: str) -> Path:
    return _become(_clone(repo, tmp_path, host), tmp_path, monkeypatch, host)


def test_the_next_host_starts_from_the_commits_of_the_last(
    repo, gh, s3, tmp_path, monkeypatch
):
    monkeypatch.setattr(socket, "gethostname", lambda: "pod-a")
    first = _run(repo, 7, _Planner())
    assert first.state == "review"
    shown = subprocess.run(
        ["git", "show", f"origin/{first.branch}:plan.md"],
        cwd=repo, capture_output=True, text=True,
    )  # fmt: skip
    assert shown.stdout == "the plan\n"  # pushed before its result was stored
    clone = _pod(repo, tmp_path, monkeypatch, "pod-b")
    gh.label(7, "hive:development", "alice")
    agent = FakeAgent()
    second = _run(clone, 7, agent)
    assert [c["step"] for c in agent.calls] == ["implement"]
    assert (Path(agent.calls[0]["cwd"]) / "plan.md").read_text() == "the plan\n"
    assert second.state == "code-review"


def test_a_host_that_falls_behind_fast_forwards_its_worktree(
    repo, gh, s3, tmp_path, monkeypatch
):
    monkeypatch.setattr(socket, "gethostname", lambda: "pod-a")
    first = _run(repo, 7, _Planner())
    # pod-a's worktree and branch exist; pod-b adds a commit and pushes it.
    clone = _pod(repo, tmp_path, monkeypatch, "pod-b")
    gh.label(7, "hive:development", "alice")
    _run(clone, 7, FakeAgent())
    monkeypatch.setattr(socket, "gethostname", lambda: "pod-a")
    monkeypatch.chdir(repo)
    work_commits.sync_branch(repo, first.branch)
    assert (first.worktree / "feature.py").is_file()  # pod-b's implement


def test_an_answer_on_another_host_starts_a_new_session(
    repo, gh, s3, tmp_path, monkeypatch
):
    gh.add_issue(8, "Pick a db")
    monkeypatch.setattr(socket, "gethostname", lambda: "pod-a")
    asked = _run(repo, 8, FakeAgent(verdicts={"planning": "ask"}))
    assert asked.waiting == ("planning",)
    gh.comment(8, "Use sqlite", "alice", created=_ago(10))
    clone = _pod(repo, tmp_path, monkeypatch, "pod-b")
    agent = FakeAgent()
    assert _run(clone, 8, agent).state == "review"
    (call,) = agent.calls
    assert "sess-planning" not in call["argv"]  # pod-a's session is not here
    assert any("Use sqlite" in arg for arg in call["argv"])  # the answer is


def test_a_branch_that_went_two_ways_is_never_rewritten(repo, tmp_path):
    def git(cwd, *args):
        subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)

    git(repo, "branch", "feat")
    git(repo, "push", "-q", "origin", "feat")
    other = tmp_path / "other"
    origin = tmp_path / "origin.git"
    git(tmp_path, "clone", "-q", "-b", "feat", str(origin), str(other))
    git(other, "-c", "user.name=o", "-c", "user.email=o@x", "commit", "-q",
        "--allow-empty", "-m", "theirs")  # fmt: skip
    git(other, "push", "-q", "origin", "feat")
    git(repo, "checkout", "-q", "feat")
    git(repo, "commit", "-q", "--allow-empty", "-m", "ours")
    git(repo, "checkout", "-q", "main")
    before = subprocess.run(
        ["git", "rev-parse", "feat"], cwd=repo, capture_output=True, text=True
    ).stdout
    with pytest.raises(HiveError, match="commits here and on origin"):
        work_commits.sync_branch(repo, "feat")
    after = subprocess.run(
        ["git", "rev-parse", "feat"], cwd=repo, capture_output=True, text=True
    ).stdout
    assert after == before


def test_a_push_just_before_the_claim_is_not_missed(
    repo, gh, s3, tmp_path, monkeypatch
):
    from hive_cli.services import work_github_claims

    monkeypatch.setattr(socket, "gethostname", lambda: "pod-a")
    first = _run(repo, 7, _Planner())
    clone = _pod(repo, tmp_path, monkeypatch, "pod-b")
    gh.label(7, "hive:development", "alice")
    acquire = work_github_claims.GitHubClaims.acquire

    def late_push(self, *args, **kw):
        # pod-a pushes once more after pod-b opened the ticket, then lets go.
        (first.worktree / "late.md").write_text("late\n")
        for args_ in (("add", "late.md"), ("commit", "-q", "-m", "late")):
            subprocess.run(["git", *args_], cwd=first.worktree, check=True)
        subprocess.run(
            ["git", "push", "-q", "origin", first.branch],
            cwd=first.worktree, check=True,
        )  # fmt: skip
        monkeypatch.setattr(work_github_claims.GitHubClaims, "acquire", acquire)
        return acquire(self, *args, **kw)

    monkeypatch.setattr(work_github_claims.GitHubClaims, "acquire", late_push)
    agent = FakeAgent()
    assert _run(clone, 7, agent).state == "code-review"
    assert (Path(agent.calls[0]["cwd"]) / "late.md").is_file()


def test_an_earlier_visit_on_another_host_is_never_resumed(
    repo, gh, s3, tmp_path, monkeypatch
):
    monkeypatch.setattr(socket, "gethostname", lambda: "pod-a")
    _run(repo, 7, FakeAgent())
    gh.label(7, "hive:development", "alice")
    assert _run(repo, 7, FakeAgent()).state == "code-review"  # visit 1: pod-a
    clone = _pod(repo, tmp_path, monkeypatch, "pod-b")
    gh.label(7, "hive:development", "alice")  # back for a second visit
    agent = FakeAgent()
    _run(clone, 7, agent)
    implement = [c for c in agent.calls if c["step"] == "implement"]
    assert implement
    assert "sess-implement" not in implement[0]["argv"]  # pod-a's session


def test_a_stale_host_finds_the_branch_of_a_renamed_issue(
    repo, gh, s3, tmp_path, monkeypatch
):
    clone = _clone(repo, tmp_path, "pod-b")  # before pod-a pushes anything
    monkeypatch.setattr(socket, "gethostname", lambda: "pod-a")
    first = _run(repo, 7, _Planner())
    gh.issues[7]["title"] = "A brand new title"
    _become(clone, tmp_path, monkeypatch, "pod-b")
    gh.label(7, "hive:development", "alice")
    agent = FakeAgent()
    second = _run(clone, 7, agent)
    assert second.branch == first.branch  # found by the ticket's prefix
    assert (Path(agent.calls[0]["cwd"]) / "plan.md").is_file()


def test_a_change_in_the_worktree_is_never_reset_away(repo, tmp_path):
    from hive_cli.git import worktree_paths

    def git(cwd, *args) -> str:
        return subprocess.run(
            ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
        ).stdout

    git(repo, "branch", "feat")
    git(repo, "push", "-q", "origin", "feat")
    other = tmp_path / "other"
    git(tmp_path, "clone", "-q", "-b", "feat", str(tmp_path / "origin.git"), str(other))
    (other / "theirs.txt").write_text("theirs\n")
    git(other, "add", "theirs.txt")
    git(other, "-c", "user.name=o", "-c", "user.email=o@x", "commit", "-q", "-m", "t")
    git(other, "push", "-q", "origin", "feat")
    wt = worktree_paths.compute_worktree_path("feat", repo)
    git(repo, "worktree", "add", "-q", str(wt), "feat")
    # Staged, and differs from both HEAD and the working copy.
    (wt / "README.md").write_text("staged\n")
    git(wt, "add", "README.md")
    (wt / "README.md").write_text("# Test Repository\n")
    head = git(wt, "rev-parse", "HEAD")
    with pytest.raises(HiveError, match="uncommitted changes"):
        work_commits.sync_branch(repo, "feat")
    assert git(wt, "show", ":README.md") == "staged\n"
    assert git(wt, "rev-parse", "HEAD") == head


def test_a_branch_pushed_under_another_name_stops_the_run(repo):
    subprocess.run(["git", "branch", "gh-7-old-title"], cwd=repo, check=True)
    subprocess.run(
        ["git", "push", "-q", "origin", "gh-7-old-title"], cwd=repo, check=True
    )
    with pytest.raises(HiveError, match="work on gh-7-old-title, not gh-7-new"):
        work_commits.sync_branch(repo, "gh-7-new", "gh-7-")
    work_commits.sync_branch(repo, "gh-8-new", "gh-8-")  # nothing pushed: fine


def test_an_ignored_file_in_the_way_is_never_overwritten(repo, tmp_path):
    from hive_cli.git import worktree_paths

    def git(cwd, *args) -> str:
        return subprocess.run(
            ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
        ).stdout

    git(repo, "branch", "feat")
    git(repo, "push", "-q", "origin", "feat")
    other = tmp_path / "other"
    git(tmp_path, "clone", "-q", "-b", "feat", str(tmp_path / "origin.git"), str(other))
    (other / "env.local").write_text("tracked\n")
    git(other, "add", "env.local")
    git(other, "-c", "user.name=o", "-c", "user.email=o@x", "commit", "-q", "-m", "t")
    git(other, "push", "-q", "origin", "feat")
    wt = worktree_paths.compute_worktree_path("feat", repo)
    git(repo, "worktree", "add", "-q", str(wt), "feat")
    exclude = Path(git(wt, "rev-parse", "--git-path", "info/exclude").strip())
    exclude = exclude if exclude.is_absolute() else wt / exclude
    exclude.parent.mkdir(parents=True, exist_ok=True)
    exclude.write_text("env.local\n")
    (wt / "env.local").write_text("mine\n")  # ignored, so `status` is clean
    head = git(wt, "rev-parse", "HEAD")
    with pytest.raises(HiveError, match="adds env.local"):
        work_commits.sync_branch(repo, "feat")
    assert (wt / "env.local").read_text() == "mine\n"
    assert git(wt, "rev-parse", "HEAD") == head


def test_a_late_push_under_another_name_is_taken_on_the_next_run(
    repo, gh, s3, tmp_path, monkeypatch
):
    from hive_cli.services import work_github_claims

    gh.issues[7]["title"] = "alpha"  # this host's guess: gh-7-alpha
    other = tmp_path / "other"
    subprocess.run(
        ["git", "clone", "-q", str(tmp_path / "origin.git"), str(other)], check=True
    )
    acquire = work_github_claims.GitHubClaims.acquire

    def late_push(self, *args, **kw):
        # Another host publishes the ticket as gh-7-zulu, then lets go.
        (other / "zulu.md").write_text("zulu\n")
        subprocess.run(["git", "add", "zulu.md"], cwd=other, check=True)
        subprocess.run(
            ["git", "-c", "user.name=o", "-c", "user.email=o@x",
             "commit", "-q", "-m", "zulu"],
            cwd=other, check=True,
        )  # fmt: skip
        subprocess.run(
            ["git", "push", "-q", "origin", "HEAD:refs/heads/gh-7-zulu"],
            cwd=other, check=True,
        )  # fmt: skip
        monkeypatch.setattr(work_github_claims.GitHubClaims, "acquire", acquire)
        return acquire(self, *args, **kw)

    monkeypatch.setattr(work_github_claims.GitHubClaims, "acquire", late_push)
    with pytest.raises(HiveError, match="work on gh-7-zulu, not gh-7-alpha"):
        _run(repo, 7, FakeAgent())
    agent = FakeAgent()
    report = _run(repo, 7, agent)  # the retry: origin's branch wins
    assert report.branch == "gh-7-zulu"
    assert (Path(agent.calls[0]["cwd"]) / "zulu.md").is_file()


def _behind(repo, tmp_path, before: dict, after: dict, remove: list):
    """`feat` with `before` committed here, in a worktree; origin's `feat`
    one commit ahead, which removes `remove` and adds `after`."""
    from hive_cli.git import worktree_paths

    def git(cwd, *args) -> str:
        return subprocess.run(
            ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
        ).stdout

    def write(root, files):
        for name, text in files.items():
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            (root / name).write_text(text)

    write(repo, before)
    git(repo, "add", *before)
    git(repo, "commit", "-q", "-m", "before")
    git(repo, "branch", "feat")
    git(repo, "push", "-q", "origin", "feat")
    other = tmp_path / "other"
    git(tmp_path, "clone", "-q", "-b", "feat", str(tmp_path / "origin.git"), str(other))
    git(other, "rm", "-q", "-r", *remove)
    write(other, after)
    git(other, "add", *after)
    git(other, "-c", "user.name=o", "-c", "user.email=o@x", "commit", "-q", "-m", "a")
    git(other, "push", "-q", "origin", "feat")
    wt = worktree_paths.compute_worktree_path("feat", repo)
    git(repo, "worktree", "add", "-q", str(wt), "feat")
    return wt


def test_a_clean_file_that_becomes_a_folder_is_synced(repo, tmp_path):
    wt = _behind(repo, tmp_path, {"config": "old\n"},
                 {"config/default.yml": "new\n"}, ["config"])  # fmt: skip
    work_commits.sync_branch(repo, "feat")
    assert (wt / "config" / "default.yml").read_text() == "new\n"


def test_a_clean_folder_that_becomes_a_file_is_synced(repo, tmp_path):
    wt = _behind(repo, tmp_path, {"conf/a.yml": "old\n"},
                 {"conf": "new\n"}, ["conf"])  # fmt: skip
    work_commits.sync_branch(repo, "feat")
    assert (wt / "conf").read_text() == "new\n"


def test_an_ignored_file_in_a_folder_that_becomes_a_file_stops_the_sync(repo, tmp_path):
    wt = _behind(repo, tmp_path, {"conf/a.yml": "old\n"},
                 {"conf": "new\n"}, ["conf"])  # fmt: skip
    _ignore(repo, wt, "secret.env")
    (wt / "conf" / "secret.env").write_text("mine\n")
    _assert_ignored(wt, "conf/secret.env")
    with pytest.raises(HiveError, match="adds conf"):
        work_commits.sync_branch(repo, "feat")
    assert (wt / "conf" / "secret.env").read_text() == "mine\n"


def test_an_ignored_pipe_in_a_folder_that_becomes_a_file_stops_the_sync(repo, tmp_path):
    wt = _behind(repo, tmp_path, {"conf/old": "old\n"},
                 {"conf": "new\n"}, ["conf"])  # fmt: skip
    _ignore(repo, wt, "*.pipe")
    os.mkfifo(wt / "conf" / "worker.pipe")
    _assert_ignored(wt, "conf/worker.pipe")
    with pytest.raises(HiveError, match="adds conf"):
        work_commits.sync_branch(repo, "feat")
    assert stat.S_ISFIFO((wt / "conf" / "worker.pipe").lstat().st_mode)


def _ignore(repo, wt, pattern: str) -> None:
    exclude = repo / ".git" / "info" / "exclude"
    exclude.parent.mkdir(parents=True, exist_ok=True)
    with exclude.open("a") as f:
        f.write(f"{pattern}\n")


def _assert_ignored(wt, path: str) -> None:
    probe = subprocess.run(["git", "check-ignore", "-q", path], cwd=wt, check=False)
    assert probe.returncode == 0, f"{path} is not ignored"


def test_attach_names_the_host_of_a_session_recorded_elsewhere(
    repo, gh, s3, monkeypatch
):
    from hive_cli.services import work_control

    gh.add_issue(8, "Pick a db")
    asked = _run(repo, 8, FakeAgent(verdicts={"planning": "ask"}))
    assert asked.waiting == ("planning",)
    here = socket.gethostname()
    monkeypatch.setattr(socket, "gethostname", lambda: "laptop")  # not `here`
    with pytest.raises(HiveError, match=f"are on {re.escape(here)}") as info:
        work_control.attach(f"gh:{REPO}#8", repo)
    assert "attach on that machine" in info.value.hint


def test_attach_prefers_the_waiting_steps_host_over_an_older_local_session(
    repo, gh, s3, monkeypatch
):
    from hive_cli.services import work_control

    gh.add_issue(8, "Pick a db")
    monkeypatch.setattr(socket, "gethostname", lambda: "laptop")
    assert _run(repo, 8, FakeAgent()).state == "review"  # planning on laptop
    gh.label(8, "hive:development", "alice")
    monkeypatch.setattr(socket, "gethostname", lambda: "pod-1")
    asked = _run(repo, 8, FakeAgent(verdicts={"implement": "ask"}))
    assert asked.waiting == ("implement",)
    monkeypatch.setattr(socket, "gethostname", lambda: "laptop")
    with pytest.raises(HiveError, match="are on pod-1"):
        work_control.attach(f"gh:{REPO}#8", repo)
