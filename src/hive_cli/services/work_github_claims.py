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
- acquire by the owner that holds the live claim already (backlog mode
  hands its claim to the run this way) renews that claim in place.
- hand_over moves a claim to a new owner the way acquire takes one: a new
  comment that replaces the old, read back, oldest live wins. So two
  hand-overs that race (`done` against `release`) never both win.
- renew edits only the winner's own comment, in place. It checks the last
  confirmed expiry before and after the write, so it never sends an
  extension once the lease may have passed to another runner. A claim that
  replaces ours stops the run. A GitHub failure keeps the last confirmed
  expiry; a comment that is gone or names someone else stops the run.
- retake extends our claim after it expired while the machine slept, only
  while our comment is still the oldest one nobody replaced. A runner that
  took it over first wins; one that posts within the read-back wait after
  our edit wins too (we stop). Later than that, our next renew sees it.

Each instance keeps the comment id of every owner it wrote for. Another
process finds its owner's comment by owner (the newest one nobody
replaced, expired or not), so renew, release and hand_over work from a
fresh process: a chat's `done` runs in another process than its `take`.

Staleness follows LocalClaims: past expiry, or on this host a dead or
reused pid. Only comments by hive's own account count (work_github).
"""

from __future__ import annotations

import contextlib
import time
from dataclasses import replace
from typing import Any

from ..core.errors import HiveError
from ..work import comments
from ..work.ports import Claim, ClaimTaken, ForgeApiError
from . import work_github, work_local
from .work_github import Comments, Gh

_NOTE = "hive work: {text}"
READ_BACK_WAITS = (1.0, 2.0, 4.0)  # seconds; far inside any claim's lease
RETAKE_WAITS = (2.0, 5.0, 10.0, 20.0)  # the network comes back after a wake


def claim_body(claim: Claim | None, replaces: str = "") -> str:
    """A claim's comment; None: released. A released claim keeps the ids it
    replaced while their comments may still be there (`replaces`)."""
    if claim is None:
        text = _NOTE.format(text="no run holds this ticket.")
        data = {"extra": {"replaces": replaces}} if replaces else {}
        return comments.marker("claim", data) + "\n" + text
    note = f"`{claim.owner}` runs this ticket (step `{claim.step}`)."
    return comments.marker("claim", claim.__dict__) + "\n" + _NOTE.format(text=note)


class _Released:
    """A released claim that still names the claims it replaced: no holder
    (falsy), but those claims stay dead."""

    owner = ""

    def __init__(self, extra: dict[str, str]):
        self.extra = extra

    def __bool__(self) -> bool:
        return False


def _as_claim(data: Any) -> Any:
    """A Claim; a falsy _Released; or None (released, or not a claim)."""
    if isinstance(data, dict) and "owner" not in data:
        extra = data.get("extra")
        ok = isinstance(extra, dict) and extra.get("replaces")
        return _Released({"replaces": str(extra["replaces"])}) if ok else None
    try:
        return Claim(**data) if data else None
    except TypeError:
        return None


def _replaces(claim: Claim) -> set[int]:
    text = claim.extra.get("replaces", "")
    return {int(x) for x in text.split(",") if x.isdigit()}


def replaced(found) -> set[int]:
    """Comment ids that some claim replaced: dead whatever they say now."""
    return {cid for _, c in found if c is not None for cid in _replaces(c)}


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
        self.host = host  # None: this machine (hostid.is_here); tests: a pod
        self.alive = alive
        self.started = started
        self.sleep = sleep
        self._ids: dict[str, int] = {}  # owner -> its claim comment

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

    def held(self) -> Claim | None:
        """The claim that holds the ticket, live or not (a crashed runner's,
        an expired take's): `read()` shows only live ones."""
        held = self._holder(self._all())
        return held[1] if held else None

    def _find(self, owner: str) -> int | None:
        """The newest claim comment of `owner` that no claim replaced,
        expired ones too: an expired claim of ours is still ours to end."""
        found = self._all()
        dead = replaced(found)
        ids = [cid for cid, c in found if c and c.owner == owner and cid not in dead]
        return ids[-1] if ids else None

    def _comment_of(self, claim: Claim) -> int | None:
        if claim.owner not in self._ids:
            cid = self._find(claim.owner)
            if cid is None:
                return None
            self._ids[claim.owner] = cid
        return self._ids[claim.owner]

    def _holder(self, found) -> tuple[int, Claim] | None:
        """The oldest claim nobody replaced, live or expired."""
        dead = replaced(found)
        held = [(cid, c) for cid, c in found if c and cid not in dead]
        return held[0] if held else None

    def acquire(self, owner: str, step: str, ttl: float) -> Claim:
        before = self._all()
        live = self._live(before)
        if live and live[0][1].owner != owner:
            held = live[0][1]
            raise ClaimTaken(
                f"ticket is claimed by {held.owner} (step {held.step})",
                hint="wait for it, or stop that run first",
            )
        if live:  # ours already (backlog mode hands it to the run): extend it
            self._ids[owner] = live[0][0]
            return self.renew(live[0][1], ttl, step=step)
        claim = work_local.new_claim(owner, step, self.clock() + ttl, self.started)
        return self._post(claim, before)

    def hand_over(
        self, claim: Claim, owner: str, step: str, ttl: float, extra: dict[str, str]
    ) -> Claim:
        """Give `claim` to `owner`; ClaimTaken when `claim.owner` does not
        hold the ticket (another owner's claim, live or expired, came first)."""
        before = self._all()
        held = self._holder(before)
        if held is None or held[1].owner != claim.owner:
            who = held[1].owner if held else "nobody"
            raise ClaimTaken(f"the claim is held by {who}, not {claim.owner}")
        mine = work_local.new_claim(owner, step, self.clock() + ttl, self.started)
        mine = replace(mine, extra={**mine.extra, **extra})
        return self._post(mine, before, held)

    def _post(self, claim: Claim, before, held=None) -> Claim:
        """Post `claim`, replacing every claim comment in `before`; read back,
        and keep it only when it is the oldest live one. A hand-over (`held`:
        the claim it takes) also needs that claim still there, with no other
        claim posted after it: one that was, took it first, even if it was
        released since."""
        gone = [str(cid) for cid, c in before if c]  # every one is dead now
        if gone:
            claim = replace(claim, extra={**claim.extra, "replaces": ",".join(gone)})
        mine = int(self.comments.create(self.number, claim_body(claim))["id"])
        found = self._read_back(mine, claim.owner)
        if held is not None and self._consumed(found, held, mine):
            self.comments.delete(mine)
            raise ClaimTaken(f"{held[1].owner}'s claim was handed over meanwhile")
        live = self._live(found, mine)
        if live[0][0] != mine:
            self.comments.delete(mine)
            raise ClaimTaken(
                f"lost the race for this ticket's claim to {live[0][1].owner}"
            )
        self._ids[claim.owner] = mine
        for cid, _ in found:  # older claims are dead, replaced or released
            if cid < mine:
                try:
                    self.comments.delete(cid)
                except ForgeApiError:
                    pass
        return claim

    @staticmethod
    def _consumed(found, held: tuple[int, Claim], mine: int) -> bool:
        current = dict(found).get(held[0])
        if current is None or current.owner != held[1].owner:
            return True  # deleted or changed: its successor tidied up
        return any(held[0] < cid < mine for cid, _ in found)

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
        with contextlib.suppress(ForgeApiError):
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

    def _replacer(self, cid: int) -> Claim | None:
        """A claim that replaced ours: the runner that took the ticket over."""
        for _, other in self._all():
            if other is not None and cid in _replaces(other):
                return other
        return None

    def renew(self, claim: Claim, ttl: float, **changes: str | None) -> Claim:
        """Extend our claim. `claim` is the last confirmed one: its expiry
        bounds every renewal."""
        cid = self._comment_of(claim)
        if cid is None:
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
            self._check(claim, self.comments.get(cid))
            # The GET may have taken past the deadline: never send a late
            # extension (a replaced claim stays dead even if one lands).
            self._expired(claim, "while it was renewed")
            self._check(claim, self.comments.edit(cid, claim_body(updated)))
            rival = self._replacer(cid)
        except ForgeApiError as exc:
            if exc.status == 404:
                raise HiveError("this ticket's claim comment is gone") from exc
            return self._keep(claim, str(exc))
        if rival:
            raise HiveError(f"claim was taken over by {rival.owner}")
        self._expired(claim, "while it was renewed")
        return updated

    def retake(self, claim: Claim, ttl: float) -> Claim:
        """Extend our claim after it expired (the machine slept), while our
        comment is still the live one: nobody replaced or released it. Then
        wait a read-back interval: a runner that saw it expired has time to
        post, and its claim wins (ClaimTaken). GitHub is often unreachable
        for seconds after a wake: retry a while, then fail closed."""
        why = ""
        for wait in (0.0, *RETAKE_WAITS):
            if wait:
                self.sleep(wait)
            try:
                return self._retake(claim, ttl)
            except ForgeApiError as exc:
                if exc.status == 404:
                    raise ClaimTaken("this ticket's claim comment is gone") from exc
                why = str(exc)
        raise HiveError(f"could not take this ticket's claim back: {why}")

    def _retake(self, claim: Claim, ttl: float) -> Claim:
        cid, current = self._ours(claim.owner)
        updated = replace(current, expires=self.clock() + ttl)
        self._check(claim, self.comments.edit(cid, claim_body(updated)))
        self._ids[claim.owner] = cid
        self.sleep(READ_BACK_WAITS[-1])
        if self._ours(claim.owner)[0] != cid:  # the same comment, still ours
            raise ClaimTaken("this ticket's claim changed while it was taken back")
        return updated

    def _ours(self, owner: str) -> tuple[int, Claim]:
        """Our claim comment, while it holds the ticket: there, ours, and
        replaced by nobody (a rival's takeover replaces it; one that took it
        and released it since deleted it). Else ClaimTaken."""
        held = self._holder(self._all())
        if held is None or held[1].owner != owner:
            who = held[1].owner if held else "nobody (it was released)"
            raise ClaimTaken(f"the claim is held by {who}")
        return held

    def release(self, claim: Claim) -> None:
        """End `claim.owner`'s claim; never another owner's."""
        try:
            cid = self._comment_of(claim)
            if cid is None:
                return
            comment = self.comments.get(cid)
            self._check(claim, comment)  # ours, not taken over or released
            current = _parse(comment)
            self.comments.edit(cid, claim_body(None, self._leftovers(current)))
        except HiveError:
            pass  # gone or taken over: nothing of ours to release

    def _leftovers(self, current: Claim) -> str:
        """The claims ours replaced whose comments are still there and could
        not be deleted now: the released comment keeps naming them."""
        if not _replaces(current):
            return ""
        left = []
        for cid, _ in self._all():
            if cid in _replaces(current):
                try:
                    self.comments.delete(cid)
                except ForgeApiError:
                    left.append(str(cid))
        return ",".join(left)
