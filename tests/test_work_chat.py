"""A chat session takes an interactive state: `hive work take`, then
`hive work done --ticket`, and `hive work release`. Plus the shipped
`/hive-workflow` plugin and `hive ticket new`.

Workflows: tests/fixtures/work/states/: interactive, agents and chat*.yml.
"""

from __future__ import annotations

import fnmatch
import json
import re
import shutil
import subprocess
import tomllib
from pathlib import Path

import pytest
import yaml
from conftest import CycloptsTestRunner
from test_work_run import FakeAgent

from hive_cli.agents.runners import RUNNERS
from hive_cli.app import app
from hive_cli.config import reset_settings
from hive_cli.core.errors import HiveError
from hive_cli.services import (
    work_chat,
    work_control,
    work_local,
    work_run,
)
from hive_cli.work.ports import ClaimTaken

STATES = Path(__file__).parent / "fixtures" / "work" / "states"
ROOT = Path(__file__).parent.parent


@pytest.fixture
def repo(temp_git_repo, isolated_worktrees):
    subprocess.run(
        ["git", "config", "commit.gpgsign", "false"], cwd=temp_git_repo, check=True
    )
    wf = temp_git_repo / ".hive" / "workflows"
    wf.mkdir(parents=True)
    for name in ("interactive", "chat", "chatpick", "chatparallel", "agents"):
        shutil.copy(STATES / f"{name}.yml", wf / f"{name}.yml")
    root = work_local.work_root(temp_git_repo)
    work_local.LocalTickets(root / "tickets").create("Add greeting", "Say hi.")
    return temp_git_repo


def _opts(agent, workflow, **kw):
    kw.setdefault("headless", True)
    kw.setdefault("sleep", lambda s: None)
    return work_run.Options(workflow=workflow, runners=RUNNERS, launch=agent, **kw)


def _tickets(repo):
    return work_local.LocalTickets(work_local.work_root(repo) / "tickets")


def _claims(repo):
    return _tickets(repo).claims("1")


def _take(repo, agent, workflow="interactive"):
    return work_chat.take("local:1", repo, _opts(agent, workflow, headless=False))


def _finish(repo, taken, verdict="pass", **kw):
    return work_chat.finish("local:1", repo, verdict, taken.take_id, **kw)


def _front(repo) -> dict:
    text = (work_local.work_root(repo) / "tickets" / "1.md").read_text()
    return yaml.safe_load(text.split("---")[1])


# ---------------------------------------------------------------------------
# take
# ---------------------------------------------------------------------------


def test_take_hands_the_interactive_state_to_the_chat(repo):
    agent = FakeAgent()
    taken = _take(repo, agent)
    assert (taken.ticket, taken.state, taken.step) == (
        "local:1",
        "planning",
        "planning@1/planning",
    )
    assert (taken.round, taken.attempt) == (1, 1)
    assert taken.worktree.is_dir()
    assert "plan it" in taken.prompt
    assert "<<<TICKET local:1" in taken.prompt  # the preamble, as a step gets it
    assert agent.calls == []  # nothing ran
    claim = _claims(repo).read()
    assert claim is not None
    assert claim.extra["mode"] == "chat"
    assert claim.step == "planning@1/planning"
    assert _front(repo)["status"] == "planning"
    assert _front(repo)["hive"] == "in-progress"


def test_a_chat_claim_outlives_the_take_process(repo):
    """take exits at once: its pid is gone, yet no runner takes the state."""
    agent = FakeAgent()
    _take(repo, agent)
    claims = _claims(repo)
    assert not claims.stale(claims.read())
    with pytest.raises(ClaimTaken):
        work_run.run("local:1", repo, _opts(agent, "interactive"))
    with pytest.raises(ClaimTaken):
        work_control.move("local:1", "review", repo, force=True)
    assert agent.calls == []


def test_take_skips_the_startup_checks_of_the_steps_agent(repo, monkeypatch):
    """The chat runs the step: a missing agent binary does not matter."""

    def check(agents, env):
        raise HiveError("claude is not on PATH")

    monkeypatch.setattr(work_run.work_checks, "startup_checks", check)
    opts = work_run.Options(workflow="interactive", headless=False)
    taken = work_chat.take("local:1", repo, opts)
    assert taken.state == "planning"


def test_take_again_needs_force_and_ends_the_earlier_take(repo):
    agent = FakeAgent()
    first = _take(repo, agent)
    with pytest.raises(HiveError) as err:
        _take(repo, agent)
    assert "taken by a chat session" in str(err.value)
    assert "--force" in (err.value.hint or "")
    opts = _opts(agent, "interactive", headless=False)
    again = work_chat.take("local:1", repo, opts, force=True)
    assert again.step == "planning@1/planning"
    assert again.again
    assert again.take_id != first.take_id
    # The superseded chat's late result is refused; the new take's is not.
    with pytest.raises(HiveError) as err:
        _finish(repo, first)
    assert "has ended" in str(err.value)
    with pytest.raises(HiveError):
        work_chat.release("local:1", repo, first.take_id)
    assert _claims(repo).read() is not None
    assert _finish(repo, again).outcome == "pass"


def test_an_expired_chat_take_is_taken_over_without_force(repo):
    agent = FakeAgent()
    _take(repo, agent)
    path = _claims(repo).path
    data = json.loads(path.read_text())
    data["expires"] = 1.0
    path.write_text(json.dumps(data))
    assert _take(repo, agent).again


def test_take_refuses_a_headless_state(repo):
    with pytest.raises(HiveError) as err:
        _take(repo, FakeAgent(), "agents")
    assert "build" in str(err.value)
    assert "--headless" in (err.value.hint or "")
    assert _claims(repo).read() is None


def test_take_refuses_a_human_state(repo):
    work_control.move("local:1", "review", repo, workflow="interactive", force=True)
    with pytest.raises(HiveError) as err:
        _take(repo, FakeAgent())
    assert "review waits for a person" in str(err.value)
    assert "hive work move" in (err.value.hint or "")


def test_take_refuses_while_headless_steps_come_first(repo):
    with pytest.raises(HiveError) as err:
        _take(repo, FakeAgent(), "chat")
    assert "research" in str(err.value)
    assert _claims(repo).read() is None


def test_take_refuses_a_runners_claim(repo):
    claims = _claims(repo)
    claims.acquire(work_local.owner_id("other"), "start", 600)
    with pytest.raises(ClaimTaken):
        _take(repo, FakeAgent())


def test_take_refuses_a_steps_workflow(repo):
    (repo / ".hive" / "workflows" / "plain.yml").write_text(
        "defaults: {agent: claude}\n"
        "steps:\n  - {name: talk, mode: interactive, prompt: hi}\n"
    )
    with pytest.raises(HiveError) as err:
        _take(repo, FakeAgent(), "plain")
    assert "states" in str(err.value)


# ---------------------------------------------------------------------------
# done --ticket
# ---------------------------------------------------------------------------


def test_done_records_the_chat_result_and_a_headless_run_moves_on(repo):
    agent = FakeAgent()
    taken = _take(repo, agent)
    (taken.worktree / "plan.md").write_text("the plan\n")
    done = _finish(repo, taken, summary="Planned it.")
    assert (done.step, done.outcome) == ("planning@1/planning", "pass")
    assert _claims(repo).read() is None
    assert "hive" not in _front(repo)
    log = subprocess.run(
        ["git", "log", "-1", "--format=%s", "--name-only"],
        cwd=taken.worktree, capture_output=True, text=True, check=True,
    ).stdout  # fmt: skip
    assert "plan.md" in log  # hive commits the chat's work, like a step's
    store = work_local.LocalStore(work_local.work_root(repo) / "runs" / "1")
    [art] = [a for a in store.all() if a.meta.step == "planning@1/planning"]
    assert art.meta.outcome == "pass"
    assert "Planned it." in art.body
    assert art.meta.tree  # stamped like a step, so no restart follows

    assert done.state == "review"
    # The state is not taken twice: a run sees the result and goes on.
    report = work_run.run("local:1", repo, _opts(agent, "interactive"))
    assert report.state == "review"
    assert agent.calls == []
    assert not any(m.kind == "restart" for m in report.artifacts)


def test_done_moves_the_ticket_on_when_the_state_is_finished(repo):
    taken = _take(repo, FakeAgent())
    done = _finish(repo, taken)
    assert done.state == "review"
    assert _front(repo)["status"] == "review"
    with pytest.raises(HiveError) as err:
        _take(repo, FakeAgent())
    assert "review waits for a person (moves: planning, done)" in str(err.value)


def test_done_with_a_move_picks_the_next_state(repo):
    agent = FakeAgent()
    taken = _take(repo, agent, "chatpick")
    _finish(repo, taken, move="done")
    report = work_run.run("local:1", repo, _opts(agent, "chatpick"))
    assert (report.state, report.finished) == ("done", "done")


def test_done_fail_goes_where_the_state_sends_a_failure(repo):
    agent = FakeAgent()
    taken = _take(repo, agent)
    _finish(repo, taken, "fail", summary="Not now.")
    report = work_run.run("local:1", repo, _opts(agent, "interactive"))
    assert report.state == "needs-human"


def test_done_needs_a_chat_claim(repo):
    with pytest.raises(HiveError) as err:
        work_chat.finish("local:1", repo, "pass", "abc")
    assert "hive work take" in (err.value.hint or "")
    _claims(repo).acquire(work_local.owner_id("other"), "start", 600)
    with pytest.raises(HiveError):
        work_chat.finish("local:1", repo, "pass", "abc")


def test_a_failed_done_keeps_the_take_for_a_retry(repo, monkeypatch):
    """The commit fails (say, a locked signing agent): the same take id
    records it once the cause is fixed."""
    taken = _take(repo, FakeAgent())
    (taken.worktree / "plan.md").write_text("the plan\n")
    real = work_chat.work_commits.commit_changes
    is_locked = [True]

    def commit(worktree, message):
        if is_locked[0]:
            return "error: 1Password: agent returned an error"
        return real(worktree, message)

    monkeypatch.setattr(work_chat.work_commits, "commit_changes", commit)
    with pytest.raises(HiveError, match="1Password"):
        _finish(repo, taken)
    claim = _claims(repo).read()
    assert claim is not None and claim.extra["mode"] == "chat"
    store = work_local.LocalStore(work_local.work_root(repo) / "runs" / "1")
    assert not [a for a in store.all() if a.meta.step == taken.step]
    is_locked[0] = False
    assert _finish(repo, taken).outcome == "pass"


def test_done_after_the_chat_claim_expired_still_records(repo, monkeypatch):
    """Nobody took the state meanwhile: the chat's claim is still on file."""
    taken = _take(repo, FakeAgent())
    path = _claims(repo).path
    data = json.loads(path.read_text())
    data["expires"] = 1.0
    path.write_text(json.dumps(data))
    done = _finish(repo, taken)
    assert done.outcome == "pass"


# ---------------------------------------------------------------------------
# A headless run with a chat in the loop
# ---------------------------------------------------------------------------


def test_headless_runs_the_headless_steps_and_stops_at_the_chat_step(repo):
    agent = FakeAgent()
    report = work_run.run("local:1", repo, _opts(agent, "chat"))
    assert [c["step"] for c in agent.calls] == ["research"]
    assert report.state == "planning"
    assert "planning is interactive" in report.reason
    assert "hive" not in _front(repo)  # parked, not needs-input
    taken = _take(repo, agent, "chat")
    assert taken.step == "planning@1/grill"
    assert "Plan Add greeting with me" in taken.prompt
    done = _finish(repo, taken)
    assert done.state == "planning"  # write is left
    with pytest.raises(HiveError) as err:
        _take(repo, agent, "chat")
    assert "write of planning run first" in str(err.value)
    assert "--headless" in (err.value.hint or "")
    again = work_run.run("local:1", repo, _opts(agent, "chat"))
    assert again.state == "review"
    assert [c["step"] for c in agent.calls] == ["research", "write"]


def test_a_parallel_state_runs_its_headless_step_before_the_chat_one(repo):
    agent = FakeAgent()
    with pytest.raises(HiveError) as err:
        _take(repo, agent, "chatparallel")
    assert "planning/lint of planning run first" in str(err.value)
    report = work_run.run("local:1", repo, _opts(agent, "chatparallel"))
    assert [c["step"] for c in agent.calls] == ["planning/lint"]
    assert "planning is interactive" in report.reason
    taken = _take(repo, agent, "chatparallel")
    assert taken.step == "planning@1/planning/grill"
    assert _finish(repo, taken).state == "review"
    assert [c["step"] for c in agent.calls] == ["planning/lint"]


def test_take_points_at_a_waiting_question(repo):
    agent = FakeAgent(verdicts={"build": "ask"})
    work_run.run("local:1", repo, _opts(agent, "agents"))
    with pytest.raises(HiveError) as err:
        _take(repo, agent, "agents")
    assert "waits for an answer" in str(err.value)
    assert 'hive work answer local:1 "<answer>"' in (err.value.hint or "")


# ---------------------------------------------------------------------------
# release and stop
# ---------------------------------------------------------------------------


def test_release_gives_the_state_back(repo):
    taken = _take(repo, FakeAgent())
    assert work_chat.release("local:1", repo, taken.take_id) == "planning@1/planning"
    assert _claims(repo).read() is None
    assert "hive" not in _front(repo)
    with pytest.raises(HiveError):
        work_chat.release("local:1", repo, taken.take_id)


def test_release_refuses_a_runners_claim(repo):
    _claims(repo).acquire(work_local.owner_id("other"), "start", 600)
    with pytest.raises(HiveError) as err:
        work_chat.release("local:1", repo, "abc")
    assert "not by a chat session" in str(err.value)


def test_stop_on_a_chat_claim_sends_no_signal(repo):
    _take(repo, FakeAgent())
    sent = []
    with pytest.raises(HiveError) as err:
        work_control.stop("local:1", repo, kill=lambda pid, sig: sent.append(pid))
    assert sent == []
    assert "hive work release" in (err.value.hint or "")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def test_cli_take_then_done(repo, monkeypatch):
    monkeypatch.chdir(repo)
    monkeypatch.setattr(work_run.work_checks, "startup_checks", lambda a, e: [])
    runner = CycloptsTestRunner()
    result = runner.invoke(app, ["work", "take", "local:1", "-w", "interactive"])
    assert result.exit_code == 0, result.output
    assert "planning@1/planning" in result.output
    assert "plan it" in result.output
    [take_id] = re.findall(r"Take id: (\w+)", result.output)
    assert f"hive work done --ticket local:1 --take {take_id}" in result.output
    summary = repo / "summary.md"
    summary.write_text("Planned.\n")
    result = runner.invoke(
        app,
        ["work", "done", "--ticket", "local:1", "--verdict", "pass",
         "--summary", str(summary)],
    )  # fmt: skip
    assert result.exit_code != 0  # no --take
    result = runner.invoke(
        app,
        ["work", "done", "--ticket", "local:1", "--take", take_id,
         "--verdict", "pass", "--summary", str(summary)],
    )  # fmt: skip
    assert result.exit_code == 0, result.output
    assert "hive work local:1 --headless" in result.output
    assert _claims(repo).read() is None


def test_cli_release(repo, monkeypatch):
    monkeypatch.chdir(repo)
    taken = _take(repo, FakeAgent())
    result = CycloptsTestRunner().invoke(
        app, ["work", "release", "local:1", "--take", taken.take_id]
    )
    assert result.exit_code == 0, result.output
    assert "planning@1/planning" in result.output


def test_cli_done_outside_a_step_without_ticket_fails(monkeypatch):
    monkeypatch.delenv("HIVE_WORK_OUTBOX", raising=False)
    result = CycloptsTestRunner().invoke(app, ["work", "done", "--verdict", "pass"])
    assert result.exit_code != 0


# ---------------------------------------------------------------------------
# The shipped plugin
# ---------------------------------------------------------------------------


def test_plugin_dir_command_prints_the_shipped_plugin(monkeypatch):
    result = CycloptsTestRunner().invoke(app, ["work", "plugin-dir"])
    assert result.exit_code == 0, result.output
    path = Path(result.output.strip())
    assert path == work_chat.plugin_dir()
    assert (path / ".claude-plugin" / "plugin.json").is_file()


def test_plugin_layout():
    root = work_chat.plugin_dir()
    manifest = json.loads((root / ".claude-plugin" / "plugin.json").read_text())
    assert manifest["name"] == "hive"
    assert manifest["description"]
    skill = root / "skills" / "hive-workflow" / "SKILL.md"
    text = skill.read_text()
    assert text.startswith("---\n")
    front = yaml.safe_load(text.split("---\n")[1])
    assert front["name"] == "hive-workflow"
    assert front["description"]
    assert set(front) <= {"name", "description", "argument-hint", "allowed-tools"}


def _plugin_files() -> list[Path]:
    root = work_chat.plugin_dir()
    return [p for p in root.rglob("*") if p.is_file()]


def test_plugin_files_ship_in_the_wheel():
    """Every plugin file matches the wheel's include globs."""
    data = tomllib.loads((ROOT / "pyproject.toml").read_text())
    globs = data["tool"]["hatch"]["build"]["include"]
    files = _plugin_files()
    assert files
    for path in files:
        rel = path.relative_to(ROOT).as_posix()
        assert any(fnmatch.fnmatch(rel, g.replace("**/", "*")) for g in globs), rel


def _hive_work_commands(text: str) -> set[str]:
    return set(re.findall(r"hive work ([a-z][a-z-]+)", text))


def test_the_skill_uses_only_real_hive_work_commands():
    text = (
        work_chat.plugin_dir() / "skills" / "hive-workflow" / "SKILL.md"
    ).read_text()
    used = _hive_work_commands(text)
    assert {
        "take", "done", "move", "comment", "show", "status", "release", "answer"
    } <= used  # fmt: skip
    for name in used:
        result = CycloptsTestRunner().invoke(app, ["work", name, "--help"])
        assert result.exit_code == 0, f"hive work {name}"
    assert "hive ticket new" in text


def test_the_skill_answers_moves_and_comments_on_github_tickets():
    text = (
        work_chat.plugin_dir() / "skills" / "hive-workflow" / "SKILL.md"
    ).read_text()
    assert "local tickets only" not in text
    assert "reply to hive's question comment" not in text
    assert "not a local ticket" not in text
    assert "hive work stop <ref>" in text
    assert "write access" in text


# ---------------------------------------------------------------------------
# hive ticket new
# ---------------------------------------------------------------------------


@pytest.fixture
def plain_repo(temp_git_repo, monkeypatch):
    monkeypatch.chdir(temp_git_repo)
    reset_settings()
    yield temp_git_repo
    reset_settings()


def test_ticket_new_local(plain_repo):
    result = CycloptsTestRunner().invoke(
        app, ["ticket", "new", "Switch dirs\nWithout a restart.", "--source", "local"]
    )
    assert result.exit_code == 0, result.output
    assert result.output.strip().splitlines()[0].startswith("local:1")
    ticket = _tickets(plain_repo).get("1")
    assert ticket.title == "Switch dirs"
    assert "Without a restart." in ticket.body


def test_ticket_new_without_a_source_asks(plain_repo):
    result = CycloptsTestRunner().invoke(app, ["ticket", "new", "Idea"])
    assert result.exit_code != 0
    assert "work.ticket_source" in result.output
    assert not (work_local.work_root(plain_repo) / "tickets").exists()


def test_ticket_new_takes_the_source_from_config(plain_repo):
    (plain_repo / ".hive.yml").write_text("work:\n  ticket_source: local\n")
    reset_settings()
    result = CycloptsTestRunner().invoke(app, ["ticket", "new", "Idea"])
    assert result.exit_code == 0, result.output
    assert result.output.startswith("local:1")


def test_ticket_new_on_github(plain_repo, fake_gh):
    (plain_repo / ".hive.yml").write_text("work:\n  ticket_source: github\n")
    reset_settings()
    fake_gh.script(
        ["gh", "issue", "create"], stdout="https://github.com/o/r/issues/42\n"
    )
    result = CycloptsTestRunner().invoke(app, ["ticket", "new", "Idea\nMore."])
    assert result.exit_code == 0, result.output
    assert result.output.startswith("gh:o/r#42")
    [call] = [c for c in fake_gh.calls if c[:3] == ["gh", "issue", "create"]]
    assert call[call.index("--title") + 1] == "Idea"
    assert call[call.index("--body") + 1] == "More."


def test_ticket_new_names_gh_default_repo_not_origin(plain_repo, fake_gh):
    """In a fork, gh creates the issue upstream: the ref must name that repo,
    or `hive work` would resolve the bare number against origin."""
    subprocess.run(
        ["git", "remote", "add", "origin", "https://github.com/me/fork.git"],
        cwd=plain_repo,
        check=True,
    )
    fake_gh.script(
        ["gh", "issue", "create"],
        stdout="https://github.com/upstream/proj/issues/7\n",
    )
    result = CycloptsTestRunner().invoke(
        app, ["ticket", "new", "Idea", "--source", "github"]
    )
    assert result.exit_code == 0, result.output
    assert result.output.startswith("gh:upstream/proj#7")


def test_ticket_new_github_failure(plain_repo, fake_gh):
    fake_gh.script(["gh", "issue", "create"], stderr="no auth", returncode=1)
    result = CycloptsTestRunner().invoke(
        app, ["ticket", "new", "Idea", "--source", "github"]
    )
    assert result.exit_code != 0
    assert "no auth" in result.output


def test_the_skill_names_the_install_command():
    text = (
        work_chat.plugin_dir() / "skills" / "hive-workflow" / "SKILL.md"
    ).read_text()
    assert "hive work skill install" in text
    assert "ln -s" not in text


def test_the_readme_names_the_install_command():
    text = (Path(__file__).parent.parent / "README.md").read_text()
    assert "hive work skill install" in text
    assert 'ln -s "$(hive work plugin-dir)' not in text
