"""work_commits: which commit failures are signing ones, and holding a
batch's results when its commit failed."""

from __future__ import annotations

import pytest

from hive_cli.services import work_commits
from hive_cli.work.artifacts import COMMIT, Artifact, ArtifactMeta


def _art(step, kind="agent", outcome="pass", **kw) -> Artifact:
    meta = ArtifactMeta(
        ticket="local:1", workflow="w", step=step, kind=kind,
        round=1, attempt=1, outcome=outcome, **kw,
    )  # fmt: skip
    return Artifact(meta=meta, body=f"## Summary\n\ndid {step}\n")


@pytest.mark.parametrize(
    "text",
    [
        "error: 1Password: agent returned an error\nfatal: failed to write commit",
        "error: gpg failed to sign the data\nfatal: failed to write commit object",
        "error: signing failed: failed to fill whole buffer",
        "error: Couldn't sign: agent refused operation",
    ],
)
def test_signing_failures_are_recognized(text):
    assert work_commits.signing_failed(text)
    reason = work_commits.failure_reason(text)
    assert reason.startswith(
        "commit signing failed: unlock your signing agent, then rerun (git: "
    )


def test_a_hook_failure_is_not_a_signing_failure():
    text = "trailing-whitespace....Failed\n- hook id: trailing-whitespace"
    assert not work_commits.signing_failed(text)
    reason = work_commits.failure_reason(text)
    assert reason == (
        "hive could not commit the step's work: trailing-whitespace....Failed; "
        "fix the cause, then rerun"
    )


# A signing failure as git prints it after pre-commit's output (local:7).
REAL = (
    "ruff (legacy alias)....Passed\nruff format....Passed\ncomplexipy....Passed\n"
    "ruff (legacy alias)....(no files to check)Skipped\n"
    "error: 1Password: agent returned an error\n\n"
    "fatal: failed to write commit object\n"
)
GIT_SAID = "1Password: agent returned an error / failed to write commit object"


def test_git_error_lines_win_over_hook_output():
    assert work_commits.error_line(REAL) == GIT_SAID
    assert work_commits.failure_reason(REAL) == (
        "commit signing failed: unlock your signing agent, then rerun "
        f"(git: {GIT_SAID})"
    )


def test_a_failed_hook_after_passing_ones_is_named():
    text = (
        "ruff....Passed\nruff format....Failed\n- hook id: ruff-format\n"
        "- files were modified by this hook"
    )
    assert work_commits.error_line(text) == "ruff format....Failed"


def test_error_line_falls_back_to_the_last_line():
    assert work_commits.error_line("something odd\nlast words\n\n") == "last words"
    assert work_commits.error_line("") == ""
    assert len(work_commits.error_line("x" * 500)) == work_commits.LINE_MAX


def test_headline_of_a_push_error():
    error = work_commits.push_error("could not push b to origin: denied")
    assert work_commits.headline(error).startswith("could not push b")


def test_hold_keeps_each_agent_outcome_and_skips_shell():
    done = _art("a")
    failed = _art("b", outcome="fail")
    crashed = _art("c", outcome="error", error_kind="timeout")
    shell = _art("t", kind="shell")
    held = work_commits.hold([done, failed, crashed, shell], "gpg failed")
    assert held == [done, failed, crashed]
    assert (done.meta.outcome, done.meta.error_kind, done.meta.kept_outcome) == (
        "error", COMMIT, "pass",
    )  # fmt: skip
    assert failed.meta.kept_outcome == "fail"
    assert "## Commit failed" in done.body and "gpg failed" in done.body
    # An agent that errored after editing files is held too: its own kind
    # comes back once the work is committed.
    assert (crashed.meta.error_kind, crashed.meta.kept_outcome) == (COMMIT, "error")
    assert crashed.meta.kept_error_kind == "timeout"
    assert shell.meta.outcome == "pass"


def test_batch_message_needs_an_agent_step():
    assert work_commits.batch_message([_art("t", kind="shell")], []) is None
    message = work_commits.batch_message([_art("a")], ["b"])
    assert message == "a: did a\n\nAlso holds unfinished work of b (stopped)."


def test_failure_reason_says_a_push_failed():
    error = work_commits.push_error("could not push b to origin: denied")
    reason = work_commits.failure_reason(error)
    assert reason.startswith(
        "hive committed the step's work but could not push it: could not push b"
    )
