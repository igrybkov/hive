"""Safe delete: a worktree with an active `hive work` run asks first, in
`hive wt delete` and the picker's delete (`stop_run_first`)."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from hive_cli.app import app
from hive_cli.core.errors import HiveError
from hive_cli.services import work_wt
from hive_cli.services.work_wt import ActiveRun
from hive_cli.ui.flows import worktrees as flows

RUN = ActiveRun("local:1", "feat-a", "implement", 42, None)
FLOWS = "hive_cli.ui.flows.worktrees"
WT = Path("/nowhere/wt")


@pytest.fixture
def active(monkeypatch):
    """active_run finds RUN; end_run records its calls."""
    ended = []
    monkeypatch.setattr(work_wt, "active_run", lambda branch, repo, worktree: RUN)
    monkeypatch.setattr(work_wt, "end_run", lambda run, repo: ended.append(run))
    return ended


def test_asks_and_stops_when_the_user_agrees(active, temp_git_repo):
    with (
        patch(f"{FLOWS}.is_interactive", return_value=True),
        patch(f"{FLOWS}.confirm", return_value=True) as ask,
    ):
        assert flows.stop_run_first("feat-a", temp_git_repo, WT) is True
    assert "local:1 has an active run" in ask.call_args.args[0]
    assert active == [RUN]


def test_deletes_nothing_when_the_user_declines(
    active, temp_git_repo, make_worktree, isolated_worktrees
):
    path = make_worktree("feat-a")
    with (
        patch(f"{FLOWS}.is_interactive", return_value=True),
        patch(f"{FLOWS}.confirm", return_value=False),
    ):
        assert flows.delete_worktree_flow("feat-a", temp_git_repo) is False
    assert path.exists()
    assert active == []


def test_picker_delete_stops_the_run_then_deletes(
    active, temp_git_repo, make_worktree, isolated_worktrees
):
    path = make_worktree("feat-a")
    with (
        patch(f"{FLOWS}.is_interactive", return_value=True),
        patch(f"{FLOWS}.confirm", return_value=True),
    ):
        assert flows.delete_worktree_flow("feat-a", temp_git_repo) is True
    assert active == [RUN]
    assert not path.exists()


def test_non_tty_refuses_with_a_hint(active, temp_git_repo, capsys):
    with patch(f"{FLOWS}.is_interactive", return_value=False):
        assert flows.stop_run_first("feat-a", temp_git_repo, WT) is False
    assert "--force" in capsys.readouterr().err
    assert active == []


def test_force_stops_without_asking(active, temp_git_repo):
    with patch(f"{FLOWS}.confirm") as ask:
        assert flows.stop_run_first("feat-a", temp_git_repo, WT, force=True) is True
    ask.assert_not_called()
    assert active == [RUN]


def test_a_run_that_does_not_stop_blocks_the_delete(monkeypatch, temp_git_repo, capsys):
    def stuck(run, repo):
        raise HiveError("did not stop", hint="try again")

    monkeypatch.setattr(work_wt, "active_run", lambda branch, repo, worktree: RUN)
    monkeypatch.setattr(work_wt, "end_run", stuck)
    assert flows.stop_run_first("feat-a", temp_git_repo, WT, force=True) is False
    assert "try again" in capsys.readouterr().err


def test_a_work_config_error_still_deletes(monkeypatch, temp_git_repo):
    def broken(branch, repo, worktree):
        raise HiveError("bad work config")

    monkeypatch.setattr(work_wt, "active_run", broken)
    assert flows.stop_run_first("feat-a", temp_git_repo, WT) is True


def test_no_run_means_no_question(monkeypatch, temp_git_repo):
    monkeypatch.setattr(work_wt, "active_run", lambda branch, repo, worktree: None)
    with patch(f"{FLOWS}.confirm") as ask:
        assert flows.stop_run_first("feat-a", temp_git_repo, WT) is True
    ask.assert_not_called()


def test_cli_delete_with_an_active_run_without_a_tty_exits_1(
    active, cli_runner, temp_git_repo, make_worktree, isolated_worktrees
):
    path = make_worktree("feat-a")
    with patch(f"{FLOWS}.is_interactive", return_value=False):
        result = cli_runner.invoke(app, ["wt", "delete", "feat-a"])
    assert result.exit_code == 1
    assert path.exists()
    assert active == []


def test_cli_delete_force_deletes_after_the_stop(
    active, cli_runner, temp_git_repo, make_worktree, isolated_worktrees
):
    path = make_worktree("feat-a")
    result = cli_runner.invoke(app, ["wt", "delete", "feat-a", "--force"])
    assert result.exit_code == 0, result.output
    assert active == [RUN]
    assert not path.exists()


def test_cli_delete_without_a_run_is_unchanged(
    cli_runner, temp_git_repo, make_worktree, isolated_worktrees
):
    path = make_worktree("feat-a")
    result = cli_runner.invoke(app, ["wt", "delete", "feat-a"])
    assert result.exit_code == 0, result.output
    assert not path.exists()


def _down(branch, repo, worktree):
    raise work_wt.ClaimCheckError("could not read the claim of gh:o/r#10: 502")


def test_an_unreadable_claim_refuses_the_delete(monkeypatch, temp_git_repo, capsys):
    monkeypatch.setattr(work_wt, "active_run", _down)
    assert flows.stop_run_first("gh-10-fix", temp_git_repo, WT) is False
    assert "--force" in capsys.readouterr().err


def test_an_unreadable_claim_with_force_deletes(monkeypatch, temp_git_repo):
    monkeypatch.setattr(work_wt, "active_run", _down)
    assert flows.stop_run_first("gh-10-fix", temp_git_repo, WT, force=True) is True


def test_an_unconfirmed_github_runner_is_never_signalled_or_deleted(
    monkeypatch, temp_git_repo
):
    """The claim names a live process, but no runner confirms it: no
    signal, and the delete is refused even with --force."""
    run = ActiveRun("gh:o/r#10", "gh-10-fix", "s", 4242, None, confirmed=False)
    sent = []

    def refuse(ref, repo, kill):
        raise HiveError(f"{ref}: no runner of run r1 on this host confirms it")

    monkeypatch.setattr(work_wt, "active_run", lambda branch, repo, worktree: run)
    monkeypatch.setattr(work_wt.work_control, "stop", refuse)
    monkeypatch.setattr(work_wt.os, "kill", lambda pid, sig: sent.append(pid))
    assert flows.stop_run_first("gh-10-fix", temp_git_repo, WT, force=True) is False
    assert sent == []


def test_both_deletes_check_the_worktrees_real_path(
    monkeypatch, cli_runner, temp_git_repo, make_worktree, isolated_worktrees, tmp_path
):
    """The path git has, not where a new worktree would go: a changed
    `worktrees.parent_dir` must not hide a chat's take in this worktree."""
    from hive_cli.config import reset_settings

    path = make_worktree("feat-a")
    monkeypatch.setenv("HIVE_WORKTREES_PARENT_DIR", str(tmp_path / "new" / "{branch}"))
    reset_settings()
    seen = []
    monkeypatch.setattr(
        work_wt, "active_run", lambda branch, repo, worktree: seen.append(worktree)
    )
    with patch(f"{FLOWS}.confirm", return_value=False):
        assert flows.delete_worktree_flow("feat-a", temp_git_repo) is False
    result = cli_runner.invoke(app, ["wt", "delete", "feat-a", "--force"])
    assert result.exit_code == 0, result.output
    assert [p.resolve() for p in seen] == [path.resolve(), path.resolve()]
