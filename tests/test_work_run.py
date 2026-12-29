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
from hive_cli.core.errors import HiveError
from hive_cli.services import work_local, work_run, work_steps
from hive_cli.services.work_checks import startup_checks
from hive_cli.services.work_steps import NUDGE
from hive_cli.work import engine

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
    """Scripted agent: decides verdicts per step, records what it was given.

    skip_done: never runs `hive work done`. done_on_nudge: runs it only when
    resumed with the nudge. results: per step, a StepResult override (exit
    code, no result event, a usage limit...) and no note.
    """

    def __init__(
        self, verdicts=None, skip_done=(), done_on_nudge=(), results=None, stderr=None
    ):
        self.stderr = stderr or {}
        self.verdicts = verdicts or {}
        self.skip_done = set(skip_done)
        self.done_on_nudge = set(done_on_nudge)
        self.results = results or {}
        self.calls: list[dict] = []

    def __call__(
        self, runner, argv, *, cwd, env, timeout, on_event, stderr_log=None, **kw
    ):
        step = env["HIVE_WORK_STEP"]
        if stderr_log and step in self.stderr:
            stderr_log.write_text(self.stderr[step])
        self.calls.append({"step": step, "argv": argv, "env": dict(env), "cwd": cwd})
        if step == "verify/fix":
            (Path(cwd) / "fixed.txt").write_text("ok\n")
        if step == "implement":
            (Path(cwd) / "feature.py").write_text("print('hi')\n")
        on_event(AgentEvent("session", session_id=f"sess-{step}"))
        scripted = self.results.get(step)
        if callable(scripted):
            scripted = scripted(len([c for c in self.calls if c["step"] == step]))
        if scripted is not None:
            return scripted
        nudged = NUDGE in argv
        if step in self.done_on_nudge and not nudged:
            pass
        elif step not in self.skip_done:
            note = {
                "verdict": self.verdicts.get(step, "pass"),
                "summary": f"did {step}",
            }
            out = Path(env["HIVE_WORK_OUTBOX"])
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(json.dumps(note))
        return StepResult(
            exit_code=0, session_id=f"sess-{step}", cost_usd=0.5, got_result=True
        )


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
    kw.setdefault("sleep", lambda s: None)
    opts = work_run.Options(workflow="t", runners=RUNNERS, launch=agent, **kw)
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


def test_step_without_done_is_nudged_once_then_fails(repo):
    agent = FakeAgent(skip_done={"implement"})
    report = _run(repo, agent)
    assert report.finished == "failed"
    (impl,) = report.artifacts
    assert impl.outcome == "fail"
    assert impl.cost_usd == pytest.approx(1.0)  # both launches count
    first, nudge = agent.calls
    assert nudge["argv"][:3] == ["claude", "--resume", "sess-implement"]
    assert nudge["argv"][nudge["argv"].index("-p") + 1] == NUDGE
    assert nudge["env"]["HIVE_WORK_OUTBOX"] == first["env"]["HIVE_WORK_OUTBOX"]


def test_nudge_that_works_passes_the_step(repo):
    agent = FakeAgent(done_on_nudge={"implement"})
    report = _run(repo, agent)
    assert report.finished == "done"
    impl = [m for m in report.artifacts if m.step == "implement"]
    assert [(m.attempt, m.outcome) for m in impl] == [(1, "pass")]


@pytest.mark.parametrize(
    "result",
    [
        StepResult(exit_code=1, got_result=True),
        StepResult(exit_code=0),  # no final result event
    ],
)
def test_crash_or_missing_result_is_an_error_with_retries(repo, result):
    agent = FakeAgent(results={"implement": result})
    report = _run(repo, agent)
    assert report.finished == "needs-human"
    impl = [m for m in report.artifacts if m.step == "implement"]
    assert [m.outcome for m in impl] == ["error"] * 4
    assert len(agent.calls) == 4  # never nudged


def test_codex_bad_flag_goes_to_a_human_at_once(repo):
    def review(n):
        return StepResult(exit_code=2, final_text="error: unexpected argument")

    agent = FakeAgent(results={"verify/review": review})
    # Make round 1's test pass, so review runs in round 1.
    (repo / "fixed.txt").write_text("ok\n")
    subprocess.run(["git", "add", "fixed.txt"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "fixed"], cwd=repo, check=True)
    report = _run(repo, agent)
    assert report.finished == "needs-human"
    assert report.reason == "verify/review: bad_flag error, not retried"
    reviews = [m for m in report.artifacts if m.step == "verify/review"]
    assert [(m.outcome, m.error_kind) for m in reviews] == [("error", "bad_flag")]


def test_rerun_continues_from_artifacts(repo):
    first = FakeAgent(skip_done={"implement"})
    assert _run(repo, first).finished == "failed"
    # Running a stopped ticket again retries where it stopped, as attempt 2.
    report = _run(repo, FakeAgent())
    assert report.finished == "done"
    implement = [m for m in report.artifacts if m.step == "implement"]
    assert [(m.attempt, m.outcome) for m in implement] == [(1, "fail"), (2, "pass")]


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


LOGINS = ("CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY", "CODEX_API_KEY")
FORGE = ("GH_TOKEN", "GITHUB_TOKEN")


def _auth(repo, **modes):
    from hive_cli.config import reset_settings

    body = "".join(f"    {agent}: {mode}\n" for agent, mode in modes.items())
    (repo / ".hive.yml").write_text(f"work:\n  agent_auth:\n{body}")
    reset_settings()


def _env_names(agent: FakeAgent, step: str | None = None) -> set[str]:
    return {k for c in agent.calls if step in (None, c["step"]) for k in c["env"]}


def test_logins_stay_out_by_default(repo, monkeypatch):
    for name in (*LOGINS, *FORGE):
        monkeypatch.setenv(name, "x")
    agent = FakeAgent()
    _run(repo, agent)
    assert agent.calls
    assert not _env_names(agent) & {*LOGINS, *FORGE}


def test_oauth_token_mode_passes_only_the_token(repo, monkeypatch):
    for name in (*LOGINS, *FORGE):
        monkeypatch.setenv(name, "x")
    monkeypatch.chdir(repo)
    _auth(repo, claude="oauth_token")
    agent = FakeAgent()
    _run(repo, agent)
    claude = _env_names(agent, "implement")
    assert "CLAUDE_CODE_OAUTH_TOKEN" in claude
    assert not claude & {"ANTHROPIC_API_KEY", "CODEX_API_KEY", *FORGE}
    # codex keeps its default (login): no key of either agent reaches it.
    assert not _env_names(agent, "verify/review") & {*LOGINS, *FORGE}


def test_api_key_mode_passes_the_key_and_drops_the_warning(repo, monkeypatch):
    def warned() -> list[str]:
        return [
            w
            for w in startup_checks(
                {"claude"}, {"ANTHROPIC_API_KEY": "k"}, which=lambda n: "/bin/x"
            )
            if "ANTHROPIC_API_KEY" in w
        ]

    monkeypatch.chdir(repo)
    assert warned()  # default config: the key is set but not used
    _auth(repo, claude="api_key")
    assert warned() == []
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    agent = FakeAgent()
    _run(repo, agent)
    assert "ANTHROPIC_API_KEY" in _env_names(agent, "implement")


def test_a_missing_login_key_fails_before_any_step(repo, monkeypatch):
    from hive_cli.services import work_checks

    def no_version():
        raise AssertionError("codex --version ran before the auth check")

    monkeypatch.chdir(repo)
    monkeypatch.setattr(work_checks, "_codex_version", no_version)
    _auth(repo, claude="oauth_token", codex="api_key")
    with pytest.raises(HiveError, match="CLAUDE_CODE_OAUTH_TOKEN") as info:
        startup_checks({"claude"}, {}, which=lambda n: "/bin/x")
    assert "claude setup-token" in (info.value.hint or "")
    with pytest.raises(HiveError, match="CODEX_API_KEY"):
        startup_checks({"codex"}, {}, which=lambda n: "/bin/x")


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
            def __call__(self, runner, argv, *, cwd, env, timeout, on_event, **kw):
                result = super().__call__(
                    runner,
                    argv,
                    cwd=cwd,
                    env=env,
                    timeout=timeout,
                    on_event=on_event,
                    **kw,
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
        bare = runner.invoke(app, ["work", "show", "1"])  # a bare id is local
        assert bare.exit_code == 0, bare.output
        assert "## implement  round 1, attempt 1: pass" in bare.output
        status = runner.invoke(app, ["work", "status"])
        assert "local:1" in status.output and "done" in status.output


def test_stopped_run_resumes_from_artifacts(repo):
    class Interrupting(FakeAgent):
        def __call__(self, runner, argv, *, cwd, env, timeout, on_event, **kw):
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


def _failing_hook(repo, tmp_path, times: int | None = None):
    """A pre-commit hook that fails the commit like a locked 1Password, the
    first `times` commits (None: always)."""
    hook = repo / ".git" / "hooks" / "pre-commit"
    count = tmp_path / "commits"
    limit = 10**6 if times is None else times
    hook.write_text(
        "#!/bin/sh\n"
        f'n=$(cat "{count}" 2>/dev/null || echo 0); echo $((n+1)) > "{count}"\n'
        f'[ "$n" -ge {limit} ] || '
        "{ echo 'error: 1Password: agent returned an error' >&2; exit 1; }\n"
    )
    hook.chmod(0o755)
    return hook


def _store(repo):
    return work_local.LocalStore(work_local.work_root(repo) / "runs" / "1")


def _impl(repo) -> list:
    metas = sorted(
        (a.meta for a in _store(repo).all() if a.meta.step == "implement"),
        key=lambda m: m.attempt,
    )
    return metas


def _porcelain(worktree: Path) -> str:
    out = subprocess.run(
        ["git", "status", "--porcelain"], cwd=worktree, capture_output=True, text=True
    )
    return out.stdout


def test_a_commit_that_keeps_failing_ends_needs_human_without_rerunning_the_agent(
    repo, tmp_path
):
    _failing_hook(repo, tmp_path)
    sleeps: list[float] = []
    agent = FakeAgent()
    report = _run(repo, agent, sleep=sleeps.append)
    assert report.finished == "needs-human"
    assert report.reason.startswith(
        "commit signing failed: unlock your signing agent, then rerun"
    )
    assert _steps(agent) == ["implement"]
    assert sleeps == [30, 120, 300]
    impl = _impl(repo)
    assert [(m.attempt, m.outcome, m.error_kind, m.kept_outcome) for m in impl] == [
        (1, "error", "commit", "pass")
    ]
    body = next(a.body for a in _store(repo).all() if a.meta.step == "implement")
    assert "Commit failed" in body and "agent returned an error" in body
    assert "feature.py" in _porcelain(report.worktree)  # staged, kept
    assert not any(line.startswith("implement:") for line in _log(report.worktree))
    ticket = work_local.LocalTickets(work_local.work_root(repo) / "tickets").get("1")
    assert ticket.status == "needs-human"


def test_a_commit_that_fails_twice_is_retried_not_the_agent(repo, tmp_path):
    _failing_hook(repo, tmp_path, times=2)
    sleeps: list[float] = []
    agent = FakeAgent()
    report = _run(repo, agent, sleep=sleeps.append)
    assert report.finished == "done"
    assert _steps(agent).count("implement") == 1
    assert sleeps == [30, 120]
    assert [(m.attempt, m.outcome) for m in _impl(repo)] == [(1, "error"), (2, "pass")]
    assert "implement: did implement" in _log(report.worktree)
    assert report.cost_usd == pytest.approx(0.5 * 3)  # the copy has no cost


def test_a_rerun_commits_the_held_work_and_goes_on(repo, tmp_path):
    hook = _failing_hook(repo, tmp_path)
    first = _run(repo, FakeAgent())
    assert first.finished == "needs-human"
    hook.unlink()  # the user unlocked their signing agent
    agent = FakeAgent()
    lines: list[str] = []
    report = _run(repo, agent, progress=lines.append)
    assert report.finished == "done"
    assert "implement" not in _steps(agent)
    assert "implement: did implement" in _log(report.worktree)
    assert not [m for m in report.artifacts if m.kind == "restart"]
    assert "  implement: pass (committed now)" in lines


def test_from_a_later_step_still_commits_the_held_work_first(repo, tmp_path):
    hook = _failing_hook(repo, tmp_path)
    _run(repo, FakeAgent())
    hook.unlink()
    agent = FakeAgent()
    report = _run(repo, agent, restart_from="verify")
    assert report.finished == "done"
    assert "implement" not in _steps(agent)
    assert "implement: did implement" in _log(report.worktree)


def test_an_agent_that_errored_after_editing_waits_for_the_commit_first(repo, tmp_path):
    """Its error retry runs only once the work is committed: the agent is
    never launched again while signing is locked."""
    _failing_hook(repo, tmp_path, times=2)
    sleeps: list[float] = []
    crash = StepResult(exit_code=1, got_result=True)
    agent = FakeAgent(results={"implement": lambda n: crash if n == 1 else None})
    report = _run(repo, agent, sleep=sleeps.append)
    assert report.finished == "done"
    assert _steps(agent).count("implement") == 2  # the crash, then its retry
    assert sleeps == [30, 120, 30]  # two commit retries, then the error backoff
    # A nonzero exit has no error kind: the copy gets its own back.
    assert [(m.attempt, m.outcome, m.error_kind) for m in _impl(repo)] == [
        (1, "error", "commit"),
        (2, "error", None),
        (3, "pass", None),
    ]


def test_a_rerun_keeps_a_held_fail_verdict_instead_of_restarting(repo, tmp_path):
    """The kept result counts as if the commit had never failed: a kept
    fail is not an interrupted failure for restart planning to retry."""
    _flow(repo, "steps:\n  - {name: implement, prompt: x}\n")
    hook = _failing_hook(repo, tmp_path)
    _run(repo, FakeAgent(verdicts={"implement": "fail"}))
    hook.unlink()
    agent = FakeAgent()
    report = _run(repo, agent)
    assert agent.calls == []
    assert report.finished == "failed"
    assert [(m.attempt, m.outcome) for m in _impl(repo)] == [(1, "error"), (2, "fail")]
    assert not [m for m in report.artifacts if m.kind == "restart"]


def test_a_rerun_with_signing_still_locked_fails_fast(repo, tmp_path):
    _failing_hook(repo, tmp_path)
    _run(repo, FakeAgent())
    sleeps: list[float] = []
    agent = FakeAgent()
    report = _run(repo, agent, sleep=sleeps.append)
    assert report.finished == "needs-human"
    assert "commit signing failed" in report.reason
    assert agent.calls == [] and sleeps == []


def test_a_stop_during_the_commit_backoff_leaves_it_ready(repo, tmp_path):
    from hive_cli.core.cancel import Cancel

    _failing_hook(repo, tmp_path)
    cancel = Cancel()
    report = _run(repo, FakeAgent(), cancel=cancel, sleep=lambda s: cancel.set())
    assert report.finished is None
    ticket = work_local.LocalTickets(work_local.work_root(repo) / "tickets").get("1")
    assert ticket.status == "ready"
    assert [m.error_kind for m in _impl(repo)] == ["commit"]


def test_a_commit_that_fails_for_another_reason_says_so(repo):
    hook = repo / ".git" / "hooks" / "pre-commit"
    hook.write_text("#!/bin/sh\necho 'trailing whitespace in feature.py' >&2\nexit 1\n")
    hook.chmod(0o755)
    report = _run(repo, FakeAgent())
    assert report.finished == "needs-human"
    assert report.reason.startswith("hive could not commit the step's work: ")
    assert "trailing whitespace" in report.reason


def test_heartbeat_renews_and_records_session(tmp_path):
    claims = work_local.LocalClaims(tmp_path)
    claim = claims.acquire("me:1:r", "implement", ttl=0.3)
    beat = work_local.Heartbeat(claims, claim, ttl=0.3)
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


PARALLEL = """
steps:
  - name: reviews
    parallel:
      - {name: a, agent: claude, prompt: x}
      - {name: b, agent: claude, prompt: y}
      - {name: c, agent: codex, prompt: z}
"""


def _flow(repo, text):
    (repo / ".hive" / "workflows" / "t.yml").write_text(text)


class EditingAgent(FakeAgent):
    def __call__(self, runner, argv, *, cwd, env, timeout, on_event, **kw):
        name = env["HIVE_WORK_STEP"].replace("/", "_")
        (Path(cwd) / f"{name}.txt").write_text("x\n")
        return super().__call__(
            runner, argv, cwd=cwd, env=env, timeout=timeout, on_event=on_event, **kw
        )


def test_parallel_block_commits_once_naming_its_steps(repo):
    _flow(repo, PARALLEL)
    agent = EditingAgent()
    lines: list[str] = []
    report = _run(repo, agent, progress=lines.append)
    assert report.finished == "done"
    assert _log(report.worktree)[0] == "reviews: a, b, c"
    assert any(line.startswith("warning: steps[0]: 3 agent steps") for line in lines)
    # Each step gets its own last-message file (codex -o).
    outputs = {
        c["argv"][c["argv"].index("-o") + 1] for c in agent.calls if "-o" in c["argv"]
    }
    assert outputs == {str(report.worktree / ".work/last-message/reviews__c.1-1.txt")}


def _limit(retry_at=None, kind="usage_limit"):
    return StepResult(exit_code=1, failed=True, error_kind=kind, retry_at=retry_at)


# A limit with a reset time is waited for, whichever kind it is.
LIMIT_KINDS = pytest.mark.parametrize("kind", ["usage_limit", "rate_limit"])


class Clock:
    def __init__(self, now=1_000_000.0):
        self.now = now
        self.slept: list[float] = []

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.now += seconds


@LIMIT_KINDS
def test_limit_waits_for_reset_and_pauses_the_same_agent(repo, kind):
    _flow(repo, PARALLEL)
    clock = Clock()
    lines: list[str] = []
    reset = clock.now + 3600
    agent = FakeAgent(
        results={"reviews/a": lambda n: _limit(reset, kind) if n == 1 else None}
    )
    report = _run(
        repo,
        agent,
        clock=clock,
        sleep=clock.sleep,
        progress=lines.append,
        max_limit_wait=6 * 3600,
    )
    assert report.finished == "done"
    assert any(x.startswith("usage or rate limit: waiting until") for x in lines)
    a = [(m.attempt, m.outcome) for m in report.artifacts if m.step == "reviews/a"]
    assert a == [(1, "error"), (2, "pass")]
    assert clock.slept == [3600]  # the wait, and no error backoff on top
    # b (claude) passed in the first batch; the wait held only a's retry.
    b = [m.attempt for m in report.artifacts if m.step == "reviews/b"]
    assert b == [1]


def test_usage_limit_pause_survives_a_restart(repo):
    _flow(
        repo,
        "steps:\n  - {name: a, prompt: x}\n  - {name: b, agent: codex, prompt: y}\n",
    )
    store = work_local.LocalStore(work_local.work_root(repo) / "runs" / "1")
    clock = Clock()
    # An earlier run left a usage-limit error for codex on another ticket step.
    from hive_cli.work.artifacts import Artifact, ArtifactMeta

    store.put(Artifact(meta=ArtifactMeta(
        ticket="local:1", workflow="t", step="a", kind="agent", round=1,
        attempt=1, outcome="pass", agent="claude",
    )))  # fmt: skip
    store.put(Artifact(meta=ArtifactMeta(
        ticket="local:1", workflow="t", step="b", kind="agent", round=1,
        attempt=1, outcome="error", agent="codex", error_kind="usage_limit",
        retry_at="1970-01-12T14:00:00Z",
    )))  # fmt: skip
    agent = FakeAgent()
    report = _run(repo, agent, clock=clock, sleep=clock.sleep, max_limit_wait=6 * 3600)
    assert report.finished == "done"
    assert clock.slept and clock.slept[0] > 0
    assert [c["step"] for c in agent.calls] == ["b"]


@LIMIT_KINDS
def test_limit_past_the_cap_goes_to_a_human(repo, kind):
    _flow(repo, "steps:\n  - {name: a, prompt: x}\n")
    clock = Clock()
    agent = FakeAgent(results={"a": _limit(clock.now + 7 * 3600, kind)})
    report = _run(repo, agent, clock=clock, sleep=clock.sleep, max_limit_wait=6 * 3600)
    assert report.finished == "needs-human"
    assert "usage or rate limit resets at" in report.reason
    assert "past the wait cap" in report.reason
    assert clock.slept == []


def test_a_wait_past_the_cap_adds_no_report_pass(repo, monkeypatch):
    """The stop comes from the wait, not a batch: the pass before it
    already reported everything, so no extra store read or forge call."""
    from hive_cli.services import work_reports

    _flow(repo, "steps:\n  - {name: a, prompt: x}\n")
    clock = Clock()
    agent = FakeAgent(results={"a": _limit(clock.now + 7 * 3600)})
    passes, stops = [], []
    real = work_reports.ForgeReports.after_pass
    monkeypatch.setattr(
        work_reports.ForgeReports,
        "after_pass",
        lambda self, *a: (passes.append(1), real(self, *a))[1],
    )
    monkeypatch.setattr(
        work_reports.ForgeReports, "after_stop", lambda self, *a: stops.append(1)
    )
    report = _run(repo, agent, clock=clock, sleep=clock.sleep, max_limit_wait=6 * 3600)
    assert report.finished == "needs-human"
    assert stops == []
    assert len(passes) == 2  # before the batch, and before the wait


def test_usage_limit_without_reset_time_backs_off_then_needs_human(repo):
    _flow(repo, "steps:\n  - {name: a, prompt: x}\n")
    clock = Clock()
    lines: list[str] = []
    report = _run(
        repo,
        FakeAgent(results={"a": _limit()}),
        clock=clock,
        sleep=clock.sleep,
        progress=lines.append,
        max_limit_wait=6 * 3600,
    )
    assert report.finished == "needs-human"
    assert "usage limit with no reset time after" in report.reason
    # No reset time: each retry waits the default guess, not 30/120/300 s.
    assert clock.slept == [1800.0] * engine.LIMIT_GUESSES
    assert any(
        line.startswith("usage limit with no reset time: waiting until")
        for line in lines
    )


def test_rate_limit_without_reset_time_uses_the_error_backoff(repo):
    _flow(repo, "steps:\n  - {name: a, prompt: x}\n")
    clock = Clock()
    agent = FakeAgent(results={"a": _limit(kind="rate_limit")})
    report = _run(repo, agent, clock=clock, sleep=clock.sleep, max_limit_wait=6 * 3600)
    assert report.finished == "needs-human"
    assert "still failing with errors after 4 tries" in report.reason
    assert clock.slept == [30.0, 120.0, 300.0]


def test_usage_limit_without_reset_time_wait_is_capped(repo):
    _flow(repo, "steps:\n  - {name: a, prompt: x}\n")
    clock = Clock()
    report = _run(
        repo,
        FakeAgent(results={"a": _limit()}),
        clock=clock,
        sleep=clock.sleep,
        max_limit_wait=600,
    )
    assert report.finished == "needs-human"
    # The cap is on the total: it is spread over the guessed waits.
    assert clock.slept == [600 / engine.LIMIT_GUESSES] * engine.LIMIT_GUESSES
    assert sum(clock.slept) <= 600


def test_usage_limit_without_reset_time_then_success_needs_no_human(repo):
    _flow(repo, "steps:\n  - {name: a, prompt: x}\n")
    clock = Clock()
    agent = FakeAgent(results={"a": lambda n: _limit() if n <= 4 else None})
    report = _run(repo, agent, clock=clock, sleep=clock.sleep, max_limit_wait=6 * 3600)
    assert report.finished == "done"
    assert clock.slept == [1800.0] * 4


def test_missing_skill_is_a_startup_error_for_a_human(repo, monkeypatch):
    # Validation already rejects an unknown skill; this is the pre-launch
    # check, for a skill that went away after the run started.
    _flow(repo, "steps:\n  - {name: a, prompt: x}\n")
    monkeypatch.setattr(work_steps, "missing_skill", lambda *a: "gone")
    agent = FakeAgent()
    report = _run(repo, agent)
    assert report.finished == "needs-human"
    assert agent.calls == []
    (a,) = report.artifacts
    assert (a.outcome, a.error_kind) == ("error", "startup")


@pytest.mark.parametrize(
    ("folder", "finished"), [("cfg", "done"), ("other", "needs-human")]
)
def test_prelaunch_skill_check_uses_the_steps_config_dir(
    repo, tmp_path, folder, finished
):
    skill = tmp_path / "cfg" / "skills" / "only-cfg"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("x")
    # Templated, so validation leaves the check to the launch.
    value = f"{{{{ '{tmp_path / folder}' }}}}"
    _flow(
        repo,
        "steps:\n  - name: a\n    agent: claude\n    prompt: /only-cfg\n"
        f'    env: {{CLAUDE_CONFIG_DIR: "{value}"}}\n',
    )
    agent = FakeAgent()
    assert _run(repo, agent).finished == finished
    assert bool(agent.calls) == (finished == "done")


def test_step_env_is_rendered_once_for_the_check_and_the_launch(repo, monkeypatch):
    _flow(
        repo,
        "steps:\n  - name: a\n    agent: claude\n    prompt: x\n"
        '    env: {CLAUDE_CONFIG_DIR: "/cfg/{{ range(100000) | random }}"}\n',
    )
    checked = []
    real = work_steps.missing_skill

    def spy(env, prompt, agent, step_env):
        checked.append(step_env["CLAUDE_CONFIG_DIR"])
        return real(env, prompt, agent, step_env)

    monkeypatch.setattr(work_steps, "missing_skill", spy)
    agent = FakeAgent()
    assert _run(repo, agent).finished == "done"
    assert [c["env"]["CLAUDE_CONFIG_DIR"] for c in agent.calls] == checked


@pytest.mark.parametrize("prompt", ["/x", "/hive:hive-workflow", "do it"])
def test_unexpandable_rendered_config_dir_is_a_startup_error(repo, prompt):
    # Templated, so only the check before the launch can see it.
    _flow(
        repo,
        f"steps:\n  - name: a\n    agent: claude\n    prompt: {prompt}\n"
        "    env: {CLAUDE_CONFIG_DIR: \"{{ '~nonexistent_hive_user_34/c' }}\"}\n",
    )
    agent = FakeAgent()
    report = _run(repo, agent)
    assert report.finished == "needs-human"
    assert agent.calls == []
    (a,) = report.artifacts
    assert (a.outcome, a.error_kind) == ("error", "startup")


def test_unexpandable_shell_config_dir_stops_a_plugin_prompt(repo, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "~nonexistent_hive_user_34/c")
    _flow(repo, "steps:\n  - {name: a, agent: claude, prompt: /hive:x}\n")
    agent = FakeAgent()
    report = _run(repo, agent)
    assert (report.finished, agent.calls) == ("needs-human", [])
    assert report.artifacts[0].error_kind == "startup"


def test_a_good_step_config_dir_wins_over_a_bad_shell_one(repo, tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "~nonexistent_hive_user_34/c")
    skill = tmp_path / "cfg" / "skills" / "only-cfg"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("x")
    _flow(
        repo,
        "steps:\n  - name: a\n    agent: claude\n    prompt: /only-cfg\n"
        f'    env: {{CLAUDE_CONFIG_DIR: "{tmp_path / "cfg"}"}}\n',
    )
    assert _run(repo, FakeAgent()).finished == "done"


@LIMIT_KINDS
def test_limit_pauses_that_agent_only(repo, kind):
    _flow(repo, PARALLEL)
    clock = Clock()
    reset = clock.now + 3600
    crash = StepResult(exit_code=1, got_result=True)
    agent = FakeAgent(
        results={
            "reviews/a": lambda n: _limit(reset, kind) if n == 1 else None,
            "reviews/b": lambda n: crash if n == 1 else None,
            "reviews/c": lambda n: crash if n == 1 else None,
        }
    )
    report = _run(repo, agent, clock=clock, sleep=clock.sleep, max_limit_wait=6 * 3600)
    assert report.finished == "done"
    order = [c["step"] for c in agent.calls[3:]]
    # codex (c) retries at once; claude's a and b wait for the reset.
    assert order[0] == "reviews/c"
    assert sorted(order[1:]) == ["reviews/a", "reviews/b"]
    assert clock.slept[0] == 30.0 and sum(clock.slept) >= 3600


def test_init_check_stops_without_the_required_skill():
    from hive_cli.agents.runner import StopStep

    check = work_steps.init_check("plan-ticket")
    check(AgentEvent("session", session_id="s"))  # no skill list: no check
    check(AgentEvent("session", skills=("wf:plan-ticket",)))  # plugin form
    with pytest.raises(StopStep, match="/plan-ticket"):
        check(AgentEvent("session", skills=("other",)))
    work_steps.init_check(None)(AgentEvent("session", skills=()))


def test_init_check_accepts_the_plugin_form():
    name = work_steps._required_skill("/wf:plan-ticket go")
    assert name == "wf:plan-ticket"
    work_steps.init_check(name)(AgentEvent("session", skills=("wf:plan-ticket",)))


def test_usage_limit_reset_in_the_past_is_a_guessed_wait(repo):
    import time

    _flow(repo, "steps:\n  - {name: a, prompt: x}\n")
    sleeps: list[float] = []
    agent = FakeAgent(results={"a": _limit(time.time() - 1)})
    report = _run(repo, agent, sleep=sleeps.append, max_limit_wait=6 * 3600)
    assert report.finished == "needs-human"
    # A past reset is no reset: the default wait, on the guess budget.
    assert sleeps == [1800.0] * engine.LIMIT_GUESSES
    assert all(m.retry_at is None for m in report.artifacts)


def test_agent_stderr_is_kept_and_shown_on_error(repo):
    _flow(repo, "steps:\n  - {name: a, prompt: x}\n")
    agent = FakeAgent(
        results={"a": StepResult(exit_code=1)},
        stderr={"a": "Error: unknown config key foo\n"},
    )
    report = _run(repo, agent)
    store = work_local.LocalStore(work_local.work_root(repo) / "runs" / "1")
    first = next(a for a in store.all() if a.meta.key == ("a", 1, 1))
    assert "## Agent stderr" in first.body
    assert "unknown config key foo" in first.body
    assert "unknown config key foo" in store.log("a", 1, 1)
    assert report.finished == "needs-human"


class PayingAgent(FakeAgent):
    def __init__(self, auth):
        super().__init__()
        self.auth = auth

    def __call__(self, runner, argv, *, cwd, env, timeout, on_event, **kw):
        on_event(AgentEvent("session", auth=self.auth))
        result = super().__call__(
            runner, argv, cwd=cwd, env=env, timeout=timeout, on_event=on_event, **kw
        )
        result.auth = self.auth
        return result


def test_auth_is_recorded_and_shown(repo):
    from hive_cli.ui.views import work as views

    _flow(repo, "steps:\n  - {name: a, prompt: x}\n")
    report = _run(repo, PayingAgent("subscription"))
    (a,) = report.artifacts
    assert a.auth == "subscription"
    text = views.run_report(report, cwd=repo)
    assert "cost:     $0.50 at API prices (auth: subscription)" in text


def test_api_key_billing_warns(repo):
    _flow(repo, "steps:\n  - {name: a, prompt: x}\n")
    lines: list[str] = []
    _run(repo, PayingAgent("api key (ANTHROPIC_API_KEY)"), progress=lines.append)
    assert "  warning: a was billed to an api key (ANTHROPIC_API_KEY)" in lines


# --- restarts: a changed workflow or repo reruns the block where the run stood


def _stuck(repo):
    """A run whose test never passes: needs-human after 3 rounds."""
    flow = repo / ".hive" / "workflows" / "t.yml"
    flow.write_text(WORKFLOW.replace("test -f fixed.txt", "test -f later.txt"))
    report = _run(repo, FakeAgent())
    assert report.finished == "needs-human"
    return flow, report.worktree


def _steps(agent: FakeAgent) -> list[str]:
    return [c["step"] for c in agent.calls]


def test_continuing_a_stopped_run_retries_its_block(repo):
    _stuck(repo)
    lines: list[str] = []
    agent = FakeAgent()
    report = _run(repo, agent, progress=lines.append)
    assert report.finished == "needs-human"  # later.txt still never appears
    assert "implement" not in _steps(agent)
    assert _steps(agent).count("verify/fix") == 2  # three fresh rounds
    assert any(line.startswith("↻ restart at verify: retrying") for line in lines)


def test_changed_check_restarts_its_block_and_keeps_implement(repo):
    flow, _ = _stuck(repo)
    flow.write_text(WORKFLOW)  # the test now looks for the file the fixer wrote
    lines: list[str] = []
    agent = FakeAgent()
    report = _run(repo, agent, progress=lines.append)
    assert report.finished == "done"
    assert "implement" not in _steps(agent)
    restart = next(line for line in lines if line.startswith("↻ restart at verify"))
    assert "verify/test changed" in restart
    marks = [m for m in report.artifacts if m.kind == "restart"]
    assert [(m.epoch, m.restart_from) for m in marks] == [(2, "verify")]
    rerun = [m for m in report.artifacts if m.step == "verify/test" and m.epoch == 2]
    assert [(m.round, m.attempt, m.outcome) for m in rerun] == [(1, 2, "pass")]


def test_repo_change_restarts_the_block(repo):
    _, worktree = _stuck(repo)
    (worktree / "later.txt").write_text("made by hand\n")
    report = _run(repo, FakeAgent())
    assert report.finished == "done"
    mark = next(m for m in report.artifacts if m.kind == "restart")
    assert mark.restart_from == "verify"


def test_changed_step_that_already_passed_only_warns(repo):
    flow, _ = _stuck(repo)
    flow.write_text(flow.read_text().replace('"Do {{ ticket.title }}"', '"Do it well"'))
    lines: list[str] = []
    agent = FakeAgent()
    report = _run(repo, agent, progress=lines.append)
    assert report.finished == "needs-human"
    assert "implement" not in _steps(agent)
    assert (
        "warning: implement changed since it passed; rerun it with --from implement"
        in lines
    )


def test_from_reruns_that_step_and_everything_after(repo):
    _stuck(repo)
    agent = FakeAgent()
    report = _run(repo, agent, restart_from="implement")
    assert _steps(agent)[0] == "implement"
    assert report.finished == "needs-human"  # later.txt is still missing


def test_from_an_unknown_step_fails_and_leaves_the_ticket_ready(repo):
    _stuck(repo)
    with pytest.raises(HiveError, match='no step "nope"'):
        _run(repo, FakeAgent(), restart_from="nope")
    tickets = work_local.LocalTickets(work_local.work_root(repo) / "tickets")
    assert tickets.get("1").status == "ready"


def test_artifacts_record_fingerprint_and_tree(repo):
    report = _run(repo, FakeAgent())
    steps = [m for m in report.artifacts if m.kind != "restart"]
    assert all(m.fingerprint and m.tree for m in steps)
    assert {m.epoch for m in steps} == {1}


def test_a_restart_backs_off_only_on_errors_that_still_count(repo):
    flow = repo / ".hive" / "workflows" / "t.yml"
    flow.write_text("steps:\n  - {name: implement, agent: claude, prompt: x}\n")
    errors = FakeAgent(results={"implement": StepResult(exit_code=1, failed=True)})
    slept: list[float] = []
    assert _run(repo, errors, sleep=slept.append).finished == "needs-human"
    assert slept  # the error retries backed off
    slept.clear()
    report = _run(repo, FakeAgent(), sleep=slept.append)
    assert report.finished == "done"
    assert slept == []


def test_default_model_reaches_only_the_default_agent(repo):
    flow = repo / ".hive" / "workflows" / "t.yml"
    flow.write_text("defaults: {model: opus}\n" + WORKFLOW)
    agent = FakeAgent()
    _run(repo, agent)
    argv = {c["step"]: c["argv"] for c in agent.calls}
    assert argv["implement"][argv["implement"].index("--model") + 1] == "opus"
    # Codex would reject "opus": it gets no model and uses its own default.
    assert "opus" not in argv["verify/review"]
    # The fixer resumes implement's session with implement's model.
    assert argv["verify/fix"][argv["verify/fix"].index("--model") + 1] == "opus"


def test_a_step_model_wins_for_any_agent(repo):
    flow = repo / ".hive" / "workflows" / "t.yml"
    flow.write_text(WORKFLOW.replace("agent: codex,", "agent: codex, model: gpt-x,"))
    agent = FakeAgent()
    _run(repo, agent)
    review = next(c["argv"] for c in agent.calls if c["step"] == "verify/review")
    assert "gpt-x" in review


EFFORT_FLOW = """
defaults: {effort: high}
steps:
  - {name: implement, agent: claude, prompt: "Do {{ ticket.title }}"}
  - name: verify
    loop:
      max: 3
      fix: {resume: implement, effort: [low, max], prompt: fix it}
    steps:
      - name: review
        agent: codex
        effort: [xhigh, medium]
        prompt: "Review at {{ step.effort }}"
"""


def test_a_looped_reviewer_lowers_its_effort_by_round(repo):
    (repo / ".hive" / "workflows" / "t.yml").write_text(EFFORT_FLOW)
    agent = FakeAgent(verdicts={"verify/review": "fail"})
    report = _run(repo, agent)
    assert report.finished == "needs-human"
    reviews = [c for c in agent.calls if c["step"] == "verify/review"]
    sent = {
        c["env"]["HIVE_WORK_ROUND"]: [a for a in c["argv"] if "effort" in a]
        for c in reviews
    }
    assert sent == {
        "1": ['model_reasoning_effort="xhigh"'],
        "2": ['model_reasoning_effort="medium"'],
        "3": ['model_reasoning_effort="medium"'],  # the last level repeats
    }
    # Templates see the level of this round.
    assert "Review at xhigh" in reviews[0]["argv"][-1]
    assert "Review at medium" in reviews[1]["argv"][-1]
    # defaults.effort reaches the other steps.
    implement = next(c["argv"] for c in agent.calls if c["step"] == "implement")
    assert implement[implement.index("--effort") + 1] == "high"
    # The resumed fixer has its own levels, by the round that failed.
    fixes = [c["argv"] for c in agent.calls if c["step"] == "verify/fix"]
    assert [a[a.index("--effort") + 1] for a in fixes] == ["low", "max"]


def test_a_run_interrupted_after_a_failure_retries_its_block(repo):
    def interrupt(count):
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        _run(repo, FakeAgent(results={"verify/fix": interrupt}))
    lines: list[str] = []
    agent = FakeAgent()
    report = _run(repo, agent, progress=lines.append)
    assert report.finished == "done"
    # The fixer wrote fixed.txt before the interrupt: the repo changed too.
    restart = "↻ restart at verify: retrying, it was interrupted after a failure"
    assert any(line.startswith(restart) for line in lines)
    assert _steps(agent)[0] == "verify/review"  # round 1 again, not the fixer


REVIEW_LOOP = """
steps:
  - name: verify
    loop: {max: 2, fix: {prompt: fix it}}
    steps:
      - name: review
        agent: claude
        resume: self
        prompt: "{% if step.resumed %}check fixes{% else %}review all{% endif %}"
"""


def _per_round_sessions(agent: FakeAgent):
    """FakeAgent, but each round's session id names its round."""

    def launch(runner, argv, **kw):
        result = agent(runner, argv, **kw)
        result.session_id = f"{result.session_id}-r{kw['env']['HIVE_WORK_ROUND']}"
        return result

    return launch


def _reviews(agent: FakeAgent) -> list[list[str]]:
    return [c["argv"] for c in agent.calls if c["step"] == "verify/review"]


def _prompt(argv: list[str]) -> str:
    return argv[argv.index("-p") + 1]


def test_a_looped_reviewer_with_resume_self_continues_its_session(repo):
    (repo / ".hive" / "workflows" / "t.yml").write_text(REVIEW_LOOP)
    agent = FakeAgent(verdicts={"verify/review": "fail"})
    report = _run(repo, _per_round_sessions(agent))
    assert report.finished == "needs-human"  # the reviewer never passes
    first, second = _reviews(agent)
    assert "--resume" not in first
    assert "review all" in _prompt(first)
    assert second[:3] == ["claude", "--resume", "sess-verify/review-r1"]
    assert "check fixes" in _prompt(second)
    reviews = [m for m in report.artifacts if m.step == "verify/review"]
    assert [m.session_id for m in reviews] == [
        "sess-verify/review-r1",
        "sess-verify/review-r2",
    ]


def test_a_looped_reviewer_without_resume_starts_fresh_each_round(repo):
    flow = REVIEW_LOOP.replace("        resume: self\n", "")
    (repo / ".hive" / "workflows" / "t.yml").write_text(flow)
    agent = FakeAgent(verdicts={"verify/review": "fail"})
    _run(repo, _per_round_sessions(agent))
    first, second = _reviews(agent)
    assert "--resume" not in first and "--resume" not in second
    assert "review all" in _prompt(second)


def _use_s3(repo, monkeypatch, s3):
    from fake_s3 import use_s3

    return use_s3(repo, monkeypatch, s3)


def test_s3_backend_stores_artifacts_in_the_bucket(repo, monkeypatch):
    from fake_s3 import FakeS3

    s3 = FakeS3()
    boto3 = _use_s3(repo, monkeypatch, s3)
    agent = FakeAgent()
    report = _run(repo, agent)
    assert report.finished == "done"
    keys = s3.keys()
    assert "hive/1/implement/1-1.md" in keys and "hive/1/verify/test/1-1.log" in keys
    assert "hive/1/verify/test/2-1.md" in keys
    assert not [k for k in keys if ".hive-probe" in k]
    # The run folder mirrors the bucket, for agents and `hive work show`.
    run_dir = work_local.work_root(repo) / "runs" / "1"
    assert (run_dir / "implement" / "1-1.md").is_file()
    # The runner's client gets the keys from its env, never from ~/.aws;
    # agents never get them (names only).
    assert "aws_access_key_id" in boto3.calls[0]
    for call in agent.calls:
        assert not [k for k in call["env"] if k.startswith("AWS_")]


def test_s3_bucket_that_overwrites_is_refused_before_any_step(repo, monkeypatch):
    from fake_s3 import FakeS3

    from hive_cli.core.errors import HiveError

    _use_s3(repo, monkeypatch, FakeS3("ignore"))
    agent = FakeAgent()
    with pytest.raises(HiveError, match="cannot hold hive work artifacts"):
        _run(repo, agent)
    assert agent.calls == []
    tickets = work_local.LocalTickets(work_local.work_root(repo) / "tickets")
    assert tickets.get("1").status == "ready"


def test_s3_bad_object_in_the_next_slot_stops_before_any_step(repo, monkeypatch):
    from fake_s3 import FakeS3

    from hive_cli.core.errors import HiveError

    s3 = FakeS3()
    s3.put_object(Bucket="b", Key="hive/1/implement/1-1.md", Body=b"junk")
    _use_s3(repo, monkeypatch, s3)
    agent = FakeAgent()
    with pytest.raises(HiveError, match="hive/1/implement/1-1.md"):
        _run(repo, agent)
    assert agent.calls == []
    tickets = work_local.LocalTickets(work_local.work_root(repo) / "tickets")
    assert tickets.get("1").status == "ready"


def test_s3_mirror_is_checked_under_the_claim(repo, monkeypatch):
    from fake_s3 import FakeS3

    from hive_cli.core.errors import HiveError
    from hive_cli.services import work_s3

    _use_s3(repo, monkeypatch, FakeS3())
    run_dir = work_local.work_root(repo) / "runs" / "1"
    held = []

    def check(self):
        held.append(work_local.LocalClaims(run_dir).read() is not None)
        raise HiveError("stale run folder")

    monkeypatch.setattr(work_s3.S3Store, "check_mirror", check)
    agent = FakeAgent()
    with pytest.raises(HiveError, match="stale run folder"):
        _run(repo, agent)
    assert held == [True]
    assert work_local.LocalClaims(run_dir).read() is None  # released
    assert agent.calls == []
    tickets = work_local.LocalTickets(work_local.work_root(repo) / "tickets")
    assert tickets.get("1").status == "ready"


def _shell_env_names(monkeypatch) -> list[set[str]]:
    """Record the env NAMES each shell step gets (never values)."""
    from hive_cli.core import proc

    seen: list[set[str]] = []
    real = proc.run

    def spy(argv, *a, **kw):
        if argv[:1] == ["bash"]:
            seen.append(set(kw.get("env") or {}))
        return real(argv, *a, **kw)

    monkeypatch.setattr(proc, "run", spy)
    return seen


def test_s3_shell_steps_get_no_aws_names(repo, monkeypatch):
    from fake_s3 import FakeS3

    _use_s3(repo, monkeypatch, FakeS3())
    monkeypatch.setenv("AWS_SESSION_TOKEN", "x")
    seen = _shell_env_names(monkeypatch)
    assert _run(repo, FakeAgent()).finished == "done"
    assert seen
    for names in seen:
        assert not [n for n in names if n.startswith("AWS_")]
        assert "PATH" in names


def test_local_shell_steps_keep_aws_names(repo, monkeypatch):
    # Nothing configured, nothing changes: the local store filters nothing.
    monkeypatch.setenv("AWS_REGION", "x")
    seen = _shell_env_names(monkeypatch)
    assert _run(repo, FakeAgent()).finished == "done"
    assert seen and all("AWS_REGION" in names for names in seen)


ENV_FLOW = """
steps:
  - name: implement
    agent: claude
    prompt: do it
    env: {GITHUB_TOKEN: "x", GH_TOKEN: "x", AWS_SECRET_ACCESS_KEY: "x", KEEP_ME: "y"}
  - name: names
    shell: "env | cut -d= -f1 > \\"$NAMES_FILE\\""
    env: {GH_TOKEN: "x", CODEX_API_KEY: "x", AWS_SESSION_TOKEN: "x", OWN_VAR: "y"}
"""


def _env_flow(repo, monkeypatch, tmp_path, config: str = "") -> set[str]:
    """Runs ENV_FLOW; the env names its shell step saw."""
    from hive_cli.config import reset_settings

    (repo / ".hive" / "workflows" / "t.yml").write_text(ENV_FLOW)
    (repo / ".hive.yml").write_text(config)
    reset_settings()
    names = tmp_path / "names.txt"
    monkeypatch.setenv("NAMES_FILE", str(names))
    for name in (*LOGINS, *FORGE):
        monkeypatch.setenv(name, "x")
    agent = FakeAgent()
    assert _run(repo, agent).finished
    agent_names = _env_names(agent, "implement")
    assert "KEEP_ME" in agent_names  # a step's env reaches its agent
    # ...but never a forge or cloud key, even one the step names itself.
    assert not agent_names & {*FORGE, "AWS_SECRET_ACCESS_KEY"}
    return set(names.read_text().split())


def test_a_step_env_cannot_hand_an_agent_a_forge_key(repo, monkeypatch, tmp_path):
    shell = _env_flow(repo, monkeypatch, tmp_path)
    # Nothing configured, nothing changes for shell steps.
    assert {*LOGINS, *FORGE} <= shell


def test_shell_steps_never_get_agent_logins_or_denied_names(
    repo, monkeypatch, tmp_path
):
    config = (
        "work:\n  agent_auth: {claude: oauth_token, codex: api_key}\n"
        "  shell_env_deny: [GH_TOKEN, GITHUB_*]\n"
    )
    shell = _env_flow(repo, monkeypatch, tmp_path, config)
    # Inherited or set by the step itself: a denied name never gets through.
    assert not shell & {"CLAUDE_CODE_OAUTH_TOKEN", "CODEX_API_KEY", *FORGE}
    assert "OWN_VAR" in shell
    assert "ANTHROPIC_API_KEY" in shell  # not granted, not denied
    assert "NAMES_FILE" in shell
