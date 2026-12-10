"""`hive work local:N --headless` end to end, with a fake agent launcher.

A real git repo and worktree, real shell steps, real artifacts on disk.
The "agent" is a function: it edits a file and leaves a `hive work done`
note in the outbox, the way a real agent's call would.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from conftest import CycloptsTestRunner

from hive_cli.agents.runner import AgentEvent, StepResult
from hive_cli.agents.runners import RUNNERS
from hive_cli.app import app
from hive_cli.services import work_local, work_run
from hive_cli.services.work_steps import startup_checks

WORKFLOW = """
description: test flow
steps:
  - {name: implement, agent: claude, prompt: "Do {{ ticket.title }}"}
  - name: verify
    loop:
      max: 3
      fix: {resume: implement, prompt: "Fix: {{ feedback | length }} problem(s)"}
    steps:
      - {name: test, shell: "test -f fixed.txt"}
      - {name: review, agent: codex, prompt: review it}
  - {name: open, action: open_pr}
"""


class FakeAgent:
    """Scripted agent: decides verdicts per step, records what it was given."""

    def __init__(self, verdicts=None, skip_done=()):
        self.verdicts = verdicts or {}
        self.skip_done = set(skip_done)
        self.calls: list[dict] = []

    def __call__(self, runner, argv, *, cwd, env, timeout, on_event):
        step = env["HIVE_WORK_STEP"]
        self.calls.append({"step": step, "argv": argv, "env": dict(env), "cwd": cwd})
        if step == "verify/fix":
            (Path(cwd) / "fixed.txt").write_text("ok\n")
        if step == "implement":
            (Path(cwd) / "feature.py").write_text("print('hi')\n")
        on_event(AgentEvent("session", session_id=f"sess-{step}"))
        if step not in self.skip_done:
            note = {
                "verdict": self.verdicts.get(step, "pass"),
                "summary": f"did {step}",
            }
            out = Path(env["HIVE_WORK_OUTBOX"])
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(json.dumps(note))
        return StepResult(exit_code=0, session_id=f"sess-{step}", cost_usd=0.5)


@pytest.fixture
def repo(temp_git_repo, isolated_worktrees):
    subprocess.run(
        ["git", "config", "commit.gpgsign", "false"], cwd=temp_git_repo, check=True
    )
    wf = temp_git_repo / ".hive" / "workflows"
    wf.mkdir(parents=True)
    (wf / "t.yml").write_text(WORKFLOW)
    root = work_local.work_root(temp_git_repo)
    work_local.LocalTickets(root / "tickets").create("Add greeting", "Say hi.")
    return temp_git_repo


def _run(repo, agent, **kw):
    kw.setdefault("headless", True)
    kw.setdefault("headless", True)
    opts = work_run.Options(
        workflow="t", runners=RUNNERS, launch=agent, sleep=lambda s: None, **kw
    )
    return work_run.run("local:1", repo, opts)


def _log(worktree: Path) -> list[str]:
    out = subprocess.run(
        ["git", "log", "--format=%s"], cwd=worktree, capture_output=True, text=True
    )
    return out.stdout.splitlines()


def test_fails_once_then_fixed_ends_at_local_branch(repo):
    agent = FakeAgent()
    report = _run(repo, agent)
    assert (report.finished, report.branch) == ("done", "local-1-add-greeting")
    steps = [m.key for m in report.artifacts]
    assert ("verify/test", 1, 1) in steps and ("verify/fix", 1, 1) in steps
    assert ("verify/test", 2, 1) in steps
    # implement, fix, round-2 review: round 1's failed test ended the block.
    assert report.cost_usd == pytest.approx(0.5 * 3)
    # The runner committed after agent steps; the agent never did.
    log = _log(report.worktree)
    assert "implement: did implement" in log
    assert "verify/fix: did verify/fix" in log
    status = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=report.worktree,
        capture_output=True,
        text=True,
    )
    assert status.stdout == ""  # .work/ and .codex/rules are git-excluded
    # The fixer resumed implement's session with the batched feedback.
    fix = next(c for c in agent.calls if c["step"] == "verify/fix")
    assert fix["argv"][:3] == ["claude", "--resume", "sess-implement"]
    assert "Fix: 1 problem(s)" in fix["argv"][fix["argv"].index("-p") + 1]
    # No forge: the action step records a skip.
    (opened,) = [m for m in report.artifacts if m.step == "open"]
    assert opened.outcome == "pass"
    ticket = work_local.LocalTickets(work_local.work_root(repo) / "tickets").get("1")
    assert ticket.status == "done"


def test_agent_env_is_allowlisted(repo, monkeypatch):
    monkeypatch.setenv("GH_TOKEN", "x")
    monkeypatch.setenv("CLAUDE_CODE_MESSAGING_TOKEN", "x")
    agent = FakeAgent()
    _run(repo, agent)
    env = agent.calls[0]["env"]
    assert "GH_TOKEN" not in env and "CLAUDE_CODE_MESSAGING_TOKEN" not in env
    assert {"HIVE_WORK_STEP", "HIVE_WORK_OUTBOX", "HIVE_WORK_DIR", "PATH"} <= set(env)


def test_step_without_done_fails_the_run(repo):
    report = _run(repo, FakeAgent(skip_done={"implement"}))
    assert report.finished == "failed"
    (impl,) = report.artifacts
    assert impl.outcome == "fail"


def test_rerun_continues_from_artifacts(repo):
    first = FakeAgent(skip_done={"implement"})
    _run(repo, first)
    # Same step, same round and attempt are taken: the failed run is final.
    report = _run(repo, FakeAgent())
    assert report.finished == "failed"


def test_claim_blocks_a_second_runner(repo):
    root = work_local.work_root(repo)
    claims = work_local.LocalClaims(root / "runs" / "1")
    claims.acquire("other:1:x", "implement", ttl=600)
    with pytest.raises(Exception, match="claimed by other:1:x"):
        _run(repo, FakeAgent())


def test_codex_gets_rules_file(repo):
    report = _run(repo, FakeAgent())
    rules = (report.worktree / ".codex" / "rules" / "hive.rules").read_text()
    assert 'decision="forbidden"' in rules


def test_startup_checks():
    with pytest.raises(Exception, match="copilot is not on PATH"):
        startup_checks({"copilot"}, {}, which=lambda name: None)
    warnings = startup_checks(
        {"claude"}, {"ANTHROPIC_API_KEY": "k"}, which=lambda name: "/bin/x"
    )
    assert "ANTHROPIC_API_KEY" in warnings[0]


class TestCommands:
    def test_done_writes_outbox_and_rejects_bad_findings(self, tmp_path, monkeypatch):
        outbox = tmp_path / ".work" / "outbox" / "review.1-1.json"
        monkeypatch.setenv("HIVE_WORK_OUTBOX", str(outbox))
        monkeypatch.setenv("HIVE_WORK_STEP", "review")
        bad = tmp_path / "f.yml"
        bad.write_text("- path: a.py\n  severity: hgih\n  body: x\n")
        runner = CycloptsTestRunner()
        result = runner.invoke(
            app, ["work", "done", "--verdict", "fail", "--findings", str(bad)]
        )
        assert result.exit_code != 0
        assert "f.yml:2:13: [0].severity" in result.output
        assert not outbox.exists()
        bad.write_text("- path: a.py\n  line: 3\n  severity: major\n  body: x\n")
        result = runner.invoke(
            app, ["work", "done", "--verdict", "fail", "--findings", str(bad)]
        )
        assert result.exit_code == 0, result.output
        note = json.loads(outbox.read_text())
        assert note["verdict"] == "fail"
        assert note["findings"][0]["id"] == "F1"

    def test_done_outside_a_step(self):
        result = CycloptsTestRunner().invoke(app, ["work", "done", "--verdict", "pass"])
        assert result.exit_code != 0
        assert "not inside a hive work step" in result.output

    def test_findings_gate_show_status(self, repo, monkeypatch):
        class ReviewAgent(FakeAgent):
            def __call__(self, runner, argv, *, cwd, env, timeout, on_event):
                result = super().__call__(
                    runner, argv, cwd=cwd, env=env, timeout=timeout, on_event=on_event
                )
                if env["HIVE_WORK_STEP"] == "verify/review":
                    note = json.loads(Path(env["HIVE_WORK_OUTBOX"]).read_text())
                    note["findings"] = [
                        {"id": "F1", "path": "a.py", "severity": "minor", "body": "nit"}
                    ]
                    Path(env["HIVE_WORK_OUTBOX"]).write_text(json.dumps(note))
                return result

        _run(repo, ReviewAgent())
        runner = CycloptsTestRunner()
        gate = runner.invoke(
            app, ["work", "findings", "local:1", "--severity", "major", "--none"]
        )
        assert gate.exit_code == 0, gate.output
        any_ = runner.invoke(app, ["work", "findings", "local:1", "--none"])
        assert any_.exit_code == 1 and "F1" in any_.output
        shown = runner.invoke(app, ["work", "show", "local:1"])
        assert "## implement  round 1, attempt 1: pass" in shown.output
        status = runner.invoke(app, ["work", "status"])
        assert "local:1" in status.output and "done" in status.output


def test_stopped_run_resumes_from_artifacts(repo):
    class Interrupting(FakeAgent):
        def __call__(self, runner, argv, *, cwd, env, timeout, on_event):
            if env["HIVE_WORK_STEP"] == "verify/review":
                raise KeyboardInterrupt
            return super().__call__(
                runner, argv, cwd=cwd, env=env, timeout=timeout, on_event=on_event
            )

    # Round 1: test fails, fixer runs; round 2: test passes, review is cut.
    with pytest.raises(KeyboardInterrupt):
        _run(repo, Interrupting())
    root = work_local.work_root(repo)
    assert work_local.LocalClaims(root / "runs" / "1").read() is None
    assert work_local.LocalTickets(root / "tickets").get("1").status == "ready"

    again = FakeAgent()
    report = _run(repo, again)
    assert report.finished == "done"
    assert [c["step"] for c in again.calls] == ["verify/review"]


def test_failed_commit_is_an_error_not_silent(repo):
    hook = repo / ".git" / "hooks" / "pre-commit"
    hook.write_text("#!/bin/sh\necho 'agent returned an error' >&2\nexit 1\n")
    hook.chmod(0o755)
    report = _run(repo, FakeAgent())
    assert report.finished == "needs-human"
    impl = [m for m in report.artifacts if m.step == "implement"]
    assert [m.outcome for m in impl] == ["error"] * 4
    store = work_local.LocalStore(work_local.work_root(repo) / "runs" / "1")
    body = next(a.body for a in store.all() if a.meta.step == "implement")
    assert "Commit failed" in body and "agent returned an error" in body


def test_heartbeat_renews_and_records_session(tmp_path):
    claims = work_local.LocalClaims(tmp_path)
    claim = claims.acquire("me:1:r", "implement", ttl=0.3)
    beat = work_run.Heartbeat(claims, claim, ttl=0.3)
    first = claims.read().expires
    with beat:
        import time

        time.sleep(0.35)
    assert claims.read().expires > first
    beat.on_event("implement", AgentEvent("session", session_id="thread-1"))
    assert claims.read().session_id == "thread-1"


def test_errors_never_hard_wrap(monkeypatch, capsys):
    from rich.console import Console

    from hive_cli.ui import console

    monkeypatch.setattr(console, "console", Console(stderr=True, width=20))
    long = "/a/very/long/path/to/f.yml:2:13: [0].severity"
    console.error(long)
    assert long in capsys.readouterr().err
