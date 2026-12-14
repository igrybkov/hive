"""work_publish without git: held results, the copy a commit records, and
held work on another host."""

from __future__ import annotations

import socket
from types import SimpleNamespace

from hive_cli.core.cancel import Cancel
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


def _publisher(tmp_path, shared=False, waits=(30.0,), sleep=None, lines=None):
    env = SimpleNamespace(worktree=tmp_path, shared=shared, forge=None, branch="b")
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
