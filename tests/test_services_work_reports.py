"""work_reports.ForgeReports: what a run posts on the PR after each pass,
with a fake forge object (no gh, no git)."""

from __future__ import annotations

from dataclasses import dataclass, field, replace

import pytest

from hive_cli.core.errors import HiveError
from hive_cli.services import work_reports, work_states
from hive_cli.work.artifacts import Artifact, ArtifactMeta, Finding
from hive_cli.work.ports import ForgeCapabilities, PullRequest, StoreCapabilities

CAPS = ForgeCapabilities(line_comments=True, thread_resolve=True, commit_statuses=True)


@dataclass
class FakeForge:
    pr: PullRequest | None = None
    capabilities: ForgeCapabilities = CAPS
    posted: set = field(default_factory=set)
    calls: list = field(default_factory=list)
    fail: bool = False
    foreign: set = field(default_factory=set)  # commits not in the PR

    def find_pr(self, branch):
        self.calls.append(("find_pr", branch))
        if self.fail:
            raise HiveError("GitHub is down")
        return self.pr

    def push(self, worktree, branch):
        self.calls.append(("push", branch))
        self.pr = replace(self.pr, head_sha="new")

    def review_keys(self, pr):
        self.calls.append(("review_keys",))
        return set(self.posted)

    def post_review(self, pr, key, findings, title):
        self.calls.append(("post_review", key, pr.head_sha, [f.id for f in findings]))
        self.posted.add(key)

    def threads(self, pr):
        self.calls.append(("threads",))
        return []

    def retire(self, threads):
        self.calls.append(("retire", threads))

    def pr_commits(self, pr):
        self.calls.append(("pr_commits",))
        return {"old", "new"} - self.foreign

    def post_status(self, sha, context, state, description, url):
        self.calls.append(("status", sha, context, state))

    def post_check(self, sha, name, state, title, url, findings):
        self.calls.append(("check", sha, name, state, [f.id for f in findings]))

    def named(self, name):
        return [c for c in self.calls if c[0] == name]


class Store:
    capabilities = StoreCapabilities()


PR = PullRequest(12, "https://x/pull/12", True, "acme/widgets", head_sha="old")


def _a(
    step, kind="agent", outcome="fail", round_=1, findings=(), tree="old"
) -> Artifact:
    """A result; `tree`: the commit it checked (the runner's stamp)."""
    found = [
        Finding(id=f, path="a.py", line=1, severity="major", body="x") for f in findings
    ]
    meta = ArtifactMeta(ticket="t", workflow="w", step=step, kind=kind, round=round_,
                        attempt=1, outcome=outcome, findings=found,
                        tree=tree)  # fmt: skip
    return Artifact(meta=meta, body="## Summary\n\nDid it.\n")


def _reports(forge, monkeypatch, head="old", reviews=True, checks=False):
    progress = []
    r = work_reports.ForgeReports(forge, "b", None, reviews, checks, progress.append)
    monkeypatch.setattr(r, "_ensure_pushed", lambda f, pr, w: _push(f, pr, w, head))
    return r, progress


def _push(forge, pr, wanted, head):
    """_ensure_pushed with the worktree's HEAD at `head`."""
    if head != pr.head_sha and head in wanted:
        forge.push(None, "b")
        return replace(pr, head_sha=head)
    return pr


def _pass(r, store, found):
    """A loop pass where every result counts."""
    r.after_pass("run", store, found, [a.meta for a in found])


def test_flags_off_make_no_forge_calls(monkeypatch):
    forge = FakeForge(PR)
    r, _ = _reports(forge, monkeypatch, reviews=False, checks=False)
    _pass(r, Store(), [_a("review", findings=["F1"])])
    assert forge.calls == []


def test_a_review_is_posted_once(monkeypatch):
    forge = FakeForge(PR)
    r, _ = _reports(forge, monkeypatch)
    found = [_a("review", findings=["F1"])]
    _pass(r, Store(), found)
    assert forge.named("post_review") == [
        ("post_review", ("review", 1, 1), "old", ["F1"])
    ]
    calls = len(forge.calls)
    _pass(r, Store(), found)  # same keys: nothing to do
    assert len(forge.calls) == calls
    fresh, _ = _reports(forge, monkeypatch)  # another process: GitHub says posted
    _pass(fresh, Store(), found)
    assert len(forge.named("post_review")) == 1
    assert forge.named("threads")  # it checks for threads to retire


def test_results_before_the_pr_are_posted_once_it_exists(monkeypatch):
    forge = FakeForge(None)
    r, _ = _reports(forge, monkeypatch)
    _pass(r, Store(), [_a("review", findings=["F1"])])
    assert forge.named("post_review") == []
    forge.pr = PR
    _pass(r, Store(), [_a("review", findings=["F1"]), _a("x", "shell")])
    assert len(forge.named("post_review")) == 1


def test_only_the_newest_result_of_a_step_is_posted(monkeypatch):
    forge = FakeForge(PR)
    r, _ = _reports(forge, monkeypatch)
    found = [_a("review", findings=["F1"]), _a("review", round_=2, findings=["F2"])]
    _pass(r, Store(), found)
    assert [c[1] for c in forge.named("post_review")] == [("review", 2, 1)]


def test_push_first_when_the_worktree_is_ahead(monkeypatch):
    forge = FakeForge(PR)
    r, _ = _reports(forge, monkeypatch, head="new")
    _pass(r, Store(), [_a("review", findings=["F1"], tree="new")])
    names = [c[0] for c in forge.calls]
    assert names.index("push") < names.index("post_review")
    assert forge.named("post_review")[0][2] == "new"


def test_no_push_when_nothing_is_due(monkeypatch):
    forge = FakeForge(PR)
    r, _ = _reports(forge, monkeypatch, head="new")
    _pass(r, Store(), [_a("review", outcome="pass")])
    assert forge.named("push") == []


def test_ensure_pushed_compares_head(monkeypatch, tmp_path):
    from hive_cli.core import proc

    forge = FakeForge(PR)
    r = work_reports.ForgeReports(forge, "b", tmp_path, True, False)
    seen = []

    def run(argv, **kw):
        seen.append(argv)
        return proc.Result(tuple(argv), 0, "old\n", "")

    monkeypatch.setattr(work_reports.proc, "run", run)
    assert r._ensure_pushed(forge, PR, {"old"}) is PR
    assert forge.named("push") == []
    monkeypatch.setattr(
        work_reports.proc, "run", lambda argv, **kw: proc.Result((), 0, "new\n", "")
    )
    monkeypatch.setattr(forge, "push", lambda wt, b: forge.calls.append(("push",)))
    assert r._ensure_pushed(forge, PR, {"old"}) is PR  # HEAD is no report's
    assert forge.named("push") == []
    pushed = r._ensure_pushed(forge, PR, {"new"})  # GitHub still shows the old head
    assert forge.named("push") and pushed.head_sha == "new"
    assert seen[0][-2:] == ["rev-parse", "HEAD"]


def test_a_forge_error_is_a_warning(monkeypatch):
    forge = FakeForge(PR, fail=True)
    r, progress = _reports(forge, monkeypatch)
    _pass(r, Store(), [_a("review", findings=["F1"])])
    assert progress == ["warning: could not report on the pull request: GitHub is down"]
    forge.fail = False
    _pass(r, Store(), [_a("review", findings=["F1"])])  # retried
    assert len(forge.named("post_review")) == 1


def test_statuses_once_per_result_and_none_for_records(monkeypatch):
    forge = FakeForge(PR)
    r, _ = _reports(forge, monkeypatch, reviews=False, checks=True)
    found = [_a("implement", outcome="pass"), _a("@restart", kind="restart",
             outcome="pass")]  # fmt: skip
    _pass(r, Store(), found)
    assert forge.named("status") == [("status", "old", "hive/implement", "success")]
    found.append(_a("verify/gate", kind="shell"))
    _pass(r, Store(), found)
    assert forge.named("status")[1:] == [
        ("status", "old", "hive/verify/gate", "failure")
    ]
    assert forge.named("review_keys") == []  # reviews are off


def test_a_states_run_uses_full_paths(monkeypatch):
    forge = FakeForge(PR)
    r, _ = _reports(forge, monkeypatch, checks=True)

    class Inner:
        capabilities = StoreCapabilities()

    view = work_states.StateView(Inner(), "dev", 2)
    _pass(r, view, [_a("verify/review", findings=["F1"])])
    assert forge.named("post_review")[0][1] == ("dev@2/verify/review", 1, 1)
    assert forge.named("status")[0][2] == "hive/dev@2/verify/review"


def test_the_status_comment_is_kept_without_a_forge():
    class Comments:
        capabilities = StoreCapabilities(status_comment=True)
        texts: list = []

        def put_status(self, run_id, text):
            self.texts.append((run_id, text))

    store = Comments()
    work_reports.ForgeReports().after_pass("run", store, [], [])
    assert store.texts and store.texts[0][0] == "run"


@pytest.mark.parametrize("flag", ["reviews", "checks"])
def test_for_run_reads_the_config(flag, monkeypatch, tmp_path):
    from hive_cli.config import reset_settings

    monkeypatch.setenv("HIVE_WORK_FORGE_REPORTS", f'{{"{flag}": true}}')
    reset_settings()
    try:
        r = work_reports.for_run(None, "b", tmp_path, print)
    finally:
        reset_settings()
    assert getattr(r, flag) is True


def test_results_a_restart_dropped_are_not_reported(monkeypatch):
    forge = FakeForge(PR)
    r, _ = _reports(forge, monkeypatch, checks=True)
    old = _a("review", findings=["F1"])
    r.after_pass("run", Store(), [old], [])  # nothing counts now
    assert forge.calls == []
    r.after_pass("run", Store(), [old], [old.meta])
    assert len(forge.named("post_review")) == 1


def test_a_status_goes_on_the_commit_its_step_checked(monkeypatch):
    """A later commit (a fix, one made by hand) never gets an older result,
    and a commit no result is about is never pushed."""
    forge = FakeForge(PR)
    r, _ = _reports(forge, monkeypatch, head="by-hand", reviews=False, checks=True)
    _pass(r, Store(), [_a("gate", kind="shell", outcome="pass", tree="old")])
    assert forge.named("status") == [("status", "old", "hive/gate", "success")]
    assert forge.named("push") == []


def test_no_status_on_a_commit_outside_the_pr(monkeypatch):
    """A step that changed nothing checked the shared base commit: other
    tickets share it, so it gets no status."""
    forge = FakeForge(PR, foreign={"base"})
    r, _ = _reports(forge, monkeypatch, reviews=False, checks=True)
    found = [_a("plan", kind="shell", outcome="pass", tree="base"),
             _a("gate", kind="shell", outcome="pass", tree="old")]  # fmt: skip
    _pass(r, Store(), found)
    assert forge.named("status") == [("status", "old", "hive/gate", "success")]
    _pass(r, Store(), [*found, _a("x", kind="shell", tree="old")])
    assert [c[2] for c in forge.named("status")] == ["hive/gate", "hive/x"]


def test_uncommitted_results_get_no_status(monkeypatch):
    forge = FakeForge(PR)
    r, _ = _reports(forge, monkeypatch, reviews=False, checks=True)
    _pass(r, Store(), [_a("gate", kind="shell", tree="old+abc123")])
    assert forge.named("status") == []


def test_checks_alone_post_no_reviews(monkeypatch):
    forge = FakeForge(PR)
    r, _ = _reports(forge, monkeypatch, reviews=False, checks=True)
    _pass(r, Store(), [_a("review", findings=["F1"])])
    assert forge.named("post_review") == [] and forge.named("threads") == []
    assert forge.named("status") == [("status", "old", "hive/review", "failure")]


CHECKS = ForgeCapabilities(line_comments=True, thread_resolve=True, check_runs=True)


def test_check_runs_replace_statuses(monkeypatch):
    forge = FakeForge(PR, CHECKS)
    r, _ = _reports(forge, monkeypatch, reviews=False, checks=True)
    found = [_a("verify/review", findings=["F1", "F2"]), _a("verify/gate", "shell")]
    _pass(r, Store(), found)
    assert forge.named("check") == [
        ("check", "old", "hive/verify/review", "failure", ["F1", "F2"]),
        ("check", "old", "hive/verify/gate", "failure", []),
    ]
    assert forge.named("status") == []
    _pass(r, Store(), [*found, _a("verify/review", outcome="pass", round_=2)])
    assert forge.named("check")[-1] == (
        "check",
        "old",
        "hive/verify/review",
        "success",
        [],
    )
    assert len(forge.named("check")) == 3  # each result once


def test_check_runs_and_statuses_both_on_still_mark_once(monkeypatch):
    caps = replace(CHECKS, commit_statuses=True)
    forge = FakeForge(PR, caps)
    r, _ = _reports(forge, monkeypatch, reviews=False, checks=True)
    _pass(r, Store(), [_a("verify/gate", "shell")])
    assert len(forge.named("check")) == 1 and forge.named("status") == []


def test_a_stopped_result_is_sent_as_stopped(monkeypatch):
    forge = FakeForge(PR, CHECKS)
    r, _ = _reports(forge, monkeypatch, reviews=False, checks=True)
    a = _a("verify/review", outcome="error")
    a = a.model_copy(
        update={"meta": a.meta.model_copy(update={"error_kind": "stopped"})}
    )
    _pass(r, Store(), [a])
    assert forge.named("check") == [
        ("check", "old", "hive/verify/review", "stopped", [])
    ]


@pytest.mark.parametrize(
    "error", [HiveError("GitHub is down"), FileNotFoundError("GitHub is down")]
)
def test_after_stop_never_raises_on_a_store_error(monkeypatch, error):
    class Broken(Store):
        def all(self):
            raise error

    forge = FakeForge(PR, CHECKS)
    r, progress = _reports(forge, monkeypatch, reviews=False, checks=True)
    r.after_stop("run", Broken(), model=None)  # the run's own result stands
    assert forge.calls == []
    assert progress and "GitHub is down" in progress[0]
