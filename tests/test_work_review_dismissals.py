"""Which review threads count as a person's dismissal (work/review.py): the
pure rule behind the forge store's dismissals. No I/O."""

from __future__ import annotations

from dataclasses import replace

from hive_cli.work import comments, review
from hive_cli.work.artifacts import Finding
from hive_cli.work.ports import ReviewThread, ThreadComment

KEY = ("verify/review", 2, 1)
F1 = Finding(id="F1", path="a.py", severity="major", body="bad")
MARK = {("verify/review", 2, 1, "F1")}


def _root(**kw) -> ThreadComment:
    body = review.finding_comment(KEY, F1)
    return ThreadComment("C1", "octo", body, "", True, False, **kw)


def _thread(*comments_, resolved=True, by="alice", tid="T1") -> ReviewThread:
    writes = by in ("alice", "octo")
    return ReviewThread(tid, "a.py", 1, resolved, False, comments_, by, writes)


def _dismissed_reply() -> ThreadComment:
    body = review.dismissed_body(KEY, "F1", "not ours")
    return ThreadComment("C2", "hive-app", body, "", True, False)


def test_a_finding_thread_a_person_resolved_counts():
    assert review.forge_dismissals([_thread(_root())]) == MARK


def test_a_writers_reply_before_the_resolve_does_not_matter():
    reply = ThreadComment("C2", "alice", "not a bug", "", False, True)
    assert review.forge_dismissals([_thread(_root(), reply)]) == MARK


def test_a_thread_hive_retired_does_not_count():
    """Token mode: hive's resolve has the user's own login; the minimized
    root tells it from a click."""
    assert review.forge_dismissals([_thread(_root(minimized=True), by="octo")]) == set()


def test_a_bots_resolve_counts_only_with_hives_dismissed_reply():
    assert review.forge_dismissals([_thread(_root(), by="")]) == set()
    dismissed = _thread(_root(), _dismissed_reply(), by="")
    assert review.forge_dismissals([dismissed]) == MARK


def test_a_reader_who_resolves_dismisses_nothing():
    """A pull request's author may resolve threads without write access."""
    assert review.forge_dismissals([_thread(_root(), by="mallory")]) == set()
    earlier = _thread(_root(), _dismissed_reply(), by="mallory")
    assert review.forge_dismissals([earlier]) == set()


def test_a_minimized_dismissed_reply_was_undone():
    undone = replace(_dismissed_reply(), minimized=True)
    assert review.forge_dismissals([_thread(_root(), undone, by="")]) == set()


def test_a_dismissed_marker_someone_else_wrote_does_not_count():
    body = review.dismissed_body(KEY, "F1", "")
    forged = ThreadComment("C2", "mallory", body, "", False, False)
    assert review.forge_dismissals([_thread(_root(), forged, by="")]) == set()


def test_unresolved_and_peoples_own_threads_do_not_count():
    own = ThreadComment("C3", "alice", "rename it", "", False, True)
    forged = ThreadComment("C4", "alice", _root().body, "", False, True)
    threads = [
        _thread(_root(), resolved=False, by=""),
        _thread(own),
        _thread(forged),
        _thread(),
    ]
    assert review.forge_dismissals(threads) == set()


def test_finding_threads_match_the_key_and_the_id():
    other = Finding(id="F2", path="a.py", severity="major", body="bad")
    second = ThreadComment(
        "C5", "octo", review.finding_comment(KEY, other), "", True, False
    )
    threads = [_thread(_root()), _thread(second, tid="T2")]
    assert [t.id for t in review.finding_threads(threads, KEY, "F1")] == ["T1"]
    assert [t.id for t in review.finding_threads(threads, KEY, "F2")] == ["T2"]
    assert review.finding_threads(threads, ("verify/review", 1, 1), "F1") == []


def test_dismissed_body_carries_the_marker_and_the_reason():
    body = review.dismissed_body(KEY, "F1", "not ours")
    data = {"key": ["verify/review", 2, 1], "id": "F1"}
    assert comments.read_marker(body) == ("dismissed", data)
    assert "Dismissed with `hive work dismiss`: not ours" in body
    assert "Dismissed with `hive work dismiss`.\n" in review.dismissed_body(
        KEY, "F1", " "
    )


def test_the_fixer_never_reads_a_dismissal_that_was_undone():
    """After an undismiss the thread is open again, hive's reply still in it."""
    thread = _thread(_root(), _dismissed_reply(), resolved=False, by="")
    (got,) = review.thread_vars([thread])
    assert "bad" in got.text and "hive work dismiss" not in got.text
