"""`hive work dismiss` end to end: a loop stopped for "no progress", a
person dismisses one finding, and the run goes on with a fixer that no
longer gets it. Local and s3 stores; FakeAgent and FakeS3, no network."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from conftest import CycloptsTestRunner
from fake_s3 import S3_CONFIG, FakeS3, use_s3
from test_work_run import FakeAgent

from hive_cli.agents.runner import StepResult
from hive_cli.agents.runners import RUNNERS
from hive_cli.app import app
from hive_cli.services import work_local, work_run

WORKFLOW = """
description: dismiss flow
steps:
  - {name: implement, agent: claude, prompt: "Do {{ ticket.title }}"}
  - name: verify
    loop:
      max: 5
      stop_if_no_progress: true
      fix:
        resume: implement
        prompt: "Fix {% for f in findings %}{{ f.id }} {% endfor %}"
    steps:
      - {name: review, agent: codex, prompt: review it}
"""


def _finding(fid: str) -> dict:
    return {"id": fid, "path": "feature.py", "severity": "major", "body": "bad"}


class Reviewer(FakeAgent):
    """The reviewer reports F1 and F2 twice, then passes."""

    def __call__(self, runner, argv, *, cwd, env, **kw):
        step = env["HIVE_WORK_STEP"]
        if step != "verify/review":
            return super().__call__(runner, argv, cwd=cwd, env=env, **kw)
        self.calls.append({"step": step, "argv": argv, "env": dict(env), "cwd": cwd})
        n = len([c for c in self.calls if c["step"] == step])
        note = {"verdict": "pass", "summary": "looks fine"}
        if n <= 2:
            note = {
                "verdict": "fail",
                "summary": "two problems",
                "findings": [_finding("F1"), _finding("F2")],
            }
        out = Path(env["HIVE_WORK_OUTBOX"])
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(note))
        return StepResult(exit_code=0, session_id="sess-r", got_result=True)


@pytest.fixture
def repo(temp_git_repo, isolated_worktrees, monkeypatch):
    subprocess.run(
        ["git", "config", "commit.gpgsign", "false"], cwd=temp_git_repo, check=True
    )
    wf = temp_git_repo / ".hive" / "workflows"
    wf.mkdir(parents=True)
    (wf / "t.yml").write_text(WORKFLOW)
    root = work_local.work_root(temp_git_repo)
    work_local.LocalTickets(root / "tickets").create("Add greeting", "Say hi.")
    monkeypatch.chdir(temp_git_repo)
    return temp_git_repo


def _run(repo, agent):
    opts = work_run.Options(
        workflow="t",
        runners=RUNNERS,
        launch=agent,
        headless=True,
        sleep=lambda s: None,
    )
    return work_run.run("local:1", repo, opts)


def _cli(*args):
    return CycloptsTestRunner().invoke(app, ["work", *args])


def _dismiss_and_continue(repo, agent):
    first = _run(repo, agent)
    assert (first.finished, first.reason) == ("needs-human", "verify: no progress")

    out = _cli("dismiss", "local:1", "F2", "--step", "verify/review")
    assert out.exit_code == 0, out.output
    assert out.output.startswith(
        "Dismissed F2 of verify/review (round 2, attempt 1). "
        "Continue with `hive work local:1`."
    )
    listed = _cli("findings", "local:1", "--status", "dismissed")
    assert listed.exit_code == 0 and "F2" in listed.output
    assert "F1" not in listed.output
    gate = _cli("findings", "local:1", "--status", "open", "--severity", "major")
    assert "F1" in gate.output and "F2" not in gate.output

    second = _run(repo, agent)
    assert second.finished == "done"
    fixes = [c for c in agent.calls if c["step"] == "verify/fix"]
    prompt = fixes[-1]["argv"][fixes[-1]["argv"].index("-p") + 1]
    assert "F1" in prompt and "F2" not in prompt  # the fixer never gets F2
    reviews = [m for m in second.artifacts if m.step == "verify/review"]
    # continued, not restarted: round 3 of the same epoch
    assert {m.epoch for m in reviews} == {1}
    assert max(m.round for m in reviews) == 3
    return second


def test_dismiss_lets_a_stopped_loop_go_on(repo):
    _dismiss_and_continue(repo, Reviewer())


def test_without_a_dismissal_the_rerun_restarts(repo):
    agent = Reviewer()
    _run(repo, agent)
    second = _run(repo, agent)
    reviews = [m for m in second.artifacts if m.step == "verify/review"]
    assert max(m.epoch for m in reviews) == 2  # retried on fresh rounds, as before


def _undismissed_restarts(repo):
    agent = Reviewer()
    _run(repo, agent)
    for command in ("dismiss", "undismiss"):
        out = _cli(command, "local:1", "F2")
        assert out.exit_code == 0, out.output
    second = _run(repo, agent)
    reviews = [m for m in second.artifacts if m.step == "verify/review"]
    assert max(m.epoch for m in reviews) == 2  # as if never dismissed


def test_an_undismissed_finding_makes_the_rerun_restart(repo):
    _undismissed_restarts(repo)


def test_an_undismissed_finding_on_the_s3_store(repo, monkeypatch):
    s3 = FakeS3()
    use_s3(repo, monkeypatch, s3, S3_CONFIG, ".hive.local.yml")
    _undismissed_restarts(repo)
    names = [k.split(".", 2)[-1] for k in s3.keys() if k.endswith("dismissed.json")]
    assert sorted(names) == ["2.undismissed.json", "dismissed.json"]


def test_dismiss_on_the_s3_store(repo, monkeypatch):
    s3 = FakeS3()
    use_s3(repo, monkeypatch, s3, S3_CONFIG, ".hive.local.yml")
    _dismiss_and_continue(repo, Reviewer())
    (key,) = [k for k in s3.keys() if k.endswith(".dismissed.json")]
    assert key.startswith("hive/1/verify/review/2-1.")
    # the mirror holds it: a gate shell (no AWS keys) reads it there
    run_dir = work_local.work_root(repo) / "runs" / "1"
    (round2,) = [
        a
        for a in work_local.LocalStore(run_dir).all()
        if a.meta.key == ("verify/review", 2, 1)
    ]
    assert [f.status for f in round2.meta.findings] == ["open", "dismissed"]


def test_an_older_dismissal_never_holds_off_a_restart():
    """After a dismissal let a loop go on, a later failure that is
    interrupted restarts on fresh rounds, as with no dismissal."""
    import yaml

    from hive_cli.services.work_restart import plan
    from hive_cli.work.artifacts import ArtifactMeta, Finding
    from hive_cli.work.models import Workflow

    flow = Workflow.model_validate(yaml.safe_load(WORKFLOW))

    def m(step, round_, outcome, findings=(), kind="agent"):
        return ArtifactMeta(
            ticket="local:1", workflow="t", step=step, kind=kind, round=round_,
            attempt=1, outcome=outcome, tree="t1", findings=list(findings),
        )  # fmt: skip

    def f(fid, status="open"):
        return Finding(id=fid, path="a.py", severity="major", body="x", status=status)

    stopped = [
        m("implement", 1, "pass"),
        m("verify/review", 1, "fail", [f("F1"), f("F2")]),
        m("verify/fix", 1, "pass", kind="fix"),
        m("verify/review", 2, "fail", [f("F1"), f("F2", "dismissed")]),
    ]
    assert plan(flow, stopped, {}, "t1").restart_from is None  # it goes on
    # it went on; round 3 failed and the run was interrupted there
    later = [*stopped, m("verify/fix", 2, "pass", kind="fix"),
             m("verify/review", 3, "fail", [f("F3")])]  # fmt: skip
    assert plan(flow, later, {}, "t1").restart_from == "verify"
