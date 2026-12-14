"""A chat take on an s3 artifact store, and a workflow folder's own skill
in a chat take's prompt. The rest of `hive work take` is in
tests/test_work_chat.py."""

from __future__ import annotations

import pytest
from fake_s3 import FakeS3
from test_work_chat import _claims, _finish, _front, _opts, _take, repo  # noqa: F401
from test_work_run import FakeAgent, _use_s3

from hive_cli.core.errors import HiveError
from hive_cli.services import work_chat, work_local, work_run


def test_a_chat_take_on_s3_lets_the_next_headless_run_go_on(repo, monkeypatch):  # noqa: F811
    """done writes through the runner's store: the next run's mirror check
    finds every file in the bucket."""
    s3 = FakeS3()
    _use_s3(repo, monkeypatch, s3)
    agent = FakeAgent()
    taken = _take(repo, agent)
    assert _finish(repo, taken, summary="Planned.").state == "review"
    keys = [k for (_, k) in s3.objects]
    assert "hive/1/planning@1/planning/1-1.md" in keys
    report = work_run.run("local:1", repo, _opts(agent, "interactive"))
    assert report.state == "review"
    assert agent.calls == []


SKILL = """---
name: notes
description: Write notes.
---

Write the notes with care.
"""


def _workflow_folder(root, prompt: str):
    folder = root / ".hive" / "workflows" / "wfskill"
    (folder / "skills" / "notes").mkdir(parents=True)
    (folder / "skills" / "notes" / "SKILL.md").write_text(SKILL)
    (folder / "workflow.yml").write_text(
        "defaults:\n  agent: claude\nstates:\n  planning:\n"
        f"    mode: interactive\n    prompt: {prompt!r}\n    next: done\n"
    )


def test_take_sends_a_workflow_folder_skill_as_text(repo):  # noqa: F811
    """The chat does not load the workflow's plugin: `/notes` would not
    resolve there, so the take prints the skill's text instead."""
    _workflow_folder(repo, "/notes for {{ ticket.title }}")
    taken = _take(repo, FakeAgent(), "wfskill")
    assert not taken.prompt.lstrip().startswith("/notes")
    assert "Write the notes with care." in taken.prompt
    assert "name: notes" not in taken.prompt  # no frontmatter
    assert "Skill arguments: for Add greeting" in taken.prompt
    assert "<<<TICKET local:1" in taken.prompt  # the preamble stays


def test_take_keeps_a_skill_from_outside_the_workflow_folder(repo):  # noqa: F811
    """A repo or user skill: the chat loads it, so `/grill` stays."""
    (repo / ".claude" / "skills" / "grill").mkdir(parents=True)
    (repo / ".claude" / "skills" / "grill" / "SKILL.md").write_text("grill")
    _workflow_folder(repo, "/grill the plan")
    taken = _take(repo, FakeAgent(), "wfskill")
    assert taken.prompt.startswith("/grill the plan")


def test_a_workflow_skill_gets_its_arguments_and_folder(repo):  # noqa: F811
    """The substitutions Claude's skill loader would make."""
    _workflow_folder(repo, "/notes alpha 'b c'")
    skill = repo / ".hive" / "workflows" / "wfskill" / "skills" / "notes"
    (skill / "SKILL.md").write_text(
        SKILL + "Run ${CLAUDE_SKILL_DIR}/scripts/plan.sh $0.\n"
        "Second: $ARGUMENTS[1]. All: $ARGUMENTS. Missing: [$5].\n"
    )
    taken = _take(repo, FakeAgent(), "wfskill")
    assert f"Run {skill}/scripts/plan.sh alpha." in taken.prompt
    assert "Second: b c. All: alpha 'b c'. Missing: []." in taken.prompt
    assert "${CLAUDE_SKILL_DIR}" not in taken.prompt


def test_render_skill_leaves_other_dollars_alone(tmp_path):
    body = "cost $5x, ${CLAUDE_SESSION_ID}, $ARGUMENTSX"
    out = work_chat.render_skill(body, "a", tmp_path)
    assert out == "cost $5x, ${CLAUDE_SESSION_ID}, $ARGUMENTSX"


def test_done_after_a_failed_settle_settles_without_recording_again(
    repo,  # noqa: F811
    monkeypatch,
):
    """The result is stored, then settling fails (say, s3 is down): the same
    done settles from the stored result, with no second commit or write."""
    taken = _take(repo, FakeAgent())
    real = work_chat.work_states.settle
    down = [True]

    def settle(*a, **kw):
        if down[0]:
            raise HiveError("s3 is down")
        return real(*a, **kw)

    monkeypatch.setattr(work_chat.work_states, "settle", settle)
    with pytest.raises(HiveError, match="s3 is down"):
        _finish(repo, taken, summary="Planned.")
    commits = []
    monkeypatch.setattr(
        work_chat.work_commits, "commit_changes", lambda *a: commits.append(a)
    )
    down[0] = False
    done = _finish(repo, taken)
    assert (done.outcome, done.state) == ("pass", "review")
    assert commits == []
    store = work_local.LocalStore(work_local.work_root(repo) / "runs" / "1")
    [art] = [a for a in store.all() if a.meta.step == taken.step]
    assert "Planned." in art.body  # the first done's result
    assert _claims(repo).read() is None


def test_release_refuses_when_another_chat_took_over_meanwhile(
    repo,  # noqa: F811
    monkeypatch,
):
    """A takeover between the take id check and the release: the new take
    stays, and so does the ticket's in-progress marker."""
    taken = _take(repo, FakeAgent())
    real = work_chat._chat_claim

    def checked_then_taken_over(t, take_id):
        claim = real(t, take_id)
        t.claims.hand_over(claim, work_chat.chat_owner("other"), claim.step, 60, {})
        return claim

    monkeypatch.setattr(work_chat, "_chat_claim", checked_then_taken_over)
    with pytest.raises(HiveError, match="has ended"):
        work_chat.release("local:1", repo, taken.take_id)
    assert _claims(repo).read().owner.endswith(":chat:other")
    assert _front(repo)["hive"] == "in-progress"


def test_render_skill_expands_each_placeholder_once(tmp_path):
    assert (
        work_chat.render_skill("a $ARGUMENTS b", "$ARGUMENTS x", tmp_path)
        == "a $ARGUMENTS x b"
    )
    assert work_chat.render_skill("$0", "'$ARGUMENTS'", tmp_path) == "$ARGUMENTS"
    assert work_chat.render_skill("$1", "a ${CLAUDE_SKILL_DIR}", tmp_path) == (
        "${CLAUDE_SKILL_DIR}"
    )
