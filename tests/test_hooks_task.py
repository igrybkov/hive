"""Task brief: hooks/task.py and the `hive-hook task` SessionStart entry."""

from __future__ import annotations

import io
import json

from hive_cli.hooks import entry
from hive_cli.hooks.task import read_brief, read_handoff, task_context


def _worktree(tmp_path, task: str | None, handoff: str | None = None):
    claude = tmp_path / ".claude"
    claude.mkdir()
    if task is not None:
        (claude / "task.local.md").write_text(task)
    if handoff is not None:
        (claude / "HANDOFF.md").write_text(handoff)
    return tmp_path


ISSUE_TASK = "# Task: Add login\n\n**Issue:** [#7](https://github.com/o/r/issues/7)\n"


class TestBrief:
    def test_reads_title_and_number(self, tmp_path):
        brief = read_brief(_worktree(tmp_path, ISSUE_TASK))
        assert brief is not None
        assert (brief.title, brief.number) == ("Add login", 7)

    def test_none_without_file_or_title(self, tmp_path):
        assert read_brief(tmp_path) is None
        assert read_brief(_worktree(tmp_path, "no heading here")) is None

    def test_task_without_issue_number(self, tmp_path):
        text = task_context(_worktree(tmp_path, "# Task: Local thing\n"))
        assert text == "Task: Local thing. Details are in .claude/task.local.md."


class TestHandoff:
    def test_empty_handoff_is_skipped(self, tmp_path):
        wt = _worktree(tmp_path, ISSUE_TASK, handoff="  \n")
        assert read_handoff(wt) is None
        assert task_context(wt) == (
            "Task: #7 Add login. Run `hive ticket show 7` for the current state."
        )

    def test_dangling_symlink_is_no_handoff(self, tmp_path):
        wt = _worktree(tmp_path, ISSUE_TASK)
        (wt / ".claude" / "HANDOFF.md").symlink_to(tmp_path / "missing.md")
        assert read_handoff(wt) is None

    def test_handoff_appended(self, tmp_path):
        wt = _worktree(tmp_path, ISSUE_TASK, handoff="Left off at step 2.\n")
        text = task_context(wt)
        assert text is not None
        assert text.startswith("Task: #7 Add login.")
        assert text.endswith("Left off at step 2.")


class TestHookEntry:
    def _run(self, monkeypatch, capsys, payload: dict) -> str:
        monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
        monkeypatch.delenv("HIVE_PANE_SOCK", raising=False)
        assert entry.main(["hive-hook", "task"]) == 0
        return capsys.readouterr().out

    def test_prints_brief_on_startup(self, tmp_path, monkeypatch, capsys):
        wt = _worktree(tmp_path, ISSUE_TASK)
        out = self._run(monkeypatch, capsys, {"source": "startup", "cwd": str(wt)})
        assert out.startswith("Task: #7 Add login.")

    def test_silent_on_resume(self, tmp_path, monkeypatch, capsys):
        wt = _worktree(tmp_path, ISSUE_TASK)
        out = self._run(monkeypatch, capsys, {"source": "resume", "cwd": str(wt)})
        assert out == ""

    def test_silent_without_task(self, tmp_path, monkeypatch, capsys):
        out = self._run(monkeypatch, capsys, {"cwd": str(tmp_path)})
        assert out == ""
