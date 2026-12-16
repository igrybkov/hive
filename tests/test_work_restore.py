"""`hive work resume` inside Zellij or tmux after a reboot (or after the
multiplexer session was closed): each in-flight ticket's tab comes back in
its worktree, and a step pane that waited for the user comes back on its own
Claude session (services/work_restore.py). Every mux call goes to a
FakeMux; agents are FakeAgent; nothing launches."""

from __future__ import annotations

import dataclasses
import json
import shutil
import socket
import subprocess
from pathlib import Path

import pytest
from conftest import CycloptsTestRunner
from fakes import FakeMux
from test_work_chat import STATES
from test_work_control import ASK_FLOW, AskingAgent
from test_work_run import FakeAgent

from hive_cli.agents import run_claude
from hive_cli.agents.runners import RUNNERS
from hive_cli.app import app
from hive_cli.core.errors import HiveError
from hive_cli.git import worktree_paths
from hive_cli.mux.base import PaneInfo, TabInfo
from hive_cli.services import (
    work_chat,
    work_control,
    work_local,
    work_restore,
    work_run,
    work_tab,
    work_tab_panes,
    worktrees,
)
from hive_cli.work.ports import Claim

HIVE = "/bin/hive"


@pytest.fixture
def repo(temp_git_repo, isolated_worktrees, monkeypatch):
    subprocess.run(
        ["git", "config", "commit.gpgsign", "false"], cwd=temp_git_repo, check=True
    )
    wf = temp_git_repo / ".hive" / "workflows"
    wf.mkdir(parents=True)
    shutil.copy(STATES / "interactive.yml", wf / "interactive.yml")
    (wf / "t.yml").write_text(ASK_FLOW.replace("AGENT", "claude"))
    tickets = _tickets(temp_git_repo)
    for title in ("Add greeting", "Ask first", "Crashed run"):
        tickets.create(title, "x")
    monkeypatch.setattr(work_tab_panes, "boot_mark", lambda: "boot-1")
    # Claude's transcripts: the slug of these long test worktree paths is
    # too long for a file name (run_claude.has_session has its own tests).
    SAVED.clear()
    monkeypatch.setattr(
        run_claude, "has_session", lambda cwd, sid, env: (Path(cwd), sid) in SAVED
    )
    return temp_git_repo


SAVED: set[tuple[Path, str]] = set()


def _tickets(repo):
    return work_local.LocalTickets(work_local.work_root(repo) / "tickets")


def _claims(repo, tid="1"):
    return _tickets(repo).claims(tid)


def _opts(agent, workflow, **kw):
    kw.setdefault("sleep", lambda s: None)
    kw.setdefault("headless", False)
    return work_run.Options(workflow=workflow, runners=RUNNERS, launch=agent, **kw)


def _use(monkeypatch, fake):
    monkeypatch.setattr("hive_cli.mux.get_mux", lambda backend=None: fake)
    return fake


def _worktree(repo, tid):
    ticket = _tickets(repo).get(tid)
    branch = work_run.branch_for(ticket, repo)
    return worktree_paths.compute_worktree_path(branch, repo)


def _transcript(wt, sid):
    SAVED.add((Path(wt), sid))


def _pane_take(repo, monkeypatch, *, transcript=True):
    """Ticket 1 paused at its interactive state, opened in a pane of its
    tab; the pane's argv."""
    fake = _use(monkeypatch, FakeMux(pane_id="p1", session="test"))
    fake.panes = [PaneInfo("p1", "t9", "coordinator", "", "", True, False, False)]
    monkeypatch.setenv(work_tab.TAB_ENV, "local:1")
    got = work_tab.run_here(
        "local:1",
        repo,
        _opts(FakeAgent(), "interactive"),
        lambda o: work_run.run("local:1", repo, o),
        hive=HIVE,
    )
    monkeypatch.delenv(work_tab.TAB_ENV)
    assert got.pane is not None
    [call] = fake.named("new_pane")
    argv = call[1][0]
    sid = _claims(repo).read().extra["pane_session"]
    if transcript:
        _transcript(got.pane.worktree, sid)
    return argv, sid


def _asked(repo):
    """Ticket 2 paused on a question (needs-input)."""
    work_run.run("local:2", repo, _opts(AskingAgent({"implement"}), "t"))
    assert _tickets(repo).get("2").status == "needs-input"


def _crashed(repo):
    """Ticket 3's runner died mid-step: in-progress, a dead claim with the
    step's session, its worktree in place."""
    tickets = _tickets(repo)
    tickets.set_status("3", "in-progress", workflow="t")
    worktrees.provision(work_run.branch_for(tickets.get("3"), repo), repo)
    claims = _claims(repo, "3")
    claim = claims.acquire(f"{socket.gethostname()}:999999:dead", "implement", 600)
    claims.renew(claim, 600, session_id="sess-crashed")


def _reboot(monkeypatch, session="test", boot="boot-2"):
    monkeypatch.setattr(work_tab_panes, "boot_mark", lambda: boot)
    return _use(monkeypatch, FakeMux(pane_id="p1", session=session))


def _split(argv):
    """(env K=V pairs, the command after them) of a step pane's argv."""
    assert argv[:2] == ("/usr/bin/env", "-i")
    pairs = {}
    for i, item in enumerate(argv[2:], start=2):
        if item == "claude":
            return pairs, list(argv[i:])
        key, _, value = item.partition("=")
        pairs[key] = value
    raise AssertionError("no command")


def _by_ref(items):
    return {i.ref: i for i in items}


# ---------------------------------------------------------------------------
# The ticket's "done when"
# ---------------------------------------------------------------------------


def test_a_reboot_brings_back_every_ticket_in_flight(repo, monkeypatch):
    before, sid = _pane_take(repo, monkeypatch)
    _asked(repo)
    _crashed(repo)
    took = _claims(repo).read()
    fake = _reboot(monkeypatch)
    agent = FakeAgent()

    items = work_restore.restore_all(repo, hive=HIVE)

    by_ref = _by_ref(items)
    assert set(by_ref) == {"local:1", "local:2", "local:3"}
    assert by_ref["local:2"].note == work_restore._PAUSED
    assert not any(i.error or i.skipped for i in items)
    tabs = fake.named("new_tab")
    assert len(tabs) == 3
    for _, (spec,), kw in tabs:
        assert kw["focus"] is False and spec.focus is False
        [coordinator] = spec.panes
        assert coordinator.suspended is False  # nothing waits for Enter
        ref = coordinator.command[3]
        assert coordinator.command == tuple(work_tab.coordinator_argv(ref, repo, HIVE))
        assert coordinator.cwd == str(_worktree(repo, ref.split(":")[1]))
    # One step pane: ticket 1's, in its tab, unfocused, on its own session.
    [(_, (argv,), kw)] = fake.named("new_pane")
    assert kw["name"] == took.step
    assert kw["focus"] is False
    assert not kw.get("suspended")
    assert kw["cwd"] == str(_worktree(repo, "1"))
    assert kw["tab_id"] == "tab101"  # ticket 1's: the first tab opened
    env1, cmd1 = _split(before)
    env2, cmd2 = _split(argv)
    assert set(env1) == set(env2)
    for key in ("HIVE_TAKE_ID", "HIVE_TAKE_SESSION", "HIVE_TAKE_TICKET"):
        assert env1[key] == env2[key]
    assert cmd2[:3] == ["claude", "--resume", sid]
    assert cmd2[3:] == cmd1[3:-2]  # the same flags, no prompt
    assert (by_ref["local:1"].pane, by_ref["local:1"].session) == (took.step, sid)
    # The take is ours again, stamped with this boot.
    claim = _claims(repo).read()
    assert claim.owner == took.owner
    assert claim.extra["boot"] == "boot-2"
    assert claim.extra["pane_session"] == sid
    assert claim.extra["mode"] == "chat"
    assert claim.expires > took.expires
    # The crashed run's claim is left for its next runner.
    assert _claims(repo, "3").read().owner.endswith(":999999:dead")
    assert agent.calls == []
    # The coordinators continue: ticket 3's step continues its session, and
    # ticket 2's answer resumes the asking step's own.
    fake3 = FakeAgent()
    assert work_run.run("local:3", repo, _opts(fake3, "t")).finished == "done"
    assert fake3.calls[0]["argv"][:3] == ["claude", "--resume", "sess-crashed"]
    fake2 = FakeAgent()
    work_control.answer("local:2", "a", repo, _opts(fake2, "t"))
    assert fake2.calls[0]["argv"][:3] == ["claude", "--resume", "sess-implement"]


# ---------------------------------------------------------------------------
# Where the pane is now
# ---------------------------------------------------------------------------


def test_a_closed_session_without_reboot_reopens_the_pane(repo, monkeypatch):
    _, sid = _pane_take(repo, monkeypatch)
    fake = _reboot(monkeypatch, boot="boot-1")  # same boot, a new session "test"
    [item] = work_restore.restore_all(repo, hive=HIVE)
    assert item.session == sid
    assert len(fake.named("new_pane")) == 1


def test_a_take_whose_pane_lives_in_another_live_session_is_skipped(repo, monkeypatch):
    _pane_take(repo, monkeypatch)
    fake = _reboot(monkeypatch, session="other", boot="boot-1")
    monkeypatch.setattr(fake, "session_live", lambda s: s in ("other", "test"))
    [item] = work_restore.restore_all(repo, hive=HIVE)
    assert "session test" in item.skipped
    assert not fake.named("new_tab") and not fake.named("new_pane")


def test_a_take_whose_old_session_cannot_be_checked_waits(repo, monkeypatch):
    """A failed lookup (a timeout) is not proof the session closed: a
    second pane would run the same conversation twice."""
    _pane_take(repo, monkeypatch)
    fake = _reboot(monkeypatch, session="other", boot="boot-1")
    monkeypatch.setattr(fake, "session_live", lambda s: None)
    [item] = work_restore.restore_all(repo, hive=HIVE)
    assert "could not tell" in item.skipped
    assert "hive work resume" in item.skipped
    assert not fake.named("new_tab") and not fake.named("new_pane")


def test_a_plain_workflow_paused_at_its_interactive_step_gets_a_neutral_note(
    repo, monkeypatch
):
    from test_work_control import PLAN_FLOW

    (repo / ".hive" / "workflows" / "plan.yml").write_text(PLAN_FLOW)
    work_run.run("local:2", repo, _opts(FakeAgent(), "plan"))
    assert _tickets(repo).get("2").status == "needs-input"
    _reboot(monkeypatch)
    [item] = work_restore.restore_all(repo, hive=HIVE)
    assert item.note == work_restore._PAUSED
    assert "question" not in item.note


def test_a_take_whose_old_session_closed_comes_back_in_this_one(repo, monkeypatch):
    _, sid = _pane_take(repo, monkeypatch)
    fake = _reboot(monkeypatch, session="other", boot="boot-1")
    [item] = work_restore.restore_all(repo, hive=HIVE)
    assert fake.named("session_live") == [("session_live", ("test",), {})]
    assert item.session == sid
    assert len(fake.named("new_pane")) == 1
    assert _claims(repo).read().extra["mux_session"] == "other"


@pytest.mark.parametrize("by", ["command", "title"])
def test_a_live_pane_is_left_alone(repo, monkeypatch, by):
    _pane_take(repo, monkeypatch)
    claim = _claims(repo).read()
    take = work_chat.take_id_of(claim)
    fake = _reboot(monkeypatch, boot="boot-1")
    coordinator = " ".join(work_tab.coordinator_argv("local:1", repo, HIVE))
    command = f"/usr/bin/env -i HIVE_TAKE_ID={take} claude" if by == "command" else ""
    title = claim.step if by == "title" else "claude"
    fake.tabs = [TabInfo("t5", "#1 Add greeting", False)]
    fake.panes = [
        PaneInfo("p1", "t0", "me", "", "", True, False, False),
        PaneInfo("5", "t5", "coordinator", coordinator, "", False, False, False),
        PaneInfo("6", "t5", title, command, "", False, False, False),
    ]
    [item] = work_restore.restore_all(repo, hive=HIVE)
    assert item.action == "focused"
    assert not item.pane
    assert not fake.named("new_pane") and not fake.named("new_tab")
    assert not fake.named("focus_pane")


def test_a_same_named_pane_in_another_tickets_tab_is_not_this_one(repo, monkeypatch):
    """tmux may report a short command: a title matches only in the
    ticket's own tab (another ticket may wait in the same step)."""
    _pane_take(repo, monkeypatch)
    step = _claims(repo).read().step
    fake = _reboot(monkeypatch, boot="boot-1")
    fake.tabs = [TabInfo("t8", "#2 Ask first", False)]
    fake.panes = [
        PaneInfo("p1", "t0", "me", "", "", True, False, False),
        PaneInfo("8", "t8", step, "claude", "/elsewhere", False, False, False),
    ]
    [item] = work_restore.restore_all(repo, hive=HIVE)
    assert item.pane == step
    assert len(fake.named("new_pane")) == 1


def _expire(repo):
    claims = _claims(repo)
    claim = dataclasses.replace(claims.read(), expires=0.0)
    claims.path.write_text(json.dumps(dataclasses.asdict(claim)))


def test_a_take_that_expired_overnight_comes_back(repo, monkeypatch):
    _, sid = _pane_take(repo, monkeypatch)
    _expire(repo)
    owner = _claims(repo).read().owner
    fake = _reboot(monkeypatch)
    [item] = work_restore.restore_all(repo, hive=HIVE)
    assert item.session == sid
    assert len(fake.named("new_pane")) == 1
    claim = _claims(repo).read()
    assert claim.owner == owner
    assert not _claims(repo).stale(claim)


@pytest.mark.parametrize("saved", [True, False])
def test_the_take_is_settled_before_the_tab_starts_its_coordinator(
    repo, monkeypatch, saved
):
    _pane_take(repo, monkeypatch, transcript=saved)
    fake = _reboot(monkeypatch)
    seen = []
    new_tab = fake.new_tab

    def recording(spec, *, focus=True):
        seen.append(_claims(repo).read())
        return new_tab(spec, focus=focus)

    monkeypatch.setattr(fake, "new_tab", recording)
    work_restore.restore_all(repo, hive=HIVE)
    [claim] = seen
    if saved:
        assert claim.extra["boot"] == "boot-2"
    else:
        assert claim is None


def test_a_pane_without_a_saved_session_gives_the_take_back(repo, monkeypatch):
    _pane_take(repo, monkeypatch, transcript=False)
    fake = _reboot(monkeypatch)
    [item] = work_restore.restore_all(repo, hive=HIVE)
    assert "never saved" in item.note
    assert _claims(repo).read() is None
    assert not fake.named("new_pane")
    assert len(fake.named("new_tab")) == 1


def test_a_users_own_chat_take_is_skipped(repo, monkeypatch):
    work_chat.take("local:1", repo, _opts(FakeAgent(), "interactive"))
    fake = _reboot(monkeypatch)
    [item] = work_restore.restore_all(repo, hive=HIVE)
    assert "chat session" in item.skipped
    assert not fake.named("new_tab")


# ---------------------------------------------------------------------------
# Which tickets
# ---------------------------------------------------------------------------


def test_a_live_runner_is_skipped(repo, monkeypatch):
    _crashed(repo)
    claims = _claims(repo, "3")
    claims.release(claims.read())
    claims.acquire(work_local.owner_id("live"), "implement", 600)
    fake = _reboot(monkeypatch)
    [item] = work_restore.restore_all(repo, hive=HIVE)
    assert "running" in item.skipped
    assert not fake.named("new_tab")


def test_no_worktree_no_tab(repo, monkeypatch):
    _tickets(repo).set_status("2", "in-progress", workflow="t")
    fake = _reboot(monkeypatch)
    [item] = work_restore.restore_all(repo, hive=HIVE)
    assert "no worktree" in item.skipped
    assert not fake.named("new_tab")


def test_done_needs_human_and_ready_tickets_get_no_tab(repo, monkeypatch):
    tickets = _tickets(repo)
    tickets.set_status("1", "done")
    tickets.set_status("2", "needs-human")
    fake = _reboot(monkeypatch)
    assert work_restore.restore_all(repo, hive=HIVE) == []
    assert not fake.named("new_tab")


def _as_listed(fake):
    """The tabs and panes the fake multiplexer would list after `fake`'s
    new_tab and new_pane calls."""
    tabs, panes = [], [PaneInfo("p1", "t0", "me", "", "", True, False, False)]
    for op, args, kw in list(fake.calls):
        if op == "new_tab":
            spec = args[0]
            tid = f"tab{len(tabs) + 900}"
            tabs.append(TabInfo(tid, spec.name, False))
            [pane] = spec.panes
            panes.append(
                PaneInfo(
                    f"c{tid}",
                    tid,
                    pane.name,
                    " ".join(pane.command),
                    pane.cwd,
                    False,
                    False,
                    False,
                )  # fmt: skip
            )
            last = tid
        if op == "new_pane":
            panes.append(
                PaneInfo(
                    f"s{len(panes)}",
                    last,
                    kw["name"],
                    " ".join(args[0]),
                    kw["cwd"],
                    False,
                    False,
                    False,
                )  # fmt: skip
            )
    return tabs, panes


def test_resume_twice_changes_nothing(repo, monkeypatch):
    _pane_take(repo, monkeypatch)
    _asked(repo)
    _crashed(repo)
    first = _reboot(monkeypatch)
    work_restore.restore_all(repo, hive=HIVE)
    tabs, panes = _as_listed(first)
    again = _use(monkeypatch, FakeMux(pane_id="p1", session="test"))
    again.tabs, again.panes = tabs, panes
    items = work_restore.restore_all(repo, hive=HIVE)
    assert [i.action for i in items] == ["focused"] * 3
    assert not again.named("new_tab") and not again.named("new_pane")


def test_restore_outside_a_mux_refuses(repo, monkeypatch):
    _use(monkeypatch, None)
    with pytest.raises(HiveError, match="Zellij or tmux"):
        work_restore.restore_all(repo, hive=HIVE)


def test_every_page_lists_a_ticket_once():
    """A GitHub search that shrank starts over from page 1 (turn_page is
    True after the last page), so page 1 is listed twice."""
    from hive_cli.work.ports import Ticket

    def t(tid):
        return Ticket(id=tid, ref=f"gh:a/b#{tid}", source="github", title=tid,
                      body="", status="in-progress")  # fmt: skip

    class Paged:
        pages = [[t("1"), t("2")], [t("1"), t("3")]]
        turned = 0

        def list(self, status=None):
            return self.pages[self.turned]

        def turn_page(self):
            self.turned += 1
            return self.turned < len(self.pages)

    found = work_restore.every_page(Paged())
    assert [x.id for x in found] == ["1", "2", "3"]


# ---------------------------------------------------------------------------
# The command
# ---------------------------------------------------------------------------


def _no_headless(monkeypatch):
    def refuse(*a, **kw):
        raise AssertionError("resume ran headless")

    monkeypatch.setattr(work_control, "resume_all", refuse)


def _headless(monkeypatch):
    seen = []

    def resume_all(root, options, source=None):
        seen.append(source)
        return []

    monkeypatch.setattr(work_control, "resume_all", resume_all)
    return seen


def test_cli_resume_in_a_mux_restores_tabs(repo, monkeypatch):
    _asked(repo)
    _reboot(monkeypatch)
    _no_headless(monkeypatch)
    result = CycloptsTestRunner().invoke(app, ["work", "resume"])
    assert result.exit_code == 0, result.output
    assert "local:2" in result.output
    assert "#2 Ask first" in result.output


def test_cli_resume_headless_in_a_mux_runs_here(repo, monkeypatch):
    _reboot(monkeypatch)
    seen = _headless(monkeypatch)
    result = CycloptsTestRunner().invoke(app, ["work", "resume", "--headless"])
    assert result.exit_code == 0, result.output
    assert seen == [None]


def test_cli_resume_on_the_s3_store_warns_and_runs_here(repo, monkeypatch):
    _reboot(monkeypatch)
    seen = _headless(monkeypatch)
    monkeypatch.setattr(work_tab, "blocked", lambda *a, **kw: "no tab on s3")
    result = CycloptsTestRunner().invoke(app, ["work", "resume"])
    assert result.exit_code == 0, result.output
    assert seen == [None]
    assert "warning: no tab on s3" in result.output


def test_cli_resume_exit_1_on_a_restore_error(repo, monkeypatch):
    _reboot(monkeypatch)
    _no_headless(monkeypatch)
    monkeypatch.setattr(
        work_restore,
        "restore_all",
        lambda *a, **kw: [work_restore.Restored("local:1", error="boom")],
    )
    result = CycloptsTestRunner().invoke(app, ["work", "resume"])
    assert result.exit_code == 1
    assert "local:1" in result.output and "boom" in result.output


def _chat_pane_take(owner):
    marks = {"mode": work_chat.CHAT, work_tab_panes.PANE_SESSION: "sid"}
    return Claim(owner=owner, step="plan", expires=0, extra=marks)


def test_a_pane_take_of_this_mac_before_a_rename_is_not_held(renamed_mac):
    """Ticket local:27: the take names the Mac by its old gethostname()."""
    assert work_restore._held(_chat_pane_take("mac.local:chat:tk"), None) == ""
    why = work_restore._held(_chat_pane_take("pod:chat:tk"), None)
    assert why == "its step pane runs on pod"
