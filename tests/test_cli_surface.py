"""Behaviour snapshot: every command/sub-command exists and prints the same
text as before the architecture refactor (issue #1, A0).

This is the mechanical "no behaviour change" guard for A0: exit codes alone
don't catch wrapping/wording drift, so we compare against a byte-exact
fixture captured (at COLUMNS=100) from `main` before any code moved. If a
step of A0 legitimately changes help text, both this file's expectations
and `tests/fixtures/cli_help_snapshot.txt` should be regenerated together,
never adjusted to paper over an accidental change.
"""

from __future__ import annotations

from pathlib import Path

from hive_cli.app import app

FIXTURES = Path(__file__).parent / "fixtures"

COMMANDS: dict[str, list[str]] = {
    "run": [],
    "zellij": ["set-status", "set-title", "layout-path"],
    "session": [],
    "wt": [
        "cd",
        "list",
        "path",
        "parent",
        "create",
        "delete",
        "exists",
        "base",
        "exec",
        "ensure",
    ],
    "pane": [
        "new",
        "shell",
        "list",
        "focus",
        "close",
        "restart",
        "hold",
        "set-status",
        "set-title",
    ],
    "tab": ["list"],
    "completion": [],
    "config": ["bootstrap", "schema"],
    "status": [],
    "task": ["show", "set", "edit", "clear"],
    "ticket": ["show", "new"],
    "work": [
        "workflows",
        "validate",
        "schema",
        "config",
        "done",
        "findings",
        "show",
        "status",
        "ask",
        "answer",
        "new",
        "stop",
        "approve",
        "resume",
        "attach",
        "next",
        "loop",
        "move",
        "comment",
        "take",
        "release",
        "plugin-dir",
        "follow",
        "coordinator",
        "skill",
        "skill install",
        "skill remove",
        "skill status",
        "fix",
        "watch",
        "dismiss",
        "undismiss",
    ],
    "handoff": ["list", "show", "create", "edit", "clear", "clean", "path"],
    "diff": [],
    "rebase-check": [],
    "merge-preview": [],
    "doctor": [],
}


def _sections() -> dict[str, str]:
    """Parse tests/fixtures/cli_help_snapshot.txt into {header: body}."""
    text = (FIXTURES / "cli_help_snapshot.txt").read_text()
    sections: dict[str, str] = {}
    header = None
    body: list[str] = []
    for line in text.splitlines():
        if line.startswith("=== ") and line.endswith(" ==="):
            if header is not None:
                sections[header] = "\n".join(body)
            header = line[4:-4]
            body = []
        else:
            body.append(line)
    if header is not None:
        sections[header] = "\n".join(body)
    return sections


def test_every_command_answers_help(cli_runner, monkeypatch):
    monkeypatch.setenv("COLUMNS", "100")
    for name, subs in COMMANDS.items():
        assert cli_runner.invoke(app, [name, "--help"]).exit_code == 0, name
        for sub in subs:
            assert (
                cli_runner.invoke(app, [name, *sub.split(), "--help"]).exit_code == 0
            ), f"{name} {sub}"


def test_help_text_matches_pre_refactor_snapshot(cli_runner, monkeypatch):
    monkeypatch.setenv("COLUMNS", "100")
    sections = _sections()

    result = cli_runner.invoke(app, ["--help"])
    assert result.output.rstrip("\n") == sections["hive --help"]

    for name, subs in COMMANDS.items():
        result = cli_runner.invoke(app, [name, "--help"])
        assert result.output.rstrip("\n") == sections[f"hive {name} --help"], name
        for sub in subs:
            result = cli_runner.invoke(app, [name, *sub.split(), "--help"])
            assert (
                result.output.rstrip("\n") == sections[f"hive {name} {sub} --help"]
            ), f"{name} {sub}"


def test_version_flag(cli_runner):
    from hive_cli import __version__

    result = cli_runner.invoke(app, ["--version"])
    assert result.exit_code == 0 and __version__ in result.output


def test_bare_invocation_shows_help_and_does_not_crash(cli_runner):
    """The one argv shape ``dispatch(app, [])`` must handle: no args at all."""
    result = cli_runner.invoke(app, [])
    assert result.exit_code == 0
    assert "Usage: hive" in result.output


def test_work_commands_take_github_refs(cli_runner, monkeypatch):
    """These commands take GitHub refs too."""
    monkeypatch.setenv("COLUMNS", "200")
    subs = (
        "answer",
        "move",
        "comment",
        "approve",
        "stop",
        "attach",
        "watch",
        "dismiss",
        "undismiss",
    )
    for sub in subs:
        result = cli_runner.invoke(app, ["work", sub, "--help"])
        assert "local:ID, #N or gh:owner/repo#N" in result.output, sub


def test_work_fix_takes_to_and_force_and_prints_the_move(
    cli_runner, monkeypatch, temp_git_repo
):
    from hive_cli.services import work_fix, work_run

    monkeypatch.chdir(temp_git_repo)
    seen = {}

    def fake(ticket, root, opts, **kw):
        seen.update(kw, ticket=ticket, headless=opts.headless)
        report = work_run.RunReport(None, "t", "b", root, None, "waits")
        return work_fix.FixResult(1, 0, report, ("code-review", "development"))

    monkeypatch.setattr(work_fix, "fix", fake)
    monkeypatch.setattr("hive_cli.ui.views.work.run_report", lambda *a, **kw: "R\n")
    argv = ["work", "fix", "#7", "--to", "development", "--force"]
    out = cli_runner.invoke(app, argv)
    assert out.exit_code == 0, out.output
    assert seen == {
        "ticket": "#7", "to": "development", "force": True, "headless": True,
    }  # fmt: skip
    assert "Moved #7: code-review -> development.\nR\n" in out.output
