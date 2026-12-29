"""hive_cli.core.paths: XDG dirs, runtime dir, socket paths, layouts dir."""

from __future__ import annotations

import os

import pytest

from hive_cli.core.errors import HiveError


def test_xdg_config_home_env_and_default(monkeypatch, tmp_path):
    from hive_cli.core import paths

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    assert paths.xdg_config_home() == tmp_path / "cfg"

    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    assert paths.xdg_config_home() == tmp_path / ".config"


def test_runtime_dir_prefers_env_then_tmp(monkeypatch, short_tmp):
    from hive_cli.core import paths

    monkeypatch.setenv("XDG_RUNTIME_DIR", str(short_tmp))
    assert paths.runtime_dir() == short_tmp

    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    assert paths.runtime_dir() == paths.Path(f"/tmp/hive-{os.getuid()}")


def test_session_sock_dir_sanitizes(monkeypatch, short_tmp):
    from hive_cli.core import paths

    monkeypatch.setenv("XDG_RUNTIME_DIR", str(short_tmp))
    result = paths.session_sock_dir("my repo/x")
    assert result == paths.hive_runtime_dir() / "my_repo_x"


def test_pane_sock_path_is_short(monkeypatch):
    from hive_cli.core import paths

    monkeypatch.setenv("XDG_RUNTIME_DIR", "/tmp/hvabc")
    sock = paths.pane_sock("a" * 32, "12345")
    assert len(str(sock)) <= 100
    assert sock.name == "12345.sock"


def test_pane_sock_sanitizes_tmux_pane_sigil(monkeypatch):
    from hive_cli.core import paths

    monkeypatch.setenv("XDG_RUNTIME_DIR", "/tmp/hvabc")
    assert paths.pane_sock("myrepo", "%7").name == "p7.sock"


def test_pane_sock_sanitizes_tmux_window_sigil(monkeypatch):
    from hive_cli.core import paths

    monkeypatch.setenv("XDG_RUNTIME_DIR", "/tmp/hvabc")
    assert paths.pane_sock("myrepo", "@3").name == "w3.sock"


def test_agents_layout_file_lives_in_session_sock_dir(monkeypatch):
    from hive_cli.core import paths

    monkeypatch.setenv("XDG_RUNTIME_DIR", "/tmp/hvabc")
    result = paths.agents_layout_file("myrepo")
    assert result == paths.session_sock_dir("myrepo") / "agents_layout"


class TestNeedFolder:
    """need_folder(): name the path that sits where a folder is needed."""

    def test_missing_folder_is_fine_and_not_created(self, tmp_path):
        from hive_cli.core import paths

        paths.need_folder(tmp_path / "a" / "b")
        assert not (tmp_path / "a").exists()

    def test_file_above_is_named(self, tmp_path):
        from hive_cli.core import paths

        blocker = tmp_path / "a"
        blocker.write_text("x")
        folder = blocker / "b" / "c"
        with pytest.raises(HiveError) as info:
            paths.need_folder(folder)
        assert str(info.value).startswith(f"{blocker} is a file, not a folder")
        assert f"hold {folder}" in str(info.value)
        assert info.value.hint is None

    def test_broken_symlink_is_named(self, tmp_path):
        from hive_cli.core import paths

        link = tmp_path / "a"
        link.symlink_to(tmp_path / "nowhere")
        with pytest.raises(HiveError) as info:
            paths.need_folder(link / "b")
        assert f"{link} is a broken symlink, not a folder" in str(info.value)

    def test_symlink_to_a_file_is_named(self, tmp_path):
        from hive_cli.core import paths

        (tmp_path / "file").write_text("x")
        link = tmp_path / "a"
        link.symlink_to(tmp_path / "file")
        with pytest.raises(HiveError) as info:
            paths.need_folder(link / "b")
        assert f"{link} is a symlink to a file, not a folder" in str(info.value)

    def test_symlink_to_a_folder_is_fine(self, tmp_path):
        from hive_cli.core import paths

        (tmp_path / "real").mkdir()
        link = tmp_path / "a"
        link.symlink_to(tmp_path / "real")
        paths.need_folder(link / "b")
