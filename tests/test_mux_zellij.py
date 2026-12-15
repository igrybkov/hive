"""Tests for hive_cli.mux: get_mux(), the ZellijMux backend's argv table, and
the module-level pane-title helpers in hive_cli.mux.zellij.backend.

Every ZellijMux call goes through core.proc.run (fake_proc here) with the
exact argv verified against `zellij action <sub> --help` on 0.45.1. The
JSON fixtures were recorded from a live 0.45.1 session and trimmed to a
representative subset (see tests/fixtures/zellij_list_*.json).

Regression: rename-pane defaults to the focused pane, so we must pass
--pane-id explicitly with $ZELLIJ_PANE_ID to target our own pane.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from hive_cli.layout.model import PaneSpec, TabSpec
from hive_cli.layout.tabs import tool_tab
from hive_cli.mux import get_mux
from hive_cli.mux.base import PaneInfo, TabInfo
from hive_cli.mux.tmux.backend import TmuxMux
from hive_cli.mux.zellij import backend
from hive_cli.mux.zellij.backend import ZellijMux, _pane_id
from hive_cli.mux.zellij.kdl import render_tab_file
from hive_cli.state.pane_state import PaneState
from hive_cli.state.server import PaneStateServer

FIXTURES = Path(__file__).parent / "fixtures"
PANES_JSON = (FIXTURES / "zellij_list_panes.json").read_text()
TABS_JSON = (FIXTURES / "zellij_list_tabs.json").read_text()


class TestGetMux:
    def test_get_mux_matrix(self, monkeypatch):
        assert get_mux() is None
        monkeypatch.setenv("ZELLIJ", "0")  # presence, never truthiness
        assert isinstance(get_mux(), ZellijMux)
        monkeypatch.delenv("ZELLIJ")
        monkeypatch.setenv("HIVE_MUX_BACKEND", "zellij")
        assert isinstance(get_mux(), ZellijMux)
        monkeypatch.delenv("HIVE_MUX_BACKEND")
        monkeypatch.setenv("TMUX", "/tmp/tmux-501/default,123,0")
        assert isinstance(get_mux(), TmuxMux)

    def test_explicit_backend_argument_wins_over_env(self, monkeypatch):
        monkeypatch.setenv("TMUX", "/tmp/tmux-501/default,123,0")
        assert isinstance(get_mux("zellij"), ZellijMux)
        monkeypatch.setenv("ZELLIJ", "0")
        assert isinstance(get_mux("tmux"), TmuxMux)
        assert get_mux("none") is None


class TestPaneIdNormalisation:
    def test_pane_id_normalisation(self):
        assert _pane_id("terminal_3") == "3"
        assert _pane_id(" 3\n") == "3"
        assert _pane_id("plugin_1") == "1"
        assert _pane_id("terminal_12\n") == "12"
        assert _pane_id("") == ""


class TestZellijMuxIdentity:
    def test_own_ids_from_env(self, monkeypatch):
        mux = ZellijMux()
        assert mux.own_pane_id() is None and mux.own_session() is None
        monkeypatch.setenv("ZELLIJ_PANE_ID", "7")
        monkeypatch.setenv("ZELLIJ_SESSION_NAME", "s")
        assert mux.own_pane_id() == "7" and mux.own_session() == "s"
        assert mux.name == "zellij"

    def test_session_exists(self, fake_proc):
        fake_proc.script(["zellij", "list-sessions"], stdout="alpha\nbeta\n")
        mux = ZellijMux()
        assert mux.session_exists("beta") is True
        assert mux.session_exists("gamma") is False
        assert fake_proc.calls[-1] == ["zellij", "list-sessions", "--short"]

    def test_session_exists_false_when_zellij_fails(self, fake_proc):
        fake_proc.script(["zellij", "list-sessions"], returncode=1)
        assert ZellijMux().session_exists("alpha") is False

    def test_attach_argv(self, fake_proc):
        mux = ZellijMux()
        assert mux.attach_argv("s", "/l/agent.kdl") == [
            "zellij",
            "--layout",
            "/l/agent.kdl",
            "attach",
            "--create",
            "s",
        ]
        assert mux.attach_argv("s", None) == ["zellij", "attach", "--create", "s"]
        assert fake_proc.calls == []  # builds argv only, runs nothing


class TestZellijMuxActions:
    def test_focus_pane(self, fake_proc):
        ZellijMux().focus_pane("3")
        assert fake_proc.calls[-1] == ["zellij", "action", "focus-pane-id", "3"]

    def test_close_pane(self, fake_proc):
        ZellijMux().close_pane("3")
        assert fake_proc.calls[-1] == [
            "zellij",
            "action",
            "close-pane",
            "--pane-id",
            "3",
        ]

    def test_rename_pane(self, fake_proc):
        ZellijMux().rename_pane("3", "c1: Anton [claude]")
        assert fake_proc.calls[-1] == [
            "zellij",
            "action",
            "rename-pane",
            "--pane-id",
            "3",
            "c1: Anton [claude]",
        ]

    def test_rename_tab(self, fake_proc):
        ZellijMux().rename_tab("2", "feat ✳ · fix ⏳")
        assert fake_proc.calls[-1] == [
            "zellij",
            "action",
            "rename-tab",
            "--tab-id",
            "2",
            "feat ✳ · fix ⏳",
        ]

    def test_failures_are_ignored(self, fake_proc):
        fake_proc.script(["zellij"], returncode=1)
        mux = ZellijMux()
        assert mux.rename_pane("3", "t") is None
        assert mux.rename_tab("2", "n") is None
        assert mux.focus_pane("3") is None
        assert mux.close_pane("3") is None


class TestZellijMuxNewTab:
    def test_new_tab_writes_file_and_calls_new_tab(
        self, fake_proc, monkeypatch, tmp_path
    ):
        monkeypatch.setenv("ZELLIJ_SESSION_NAME", "s")
        monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
        fake_proc.script(["zellij", "action", "new-tab"], stdout="3\n")
        tab = tool_tab("git", hive="/opt/hive")

        result = ZellijMux().new_tab(tab)

        assert result == "3"
        expected_path = tmp_path / "hive" / "layouts" / "s" / "tab-git.kdl"
        assert expected_path.is_file()
        assert expected_path.read_text() == render_tab_file(tab)
        assert fake_proc.calls[-1] == [
            "zellij",
            "action",
            "new-tab",
            "--layout",
            str(expected_path),
            "--name",
            "git",
        ]

    def test_new_tab_no_focus_flag(self, fake_proc, monkeypatch, tmp_path):
        monkeypatch.setenv("ZELLIJ_SESSION_NAME", "s")
        monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
        fake_proc.script(["zellij", "action", "new-tab"], stdout="4\n")
        tab = tool_tab("nvim", hive="/opt/hive")

        ZellijMux().new_tab(tab, focus=False)

        assert fake_proc.calls[-1][-1] == "--no-focus"

    def test_new_tab_slugs_the_file_name_and_keeps_the_name(
        self, fake_proc, monkeypatch, tmp_path
    ):
        """A ticket tab's name has `#`, spaces and maybe `/`: the layout file
        name is a slug, `--name` the real name."""
        monkeypatch.setenv("ZELLIJ_SESSION_NAME", "s")
        monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
        fake_proc.script(["zellij", "action", "new-tab"], stdout="5\n")
        tab = TabSpec(name="#3 a/b", panes=(PaneSpec(name="c", command=("x",)),))

        assert ZellijMux().new_tab(tab) == "5"

        expected = tmp_path / "hive" / "layouts" / "s" / "tab-3-a-b.kdl"
        assert expected.is_file()
        call = fake_proc.calls[-1]
        assert call[call.index("--layout") + 1] == str(expected)
        assert call[call.index("--name") + 1] == "#3 a/b"


class TestZellijMuxNewPane:
    def test_new_pane_returns_normalised_id(self, fake_proc):
        fake_proc.script(["zellij", "action", "new-pane"], stdout="terminal_12\n")
        assert ZellijMux().new_pane(["hive", "run"]) == "12"
        assert fake_proc.calls[-1] == [
            "zellij",
            "action",
            "new-pane",
            "--direction",
            "right",
            "--",
            "hive",
            "run",
        ]

    def test_new_pane_all_options(self, fake_proc):
        fake_proc.script(["zellij", "action", "new-pane"], stdout="terminal_5\n")
        pane = ZellijMux().new_pane(
            ["sh", "-c", "echo hi"],
            cwd="/w",
            direction="down",
            name="c9: Ihor",
            close_on_exit=True,
            suspended=True,
            width="40%",
            height="50%",
        )
        assert pane == "5"
        assert fake_proc.calls[-1] == [
            "zellij",
            "action",
            "new-pane",
            "--direction",
            "down",
            "--cwd",
            "/w",
            "--name",
            "c9: Ihor",
            "--close-on-exit",
            "--start-suspended",
            "--width",
            "40%",
            "--height",
            "50%",
            "--",
            "sh",
            "-c",
            "echo hi",
        ]

    def test_new_pane_stacked_passes_flag(self, fake_proc):
        """G2: `stacked=True` adds a pane to the target's Zellij stack
        instead of splitting -- `zellij action new-pane --stacked`."""
        fake_proc.script(["zellij", "action", "new-pane"], stdout="terminal_5\n")
        ZellijMux().new_pane(["claude"], stacked=True)
        assert "--stacked" in fake_proc.calls[-1]

    def test_new_pane_not_stacked_by_default(self, fake_proc):
        fake_proc.script(["zellij", "action", "new-pane"], stdout="terminal_5\n")
        ZellijMux().new_pane(["claude"])
        assert "--stacked" not in fake_proc.calls[-1]

    def test_new_pane_auto_direction_omits_the_flag(self, fake_proc):
        """A directional split marks the tab's layout dirty, which switches
        off auto_layout (verified on Zellij 0.45.1); "auto" leaves placement
        to Zellij so its swap layouts keep applying."""
        fake_proc.script(["zellij", "action", "new-pane"], stdout="terminal_5\n")
        ZellijMux().new_pane(["claude"], direction="auto", tab_id="1")
        assert fake_proc.calls[0] == [
            "zellij",
            "action",
            "new-pane",
            "--tab-id",
            "1",
            "--",
            "claude",
        ]

    @staticmethod
    def _tiled(id_, x, y, cols, rows, *, tab_id=1, **extra):
        return {
            "id": id_,
            "is_plugin": False,
            "is_floating": False,
            "tab_id": tab_id,
            "pane_x": x,
            "pane_y": y,
            "pane_columns": cols,
            "pane_rows": rows,
            **extra,
        }

    def _auto_pane(self, fake_proc, panes, **kwargs):
        fake_proc.script(["zellij", "action", "new-pane"], stdout="terminal_3\n")
        fake_proc.script(["zellij", "action", "list-panes"], stdout=json.dumps(panes))
        return ZellijMux().new_pane(["hive", "run"], direction="auto", **kwargs)

    MOVE = ["zellij", "action", "move-pane", "--pane-id", "3", "down"]
    FOCUS = ["zellij", "action", "focus-pane-id", "3"]

    def test_auto_pane_landing_top_right_of_a_grid_is_moved_to_the_bottom(
        self, fake_proc
    ):
        """Zellij fills a swap layout's slots breadth-first: for "2 over 1"
        that is top-left, *bottom*, top-right, and the newest pane always gets
        the last slot -- so c3 lands top-right and pushes c2 to the wide
        bottom. Swapping c3 with the pane below it puts it where it belongs,
        and (verified on 0.45.1) keeps auto_layout on: later panes then
        stack in order under c1|c2."""
        panes = [
            self._tiled(1, 0, 1, 100, 24),
            self._tiled(2, 0, 25, 200, 23),
            self._tiled(3, 100, 1, 100, 24),
        ]
        assert self._auto_pane(fake_proc, panes, tab_id="1") == "3"
        assert fake_proc.calls[-2:] == [self.MOVE, self.FOCUS]

    def test_moved_pane_is_refocused_only_when_focus_was_requested(self, fake_proc):
        """The swap must not leave focus on whichever pane now holds the old
        top-right slot: a focused new pane is refocused after the move, and
        --no-focus stays untouched."""
        panes = [
            self._tiled(1, 0, 1, 100, 24),
            self._tiled(2, 0, 25, 200, 23),
            self._tiled(3, 100, 1, 100, 24),
        ]
        self._auto_pane(fake_proc, panes, focus=False)
        assert fake_proc.calls[-1] == self.MOVE
        assert fake_proc.count("zellij", "action", "focus-pane-id") == 0

    def test_unmoved_auto_pane_is_not_refocused(self, fake_proc):
        panes = [
            self._tiled(1, 0, 1, 100, 24),
            self._tiled(2, 100, 1, 100, 24),
            self._tiled(3, 0, 25, 200, 23),
        ]
        self._auto_pane(fake_proc, panes)
        assert fake_proc.count("zellij", "action", "focus-pane-id") == 0

    def test_auto_pane_already_at_the_bottom_is_left_alone(self, fake_proc):
        panes = [
            self._tiled(1, 0, 1, 100, 24),
            self._tiled(2, 100, 1, 100, 24),
            self._tiled(3, 0, 25, 200, 23),
        ]
        self._auto_pane(fake_proc, panes)
        assert fake_proc.count("zellij", "action", "move-pane") == 0

    def test_auto_pane_is_only_moved_in_the_exact_two_over_one_grid(self, fake_proc):
        shapes = {
            "two panes": [
                self._tiled(1, 0, 1, 100, 47),
                self._tiled(3, 100, 1, 100, 47),
            ],
            "four panes": [
                self._tiled(1, 0, 1, 100, 24),
                self._tiled(2, 0, 25, 200, 1),
                self._tiled(3, 100, 1, 100, 24),
                self._tiled(4, 0, 26, 200, 22),
            ],
            "left tall, two right": [
                self._tiled(1, 0, 1, 100, 47),
                self._tiled(3, 100, 1, 100, 24),
                self._tiled(2, 100, 25, 100, 23),
            ],
        }
        for name, panes in shapes.items():
            fake_proc.calls.clear()
            self._auto_pane(fake_proc, panes)
            assert fake_proc.count("zellij", "action", "move-pane") == 0, name

    def test_auto_pane_ignores_plugin_floating_and_other_tab_panes(self, fake_proc):
        noise = [
            {**self._tiled(0, 0, 0, 200, 1), "is_plugin": True},
            {**self._tiled(9, 10, 5, 80, 20), "is_floating": True},
            self._tiled(7, 0, 1, 200, 47, tab_id=2),
        ]
        panes = [
            self._tiled(1, 0, 1, 100, 24),
            self._tiled(2, 0, 25, 200, 23),
            self._tiled(3, 100, 1, 100, 24),
        ]
        self._auto_pane(fake_proc, noise + panes)
        assert fake_proc.calls[-2:] == [self.MOVE, self.FOCUS]

    def test_explicit_direction_and_floating_panes_are_never_probed(self, fake_proc):
        fake_proc.script(["zellij", "action", "new-pane"], stdout="terminal_3\n")
        ZellijMux().new_pane(["hive", "run"], direction="right")
        ZellijMux().new_pane(["sh"], direction="auto", floating=True)
        assert fake_proc.count("zellij", "action", "list-panes") == 0

    def test_a_failing_layout_probe_still_returns_the_new_pane(self, fake_proc):
        fake_proc.script(["zellij", "action", "new-pane"], stdout="terminal_3\n")
        fake_proc.script(["zellij", "action", "list-panes"], returncode=1)
        assert ZellijMux().new_pane(["hive", "run"], direction="auto") == "3"
        fake_proc.script(["zellij", "action", "list-panes"], stdout="not json")
        assert ZellijMux().new_pane(["hive", "run"], direction="auto") == "3"
        assert fake_proc.count("zellij", "action", "move-pane") == 0

    def test_new_pane_floating_has_no_direction(self, fake_proc):
        fake_proc.script(["zellij", "action", "new-pane"], stdout="terminal_6\n")
        ZellijMux().new_pane(["sh"], floating=True)
        assert fake_proc.calls[-1] == [
            "zellij",
            "action",
            "new-pane",
            "--floating",
            "--",
            "sh",
        ]

    def test_new_pane_in_other_tab_uses_tab_id(self, fake_proc):
        """0.45.1 has `new-pane --tab-id` (verified live), so no go-to-tab dance."""
        fake_proc.script(["zellij", "action", "new-pane"], stdout="terminal_8\n")
        assert ZellijMux().new_pane(["hive", "run"], tab_id="4") == "8"
        assert fake_proc.count("zellij", "action", "go-to-tab-by-id") == 0
        cmd = fake_proc.calls[-2]
        assert cmd[cmd.index("--tab-id") + 1] == "4"

    def test_new_pane_with_tab_id_is_focused_explicitly(self, fake_proc):
        """`new-pane --tab-id` leaves focus where it was, even without
        --no-focus (verified on 0.45.1): the Alt+n pane never got focus."""
        fake_proc.script(["zellij", "action", "new-pane"], stdout="terminal_8\n")
        ZellijMux().new_pane(["hive", "run"], tab_id="4")
        assert fake_proc.calls[-1] == ["zellij", "action", "focus-pane-id", "8"]
        ZellijMux().new_pane(["hive", "run"], tab_id="4", focus=False)
        assert fake_proc.count("zellij", "action", "focus-pane-id") == 1
        ZellijMux().new_pane(["hive", "run"])
        assert fake_proc.count("zellij", "action", "focus-pane-id") == 1

    def test_new_pane_no_focus_flag(self, fake_proc, monkeypatch):
        monkeypatch.setenv("ZELLIJ", "0")
        monkeypatch.setenv("ZELLIJ_PANE_ID", "7")
        monkeypatch.setenv("ZELLIJ_SESSION_NAME", "s")
        fake_proc.script(["zellij", "action", "new-pane"], stdout="terminal_9\n")
        ZellijMux().new_pane(["hive", "run"], focus=False)
        assert "--no-focus" in fake_proc.calls[-1]
        ZellijMux().new_pane(["hive", "run"], focus=True)
        assert "--no-focus" not in fake_proc.calls[-1]

    def test_new_pane_failure_returns_none(self, fake_proc):
        fake_proc.script(["zellij", "action", "new-pane"], returncode=1)
        assert ZellijMux().new_pane(["hive", "run"]) is None
        fake_proc.script(["zellij", "action", "new-pane"], stdout="")
        assert ZellijMux().new_pane(["hive", "run"]) is None

    def test_popup(self, fake_proc):
        ZellijMux().popup(["lazygit"], cwd="/w", name="git")
        assert fake_proc.calls[-1] == [
            "zellij",
            "action",
            "new-pane",
            "--floating",
            "--close-on-exit",
            "--name",
            "git",
            "--cwd",
            "/w",
            "--width",
            "80%",
            "--height",
            "80%",
            "--",
            "lazygit",
        ]

    def test_popup_without_cwd(self, fake_proc):
        ZellijMux().popup(["sh"], cwd=None, name="shell", width="50%", height="30%")
        cmd = fake_proc.calls[-1]
        assert "--cwd" not in cmd
        assert cmd[cmd.index("--width") + 1] == "50%"
        assert cmd[cmd.index("--height") + 1] == "30%"


class TestZellijMuxQueries:
    def test_list_panes_parses_fixture(self, fake_proc):
        fake_proc.script(["zellij", "action", "list-panes"], stdout=PANES_JSON)
        panes = ZellijMux().list_panes()
        assert fake_proc.calls[-1] == [
            "zellij",
            "action",
            "list-panes",
            "--all",
            "--json",
        ]
        raw = json.loads(PANES_JSON)
        assert len(panes) == sum(1 for p in raw if not p["is_plugin"])
        assert all(isinstance(p, PaneInfo) for p in panes)
        assert not any(p.id.startswith("terminal_") for p in panes)
        focused = next(p for p in panes if p.focused)
        assert focused == PaneInfo(
            id="0",
            tab_id="0",
            title="c1: Anton [claude] [main]",
            command=(
                "fish -c env HIVE_PANE_ID=1 HIVE_PANE_LABEL=Anton hive run --restart"
            ),
            cwd="/Users/illia/Projects/hive",
            focused=True,
            exited=False,
            suspended=False,
        )
        held = next(p for p in panes if p.title == "c2: Bohdan")
        assert held.suspended is True and held.cwd == "" and held.tab_id == "0"
        assert held.command.startswith("fish -c env HIVE_PANE_ID=2")
        assert {p.tab_id for p in panes} == {"0", "1"}

    def test_list_panes_tolerates_missing_keys(self, fake_proc):
        fake_proc.script(
            ["zellij", "action", "list-panes"],
            stdout=json.dumps([{"id": 4}, {"id": 1, "is_plugin": True}]),
        )
        assert ZellijMux().list_panes() == [
            PaneInfo(
                id="4",
                tab_id="",
                title="",
                command="",
                cwd="",
                focused=False,
                exited=False,
                suspended=False,
            )
        ]

    def test_list_panes_failure_or_bad_json_is_empty(self, fake_proc):
        fake_proc.script(["zellij", "action", "list-panes"], returncode=1)
        assert ZellijMux().list_panes() == []
        fake_proc.script(["zellij", "action", "list-panes"], stdout="nope")
        assert ZellijMux().list_panes() == []

    def test_list_tabs_parses_fixture(self, fake_proc):
        fake_proc.script(["zellij", "action", "list-tabs"], stdout=TABS_JSON)
        tabs = ZellijMux().list_tabs()
        assert fake_proc.calls[-1] == ["zellij", "action", "list-tabs", "--json"]
        assert tabs == [
            TabInfo(id="0", name="1. Chats 1-8", active=True),
            TabInfo(id="1", name="2. Chats 9-16", active=False),
            TabInfo(id="2", name="3. Teams", active=False),
        ]

    def test_list_tabs_failure_is_empty(self, fake_proc):
        fake_proc.script(["zellij", "action", "list-tabs"], returncode=1)
        assert ZellijMux().list_tabs() == []

    def test_current_tab_id_from_current_tab_info(self, fake_proc):
        fake_proc.script(
            ["zellij", "action", "current-tab-info"],
            stdout='{"position": 2, "name": "3. Teams", "active": true, "tab_id": 2}',
        )
        assert ZellijMux().current_tab_id() == "2"
        assert fake_proc.calls[-1] == [
            "zellij",
            "action",
            "current-tab-info",
            "--json",
        ]

    def test_current_tab_id_falls_back_to_focused_pane(self, fake_proc):
        fake_proc.script(["zellij", "action", "current-tab-info"], returncode=1)
        fake_proc.script(["zellij", "action", "list-panes"], stdout=PANES_JSON)
        assert ZellijMux().current_tab_id() == "0"

    def test_current_tab_id_none_when_nothing_answers(self, fake_proc):
        fake_proc.script(["zellij"], returncode=1)
        assert ZellijMux().current_tab_id() is None


class TestRenamePane:
    def test_rename_pane_targets_current_pane(self, monkeypatch, fake_proc):
        monkeypatch.setenv("ZELLIJ", "0")
        monkeypatch.setenv("ZELLIJ_PANE_ID", "7")

        backend.rename_pane("new title")

        assert fake_proc.count("zellij", "action", "rename-pane") == 1
        cmd = fake_proc.calls[0]
        assert cmd[:3] == ["zellij", "action", "rename-pane"]
        assert "--pane-id" in cmd
        assert cmd[cmd.index("--pane-id") + 1] == "7"
        assert cmd[-1] == "new title"

    def test_rename_pane_noop_outside_zellij(self, monkeypatch, fake_proc):
        monkeypatch.delenv("ZELLIJ", raising=False)

        backend.rename_pane("ignored")

        assert fake_proc.calls == []

    def test_append_to_pane_title_targets_current_pane(self, monkeypatch, fake_proc):
        monkeypatch.setenv("ZELLIJ", "0")
        monkeypatch.setenv("ZELLIJ_PANE_ID", "12")

        assert backend.append_to_pane_title("suffix") is True

        cmd = fake_proc.calls[0]
        assert "--pane-id" in cmd
        assert cmd[cmd.index("--pane-id") + 1] == "12"
        assert cmd[-1] == " suffix"

    def test_append_to_pane_title_blank_is_noop(self, monkeypatch, fake_proc):
        monkeypatch.setenv("ZELLIJ", "0")
        monkeypatch.setenv("ZELLIJ_PANE_ID", "12")

        assert backend.append_to_pane_title("   ") is False
        assert fake_proc.calls == []


class TestSetPaneFields:
    """set_pane_status/branch/custom_title: through the pane socket when a
    `hive run` serves this pane, else composed from the environment."""

    @pytest.fixture
    def zellij_env(self, monkeypatch):
        monkeypatch.setenv("ZELLIJ", "0")
        monkeypatch.setenv("ZELLIJ_SESSION_NAME", "test-session")
        monkeypatch.setenv("ZELLIJ_PANE_ID", "42")
        monkeypatch.setenv("HIVE_AGENT", "claude")
        monkeypatch.setenv("HIVE_PANE_ID", "1")
        monkeypatch.setenv("HIVE_PANE_LABEL", "Anton")

    def test_set_pane_status_uses_server_when_present(
        self, zellij_env, monkeypatch, short_tmp, fake_proc
    ):
        with PaneStateServer(short_tmp / "42.sock", PaneState(pane_id="42")) as srv:
            monkeypatch.setenv("HIVE_PANE_SOCK", str(srv.sock_path))
            assert backend.set_pane_status("[working]") is True
            assert srv.state.status_text == "[working]"
            assert backend.set_pane_branch("feat") is True
            assert srv.state.branch == "feat"
            assert backend.set_pane_custom_title(" note ") is True
            assert srv.state.custom_title == "note"
            assert backend.set_pane_status(None) is True
            assert srv.state.status_text == ""
            assert backend.rebuild_pane_title() is True
            assert srv.state.version == 5
        assert fake_proc.calls == []  # the server owns the rename; no zellij here

    def test_set_pane_status_falls_back_to_rename(self, zellij_env, fake_proc):
        assert backend.set_pane_status("[working]") is True
        assert fake_proc.calls[-1] == [
            "zellij",
            "action",
            "rename-pane",
            "--pane-id",
            "42",
            "c1: Anton [claude] [working]",
        ]

    def test_fallback_composes_each_field_alone(self, zellij_env, fake_proc):
        backend.set_pane_branch("feature-x")
        assert fake_proc.calls[-1][-1] == "c1: Anton [claude] [feature-x]"
        backend.set_pane_custom_title("My task")
        assert fake_proc.calls[-1][-1] == "c1: Anton [claude] My task"
        backend.set_pane_status(None)
        assert fake_proc.calls[-1][-1] == "c1: Anton [claude]"

    def test_rebuild_pane_title_minimal(self, zellij_env, fake_proc):
        assert backend.rebuild_pane_title() is True
        assert fake_proc.calls[-1][-1] == "c1: Anton [claude]"

    def test_rebuild_pane_title_fallback_to_cwd(self, monkeypatch, tmp_path, fake_proc):
        monkeypatch.setenv("ZELLIJ", "0")
        monkeypatch.setenv("ZELLIJ_SESSION_NAME", "test-fallback")
        monkeypatch.setenv("ZELLIJ_PANE_ID", "99")
        monkeypatch.delenv("HIVE_AGENT", raising=False)
        monkeypatch.delenv("HIVE_PANE_ID", raising=False)
        test_dir = tmp_path / "my-project"
        test_dir.mkdir()
        monkeypatch.chdir(test_dir)

        assert backend.rebuild_pane_title() is True
        cmd = fake_proc.calls[-1]
        assert cmd[-1] == str(test_dir)
        assert cmd[cmd.index("--pane-id") + 1] == "99"

    def test_not_in_zellij_returns_false(self, monkeypatch, fake_proc):
        monkeypatch.delenv("ZELLIJ", raising=False)
        assert backend.rebuild_pane_title() is False
        assert backend.set_pane_status("[working]") is False
        assert backend.set_pane_branch("feat") is False
        assert backend.set_pane_custom_title("t") is False
        assert fake_proc.calls == []


class TestSessionFallback:
    """Zellij 0.46 resolves $ZELLIJ_SESSION_NAME through a session index. A
    session missing from that index makes every `zellij action` hang (cut
    off by the 2 s timeout) or print "Session '...' not found". The backend
    then finds its own `zellij --server <socket>` ancestor and retries with
    `-s <socket id>`, which still works."""

    PS = (
        "    1     0 /sbin/launchd\n"
        "  500     1 /opt/homebrew/bin/zellij --server "
        "/tmp/zellij/contract_version_1/b769e49a74c2\n"
        "  600   500 /usr/bin/env HIVE_PANE_ID=1 hive run --restart\n"
        "  700   600 hive pane new\n"
    )

    @pytest.fixture(autouse=True)
    def _own_pid(self, monkeypatch):
        monkeypatch.setattr(backend.os, "getpid", lambda: 700)

    def _script_lost_session(self, fake_proc, **failure):
        fake_proc.script(["zellij", "-s", "b769e49a74c2", "action"], stdout="[]")
        fake_proc.script(["zellij", "action"], **failure)
        fake_proc.script(["ps"], stdout=self.PS)

    def test_timeout_retries_with_server_socket_id(self, fake_proc):
        self._script_lost_session(fake_proc, returncode=124)
        assert ZellijMux().list_tabs() == []
        assert fake_proc.calls == [
            ["zellij", "action", "list-tabs", "--json"],
            ["zellij", "list-sessions", "--short"],
            ["ps", "-Ao", "pid=,ppid=,command="],
            ["zellij", "-s", "b769e49a74c2", "action", "list-tabs", "--json"],
        ]

    def test_not_found_message_retries_too(self, fake_proc):
        self._script_lost_session(
            fake_proc, returncode=2, stderr="Session 'home-network' not found."
        )
        ZellijMux().focus_pane("3")
        assert fake_proc.calls[-1] == [
            "zellij",
            "-s",
            "b769e49a74c2",
            "action",
            "focus-pane-id",
            "3",
        ]

    def test_resolved_id_is_reused_without_another_probe(self, fake_proc):
        self._script_lost_session(fake_proc, returncode=124)
        mux = ZellijMux()
        mux.list_tabs()
        mux.focus_pane("3")
        assert fake_proc.count("ps") == 1
        assert fake_proc.calls[-1][:4] == ["zellij", "-s", "b769e49a74c2", "action"]
        assert fake_proc.count("zellij", "action") == 1

    def test_probes_once_when_no_server_ancestor(self, fake_proc, monkeypatch):
        monkeypatch.setattr(backend.os, "getpid", lambda: 1)
        self._script_lost_session(fake_proc, returncode=124)
        mux = ZellijMux()
        assert mux.list_tabs() == []
        assert mux.focus_pane("3") is None
        assert fake_proc.count("ps") == 1
        assert fake_proc.count("zellij", "-s") == 0

    def test_slow_but_listed_session_is_not_retried(self, fake_proc, monkeypatch):
        """A timeout in a session Zellij still lists is just slowness:
        retrying a new-pane there would create a second pane."""
        monkeypatch.setenv("ZELLIJ_SESSION_NAME", "home-network")
        fake_proc.script(["zellij", "list-sessions"], stdout="other\nhome-network\n")
        self._script_lost_session(fake_proc, returncode=124)
        assert ZellijMux().new_pane(["hive", "run"]) is None
        assert fake_proc.count("ps") == 0
        assert fake_proc.count("zellij", "-s") == 0
        assert fake_proc.count("zellij", "action", "new-pane") == 1

    def test_plain_failure_does_not_probe(self, fake_proc):
        fake_proc.script(["zellij"], returncode=1)
        ZellijMux().focus_pane("3")
        assert fake_proc.count("ps") == 0

    def test_non_action_commands_are_never_retargeted(self, fake_proc):
        self._script_lost_session(fake_proc, returncode=124)
        fake_proc.script(["zellij", "list-sessions"], returncode=124)
        assert ZellijMux().session_exists("home-network") is False
        assert fake_proc.count("ps") == 0


def test_session_live_tells_a_failed_lookup_from_absence(fake_proc):
    from hive_cli.mux.zellij.backend import ZellijMux

    fake_proc.script(["zellij", "list-sessions"], stdout="alpha\n")
    assert ZellijMux().session_live("alpha") is True
    assert ZellijMux().session_live("gone") is False


def test_session_live_is_unknown_on_a_timeout(fake_proc):
    from hive_cli.mux.zellij.backend import ZellijMux

    fake_proc.script(["zellij", "list-sessions"], returncode=124)
    assert ZellijMux().session_live("alpha") is None


def test_session_live_is_false_when_zellij_has_no_sessions(fake_proc):
    from hive_cli.mux.zellij.backend import ZellijMux

    fake_proc.script(
        ["zellij", "list-sessions"],
        returncode=1,
        stderr="No active zellij sessions found.",
    )
    assert ZellijMux().session_live("alpha") is False
