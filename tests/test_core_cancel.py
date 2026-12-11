"""core.cancel.Cancel: a stop request that runs callbacks once it is set."""

from __future__ import annotations

from hive_cli.core.cancel import Cancel


def test_callbacks_run_on_set_and_only_while_registered():
    cancel, seen = Cancel(), []
    with cancel.on_set(lambda: seen.append("a")):
        pass
    with cancel.on_set(lambda: seen.append("b")):
        assert not cancel.is_set()
        cancel.set()
    assert seen == ["b"]
    assert cancel.is_set() and cancel.wait(0)


def test_registering_after_set_runs_at_once():
    cancel, seen = Cancel(), []
    cancel.set()
    with cancel.on_set(lambda: seen.append("late")):
        assert seen == ["late"]


def test_wait_returns_false_on_timeout():
    assert Cancel().wait(0.01) is False


def test_set_from_inside_a_callback_does_not_deadlock():
    cancel = Cancel()
    with cancel.on_set(cancel.set):
        cancel.set()
    assert cancel.is_set()


def test_a_group_stops_one_step_or_all():
    from hive_cli.core.cancel import CancelGroup

    run = Cancel()
    group = CancelGroup(run)
    with group.step("p/a") as a, group.step("p/b") as b:
        assert group.running() == ["p/a", "p/b"]
        assert group.stop("p/b") and b.is_set() and not a.is_set()
        assert not group.stop("p/c")
        run.set()
        assert a.is_set()
    assert group.running() == []
    with group.step("late") as late:
        assert late.is_set()  # the run was stopped already
