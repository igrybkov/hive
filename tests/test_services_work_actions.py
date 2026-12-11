"""Runner actions through a fake `Forge` (the protocol, no GitHub at all)."""

from __future__ import annotations

from pathlib import Path

from hive_cli.core.errors import HiveError
from hive_cli.services import work_actions
from hive_cli.work.actions import MarkPrReady, OpenPr
from hive_cli.work.ports import Forge, ForgeCapabilities, PullRequest


class FakeForge:
    name = "fake"
    capabilities = ForgeCapabilities()

    def __init__(self, fail_push: bool = False):
        self.pushed: list[str] = []
        self.prs: dict[str, PullRequest] = {}
        self.opened: list[dict] = []
        self.readied: list[int] = []
        self.fail_push = fail_push

    def push(self, worktree: Path, branch: str) -> None:
        if self.fail_push:
            raise HiveError("could not push: rejected")
        self.pushed.append(branch)

    def find_pr(self, branch: str) -> PullRequest | None:
        return self.prs.get(branch)

    def open_pr(self, branch, base, title, body, draft) -> PullRequest:
        self.opened.append(
            {"branch": branch, "base": base, "title": title, "body": body}
        )
        pr = PullRequest(len(self.opened), f"https://x/pull/{len(self.opened)}", draft)
        self.prs[branch] = pr
        return pr

    def mark_ready(self, pr: PullRequest) -> None:
        self.readied.append(pr.number)
        self.prs = {b: PullRequest(p.number, p.url, False) for b, p in self.prs.items()}


CTX = {"ticket": {"title": "Add greeting", "url": "https://x/issues/7"}}


def _render(text: str) -> str:
    from hive_cli.work import templates

    return templates.render(text, CTX, shell=False, search=[])


def _run(forge, step):
    return work_actions.execute(
        forge, step, worktree=Path("/wt"), branch="b1", base="main", render=_render
    )


def test_fake_forge_meets_the_protocol():
    forge: Forge = FakeForge()
    assert forge.capabilities.line_comments is False


def test_open_pr_pushes_and_opens_a_draft_with_default_text():
    forge = FakeForge()
    got = _run(forge, OpenPr(name="open", action="open_pr"))
    assert got.outcome == "pass"
    assert forge.pushed == ["b1"]
    assert forge.opened == [
        {
            "branch": "b1",
            "base": "main",
            "title": "Add greeting",
            "body": "Closes https://x/issues/7\n",
        }
    ]
    assert forge.prs["b1"].draft is True
    assert "draft pull request #1: https://x/pull/1" in got.summary


def test_open_pr_renders_title_and_body_templates():
    forge = FakeForge()
    step = OpenPr(
        name="open",
        action="open_pr",
        draft=False,
        title="feat: {{ ticket.title | lower }}",
        body="Body for {{ ticket.title }}",
    )
    _run(forge, step)
    assert forge.opened[0]["title"] == "feat: add greeting"
    assert forge.opened[0]["body"] == "Body for Add greeting"
    assert forge.prs["b1"].draft is False


def test_open_pr_again_reuses_the_open_pr():
    forge = FakeForge()
    _run(forge, OpenPr(name="open", action="open_pr"))
    got = _run(forge, OpenPr(name="open", action="open_pr"))
    assert len(forge.opened) == 1 and forge.pushed == ["b1", "b1"]
    assert got.outcome == "pass" and "already open" in got.summary


def test_mark_ready_pushes_then_takes_the_pr_out_of_draft():
    forge = FakeForge()
    _run(forge, OpenPr(name="open", action="open_pr"))
    got = _run(forge, MarkPrReady(name="ready", action="mark_pr_ready"))
    assert (got.outcome, forge.readied, forge.pushed) == ("pass", [1], ["b1", "b1"])
    again = _run(forge, MarkPrReady(name="ready", action="mark_pr_ready"))
    assert again.outcome == "pass" and forge.readied == [1]


def test_mark_ready_without_a_pr_fails():
    got = _run(FakeForge(), MarkPrReady(name="ready", action="mark_pr_ready"))
    assert got.outcome == "fail" and "no open pull request for b1" in got.summary


def test_forge_errors_are_step_errors():
    got = _run(FakeForge(fail_push=True), OpenPr(name="open", action="open_pr"))
    assert got.outcome == "error"
    assert "could not push: rejected" in got.summary
