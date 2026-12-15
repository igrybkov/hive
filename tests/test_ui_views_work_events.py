"""ui/views/work_events.py: one plain line per run event."""

from __future__ import annotations

import time

import pytest

from hive_cli.ui.views import work_events as view
from hive_cli.work.events import WorkEvent

T = "local:7"
AT = time.mktime((2026, 12, 14, 12, 1, 5, 0, 0, -1))
STEP = {"state": "development", "step": "implement", "workflow": "dev"}


def line(kind, **kw):
    return view.line(WorkEvent(T, kind, at=AT, **kw))


@pytest.mark.parametrize(
    ("kind", "kw", "body"),
    [
        ("step_started", STEP, "▶ development/implement started"),
        (
            "step_finished",
            {**STEP, "outcome": "pass", "round": 1, "attempt": 1, "cost_usd": 0.42},
            "✓ development/implement pass (round 1, attempt 1, $0.42)",
        ),
        (
            "step_finished",
            {**STEP, "outcome": "fail", "round": 2, "attempt": 1},
            "✗ development/implement fail (round 2, attempt 1)",
        ),
        (
            "step_finished",
            {**STEP, "outcome": "error", "round": 1, "attempt": 3, "text": "timeout"},
            "! development/implement error: timeout (round 1, attempt 3)",
        ),
        (
            "question",
            {**STEP, "text": "Which DB?", "options": ("pg", "sqlite")},
            "? development/implement asks: Which DB? [pg | sqlite] — "
            'hive work answer local:7 "<answer>"',
        ),
        (
            "decision",
            {"step": "review", "finding": "F2", "text": "[major] src/x.py: body"},
            "◆ review finding F2 needs a decision: [major] src/x.py: body",
        ),
        ("pr_ready", {"step": "ready"}, "⇪ PR ready (ready)"),
        (
            "exhausted",
            {"step": "verify", "text": "failed 3 rounds"},
            "⟳ loop exhausted: verify (failed 3 rounds)",
        ),
        (
            "exhausted",
            {"state": "needs-human", "text": "cycle cap reached"},
            "⟳ loop exhausted: needs-human (cycle cap reached)",
        ),
        (
            "state_changed",
            {"state": "code-review", "status": "development", "text": "by agent"},
            "→ state development → code-review (by agent)",
        ),
        (
            "run_ended",
            {"state": "code-review", "status": "needs-human", "text": "why"},
            "■ run stopped: needs-human in code-review: why",
        ),
        ("run_ended", {"status": "done"}, "■ run stopped: done"),
    ],
)
def test_one_line_per_kind(kind, kw, body):
    assert line(kind, **kw) == f"12:01:05 {T} {body}\n"


def test_newlines_are_collapsed():
    got = line("question", step="a", text="one\ntwo\n\nthree")
    assert "\n" not in got.rstrip("\n")
    assert "one two three" in got


def test_lines_are_cut_to_300_characters():
    got = line("question", step="a", text="x" * 1000)
    assert len(got.rstrip("\n")) == view.LINE_MAX
    assert got.rstrip("\n").endswith("…")
