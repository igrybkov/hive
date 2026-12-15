"""`states:` workflows end to end: a local ticket moves through states across
separate runs, with the FakeAgent launcher from test_work_run.

Workflows: tests/fixtures/work/states/*.yml.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest
from conftest import CycloptsTestRunner
from test_work_run import FakeAgent

from hive_cli.agents.runner import StepResult
from hive_cli.agents.runners import RUNNERS
from hive_cli.app import app
from hive_cli.core.errors import HiveError
from hive_cli.services import (
    work_backlog,
    work_control,
    work_local,
    work_ops,
    work_run,
)
from hive_cli.work import render
from hive_cli.work import validate as wf_validate
from hive_cli.work.artifacts import ArtifactMeta, StateMove
from hive_cli.work.ledger import Ledger
from hive_cli.work.ports import ClaimTaken

STATES = Path(__file__).parent / "fixtures" / "work" / "states"


@pytest.fixture
def repo(temp_git_repo, isolated_worktrees):
    subprocess.run(
        ["git", "config", "commit.gpgsign", "false"], cwd=temp_git_repo, check=True
    )
    wf = temp_git_repo / ".hive" / "workflows"
    wf.mkdir(parents=True)
    for name in (
        "review", "loop", "triage", "interactive",
        "selfloop", "handoff", "pick", "agents", "loopmove", "report",
    ):  # fmt: skip
        shutil.copy(STATES / f"{name}.yml", wf / f"{name}.yml")
    root = work_local.work_root(temp_git_repo)
    work_local.LocalTickets(root / "tickets").create("Add greeting", "Say hi.")
    return temp_git_repo


def _opts(agent, workflow, **kw):
    kw.setdefault("headless", True)
    kw.setdefault("sleep", lambda s: None)
    return work_run.Options(workflow=workflow, runners=RUNNERS, launch=agent, **kw)


def _run(repo, agent, workflow="review", **kw):
    return work_run.run("local:1", repo, _opts(agent, workflow, **kw))


def _ticket(repo):
    return work_local.LocalTickets(work_local.work_root(repo) / "tickets").get("1")


def _prompt(call) -> str:
    return call["argv"][call["argv"].index("-p") + 1]


def _moves(report) -> list[tuple[str, str]]:
    moves = [m.state_move for m in report.artifacts if m.state_move]
    return [(move.to, move.by) for move in moves]


class MovingAgent(FakeAgent):
    """Adds `--move` to the note of the steps in `moves`."""

    def __init__(self, moves, **kw):
        super().__init__(**kw)
        self.moves = moves

    def __call__(self, runner, argv, *, cwd, env, timeout, on_event, **kw):
        result = super().__call__(
            runner, argv, cwd=cwd, env=env, timeout=timeout, on_event=on_event, **kw
        )
        step = env["HIVE_WORK_STEP"]
        if step in self.moves:
            out = Path(env["HIVE_WORK_OUTBOX"])
            note = json.loads(out.read_text())
            note["move"] = self.moves[step]
            out.write_text(json.dumps(note))
        return result


def test_review_back_with_a_comment_then_development_to_done(repo):
    agent = FakeAgent()
    first = _run(repo, agent)
    assert (first.state, first.finished) == ("review", None)
    assert "review waits for a person" in first.reason
    ticket = _ticket(repo)
    assert (ticket.state, ticket.status) == ("review", "review")  # no marker left
    assert [c["step"] for c in agent.calls] == ["planning"]

    # A person sends it back with feedback; a separate run continues it.
    work_control.comment("local:1", "Split it in two steps", repo)
    work_control.move("local:1", "planning", repo)
    second = _run(repo, agent)
    assert second.state == "review"
    again = agent.calls[-1]
    assert again["step"] == "planning"
    assert "<<<COMMENTS\n[1] Split it in two steps\nCOMMENTS>>>" in _prompt(again)
    # Not a restart: the state's earlier session goes on.
    assert again["argv"][:3] == ["claude", "--resume", "sess-planning"]

    work_control.move("local:1", "development", repo)
    third = _run(repo, agent)
    assert (third.state, third.finished) == ("done", "done")
    assert _ticket(repo).status == "done"
    steps = {m.step for m in third.artifacts}
    assert {
        "planning@1/planning",
        "planning@2/planning",
        "development@1/implement",
        "development@1/test",
    } <= steps
    assert _moves(third) == [
        ("planning", "start"),
        ("review", "agent"),
        ("planning", "human"),
        ("review", "agent"),
        ("development", "human"),
        ("done", "agent"),
    ]
    # The comment went to planning; development gets only newer ones.
    implement = next(c for c in agent.calls if c["step"] == "implement")
    assert "Split it in two" not in _prompt(implement)
    assert "<<<COMMENTS" not in _prompt(implement)


def test_comments_pass_through_a_state_with_no_work(repo):
    agent = FakeAgent()
    _run(repo, agent)
    work_control.comment("local:1", "Keep the old flag", repo)
    work_control.move("local:1", "approved", repo)  # approved: next development
    report = _run(repo, agent)
    assert report.state == "done"
    implement = next(c for c in agent.calls if c["step"] == "implement")
    assert "[1] Keep the old flag" in _prompt(implement)


def test_a_move_while_the_run_starts_is_not_overwritten(repo, monkeypatch):
    agent = FakeAgent()
    _run(repo, agent)
    real = work_run._worktree

    def slow_worktree(branch, main_repo, progress):
        # A person moves the ticket after the run read it, before its claim.
        tickets = work_local.LocalTickets(work_local.work_root(repo) / "tickets")
        tickets.set_state("1", "development")
        return real(branch, main_repo, progress)

    monkeypatch.setattr(work_run, "_worktree", slow_worktree)
    report = _run(repo, agent)
    assert report.state == "done"
    assert ("development", "human") in _moves(report)


def test_a_status_write_on_a_marked_ticket_keeps_its_state(repo):
    tickets = work_local.LocalTickets(work_local.work_root(repo) / "tickets")
    tickets.set_state("1", "review", marker="in-progress")
    assert (_ticket(repo).status, _ticket(repo).state) == ("in-progress", "review")
    tickets.set_status("1", "ready")  # backlog's cleanup after a failed start
    text = (work_local.work_root(repo) / "tickets" / "1.md").read_text()
    assert text == "---\ntitle: Add greeting\nstatus: review\n---\nSay hi.\n"


def test_a_human_move_must_be_listed_unless_forced(repo):
    _run(repo, FakeAgent())
    with pytest.raises(HiveError, match='"done" is not a move from review'):
        work_control.move("local:1", "done", repo)
    with pytest.raises(HiveError, match='no state "nope"'):
        work_control.move("local:1", "nope", repo, force=True)
    moved = work_control.move("local:1", "done", repo, force=True)
    assert (moved.frm, moved.to) == ("review", "done")
    assert _ticket(repo).state == "done"


def test_a_move_never_races_a_run(repo):
    _run(repo, FakeAgent())
    claims = work_local.LocalTickets(work_local.work_root(repo) / "tickets").claims("1")
    claims.acquire("elsewhere:1:run", "planning", 600)
    with pytest.raises(ClaimTaken):
        work_control.move("local:1", "planning", repo)
    assert _ticket(repo).state == "review"


def test_the_cap_sends_a_looping_ticket_to_needs_human(repo):
    agent = FakeAgent(verdicts={"check": "fail"})
    report = _run(repo, agent, "loop")
    assert (report.state, report.finished) == ("needs-human", "needs-human")
    steps = [c["step"] for c in agent.calls]
    assert steps.count("build") == 3 and steps.count("check") == 3
    last = [m.state_move for m in report.artifacts if m.state_move][-1]
    assert (last.to, last.capped) == ("needs-human", True)
    assert _ticket(repo).status == "needs-human"
    # A person's move starts the count over: three more rounds, then the cap.
    work_control.move("local:1", "build", repo)
    again = _run(repo, agent, "loop")
    assert again.state == "needs-human"
    assert [c["step"] for c in agent.calls].count("build") == 6


def test_an_agent_state_with_moves_takes_the_agents_pick(repo):
    agent = MovingAgent({"triage": "deep"})
    report = _run(repo, agent, "triage")
    assert report.state == "deep"
    prompt = _prompt(agent.calls[0])
    assert "Pick one: quick, deep" in prompt
    assert "add `--move <state>` to `hive work done`, one of: quick, deep" in prompt


def test_a_pick_outside_the_moves_goes_to_needs_human(repo):
    report = _run(repo, MovingAgent({"triage": "elsewhere"}), "triage")
    assert report.state == "needs-human"
    assert 'chose "elsewhere", which is not in moves' in report.reason


def test_headless_stops_before_an_interactive_state(repo):
    agent = FakeAgent()
    report = _run(repo, agent, "interactive")
    assert (report.state, report.finished) == ("planning", None)
    assert "planning is interactive" in report.reason
    assert agent.calls == []
    ticket = _ticket(repo)
    assert (ticket.state, ticket.status) == ("planning", "planning")


def test_an_interactive_state_pauses_and_approve_moves_on(repo):
    agent = FakeAgent()
    paused = _run(repo, agent, "interactive", headless=False)
    assert paused.waiting == ("planning",)
    assert "hive work approve" in paused.reason
    assert _ticket(repo).status == "needs-input"
    approved, report = work_control.approve(
        "local:1", repo, _opts(agent, "interactive", headless=False)
    )
    assert approved == ["planning"]
    assert report.state == "review"
    assert agent.calls == []


def test_a_question_in_a_state_is_answered_and_resumed(repo):
    agent = FakeAgent(verdicts={"planning": "ask"})
    asked = _run(repo, agent)
    assert asked.waiting == ("planning",)
    assert _ticket(repo).status == "needs-input"
    agent.verdicts = {}
    report = work_control.answer("local:1", "yes", repo, _opts(agent, "review"))
    assert report.state == "review"
    resumed = agent.calls[-1]
    assert resumed["argv"][:3] == ["claude", "--resume", "sess-planning"]
    assert "yes" in _prompt(resumed)


def test_the_pickers_question_step_answers_a_states_question(repo):
    """Ctrl+R's answer passes the badge's `--step`: a states run stores
    `planning@1/planning`, and the answer takes the pipeline path."""
    import threading

    from hive_cli.services import work_runs

    agent = FakeAgent(verdicts={"planning": "ask"})
    _run(repo, agent)
    badge = work_runs.picker_view(repo, [], threading.Event()).badge("local:1")
    assert badge.marker == "needs-input"
    agent.verdicts = {}
    step = badge.question_step
    report = work_control.answer(
        "local:1", "yes", repo, _opts(agent, "review"), step=step
    )
    assert report.state == "review"


def test_no_question_waits_at_a_human_state(repo):
    _run(repo, FakeAgent())
    with pytest.raises(HiveError, match="no question is waiting"):
        work_control.answer("local:1", "yes", repo, _opts(FakeAgent(), "review"))
    assert _ticket(repo).state == "review"


def test_a_lost_session_starts_fresh_on_the_retry(repo):
    class Forgetful(FakeAgent):
        """Knows no session from before: a resume fails."""

        def __call__(self, runner, argv, *, cwd, env, timeout, on_event, **kw):
            if "--resume" in argv:
                self.calls.append({"step": env["HIVE_WORK_STEP"], "argv": argv})
                return StepResult(exit_code=1, got_result=False)
            return super().__call__(
                runner, argv, cwd=cwd, env=env, timeout=timeout, on_event=on_event, **kw
            )

    agent = Forgetful()
    _run(repo, agent)
    work_control.move("local:1", "planning", repo)
    report = _run(repo, agent)
    assert report.state == "review"
    tries = [c["argv"][:2] for c in agent.calls if c["step"] == "planning"]
    assert tries == [["claude", "-p"], ["claude", "--resume"], ["claude", "-p"]]


def test_a_visit_moved_away_halfway_continues(repo):
    agent = FakeAgent()
    _run(repo, agent)
    work_control.move("local:1", "development", repo)
    stuck = FakeAgent(results={"implement": StepResult(exit_code=1)})
    _run(repo, stuck, error_retries=0)  # development@1 ends at needs-human
    work_control.move("local:1", "development", repo)
    report = _run(repo, agent)
    assert report.state == "done"
    # needs-human was an outcome: development came back as a new visit.
    assert "development@2/implement" in {m.step for m in report.artifacts}


def test_a_report_state_runs_after_a_person_takes_over_from_needs_human(repo):
    """The pattern README promises for report steps: a move runs nothing, so
    a report lives in its own state, and a person sends the ticket there
    from needs-human instead of done; the next run writes it."""
    stuck = FakeAgent(results={"implement": StepResult(exit_code=1)})
    first = _run(repo, stuck, workflow="report", error_retries=0)
    assert first.state == "needs-human"
    assert "pr-notes" not in [c["step"] for c in stuck.calls]
    work_control.move("local:1", "pr-notes", repo)
    agent = FakeAgent()
    report = _run(repo, agent, workflow="report")
    assert (report.state, report.finished) == ("done", "done")
    assert [c["step"] for c in agent.calls] == ["pr-notes"]  # implement not rerun
    assert "pr-notes@1/pr-notes" in {m.step for m in report.artifacts}
    assert _moves(report)[-2:] == [("pr-notes", "human"), ("done", "agent")]


def test_a_report_state_runs_on_the_happy_path(repo):
    agent = FakeAgent()
    report = _run(repo, agent, workflow="report")
    assert (report.state, report.finished) == ("done", "done")
    assert [c["step"] for c in agent.calls] == ["implement", "pr-notes"]


def test_backlog_runs_a_ready_ticket_once_and_leaves_it_at_the_human_state(repo):
    agent = FakeAgent()
    report = work_backlog.run_loop(repo, 1, _opts(agent, "review"), poll=0.01)
    assert [f.ticket for f in report.finished] == ["local:1"]
    assert [c["step"] for c in agent.calls] == ["planning"]
    assert _ticket(repo).status == "review"  # not ready: no loop takes it again
    assert work_backlog.run_next(repo, _opts(agent, "review")) is None


def test_status_and_show_print_the_state(repo):
    _run(repo, FakeAgent())
    (row,) = work_ops.status(repo).runs
    assert row.state == "review" and row.steps == 1
    runner = CycloptsTestRunner()
    shown = runner.invoke(app, ["work", "show", "local:1"])
    assert shown.output.startswith("state: review\n")
    assert "## state: (start) -> planning (visit 1, by start)" in shown.output
    assert "## planning@1/planning  round 1, attempt 1: pass" in shown.output
    status = runner.invoke(app, ["work", "status"])
    assert "review" in status.output


def test_comment_and_move_commands(repo):
    runner = CycloptsTestRunner()
    added = runner.invoke(app, ["work", "comment", "local:1", "Looks good"])
    assert added.exit_code == 0, added.output
    assert "Added comment 1 to local:1" in added.output
    empty = runner.invoke(app, ["work", "comment", "local:1", " "])
    assert empty.exit_code != 0 and "the comment is empty" in empty.output
    _run(repo, FakeAgent())
    refused = runner.invoke(app, ["work", "move", "local:1", "done"])
    assert refused.exit_code != 0 and "pass --force" in refused.output
    moved = runner.invoke(app, ["work", "move", "local:1", "development"])
    assert moved.exit_code == 0, moved.output
    assert "review -> development" in moved.output


def test_config_preview_renders_every_state():
    source = wf_validate.source_from_path(STATES / "triage.yml")
    model = wf_validate.load_workflow(source, repo_root=None).model
    ticket = render.TicketVars("1", "local:1", "T", "B")
    base = render.base_context(ticket, render.RepoVars("/r", "main", "/w"), source)
    shown = {(r.step, r.field): r.text for r in render.render_all(model, source, base)}
    assert set(shown) == {("triage/triage", "preamble"), ("triage/triage", "prompt")}
    assert shown["triage/triage", "prompt"] == "Pick one: quick, deep"
    assert "[1] <a comment>" in shown["triage/triage", "preamble"]


def test_move_needs_a_states_workflow(repo):
    (repo / ".hive" / "workflows" / "plain.yml").write_text(
        "steps:\n  - {name: a, shell: 'true'}\n"
    )
    with pytest.raises(HiveError, match="has no states"):
        work_control.move("local:1", "x", repo, workflow="plain")


def test_done_records_the_move(tmp_path, monkeypatch):
    outbox = tmp_path / "outbox" / "triage.1-1.json"
    monkeypatch.setenv("HIVE_WORK_OUTBOX", str(outbox))
    monkeypatch.setenv("HIVE_WORK_STEP", "triage")
    result = CycloptsTestRunner().invoke(
        app, ["work", "done", "--verdict", "pass", "--move", "deep"]
    )
    assert result.exit_code == 0, result.output
    assert json.loads(outbox.read_text())["move"] == "deep"
    without = CycloptsTestRunner().invoke(app, ["work", "done", "--verdict", "pass"])
    assert without.exit_code == 0
    assert "move" not in json.loads(outbox.read_text())


def test_a_plain_ticket_keeps_its_frontmatter(repo):
    (repo / ".hive" / "workflows" / "plain.yml").write_text(
        "steps:\n  - {name: a, shell: 'true'}\n"
    )
    report = _run(repo, FakeAgent(), "plain")
    assert report.state is None and report.finished == "done"
    path = work_local.work_root(repo) / "tickets" / "1.md"
    assert path.read_text() == (
        "---\ntitle: Add greeting\nstatus: done\nworkflow: plain\n---\nSay hi.\n"
    )
    assert not any(m.kind == "state" for m in report.artifacts)


# --- The ledger ---------------------------------------------------------------


def _ledger(*moves: tuple[str | None, str, int, str]) -> Ledger:
    metas = [
        ArtifactMeta(
            ticket="local:1",
            workflow="w",
            step="@state",
            kind="state",
            round=1,
            attempt=n,
            outcome="pass",
            state_move=StateMove(from_=frm, to=to, visit=visit, by=by),
        )
        for n, (frm, to, visit, by) in enumerate(moves, start=1)
    ]
    return Ledger(reversed(metas))  # order comes from the sequence number


def test_ledger_visits_and_counts():
    ledger = _ledger(
        (None, "dev", 1, "start"),
        ("dev", "review", 1, "agent"),
        ("review", "dev", 2, "agent"),
        ("dev", "backlog", 1, "human"),  # moved away halfway
    )
    assert ledger.seq == 4
    assert ledger.visit_for("dev") == 2  # dev@2 never finished: it continues
    assert ledger.visit_for("review") == 2  # review@1 ended with an outcome
    assert ledger.visit_for("qa") == 1
    assert ledger.visit_for("backlog", again=True) == 2  # back to itself
    assert ledger.visits() == {"backlog": 1}  # counted from the person's move
    assert _ledger((None, "dev", 1, "start"), ("dev", "dev", 2, "agent")).visits() == {
        "dev": 2
    }


def test_ledger_entered_is_the_last_records_time():
    assert Ledger([]).entered is None
    first = _ledger((None, "dev", 1, "start"))
    metas = [
        ArtifactMeta(
            ticket="local:1", workflow="w", step="@state", kind="state", round=1,
            attempt=n, outcome="pass", created=created,
            state_move=StateMove(from_=None, to="dev", visit=1, by="start"),
        )
        for n, created in ((2, "2026-12-10T10:00:00Z"), (1, "2026-12-10T09:00:00Z"))
    ]  # fmt: skip
    assert first.entered is not None
    assert Ledger(metas).entered == "2026-12-10T10:00:00Z"


def test_an_agent_state_that_goes_to_itself_runs_a_new_visit_each_time(repo):
    agent = FakeAgent()
    report = _run(repo, agent, "selfloop")
    assert (report.state, report.finished) == ("needs-human", "needs-human")
    assert [c["step"] for c in agent.calls] == ["build", "build", "build"]
    steps = {m.step for m in report.artifacts}
    assert {"build@1/build", "build@2/build", "build@3/build"} <= steps


def test_a_later_state_sees_an_earlier_states_artifacts(repo):
    agent = FakeAgent()
    report = _run(repo, agent, "handoff")
    assert report.state == "done"
    development = next(c for c in agent.calls if c["step"] == "development")
    assert "Follow " in _prompt(development)
    assert _prompt(development).split("Follow ", 1)[1].split()[0].endswith(".md")
    assert "planning@1" in _prompt(development)


def test_a_move_from_a_result_a_restart_dropped_does_not_count(repo):
    first = MovingAgent({"pick": "quick"}, verdicts={"confirm": "ask"})
    paused = _run(repo, first, "pick")
    assert paused.waiting == ("confirm",)
    again = FakeAgent()  # the rerun of pick chooses nothing
    report = _run(repo, again, "pick", restart_from="pick")
    assert [c["step"] for c in again.calls] == ["pick", "confirm"]
    assert report.state == "needs-human"


def test_agents_are_checked_only_for_states_that_run(repo, monkeypatch):
    checked: list[set[str]] = []

    def check(agents, env):
        checked.append(set(agents))
        if "codex" in agents:
            raise HiveError("codex is not on PATH, and this workflow uses it")
        return []

    monkeypatch.setattr(work_run.work_checks, "startup_checks", check)
    agent = FakeAgent()
    opts = work_run.Options(
        workflow="agents", launch=agent, headless=True, sleep=lambda s: None
    )
    report = work_run.run("local:1", repo, opts)
    assert (report.state, report.finished) == ("chat", None)
    assert [c["step"] for c in agent.calls] == ["build"]
    assert checked == [{"claude"}]
    # Started at the interactive state, a headless run parks it, no error.
    again = work_run.run("local:1", repo, opts)
    assert again.state == "chat"
    assert checked == [{"claude"}]


def test_findings_come_from_the_newest_visit_of_each_state():
    def art(step, findings):
        from hive_cli.work.artifacts import Artifact, Finding

        meta = ArtifactMeta(
            ticket="local:1",
            workflow="w",
            step=step,
            kind="agent",
            round=1,
            attempt=1,
            outcome="pass",
            findings=[
                Finding(id="F1", path="a.py", severity="critical", body="bad")
                for _ in range(findings)
            ],
        )
        return Artifact(meta=meta, body="")

    found = [art("review@1/check", 1), art("review@2/check", 0), art("dev@1/x", 1)]
    current = work_ops.current_findings(found)
    assert [step for step, _ in current] == ["dev@1/x"]
    plain = [art("check", 1)]
    assert [step for step, _ in work_ops.current_findings(plain)] == ["check"]


def test_a_failed_check_of_a_state_that_runs_goes_to_needs_human(repo, monkeypatch):
    def check(agents, env):
        raise HiveError("claude is not on PATH, and this workflow uses it")

    monkeypatch.setattr(work_run.work_checks, "startup_checks", check)
    agent = FakeAgent()
    opts = work_run.Options(
        workflow="agents", launch=agent, headless=True, sleep=lambda s: None
    )
    report = work_run.run("local:1", repo, opts)
    assert (report.state, report.finished) == ("needs-human", "needs-human")
    assert "claude is not on PATH" in report.reason
    assert agent.calls == []
    assert _ticket(repo).status == "needs-human"


def test_a_failed_round_does_not_pick_the_move(repo):
    class Flaky(MovingAgent):
        """Round 1: fail with a move. Round 2: pass with no move."""

        def __call__(self, runner, argv, *, cwd, env, timeout, on_event, **kw):
            first = not self.calls
            self.verdicts = {"verify/pick": "fail"} if first else {}
            self.moves = {"verify/pick": "quick"} if first else {}
            return super().__call__(
                runner, argv, cwd=cwd, env=env, timeout=timeout, on_event=on_event, **kw
            )

    agent = Flaky({})
    report = _run(repo, agent, "loopmove")
    assert [c["step"] for c in agent.calls] == ["verify/pick", "verify/pick"]
    assert report.state == "needs-human"


def test_artifacts_of_a_state_no_longer_in_the_workflow_are_skipped(repo):
    _run(repo, FakeAgent(), "handoff")
    wf = repo / ".hive" / "workflows" / "handoff.yml"
    wf.write_text(
        wf.read_text()
        .replace("  planning:\n    prompt: plan it\n    next: development\n", "")
        .replace("{{ artifacts.planning.path }}", "it")
    )
    work_control.move("local:1", "development", repo, force=True)
    report = _run(repo, FakeAgent(), "handoff")
    assert report.state == "done"


def test_a_failed_check_keeps_the_visit_and_the_saved_answer(repo, monkeypatch):
    broken = {"on": False}

    def check(agents, env):
        if broken["on"]:
            raise HiveError("claude is not on PATH, and this workflow uses it")
        return []

    monkeypatch.setattr(work_run.work_checks, "startup_checks", check)
    agent = FakeAgent(verdicts={"planning": "ask"})

    def opts():
        return work_run.Options(
            workflow="review", launch=agent, headless=True, sleep=lambda s: None
        )

    asked = work_run.run("local:1", repo, opts())
    assert asked.waiting == ("planning",)
    broken["on"] = True
    agent.verdicts = {}
    detour = work_control.answer("local:1", "yes", repo, opts())
    assert detour.state == "needs-human"
    broken["on"] = False
    work_control.move("local:1", "planning", repo)
    report = work_run.run("local:1", repo, opts())
    assert report.state == "review"
    resumed = agent.calls[-1]
    assert resumed["argv"][:3] == ["claude", "--resume", "sess-planning"]
    assert "yes" in _prompt(resumed)
    assert "planning@2/planning" not in {m.step for m in report.artifacts}


def test_comments_skip_a_state_no_longer_in_the_workflow(repo):
    _run(repo, FakeAgent())  # planning -> review
    wf = repo / ".hive" / "workflows" / "review.yml"
    text = wf.read_text().replace(
        '  planning:\n    prompt: "Plan {{ ticket.title }}"\n    next: review\n', ""
    )
    wf.write_text(text.replace("moves: [planning, ", "moves: ["))
    work_control.comment("local:1", "Ship it", repo)
    work_control.move("local:1", "development", repo)
    agent = FakeAgent()
    report = _run(repo, agent)
    assert report.state == "done"
    implement = next(c for c in agent.calls if c["step"] == "implement")
    assert "Ship it" in _prompt(implement)


def test_feedback_before_a_removed_state_is_not_delivered_again(repo):
    work_control.comment("local:1", "Old note", repo)
    _run(repo, FakeAgent())  # planning took "Old note"; -> review
    wf = repo / ".hive" / "workflows" / "review.yml"
    text = wf.read_text().replace(
        '  planning:\n    prompt: "Plan {{ ticket.title }}"\n    next: review\n', ""
    )
    wf.write_text(text.replace("moves: [planning, ", "moves: ["))
    work_control.comment("local:1", "Ship it", repo)
    work_control.move("local:1", "development", repo)
    agent = FakeAgent()
    _run(repo, agent)
    implement = next(c for c in agent.calls if c["step"] == "implement")
    assert "Ship it" in _prompt(implement)
    assert "Old note" not in _prompt(implement)


MIXED = """
defaults: {agent: claude}
states:
  build:
    prompt: build it
    next: planning
  planning:
    steps:
      - {name: research, prompt: research it}
      - {name: grill, mode: interactive, prompt: talk}
    next: review
  review: {human: true, moves: [planning, done]}
"""


def test_a_headless_run_never_launches_an_interactive_step_it_reaches(repo):
    """Into an interactive state from a headless one: the headless steps
    before the chat step run (the settled rule, see test_work_chat), the
    interactive step parks for a person and never runs headless."""
    (repo / ".hive" / "workflows" / "mixed.yml").write_text(MIXED)
    agent = FakeAgent()
    report = _run(repo, agent, "mixed")
    assert [c["step"] for c in agent.calls] == ["build", "research"]
    assert (report.state, report.finished) == ("planning", None)
    assert "planning is interactive" in report.reason


def test_ledger_counts_entries_of_a_human_state():
    ledger = _ledger(
        (None, "planning", 1, "start"),
        ("planning", "review", 1, "agent"),
        ("review", "planning", 1, "human"),
    )
    assert ledger.visit_for("review", human=True) == 2
    assert ledger.visit_for("review") == 1  # an agent state's visit goes on


def test_a_second_entry_into_a_human_state_is_its_second_visit(repo):
    agent = FakeAgent()
    _run(repo, agent)
    work_control.move("local:1", "planning", repo)
    second = _run(repo, agent)
    moves = [m.state_move for m in second.artifacts if m.state_move]
    assert [(m.to, m.visit) for m in moves if m.to == "review"] == [
        ("review", 1),
        ("review", 2),
    ]


@pytest.mark.parametrize("move_back", [False, True])
def test_a_held_commit_in_a_state_waits_in_needs_human_and_resumes_the_visit(
    repo, tmp_path, move_back
):
    from test_work_run import _failing_hook

    agent = FakeAgent()
    _run(repo, agent)
    work_control.move("local:1", "development", repo)
    hook = _failing_hook(repo, tmp_path)
    held = _run(repo, agent)
    assert _ticket(repo).state == "needs-human"
    assert _moves(held)[-1] == ("needs-human", "check")
    last = [m for m in held.artifacts if m.state_move][-1]
    store = work_local.LocalStore(work_local.work_root(repo) / "runs" / "1")
    record = next(a for a in store.all() if a.meta.key == last.key)
    assert "commit signing failed" in record.body
    assert "a rerun takes it back to development" in record.body
    calls = len(agent.calls)
    assert work_backlog.run_next(repo, _opts(agent, "review")) is None  # only a person
    assert len(agent.calls) == calls

    hook.unlink()
    if move_back:  # a person moves it back, or just reruns it
        work_control.move("local:1", "development", repo)
    report = _run(repo, agent)
    assert [c["step"] for c in agent.calls].count("implement") == 1
    assert (report.state, report.finished) == ("done", "done")
    impl = [m for m in report.artifacts if m.step == "development@1/implement"]
    assert [(m.attempt, m.outcome) for m in impl] == [(1, "error"), (2, "pass")]
    assert not [m for m in report.artifacts if m.step.startswith("development@2/")]


CAPPED_LOOP = """
defaults:
  agent: claude
max_visits: 1
states:
  build: {prompt: build it, next: check}
  check:
    prompt: check it
    on: {pass: done, fail: build}
"""


class EditingAgent(FakeAgent):
    """Every step edits a file; `check` also locks signing (`flag`)."""

    def __init__(self, flag: Path, **kw):
        super().__init__(**kw)
        self.flag = flag

    def __call__(self, runner, argv, *, cwd, env, timeout, on_event, **kw):
        step = env["HIVE_WORK_STEP"]
        (Path(cwd) / f"{step}-{len(self.calls)}.txt").write_text("x\n")
        if step == "check":
            self.flag.write_text("locked\n")
        return super().__call__(
            runner, argv, cwd=cwd, env=env, timeout=timeout, on_event=on_event, **kw
        )


def test_a_rerun_of_held_work_keeps_the_visit_cap(repo, tmp_path):
    """The rerun's way back to the held visit is no person's move: the
    visit counts stay, so the cap stops the loop as it would have."""
    (repo / ".hive" / "workflows" / "capped.yml").write_text(CAPPED_LOOP)
    flag = tmp_path / "locked"
    hook = repo / ".git" / "hooks" / "pre-commit"
    hook.write_text(
        f'#!/bin/sh\n[ -f "{flag}" ] && '
        "{ echo 'error: 1Password: agent returned an error' >&2; exit 1; }\nexit 0\n"
    )
    hook.chmod(0o755)
    agent = EditingAgent(flag, verdicts={"check": "fail"})
    held = _run(repo, agent, "capped")
    assert held.state == "needs-human"
    assert _moves(held)[-1] == ("needs-human", "check")
    flag.unlink()  # unlocked
    report = _run(repo, agent, "capped")
    steps = [c["step"] for c in agent.calls]
    assert steps == ["build", "check"]  # build is capped: never runs again
    assert report.state == "needs-human"
    last = [m.state_move for m in report.artifacts if m.state_move][-1]
    assert (last.to, last.capped) == ("needs-human", True)
    assert ("check", "check") in _moves(report)  # back by the rerun, not a person
