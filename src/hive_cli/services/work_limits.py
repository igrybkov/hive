"""Usage and rate limits in a `hive work` run: which steps may start now, and
when waiting for a limit's reset is past the cap.

A usage or rate limit belongs to the account, so one with a reset time pauses
every step of that agent until the reset (`engine.agent_pauses`). With no
reset time the two differ. A rate limit clears soon: it is an error, with
error retries and engine.BACKOFF. A usage limit does not use error retries:
it has engine.LIMIT_GUESSES guessed waits, each engine.LIMIT_WAIT or the wait
cap / LIMIT_GUESSES, whichever is shorter (`backoff`).
"""

from __future__ import annotations

from datetime import UTC, datetime

from ..config import get_settings
from ..work import engine
from ..work.common import parse_duration
from . import work_steps


def _agent_of(env, run) -> str | None:
    if run.kind not in ("agent", "fix"):
        return None
    return work_steps.step_vars(env, run)["agent"]


def runnable(env, runs, found, now: float) -> tuple[list, float | None]:
    """The runs whose agent is not paused, and how long to wait when none is."""
    pauses = engine.agent_pauses([a.meta for a in found], now)
    ready = [r for r in runs if pauses.get(_agent_of(env, r) or "", 0.0) <= now]
    if ready:
        return ready, None
    return [], min(pauses[_agent_of(env, r)] for r in runs) - now


def at(now: float, wait: float) -> str:
    """When a wait ends, for people."""
    return datetime.fromtimestamp(now + wait, UTC).strftime("%Y-%m-%d %H:%M UTC")


def max_wait(limit: float | None) -> float:
    """The cap on a wait: `limit`, else work.usage_limit_max_wait."""
    if limit is not None:
        return limit
    return parse_duration(get_settings().work.checked().usage_limit_max_wait)


def past_cap(wait: float, now: float, limit: float | None) -> engine.Next | None:
    """A needs-human stop when the reset is past the cap; None to wait."""
    if wait <= max_wait(limit):
        return None
    return engine.Next(
        finished="needs-human",
        reason=f"usage or rate limit resets at {at(now, wait)}, past the wait cap",
    )


def wait_for_limit(wait: float, beat, opts, sleep) -> engine.Next | None:
    """Sleep until a usage or rate limit resets, keeping the claim alive; a
    reset past the cap stops the run for a human instead. `sleep(opts, seconds)`
    is the run's own sleep (it wakes on a stop)."""
    stop = past_cap(wait, opts.clock(), opts.max_limit_wait)
    if stop is None:
        opts.progress(f"usage or rate limit: waiting until {at(opts.clock(), wait)}")
        with beat:
            sleep(opts, wait)
    return stop


def backoff(runs, found, opts) -> float:
    """engine.backoff for a batch. A usage limit that named no reset time
    waits engine.LIMIT_WAIT, or the cap spread over engine.LIMIT_GUESSES when
    that is shorter, so a step's guessed waits never add up past the cap; it
    says so. The cap is read only then: a bad `work:` config never fails a
    run without a limit."""
    pairs = [(r.path, r.round) for r in runs]
    metas = [a.meta for a in found]
    if not engine.unknown_limit(pairs, metas):
        return engine.backoff(pairs, metas)
    share = max_wait(opts.max_limit_wait) / engine.LIMIT_GUESSES
    guess = min(engine.LIMIT_WAIT, share)
    wait = engine.backoff(pairs, metas, limit_wait=guess)
    opts.progress(
        f"usage limit with no reset time: waiting until {at(opts.clock(), wait)}"
    )
    return wait
