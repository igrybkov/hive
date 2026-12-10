"""`hive ticket show` and services/tickets.py (gh faked through core.proc)."""

from __future__ import annotations

import json

import pytest
from conftest import CycloptsTestRunner

from hive_cli.app import app
from hive_cli.core.errors import HiveError
from hive_cli.services import tickets

ISSUE = {
    "number": 12,
    "title": "Add login",
    "state": "OPEN",
    "url": "https://github.com/o/r/issues/12",
    "body": "Users need to log in.",
    "labels": [{"name": "feature"}],
    "comments": [
        {
            "author": {"login": "ann"},
            "createdAt": "2026-12-01T10:00:00Z",
            "body": "Use OAuth.",
        }
    ],
}


class TestParseRef:
    @pytest.mark.parametrize(
        ("text", "number", "repo"),
        [("12", 12, None), ("#12", 12, None), ("gh:o/r#12", 12, "o/r")],
    )
    def test_accepted(self, text, number, repo):
        assert tickets.parse_ref(text) == tickets.TicketRef(number, repo)

    @pytest.mark.parametrize("text", ["", "abc", "gh:o#1", "12x"])
    def test_rejected(self, text):
        with pytest.raises(HiveError, match="not a ticket reference"):
            tickets.parse_ref(text)


class TestShowService:
    def test_parses_gh_json(self, fake_proc, tmp_path):
        fake_proc.script(["gh", "issue", "view"], stdout=json.dumps(ISSUE))
        view = tickets.show(tickets.TicketRef(12), tmp_path)
        assert view.title == "Add login"
        assert view.labels == ["feature"]
        assert view.comments[0].author == "ann"
        assert fake_proc.count("gh", "issue", "view", "12") == 1

    def test_repo_flag(self, fake_proc, tmp_path):
        fake_proc.script(["gh"], stdout=json.dumps(ISSUE))
        tickets.show(tickets.TicketRef(12, "o/r"), tmp_path)
        assert fake_proc.calls[0][-2:] == ["--repo", "o/r"]

    def test_gh_failure(self, fake_proc, tmp_path):
        fake_proc.script(["gh"], stderr="no such issue", returncode=1)
        with pytest.raises(HiveError, match="no such issue"):
            tickets.show(tickets.TicketRef(99), tmp_path)


class TestShowCommand:
    def test_prints_ticket(self, cli_runner: CycloptsTestRunner, fake_proc):
        fake_proc.script(["gh"], stdout=json.dumps(ISSUE))
        result = cli_runner.invoke(app, ["ticket", "show", "12"])
        assert result.exit_code == 0
        assert result.output.startswith("#12 Add login\nopen · labels: feature\n")
        assert "Users need to log in." in result.output
        assert "--- ann at 2026-12-01T10:00:00Z\nUse OAuth." in result.output

    def test_bad_ref_exits_nonzero(self, cli_runner: CycloptsTestRunner, fake_proc):
        result = cli_runner.invoke(app, ["ticket", "show", "nope"])
        assert result.exit_code == 1
        assert "not a ticket reference" in result.output
        assert fake_proc.calls == []
