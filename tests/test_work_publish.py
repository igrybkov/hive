"""work_publish without git: held results, the copy a commit records, and
held work on another host."""

from __future__ import annotations

import socket
from types import SimpleNamespace

from hive_cli.core.cancel import Cancel
from hive_cli.core.errors import HiveError
from hive_cli.services import work_commits, work_publish, work_restart
from hive_cli.services.work_local import LocalStore
from hive_cli.work.artifacts import COMMIT, STOPPED, Artifact, ArtifactMeta


def _art(step="implement", attempt=1, outcome="pass", **kw) -> Artifact:
    meta = ArtifactMeta(
        ticket="local:1", workflow="w", step=step, kind="agent",
        round=1, attempt=attempt, outcome=outcome, **kw,
    )  # fmt: skip
    return Artifact(meta=meta, body=f"## Summary\n\ndid {step}\n")


def _held(step="implement", attempt=1, **kw) -> Artifact:
    item = _art(step, attempt, "error", error_kind=COMMIT, kept_outcome="pass", **kw)
    item.body += "\n## Commit failed\n\n```\ngpg failed\n```\n"
    return item


class _Beat:
    def check(self) -> None:
        pass


def _publisher(
    tmp_path, shared=False, waits=(30.0,), sleep=None, lines=None, forge=None
):
    env = SimpleNamespace(worktree=tmp_path, shared=shared, forge=forge, branch="b")
    return work_publish.Publisher(
        env, LocalStore(tmp_path / "run"), _Beat(), None,
        sleep=sleep or (lambda s: None), cancel=Cancel(),
        progress=(lines if lines is not None else []).append, waits=waits,
    )  # fmt: skip


def test_held_back_takes_the_newest_attempt_per_step():
    later = _art(attempt=2, cost_usd=None)
    assert work_publish.held_back([_held(), later]) == []
    other = _held("review")
    assert work_publish.held_back([_held(), later, other]) == [other]


def test_recover_refuses_held_work_from_another_host(tmp_path, monkeypatch):
    def never(*a):
        raise AssertionError("committed on the wrong host")

    monkeypatch.setattr(work_commits, "commit_changes", never)
    p = _publisher(tmp_path, shared=True)
    p.store.put(_held("verify/fix", host="elsewhere"))
    nxt = work_publish.recover(p)
    assert nxt is not None and nxt.finished == "needs-human"
    assert "on elsewhere" in nxt.reason and "--from verify" in nxt.reason


def test_recover_commits_and_records_the_kept_result(tmp_path, monkeypatch):
    messages: list[str] = []
    monkeypatch.setattr(
        work_commits, "commit_changes", lambda wt, msg: messages.append(msg)
    )
    monkeypatch.setattr(work_restart, "tree_stamp", lambda wt: "tree-2")
    p = _publisher(tmp_path)
    p.store.put(_held(host=socket.gethostname(), cost_usd=0.5, session_id="s"))
    assert work_publish.recover(p) is None
    assert messages == ["implement: did implement"]
    (copy,) = [a for a in p.store.all() if a.meta.attempt == 2]
    m = copy.meta
    assert (m.outcome, m.error_kind, m.kept_outcome, m.cost_usd) == (
        "pass", None, None, None,
    )  # fmt: skip
    assert (m.tree, m.session_id) == ("tree-2", "s")
    assert "Commit failed" not in copy.body
    assert "attempt 1's commit had failed" in copy.body


def test_kept_copy_drops_cost_and_commit_section():
    item = _held(cost_usd=1.25, premium_requests=2.0, tokens={"in": 5})
    copy = work_publish._kept(item, "t")
    assert (copy.meta.attempt, copy.meta.cost_usd, copy.meta.tokens) == (2, None, {})
    assert copy.meta.premium_requests is None
    assert copy.body.startswith("## Summary\n\ndid implement\n")


def test_a_stopped_sibling_still_stops_the_run_after_the_commit_retry(
    tmp_path, monkeypatch
):
    tries = iter(["1Password: agent returned an error", None])
    monkeypatch.setattr(work_commits, "commit_changes", lambda wt, msg: next(tries))
    monkeypatch.setattr(work_restart, "tree_stamp", lambda wt: "t")
    p = _publisher(tmp_path)
    marks = work_publish.Marks(1, {})
    stopped = _art("b", outcome="error", error_kind=STOPPED)
    nxt = work_publish.publish(p, [(_art("a"), None), (stopped, None)], marks)
    assert nxt is not None and nxt.reason == work_publish.STOPPED_REASON
    assert nxt.finished is None
    assert [a.meta.outcome for a in p.store.all() if a.meta.step == "a"] == [
        "error",
        "pass",
    ]


def test_an_errored_agent_is_held_and_gets_its_error_back(tmp_path, monkeypatch):
    tries = iter(["gpg failed", None])
    monkeypatch.setattr(work_commits, "commit_changes", lambda wt, msg: next(tries))
    monkeypatch.setattr(work_restart, "tree_stamp", lambda wt: "t")
    sleeps: list[float] = []
    p = _publisher(tmp_path, sleep=sleeps.append)
    crashed = _art("a", outcome="error", error_kind="timeout")
    nxt = work_publish.publish(p, [(crashed, None)], work_publish.Marks(1, {}))
    assert nxt is None and sleeps == [30.0]
    metas = sorted((a.meta for a in p.store.all()), key=lambda m: m.attempt)
    assert [(m.outcome, m.error_kind) for m in metas] == [
        ("error", COMMIT),
        ("error", "timeout"),
    ]


def test_a_restart_drops_a_held_result(tmp_path):
    """`--from` starts over: a held result the restart dropped is not
    committed by a later run (nor refused on another host)."""
    import yaml

    from hive_cli.work.models import Workflow

    model = Workflow.model_validate(
        yaml.safe_load("steps:\n  - {name: implement, prompt: x}\n")
    )
    held = _held(host="elsewhere")
    assert work_publish.held_back([held], model) == [held]
    restart = ArtifactMeta(
        ticket="local:1", workflow="w", step="@restart", kind="restart",
        round=1, attempt=1, outcome="pass", epoch=2, restart_from="implement",
    )  # fmt: skip
    assert work_publish.held_back([held, Artifact(meta=restart)], model) == []


# ---------------------------------------------------------------------------
# A push that fails after the commit (shared stores)
# ---------------------------------------------------------------------------

DENIED = HiveError("could not push b to origin: denied")


class _Forge:
    """push() takes the next outcome: None works, an exception is raised.
    Once the outcomes run out, the last one repeats."""

    def __init__(self, *outcomes):
        self.outcomes = list(outcomes) or [None]
        self.calls: list[tuple] = []

    def push(self, worktree, branch) -> None:
        self.calls.append((worktree, branch))
        outcome = self.outcomes.pop(0) if len(self.outcomes) > 1 else self.outcomes[0]
        if outcome is not None:
            raise outcome


def test_commit_retry_progress_shows_gits_error(tmp_path, monkeypatch):
    real = (
        "ruff (legacy alias)....Passed\nruff format....Passed\n"
        "error: 1Password: agent returned an error\n\n"
        "fatal: failed to write commit object\n"
    )
    tries = iter([real, None])
    monkeypatch.setattr(work_commits, "commit_changes", lambda wt, msg: next(tries))
    monkeypatch.setattr(work_restart, "tree_stamp", lambda wt: "t")
    lines: list[str] = []
    p = _publisher(tmp_path, lines=lines)
    assert (
        work_publish.publish(p, [(_art("a"), None)], work_publish.Marks(1, {})) is None
    )
    assert (
        "  commit failed (1Password: agent returned an error / failed to write "
        "commit object); trying again in 30s"
    ) in lines


def _no_commit(monkeypatch):
    monkeypatch.setattr(work_commits, "commit_changes", lambda wt, msg: None)
    monkeypatch.setattr(work_restart, "tree_stamp", lambda wt: "t")


def test_a_failed_push_holds_the_results_and_retries_the_push(tmp_path, monkeypatch):
    _no_commit(monkeypatch)
    forge = _Forge(DENIED, None)
    sleeps: list[float] = []
    lines: list[str] = []
    p = _publisher(tmp_path, shared=True, sleep=sleeps.append, forge=forge, lines=lines)
    nxt = work_publish.publish(p, [(_art("a"), None)], work_publish.Marks(1, {}))
    assert nxt is None and sleeps == [30.0]
    assert any(line.startswith("  push failed (") for line in lines)
    first, second = sorted(p.store.all(), key=lambda a: a.meta.attempt)
    assert (first.meta.outcome, first.meta.error_kind) == ("error", COMMIT)
    assert first.meta.kept_outcome == "pass"
    assert "push failed" in first.body
    assert first.meta.host == socket.gethostname()
    assert (second.meta.outcome, second.meta.error_kind) == ("pass", None)
    assert len(forge.calls) == 2


def test_a_push_that_keeps_failing_ends_the_run_for_a_person(tmp_path, monkeypatch):
    _no_commit(monkeypatch)
    p = _publisher(tmp_path, shared=True, forge=_Forge(DENIED))
    nxt = work_publish.publish(p, [(_art("a"), None)], work_publish.Marks(1, {}))
    assert nxt is not None and nxt.finished == "needs-human"
    assert "could not push it" in nxt.reason
    assert work_publish.held_back(p.store.all())


def test_recover_pushes_work_that_is_committed_already(tmp_path, monkeypatch):
    _no_commit(monkeypatch)
    forge = _Forge(None)
    p = _publisher(tmp_path, shared=True, forge=forge)
    p.store.put(_held(host=socket.gethostname()))
    assert work_publish.recover(p) is None
    assert len(forge.calls) == 1
    assert [a.meta.attempt for a in p.store.all()] == [1, 2]


def test_recover_with_a_failing_push_needs_a_person(tmp_path, monkeypatch):
    _no_commit(monkeypatch)
    p = _publisher(tmp_path, shared=True, forge=_Forge(DENIED))
    p.store.put(_held(host=socket.gethostname()))
    nxt = work_publish.recover(p)
    assert nxt is not None and nxt.finished == "needs-human"
    assert "could not push it" in nxt.reason
    assert [a.meta.attempt for a in p.store.all()] == [1]


def test_recover_takes_held_work_of_this_mac_before_a_rename(
    tmp_path, monkeypatch, renamed_mac
):
    """Ticket local:27: the artifact names the Mac by its old gethostname()."""
    _no_commit(monkeypatch)
    p = _publisher(tmp_path, shared=True, forge=_Forge(None))
    p.store.put(_held(host="mac.local"))
    assert work_publish.recover(p) is None


def test_a_shared_store_stamps_the_macs_stable_name(tmp_path, monkeypatch, renamed_mac):
    _no_commit(monkeypatch)
    p = _publisher(tmp_path, shared=True, forge=_Forge(DENIED, None))
    work_publish.publish(p, [(_art("a"), None)], work_publish.Marks(1, {}))
    assert {a.meta.host for a in p.store.all()} == {"mac"}
