"""`hive work <ref>` run in place in the ticket's own tab (the coordinator
runs it): agent steps get viewer panes, and an interactive state opens in
a focused pane that `hive work done` finishes. Every mux call goes to a
FakeMux; agents are FakeAgent."""

from __future__ import annotations

import re
import shutil
import subprocess
import uuid

import pytest
from conftest import CycloptsTestRunner
from fakes import FakeMux
from test_work_chat import STATES, _claims, _front, _opts
from test_work_run import FakeAgent

from hive_cli.app import app
from hive_cli.mux.base import PaneInfo
from hive_cli.services import work_chat, work_local, work_run, work_tab, work_tab_panes

PLAIN = """
steps:
  - {name: implement, agent: claude, prompt: do it}
  - {name: plan, agent: claude, mode: interactive, prompt: plan it}
"""


@pytest.fixture
def repo(temp_git_repo, isolated_worktrees):
    subprocess.run(
        ["git", "config", "commit.gpgsign", "false"], cwd=temp_git_repo, check=True
    )
    wf = temp_git_repo / ".hive" / "workflows"
    wf.mkdir(parents=True)
    for name in ("interactive", "agents"):
        shutil.copy(STATES / f"{name}.yml", wf / f"{name}.yml")
    (wf / "plain.yml").write_text(PLAIN)
    root = work_local.work_root(temp_git_repo)
    work_local.LocalTickets(root / "tickets").create("Add greeting", "Say hi.")
    return temp_git_repo


class TabMux(FakeMux):
    """This process's pane p1 sits in tab t9."""

    def __init__(self, **kw):
        super().__init__(pane_id="p1", **kw)
        self.panes = [PaneInfo("p1", "t9", "coordinator", "", "", True, False, False)]


@pytest.fixture
def mux(monkeypatch):
    fake = TabMux()
    monkeypatch.setattr("hive_cli.mux.get_mux", lambda backend=None: fake)
    monkeypatch.setenv("HIVE_TICKET_TAB", "local:1")
    monkeypatch.setattr(work_tab_panes, "boot_mark", lambda: "boot-1")
    return fake


def _here(repo, agent, workflow, **kw):
    opts = _opts(agent, workflow, headless=False, **kw)
    return work_tab.run_here(
        "local:1",
        repo,
        opts,
        lambda o: work_run.run("local:1", repo, o),
        hive="/bin/hive",
    )


def _env_names(argv) -> dict[str, str]:
    """The K=V pairs between `/usr/bin/env -i` and the command."""
    assert argv[:2] == ("/usr/bin/env", "-i")
    out = {}
    for item in argv[2:]:
        if "=" not in item or item.startswith("-"):
            break
        key, _, value = item.partition("=")
        out[key] = value
    return out


# ---------------------------------------------------------------------------
# Interactive steps in panes
# ---------------------------------------------------------------------------


def test_an_interactive_state_opens_in_a_focused_pane(repo, mux, monkeypatch):
    monkeypatch.setenv("GH_TOKEN", "secret")
    agent = FakeAgent()
    got = _here(repo, agent, "interactive")
    assert got.report.finished is None
    assert got.pane is not None
    assert work_chat.is_chat(_claims(repo).read())
    [call] = [c for c in mux.named("new_pane") if c[2]["focus"]]
    argv, kw = call[1][0], call[2]
    assert kw["tab_id"] == "t9"
    assert kw["cwd"] == str(got.pane.worktree)
    env = _env_names(argv)
    assert {"HIVE_TAKE_TICKET", "HIVE_TAKE_ID", "HIVE_TAKE_SESSION"} <= set(env)
    assert "GH_TOKEN" not in env
    assert env["HIVE_TAKE_ID"] == got.pane.take_id
    session = argv[argv.index("--session-id") + 1]
    assert str(uuid.UUID(session)) == session
    assert env["HIVE_TAKE_SESSION"] == session
    assert argv[-2] == "--"  # the tool lists must not swallow the prompt
    assert argv[-1].endswith(work_tab_panes.PANE_NOTE)
    assert agent.calls == []


def test_an_interactive_pane_records_its_session_in_the_take(repo, mux):
    got = _here(repo, FakeAgent(), "interactive")
    [call] = [c for c in mux.named("new_pane") if c[2]["focus"]]
    env = _env_names(call[1][0])
    extra = _claims(repo).read().extra
    assert extra["pane_session"] == env["HIVE_TAKE_SESSION"]
    assert extra["boot"] == "boot-1"
    assert extra["mux_session"] == "test"
    assert extra["mode"] == "chat"
    assert got.pane is not None


def test_a_chat_take_records_no_pane_marks(repo):
    from test_work_chat import _take

    _take(repo, FakeAgent())
    extra = _claims(repo).read().extra
    assert not {"pane_session", "boot", "mux_session"} & set(extra)


def test_a_pane_that_does_not_open_gives_the_take_back(repo, mux, monkeypatch):
    monkeypatch.setattr(mux, "new_pane", lambda argv, **kw: None)
    lines: list[str] = []
    got = _here(repo, FakeAgent(), "interactive", progress=lines.append)
    assert got.pane is None
    assert got.report.finished is None
    assert any("could not open a pane" in line for line in lines)
    assert _claims(repo).read() is None


def test_a_plain_workflow_still_pauses_at_its_interactive_step(repo, mux):
    agent = FakeAgent()
    got = _here(repo, agent, "plain")
    assert got.pane is None
    assert got.report.finished is None
    assert got.report.waiting == ("plan",)
    assert not [c for c in mux.named("new_pane") if c[2]["focus"]]
    assert _claims(repo).read() is None


def test_done_in_a_step_pane_finishes_the_take(repo, mux, monkeypatch):
    got = _here(repo, FakeAgent(), "interactive")
    taken = got.pane
    monkeypatch.chdir(taken.worktree)
    monkeypatch.setenv("HIVE_TAKE_TICKET", "local:1")
    monkeypatch.setenv("HIVE_TAKE_ID", taken.take_id)
    monkeypatch.setenv("HIVE_TAKE_SESSION", str(uuid.uuid4()))
    summary = repo / "summary.md"
    summary.write_text("Planned.\n")
    result = CycloptsTestRunner().invoke(
        app, ["work", "done", "--verdict", "pass", "--summary", str(summary)]
    )
    assert result.exit_code == 0, result.output
    assert "Tell the coordinator" in result.output
    assert _claims(repo).read() is None
    assert _front(repo)["status"] == "review"
    store = work_local.LocalStore(work_local.work_root(repo) / "runs" / "1")
    [art] = [a for a in store.all() if a.meta.step == "planning@1/planning"]
    assert art.meta.session_id is None  # no such Claude transcript


def test_ask_in_a_step_pane_points_at_the_chat(monkeypatch):
    monkeypatch.setenv("HIVE_TAKE_ID", "abc")
    result = CycloptsTestRunner().invoke(app, ["work", "ask", "which?"])
    assert result.exit_code == 1
    assert "ask them directly" in result.output


# ---------------------------------------------------------------------------
# Headless step panes
# ---------------------------------------------------------------------------


def test_agent_steps_get_viewer_panes_and_the_callers_hook_still_runs(repo, mux):
    seen: list[str] = []
    got = _here(repo, FakeAgent(), "plain", on_event=lambda s, e: seen.append(s))
    assert seen == ["implement"]
    [call] = mux.named("new_pane")
    argv = ("/bin/hive", "work", "follow", "local:1", "--step", "implement")
    assert call[1][0] == argv
    assert call[2]["focus"] is False
    assert call[2]["tab_id"] == "t9"
    assert call[2]["name"] == "implement"
    assert got.report.waiting == ("plan",)


def test_viewers_are_skipped_when_the_tab_is_unknown(repo, monkeypatch):
    fake = FakeMux(pane_id="nowhere")
    monkeypatch.setattr("hive_cli.mux.get_mux", lambda backend=None: fake)
    lines: list[str] = []
    _here(repo, FakeAgent(), "plain", progress=lines.append)
    assert not fake.named("new_pane")
    assert any("tab was not found" in line for line in lines)


# ---------------------------------------------------------------------------
# The skill
# ---------------------------------------------------------------------------


def test_the_skill_has_an_in_tab_section():
    text = (
        work_chat.plugin_dir() / "skills" / "hive-workflow" / "SKILL.md"
    ).read_text()
    assert "HIVE_TICKET_TAB" in text
    assert "Never run `hive work take` here" in text
    assert '--session "${CLAUDE_SESSION_ID}"' in text
    assert "hive work watch <ref> --until-stop" in text
    assert "without `--until-stop`" in text
    assert "waits in a pane of this tab" in text


# ---------------------------------------------------------------------------
# CLI routing
# ---------------------------------------------------------------------------


@pytest.fixture
def cli(repo, monkeypatch):
    monkeypatch.chdir(repo)
    monkeypatch.setattr(work_run.work_checks, "startup_checks", lambda a, e: [])
    agent = FakeAgent()
    real = work_run.Options

    def options(*a, **kw):
        return real(*a, **{**kw, "launch": agent, "sleep": lambda s: None})

    monkeypatch.setattr(work_run, "Options", options)
    return agent


def _invoke(*args):
    return CycloptsTestRunner().invoke(app, ["work", *args])


def test_cli_bare_start_in_a_mux_opens_the_tab(cli, monkeypatch):
    fake = FakeMux()
    monkeypatch.setattr("hive_cli.mux.get_mux", lambda backend=None: fake)
    result = _invoke("local:1", "-w", "agents")
    assert result.exit_code == 0, result.output
    # --workflow is not bare: it runs here
    assert not fake.named("new_tab")
    result = _invoke("local:1")
    assert result.exit_code == 0, result.output
    assert "Opened tab #1 Add greeting" in result.output
    assert len(fake.named("new_tab")) == 1


def test_cli_here_and_headless_run_in_place(cli, monkeypatch):
    fake = FakeMux()
    monkeypatch.setattr("hive_cli.mux.get_mux", lambda backend=None: fake)
    result = _invoke("local:1", "--here", "-w", "interactive")
    assert "Opened tab" not in result.output
    assert re.search(r"planning", result.output)
    result = _invoke("local:1", "--headless")
    assert "Opened tab" not in result.output
    assert not fake.named("new_tab")
    assert cli.calls == []  # the interactive state stops a headless run


def test_cli_outside_a_mux_runs_as_before(cli, monkeypatch):
    built: list[int] = []

    def none(backend=None):
        built.append(1)

    monkeypatch.setattr("hive_cli.mux.get_mux", none)
    result = _invoke("local:1", "-w", "interactive")
    assert "Opened tab" not in result.output
    assert "planning" in result.output


def test_cli_bare_start_with_a_forced_backend_outside_it_runs_here(cli, monkeypatch):
    calls: list[list[str]] = []
    monkeypatch.setattr(
        "hive_cli.mux.zellij.backend._run", lambda argv: calls.append(argv)
    )
    monkeypatch.setenv("HIVE_MUX_BACKEND", "zellij")  # no ZELLIJ_PANE_ID
    result = _invoke("local:1")
    assert "Opened tab" not in result.output
    assert "paused:" in result.output
    assert calls == []


def test_cli_bare_start_on_a_blocked_store_warns_and_runs_here(cli, monkeypatch):
    fake = FakeMux()
    monkeypatch.setattr("hive_cli.mux.get_mux", lambda backend=None: fake)
    monkeypatch.setattr(work_tab, "blocked", lambda ref=None: "no tab on this store")
    result = _invoke("local:1")
    assert "warning: no tab on this store" in result.output
    assert "paused:" in result.output
    assert not fake.named("new_tab") and not fake.named("new_pane")


def test_cli_bare_start_on_a_gitea_ticket_runs_here(cli, monkeypatch):
    """The coordinator would get no HIVE_GITEA_TOKEN: no tab, run here (and
    here it stops at the missing work.gitea config)."""
    fake = FakeMux()
    monkeypatch.setattr("hive_cli.mux.get_mux", lambda backend=None: fake)

    def no_tab(*a, **kw):
        raise AssertionError("open_tab called for a Gitea ticket")

    ran: list[str] = []
    real_run = work_run.run

    def spy(ref, *a, **kw):
        ran.append(ref)
        return real_run(ref, *a, **kw)

    monkeypatch.setattr(work_tab, "open_tab", no_tab)
    monkeypatch.setattr(work_run, "run", spy)
    result = _invoke("gitea:acme/widgets#7")
    assert "warning: the ticket tab does not work with Gitea tickets" in result.output
    assert ran == ["gitea:acme/widgets#7"]  # run here, in this process
    assert "work.gitea.url" in result.output
    assert not fake.named("new_tab") and not fake.named("new_pane")


def test_cli_in_the_tickets_tab_opens_the_step_pane(cli, mux):
    result = _invoke("local:1", "-w", "interactive")
    assert result.exit_code == 0, result.output
    assert "Opened planning@1/planning in a pane" in result.output
    assert "hive work local:1` again" in result.output
    assert "hive work approve" not in result.output  # the run's stale reason
    assert "waits in a pane of this tab" in result.output
    assert len([c for c in mux.named("new_pane") if c[2]["focus"]]) == 1


# ---------------------------------------------------------------------------
# hive work coordinator (the tab's first pane)
# ---------------------------------------------------------------------------


def _exec_calls(monkeypatch) -> list[tuple]:
    calls: list[tuple] = []
    monkeypatch.setattr(
        "hive_cli.commands.work_tab.os.execvpe",
        lambda file, argv, env: calls.append((file, argv, env)),
    )
    return calls


def test_cli_coordinator_execs_claude_with_its_own_filtered_env(tmp_path, monkeypatch):
    """The pane's own environment (Zellij's server's) is the one filtered."""
    calls = _exec_calls(monkeypatch)
    monkeypatch.setenv("AWS_BEARER_TOKEN_BEDROCK", "t")
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setenv("GH_TOKEN", "t")
    monkeypatch.delenv("HIVE_TICKET_TAB", raising=False)
    result = _invoke("coordinator", "local:1", "--repo", str(tmp_path))
    assert result.exit_code == 0, result.output
    [(file, argv, env)] = calls
    assert file == "claude"
    assert argv == work_tab.claude_argv("local:1")
    assert "HIVE_TICKET_TAB" in env and "PATH" in env
    assert not {"AWS_BEARER_TOKEN_BEDROCK", "CLAUDECODE", "GH_TOKEN"} & set(env)


def test_cli_coordinator_passes_workflow_to_claude(tmp_path, monkeypatch):
    calls = _exec_calls(monkeypatch)
    args = ("coordinator", "local:1", "--repo", str(tmp_path), "--workflow", "bugfix")
    result = _invoke(*args)
    assert result.exit_code == 0, result.output
    [(_file, argv, _env)] = calls
    assert argv == work_tab.claude_argv("local:1", "bugfix")
    assert argv[-1] == "/hive:hive-workflow continue local:1 --workflow bugfix"


def test_cli_coordinator_reports_a_missing_claude(tmp_path, monkeypatch):
    def missing(file, argv, env):
        raise FileNotFoundError(2, "No such file or directory", file)

    monkeypatch.setattr("hive_cli.commands.work_tab.os.execvpe", missing)
    result = _invoke("coordinator", "local:1", "--repo", str(tmp_path))
    assert result.exit_code != 0
    assert "could not start claude" in result.output
