"""Local-folder adapters for `hive work`: tickets, artifacts and claims.

One machine only. Layout under `<data>/hive/work/<repo>/`:

    tickets/<id>.md                         ticket: frontmatter + body
    tickets/<id>.comments/<n>.json          comment n (`hive work comment`)
    runs/<id>/<step path>/<round>-<attempt>.md   artifact (written once)
    runs/<id>/<step path>/<round>-<attempt>.log  full step log
    runs/<id>/<step path>/<round>-<attempt>.answer.txt  the user's answer
    runs/<id>/<step path>/<round>-<attempt>.<hash>.dismissed.json  work_dismiss
    runs/<id>/claim.json                    who runs this ticket now
    runs/<id>/claim.lock                    flock: one claim change at a time
    tickets/.admission.lock                 flock: backlog admission

`Heartbeat` keeps a running ticket's claim alive.
"""

from __future__ import annotations

import contextlib
import dataclasses
import fcntl
import json
import os
import threading
import time
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import get_args

import yaml

from ..agents.runner import AgentEvent
from ..core import hostid, paths, proc
from ..core.errors import HiveError
from ..work import artifacts as art
from ..work.ports import (
    Claim,
    ClaimStore,
    ClaimTaken,
    Comment,
    StoreCapabilities,
    Ticket,
    TicketStatus,
)
from . import work_dismiss


def work_root(main_repo: Path, override: str | None = None) -> Path:
    if override:
        return Path(override).expanduser()
    return paths.xdg_data_home() / "hive" / "work" / main_repo.name


@contextlib.contextmanager
def _flock(path: Path) -> Iterator[None]:
    """An exclusive lock on `path`, across threads and processes."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def write_new(path: Path, text: str) -> None:
    """Create `path` with `text`; FileExistsError when it already exists."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(text)


# ---------------------------------------------------------------------------
# Tickets
# ---------------------------------------------------------------------------

MARKER = "hive"  # a `states:` ticket's hive status, beside its state


class LocalTickets:
    """Markdown tickets in a folder: `<id>.md` with title/labels/status."""

    name = "local"

    def __init__(self, folder: Path):
        self.folder = folder

    def _path(self, ticket_id: str) -> Path:
        return self.folder / f"{ticket_id}.md"

    def _front(self, path: Path) -> tuple[dict, str]:
        text = path.read_text(encoding="utf-8")
        front, body = {}, text
        if text.startswith("---\n") and "\n---\n" in text[4:]:
            head, _, body = text[4:].partition("\n---\n")
            front = yaml.safe_load(head) or {}
        return front, body

    def _read(self, path: Path) -> Ticket:
        front, body = self._front(path)
        status = str(front.get("status", "ready"))
        return Ticket(
            ref=f"local:{path.stem}",
            id=path.stem,
            title=str(front.get("title") or path.stem),
            body=body.strip(),
            status=str(front.get(MARKER) or status),
            labels=tuple(front.get("labels") or ()),
            url=str(path),
            source=self.name,
            workflow=front.get("workflow"),
            state=status,
        )

    def get(self, ticket_id: str) -> Ticket:
        path = self._path(ticket_id)
        if not path.is_file():
            raise HiveError(f"no local ticket {ticket_id!r} in {self.folder}")
        return self._read(path)

    def set_status(
        self, ticket_id: str, status: TicketStatus, *, workflow: str | None = None
    ) -> None:
        """A `states:` ticket keeps its state: when it carries a hive marker,
        or its `status:` names a state (no hive status), the status goes to
        the marker (`ready` clears it)."""
        ticket = self.get(ticket_id)
        front, _ = self._front(self._path(ticket_id))
        if MARKER in front or ticket.state not in get_args(TicketStatus):
            marker = None if status == "ready" else status
            self._write(ticket, ticket.state or "ready", marker, workflow)
        else:
            self._write(ticket, status, None, workflow)

    def set_state(
        self,
        ticket_id: str,
        state: str,
        *,
        marker: TicketStatus | None = None,
        workflow: str | None = None,
    ) -> None:
        """A `states:` ticket: `status:` holds the workflow state, and hive's
        own status (in-progress, needs-input) goes in the `hive:` marker."""
        self._write(self.get(ticket_id), state, marker, workflow)

    def _write(
        self, ticket: Ticket, status: str, marker: str | None, workflow: str | None
    ) -> None:
        front: dict = {"title": ticket.title, "status": status}
        if marker:
            front[MARKER] = marker
        if ticket.labels:
            front["labels"] = list(ticket.labels)
        if workflow or ticket.workflow:
            front["workflow"] = workflow or ticket.workflow
        head = yaml.safe_dump(front, sort_keys=False, allow_unicode=True)
        path = self._path(ticket.id)
        tmp = path.with_suffix(".md.tmp")
        tmp.write_text(f"---\n{head}---\n{ticket.body}\n", encoding="utf-8")
        tmp.replace(path)

    def _comments_dir(self, ticket_id: str) -> Path:
        return self.folder / f"{ticket_id}.comments"

    def comments(self, ticket_id: str) -> list[Comment]:
        """The ticket's comments, oldest first."""
        folder = self._comments_dir(ticket_id)
        if not folder.is_dir():
            return []
        out = []
        for path in folder.glob("*.json"):
            if not path.stem.isdigit():
                continue
            data = json.loads(path.read_text(encoding="utf-8"))
            out.append(Comment(int(path.stem), str(data["text"]), str(data["created"])))
        return sorted(out, key=lambda c: c.number)

    def add_comment(self, ticket_id: str, text: str) -> Comment:
        """Add a comment with the next number (written once: a comment added
        at the same moment takes the number after)."""
        self.get(ticket_id)  # no such ticket: an error, not a stray folder
        created = (
            datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")
        )
        while True:
            number = max((c.number for c in self.comments(ticket_id)), default=0) + 1
            path = self._comments_dir(ticket_id) / f"{number}.json"
            try:
                write_new(path, json.dumps({"text": text, "created": created}))
            except FileExistsError:
                continue
            return Comment(number, text, created)

    def list(
        self, status: TicketStatus | None = None, query: str | None = None
    ) -> list[Ticket]:
        """Tickets by id (numbers in numeric order). `query` holds words:
        `label:X` needs that label, any other word must appear in the title
        or body (case-insensitive)."""
        if not self.folder.is_dir():
            return []
        paths = sorted(self.folder.glob("*.md"), key=_id_order)
        tickets = [self._read(p) for p in paths]
        return [
            t
            for t in tickets
            if (status is None or t.status == status) and _matches(t, query)
        ]

    def admission(self) -> contextlib.AbstractContextManager[None]:
        return _flock(self.folder / ".admission.lock")

    def claims(self, ticket_id: str) -> LocalClaims:
        """The claim file sits in the ticket's run folder, next to its
        artifacts: `<root>/runs/<id>/claim.json`."""
        return LocalClaims(self.folder.parent / "runs" / ticket_id)

    def create(self, title: str, body: str, labels: tuple[str, ...] = ()) -> Ticket:
        self.folder.mkdir(parents=True, exist_ok=True)
        taken = [int(p.stem) for p in self.folder.glob("*.md") if p.stem.isdigit()]
        ticket_id = str(max(taken, default=0) + 1)
        front = {"title": title, "status": "ready"}
        if labels:
            front["labels"] = list(labels)
        head = yaml.safe_dump(front, sort_keys=False, allow_unicode=True)
        write_new(self._path(ticket_id), f"---\n{head}---\n{body}\n")
        return self.get(ticket_id)


def _id_order(path: Path) -> tuple[int, int, str]:
    stem = path.stem
    return (0, int(stem), "") if stem.isdigit() else (1, 0, stem)


def _matches(ticket: Ticket, query: str | None) -> bool:
    text = f"{ticket.title}\n{ticket.body}".lower()
    for word in (query or "").split():
        label = word.removeprefix("label:")
        if label != word:
            if label not in ticket.labels:
                return False
        elif word.lower() not in text:
            return False
    return True


# ---------------------------------------------------------------------------
# Artifacts
# ---------------------------------------------------------------------------


ANSWER_SUFFIX = ".answer.txt"  # never matches the artifact glob (*-*.md)


class LocalStore:
    """Artifacts as files, each written once (O_EXCL)."""

    capabilities = StoreCapabilities(conditional_writes=True)

    def __init__(self, run_dir: Path):
        self.run_dir = run_dir

    def _base(self, step: str, round_: int, attempt: int) -> Path:
        return self.run_dir / step / f"{round_}-{attempt}"

    def put(self, artifact: art.Artifact, log: str | None = None) -> str:
        m = artifact.meta
        base = self._base(m.step, m.round, m.attempt)
        write_new(base.with_suffix(".md"), art.dump(artifact))
        if log is not None:
            write_new(base.with_suffix(".log"), log)
        return str(base.with_suffix(".md"))

    def all(self) -> list[art.Artifact]:
        if not self.run_dir.is_dir():
            return []
        found = []
        for path in sorted(self.run_dir.rglob("*-*.md")):
            try:
                found.append(art.parse(path.read_text(encoding="utf-8")))
            except ValueError:
                continue  # not an artifact (or a damaged one): skip, never crash
        return art.with_dismissed(found, work_dismiss.marks(self.run_dir))

    def _answer_path(self, step: str, round_: int, attempt: int) -> Path:
        base = self._base(step, round_, attempt)
        return base.parent / f"{base.name}{ANSWER_SUFFIX}"

    def put_answer(self, step: str, round_: int, attempt: int, text: str) -> None:
        """The answer to a `needs_input` artifact; written once."""
        write_new(self._answer_path(step, round_, attempt), text)

    def answers(self) -> dict[tuple[str, int, int], str]:
        if not self.run_dir.is_dir():
            return {}
        out = {}
        for path in sorted(self.run_dir.rglob(f"*{ANSWER_SUFFIX}")):
            round_, _, attempt = path.name.removesuffix(ANSWER_SUFFIX).partition("-")
            if not (round_.isdigit() and attempt.isdigit()):
                continue
            step = path.parent.relative_to(self.run_dir).as_posix()
            out[(step, int(round_), int(attempt))] = path.read_text(encoding="utf-8")
        return out

    def log(self, step: str, round_: int, attempt: int) -> str | None:
        path = self._base(step, round_, attempt).with_suffix(".log")
        return path.read_text(encoding="utf-8") if path.is_file() else None

    def path_of(self, step: str, round_: int, attempt: int) -> Path:
        return self._base(step, round_, attempt).with_suffix(".md")

    def log_path_of(self, step: str, round_: int, attempt: int) -> Path:
        return self._base(step, round_, attempt).with_suffix(".log")


# ---------------------------------------------------------------------------
# Claims
# ---------------------------------------------------------------------------


def owner_id(run_id: str) -> str:
    return f"{hostid.this_host()}:{os.getpid()}:{run_id}"


def pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # someone else's process, but alive
    return True


def process_started(pid: int) -> str | None:
    """The process start time as `ps` prints it; None when there is no such
    process. Works on macOS and Linux (no /proc on macOS)."""
    # One format for every runner: UTC, C locale.
    env = {**os.environ, "TZ": "UTC", "LC_ALL": "C"}
    result = proc.run(["ps", "-o", "lstart=", "-p", str(pid)], timeout=5, env=env)
    return (result.stdout.strip() or None) if result.ok else None


def owner_parts(owner: str) -> tuple[str, int] | None:
    host, sep, rest = owner.rpartition(":")  # host:pid:run
    host, sep2, pid = host.rpartition(":")
    if not (sep and sep2 and pid.isdigit()):
        return None
    return host, int(pid)


def claim_stale(claim: Claim, *, now: float, host: str | None, alive, started) -> bool:
    """May this claim be taken over? Past its expiry, or, on this host
    (`host`, else hostid.is_here), when its process is gone: the pid is dead,
    or alive with another start time."""
    if claim.expires <= now:
        return True
    parts = owner_parts(claim.owner)
    if not parts or not hostid.is_here(parts[0], host):
        return False  # another host: only expiry counts
    pid = parts[1]
    if not alive(pid):
        return True
    if claim.started is None:
        return False
    current = started(pid)
    # Unknown now (ps failed): not proof of anything, so not stale.
    return current is not None and current != claim.started


def new_claim(owner: str, step: str, expires: float, started) -> Claim:
    """A claim with the owner's process start time (read through `started`)."""
    parts = owner_parts(owner)
    return Claim(
        owner=owner,
        step=step,
        expires=expires,
        started=started(parts[1]) if parts else None,
    )


class LocalClaims:
    """A claim file, changed only under an flock on `claim.lock` and written
    whole (tmp + replace). A claim may be taken over when it is past its
    expiry, or, on this host, when its process is gone: the pid is dead, or
    alive with another start time (a reused pid, say after a reboot).
    """

    def __init__(
        self,
        run_dir: Path,
        clock=time.time,
        *,
        host: str | None = None,
        alive=pid_alive,
        started=process_started,
    ):
        self.path = run_dir / "claim.json"
        self.clock = clock
        self.host = host  # None: this machine (hostid.is_here); tests: a pod
        self.alive = alive
        self.started = started

    def read(self) -> Claim | None:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            return Claim(**data)
        except OSError, ValueError, TypeError:
            return None

    def _text(self, claim: Claim) -> str:
        return json.dumps(claim.__dict__)

    def stale(self, claim: Claim) -> bool:
        return claim_stale(
            claim,
            now=self.clock(),
            host=self.host,
            alive=self.alive,
            started=self.started,
        )

    @contextlib.contextmanager
    def _locked(self) -> Iterator[None]:
        """Serialize every claim change, across threads and processes: a
        check-then-write on the claim file alone lets two runners both win
        the takeover of a stale claim."""
        with _flock(self.path.with_suffix(".lock")):
            yield

    def _write(self, claim: Claim) -> None:
        """Replace the claim file whole, so a reader never sees half of it."""
        tmp = self.path.with_suffix(f".{os.getpid()}.tmp")
        tmp.write_text(self._text(claim), encoding="utf-8")
        tmp.replace(self.path)

    def acquire(self, owner: str, step: str, ttl: float) -> Claim:
        claim = new_claim(owner, step, self.clock() + ttl, self.started)
        with self._locked():
            current = self.read()
            if current and current.owner != owner and not self.stale(current):
                raise ClaimTaken(
                    f"ticket is claimed by {current.owner} (step {current.step})",
                    hint="wait for it, or stop that run first",
                )
            self._write(claim)
        return claim

    def renew(self, claim: Claim, ttl: float, **changes: str | None) -> Claim:
        updated = Claim(
            owner=claim.owner,
            step=changes.get("step") or claim.step,
            expires=self.clock() + ttl,
            session_id=changes.get("session_id", claim.session_id),
            started=claim.started,
            extra=claim.extra,
        )
        with self._locked():
            current = self.read()
            if current and current.owner != claim.owner:
                raise HiveError(f"claim was taken over by {current.owner}")
            self._write(updated)
        return updated

    def hand_over(
        self, claim: Claim, owner: str, step: str, ttl: float, extra: dict[str, str]
    ) -> Claim:
        """Give a held claim to another owner (a chat session, and back)."""
        new = new_claim(owner, step, self.clock() + ttl, self.started)
        new.extra.update(extra)
        with self._locked():
            current = self.read()
            if current is None or current.owner != claim.owner:
                taken = current.owner if current else "nobody (it was released)"
                raise ClaimTaken(f"the claim is held by {taken}")
            self._write(new)
        return new

    def retake(self, claim: Claim, ttl: float) -> Claim:
        """Extend our claim after it expired (the machine slept): only while
        the claim file still names us. Released, or another owner's now
        (taken, maybe released again): ClaimTaken."""
        with self._locked():
            current = self.read()
            if current is None or current.owner != claim.owner:
                taken = current.owner if current else "nobody (it was released)"
                raise ClaimTaken(f"the claim is held by {taken}")
            updated = dataclasses.replace(current, expires=self.clock() + ttl)
            self._write(updated)
        return updated

    def release(self, claim: Claim) -> None:
        if not self.path.parent.is_dir():
            return
        with self._locked():
            current = self.read()
            if current and current.owner == claim.owner:
                self.path.unlink(missing_ok=True)


CLAIM_TTL = 15 * 60


class Heartbeat:
    """Keeps the claim alive while steps run (a step can outlast the TTL),
    and records each agent's session id in it as soon as it is known. A
    claim lost while steps run is kept in `lost`. `check()` raises it, or
    the end of the last confirmed lease (a renewal that failed for a while),
    before every commit and every write to the store. A claim that expired
    while the machine slept is taken back when it is still ours (`retake`).
    """

    def __init__(
        self,
        claims: ClaimStore,
        claim: Claim,
        ttl: float = CLAIM_TTL,
        progress: Callable[[str], None] | None = None,
    ):
        self.claims = claims
        self.claim = claim
        self.ttl = ttl
        self.clock = getattr(claims, "clock", time.time)
        self.progress = progress or (lambda line: None)
        # Reentrant: renew() checks, and a check may take the claim back.
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.lost: HiveError | None = None
        self._depth = 0

    def renew(self, **changes: str | None) -> None:
        with self._lock:
            for again in (False, True):
                self.check()  # takes back a claim that expired meanwhile
                try:
                    self.claim = self.claims.renew(self.claim, self.ttl, **changes)
                    return
                except HiveError as exc:  # expired during it (a clock jump)?
                    if again or self.claim.expires > self.clock():
                        self.lost = exc
                        raise

    def check(self) -> None:
        if self.lost is None and self.claim.expires <= self.clock():
            with self._lock:  # one thread takes it back; the rest see it
                if self.lost is None and self.claim.expires <= self.clock():
                    self._retake()
        if self.lost is not None:
            raise HiveError(f"stopped: {self.lost}")

    def _retake(self) -> None:
        """The lease ran out (the machine slept, or renewals failed for a
        while): take the claim back if nobody took or released it since."""
        retake = getattr(self.claims, "retake", None)
        try:
            if retake is None:
                raise HiveError("it could not be renewed")
            self.claim = retake(self.claim, self.ttl)
        except HiveError as exc:
            sep = ":" if retake is None else ", and"
            self.lost = HiveError(f"this ticket's claim expired{sep} {exc}")
            return
        self.progress("warning: this ticket's claim expired (asleep?); took it back")

    def on_event(self, step: str, event: AgentEvent) -> None:
        if event.kind == "session" and event.session_id:
            with contextlib.suppress(HiveError):  # kept in `lost`
                self.renew(session_id=event.session_id)

    def _beat(self) -> None:
        while not self._stop.wait(self.ttl / 3):
            try:
                self.renew()
            except HiveError:
                return  # kept in `lost`; check() raises it

    def __enter__(self) -> Heartbeat:
        """Start renewing; nested `with beat:` blocks share one thread."""
        self._depth += 1
        if self._depth == 1:
            self._stop.clear()
            self._thread = threading.Thread(target=self._beat, daemon=True)
            self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._depth -= 1
        if self._depth == 0:
            self._stop.set()
            if self._thread:
                self._thread.join()
