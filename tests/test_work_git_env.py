"""hive's own git calls in a worktree get a clean env: git hooks run code
agents may edit, so they get what a shell step gets. Names only, never
values. Real git, FakeAgent; no network."""

from __future__ import annotations

import stat
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_work_run import FakeAgent, _run, repo  # noqa: F401 - fixture

from hive_cli.config import reset_settings
from hive_cli.core import proc
from hive_cli.core.errors import HiveError
from hive_cli.services import work_checks, work_commits, work_github, work_restart

SECRETS = (
    "GH_TOKEN",
    "GITHUB_TOKEN",
    "AWS_SECRET_ACCESS_KEY",
    "HIVE_GITEA_TOKEN",
    "MY_APP_KEY",
)


@pytest.fixture
def secrets(monkeypatch, temp_git_repo):
    """Every secret set, and MY_APP_KEY configured as the app key."""
    (temp_git_repo / ".hive.yml").write_text(
        "work:\n  forge_identity: {private_key_env: MY_APP_KEY}\n"
    )
    reset_settings()
    for name in SECRETS:
        monkeypatch.setenv(name, "x")
    monkeypatch.setenv("SSH_AUTH_SOCK", "/tmp/agent.sock")
    return SECRETS


def _hook(hooks: Path, name: str, out: Path) -> None:
    hooks.mkdir(parents=True, exist_ok=True)
    script = hooks / name
    script.write_text(f"#!/bin/sh\nenv | cut -d= -f1 > '{out}'\n")
    script.chmod(script.stat().st_mode | stat.S_IEXEC)


def _names(out: Path) -> set[str]:
    return set(out.read_text().split())


def test_git_env_drops_secrets_and_keeps_signing(secrets):
    env = work_checks.git_env(
        parent={"PATH": "/bin", "SSH_AUTH_SOCK": "s", "GPG_TTY": "t", "GIT_DIR": "d"}
        | dict.fromkeys(SECRETS, "x")
    )
    assert set(env) == {"PATH", "SSH_AUTH_SOCK", "GPG_TTY", "GIT_DIR"}


def test_shell_env_deny_names_are_dropped(temp_git_repo):
    (temp_git_repo / ".hive.yml").write_text("work:\n  shell_env_deny: [CORP_*]\n")
    reset_settings()
    assert set(work_checks.git_env(parent={"CORP_X": "1", "HOME": "/h"})) == {"HOME"}


def test_a_pre_commit_hook_gets_no_secrets(repo, secrets, tmp_path):  # noqa: F811
    out = tmp_path / "hook-env"
    _hook(repo / ".git" / "hooks", "pre-commit", out)
    _run(repo, FakeAgent())
    names = _names(out)
    assert {"PATH", "SSH_AUTH_SOCK"} <= names
    assert not names & set(SECRETS)


def test_a_pre_push_hook_gets_no_secrets(repo_with_origin, secrets, tmp_path):
    origin = subprocess.run(
        ["git", "remote", "get-url", "origin"],
        cwd=repo_with_origin,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    out = tmp_path / "hook-env"
    _hook(repo_with_origin / ".git" / "hooks", "pre-push", out)
    subprocess.run(["git", "checkout", "-qb", "feat"], cwd=repo_with_origin, check=True)
    forge = work_github.GitHubForge(SimpleNamespace(guard=None), "acme/w")
    forge.push(repo_with_origin, "feat")
    names = _names(out)
    assert {"PATH", "SSH_AUTH_SOCK"} <= names
    assert not names & set(SECRETS)
    assert origin  # pushed to the bare origin, no network


def _capture(monkeypatch) -> list[dict]:
    seen: list[dict] = []

    def fake(argv, **kw):
        seen.append(kw)
        return proc.Result(tuple(argv), 0, "", "")

    monkeypatch.setattr(proc, "run", fake)
    return seen


def test_fetch_and_tree_stamp_pass_a_clean_env(monkeypatch, secrets, tmp_path):
    seen = _capture(monkeypatch)
    work_commits.fetch_prefix(tmp_path, "local-1-")
    work_restart.tree_stamp(tmp_path)
    work_commits.commit_changes(tmp_path, "m")
    assert seen and all("env" in kw for kw in seen)
    for kw in seen:
        assert not set(kw["env"]) & set(SECRETS)
        assert "SSH_AUTH_SOCK" in kw["env"]


def test_a_failed_push_names_the_dropped_token(monkeypatch, tmp_path):
    def fail(argv, **kw):
        return proc.Result(tuple(argv), 128, "", "fatal: Authentication failed")

    monkeypatch.setattr(proc, "run", fail)
    forge = work_github.GitHubForge(SimpleNamespace(guard=None), "acme/w")
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.setenv("GH_TOKEN", "x")
    with pytest.raises(HiveError) as exc:
        forge.push(tmp_path, "feat")
    assert "never get GH_TOKEN" in str(exc.value)
    assert "gh auth setup-git" in str(exc.value)
    monkeypatch.delenv("GH_TOKEN")
    with pytest.raises(HiveError) as exc:
        forge.push(tmp_path, "feat")
    assert str(exc.value) == (
        "could not push feat to origin: fatal: Authentication failed"
    )


def _linked(main: Path, where: Path) -> Path:
    subprocess.run(
        ["git", "worktree", "add", "-q", "-b", "linked", str(where)],
        cwd=main,
        check=True,
    )
    return where


def test_a_linked_checkout_denies_the_main_checkouts_key(
    temp_git_repo, tmp_path, monkeypatch
):
    """The runner may run in a linked worktree, which never reads the main
    checkout's ignored .hive.local.yml: its key name is denied anyway."""
    (temp_git_repo / ".hive.local.yml").write_text(
        "work:\n  forge_identity: {private_key_env: ACME_APP_PEM}\n"
    )
    linked = _linked(temp_git_repo, tmp_path / "linked")
    monkeypatch.chdir(linked)
    reset_settings()
    assert "ACME_APP_PEM" not in work_checks.secret_env()  # not read here
    assert work_checks.main_checkout(linked).resolve() == temp_git_repo.resolve()
    assert work_checks.main_checkout(temp_git_repo) == temp_git_repo
    env = work_checks.git_env(linked, parent={"ACME_APP_PEM": "k", "PATH": "/b"})
    assert set(env) == {"PATH"}


def test_a_pre_commit_hook_in_a_linked_checkout(temp_git_repo, tmp_path, monkeypatch):
    (temp_git_repo / ".hive.local.yml").write_text(
        "work:\n  forge_identity: {private_key_env: ACME_APP_PEM}\n"
    )
    linked = _linked(temp_git_repo, tmp_path / "linked")
    monkeypatch.chdir(linked)
    reset_settings()
    monkeypatch.setenv("ACME_APP_PEM", "k")
    monkeypatch.setenv("GH_TOKEN", "x")
    out = tmp_path / "hook-env"
    _hook(temp_git_repo / ".git" / "hooks", "pre-commit", out)
    (linked / "a.txt").write_text("a\n")
    assert work_commits.commit_changes(linked, "m") is None
    names = _names(out)
    assert "PATH" in names and not names & {"ACME_APP_PEM", "GH_TOKEN"}


def test_a_post_checkout_hook_when_a_run_makes_its_worktree(
    repo,  # noqa: F811
    secrets,
    tmp_path,
):
    """`git worktree add` runs post-checkout: the run's provisioning hands
    it the clean env too. Every call is recorded (append)."""
    out = tmp_path / "hook-env"
    hooks = repo / ".git" / "hooks"
    hooks.mkdir(parents=True, exist_ok=True)
    script = hooks / "post-checkout"
    script.write_text(
        f"#!/bin/sh\necho CALL >> '{out}'\nenv | cut -d= -f1 >> '{out}'\n"
    )
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    _run(repo, FakeAgent())
    text = out.read_text()
    assert text.count("CALL") >= 1
    names = set(text.split())
    assert {"PATH", "SSH_AUTH_SOCK"} <= names
    assert not names & set(SECRETS)
