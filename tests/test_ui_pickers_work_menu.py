"""ui/pickers/work_menu.py: the worktree picker's Ctrl+R work menu. The
pickers, prompts, tab and pane calls are fakes: nothing opens for real."""

from __future__ import annotations

from pathlib import Path

import pytest

from hive_cli.core.errors import HiveError
from hive_cli.git.worktree import WorktreeInfo
from hive_cli.services.work_control import Stopped
from hive_cli.services.work_runs import (
    PickerRuns,
    RunBadge,
    TicketEntry,
    WorkflowChoice,
)
from hive_cli.ui.pickers import work_menu
from hive_cli.ui.pickers.work_menu import Target, actions_for, target_of
from hive_cli.ui.pickers.worktree_items import PickerItems

REPO = Path("/repo")


def _runs(badges=(), origin="o/r") -> PickerRuns:
    return PickerRuns(
        origin=origin,
        prefixes=(("local-7-", "local:7"),),
        badges={b.ref.casefold(): b for b in badges},
        tickets=(TicketEntry("local:7", "7", "Add greeting", "local-7-", "ready"),),
    )


def _sections(runs=None) -> PickerItems:
    worktrees = [
        WorktreeInfo("main", REPO, is_main=True, head="main"),
        WorktreeInfo("local-7-add", Path("/wt/local-7-add"), head="local-7-add"),
        WorktreeInfo("gh-12-fix", Path("/wt/gh-12-fix"), head="gh-12-fix"),
    ]
    return PickerItems(worktrees, None, None, runs=runs)


# ---------------------------------------------------------------------------
# target_of / actions_for (pure)
# ---------------------------------------------------------------------------


def test_target_of_a_worktree_branch():
    badge = RunBadge("local:7", "dev")
    runs = _runs([badge])
    t = target_of("local-7-add", runs, _sections(runs))
    assert t == Target("local:7", "local-7-add", badge, Path("/wt/local-7-add"))


def test_target_of_a_gh_branch_without_origin_is_origins_issue():
    t = target_of("gh-12-fix", _runs(origin=None), _sections())
    assert (t.ref, t.worktree) == ("#12", Path("/wt/gh-12-fix"))


def test_target_of_an_issue_with_and_without_origin():
    assert target_of("__issue__:12:Fix it", _runs(), None).ref == "gh:o/r#12"
    t = target_of("__issue__:12:Fix it", None, None)
    assert (t.ref, t.title) == ("#12", "Fix it")


def test_target_of_a_ticket_and_main():
    t = target_of("__ticket__:local:7", _runs(), None)
    assert (t.ref, t.title, t.worktree) == ("local:7", "Add greeting", None)
    assert target_of("main", _runs(), _sections()).ref is None
    assert target_of("feature", _runs(), _sections()).ref is None


def _values(target, tab_ok=True):
    return [i.value for i in actions_for(target, tab_ok)]


def test_actions_without_a_run_start_work():
    assert _values(Target("local:7", "x")) == ["start"]


def test_actions_for_a_running_worktree():
    badge = RunBadge("local:7", "dev", marker="running", runner=True)
    assert _values(Target("local:7", "x", badge)) == ["tab", "show", "stop"]


def test_actions_for_a_question_with_a_session():
    badge = RunBadge(
        "local:7", "dev", marker="needs-input", question="Which?", has_session=True
    )
    assert _values(Target("local:7", "x", badge)) == ["answer", "tab", "attach", "show"]


def test_actions_outside_a_mux_offer_no_tab():
    badge = RunBadge("local:7", "dev")
    assert _values(Target("local:7", "x", badge), tab_ok=False) == ["show"]


# ---------------------------------------------------------------------------
# run: the actions
# ---------------------------------------------------------------------------


class Menu:
    """The fakes `run` talks to, and what they saw."""

    def __init__(self, monkeypatch, picks, tab_ok=True):
        self.picks = list(picks)
        self.menus: list[list[str]] = []
        self.tabs: list[tuple] = []
        self.panes: list[tuple] = []
        self.paused = 0
        self.lines: list[str] = []
        m = monkeypatch.setattr
        m(work_menu, "fuzzy_select", self._select)
        m(work_menu.work_tab, "in_session", lambda: tab_ok)
        m(work_menu.work_tab, "blocked", lambda ref=None: None)
        m(work_menu.work_tab, "open_tab", self._open_tab)
        m(work_menu.work_tab, "open_pane", self._open_pane)
        m(work_menu.paths, "hive_executable", lambda: "/opt/hive")
        m(work_menu.tty, "read_single_key", self._pause)
        for name in ("info", "warn", "error", "success", "dim"):
            m(work_menu, name, self.lines.append)
        m(
            work_menu.work_runs,
            "workflow_choice",
            lambda ref, repo, ran="": WorkflowChoice(
                "default", "no label", ("default", "bugfix")
            ),
        )

    def _select(self, items, **kw):
        self.menus.append([i.value for i in items])
        return self.picks.pop(0)

    def _open_tab(self, ref, repo, **kw):
        self.tabs.append((ref, kw.get("workflow"), kw.get("hive")))

    def _open_pane(self, ref, repo, argv, **kw):
        self.panes.append((ref, list(argv), kw))
        return "ticket"

    def _pause(self):
        self.paused += 1
        return "x"


def _run(value="local-7-add", runs=None):
    runs = runs if runs is not None else _runs()
    work_menu.run(value, REPO, _sections(runs))


def test_start_opens_the_tab_with_auto_workflow_as_none(monkeypatch):
    menu = Menu(monkeypatch, ["start", "__auto__"])
    _run()
    assert menu.menus == [["start"], ["__auto__", "default", "bugfix"]]
    assert menu.tabs == [("local:7", None, "/opt/hive")]
    assert menu.paused == 0


def test_start_passes_a_picked_workflow(monkeypatch):
    menu = Menu(monkeypatch, ["start", "bugfix"])
    _run()
    assert menu.tabs == [("local:7", "bugfix", "/opt/hive")]


def test_start_cancelled_at_the_workflow_list_does_nothing(monkeypatch):
    menu = Menu(monkeypatch, ["start", None])
    _run()
    assert menu.tabs == [] and menu.paused == 0


def test_start_skips_the_list_with_one_workflow(monkeypatch):
    menu = Menu(monkeypatch, ["start"])
    monkeypatch.setattr(
        work_menu.work_runs,
        "workflow_choice",
        lambda ref, repo, ran="": WorkflowChoice("default", "", ("default",), True),
    )
    _run()
    assert menu.menus == [["start"]]
    assert menu.tabs == [("local:7", None, "/opt/hive")]


def test_start_outside_a_mux_prints_the_command_and_pauses(monkeypatch):
    menu = Menu(monkeypatch, ["start", "bugfix"], tab_ok=False)
    _run()
    assert menu.tabs == []
    assert "run: hive work local:7 --workflow bugfix" in menu.lines
    assert menu.paused == 1


def _question(options=(), step="review"):
    badge = RunBadge(
        "local:7", "dev", marker="needs-input", question="Which DB?", options=options,
        question_step=step,
    )  # fmt: skip
    return _runs([badge])


def test_answer_from_options_opens_a_marked_pane(monkeypatch):
    menu = Menu(monkeypatch, ["answer", "pg"])
    _run(runs=_question(("pg", "sqlite")))
    assert menu.menus[1] == ["pg", "sqlite", "__type__"]
    [(ref, argv, kw)] = menu.panes
    # The shown question's own step: two waiting steps need --step.
    assert argv == work_menu.held(
        ["/opt/hive", "work", "answer", "local:7", "pg", "--step", "review"]
    )
    assert kw["marker"] is True and kw["wt"] == Path("/wt/local-7-add")
    assert kw["close_on_exit"] is True  # Enter in the held pane closes it


def test_answer_outside_a_mux_prints_the_command_with_the_step(monkeypatch):
    menu = Menu(monkeypatch, ["answer"], tab_ok=False)
    _run(runs=_question())
    assert 'run: hive work answer local:7 --step review "<answer>"' in menu.lines


def test_answer_free_text(monkeypatch):
    menu = Menu(monkeypatch, ["answer"])
    monkeypatch.setattr(work_menu, "_ask_text", lambda q: "use postgres")
    _run(runs=_question())
    assert menu.panes[0][1][-3:] == ["use postgres", "--step", "review"]


def test_answer_cancelled_does_nothing(monkeypatch):
    menu = Menu(monkeypatch, ["answer", "__type__"])
    monkeypatch.setattr(work_menu, "_ask_text", lambda q: None)
    _run(runs=_question(("pg",)))
    assert menu.panes == [] and menu.paused == 0


def _running():
    return _runs([RunBadge("local:7", "dev", marker="running", runner=True)])


def test_stop_confirms_then_stops(monkeypatch):
    menu = Menu(monkeypatch, ["stop"])
    stopped = []
    monkeypatch.setattr(work_menu.tty, "confirm", lambda msg, default=False: True)
    monkeypatch.setattr(
        work_menu.work_control,
        "stop",
        lambda ref, repo: stopped.append(ref) or Stopped(ref, "h:42:r", 42, ()),
    )
    _run(runs=_running())
    assert stopped == ["local:7"]
    assert "Asked local:7 to stop (pid 42)" in menu.lines
    assert menu.paused == 1


def test_stop_declined_does_nothing(monkeypatch):
    menu = Menu(monkeypatch, ["stop"])
    monkeypatch.setattr(work_menu.tty, "confirm", lambda msg, default=False: False)
    monkeypatch.setattr(work_menu.work_control, "stop", pytest.fail)
    _run(runs=_running())
    assert menu.paused == 0


@pytest.mark.parametrize(
    ("action", "argv"),
    [
        # show prints and exits: held open, or tmux would close the pane
        ("show", work_menu.held(["/opt/hive", "work", "show", "local:7"])),
        ("attach", ["/opt/hive", "work", "attach", "local:7", "--exec"]),
    ],
)
def test_show_and_attach_open_panes_with_absolute_hive(monkeypatch, action, argv):
    menu = Menu(monkeypatch, [action])
    _run(runs=_runs([RunBadge("local:7", "dev", has_session=True)]))
    [(ref, got, kw)] = menu.panes
    assert got == argv
    assert kw.get("marker", False) is False
    assert kw["close_on_exit"] is (action == "show")


def test_held_runs_the_command_then_waits_for_enter(tmp_path):
    import subprocess

    out = subprocess.run(
        work_menu.held(["printf", "%s|", "a b", "&"]),
        input="\n", capture_output=True, text=True, check=True,
    ).stdout  # fmt: skip
    assert out.startswith("a b|&|") and "[exited 0] press Enter" in out


def test_titles_and_questions_render_as_text_in_the_real_picker(monkeypatch):
    """The picker's header is prompt_toolkit HTML: `&` and `<` must not
    break it."""
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput

    from hive_cli.ui.pickers import fuzzy

    headers = []

    def real(items, **kw):
        headers.append(kw["header"])
        with create_pipe_input() as inp:
            inp.send_text("\r")
            return fuzzy.fuzzy_select(items, input=inp, output=DummyOutput(), **kw)

    menu = Menu(monkeypatch, [])
    monkeypatch.setattr(work_menu, "fuzzy_select", real)
    badge = RunBadge(
        "local:7", "dev", marker="needs-input", question="Use <a> & b?",
        options=("x",), question_step="review",
    )  # fmt: skip
    runs = _runs([badge])
    runs = PickerRuns(
        runs.origin, runs.prefixes, runs.badges,
        (TicketEntry("local:7", "7", "Fix search & <replace>", "local-7-", "ready"),),
    )  # fmt: skip
    work_menu.run("__ticket__:local:7", REPO, _sections(runs))
    assert headers == [
        "local:7: Fix search &amp; &lt;replace&gt;",
        "Use &lt;a&gt; &amp; b?",
    ]
    assert menu.panes[0][1][-3:] == ["x", "--step", "review"]


def test_hive_error_prints_message_and_hint_then_pauses(monkeypatch):
    menu = Menu(monkeypatch, ["start", "__auto__"])

    def refuse(ref, repo, **kw):
        raise HiveError("no tab today", hint="try later")

    monkeypatch.setattr(work_menu.work_tab, "open_tab", refuse)
    _run()
    assert menu.lines[-3:] == ["no tab today", "try later", "press any key to go back"]
    assert menu.paused == 1


def test_no_ticket_warns_and_pauses(monkeypatch):
    menu = Menu(monkeypatch, [])
    _run("main")
    assert "no hive work ticket for this item" in menu.lines
    assert menu.menus == [] and menu.paused == 1


def test_runs_are_computed_when_the_refiner_had_not_finished(monkeypatch):
    menu = Menu(monkeypatch, ["start", "__auto__"])
    seen = []

    def view(repo, pairs, cancel):
        seen.append(pairs)
        return _runs()

    monkeypatch.setattr(work_menu.work_runs, "picker_view", view)
    work_menu.run("local-7-add", REPO, _sections(None))
    assert seen == [
        [("local-7-add", Path("/wt/local-7-add")), ("gh-12-fix", Path("/wt/gh-12-fix"))]
    ]
    assert menu.tabs[0][0] == "local:7"
