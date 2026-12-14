"""A cross-host admission lock for `hive work loop|next --source github` on
the s3 store: one lease object per repo. Create with If-None-Match: *,
take a stale (or unreadable) lease over with If-Match: <etag>, release by
writing a "free" body with If-Match. A pass that runs long renews it (also
with If-Match) before each claim, and stops claiming once it is lost. The
body also lists tickets admitted under it, kept until a holder reads one
live and finds it no longer in progress (RECENT caps leftovers), so the
next holder counts them even when GitHub's search lags or shows them on
a later page. Each admit is written to the lease (`record`, If-Match)
before its run starts; a holder that cannot write it hands the claim
back. Buckets that ignore or reject If-Match (probed once, cached) get
no lock: open_lock warns and returns None. A probe that cannot tell (a
5xx, a timeout or throttling even as a 400, no access) raises, so a
passing hiccup never turns the lock off.

Every body carries a fresh nonce: S3's ETag is the body's md5, and two
identical bodies would let a stale If-Match succeed.
"""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NamedTuple

from ..config.work import S3StoreConfig
from ..core.cancel import Cancel
from ..core.errors import HiveError
from . import work_local, work_s3

LOCK_DIR = ".hive-admission"
LEASE_TTL = 120.0  # seconds: a count-and-claim pass takes a few
RECENT = 7 * 86400.0  # seconds an admitted ticket stays listed at most
RETRY = 2.0  # seconds between looks at a live lease
CAPABILITY = "if-match"
WRONG_ETAG = '"hive-probe-mismatch"'
# Error codes that say "try later", whatever the status (some stores send
# them as a 400): no evidence about If-Match either way.
TRANSIENT = frozenset({
    "RequestTimeout", "SlowDown", "InternalError", "ServiceUnavailable",
    "Throttling", "ThrottlingException", "RequestTimeTooSkewed",
})  # fmt: skip


@dataclass(frozen=True)
class Admitted:
    ticket: str
    at: float


@dataclass(frozen=True)
class Lease:
    etag: str
    holder: str
    recent: tuple[Admitted, ...]  # from earlier holders, pruned
    renew_at: float = 0.0  # half its life: renew before claiming after this


class _Busy(NamedTuple):
    holder: str
    etag: str


def lock_key(prefix: str, name: str) -> str:
    return work_s3.join_key(prefix, LOCK_DIR, f"{name}.json")


def _admitted(raw: object) -> tuple[Admitted, ...]:
    """The `recent` list of a body; malformed entries are skipped."""
    out = []
    for item in raw if isinstance(raw, list) else []:
        if isinstance(item, dict):
            ticket, at = item.get("ticket"), item.get("at")
            if isinstance(ticket, str) and isinstance(at, int | float):
                out.append(Admitted(ticket, float(at)))
    return tuple(out)


def _parse(data: bytes) -> dict[str, Any] | None:
    """A lease body, or None when it is not one (garbage, another schema)."""
    try:
        body = json.loads(data)
    except ValueError:
        return None
    if not isinstance(body, dict) or body.get("state") not in ("held", "free"):
        return None
    if not isinstance(body.get("expires"), int | float):
        return None
    return body


class S3AdmissionLock:
    def __init__(
        self,
        client: work_s3.S3Client,
        bucket: str,
        key: str,
        *,
        holder: str,
        ttl: float = LEASE_TTL,
        recent: float = RECENT,
        clock: Callable[[], float] = time.time,
        pause: Callable[[float], bool] = Cancel().wait,  # True: stop waiting
    ):
        self.client = client
        self.bucket = bucket
        self.key = key
        self.holder = holder
        self.ttl = ttl
        self.recent = recent
        self.clock = clock
        self.pause = pause

    def acquire(self) -> Lease | None:
        """The lease, waiting while another host holds a live one (at most
        ttl + RETRY after it last changed hands). None when `pause` says the
        loop is stopping. HiveError when it is still held after the wait or
        a write fails otherwise."""
        start = self.clock()
        deadline, last = start + self.ttl + RETRY, None
        while True:
            got = self._try()
            if isinstance(got, Lease):
                return got
            deadline, last = self._waiting(got, last, deadline)
            if self.clock() >= deadline:
                raise self._still_held(last, start)
            if self.pause(RETRY):
                return None

    def _waiting(
        self, got: _Busy | None, last: _Busy | None, deadline: float
    ) -> tuple[float, _Busy | None]:
        """(deadline, holder seen last): a lease that changed hands, as
        loops on other hosts take their turns, restarts the wait."""
        if got is None:
            return deadline, last  # lost a race: no new holder seen
        if last is not None and got.etag != last.etag:
            deadline = self.clock() + self.ttl + RETRY
        return deadline, got

    def _still_held(self, last: _Busy | None, start: float) -> HiveError:
        return HiveError(
            f"the admission lock s3://{self.bucket}/{self.key} is "
            f"still held by {last.holder if last else 'another host'} "
            f"after {self.clock() - start:.0f}s",
            hint="another hive work loop holds it; if none runs, delete that object",
        )

    def release(self, lease: Lease, admitted: Iterable[Admitted]) -> bool:
        """Write "free" with If-Match; False when that fails, for example
        when someone took the lease over meanwhile: theirs is left alone.
        Never raises: it runs while an admission ends, maybe on an error."""
        try:
            self.client.put_object(
                Bucket=self.bucket,
                Key=self.key,
                Body=self._body("free", admitted),
                IfMatch=lease.etag,
            )
        except Exception:  # noqa: BLE001 - reported by the caller as a warning
            return False
        return True

    def renew(self, lease: Lease, recent: Iterable[Admitted]) -> Lease | None:
        """The lease with a fresh expiry (If-Match on its ETag); None when it
        is lost (taken over after it expired) or the write fails: the
        holder can no longer be sure of its count."""
        start = self.clock()
        try:
            etag = self._put(self._body("held", recent), IfMatch=lease.etag)
        except HiveError:
            return None
        if etag is None:
            return None
        return Lease(etag, self.holder, lease.recent, start + self.ttl / 2)

    def record(self, lease: Lease, admitted: Iterable[Admitted]) -> Lease | None:
        """Write the list with a just-claimed ticket in it, before its run
        starts: the same If-Match write as `renew`, which also extends the
        lease. None when that is not confirmed (lost, or the write failed):
        the caller hands the claim back, since another host may count
        without it."""
        return self.renew(lease, admitted)

    def _try(self) -> Lease | _Busy | None:
        """The lease; or who holds it live; or None: lost a race, try again."""
        lease = self._create()
        if lease is not None:
            return lease
        got = self._read()
        if got is None:
            return None  # deleted since the create failed
        etag, seen = got
        if seen is not None and seen["state"] == "held":
            holder = str(seen.get("holder", ""))
            if seen["expires"] > self.clock() and holder != self.holder:
                return _Busy(holder, etag)
        return self._take(etag, seen)

    def _put(self, body: bytes, **condition: str) -> str | None:
        """The new ETag; None on 412 or 404 (someone else wrote first) or
        409 (S3's ConditionalRequestConflict: a write raced ours, retry)."""
        try:
            out = self.client.put_object(
                Bucket=self.bucket, Key=self.key, Body=body, **condition
            )
        except Exception as exc:
            if work_s3.precondition_failed(exc) or work_s3.not_found(exc):
                return None
            if work_s3.error_of(exc)[0] == 409:
                return None
            raise HiveError(
                f"could not write the admission lock "
                f"s3://{self.bucket}/{self.key}: {work_s3.describe(exc)}"
            ) from None
        etag = (out or {}).get("ETag")
        if not etag:
            raise HiveError(
                f"s3://{self.bucket} returned no ETag for the admission lock",
                hint="use a store that returns ETags and honors If-Match",
            )
        return etag

    def _create(self) -> Lease | None:
        start = self.clock()
        etag = self._put(self._body("held", ()), IfNoneMatch="*")
        if etag is None:
            return None
        return Lease(etag, self.holder, (), start + self.ttl / 2)

    def _read(self) -> tuple[str, dict[str, Any] | None] | None:
        try:
            obj = self.client.get_object(Bucket=self.bucket, Key=self.key)
            data = obj["Body"].read()
        except Exception as exc:
            if work_s3.not_found(exc):
                return None
            raise HiveError(
                f"could not read the admission lock "
                f"s3://{self.bucket}/{self.key}: {work_s3.describe(exc)}"
            ) from None
        return str(obj.get("ETag") or ""), _parse(data)

    def _take(self, etag: str, seen: dict[str, Any] | None) -> Lease | None:
        start = self.clock()
        carried = self._pruned(_admitted((seen or {}).get("recent")))
        new = self._put(self._body("held", carried), IfMatch=etag)
        if new is None:
            return None
        return Lease(new, self.holder, carried, start + self.ttl / 2)

    def _pruned(self, items: Iterable[Admitted]) -> tuple[Admitted, ...]:
        oldest = self.clock() - self.recent
        return tuple(item for item in items if item.at >= oldest)

    def _body(self, state: str, recent: Iterable[Admitted]) -> bytes:
        now = self.clock()
        body = {
            "schema": 1,
            "state": state,
            "holder": self.holder,
            "expires": now + self.ttl if state == "held" else 0.0,
            "recent": [{"ticket": a.ticket, "at": a.at} for a in self._pruned(recent)],
            "nonce": uuid.uuid4().hex,
        }
        return json.dumps(body).encode("utf-8")


# ---------------------------------------------------------------------------
# Probe and wiring
# ---------------------------------------------------------------------------


def probe_if_match(
    client: work_s3.S3Client, cfg: S3StoreConfig, cache: Path | None = None
) -> str | None:
    """None when the bucket honors If-Match; else why not."""
    return work_s3.probe_capability(client, cfg, CAPABILITY, _if_match_writes, cache)


def _if_match_writes(
    client: work_s3.S3Client, cfg: S3StoreConfig, key: str
) -> str | None:
    """None on a pass; why not when the bucket shows it does not honor
    If-Match. Raises HiveError when the probe cannot tell (a 5xx, a timeout,
    no access): running unlocked then would be a guess."""
    put = {"Bucket": cfg.bucket, "Key": key}
    try:
        etag = (client.put_object(**put, Body=b"probe") or {}).get("ETag")
    except Exception as exc:
        raise _unclear(cfg, exc) from None
    if not etag:
        return "it returns no ETag"
    try:
        client.put_object(**put, Body=b"probe 2", IfMatch=WRONG_ETAG)
    except Exception as exc:
        if not work_s3.precondition_failed(exc):
            return _refused(cfg, exc, "a conditional write")
    else:
        return "it overwrote a key despite a wrong If-Match"
    try:
        client.put_object(**put, Body=b"probe 3", IfMatch=etag)
    except Exception as exc:
        if work_s3.precondition_failed(exc):
            return "it refused a write with the right If-Match"
        return _refused(cfg, exc, "a write with the right If-Match")
    return None


def _refused(cfg: S3StoreConfig, exc: Exception, what: str) -> str:
    """Why not, when the store rejects the header (501, InvalidArgument,
    a bare 400); anything else, a transient code too, is no answer and
    raises."""
    status, code = work_s3.error_of(exc)
    if code in TRANSIENT:
        raise _unclear(cfg, exc)
    if status in (400, 501) or work_s3.header_rejected(exc):
        return f"{what} failed with {work_s3.describe(exc)}"
    raise _unclear(cfg, exc)


def _unclear(cfg: S3StoreConfig, exc: Exception) -> HiveError:
    return HiveError(
        f"could not probe s3://{cfg.bucket} for If-Match (the admission lock): "
        f"{work_s3.describe(exc)}",
        hint="check the endpoint, the keys and the bucket, then run again",
    )


def open_lock(
    cfg: S3StoreConfig,
    env: Mapping[str, str],
    name: str,
    *,
    pause: Callable[[float], bool],
    warn: Callable[[str], None],
    holder: str | None = None,
) -> S3AdmissionLock | None:
    """The repo's lease on the bucket, or None (after one warn) when the
    bucket does not honor If-Match."""
    client = work_s3.make_client(cfg, env)
    why = probe_if_match(client, cfg)
    if why is not None:
        warn(
            f"s3://{cfg.bucket} does not honor If-Match ({why}): loops on "
            "several hosts share no admission lock and may start more than "
            "--max runs between them"
        )
        return None
    return S3AdmissionLock(
        client,
        cfg.bucket,
        lock_key(cfg.prefix, name),
        holder=holder or work_local.owner_id("admit-" + uuid.uuid4().hex[:8]),
        pause=pause,
    )
