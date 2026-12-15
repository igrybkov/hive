"""The per-ticket tab's name and layout (layout/work_tab.py)."""

from __future__ import annotations

from hive_cli.layout import work_tab


def test_tab_name_cuts_a_long_title_and_collapses_spaces():
    name = work_tab.tab_name(
        "5", "Phase 3b:  per-ticket tab, coordinator pane and steps"
    )
    assert name == "#5 Phase 3b: per-ticket tab…"
    assert len(name.removeprefix("#5 ")) == work_tab.SHORT_TITLE + 1


def test_tab_name_keeps_a_short_title_whole():
    assert work_tab.tab_name("12", "Add greeting") == "#12 Add greeting"


def test_ticket_tab_may_open_unfocused():
    assert work_tab.ticket_tab("#1 A", ["c"], "/wt", focus=False).focus is False


def test_ticket_tab_has_one_focused_coordinator_pane():
    spec = work_tab.ticket_tab("#1 Add greeting", ["claude", "x"], "/wt")
    assert spec.name == "#1 Add greeting"
    assert spec.focus is True
    [pane] = spec.panes
    assert pane.name == "coordinator"
    assert pane.command == ("claude", "x")
    assert pane.cwd == "/wt"
