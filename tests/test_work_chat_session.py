"""A chat's Claude session carried to a later visit (`hive work done
--session`), and a push that fails after the chat's commit on a shared
store. The rest of `hive work take` and `done` is in tests/test_work_chat.py.
"""

from __future__ import annotations

import dataclasses
import re
import shutil
import socket
import subprocess
import tempfile
from pathlib import Path

import pytest
from conftest import CycloptsTestRunner
from test_work_chat import ROOT, _claims, _finish, _opts, repo  # noqa: F401
from test_work_run import FakeAgent

from hive_cli.agents import run_claude
from hive_cli.app import app
from hive_cli.config import reset_settings
from hive_cli.core.errors import HiveError
from hive_cli.services import work_chat, work_control, work_local, work_run

SID = "0f8fad5b-d9cb-469f-a165-70867728950e"
RESUMABLE = """\
defaults:
  agent: claude
states:
  planning:
    mode: interactive
    prompt: "plan it [{{ step.resumed }}]"
    next: review
  review: {human: true, moves: [planning, done]}
"""


@pytest.fixture(autouse=True)
def short_worktrees(isolated_worktrees, monkeypatch):
    """Worktrees on a short path: Claude's folder name for a pytest temp
    path is longer than a file name may be."""
    base = Path(tempfile.mkdtemp(prefix="hw", dir="/tmp"))
    monkeypatch.setenv("HIVE_WORKTREES_PARENT_DIR", str(base / "{repo}" / "{branch}"))
    reset_settings()
    yield base
    reset_settings()
    shutil.rmtree(base, ignore_errors=True)


@pytest.fixture
def config(tmp_path, monkeypatch) -> Path:
    """Claude's config folder for the test: never the real ~/.claude."""
    folder = tmp_path / "claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(folder))
    return folder


def _transcript(config: Path, cwd: Path, sid: str = SID) -> None:
    folder = config / "projects" / run_claude.project_slug(cwd)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{sid}.jsonl").write_text("{}\n")


def _take(repo, workflow="interactive"):  # noqa: F811
    return work_chat.take("local:1", repo, _opts(FakeAgent(), workflow, headless=False))


def _store(repo):  # noqa: F811
    return work_local.LocalStore(work_local.work_root(repo) / "runs" / "1")


def _meta(repo, step):  # noqa: F811
    (artifact,) = [a for a in _store(repo).all() if a.meta.step == step]
    return artifact.meta


def _resumable(repo) -> None:  # noqa: F811
    (repo / ".hive" / "workflows" / "resumable.yml").write_text(RESUMABLE)


def _pushing(monkeypatch, push) -> None:
    """The chat's store is shared: `done` pushes through `push`."""
    real = work_chat._open
    monkeypatch.setattr(
        work_chat,
        "_open",
        lambda *a, **k: dataclasses.replace(real(*a, **k), push=push),
    )


def test_done_records_a_session_that_lives_in_the_worktree(repo, config):  # noqa: F811
    taken = _take(repo)
    _transcript(config, taken.worktree)
    _finish(repo, taken, session=SID)
    meta = _meta(repo, taken.step)
    assert (meta.agent, meta.session_id, meta.host) == ("claude", SID, None)


def test_done_keeps_no_session_from_another_folder(repo, config):  # noqa: F811
    taken = _take(repo)
    _transcript(config, repo)  # the chat ran in the main checkout
    _finish(repo, taken, session=SID)
    meta = _meta(repo, taken.step)
    assert (meta.agent, meta.session_id) == ("claude", None)


@pytest.mark.parametrize("session", ["", "${CLAUDE_SESSION_ID}", "../../x"])
def test_done_ignores_a_session_that_is_not_a_uuid(repo, config, session):  # noqa: F811
    taken = _take(repo)
    _transcript(config, taken.worktree, sid=session or "empty")
    _finish(repo, taken, session=session)
    meta = _meta(repo, taken.step)
    assert (meta.agent, meta.session_id) == ("claude", None)


def test_a_later_take_of_the_state_names_the_chat_session_and_does_not_say_resumed(
    repo,  # noqa: F811
    config,
):
    _resumable(repo)
    first = _take(repo, "resumable")
    assert first.resumes is None
    assert "plan it []" in first.prompt
    _transcript(config, first.worktree)
    assert _finish(repo, first, session=SID).state == "review"
    work_control.move("local:1", "planning", repo, workflow="resumable")
    again = _take(repo, "resumable")
    assert again.step.startswith("planning@2/")
    assert again.resumes == SID
    assert "plan it []" in again.prompt


def test_a_chat_session_is_named_in_a_state_whose_step_runs_codex(repo, config):  # noqa: F811
    """The workflow runs the step with codex, the chat is claude: a later
    take still finds the chat's session."""
    (repo / ".hive" / "workflows" / "resumable.yml").write_text(
        RESUMABLE.replace("agent: claude", "agent: codex")
    )
    first = _take(repo, "resumable")
    _transcript(config, first.worktree)
    _finish(repo, first, session=SID)
    work_control.move("local:1", "planning", repo, workflow="resumable")
    again = _take(repo, "resumable")
    assert again.resumes == SID
    assert "plan it []" in again.prompt


def test_a_session_on_a_shared_store_records_its_host(repo, config, monkeypatch):  # noqa: F811
    pushes: list[Path] = []
    _pushing(monkeypatch, pushes.append)
    taken = _take(repo)
    _transcript(config, taken.worktree)
    _finish(repo, taken, session=SID)
    meta = _meta(repo, taken.step)
    assert (meta.session_id, meta.host) == (SID, socket.gethostname())
    assert pushes == [taken.worktree]


def test_a_shared_session_records_the_macs_stable_name(
    repo,  # noqa: F811
    config,
    monkeypatch,
    renamed_mac,
):
    """Ticket local:27: not the network's name of the Mac."""
    _pushing(monkeypatch, lambda wt: None)
    taken = _take(repo)
    assert _claims(repo).read().owner == f"mac:chat:{taken.take_id}"
    _transcript(config, taken.worktree)
    _finish(repo, taken, session=SID)
    assert _meta(repo, taken.step).host == "mac"


def _commits(worktree: Path) -> int:
    out = subprocess.run(
        ["git", "-C", str(worktree), "rev-list", "--count", "HEAD"],
        check=True, capture_output=True, text=True,
    )  # fmt: skip
    return int(out.stdout)


def test_a_failed_push_keeps_the_take_for_a_retry(repo, config, monkeypatch):  # noqa: F811
    """The commit worked, the push did not: the same `done` again makes no
    second commit, pushes, and records."""
    calls: list[Path] = []

    def push(worktree: Path) -> None:
        calls.append(worktree)
        if len(calls) == 1:
            raise HiveError("could not push b to origin: denied")

    _pushing(monkeypatch, push)
    taken = _take(repo)
    (taken.worktree / "plan.md").write_text("the plan\n")
    before = _commits(taken.worktree)
    with pytest.raises(HiveError, match="could not push it") as failed:
        _finish(repo, taken)
    assert "same `hive work done` again" in (failed.value.hint or "")
    claim = _claims(repo).read()
    assert claim is not None and claim.extra["mode"] == "chat"
    assert not [a for a in _store(repo).all() if a.meta.step == taken.step]
    assert _finish(repo, taken).outcome == "pass"
    assert len(calls) == 2
    assert _commits(taken.worktree) == before + 1


# ---------------------------------------------------------------------------
# CLI and the shipped skill
# ---------------------------------------------------------------------------


def _cli_take(runner, workflow="interactive") -> str:
    result = runner.invoke(app, ["work", "take", "local:1", "-w", workflow])
    assert result.exit_code == 0, result.output
    return result.output


def test_cli_done_passes_the_session(repo, config, monkeypatch):  # noqa: F811
    monkeypatch.chdir(repo)
    monkeypatch.setattr(work_run.work_checks, "startup_checks", lambda a, e: [])
    runner = CycloptsTestRunner()
    output = _cli_take(runner)
    assert "[--session ID]" in output
    [take_id] = re.findall(r"Take id: (\w+)", output)
    [worktree] = re.findall(r"Worktree: (.+)", output)
    _transcript(config, Path(worktree))
    result = runner.invoke(
        app,
        ["work", "done", "--ticket", "local:1", "--take", take_id,
         "--session", SID, "--verdict", "pass"],
    )  # fmt: skip
    assert result.exit_code == 0, result.output
    assert _meta(repo, "planning@1/planning").session_id == SID


def test_cli_done_session_needs_a_ticket(monkeypatch):
    monkeypatch.delenv("HIVE_WORK_OUTBOX", raising=False)
    result = CycloptsTestRunner().invoke(
        app, ["work", "done", "--verdict", "pass", "--session", "x"]
    )
    assert result.exit_code != 0
    assert "--session is for a chat session" in result.output


def test_cli_take_prints_the_earlier_session(repo, config, monkeypatch):  # noqa: F811
    monkeypatch.chdir(repo)
    monkeypatch.setattr(work_run.work_checks, "startup_checks", lambda a, e: [])
    _resumable(repo)
    first = _take(repo, "resumable")
    _transcript(config, first.worktree)
    _finish(repo, first, session=SID)
    work_control.move("local:1", "planning", repo, workflow="resumable")
    runner = CycloptsTestRunner()
    output = _cli_take(runner, "resumable")
    assert f"Earlier session: {SID}" in output
    assert f"claude --resume {SID}" in output


def test_the_skill_passes_the_chat_session():
    skill = ROOT / "src/hive_cli/work/plugin/skills/hive-workflow/SKILL.md"
    assert '--session "${CLAUDE_SESSION_ID}"' in skill.read_text()
