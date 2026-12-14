"""`hive work show|findings` on the s3 store: with the runner's S3 keys a
fresh pod copies the bucket into the run folder first (reads only);
without keys, or inside a step, nothing touches S3. Against FakeGitHub
and FakeS3; no network, no boto3, no real agents."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest
from conftest import CycloptsTestRunner
from fake_s3 import FakeS3, use_s3
from gh_fake import install
from test_work_run import FakeAgent

from hive_cli.agents.runners import RUNNERS
from hive_cli.app import app
from hive_cli.services import work_local, work_run, work_sources

STATES = Path(__file__).parent / "fixtures" / "work" / "states"
REPO = "acme/widgets"
CONFIG = "work:\n  artifacts:\n    backend: s3\n    s3: {bucket: b, prefix: hive/}\n"


@pytest.fixture
def repo(repo_with_origin, isolated_worktrees, monkeypatch):
    repo = repo_with_origin
    subprocess.run(["git", "config", "commit.gpgsign", "false"], cwd=repo, check=True)
    wf = repo / ".hive" / "workflows"
    wf.mkdir(parents=True)
    shutil.copy(STATES / "ghboard.yml", wf / "default.yml")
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


def _gh_run(repo) -> Path:
    """Issue 7 ran on another pod: this run folder is gone."""
    assert work_run.run(f"gh:{REPO}#7", repo, _opts(FakeAgent())).state == "review"
    run_dir = work_local.work_root(repo) / "runs" / "gh-acme--widgets-7"
    shutil.rmtree(run_dir)
    return run_dir


def _puts(s3, since: int) -> list:
    return [c for c in s3.calls[since:] if c[0] == "put"]


def test_show_on_a_fresh_pod_reads_the_bucket_and_writes_nothing(repo, gh, s3):
    run_dir = _gh_run(repo)
    n = len(s3.calls)
    out = CycloptsTestRunner().invoke(app, ["work", "show", f"gh:{REPO}#7"])
    assert out.exit_code == 0, out.output
    assert "planning" in out.output
    assert (run_dir / "planning@1" / "planning" / "1-1.md").is_file()
    assert len(s3.calls) > n and _puts(s3, n) == []


def test_findings_with_a_local_ticket_syncs_too(repo, gh, s3):
    (repo / ".hive" / "workflows" / "t.yml").write_text(
        "steps:\n  - {name: implement, agent: claude, prompt: do it}\n"
    )
    root = work_local.work_root(repo)
    work_local.LocalTickets(root / "tickets").create("Local one", "Do it.")
    assert work_run.run("local:1", repo, _opts(FakeAgent(), workflow="t")).finished
    shutil.rmtree(root / "runs" / "1")
    n = len(s3.calls)
    out = CycloptsTestRunner().invoke(app, ["work", "findings", "local:1"])
    assert out.exit_code == 0, out.output
    assert (root / "runs" / "1" / "implement" / "1-1.md").is_file()
    assert _puts(s3, n) == []


def test_without_keys_or_inside_a_step_show_makes_no_s3_calls(
    repo, gh, s3, monkeypatch
):
    run_dir = _gh_run(repo)
    n = len(s3.calls)
    monkeypatch.delenv("AWS_SECRET_ACCESS_KEY")
    out = CycloptsTestRunner().invoke(app, ["work", "show", f"gh:{REPO}#7"])
    assert out.exit_code == 0, out.output
    assert len(s3.calls) == n and not run_dir.exists()
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "x")
    run_dir.mkdir(parents=True)
    monkeypatch.setenv("HIVE_WORK_DIR", str(run_dir))  # inside a step
    out = CycloptsTestRunner().invoke(app, ["work", "findings"])
    assert out.exit_code == 0, out.output
    assert len(s3.calls) == n


def test_show_refuses_a_run_folder_with_artifacts_from_another_store(repo, gh, s3):
    run_dir = _gh_run(repo)
    stray = run_dir / "x@1" / "x" / "1-1.md"
    stray.parent.mkdir(parents=True)
    stray.write_text("from the local store\n")
    out = CycloptsTestRunner().invoke(app, ["work", "show", f"gh:{REPO}#7"])
    assert out.exit_code != 0
    assert "from another store" in out.output
