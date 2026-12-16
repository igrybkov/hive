"""What a run shows on the forge after each loop pass.

Always: the run's status comment, on stores that keep one. With
`work.forge_reports` (both off by default, so nothing changes unless set):

    reviews  each step's newest result with open findings becomes one PR
             review (COMMENT); hive's own threads that a newer result of
             the same step replaced are resolved and minimized as outdated
    checks   a commit status per step, `hive/<step path>`, on the PR's head;
             as a GitHub App, a check run per step instead, with the open
             findings as annotations
    thread_replies  with reviews: before hive resolves its own thread, it
             replies with the commit the newer result reviewed (GitHub)
    in_progress     with checks as a GitHub App: each step's check run
             starts as in_progress on the PR's head when the step starts
             (only when that head is the worktree's HEAD), and is completed
             with the step's result: in place when the result is about that
             commit, else as neutral "moved", the result getting its own run

Work happens only on passes where the run's results changed, and only once
a PR is open. Results recorded before the PR existed are posted then. Fix
commits stay local until a push, so the branch is pushed first when the
PR's head is behind the worktree. A forge failure is a warning: a report
never stops a run.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from ..config import get_settings
from ..core import proc
from ..core.errors import HiveError
from ..work import comments, engine, review, states
from ..work.artifacts import RECORD_KINDS, Artifact, ArtifactMeta
from ..work.ports import Forge, Key, PullRequest
from . import work_checks, work_states

GIT_TIMEOUT = 30


def _order(a: Artifact) -> tuple[int, int, int, int]:
    split = states.split_artifact_step(a.meta.step)
    visit = split[1] if split else 0
    return (visit, a.meta.epoch, a.meta.round, a.meta.attempt)


def latest_results(found: Sequence[Artifact]) -> dict[str, Artifact]:
    """Base path -> the newest pass/fail result of an agent step."""
    out: dict[str, Artifact] = {}
    for a in sorted(found, key=_order):
        if a.meta.kind == "agent" and a.meta.outcome in ("pass", "fail"):
            out[review.base_path(a.meta.step)] = a
    return out


def latest_steps(found: Sequence[Artifact]) -> dict[str, Artifact]:
    """Full step path -> its newest result (no records)."""
    out: dict[str, Artifact] = {}
    for a in sorted(found, key=_order):
        if a.meta.kind not in RECORD_KINDS:
            out[a.meta.step] = a
    return out


def _full(store: Any, found: Sequence[Artifact]) -> list[Artifact]:
    """Artifacts with full store paths: a states run's view drops the
    `<state>@<visit>/` prefix, which markers and contexts need."""
    if not isinstance(store, work_states.StateView):
        return list(found)
    return [
        a.model_copy(
            update={
                "meta": a.meta.model_copy(update={"step": store.prefix + a.meta.step})
            }
        )
        for a in found
    ]


def _open(a: Artifact) -> list:
    return [f for f in a.meta.findings if f.status == "open"]


@dataclass
class ForgeReports:
    """One per run (StepEnv.reports); `after_pass` is called from the loop."""

    forge: Forge | None = None
    branch: str = ""
    worktree: Path | None = None
    reviews: bool = False
    checks: bool = False
    progress: Callable[[str], None] = lambda line: None
    replies: bool = False  # work.forge_reports.thread_replies
    in_progress: bool = False  # work.forge_reports.in_progress
    _seen: frozenset[Key] = frozenset()  # artifact keys at the last report
    _statused: set[Key] = field(default_factory=set)  # results with a status
    # started check runs still in progress: key -> (sha, check run id)
    _running: dict[Key, tuple[str, int]] = field(default_factory=dict)
    _pushed: str = ""  # the sha this run's reports last pushed

    def after_pass(
        self,
        run_id: str,
        store: Any,
        found: Sequence[Artifact],
        current: Sequence[ArtifactMeta],
    ) -> None:
        self._status_comment(run_id, store, current)
        if self.forge is None or not (self.reviews or self.checks):
            return
        if self._running:  # every result, counted or not: none spins on
            self._finish_started(self.forge, _full(store, found))
        # Only results that count: a restart's dropped results must never
        # land on a newer commit before their steps run again.
        counted = {m.key for m in current}
        found = [a for a in found if a.meta.key in counted]
        keys = frozenset(a.meta.key for a in found)
        if keys == self._seen:
            return
        try:
            self._report(self.forge, _full(store, found))
        except HiveError as exc:
            self.progress(f"warning: could not report on the pull request: {exc}")
            return  # try again on the next pass
        self._seen = keys

    def after_stop(self, run_id: str, store: Any, model: Any) -> None:
        """The run ends after a batch (a stop cut a step short): one more
        pass, so its results reach the PR without a later run. Never
        raises: the run's own result stands."""
        try:
            found = store.all()
        except (HiveError, OSError) as exc:  # a file gone mid-read: local store
            self.progress(f"warning: could not report on the pull request: {exc}")
            return
        current = engine.current(model, [a.meta for a in found])
        self.after_pass(run_id, store, found, current)

    def _status_comment(self, run_id: str, store, metas) -> None:
        """Stores that can (forge) keep one status comment per run, edited.
        It shows the results that count now (engine.current)."""
        if not store.capabilities.status_comment:
            return
        text = comments.status_body(run_id, metas)
        try:
            store.put_status(run_id, text)
        except HiveError as exc:
            self.progress(f"warning: could not update the status comment: {exc}")

    def _report(self, forge: Any, found: list[Artifact]) -> None:
        """`forge` has the optional methods its capabilities name."""
        pr = forge.find_pr(self.branch)
        if pr is None:
            return
        caps = forge.capabilities
        latest = latest_results(found)
        posted: set[Key] = set()
        due: list[Artifact] = []
        if self.reviews and caps.line_comments:
            posted = forge.review_keys(pr)
            due = [a for a in latest.values() if _open(a) and a.meta.key not in posted]
        marks = caps.commit_statuses or caps.check_runs
        steps = latest_steps(found) if self.checks and marks else {}
        statuses = self._unposted(steps)
        wanted = {checked(a) for a in [*due, *statuses]} - {None}
        if wanted:
            pr = self._ensure_pushed(forge, pr, wanted)
        if statuses:  # only on this PR's commits, never a shared base
            ours = forge.pr_commits(pr) | {pr.head_sha}
            self._statused |= {a.meta.key for a in statuses if checked(a) not in ours}
            statuses = [a for a in statuses if checked(a) in ours]
        for a in due:
            title = f"{a.meta.step} · round {a.meta.round}, attempt {a.meta.attempt}"
            forge.post_review(pr, a.meta.key, _open(a), title)
            posted.add(a.meta.key)
        for a in statuses:
            self._mark(forge, pr, a)
        if posted and caps.thread_resolve:
            self._retire(forge, pr, latest)

    def _retire(self, forge: Any, pr: PullRequest, latest: dict[str, Artifact]) -> None:
        """Resolve hive's threads that a newer result replaced; with
        `replies`, each first gets a reply naming the commit it reviewed."""
        newest = {base: a.meta.key for base, a in latest.items()}
        old = review.superseded(forge.threads(pr), newest)
        if old:
            forge.retire(old, replies=_replies(old, latest) if self.replies else {})

    # -- in_progress check runs ----------------------------------------------

    def started(self, store: Any, runs: Sequence[engine.RunStep]) -> None:
        """A batch starts: with in_progress and checks on a check-run forge,
        an in_progress run per step on the PR's head, when that is the
        worktree's HEAD (nothing is pushed for it). Never raises."""
        forge = self.forge
        if forge is None or not (self.in_progress and self.checks):
            return
        if not forge.capabilities.check_runs:
            return
        try:
            pr = forge.find_pr(self.branch)
            head = self._head()
            if pr is None or not head or head not in (pr.head_sha, self._pushed):
                return
            prefix = store.prefix if isinstance(store, work_states.StateView) else ""
            for run in runs:
                path = prefix + run.path
                rid = forge.start_check(head, f"hive/{path}", pr.url)
                self._running[(path, run.round, run.attempt)] = (head, rid)
        except HiveError as exc:
            self.progress(f"warning: could not report on the pull request: {exc}")

    def settle(self, store: Any) -> None:
        """A batch's results are stored: complete the check runs it started,
        on every path (a loop, `hive work fix`'s @fix, a states run), even
        when the run ends right after. Never raises."""
        if not self._running or self.forge is None:
            return
        try:
            found = store.all()
        except (HiveError, OSError) as exc:
            self.progress(f"warning: could not report on the pull request: {exc}")
            return
        self._finish_started(self.forge, _full(store, found))

    def _finish_started(self, forge: Any, found: Sequence[Artifact]) -> None:
        """Complete each started run whose step has a result now: in place
        when the result is about that commit, else as `moved`. An entry is
        dropped only once its PATCH went through."""
        results = {a.meta.key: a for a in found if a.meta.key in self._running}
        if not results:
            return
        try:
            pr = forge.find_pr(self.branch)
            url = pr.url if pr is not None else ""
            for key, a in results.items():
                self._finish(forge, key, a, url)
        except HiveError as exc:
            self.progress(f"warning: could not report on the pull request: {exc}")

    def _finish(self, forge: Any, key: Key, a: Artifact, url: str) -> None:
        sha, rid = self._running[key]
        name, result = f"hive/{a.meta.step}", checked(a)
        if result == sha:
            text = review.status_of(a)[1]
            state = review.check_state(a)
            forge.post_check(sha, name, state, text, url, _open(a), run_id=rid)
            self._statused.add(key)  # its run is this one
        else:
            text = (
                f"Finished: the result is on {result[:12]}"
                if result
                else "Finished: the step left uncommitted work"
            )
            forge.post_check(sha, name, "moved", text, url, [], run_id=rid)
        del self._running[key]

    def _mark(self, forge: Any, pr: PullRequest, a: Artifact) -> None:
        """A check run (check_runs) or else a commit status for one result."""
        sha, name = checked(a), f"hive/{a.meta.step}"
        state, text = review.status_of(a)
        if forge.capabilities.check_runs:
            forge.post_check(sha, name, review.check_state(a), text, pr.url, _open(a))
        else:
            forge.post_status(sha, name, state, text, pr.url)
        self._statused.add(a.meta.key)

    def _unposted(self, steps: dict[str, Artifact]) -> list[Artifact]:
        """Step results with no status yet that checked a commit. Each goes
        once, on that commit: a result never lands on a commit it did not
        check (a later fix, a commit made by hand)."""
        out = []
        for a in steps.values():
            if a.meta.key in self._statused or self._awaiting(a):
                continue
            if checked(a) is None:  # uncommitted work: no commit to mark
                self._statused.add(a.meta.key)
            else:
                out.append(a)
        return out

    def _awaiting(self, a: Artifact) -> bool:
        """Its started run on the same commit is not completed yet (a failed
        PATCH): that run gets the result on a later pass, never a second run."""
        started = self._running.get(a.meta.key)
        return started is not None and started[0] == checked(a)

    def _ensure_pushed(
        self, forge: Any, pr: PullRequest, wanted: set[str]
    ) -> PullRequest:
        """Push the worktree's HEAD first when a report is about it (the
        loop's fix commits stay local until a push). Any other HEAD, such
        as a commit made by hand since, is never pushed by a report."""
        sha = self._head()
        if not sha or sha == pr.head_sha or sha not in wanted:
            return pr
        forge.push(self.worktree, self.branch)
        self._pushed = sha
        # The pushed commit: GitHub's PR head can lag a moment behind a push.
        return replace(pr, head_sha=sha)

    def _head(self) -> str | None:
        """The worktree's HEAD; None without a worktree or on a git error."""
        if self.worktree is None:
            return None
        head = proc.run(
            ["git", "-C", str(self.worktree), "rev-parse", "HEAD"],
            timeout=GIT_TIMEOUT,
            env=work_checks.git_env(self.worktree),
        )
        return head.stdout.strip() if head.ok else None


def _replies(threads: Sequence[Any], latest: dict[str, Artifact]) -> dict[str, str]:
    """Thread id -> hive's reply: the commit the newest result of the
    thread's step reviewed. None (uncommitted work): no reply."""
    out = {}
    for thread in threads:
        key = review.posted_key(thread.comments[0].body, "finding")
        newest = latest.get(review.base_path(key[0])) if key else None
        sha = checked(newest) if newest is not None else None
        if newest is not None and sha:
            out[thread.id] = review.reply_body(newest.meta.key, sha)
    return out


def checked(a: Artifact) -> str | None:
    """The commit a step's result is about: the repo after its commit
    (`tree`); None when it left uncommitted work."""
    tree = a.meta.tree
    return tree if tree and "+" not in tree else None


def for_run(
    forge: Forge | None, branch: str, worktree: Path, progress: Callable[[str], None]
) -> ForgeReports:
    cfg = get_settings().work.checked().forge_reports
    return ForgeReports(
        forge,
        branch,
        worktree,
        cfg.reviews,
        cfg.checks,
        progress=progress,
        replies=cfg.thread_replies,
        in_progress=cfg.in_progress,
    )


def starting(
    reports: ForgeReports | None,
    store: Any,
    runs: Sequence[engine.RunStep],
    progress: Callable[[str], None],
) -> None:
    """A batch starts: one progress line per step, then reports.started."""
    for run in runs:
        progress(f"→ {run.path} (round {run.round}, attempt {run.attempt})")
    if reports is not None:
        reports.started(store, runs)
