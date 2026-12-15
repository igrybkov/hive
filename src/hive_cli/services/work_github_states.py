"""GitHub issues as tickets of a `states:` workflow: the state is a label.

A state's label is `hive:<state>`, or the label `work.state_labels` maps it
to. Only the states a run binds (`bind_states`: its workflow's states and
the built-ins) are states; `hive:triage` and the user's labels are never
read as one or touched. hive's markers (`hive:in-progress`,
`hive:needs-input`) sit beside the state label.

Who counts: a person with write access (`Access`, asked once per login),
or hive's own account. A person moves the ticket by changing its state
label; the newest `labeled` event says who. Comments from writers are
feedback; hive's own marked comments and bots never are. In github_app
mode, hive's own unmarked comments (`hive work comment`, posted as the
app) are feedback too, and the installation's grants say whether hive may
write. With no bound states (a plain `steps:` workflow) this is exactly
GitHubTickets.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import replace
from typing import Any
from urllib.parse import quote

from ..core.errors import HiveError
from ..work import comments as codec
from ..work import feedback
from ..work.feedback import Remark
from ..work.ports import Comment, ForgeApiError, PullRequest, Ticket, TicketStatus
from ..work.signals import Facts, LabelEvent, Review
from . import work_github
from .work_github import LABEL_PREFIX, Gh

WRITE = frozenset({"admin", "maintain", "write"})


class Access:
    """Who has write access to a repo; one call per login, then cached.
    `gh`: any client of Gh's shape (Gitea's too); `write`: the permission
    names that count as write access on that forge."""

    def __init__(self, gh: Any, repo: str, write: frozenset[str] = WRITE):
        self.gh = gh
        self.repo = repo
        self.write = write
        self._known: dict[str, bool] = {}

    def writer(self, login: str) -> bool:
        if login not in self._known:
            path = f"repos/{self.repo}/collaborators/{quote(login, safe='')}/permission"
            try:
                data = self.gh.api("GET", path) or {}
            except ForgeApiError as exc:
                if exc.status != 404:  # 403: hive's token may not ask; say so
                    raise HiveError(
                        f"cannot check whether @{login} has write access to "
                        f"{self.repo}: {exc}",
                        hint="hive's forge identity needs push access to the repo",
                    ) from exc
                data = {}  # not a collaborator
            self._known[login] = data.get("permission") in self.write
        return self._known[login]


def _app(gh: Any) -> bool:
    """Does `gh` act as a GitHub App (GiteaApi never does)?"""
    return getattr(gh, "identity", None) is not None


class GitHubStateTickets(work_github.GitHubTickets):
    """GitHubTickets that also hold a workflow state, feedback and signals."""

    def __init__(
        self, gh: Gh, repo: str, state_labels: Mapping[str, str] | None = None
    ):
        super().__init__(gh, repo)
        self.access = Access(gh, repo)
        self.overrides = dict(state_labels or {})
        self._labels: dict[str, str] = {}  # label -> bound state
        # The branch's pull requests, newest first (work_sources binds it).
        self.prs: Callable[[], list[PullRequest]] = list

    # -- states and labels ----------------------------------------------------

    def bind_states(self, names: Iterable[str]) -> None:
        self._labels = {self.label_of(name): name for name in names}

    @property
    def bound(self) -> bool:
        return bool(self._labels)

    def label_of(self, state: str) -> str:
        return self.overrides.get(state, LABEL_PREFIX + state)

    def _ticket(self, data: dict[str, Any]) -> Ticket:
        ticket = super()._ticket(data)
        if not self._labels:
            return ticket
        state = self._state_of(ticket.labels, int(data["number"]))
        return replace(ticket, state=state)

    def _state_of(self, labels: tuple[str, ...], number: int) -> str | None:
        held = [label for label in labels if label in self._labels]
        if len(held) > 1:  # two at once: the newest added wins
            newest = self.newest_label(str(number), held)
            if newest is None:  # an addition is not listed yet: never guess
                raise HiveError(
                    f"#{number} has state labels {', '.join(held)} and GitHub "
                    "does not list which came last yet",
                    hint="run again in a moment, or remove one of the labels",
                )
            held = [newest]
        return self._labels[held[0]] if held else None

    def raw_labels(self, ticket_id: str) -> list[str]:
        data = self.gh.api("GET", f"repos/{self.repo}/issues/{ticket_id}")
        return [label["name"] for label in data.get("labels") or ()]

    _raw_labels = raw_labels

    def newest_label(self, ticket_id: str, labels: list[str]) -> str | None:
        """Of `labels` (all on the issue), the one added last; None while
        GitHub does not list the addition of each yet."""
        newest = self._newest(ticket_id)
        seen = {
            label: newest[label][0]
            for label in labels
            if label in newest and newest[label][1]["event"] == "labeled"
        }
        return max(seen, key=seen.__getitem__) if len(seen) == len(labels) else None

    def _delete_label(self, ticket_id: str, label: str) -> None:
        base = f"repos/{self.repo}/issues/{ticket_id}/labels"
        self.gh.api("DELETE", f"{base}/{quote(label, safe='')}")

    def set_state(
        self,
        ticket_id: str,
        state: str,
        *,
        marker: TicketStatus | None = None,
        workflow: str | None = None,
    ) -> None:
        """The state's label and hive's marker; other state labels and
        hive's other status labels go. `workflow` is not stored."""
        want = [self.label_of(state)] + ([LABEL_PREFIX + marker] if marker else [])
        labels = self._raw_labels(ticket_id)
        for label in labels:
            ours = label in self._labels or work_github.status_label(label)
            if ours and label not in want:
                self._delete_label(ticket_id, label)
        for label in want:
            if label not in labels:
                self._add_label(ticket_id, label)

    def set_status(
        self, ticket_id: str, status: TicketStatus, *, workflow: str | None = None
    ) -> None:
        """A ticket that holds a state keeps it: only the marker changes
        (`ready` clears it), as for a local ticket."""
        labels = self._raw_labels(ticket_id) if self._labels else []
        if not any(label in self._labels for label in labels):
            super().set_status(ticket_id, status, workflow=workflow)
            return
        self.set_marker(ticket_id, None if status == "ready" else status, labels)

    def set_marker(
        self,
        ticket_id: str,
        marker: TicketStatus | None,
        labels: list[str],
        states: frozenset[str] = frozenset(),
    ) -> None:
        """Only hive's marker label changes (None: no marker); a state label
        stays. `labels`: the issue's labels now; `states`: state labels
        beside the bound ones (a backlog knows every workflow's)."""
        want = LABEL_PREFIX + marker if marker else None
        keep = states | set(self._labels)
        for label in labels:
            if work_github.status_label(label) and label not in keep and label != want:
                self._delete_label(ticket_id, label)
        if want and want not in labels:
            self._add_label(ticket_id, want)

    # -- comments ---------------------------------------------------------------

    def _raw_comments(self, ticket_id: str, prs: bool = True) -> list[dict[str, Any]]:
        items = self.gh.pages(f"repos/{self.repo}/issues/{ticket_id}/comments")
        for pr in self.prs() if prs else ():
            items += self.gh.pages(
                f"repos/{pr.repo or self.repo}/issues/{pr.number}/comments"
            )
        return items

    def _remark(self, item: dict[str, Any], me: int, writers: bool) -> Remark:
        user = item.get("user") or {}
        body = item.get("body") or ""
        found = codec.read_marker(body)
        marked = found is not None
        login = str(user.get("login") or "")
        person = not marked and user.get("type") != "Bot" and bool(login)
        # App mode: `hive work comment` posts as the app, unmarked.
        own_note = _app(self.gh) and not marked and user.get("id") == me
        return Remark(
            id=int(item["id"]),
            login=login,
            writer=writers and ((person and self.access.writer(login)) or own_note),
            hive=marked and user.get("id") == me,
            body=body,
            created=str(item.get("created_at") or ""),
            answer=self._answer_counts(found, user, me, writers),
        )

    def _answer_counts(
        self,
        found: tuple[str, Any] | None,
        user: dict[str, Any],
        me: int,
        writers: bool,
    ) -> bool:
        """An answer comment counts by hive's account or a writer (another
        machine's `hive work answer`); a reader's forged one never does."""
        if not found or found[0] != "answer":
            return False
        login = str(user.get("login") or "")
        if user.get("id") == me:
            return True
        return (
            writers
            and user.get("type") != "Bot"
            and bool(login)
            and self.access.writer(login)
        )

    def remarks(
        self, ticket_id: str, prs: bool = True, writers: bool = True
    ) -> list[Remark]:
        """The issue's comments and its PRs', oldest first."""
        items = self._raw_comments(ticket_id, prs)
        me = self.gh.viewer_id()
        found = [self._remark(item, me, writers) for item in items]
        return sorted(found, key=lambda r: r.id)

    def comments(self, ticket_id: str) -> list[Comment]:
        """Feedback: writers' comments, except replies to a question."""
        remarks = self.remarks(ticket_id)
        return feedback.feedback(remarks, skip=feedback.replies(remarks))

    def answers(
        self, ticket_id: str, quiet: float, now: float
    ) -> dict[tuple[str, int, int], str]:
        return feedback.answers(self.remarks(ticket_id), quiet=quiet, now=now)[0]

    def require_writer(self, what: str) -> None:
        """Refuse `what` when hive's own GitHub identity has no write
        access: its moves, comments and answers would not count. A GitHub
        App's write access is its installation's grants."""
        identity = getattr(self.gh, "identity", None)  # GiteaApi has none
        if identity is not None:
            if not identity.writes():
                raise HiveError(
                    f"the GitHub App cannot {what} in {self.repo}: its "
                    "installation lacks issues: write or pull_requests: write",
                    hint="give the app Issues and Pull requests write access, "
                    "then accept the new permissions on the installation",
                )
            return
        login = self.gh.viewer_login()
        if not self.access.writer(login):
            raise HiveError(
                f"@{login} cannot {what} in {self.repo}: it has no write access",
                hint="hive acts as the account gh is logged in to (`gh auth "
                "status`); use one with write access to the repo",
            )

    def post_answer(self, ticket_id: str, key: tuple[str, int, int], text: str) -> None:
        """hive's answer to an open question: it closes the question's reply
        window at once. If GitHub does not list the new comment yet, the run
        pauses again (the question is not posted twice) and the next run
        reads the answer."""
        self.require_writer("answer questions")
        work_github.Comments(self.gh, self.repo).create(
            int(ticket_id), feedback.answer_body(key, text)
        )

    def add_comment(self, ticket_id: str, text: str) -> Comment:
        """Feedback as a plain comment by hive's account (in token mode, the
        user's own). A hive marker would forge one of hive's comments."""
        if text.lstrip().startswith("<!-- hive:"):
            raise HiveError("a comment cannot start with a hive marker (`<!-- hive:`)")
        data = work_github.Comments(self.gh, self.repo).create(int(ticket_id), text)
        return Comment(
            int(data["id"]),
            text,
            str(data.get("created_at") or ""),
            url=str(data.get("html_url") or ""),
        )

    def post_once(self, ticket_id: str, kind: str, key: Any, body: str) -> bool:
        """Post hive's comment unless one of this kind and key exists."""
        if feedback.posted(
            self.remarks(ticket_id, prs=False, writers=False), kind, key
        ):
            return False
        work_github.Comments(self.gh, self.repo).create(int(ticket_id), body)
        return True

    # -- moves and signals ----------------------------------------------------

    def _label_events(self, number: int | str) -> list[dict[str, Any]]:
        """`labeled` and `unlabeled` events, oldest first."""
        events = self.gh.pages(f"repos/{self.repo}/issues/{number}/events")
        kinds = ("labeled", "unlabeled")
        return [e for e in events if e.get("event") in kinds and e.get("label")]

    def _newest(self, number: int | str) -> dict[str, tuple[int, dict[str, Any]]]:
        """Label -> (position, its newest labeled or unlabeled event). A label
        on the issue whose newest event is `unlabeled` was added again, and
        that addition is not listed yet: no older event speaks for it."""
        out = {}
        for index, event in enumerate(self._label_events(number)):
            out[event["label"]["name"]] = (index, event)
        return out

    def _labeled(self, number: int | str) -> list[dict[str, Any]]:
        """The `labeled` events that still stand: none of a label from before
        its newest `unlabeled` event."""
        events = self._label_events(number)
        removed = {
            e["label"]["name"]: i
            for i, e in enumerate(events)
            if e["event"] == "unlabeled"
        }
        return [
            e
            for i, e in enumerate(events)
            if e["event"] == "labeled" and i > removed.get(e["label"]["name"], -1)
        ]

    def _counts(self, user: dict[str, Any]) -> tuple[str, bool, bool]:
        """(login, writer, hive) of an actor."""
        login = str(user.get("login") or "")
        hive = user.get("id") == self.gh.viewer_id()
        person = user.get("type") != "Bot" and bool(login) and not hive
        return login, person and self.access.writer(login), hive

    def move_actor(self, ticket_id: str, state: str) -> tuple[str, bool, str] | None:
        """Who added the state's label last, whether that counts (hive or a
        writer), and when; None when no event says so (yet)."""
        newest = self._newest(ticket_id).get(self.label_of(state))
        if newest is None or newest[1]["event"] != "labeled":
            return None  # not listed yet, or only its removal is
        event = newest[1]
        login, writer, hive = self._counts(event.get("actor") or {})
        return login, writer or hive, str(event.get("created_at") or "")

    def signal_facts(self, ticket_id: str) -> Facts:
        """The issue's labels and labeled events, and the reviews of the
        ticket's newest PR."""
        events = []
        for e in self._labeled(ticket_id):
            login, writer, hive = self._counts(e.get("actor") or {})
            events.append(
                LabelEvent(e["label"]["name"], login, writer, hive, e["created_at"])
            )
        reviews = []
        prs = self.prs()
        if prs:
            path = f"repos/{prs[0].repo or self.repo}/pulls/{prs[0].number}/reviews"
            for r in self.gh.pages(path):
                login, writer, hive = self._counts(r.get("user") or {})
                state = str(r.get("state") or "").lower()
                reviews.append(
                    Review(state, login, writer, hive, r.get("submitted_at") or "")
                )
        labels = tuple(self._raw_labels(ticket_id))
        return Facts(labels, tuple(events), tuple(reviews))
