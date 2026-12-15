"""The GitHub App's key variable (work.forge_identity.private_key_env)
never reaches an agent, a step pane or a shell step. Names only."""

from __future__ import annotations

import os

import pytest

from hive_cli.config import reset_settings
from hive_cli.services import work_checks, work_tab_panes

KEY_ENV = "HIVE_WORK_APP_KEY"


@pytest.fixture
def app_mode(temp_git_repo, monkeypatch):
    (temp_git_repo / ".hive.local.yml").write_text(
        "work:\n  forge_identity:\n    mode: github_app\n    app_id: 1\n"
        f"    private_key_env: {KEY_ENV}\n"
    )
    monkeypatch.chdir(temp_git_repo)
    reset_settings()
    yield
    reset_settings()


def test_nothing_configured_denies_nothing_new(temp_git_repo, monkeypatch):
    monkeypatch.chdir(temp_git_repo)
    reset_settings()
    assert work_checks.secret_env() == ()


def test_the_key_is_a_secret_and_shell_steps_never_get_it(app_mode):
    assert work_checks.secret_env() == (KEY_ENV,)
    deny = work_checks.shell_deny(object())
    assert KEY_ENV in deny
    env = work_checks.shell_env({KEY_ENV: "k", "PATH": "/b"}, deny)
    assert sorted(env) == ["PATH"]


def test_a_step_pane_never_gets_the_key(temp_git_repo, monkeypatch):
    (temp_git_repo / ".hive.local.yml").write_text(
        "work:\n  forge_identity:\n    mode: github_app\n    app_id: 1\n"
        "    private_key_env: LC_APP_KEY\n"  # LC_* is on the allowlist
    )
    monkeypatch.chdir(temp_git_repo)
    reset_settings()
    parent = {"PATH": "/b", "LC_APP_KEY": "k", "LC_ALL": "C"}
    env = work_tab_panes.pane_env("local:1", "t", "s", parent)
    assert "LC_APP_KEY" not in env and "LC_ALL" in env
    reset_settings()


FORGE = ("GH_TOKEN", "GITHUB_TOKEN", "AWS_SECRET_ACCESS_KEY")


@pytest.fixture(params=["app", "token"])
def mode(request, temp_git_repo, monkeypatch):
    """Both identity modes; the forge tokens and the key are set either way."""
    if request.param == "app":
        (temp_git_repo / ".hive.local.yml").write_text(
            "work:\n  forge_identity:\n    mode: github_app\n    app_id: 1\n"
            f"    private_key_env: {KEY_ENV}\n"
        )
    monkeypatch.chdir(temp_git_repo)
    reset_settings()
    for name in (*FORGE, KEY_ENV):
        monkeypatch.setenv(name, "x")
    yield request.param
    reset_settings()


def _no_secrets(names: set[str], mode: str) -> None:
    assert "PATH" in names
    assert not names & set(FORGE)
    if mode == "app":
        assert KEY_ENV not in names


def test_attach_exec_hands_the_agent_no_forge_credentials(mode, monkeypatch, tmp_path):
    from conftest import CycloptsTestRunner

    from hive_cli.app import app
    from hive_cli.services import work_control

    plan = work_control.Attach("local:1", "s", "claude", "sid", tmp_path,
                               ["claude", "--resume", "sid"])  # fmt: skip
    monkeypatch.setattr(work_control, "attach", lambda *a, **kw: plan)
    seen = []
    monkeypatch.setattr(os, "chdir", lambda path: None)
    monkeypatch.setattr(os, "execvpe", lambda f, argv, env: seen.append(set(env)))
    monkeypatch.setattr(os, "execvp", lambda *a: seen.append("execvp"))
    CycloptsTestRunner().invoke(app, ["work", "attach", "local:1", "--exec"])
    (names,) = seen
    _no_secrets(names, mode)


def test_the_codex_version_probe_gets_no_forge_credentials(mode, monkeypatch):
    from hive_cli.core import proc

    seen = []

    def fake_run(argv, **kw):
        assert list(argv) == ["codex", "--version"] and kw["timeout"] == 15
        seen.append(set(kw["env"]))
        return proc.Result(tuple(argv), 0, "codex-cli 0.175.0\n", "")

    monkeypatch.setattr(proc, "run", fake_run)
    work_checks._codex_version()
    (names,) = seen
    _no_secrets(names, mode)
