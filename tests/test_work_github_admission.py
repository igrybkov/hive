"""`--source github` with the admission lease on the s3 store, and a loop
drained by SIGTERM (what its first SIGTERM does: set the loop's stop),
against FakeGitHub and FakeS3. No network, no boto3, no real agents."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest
from fake_s3 import FakeS3, use_s3
from gh_fake import install

from hive_cli.agents.runner import StepResult
from hive_cli.agents.runners import RUNNERS
from hive_cli.config import reset_settings
from hive_cli.core.cancel import Cancel
from hive_cli.services import work_backlog, work_run, work_s3, work_sources

STATES = Path(__file__).parent / "fixtures" / "work" / "states"
REPO = "acme/widgets"
LEASE = "hive/.hive-admission/acme--widgets.json"
S3 = "work:\n  artifacts:\n    backend: s3\n    s3: {bucket: b, prefix: hive/}\n"


@pytest.fixture
def repo(repo_with_origin, isolated_worktrees, monkeypatch):
    repo = repo_with_origin
    subprocess.run(["git", "config", "commit.gpgsign", "false"], cwd=repo, check=True)
    wf = repo / ".hive" / "workflows"
    wf.mkdir(parents=True)
    shutil.copy(STATES / "ghboard.yml", wf / "default.yml")
    (repo / ".hive.local.yml").write_text("work:\n  artifacts:\n    backend: local\n")
    reset_settings()
    monkeypatch.chdir(repo)
    monkeypatch.setattr(work_sources, "origin_repo", lambda main_repo: REPO)
    return repo


@pytest.fixture
def gh(monkeypatch):
    return install(monkeypatch)


def _s3(repo, monkeypatch, **kw) -> FakeS3:
    bucket = FakeS3(**kw)
    use_s3(repo, monkeypatch, bucket, S3, ".hive.local.yml")
    return bucket


def test_the_s3_backend_gives_the_github_backlog_a_lazy_lock(repo, gh, monkeypatch):
    s3 = _s3(repo, monkeypatch)
    source = work_backlog.ticket_source("github", repo)
    assert LEASE not in s3.keys()
    assert not [p for p in s3.puts if p["IfMatch"]]  # no If-Match probe yet
    with source.admission():
        assert json.loads(s3.objects[("b", LEASE)])["state"] == "held"
    assert json.loads(s3.objects[("b", LEASE)])["state"] == "free"


def test_a_bucket_without_if_match_warns_and_runs_without_a_lock(repo, gh, monkeypatch):
    s3 = _s3(repo, monkeypatch, if_match="reject")
    seen: list[str] = []
    source = work_backlog.ticket_source("github", repo, warn=seen.append)
    with source.admission():
        pass
    with source.admission():  # probed once: no second warning
        pass
    assert len(seen) == 1 and "If-Match" in seen[0]
    assert LEASE not in s3.keys()


def test_the_local_backend_has_no_lock_and_makes_no_s3_calls(repo, gh, monkeypatch):
    def no_client(*a, **kw):
        raise AssertionError("no S3 client without the s3 store")

    monkeypatch.setattr(work_s3, "make_client", no_client)
    source = work_backlog.ticket_source("github", repo)
    with source.admission():
        pass


def test_a_drained_github_loop_hands_its_ticket_back(repo, gh):
    gh.add_issue(12, "Drain me", labels=["hive:ready"])
    stop = Cancel()

    def agent(runner, argv, *, cwd, env, cancel, **kw):
        stop.set()  # the pod's first SIGTERM
        assert cancel.wait(10)  # the stop reaches the running step
        return StepResult(exit_code=-15, failed=True, error_kind="stopped")

    opts = work_run.Options(
        runners=RUNNERS, headless=True, sleep=lambda s: None, launch=agent,
        cancel=stop,
    )  # fmt: skip
    report = work_backlog.run_loop(repo, 1, opts, source="github", poll=0)
    assert report.interrupted
    assert [(f.ticket, f.result) for f in report.finished] == [
        (f"gh:{REPO}#12", "stopped")
    ]
    assert "hive:in-progress" not in gh.labels(12)
    source = work_backlog.ticket_source("github", repo)
    assert source.claims("12").read() is None


class _StopOnRelease:
    """An admission lock whose release is where the pod's SIGTERM lands."""

    def __init__(self, stop: Cancel):
        self.stop = stop

    def acquire(self):
        from hive_cli.services.work_s3_lock import Lease

        return Lease("e1", "pod", (), renew_at=float("inf"))

    def renew(self, lease, recent):
        return lease

    def record(self, lease, admitted):
        return lease

    def release(self, lease, admitted):
        self.stop.set()  # SIGTERM during the release PUT
        return True


def _stopping_source(repo, monkeypatch, stop: Cancel):
    source = work_backlog.ticket_source("github", repo)
    source._lock_factory = lambda: _StopOnRelease(stop)
    monkeypatch.setattr(work_backlog, "ticket_source", lambda *args, **kw: source)
    return source


def test_next_stopped_as_the_lease_is_released_starts_no_run(repo, gh, monkeypatch):
    gh.add_issue(12, "Stop me", labels=["hive:ready"])
    stop, started, lines = Cancel(), [], []
    source = _stopping_source(repo, monkeypatch, stop)
    monkeypatch.setattr(work_backlog, "_run_claimed", lambda *args: started.append(1))
    opts = work_run.Options(
        runners=RUNNERS, headless=True, cancel=stop, progress=lines.append
    )
    assert work_backlog.run_next(repo, opts, source="github") is None
    assert started == [] and not [line for line in lines if "claimed" in line]
    assert "hive:ready" in gh.labels(12) and "hive:in-progress" not in gh.labels(12)
    assert source.claims("12").read() is None


def test_a_loop_stopped_as_the_lease_is_released_drains_its_run(repo, gh, monkeypatch):
    """The loop hands its run to a worker under the lease, so a stop during
    the release reaches a run in flight, which stops and hands back."""
    gh.add_issue(12, "Stop me", labels=["hive:ready"])
    stop = Cancel()
    source = _stopping_source(repo, monkeypatch, stop)

    def start(claimed, cancel):
        assert cancel.wait(10)
        work_backlog.unclaim(source, claimed)  # what a stopped run does
        return "stopped"

    report = work_backlog.loop(source, 1, start, cancel=stop, poll=0)
    assert report.interrupted
    assert [f.result for f in report.finished] == ["stopped"]
    assert "hive:ready" in gh.labels(12) and "hive:in-progress" not in gh.labels(12)
    assert source.claims("12").read() is None
