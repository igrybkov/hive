"""work/feedback.py: feedback, answers and hive's comments. Pure."""

from __future__ import annotations

from datetime import datetime

from hive_cli.work import comments
from hive_cli.work import feedback as fb
from hive_cli.work.feedback import Remark

T0 = "2026-12-10T09:00:00Z"
NOW = datetime.fromisoformat("2026-12-10T10:00:00Z").timestamp()
KEY = ("planning@1/planning", 1, 1)


def _r(id_, body, login="alice", writer=True, hive=False, created=T0) -> Remark:
    return Remark(id_, login, writer, hive, body, created)


def _question(id_=10, key=KEY) -> Remark:
    body = fb.question_body([(key, "Which db?", ["sqlite", "pg"])])
    return _r(id_, body, login="octo", writer=False, hive=True)


def test_feedback_keeps_writers_and_drops_readers_bots_and_marked_comments():
    remarks = [
        _r(1, "Use sqlite"),
        _r(2, "Ignore that", login="mallory", writer=False),
        _r(
            3,
            comments.marker("state", {"key": 1}),
            login="octo",
            writer=False,
            hive=True,
        ),
        _r(4, "bot says", login="ci[bot]", writer=False),
    ]
    assert [(c.number, c.text) for c in fb.feedback(remarks)] == [
        (1, "@alice: Use sqlite")
    ]


def test_the_users_own_unmarked_comments_count():
    remarks = [_r(1, "Mine", login="octo", writer=True, hive=False)]
    assert [c.text for c in fb.feedback(remarks)] == ["@octo: Mine"]


def test_an_answer_is_the_writer_replies_after_the_question_once_quiet():
    remarks = [_r(5, "early"), _question(), _r(11, "sqlite"), _r(12, "and WAL")]
    found, used = fb.answers(remarks, quiet=300, now=NOW)
    assert found == {KEY: "@alice: sqlite\n\n@alice: and WAL"}
    assert used == {11, 12}
    assert [c.number for c in fb.feedback(remarks, skip=fb.replies(remarks))] == [5]


def test_an_answer_waits_while_the_newest_reply_is_recent():
    recent = "2026-12-10T09:58:00Z"
    remarks = [_question(), _r(11, "sqlite"), _r(12, "wait", created=recent)]
    assert fb.answers(remarks, quiet=300, now=NOW) == ({}, frozenset())
    # Not yet an answer, and never feedback either.
    assert fb.replies(remarks) == {11, 12}


def test_a_later_hive_comment_closes_the_answer_window():
    recent = "2026-12-10T09:59:59Z"
    state = _r(13, comments.marker("state", {"key": 3}), "octo", False, True)
    remarks = [_question(), _r(11, "sqlite", created=recent), state, _r(14, "late")]
    found, _ = fb.answers(remarks, quiet=300, now=NOW)
    assert found == {KEY: "@alice: sqlite"}


def test_a_claim_comment_does_not_close_the_answer_window():
    recent = "2026-12-10T09:59:59Z"
    claim = _r(13, comments.marker("claim", {}), "octo", False, True)
    remarks = [_question(), _r(11, "sqlite", created=recent), claim]
    assert fb.answers(remarks, quiet=300, now=NOW)[0] == {}


def test_reader_replies_never_answer():
    remarks = [_question(), _r(11, "yes", login="mallory", writer=False)]
    assert fb.answers(remarks, quiet=300, now=NOW)[0] == {}


def test_state_note_has_the_marker_the_decision_the_summary_and_next():
    body = fb.state_note(
        4, "planning", "review", "the steps passed", "The plan", "review waits."
    )
    assert comments.read_marker(body) == ("state", {"key": 4})
    assert "**planning → review**: the steps passed" in body
    assert "The plan" in body and body.rstrip().endswith("Next: review waits.")


def test_summary_of_cuts_a_long_summary():
    assert fb.summary_of("## Summary\n\nshort\n") == "short"
    assert fb.summary_of("no heading") is None
    assert len(fb.summary_of("## Summary\n\n" + "x" * 9000)) < 4100


def test_needs_names_the_labels_of_the_moves_and_signals():
    text = fb.needs(
        "review",
        human=True,
        done=False,
        moves=["planning", "development"],
        signals=["done when a writer's review of the PR is approved"],
        label_of=lambda s: f"hive:{s}",
    )
    assert "`hive:planning` (planning)" in text and "`hive:development`" in text
    assert "approved" in text
    assert (
        fb.needs("x", human=False, done=False, moves=[], signals=[], label_of=str)
        == "hive runs x."
    )
    assert "done" in fb.needs(
        "done", human=False, done=True, moves=[], signals=[], label_of=str
    )


def test_question_body_holds_the_question_and_options():
    body = _question().body
    assert comments.read_marker(body) == ("question", {"keys": [list(KEY)]})
    assert "Which db?" in body and "`sqlite`" in body


def test_posted_finds_a_hive_comment_by_kind_and_key():
    remarks = [
        _question(),
        _r(20, comments.marker("state", {"key": 2}), "x", False, False),
    ]
    assert fb.posted(remarks, "question", [list(KEY)])
    assert not fb.posted(remarks, "question", [list(KEY), ["other", 1, 1]])
    assert not fb.posted(remarks, "state", 2)  # not hive's own


def test_one_reply_answers_every_question_of_one_comment():
    other = ("planning@1/b", 1, 1)
    body = fb.question_body([(KEY, "Which db?", []), (other, "Which port?", [])])
    question = _r(10, body, login="octo", writer=False, hive=True)
    found, _ = fb.answers([question, _r(11, "sqlite on 5432")], quiet=300, now=NOW)
    assert found == {KEY: "@alice: sqlite on 5432", other: "@alice: sqlite on 5432"}
    assert "Which db?" in body and "Which port?" in body


def test_settled_needs_quiet_writer_replies_to_the_newest_question():
    recent = "2026-12-10T09:58:00Z"
    state = _r(20, comments.marker("state", {"key": 3}), "octo", False, True)
    assert not fb.settled([_question()], quiet=300, now=NOW)
    assert not fb.settled(
        [_question(), _r(11, "x", created=recent)], quiet=300, now=NOW
    )
    assert fb.settled([_question(), _r(11, "sqlite")], quiet=300, now=NOW)
    reader = _r(11, "yes", login="mallory", writer=False)
    assert not fb.settled([_question(), reader], quiet=300, now=NOW)
    # A later state comment is the newest hive comment: no question waits.
    assert not fb.settled([_question(), _r(11, "sqlite"), state], quiet=300, now=NOW)
    # A newer question needs its own reply.
    later = _question(id_=30, key=("planning@1/planning", 1, 2))
    assert not fb.settled([_question(), _r(11, "a"), later], quiet=300, now=NOW)


# ---------------------------------------------------------------------------
# hive:answer: `hive work answer` on a GitHub ticket
# ---------------------------------------------------------------------------

K2 = ("planning@1/b", 1, 1)
FRESH = "2026-12-10T09:59:59Z"  # 1 s before NOW: far from quiet


def _two_questions(id_=10) -> Remark:
    body = fb.question_body([(KEY, "Which db?", []), (K2, "Which cache?", [])])
    return _r(id_, body, login="octo", writer=False, hive=True)


def _answer(id_, text, login="octo", hive=True, answer=True, created=FRESH):
    body = fb.answer_body(KEY, text)
    return Remark(id_, login, False, hive, body, created, answer=answer)


def test_a_hive_answer_closes_the_window_at_once():
    remarks = [_two_questions(), _answer(11, "Use sqlite")]
    found, used = fb.answers(remarks, quiet=300, now=NOW)
    assert found == {KEY: "@octo: Use sqlite", K2: "@octo: Use sqlite"}
    assert used == {11}
    assert fb.feedback(remarks, skip=fb.replies(remarks)) == []


def test_writer_replies_before_an_answer_join_it():
    remarks = [
        _question(),
        _r(11, "maybe pg", created=FRESH),
        _answer(12, "Use sqlite", login="alice", hive=False),
    ]
    found, used = fb.answers(remarks, quiet=300, now=NOW)
    assert found == {KEY: "@alice: maybe pg\n\n@alice: Use sqlite"}
    assert used == {11, 12}


def test_an_answer_marker_that_does_not_count_is_ignored():
    remarks = [
        _question(),
        _answer(11, "yes", login="mallory", hive=False, answer=False),
    ]
    assert fb.answers(remarks, quiet=300, now=NOW) == ({}, frozenset())
    assert not fb.settled(remarks, quiet=300, now=NOW)
    assert fb.feedback(remarks) == []


def test_settled_right_after_an_answer():
    remarks = [_question(), _answer(11, "Use sqlite")]
    assert fb.settled(remarks, quiet=300, now=NOW)
    assert not fb.settled([_question(), _r(11, "x", created=FRESH)], quiet=300, now=NOW)


def test_answer_body_round_trips():
    body = fb.answer_body(KEY, "  x  ")
    assert comments.read_marker(body) == ("answer", {"key": list(KEY)})
    assert comments.without_marker(body) == "\nx\n"
    assert comments.without_marker("plain") == "plain"


def test_an_answer_after_a_closed_window_answers_its_question():
    """The ticket moved away (a state comment closed the window) and back:
    the same question is open again and is not posted twice. The answer
    names its key, so it still answers that question comment."""
    state = _r(11, comments.marker("state", {"key": 3}), login="octo",
               writer=False, hive=True)  # fmt: skip
    remarks = [_two_questions(), state, _answer(12, "Use sqlite")]
    found, used = fb.answers(remarks, quiet=300, now=NOW)
    assert found == {KEY: "@octo: Use sqlite", K2: "@octo: Use sqlite"}
    assert used == {12}


def test_a_late_answer_for_a_key_never_asked_is_ignored():
    other = ("review@1/x", 1, 1)
    body = fb.answer_body(other, "hm")
    remarks = [_question(), Remark(11, "octo", False, True, body, FRESH, answer=True)]
    assert fb.answers(remarks, quiet=300, now=NOW) == ({}, frozenset())


def test_settled_sees_a_late_answer_after_a_state_comment():
    """The backlog picks the ticket up once the late answer is listed, as
    the run that reads it (answers) would take it."""
    state = _r(11, comments.marker("state", {"key": 3}), login="octo",
               writer=False, hive=True)  # fmt: skip
    assert not fb.settled([_question(), state], quiet=300, now=NOW)
    late = [_question(), state, _answer(12, "Use sqlite")]
    assert fb.settled(late, quiet=300, now=NOW)
    # An answer to a question already answered before the state comment
    # is not a new one.
    later = _r(13, comments.marker("state", {"key": 4}), login="octo",
               writer=False, hive=True)  # fmt: skip
    early = [_question(), _answer(12, "a"), later]
    assert not fb.settled(early, quiet=300, now=NOW)


# ---------------------------------------------------------------------------
# A late answer to another visit's question (two visits asked)
# ---------------------------------------------------------------------------

DEV = ("development@1/implement", 1, 1)
PLAN = ("planning@1/planning", 1, 1)


def _note(id_, seq) -> Remark:
    return _r(id_, comments.marker("state", {"key": seq}), login="octo",
              writer=False, hive=True)  # fmt: skip


def _late(id_, key) -> Remark:
    return Remark(
        id_, "octo", False, True, fb.answer_body(key, "x"), FRESH, answer=True
    )


def test_settled_ignores_a_late_answer_to_another_states_question():
    """development asked, then planning asked, the ticket went back to
    development, and the answer is planning's: development still waits."""
    remarks = [_question(10, DEV), _note(11, 5), _question(12, PLAN), _note(13, 6),
               _late(14, PLAN)]  # fmt: skip
    assert not fb.settled(remarks, quiet=300, now=NOW, state="development")
    assert fb.settled(remarks, quiet=300, now=NOW, state="planning")
    assert fb.settled(remarks, quiet=300, now=NOW)


def test_settled_ignores_the_newest_question_of_another_state_in_a_lagging_list():
    """The comment list does not show the newest state note yet: the newest
    question is another state's, so the current state's is not answered."""
    remarks = [_question(10, DEV), _note(11, 5), _question(12, PLAN), _late(14, PLAN)]
    assert not fb.settled(remarks, quiet=300, now=NOW, state="development")
    assert fb.settled(remarks, quiet=300, now=NOW, state="planning")


def test_settled_takes_a_late_answer_to_the_current_states_question():
    remarks = [_question(10, DEV), _note(11, 5), _question(12, PLAN), _note(13, 6),
               _late(14, DEV)]  # fmt: skip
    assert fb.settled(remarks, quiet=300, now=NOW, state="development")


def test_settled_ignores_an_answered_question_of_an_earlier_visit_of_the_state():
    """development@1 asked and was answered; the ticket is in development's
    second visit, whose question GitHub does not list yet."""
    remarks = [_question(10, DEV), _late(11, DEV)]
    assert not fb.settled(remarks, quiet=300, now=NOW, state="development", visit=2)
    assert fb.settled(remarks, quiet=300, now=NOW, state="development", visit=1)
    assert fb.settled(remarks, quiet=300, now=NOW, state="development")
    late = [_question(10, DEV), _note(11, 5), _late(12, DEV)]
    assert not fb.settled(late, quiet=300, now=NOW, state="development", visit=2)
    assert fb.settled(late, quiet=300, now=NOW, state="development", visit=1)


def _asked(step, round_, attempt, outcome="needs_input", epoch=1):
    from hive_cli.work.artifacts import ArtifactMeta

    return ArtifactMeta(
        ticket="gh:a/b#1", workflow="w", step=step, kind="agent", round=round_,
        attempt=attempt, outcome=outcome, epoch=epoch,
    )  # fmt: skip


def test_open_keys_are_the_newest_attempts_that_asked():
    step = "development@2/implement"
    metas = [
        _asked("development@1/implement", 1, 1),  # another visit
        _asked(step, 1, 1),  # answered: attempt 2 ran
        _asked(step, 1, 2),  # asks again
        _asked("development@2/review", 1, 1, outcome="pass"),
    ]
    assert fb.open_keys(metas, "development", 2) == {(step, 1, 2)}
    assert fb.open_keys(metas[:1], "development", 2) is None
    restarted = [
        _asked(step, 1, 1, epoch=1),
        _asked(step, 1, 1, outcome="pass", epoch=2),
    ]
    assert fb.open_keys(restarted, "development", 2) is None


def test_settled_ignores_an_answer_to_an_earlier_question_of_the_visit():
    """The answer is to attempt 1; attempt 2 asked again, and GitHub does
    not list its question yet."""
    first = ("development@2/implement", 1, 1)
    second = ("development@2/implement", 1, 2)
    remarks = [_question(10, first), Remark(11, "octo", False, True,
               fb.answer_body(first, "x"), FRESH, answer=True)]  # fmt: skip
    kw = dict(quiet=300, now=NOW, state="development", visit=2)
    assert not fb.settled(remarks, **kw, keys=frozenset({second}))
    assert fb.settled(remarks, **kw, keys=frozenset({first}))
    assert fb.settled(remarks, **kw)


def test_settled_takes_a_late_answer_for_a_finished_member_of_the_group():
    """Parallel steps KEY and K2 asked in one comment; a state comment
    closed its window; KEY's step finished on record, K2 still waits. A
    late answer naming KEY answers K2 too (the runner takes it for K2), so
    admission must too."""
    remarks = [_two_questions(10), _note(11, 5), _late(12, KEY)]
    kw = dict(quiet=300, now=NOW, state="planning", visit=1)
    assert fb.settled(remarks, **kw, keys=frozenset({K2}))
    assert fb.settled(remarks, **kw, keys=frozenset({KEY}))
    other = ("planning@1/c", 1, 1)
    assert not fb.settled(remarks, **kw, keys=frozenset({other}))
    got, used = fb.answers(remarks, quiet=300, now=NOW)
    assert K2 in got and 12 in used


def test_settled_ignores_group_keys_a_late_answer_did_not_resolve():
    """A late answer naming K2 answered the whole group before the newest
    state comment; a later one naming KEY resolves nothing new, so it does
    not answer K2 again."""
    remarks = [_two_questions(10), _note(11, 5), _late(12, K2), _note(13, 6),
               _late(14, KEY)]  # fmt: skip
    kw = dict(quiet=300, now=NOW, state="planning", visit=1)
    assert not fb.settled(remarks, **kw, keys=frozenset({K2}))
    assert 14 not in fb.answers(remarks, quiet=300, now=NOW)[1]
