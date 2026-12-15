"""`hive work <ticket>` inside a multiplexer opens the ticket's tab
(services/work_tab.py). Every mux call goes to tests/fakes.py:FakeMux."""

from __future__ import annotations

from pathlib import Path

import pytest
import test_work_chat
from fakes import FakeMux

from hive_cli.mux.base import PaneInfo, TabInfo
from hive_cli.services import work_chat, work_tab

repo = test_work_chat.repo  # the fixture: a states repo with ticket local:1


def _pane(pid, tab, *, command="", cwd="/elsewhere", title="", exited=False):
    return PaneInfo(pid, tab, title, command, cwd, False, exited, False)


@pytest.fixture
def mux(monkeypatch):
    fake = FakeMux(pane_id="1")
    monkeypatch.setattr("hive_cli.mux.get_mux", lambda backend=None: fake)
    return fake


def _coord(repo, ref="local:1", hive="/bin/hive") -> str:
    """A coordinator pane's command as the multiplexer reports it."""
    return " ".join(work_tab.coordinator_argv(ref, repo, hive))


def _worktree(repo) -> Path:
    from hive_cli.services import work_run, work_sources

    sources = work_sources.open_ticket("local:1", repo)
    branch = work_run.branch_for(sources.ticket, repo)
    from hive_cli.git import worktree_paths

    return worktree_paths.compute_worktree_path(branch, repo)


# ---------------------------------------------------------------------------
# mode
# ---------------------------------------------------------------------------


def test_mode_is_off_without_a_multiplexer(monkeypatch):
    monkeypatch.setattr("hive_cli.mux.get_mux", lambda backend=None: None)
    assert work_tab.mode("local:1", {}) == "off"


def test_mode_is_off_for_a_forced_backend_outside_its_session(monkeypatch):
    """`mux.backend: zellij` returns a backend in a plain shell too."""
    fake = FakeMux(pane_id=None)
    monkeypatch.setattr("hive_cli.mux.get_mux", lambda backend=None: fake)
    assert work_tab.mode("local:1", {}) == "off"
    assert work_tab.mode("local:1", {"HIVE_TICKET_TAB": "local:1"}) == "off"


def test_open_tab_focuses_a_live_tmux_coordinator(repo, mux):
    """tmux reports #{pane_start_command}, which may quote the marker."""
    mux.tabs = [TabInfo("@4", "#1 Add greeting", False)]
    start = f"/bin/hive work coordinator 'local:1' --repo '{repo}'"
    mux.panes = [_pane("%9", "@4", command=start, cwd=str(_worktree(repo)))]
    _worktree(repo).mkdir(parents=True, exist_ok=True)
    assert work_tab.open_tab("local:1", repo).action == "focused"
    assert mux.named("focus_pane") == [("focus_pane", ("%9",), {})]


def test_mode_opens_a_tab_in_a_multiplexer(mux):
    assert work_tab.mode("local:1", {}) == "open"


def test_mode_runs_here_in_the_tickets_own_tab(mux):
    assert work_tab.mode("local:1", {"HIVE_TICKET_TAB": "local:1"}) == "here"


def test_mode_elsewhere_in_another_tickets_tab(mux):
    assert work_tab.mode("local:1", {"HIVE_TICKET_TAB": "local:2"}) == "elsewhere"


# ---------------------------------------------------------------------------
# open_tab
# ---------------------------------------------------------------------------


def test_open_tab_creates_the_tab_in_the_provisioned_worktree(repo, mux):
    opened = work_tab.open_tab("local:1", repo)
    [call] = mux.named("new_tab")
    spec = call[1][0]
    assert spec.name == "#1 Add greeting"
    assert call[2]["focus"] is True
    [pane] = spec.panes
    assert Path(pane.cwd).is_dir()
    assert Path(pane.cwd) == opened.worktree
    assert pane.command[1:] == ("work", "coordinator", "local:1", "--repo", str(repo))
    assert (opened.action, opened.name, opened.ref) == (
        "created",
        "#1 Add greeting",
        "local:1",
    )
    assert not mux.named("new_pane")


def test_open_tab_focuses_a_live_coordinator(repo, mux):
    mux.tabs = [TabInfo("t7", "#1 Add greeting", False)]
    mux.panes = [_pane("8", "t7", command=_coord(repo), cwd="")]  # no cwd reported
    opened = work_tab.open_tab("local:1", repo)
    assert mux.named("focus_pane") == [("focus_pane", ("8",), {})]
    assert not mux.named("new_tab") and not mux.named("new_pane")
    assert opened.action == "focused"


def test_open_tab_reopens_an_exited_coordinator_in_its_tab(repo, mux):
    mux.tabs = [TabInfo("t7", "#1 Add greeting", False)]
    mux.panes = [_pane("8", "t7", command=_coord(repo), cwd="", exited=True)]
    opened = work_tab.open_tab("local:1", repo, hive="/opt/hive")
    [call] = mux.named("new_pane")
    assert call[2]["tab_id"] == "t7"
    assert call[2]["focus"] is True
    assert call[2]["name"] == "coordinator"
    assert list(call[1][0]) == work_tab.coordinator_argv("local:1", repo, "/opt/hive")
    assert not mux.named("new_tab")
    assert opened.action == "coordinator"


def test_open_tab_matches_a_tab_by_its_worktree(repo, mux):
    """No marker (list-panes may not show the full command): the cwd says."""
    mux.tabs = [TabInfo("t7", "#1 Add greeting", False)]
    mux.panes = [_pane("8", "t7", cwd=str(_worktree(repo)))]
    _worktree(repo).mkdir(parents=True, exist_ok=True)
    assert work_tab.open_tab("local:1", repo).action == "coordinator"


def test_open_tab_ignores_another_repos_tab_of_the_same_id(repo, mux):
    mux.tabs = [TabInfo("t7", "#1 Other", False)]
    mux.panes = [
        _pane("8", "t7", command=_coord(repo, "local:10")),
        _pane("9", "t7", cwd="/another/repo"),
    ]
    assert work_tab.open_tab("local:1", repo).action == "created"
    assert len(mux.named("new_tab")) == 1


def test_open_tab_ignores_another_repos_tab_of_the_same_ref(repo, mux):
    """Every repo has a local:1: the same marker in another worktree is
    another ticket."""
    mux.tabs = [TabInfo("t7", "#1 Add greeting", False)]
    marker = _coord(Path("/repo-a"))
    mux.panes = [_pane("8", "t7", command=marker, cwd="/repo-a/wt/local-1")]
    assert work_tab.open_tab("local:1", repo).action == "created"
    assert not mux.named("focus_pane")


def test_two_repos_local_refs_do_not_collide_without_a_cwd(repo, mux):
    """Zellij may report no pane cwd: the repo in the command tells two
    repos' `local:1` coordinators apart."""
    mux.tabs = [
        TabInfo("t1", "#1 Add greeting", False),
        TabInfo("t2", "#1 Add greeting", False),
    ]
    mux.panes = [
        _pane("8", "t1", command=_coord(Path("/other/repo")), cwd=""),
        _pane("9", "t2", command=_coord(repo), cwd=""),
    ]
    assert work_tab.open_tab("local:1", repo).action == "focused"
    assert mux.named("focus_pane") == [("focus_pane", ("9",), {})]


def test_another_repos_coordinator_alone_is_not_this_tab(repo, mux):
    mux.tabs = [TabInfo("t1", "#1 Add greeting", False)]
    mux.panes = [_pane("8", "t1", command=_coord(Path("/other/repo")), cwd="")]
    assert work_tab.open_tab("local:1", repo).action == "created"
    assert not mux.named("focus_pane")


def test_a_tab_that_opened_without_printing_its_id_is_no_failure(
    repo, mux, monkeypatch
):
    def new_tab(spec, focus=True):
        mux.tabs = [TabInfo("t3", spec.name, True)]
        command = " ".join(spec.panes[0].command)
        mux.panes = [_pane("4", "t3", command=command, cwd=spec.panes[0].cwd)]
        return None

    monkeypatch.setattr(mux, "new_tab", new_tab)
    assert work_tab.open_tab("local:1", repo).action == "created"


def test_open_tab_fails_when_the_multiplexer_refuses(repo, mux, monkeypatch):
    monkeypatch.setattr(mux, "new_tab", lambda spec, focus=True: None)
    with pytest.raises(work_tab.HiveError) as err:
        work_tab.open_tab("local:1", repo)
    assert "could not open a tab for local:1" in str(err.value)


def test_open_tab_unfocused_creates_the_tab_without_focus(repo, mux):
    opened = work_tab.open_tab("local:1", repo, focus=False)
    [call] = mux.named("new_tab")
    assert call[2]["focus"] is False
    assert call[1][0].focus is False
    assert opened.tab_id == "tab101"


def test_open_tab_unfocused_leaves_a_live_coordinator_alone(repo, mux):
    mux.tabs = [TabInfo("t7", "#1 Add greeting", False)]
    mux.panes = [_pane("8", "t7", command=_coord(repo), cwd="")]
    opened = work_tab.open_tab("local:1", repo, focus=False)
    assert not mux.named("focus_pane")
    assert (opened.action, opened.tab_id) == ("focused", "t7")


def test_open_tab_unfocused_reopens_an_exited_coordinator(repo, mux):
    mux.tabs = [TabInfo("t7", "#1 Add greeting", False)]
    mux.panes = [_pane("8", "t7", command=_coord(repo), cwd="", exited=True)]
    opened = work_tab.open_tab("local:1", repo, focus=False)
    [call] = mux.named("new_pane")
    assert call[2]["focus"] is False
    assert (opened.action, opened.tab_id) == ("coordinator", "t7")


def test_a_tab_found_after_opening_gives_its_id(repo, mux, monkeypatch):
    def new_tab(spec, focus=True):
        mux.tabs = [TabInfo("t3", spec.name, True)]
        command = " ".join(spec.panes[0].command)
        mux.panes = [_pane("4", "t3", command=command, cwd=spec.panes[0].cwd)]
        return None

    monkeypatch.setattr(mux, "new_tab", new_tab)
    assert work_tab.open_tab("local:1", repo).tab_id == "t3"


# ---------------------------------------------------------------------------
# coordinator_argv, coordinator_env, claude_argv
# ---------------------------------------------------------------------------


def test_coordinator_argv_runs_hive_and_names_ticket_and_repo(tmp_path):
    """The pane filters its own environment: the argv carries no env."""
    argv = work_tab.coordinator_argv("local:1", tmp_path, "/opt/hive")
    assert argv == ["/opt/hive", "work", "coordinator", "local:1"] + [
        "--repo",
        str(tmp_path),
    ]


def test_coordinator_env_drops_server_only_names_and_sets_the_marker():
    """Zellij starts the pane with its server's environment: names the
    caller never had (AWS keys, a parent Claude's) are dropped here."""
    env = {
        "PATH": "/bin",
        "ZELLIJ": "0",
        "CLAUDECODE": "1",
        "CLAUDE_CODE_ENTRYPOINT": "cli",
        "CLAUDE_CODE_OAUTH_TOKEN": "t",
        "AWS_BEARER_TOKEN_BEDROCK": "t",
        "AWS_REGION": "r",
        "GH_TOKEN": "t",
        "GITHUB_TOKEN": "t",
        "HIVE_GITHUB_APP_KEY": "k",
        "HIVE_WORK_STEP": "s",
        "HIVE_TAKE_ID": "x",
        "HIVE_PANE_SOCK": "/s",
        "HIVE_TICKET_TAB": "local:9",
    }
    names = set(work_tab.coordinator_env("local:1", env))
    assert names == {
        "PATH",
        "ZELLIJ",
        "CLAUDE_CODE_OAUTH_TOKEN",
        "HIVE_TICKET_TAB",
    }


def test_coordinator_env_marks_the_ticket_on_an_empty_env():
    assert set(work_tab.coordinator_env("local:1", {})) == {"HIVE_TICKET_TAB"}


def test_claude_argv_runs_the_skill_with_hives_plugin():
    argv = work_tab.claude_argv("local:1")
    assert argv[0] == "claude"
    assert argv[argv.index("--plugin-dir") + 1] == str(work_chat.plugin_dir())
    assert argv[argv.index("--allowedTools") + 1] == work_tab.COORDINATOR_TOOLS
    # `--` ends Claude's variadic --allowedTools list before the prompt.
    assert argv[-2:] == ["--", "/hive:hive-workflow continue local:1"]


def test_no_tab_on_the_s3_artifact_store(repo, mux, monkeypatch):
    """The tab's agents get no AWS keys, and a pane's `done` would need
    them: fall back to running here before anything is taken."""
    from fake_s3 import S3_CONFIG

    from hive_cli.config import reset_settings

    (repo / ".hive.yml").write_text(S3_CONFIG)
    monkeypatch.chdir(repo)
    reset_settings()
    assert "s3 artifact store" in (work_tab.blocked() or "")
    assert work_tab.mode("local:1", {}) == "off"
    assert work_tab.mode("local:1", {"HIVE_TICKET_TAB": "local:1"}) == "off"


def test_the_local_store_is_not_blocked(mux):
    assert work_tab.blocked() is None


def test_the_tab_marker_never_reaches_an_agent_step():
    from hive_cli.agents.runner import clean_env

    env = {"PATH": "/bin", "HIVE_TICKET_TAB": "local:1", "HIVE_TAKE_ID": "x"}
    assert set(clean_env(env)) == {"PATH"}


def test_no_tab_for_a_gitea_ticket(mux):
    """The coordinator gets no HIVE_GITEA_TOKEN, and its `hive work` calls
    on the ticket would need it: run here instead."""
    assert "Gitea tickets" in (work_tab.blocked("gitea:acme/widgets#7") or "")
    assert work_tab.mode("gitea:acme/widgets#7", {}) == "off"
    assert work_tab.blocked("local:1") is None
    assert work_tab.mode("local:1", {}) == "open"


# ---------------------------------------------------------------------------
# --workflow
# ---------------------------------------------------------------------------


def test_coordinator_argv_appends_the_workflow(tmp_path):
    argv = work_tab.coordinator_argv("local:1", tmp_path, "/opt/hive", "bugfix")
    assert argv == [
        *work_tab.coordinator_argv("local:1", tmp_path, "/opt/hive"),
        "--workflow",
        "bugfix",
    ]


def test_claude_argv_passes_the_workflow_in_the_prompt():
    argv = work_tab.claude_argv("local:1", "bugfix")
    assert argv[-2:] == ["--", "/hive:hive-workflow continue local:1 --workflow bugfix"]
    assert work_tab.claude_argv("local:1", None) == work_tab.claude_argv("local:1")


def test_open_tab_with_a_workflow_creates_the_tab_with_the_flag(repo, mux):
    work_tab.open_tab("local:1", repo, workflow="bugfix")
    [call] = mux.named("new_tab")
    [pane] = call[1][0].panes
    assert pane.command[-2:] == ("--workflow", "bugfix")


def test_open_tab_finds_a_coordinator_started_with_a_workflow(repo, mux):
    mux.tabs = [TabInfo("t7", "#1 Add greeting", False)]
    command = " ".join(
        work_tab.coordinator_argv("local:1", repo, "/bin/hive", "bugfix")
    )
    mux.panes = [_pane("8", "t7", command=command, cwd="")]
    assert work_tab.open_tab("local:1", repo).action == "focused"


def test_open_tab_with_a_workflow_and_a_live_coordinator_focuses_and_warns(repo, mux):
    mux.tabs = [TabInfo("t7", "#1 Add greeting", False)]
    mux.panes = [_pane("8", "t7", command=_coord(repo), cwd="")]
    lines: list[str] = []
    opened = work_tab.open_tab("local:1", repo, progress=lines.append, workflow="x")
    assert opened.action == "focused"
    assert lines[-1] == (
        "warning: the tab's coordinator is running already: "
        "workflow x was not passed to it"
    )


# ---------------------------------------------------------------------------
# open_pane
# ---------------------------------------------------------------------------


def test_open_pane_into_the_ticket_tab_with_the_marker(repo, mux, tmp_path):
    mux.tabs = [TabInfo("t7", "#1 Add greeting", False)]
    mux.panes = [_pane("8", "t7", command=_coord(repo), cwd="")]
    where = work_tab.open_pane(
        "local:1", repo, ["/opt/hive", "work", "answer", "local:1", "pg"],
        name="answer local:1", wt=tmp_path, marker=True,
    )  # fmt: skip
    assert where == "ticket"
    [call] = mux.named("new_pane")
    assert call[1][0] == (
        "/usr/bin/env", "HIVE_TICKET_TAB=local:1",
        "/opt/hive", "work", "answer", "local:1", "pg",
    )  # fmt: skip
    assert call[2]["tab_id"] == "t7" and call[2]["focus"] is True
    assert call[2]["cwd"] == str(tmp_path) and call[2]["name"] == "answer local:1"
    assert not mux.named("new_tab")


def test_open_pane_into_the_current_tab_when_no_ticket_tab(repo, mux, tmp_path):
    where = work_tab.open_pane(
        "local:1", repo, ["hive", "work", "show", "local:1"], name="show",
        wt=tmp_path / "gone", marker=True,
    )  # fmt: skip
    assert where == "current"
    [call] = mux.named("new_pane")
    assert call[1][0] == ("hive", "work", "show", "local:1")
    assert call[2]["tab_id"] is None and call[2]["cwd"] == str(repo)
    assert not mux.named("new_tab")
    assert call[2]["close_on_exit"] is False


def test_open_pane_can_close_with_its_command(repo, mux):
    work_tab.open_pane("local:1", repo, ["hive"], name="x", close_on_exit=True)
    [call] = mux.named("new_pane")
    assert call[2]["close_on_exit"] is True


def test_open_pane_outside_a_session_raises(repo, monkeypatch):
    from hive_cli.core.errors import HiveError

    monkeypatch.setattr("hive_cli.mux.get_mux", lambda backend=None: None)
    with pytest.raises(HiveError):
        work_tab.open_pane("local:1", repo, ["hive"], name="x")


def test_open_pane_raises_when_the_mux_refuses(repo, mux, monkeypatch):
    from hive_cli.core.errors import HiveError

    monkeypatch.setattr(mux, "new_pane", lambda argv, **kw: None)
    with pytest.raises(HiveError, match="could not open a pane"):
        work_tab.open_pane("local:1", repo, ["hive"], name="x")


def test_ticket_id_of():
    assert work_tab.ticket_id_of("local:7") == "7"
    assert work_tab.ticket_id_of("gh:o/r#12") == "12"
    assert work_tab.ticket_id_of("#12") == "12"


APP_IDENTITY = (
    "work:\n  forge_identity:\n    mode: github_app\n    app_id: 1\n"
    "    private_key_env: {name}\n"
)


def _app_identity(repo, monkeypatch, name="ACME_APP_PEM"):
    from hive_cli.config import reset_settings

    (repo / ".hive.yml").write_text(APP_IDENTITY.format(name=name))
    monkeypatch.chdir(repo)
    reset_settings()


@pytest.mark.parametrize("name", ["ACME_APP_PEM", "HIVE_WORK_APP_KEY"])
def test_the_coordinator_never_gets_the_app_key(repo, monkeypatch, name):
    _app_identity(repo, monkeypatch, name)
    env = {"PATH": "/bin", name: "k", "LANG": "C"}
    names = set(work_tab.coordinator_env("local:1", env))
    assert name not in names and {"PATH", "LANG"} <= names


def test_no_tab_for_a_github_ticket_as_a_github_app(repo, mux, monkeypatch):
    """The coordinator and the step panes never get the app's key, and
    their `hive work` calls on a GitHub ticket would need it: run here."""
    _app_identity(repo, monkeypatch)
    for ref in ("gh:acme/widgets#7", "#7", "7"):
        assert "GitHub App" in (work_tab.blocked(ref) or "")
        assert work_tab.mode(ref, {}) == "off"
    # resume: by its ticket source (local tickets keep their tabs).
    assert work_tab.blocked() is None
    assert work_tab.blocked(source="local") is None
    assert "GitHub App" in (work_tab.blocked(source="github") or "")
    assert work_tab.blocked("local:1") is None
    assert work_tab.mode("local:1", {}) == "open"


def test_a_fresh_coordinator_in_a_worktree_reads_the_key_name_from_the_repo(
    repo, tmp_path, monkeypatch
):
    """The ignored .hive.local.yml lives in the main checkout only: the
    coordinator (cwd: the worktree, no such file) still strips the key
    named there, read through --repo."""
    from hive_cli.config import reset_settings

    (repo / ".hive.local.yml").write_text(APP_IDENTITY.format(name="ACME_APP_PEM"))
    worktree = tmp_path / "wt"
    (worktree / ".git").mkdir(parents=True)
    monkeypatch.chdir(worktree)
    reset_settings()
    env = {"PATH": "/bin", "ACME_APP_PEM": "k"}
    assert "ACME_APP_PEM" in work_tab.coordinator_env("local:1", env)  # cwd only
    names = set(work_tab.coordinator_env("local:1", env, repo))
    assert names == {"PATH", "HIVE_TICKET_TAB"}
    reset_settings()


def test_the_coordinator_command_strips_the_repos_key(repo, tmp_path, monkeypatch):
    import os

    from conftest import CycloptsTestRunner

    from hive_cli.app import app
    from hive_cli.config import reset_settings

    (repo / ".hive.local.yml").write_text(APP_IDENTITY.format(name="ACME_APP_PEM"))
    worktree = tmp_path / "wt"
    (worktree / ".git").mkdir(parents=True)
    monkeypatch.chdir(worktree)
    reset_settings()
    monkeypatch.setenv("ACME_APP_PEM", "k")
    seen = []
    monkeypatch.setattr(os, "execvpe", lambda f, argv, env: seen.append(set(env)))
    args = ["work", "coordinator", "local:1", "--repo", str(repo)]
    CycloptsTestRunner().invoke(app, args)
    (names,) = seen
    assert "ACME_APP_PEM" not in names and "HIVE_TICKET_TAB" in names
    reset_settings()
