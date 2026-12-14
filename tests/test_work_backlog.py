"""Backlog mode: `hive work next` and `hive work loop --max N`.

The claim protocol runs against a fake forge-like source (claims are
comments: plain writes, oldest live one wins) and the local source. The
loop runs with fake per-ticket runs gated by events, and end to end with
the FakeAgent launcher from test_work_run.
"""

from __future__ import annotations

import contextlib
import threading
from concurrent.futures import wait

import pytest
from conftest import CycloptsTestRunner
from test_work_run import FakeAgent

from hive_cli.agents.runner import StepResult
from hive_cli.agents.runners import RUNNERS
from hive_cli.app import app
from hive_cli.core.errors import HiveError
from hive_cli.services import work_backlog, work_local, work_ops, work_run
from hive_cli.services.work_backlog import claim_next, in_flight, loop
from hive_cli.work.artifacts import Artifact, ArtifactMeta
from hive_cli.work.ports import Claim, ClaimTaken, Ticket

TIMEOUT = 10

# ---------------------------------------------------------------------------
# A fake forge source shared by two "machines"
# ---------------------------------------------------------------------------


class Forge:
    """What two machines see: tickets and claim comments, in post order."""

    def __init__(self, n: int):
        self.status = {str(i): "ready" for i in range(1, n + 1)}
        self.comments: dict[str, list[Claim]] = {k: [] for k in self.status}
        self.lock = threading.Lock()  # memory safety only: no atomic claims


class ForgeClaims:
    """Marker comments: acquire checks, then posts (not atomic); the oldest
    live comment owns the ticket. `gap` runs between the check and the post,
    so a test can slip the other machine in there."""

    def __init__(self, forge: Forge, ticket_id: str, gap=lambda: None):
        self.forge, self.id, self.gap = forge, ticket_id, gap

    def read(self) -> Claim | None:
        with self.forge.lock:
            live = list(self.forge.comments[self.id])
        return live[0] if live else None

    def stale(self, claim: Claim) -> bool:
        return False

    def acquire(self, owner: str, step: str, ttl: float) -> Claim:
        current = self.read()
        if current and current.owner != owner:
            raise ClaimTaken(f"ticket is claimed by {current.owner}")
        self.gap()
        claim = Claim(owner=owner, step=step, expires=1e12)
        with self.forge.lock:
            self.forge.comments[self.id].append(claim)
        return claim

    def renew(self, claim, ttl, **changes):
        return claim

    def release(self, claim: Claim) -> None:
        with self.forge.lock:
            self.forge.comments[self.id] = [
                c for c in self.forge.comments[self.id] if c.owner != claim.owner
            ]


class ForgeSource:
    name = "fake"

    def __init__(self, forge: Forge, gaps=None):
        self.forge = forge
        self.gaps = gaps or {}

    def get(self, ticket_id: str) -> Ticket:
        status = self.forge.status[ticket_id]
        return Ticket(f"fake:{ticket_id}", ticket_id, f"T{ticket_id}", "", status)

    def set_status(self, ticket_id, status) -> None:
        self.forge.status[ticket_id] = status

    def list(self, status=None, query=None) -> list[Ticket]:
        return [
            self.get(k)
            for k in sorted(self.forge.status, key=int)
            if status is None or self.forge.status[k] == status
        ]

    def admission(self):
        return contextlib.nullcontext()

    def claims(self, ticket_id: str) -> ForgeClaims:
        return ForgeClaims(self.forge, ticket_id, self.gaps.get(ticket_id, lambda: 0))


def _owner(host):
    return lambda run_id: f"{host}:1:{run_id}"


def test_two_machines_never_claim_the_same_ticket():
    forge = Forge(3)
    got: dict[str, str] = {}

    def machine_b_cuts_in():
        claimed = claim_next(ForgeSource(forge), owner_of=_owner("b"))
        got["b"] = claimed.ticket.id

    # Machine A sees ticket 1 free; B claims it before A's comment lands.
    a = ForgeSource(forge, gaps={"1": machine_b_cuts_in})
    claimed_a = claim_next(a, owner_of=_owner("a"))
    assert got["b"] == "1"
    assert claimed_a.ticket.id == "2"  # A read back, lost 1, moved on
    assert forge.comments["1"][0].owner.startswith("b:")
    assert forge.status == {"1": "in-progress", "2": "in-progress", "3": "ready"}


def test_read_back_loses_to_an_earlier_comment():
    """B's comment lands while A checks; B has not marked the ticket yet, so
    only the read-back tells A it lost."""
    forge = Forge(2)
    b_posts = lambda: ForgeClaims(forge, "1").acquire("b:1:r", "start", 60)  # noqa: E731
    claimed = claim_next(ForgeSource(forge, gaps={"1": b_posts}), owner_of=_owner("a"))
    assert claimed is not None and claimed.ticket.id == "2"
    assert [c.owner for c in forge.comments["1"]] == ["b:1:r"]  # A's is gone


def test_a_delayed_contender_never_displaces_a_verified_owner():
    """B checked before A wrote, but B's comment lands after A read back and
    started: the oldest live comment still names A, so B moves on."""
    forge = Forge(2)
    got = {}

    def a_claims_meanwhile():
        got["a"] = claim_next(ForgeSource(forge), owner_of=_owner("a"))

    b = ForgeSource(forge, gaps={"1": a_claims_meanwhile})
    claimed_b = claim_next(b, owner_of=_owner("b"))
    assert got["a"].ticket.id == "1"
    assert claimed_b is not None and claimed_b.ticket.id == "2"
    owner = ForgeClaims(forge, "1").read()
    assert owner is not None and owner.owner.startswith("a:")


def test_two_machines_racing_split_the_backlog():
    forge = Forge(20)
    taken: dict[str, list[str]] = {"a": [], "b": []}
    go = threading.Barrier(2)

    def machine(host):
        src = ForgeSource(forge)
        go.wait()
        while claimed := claim_next(src, owner_of=_owner(host)):
            taken[host].append(claimed.ticket.id)

    threads = [threading.Thread(target=machine, args=(h,)) for h in "ab"]
    for t in threads:
        t.start()
    for t in threads:
        t.join(TIMEOUT)
    assert not set(taken["a"]) & set(taken["b"])
    assert sorted(taken["a"] + taken["b"], key=int) == [str(i) for i in range(1, 21)]


def test_ticket_finished_between_list_and_claim_is_skipped():
    forge = Forge(2)

    def finished_meanwhile():
        forge.status["1"] = "done"

    claimed = claim_next(ForgeSource(forge, gaps={"1": finished_meanwhile}))
    assert claimed.ticket.id == "2"
    assert forge.comments["1"] == []  # our claim on 1 was released


# ---------------------------------------------------------------------------
# The local source
# ---------------------------------------------------------------------------


def _local(tmp_path, n=3, **labels):
    src = work_local.LocalTickets(tmp_path / "tickets")
    for i in range(1, n + 1):
        src.create(f"Ticket {i}", f"body {i}", labels=tuple(labels.get(str(i), ())))
    return src


def test_local_threads_never_share_a_ticket(tmp_path):
    src = _local(tmp_path, n=6)
    got: list[str] = []
    lock = threading.Lock()

    def runner():
        while claimed := claim_next(src):
            with lock:
                got.append(claimed.ticket.id)

    threads = [threading.Thread(target=runner) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(TIMEOUT)
    assert sorted(got, key=int) == ["1", "2", "3", "4", "5", "6"]


def test_next_skips_a_ticket_claimed_elsewhere_and_honours_the_query(tmp_path):
    src = _local(tmp_path, n=3, **{"3": ("bug",)})
    src.claims("1").acquire("otherhost:1:x", "start", ttl=600)
    assert claim_next(src).ticket.id == "2"
    assert claim_next(src, query="label:bug").ticket.id == "3"
    assert claim_next(src, query="label:bug") is None
    assert [t.id for t in src.list(query="TICKET 1")] == ["1"]


def test_in_flight_ignores_stale_and_claimless_tickets(tmp_path):
    src = _local(tmp_path, n=3)
    for i in ("1", "2", "3"):
        src.set_status(i, "in-progress")
    src.claims("1").acquire("otherhost:1:x", "start", ttl=600)  # live
    dead = work_local.LocalClaims(
        tmp_path / "runs" / "2", alive=lambda pid: False
    ).acquire(f"{work_local.socket.gethostname()}:99999:x", "s", ttl=600)
    assert dead is not None
    assert [t.id for t in in_flight(src)] == ["1"]


def test_unknown_source_is_a_clear_error(tmp_path):
    with pytest.raises(HiveError, match="unknown ticket source 'jira'"):
        work_backlog.ticket_source("jira", tmp_path)


# ---------------------------------------------------------------------------
# The loop, with gated fake runs
# ---------------------------------------------------------------------------


class GatedRuns:
    """Each run waits for its gate, then finishes the way a run does."""

    def __init__(self, src):
        self.src = src
        self.gates: dict[str, threading.Event] = {}
        self.started: list[str] = []
        self.peak = 0
        self.at_source: list[int] = []  # in-flight count at each start
        self.running = 0
        self.lock = threading.Lock()
        self.changed = threading.Condition(self.lock)

    def __call__(self, claimed, cancel):
        tid = claimed.ticket.id
        with self.lock:
            self.gates.setdefault(tid, threading.Event())
            self.started.append(tid)
            self.running += 1
            self.peak = max(self.peak, self.running)
            self.at_source.append(len(in_flight(self.src)))
            self.changed.notify_all()
        self.gates[tid].wait(TIMEOUT)
        with self.lock:
            self.running -= 1
        self.src.claims(tid).release(claimed.claim)
        self.src.set_status(tid, "done")
        return "done"

    def wait_started(self, n):
        with self.changed:
            assert self.changed.wait_for(lambda: len(self.started) >= n, TIMEOUT)

    def open(self, tid):
        with self.lock:
            self.gates.setdefault(tid, threading.Event()).set()


def _in_thread(fn):
    out = {}
    thread = threading.Thread(target=lambda: out.setdefault("r", fn()))
    thread.start()
    return thread, out


def test_loop_keeps_exactly_two_in_flight(tmp_path):
    src = _local(tmp_path, n=4)
    runs = GatedRuns(src)
    thread, out = _in_thread(lambda: loop(src, 2, runs))

    runs.wait_started(2)
    assert sorted(runs.started) == ["1", "2"]  # either may enter first
    assert len(in_flight(src)) == 2
    runs.open("1")
    runs.wait_started(3)  # one ended, the next one started
    assert runs.started[2] == "3"
    assert len(in_flight(src)) == 2
    for tid in ("2", "3", "4"):
        runs.open(tid)
    thread.join(TIMEOUT)

    assert runs.peak == 2
    assert max(runs.at_source) == 2
    assert sorted(f.ticket for f in out["r"].finished) == [
        f"local:{i}" for i in range(1, 5)
    ]
    assert all(t.status == "done" for t in src.list())


def test_loop_counts_runs_from_the_source(tmp_path):
    src = _local(tmp_path, n=3)
    src.claims("1").acquire("otherhost:1:x", "start", ttl=600)
    src.set_status("1", "in-progress")  # another machine runs ticket 1
    runs = GatedRuns(src)
    thread, out = _in_thread(lambda: loop(src, 2, runs))
    runs.wait_started(1)
    runs.open("2")
    runs.wait_started(2)
    runs.open("3")
    thread.join(TIMEOUT)
    assert runs.started == ["2", "3"]
    assert runs.at_source == [2, 2]  # one slot left of two, each time
    assert [f.ticket for f in out["r"].finished] == ["local:2", "local:3"]


def test_loop_does_not_pick_a_failed_start_again(tmp_path):
    src = _local(tmp_path, n=2)
    calls: list[str] = []

    def start(claimed, cancel):
        calls.append(claimed.ticket.id)
        if claimed.ticket.id == "1":
            raise HiveError("workflow is invalid")
        src.claims("2").release(claimed.claim)
        src.set_status("2", "done")
        return "done"

    report = loop(src, 1, start)
    assert calls == ["1", "2"]
    assert report.finished[0].result == "error: workflow is invalid"
    assert src.get("1").status == "ready"
    assert src.claims("1").read() is None


def test_ctrl_c_between_claim_and_start_releases_the_claim(tmp_path):
    src = _local(tmp_path, n=1)

    def ctrl_c(ticket):
        raise KeyboardInterrupt

    report = loop(src, 1, GatedRuns(src), on_start=ctrl_c)
    assert report.interrupted
    assert src.get("1").status == "ready"
    assert src.claims("1").read() is None


def test_ctrl_c_inside_acquire_withdraws_the_written_claim(tmp_path, monkeypatch):
    src = _local(tmp_path, n=1)
    real = work_local.LocalClaims._write

    def written_then_interrupted(self, claim):
        real(self, claim)
        raise KeyboardInterrupt

    monkeypatch.setattr(work_local.LocalClaims, "_write", written_then_interrupted)
    with pytest.raises(KeyboardInterrupt):
        claim_next(src)
    assert src.claims("1").read() is None
    assert src.get("1").status == "ready"


def test_ctrl_c_while_marking_in_progress_leaves_nothing_behind(tmp_path):
    src = _local(tmp_path, n=1)
    real = src.set_status

    def interrupted(ticket_id, status):
        real(ticket_id, status)  # the write landed, then Ctrl+C (once)
        src.set_status = real
        raise KeyboardInterrupt

    src.set_status = interrupted
    with pytest.raises(KeyboardInterrupt):
        claim_next(src)
    src.set_status = real
    assert src.get("1").status == "ready"
    assert src.claims("1").read() is None


def test_unclaim_readies_the_ticket_before_it_releases_the_claim(tmp_path):
    src = _local(tmp_path, n=1)
    claimed = claim_next(src)
    assert claimed is not None
    order: list[str] = []
    claims = src.claims("1")
    real_release, real_status = claims.release, src.set_status
    claims.release = lambda c: (order.append("release"), real_release(c))
    src.claims = lambda tid: claims
    src.set_status = lambda tid, st: (order.append(st), real_status(tid, st))
    work_backlog.unclaim(src, claimed)
    assert order == ["ready", "release"]


def test_loop_waits_for_a_slot_held_elsewhere(tmp_path):
    src = _local(tmp_path, n=3)
    for tid in ("1", "2"):  # another machine runs two tickets
        src.claims(tid).acquire(f"otherhost:1:{tid}", "start", ttl=600)
        src.set_status(tid, "in-progress")
    runs = GatedRuns(src)
    runs.open("3")
    thread, out = _in_thread(lambda: loop(src, 2, runs, poll=0.01))
    thread.join(0.2)
    assert thread.is_alive() and runs.started == []  # no slot yet, still here
    src.claims("1").release(src.claims("1").read())
    src.set_status("1", "done")
    thread.join(TIMEOUT)
    assert runs.started == ["3"]
    assert runs.at_source == [2]
    assert [f.ticket for f in out["r"].finished] == ["local:3"]


def test_two_loops_never_share_out_the_same_slots(tmp_path):
    """Both loops count at the same moment, unless the admission lock makes
    one wait: then the second sees the first one's runs."""
    src = _local(tmp_path, n=4)
    both_count = threading.Barrier(2, timeout=0.5)
    real_list = src.list

    def list_(status=None, query=None):
        if status == "in-progress":
            with contextlib.suppress(threading.BrokenBarrierError):
                both_count.wait()
        return real_list(status, query)

    src.list = list_
    runs = GatedRuns(src)
    loops = [_in_thread(lambda: loop(src, 2, runs, poll=0.01)) for _ in range(2)]
    runs.wait_started(2)
    for thread, _ in loops:
        thread.join(1.0)  # both have counted and claimed by now
    assert max(runs.at_source) == 2
    assert len(runs.started) == 2
    for tid in ("1", "2", "3", "4"):
        runs.open(tid)
    for thread, _ in loops:
        thread.join(TIMEOUT)
    assert max(runs.at_source) == 2
    assert sorted(runs.started) == ["1", "2", "3", "4"]


# ---------------------------------------------------------------------------
# End to end with the FakeAgent launcher
# ---------------------------------------------------------------------------

ONE_STEP = "steps:\n  - {name: implement, agent: claude, prompt: do it}\n"


@pytest.fixture
def backlog(repo):
    (repo / ".hive" / "workflows" / "t.yml").write_text(ONE_STEP)
    root = work_local.work_root(repo)
    src = work_local.LocalTickets(root / "tickets")
    src.create("Second", "two")
    src.create("Third", "three")
    return repo, src


@pytest.fixture
def repo(temp_git_repo, isolated_worktrees):
    import subprocess

    subprocess.run(
        ["git", "config", "commit.gpgsign", "false"], cwd=temp_git_repo, check=True
    )
    wf = temp_git_repo / ".hive" / "workflows"
    wf.mkdir(parents=True)
    root = work_local.work_root(temp_git_repo)
    work_local.LocalTickets(root / "tickets").create("First", "one")
    return temp_git_repo


def _opts(agent):
    return work_run.Options(workflow="t", runners=RUNNERS, launch=agent, headless=True)


def test_next_claims_and_runs_the_first_ready_ticket(backlog):
    repo, src = backlog
    src.claims("1").acquire("otherhost:1:x", "start", ttl=600)
    report = work_backlog.run_next(repo, _opts(FakeAgent()))
    assert (report.ticket.id, report.finished) == ("2", "done")
    assert src.get("2").status == "done"
    assert src.claims("2").read() is None


class CountingSource:
    """The local source, logging what a run does to it, in order: a backlog
    run must reuse the claim it took, through the source it took it from."""

    def __init__(self, inner):
        self.inner = inner
        self.name = inner.name
        self.acquires: list[str] = []
        self.owners: list[str] = []
        self.statuses: list[tuple[str, str]] = []
        self.events: list[str] = []

    def get(self, ticket_id):
        return self.inner.get(ticket_id)

    def list(self, status=None, query=None):
        return self.inner.list(status, query)

    @contextlib.contextmanager
    def admission(self):
        with self.inner.admission():
            self.events.append("admit")
            yield
            self.events.append("admitted")

    def set_status(self, ticket_id, status):
        self.statuses.append((ticket_id, status))
        self.events.append(status)
        self.inner.set_status(ticket_id, status)

    def claims(self, ticket_id):
        claims = self.inner.claims(ticket_id)
        real_acquire, real_release = claims.acquire, claims.release

        def acquire(owner, step, ttl):
            self.acquires.append(ticket_id)
            self.owners.append(owner)
            self.events.append("acquire")
            return real_acquire(owner, step, ttl)

        def release(claim):
            self.events.append("release")
            real_release(claim)

        claims.acquire, claims.release = acquire, release
        return claims


def test_next_hands_its_claim_to_the_run(backlog, monkeypatch):
    """Claimed under the admission lock; the run then takes that claim over
    as the same owner, so the ticket is never without one."""
    repo, src = backlog
    counting = CountingSource(src)
    monkeypatch.setattr(
        work_backlog, "ticket_source", lambda name, root, **kw: counting
    )
    owners = []
    agent = FakeAgent()

    def launch(runner, argv, **kw):
        owners.append(src.claims("1").read().owner)
        return agent(runner, argv, **kw)

    report = work_backlog.run_next(repo, _opts(launch))
    assert report is not None and report.finished == "done"
    assert counting.acquires == ["1"]
    assert counting.events == ["admit", "acquire", "in-progress", "admitted"]
    assert owners == counting.owners  # the run kept the backlog's owner
    assert src.get("1").status == "done"
    assert src.claims("1").read() is None


def test_loop_end_to_end_runs_two_at_once(backlog):
    repo, src = backlog
    both = threading.Barrier(2, timeout=TIMEOUT)
    agent = FakeAgent()

    def launch(runner, argv, *, env, **kw):
        if env["HIVE_WORK_TICKET"] in ("local:1", "local:2"):
            both.wait()  # breaks (and fails the test) unless two run at once
        return agent(runner, argv, env=env, **kw)

    report = work_backlog.run_loop(repo, 2, _opts(launch))
    assert sorted((f.ticket, f.result) for f in report.finished) == [
        ("local:1", "done"),
        ("local:2", "done"),
        ("local:3", "done"),
    ]


def test_ctrl_c_stops_runs_releases_claims_and_readies_tickets(backlog):
    repo, src = backlog
    entered = threading.Semaphore(0)
    stopped = []

    def launch(runner, argv, *, env, cancel, **kw):
        entered.release()
        # Agents lead their own sessions: the run's stop kills them.
        stopped.append(cancel.wait(TIMEOUT))
        return StepResult(exit_code=124, failed=True, error_kind="stopped")

    calls = {"n": 0}

    def ctrl_c(futures, **kw):
        calls["n"] += 1
        if calls["n"] == 1:
            for _ in range(2):
                assert entered.acquire(timeout=TIMEOUT)
            raise KeyboardInterrupt
        return wait(futures, **kw)

    report = work_backlog.run_loop(repo, 2, _opts(launch), wait_for=ctrl_c)
    assert report.interrupted
    assert stopped == [True, True]
    assert sorted(f.result for f in report.finished) == ["stopped", "stopped"]
    for ticket in src.list():
        assert ticket.status == "ready"
        assert src.claims(ticket.id).read() is None
    # Recorded like `hive work stop`: the next run redoes the stopped step.
    found = work_ops.artifacts(work_local.work_root(repo) / "runs" / "1")
    assert [a.meta.error_kind for a in found] == ["stopped"]


def test_a_stop_outside_ctrl_c_ends_the_loop(backlog):
    """`hive work stop` on a loop's ticket (SIGUSR1 sets opts.cancel): every
    run stops, and the loop claims nothing more, though tickets are ready."""
    repo, src = backlog
    opts = _opts(None)
    claimed = []

    def launch(runner, argv, *, env, cancel, **kw):
        claimed.append(env["HIVE_WORK_TICKET"])
        opts.cancel.set()
        assert cancel.wait(TIMEOUT)
        return StepResult(exit_code=124, failed=True, error_kind="stopped")

    opts.launch = launch
    report = work_backlog.run_loop(repo, 1, opts, poll=0.01)
    assert report.interrupted
    assert claimed == ["local:1"]
    assert [(f.ticket, f.result) for f in report.finished] == [("local:1", "stopped")]
    assert [t.status for t in src.list()] == ["ready", "ready", "ready"]


def test_one_runs_crash_does_not_stop_its_siblings(backlog):
    """Each run has its own stop under the loop's: a run whose batch raised
    sets only its own."""
    repo, src = backlog
    first_done = threading.Event()
    agent = FakeAgent()
    sibling_stopped = []

    def launch(runner, argv, *, env, cancel, **kw):
        if env["HIVE_WORK_TICKET"] == "local:1":
            raise RuntimeError("agent crashed")
        if env["HIVE_WORK_TICKET"] == "local:2":
            assert first_done.wait(TIMEOUT)
            sibling_stopped.append(cancel.is_set())
        return agent(runner, argv, env=env, cancel=cancel, **kw)

    def on_finish(item):
        if item.ticket == "local:1":
            first_done.set()

    report = work_backlog.run_loop(repo, 2, _opts(launch), on_finish=on_finish)
    results = dict((f.ticket, f.result) for f in report.finished)
    assert results["local:1"].startswith("error:")
    assert (results["local:2"], results["local:3"]) == ("done", "done")
    assert sibling_stopped == [False]


def test_cli_next_and_loop_with_nothing_ready(repo):
    work_local.LocalTickets(work_local.work_root(repo) / "tickets").set_status(
        "1", "done"
    )
    runner = CycloptsTestRunner()
    for argv in (["work", "next"], ["work", "loop", "--max", "2"]):
        result = runner.invoke(app, argv)
        assert result.exit_code == 0, result.output
        assert "No ready tickets." in result.output
    bad = runner.invoke(app, ["work", "next", "--source", "jira"])
    assert bad.exit_code != 0 and "unknown ticket source 'jira'" in bad.output


# ---------------------------------------------------------------------------
# Per-workflow cost and rounds in `hive work status`
# ---------------------------------------------------------------------------


def _art(workflow, step, rnd, cost=None, premium=None, tokens=None, created=None):
    extra = {"created": created} if created else {}
    return Artifact(
        meta=ArtifactMeta(
            **extra,
            ticket="local:1",
            workflow=workflow,
            step=step,
            kind="agent",
            round=rnd,
            attempt=1,
            outcome="pass",
            cost_usd=cost,
            premium_requests=premium,
            tokens=tokens or {},
        )
    )


def test_workflow_summaries_sum_cost_rounds_and_outcomes():
    runs = [
        (
            "done",
            [
                _art("a", "implement", 1, cost=1.0, tokens={"input": 100}),
                _art("a", "verify/review", 3, cost=0.5, tokens={"input": 50}),
            ],
        ),
        ("failed", [_art("a", "implement", 1, premium=2.0, tokens={"output": 7})]),
        ("done", [_art("b", "implement", 2, cost=0.25)]),
    ]
    a, b = work_ops.workflow_summaries(runs)
    assert (a.workflow, a.runs, a.rounds, a.steps) == ("a", 2, 4, 3)
    assert a.outcomes == {"done": 1, "failed": 1}
    assert (a.cost_usd, a.premium_requests) == (1.5, 2.0)
    assert a.tokens == {"input": 150, "output": 7}
    assert (b.workflow, b.runs, b.rounds, b.cost_usd) == ("b", 1, 2, 0.25)


def test_status_shows_the_per_workflow_summary(backlog):
    repo, src = backlog
    work_backlog.run_next(repo, _opts(FakeAgent()))
    work_backlog.run_next(repo, _opts(FakeAgent()))
    result = CycloptsTestRunner().invoke(app, ["work", "status"])
    assert result.exit_code == 0, result.output
    assert "Per workflow:" in result.output
    assert "t: 2 run(s) (2 done); 1.0 rounds/run; 2 steps; $1.00" in result.output


# ---------------------------------------------------------------------------
# Ctrl+C between a claim and its hand-off to a run
# ---------------------------------------------------------------------------


def _sigint():
    import os
    import signal

    os.kill(os.getpid(), signal.SIGINT)


def test_ctrl_c_right_after_a_claim_still_hands_it_to_the_run(tmp_path):
    """The claim is in place and the ticket in progress, but the loop has
    not registered the run yet: Ctrl+C waits until it has."""
    src = _local(tmp_path, n=1)

    def claim_then_ctrl_c(*args, **kw):
        claimed = claim_next(*args, **kw)
        _sigint()
        return claimed

    def start(claimed, cancel):
        assert cancel.wait(TIMEOUT)  # the run sees the stop flag
        work_backlog.unclaim(src, claimed)  # what a stopped run does
        return "stopped"

    report = loop(src, 1, start, claim=claim_then_ctrl_c)
    assert report.interrupted
    assert [f.result for f in report.finished] == ["stopped"]
    assert src.get("1").status == "ready"
    assert src.claims("1").read() is None


class _InterruptingAdmission(work_local.LocalTickets):
    @contextlib.contextmanager
    def admission(self):
        with super().admission():
            yield
        _sigint()  # Ctrl+C as the lock is let go


@pytest.mark.parametrize("where", ["claim", "admission", "progress"])
def test_next_cleans_up_a_claim_interrupted_before_its_run(backlog, monkeypatch, where):
    repo, src = backlog
    tickets = _InterruptingAdmission(src.folder) if where == "admission" else src
    monkeypatch.setattr(work_backlog, "ticket_source", lambda name, root, **kw: tickets)
    if where == "claim":  # Ctrl+C after the claim, before run_next holds it
        real_claim_next = work_backlog.claim_next

        def claim_then_ctrl_c(*args, **kw):
            claimed = real_claim_next(*args, **kw)
            _sigint()
            return claimed

        monkeypatch.setattr(work_backlog, "claim_next", claim_then_ctrl_c)

    def progress(line):
        raise RuntimeError("progress broke")

    opts = _opts(FakeAgent())
    if where == "progress":
        opts = work_run.Options(**{**opts.__dict__, "progress": progress})
    with pytest.raises((KeyboardInterrupt, RuntimeError)):
        work_backlog.run_next(repo, opts)
    assert src.get("1").status == "ready"
    assert src.claims("1").read() is None


def test_a_switched_workflow_gets_no_credit_for_the_final_status():
    runs = [
        (
            "done",
            [
                _art("a", "implement", 1, cost=1.0, created="2026-12-01T00:00:00Z"),
                _art("b", "implement", 1, cost=2.0, created="2026-12-02T00:00:00Z"),
            ],
        )
    ]
    a, b = work_ops.workflow_summaries(runs)
    assert (a.outcomes, a.cost_usd) == ({"switched": 1}, 1.0)
    assert (b.outcomes, b.cost_usd) == ({"done": 1}, 2.0)


def test_a_source_error_is_not_mistaken_for_a_taken_claim():
    forge = Forge(2)

    class Broken(ForgeClaims):
        def acquire(self, owner, step, ttl):
            raise HiveError("forbidden: no write access to issues")

    src = ForgeSource(forge)
    src.claims = lambda tid: Broken(forge, tid)
    with pytest.raises(HiveError, match="forbidden"):
        claim_next(src)


# ---------------------------------------------------------------------------
# A run that fails before it sets a status gives the ticket back
# ---------------------------------------------------------------------------


def test_next_gives_back_a_ticket_whose_run_failed_early(backlog):
    """A refused `Options.record` (under the run's claim) leaves the status
    alone, and the run releases its claim. The ticket is still in progress
    from the backlog's claim: the backlog takes the claim again, sets the
    ticket ready, then releases."""
    repo, src = backlog
    seen = []

    def record(store, model):
        seen.append(src.claims("1").read().owner)
        raise HiveError("refused")

    opts = work_run.Options(**{**_opts(FakeAgent()).__dict__, "record": record})
    with pytest.raises(HiveError, match="refused"):
        work_backlog.run_next(repo, opts)
    assert len(seen) == 1
    assert src.get("1").status == "ready"
    assert src.claims("1").read() is None


def test_next_gives_back_a_ticket_whose_workflow_is_missing(backlog):
    repo, src = backlog
    opts = work_run.Options(**{**_opts(FakeAgent()).__dict__, "workflow": "nope"})
    with pytest.raises(HiveError, match="no workflow"):
        work_backlog.run_next(repo, opts)
    assert src.get("1").status == "ready"
    assert src.claims("1").read() is None


def test_unclaim_leaves_someone_elses_claim_alone(backlog):
    repo, src = backlog
    claimed = claim_next(src)
    assert claimed is not None
    src.claims("1").release(claimed.claim)
    src.claims("1").acquire("otherhost:1:x", "start", ttl=600)
    work_backlog.unclaim(src, claimed)
    assert src.get("1").status == "in-progress"
    assert src.claims("1").read().owner == "otherhost:1:x"


@pytest.mark.parametrize(
    "argv", [["work", "next"], ["work", "loop", "--max", "2"]], ids=["next", "loop"]
)
def test_next_and_loop_run_headless_unless_interactive(repo, monkeypatch, argv):
    seen = []

    def fake(root, *args, **kw):
        opts = next(a for a in (*args, *kw.values()) if hasattr(a, "headless"))
        seen.append(opts.headless)
        return None if argv[1] == "next" else work_backlog.LoopReport()

    monkeypatch.setattr(work_backlog, "run_next", fake)
    monkeypatch.setattr(work_backlog, "run_loop", fake)
    runner = CycloptsTestRunner()
    plain = runner.invoke(app, argv)
    assert plain.exit_code == 0, plain.output
    assert "Running headless" in plain.output and "--interactive" in plain.output
    asked = runner.invoke(app, [*argv, "--interactive"])
    assert asked.exit_code == 0, asked.output
    assert "Running headless" not in asked.output
    assert seen == [True, False]


# ---------------------------------------------------------------------------
# Picking: agent states, never human or interactive ones
# ---------------------------------------------------------------------------

STATES_BOARD = (
    "defaults: {agent: claude}\n"
    "states:\n"
    "  plan: {mode: interactive, prompt: plan it, next: work}\n"
    "  work: {prompt: do it, next: review}\n"
    "  review: {human: true, moves: [work, done]}\n"
)


@pytest.fixture
def board(repo):
    """Ticket 1 is ready (its start, plan, is interactive); 2 is new."""
    (repo / ".hive" / "workflows" / "sb.yml").write_text(STATES_BOARD)
    src = work_local.LocalTickets(work_local.work_root(repo) / "tickets")
    src.create("Second", "two")
    return repo, src


def _board_opts(agent):
    return work_run.Options(workflow="sb", runners=RUNNERS, launch=agent, headless=True)


def test_next_picks_a_local_ticket_in_an_agent_state(board):
    repo, src = board
    src.set_state("2", "work")
    agent = FakeAgent()
    report = work_backlog.run_next(repo, _board_opts(agent))
    assert report.ticket.id == "2"
    assert [c["step"] for c in agent.calls] == ["work"]
    assert src.get("2").state == "review"
    assert src.get("1").status == "ready"


def test_next_leaves_human_and_interactive_states_alone(board):
    repo, src = board
    src.set_state("2", "review")
    agent = FakeAgent()
    assert work_backlog.run_next(repo, _board_opts(agent)) is None
    assert agent.calls == []
    assert src.claims("1").read() is None and src.claims("2").read() is None


def test_unclaim_restores_the_status_it_found(board):
    repo, src = board
    src.set_state("2", "work", marker="needs-input")
    claimed = claim_next(src, pick=lambda t: t.id == "2")
    assert claimed is not None and claimed.before == "needs-input"
    assert src.get("2").status == "in-progress"
    work_backlog.unclaim(src, claimed)
    assert (src.get("2").status, src.get("2").state) == ("needs-input", "work")
    assert src.claims("2").read() is None


class _RecordingAdmission(work_local.LocalTickets):
    """Notes the Ctrl+C handler when admission starts (a lease wait runs
    there); `on_enter` stands in for a SIGTERM during that wait."""

    seen: list = []
    on_enter = None

    @contextlib.contextmanager
    def admission(self):
        import signal

        self.seen.append(signal.getsignal(signal.SIGINT))
        if self.on_enter:
            self.on_enter()
        with super().admission():
            yield


def test_run_next_waits_for_the_lease_outside_the_ctrl_c_hold(backlog, monkeypatch):
    import signal

    repo, src = backlog
    tickets = _RecordingAdmission(src.folder)
    tickets.seen = []
    monkeypatch.setattr(work_backlog, "ticket_source", lambda name, root, **kw: tickets)
    assert work_backlog.run_next(repo, _opts(FakeAgent())) is not None
    assert tickets.seen == [signal.default_int_handler]


def test_run_next_stopped_during_the_lease_wait_claims_nothing(backlog, monkeypatch):
    repo, src = backlog
    tickets = _RecordingAdmission(src.folder)
    opts = _opts(FakeAgent())
    tickets.on_enter = opts.cancel.set  # SIGTERM while the lease is awaited
    monkeypatch.setattr(work_backlog, "ticket_source", lambda name, root, **kw: tickets)
    assert work_backlog.run_next(repo, opts) is None
    assert src.get("1").status == "ready" and src.claims("1").read() is None


def test_a_stop_during_the_claim_hands_the_ticket_back_before_any_run(backlog):
    repo, src = backlog
    from hive_cli.core.cancel import Cancel

    stop, started = Cancel(), []

    def claim_then_stop(*args, **kw):
        claimed = claim_next(*args, **kw)
        stop.set()  # SIGTERM while GitHub answered
        return claimed

    report = loop(
        src, 1, lambda c, cancel: started.append(c), claim=claim_then_stop, cancel=stop
    )
    assert started == [] and report.interrupted
    assert src.get("1").status == "ready" and src.claims("1").read() is None


def test_next_stopped_during_its_claim_runs_nothing(backlog, monkeypatch):
    repo, src = backlog
    agent, opts = FakeAgent(), None
    real = work_backlog.claim_next

    def claim_then_stop(*args, **kw):
        claimed = real(*args, **kw)
        opts.cancel.set()
        return claimed

    opts = _opts(agent)
    monkeypatch.setattr(work_backlog, "claim_next", claim_then_stop)
    assert work_backlog.run_next(repo, opts) is None
    assert agent.calls == []
    assert src.get("1").status == "ready" and src.claims("1").read() is None
