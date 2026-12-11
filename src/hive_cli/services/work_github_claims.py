"""Claims on GitHub: who runs a ticket now, as a marker comment on the issue.

`<!-- hive:claim {json} -->` holds owner (host:pid:run), step, expiry and
the owner's process start time. GitHub has no compare-and-swap, so two
runners never edit the same claim comment to take it:

- acquire posts a new claim comment that names the dead claims it
  replaces (`extra.replaces`: their comment ids), then reads all claim
  comments back. A claim some claim replaces is dead for good, whatever its
  comment says later: a late renewal of it can never make it win again.
  Of the rest, the oldest live claim wins (comment ids only grow, so every
  runner agrees). A loser deletes its own comment; the winner deletes the
  ones it replaced, so one claim comment remains.
- renew edits only the winner's own comment, in place. It checks the last
  confirmed expiry before and after the write, so it never sends an
  extension once the lease may have passed to another runner. A claim that
  replaces ours stops the run. A GitHub failure keeps the last confirmed
  expiry; a comment that is gone or names someone else stops the run.

Staleness follows LocalClaims: past expiry, or on this host a dead or
reused pid. Only comments by hive's own account count (work_github).
"""

from __future__ import annotations

import contextlib
import socket
import time
from dataclasses import replace
from typing import Any

from ..core.errors import HiveError
from ..work import comments
from ..work.ports import Claim, ClaimTaken
from . import work_github, work_local
from .work_github import Comments, Gh, GhError

_NOTE = "hive work: {text}"
READ_BACK_WAITS = (1.0, 2.0, 4.0)  # seconds; far inside any claim's lease


def claim_body(claim: Claim | None) -> str:
    if claim is None:
        text = _NOTE.format(text="no run holds this ticket.")
        return comments.marker("claim", {}) + "\n" + text
    note = f"`{claim.owner}` runs this ticket (step `{claim.step}`)."
    return comments.marker("claim", claim.__dict__) + "\n" + _NOTE.format(text=note)


def _as_claim(data: Any) -> Claim | None:
    try:
        return Claim(**data) if data else None
    except TypeError:
        return None


def _replaces(claim: Claim) -> set[int]:
    text = claim.extra.get("replaces", "")
    return {int(x) for x in text.split(",") if x.isdigit()}


def replaced(found) -> set[int]:
    """Comment ids that some claim replaced: dead whatever they say now."""
    return {cid for _, c in found if c for cid in _replaces(c)}


def _parse(comment: dict[str, Any]) -> Claim | None:
    found = comments.read_marker(comment.get("body") or "")
    return _as_claim(found[1]) if found and found[0] == "claim" else None


class GitHubClaims:
    def __init__(
        self,
        gh: Gh,
        repo: str,
        number: int,
        clock=time.time,
        *,
        host: str | None = None,
        alive=work_local.pid_alive,
        started=work_local.process_started,
        sleep=time.sleep,
    ):
        self.comments = Comments(gh, repo)
        self.number = number
        self.clock = clock
        self.host = host or socket.gethostname()
        self.alive = alive
        self.started = started
        self.sleep = sleep
        self._id: int | None = None  # our claim comment, once acquired

    def _all(self) -> list[tuple[int, Claim | None]]:
        """Claim comments (hive's account only), oldest first."""
        found = work_github.marked(self.comments.list(self.number), "claim")
        return [(cid, _as_claim(data)) for cid, data in found]

    def stale(self, claim: Claim) -> bool:
        return work_local.claim_stale(
            claim,
            now=self.clock(),
            host=self.host,
            alive=self.alive,
            started=self.started,
        )

    def _live(self, found, mine: int | None = None) -> list[tuple[int, Claim]]:
        dead = replaced(found)
        return [
            (cid, c)
            for cid, c in found
            if c and cid not in dead and (cid == mine or not self.stale(c))
        ]

    def read(self) -> Claim | None:
        live = self._live(self._all())
        return live[0][1] if live else None

    def acquire(self, owner: str, step: str, ttl: float) -> Claim:
        before = self._all()
        live = self._live(before)
        if live and live[0][1].owner != owner:
            held = live[0][1]
            raise ClaimTaken(
                f"ticket is claimed by {held.owner} (step {held.step})",
                hint="wait for it, or stop that run first",
            )
        claim = work_local.new_claim(owner, step, self.clock() + ttl, self.started)
        gone = [str(cid) for cid, c in before if c]  # every one is dead now
        if gone:
            claim = replace(claim, extra={**claim.extra, "replaces": ",".join(gone)})
        mine = int(self.comments.create(self.number, claim_body(claim))["id"])
        found = self._read_back(mine, owner)
        live = self._live(found, mine)
        if live[0][0] != mine:
            self.comments.delete(mine)
            raise ClaimTaken(
                f"lost the race for this ticket's claim to {live[0][1].owner}"
            )
        self._id = mine
        for cid, _ in found:  # older claims are dead, replaced or released
            if cid < mine:
                try:
                    self.comments.delete(cid)
                except GhError:
                    pass
        return claim

    def _read_back(self, mine: int, owner: str) -> list[tuple[int, Claim | None]]:
        """All claim comments, once GitHub's list shows ours with our owner.
        A list that never does: delete ours and refuse (fail closed), so a
        runner never wins against contenders it could not see."""
        for wait in (0.0, *READ_BACK_WAITS):
            if wait:
                self.sleep(wait)
            found = self._all()
            seen = dict(found).get(mine)
            if seen is not None and seen.owner == owner:
                return found
        with contextlib.suppress(GhError):
            self.comments.delete(mine)
        raise HiveError(
            "GitHub did not show this run's claim comment back; not starting",
            hint="try again in a moment",
        )

    def _keep(self, claim: Claim, why: str) -> Claim:
        """GitHub failed: the last confirmed claim holds until it expires."""
        if claim.expires <= self.clock():
            raise HiveError(
                f"could not renew this ticket's claim before it expired: {why}"
            )
        return claim

    def _check(self, claim: Claim, comment: dict[str, Any]) -> None:
        current = _parse(comment)
        if current is None or current.owner != claim.owner:
            who = current.owner if current else "nobody (released)"
            raise HiveError(f"claim was taken over by {who}")

    def _expired(self, claim: Claim, when: str) -> None:
        if claim.expires <= self.clock():
            raise HiveError(
                f"this ticket's claim expired {when}; another run may hold it now"
            )

    def _replacer(self) -> Claim | None:
        """A claim that replaced ours: the runner that took the ticket over."""
        assert self._id is not None
        for _, other in self._all():
            if other and self._id in _replaces(other):
                return other
        return None

    def renew(self, claim: Claim, ttl: float, **changes: str | None) -> Claim:
        """Extend our claim. `claim` is the last confirmed one: its expiry
        bounds every renewal."""
        if self._id is None:
            raise HiveError("this run holds no claim comment")
        self._expired(claim, "before it was renewed")
        updated = Claim(
            owner=claim.owner,
            step=changes.get("step") or claim.step,
            expires=self.clock() + ttl,
            session_id=changes.get("session_id", claim.session_id),
            started=claim.started,
            extra=claim.extra,
        )
        try:
            self._check(claim, self.comments.get(self._id))
            # The GET may have taken past the deadline: never send a late
            # extension (a replaced claim stays dead even if one lands).
            self._expired(claim, "while it was renewed")
            self._check(claim, self.comments.edit(self._id, claim_body(updated)))
            rival = self._replacer()
        except GhError as exc:
            if exc.status == 404:
                raise HiveError("this ticket's claim comment is gone") from exc
            return self._keep(claim, str(exc))
        if rival:
            raise HiveError(f"claim was taken over by {rival.owner}")
        self._expired(claim, "while it was renewed")
        return updated

    def release(self, claim: Claim) -> None:
        if self._id is None:
            return
        try:
            self._check(claim, self.comments.get(self._id))
            self.comments.edit(self._id, claim_body(None))
        except HiveError:
            pass  # gone or taken over: nothing of ours to release
