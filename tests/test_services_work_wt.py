"""services/work_wt.py: a worktree's active run, and ending it."""

from __future__ import annotations

import os
import socket
import time
from pathlib import Path

import pytest

from hive_cli.config import reset_settings
from hive_cli.core.cancel import Cancel, CancelGroup
from hive_cli.core.errors import HiveError
from hive_cli.services import work_chat, work_github, work_local, work_stops, work_wt
from hive_cli.services.work_wt import ActiveRun
from hive_cli.work.ports import Claim

WT = Path("/nowhere/wt")  # the worktree: only a chat take's path compares it


@pytest.fixture
def root(temp_git_repo):
    root = work_local.work_root(temp_git_repo)
    tickets = work_local.LocalTickets(root / "tickets")
    tickets.create("Add greeting", "x")  # local:1
    for _ in range(11):
        tickets.create("Other", "y")  # local:2 .. local:12
    return root


def _claims(root, tid="1"):
    return work_local.LocalTickets(root / "tickets").claims(tid)


def test_ticket_of_branch_local_and_gh_and_local_1_vs_12(
    temp_git_repo, root, monkeypatch
):
    of = work_wt.ticket_of_branch
    assert of("local-1-add-greeting", temp_git_repo) == "local:1"
    assert of("local-12-other", temp_git_repo) == "local:12"
    assert of("feature-x", temp_git_repo) is None
    monkeypatch.setattr(work_wt.work_sources, "origin_repo", lambda repo: "o/r")
    assert of("gh-10-fix-it", temp_git_repo) == "gh:o/r#10"
    monkeypatch.setattr(work_wt.work_sources, "origin_repo", lambda repo: None)
    assert of("gh-10-fix-it", temp_git_repo) is None


def test_a_live_local_runner_claim_from_this_pid_gives_an_active_run(
    temp_git_repo, root
):
    _claims(root).acquire(work_local.owner_id("r1"), "implement", 60)
    got = work_wt.active_run("local-1-add-greeting", temp_git_repo, WT)
    assert got == ActiveRun(
        "local:1", "local-1-add-greeting", "implement", os.getpid(), None
    )


def test_a_chat_claim_gives_the_take_id(temp_git_repo, root):
    _claims(root).acquire(work_chat.chat_owner("tk1"), "planning", 60)
    got = work_wt.active_run("local-1-add-greeting", temp_git_repo, WT)
    assert got is not None
    assert (got.pid, got.take_id) == (None, "tk1")


def test_a_claim_of_another_host_gives_none(temp_git_repo, root):
    _claims(root).acquire("elsewhere:4242:r1", "implement", 60)
    assert work_wt.active_run("local-1-add-greeting", temp_git_repo, WT) is None
    _claims(root).release(_claims(root).read())
    _claims(root).acquire("elsewhere:chat:tk", "planning", 60)
    assert work_wt.active_run("local-1-add-greeting", temp_git_repo, WT) is None


def test_a_stale_claim_gives_none(temp_git_repo, root):
    _claims(root).acquire(f"{socket.gethostname()}:9999999:r1", "implement", 60)
    assert work_wt.active_run("local-1-add-greeting", temp_git_repo, WT) is None


def test_no_ticket_for_the_branch_gives_none(temp_git_repo, root):
    assert work_wt.active_run("feature-x", temp_git_repo, WT) is None


def test_no_claim_gives_none(temp_git_repo, root):
    assert work_wt.active_run("local-1-add-greeting", temp_git_repo, WT) is None


class FakeClaims:
    """An issue's claims, read without GitHub."""

    def __init__(self, claim=None):
        self.claim, self.refs = claim, []

    def read(self):
        return self.claim

    def stale(self, claim):
        return claim.expires < time.time()


def _gh_claims(monkeypatch, claim=None):
    fake = FakeClaims(claim)

    def opened(ref, main_repo):
        fake.refs.append(ref)
        return fake

    monkeypatch.setattr(work_wt.work_sources, "origin_repo", lambda repo: "o/r")
    monkeypatch.setattr(work_wt, "github_claims", opened)
    return fake


def test_a_github_runner_is_found_through_its_stop_socket(temp_git_repo, monkeypatch):
    _gh_claims(monkeypatch)
    with work_stops.serving("run1", CancelGroup(Cancel()), "gh:O/R#10") as warning:
        assert warning is None
        got = work_wt.active_run("gh-10-fix", temp_git_repo, WT)
        other = work_wt.active_run("gh-11-fix", temp_git_repo, WT)
    assert got == ActiveRun("gh:o/r#10", "gh-10-fix", "", os.getpid(), None)
    assert other is None


def test_a_github_chat_take_with_no_runner_socket_is_found_on_the_issue(
    temp_git_repo, monkeypatch
):
    owner = work_chat.chat_owner("tk9")
    fake = _gh_claims(
        monkeypatch,
        Claim(owner, "dev@1/implement", time.time() + 60, extra={"mode": "chat"}),
    )
    got = work_wt.active_run("gh-10-fix", temp_git_repo, WT)
    assert got == ActiveRun("gh:o/r#10", "gh-10-fix", "dev@1/implement", None, "tk9")
    assert fake.refs == ["gh:o/r#10"]


def test_a_github_claim_of_another_host_or_stale_gives_none(temp_git_repo, monkeypatch):
    later = time.time() + 60
    _gh_claims(monkeypatch, Claim("elsewhere:chat:tk", "s", later))
    assert work_wt.active_run("gh-10-fix", temp_git_repo, WT) is None
    mine = work_chat.chat_owner("tk")
    _gh_claims(monkeypatch, Claim(mine, "s", time.time() - 1))
    assert work_wt.active_run("gh-10-fix", temp_git_repo, WT) is None


def test_a_github_runner_claim_no_socket_confirms_is_unconfirmed(
    temp_git_repo, monkeypatch
):
    owner = work_local.owner_id("r1")
    _gh_claims(monkeypatch, Claim(owner, "dev@1/impl", time.time() + 60))
    got = work_wt.active_run("gh-10-fix", temp_git_repo, WT)
    assert got is not None
    assert (got.pid, got.confirmed) == (os.getpid(), False)


def test_ending_an_unconfirmed_github_runner_goes_through_work_control():
    """work_control.stop asks the runner to confirm; it refuses here, so
    nothing is signalled and the delete is refused."""
    sent, asked = [], []

    def stop(ref, repo, kill):
        asked.append(ref)
        raise HiveError(f"{ref}: no runner of run r1 on this host confirms it")

    with pytest.raises(HiveError, match="confirms"):
        work_wt.end_run(
            ActiveRun("gh:o/r#10", "b", "", os.getpid(), None, confirmed=False),
            None,
            stop=stop,
            kill=lambda pid, sig: sent.append((pid, sig)),
        )
    assert asked == ["gh:o/r#10"] and sent == []


def test_a_github_claim_read_failure_is_a_claim_check_error(temp_git_repo, monkeypatch):
    class Down(FakeClaims):
        def read(self):
            raise work_github.GhError("gh api: 502")

    monkeypatch.setattr(work_wt.work_sources, "origin_repo", lambda repo: "o/r")
    monkeypatch.setattr(work_wt, "github_claims", lambda ref, repo: Down())
    with pytest.raises(work_wt.ClaimCheckError, match="could not read the claim"):
        work_wt.active_run("gh-10-fix", temp_git_repo, WT)


def test_a_chat_take_in_another_worktree_on_this_host_gives_none(
    temp_git_repo, monkeypatch, tmp_path
):
    owner = work_chat.chat_owner("tk9")
    extra = {"mode": "chat", "worktree": str(tmp_path / "other-clone" / "gh-10-fix")}
    _gh_claims(monkeypatch, Claim(owner, "s", time.time() + 60, extra=extra))
    here = tmp_path / "here" / "gh-10-fix"
    assert work_wt.active_run("gh-10-fix", temp_git_repo, here) is None
    extra = {"mode": "chat", "worktree": str(here)}
    _gh_claims(monkeypatch, Claim(owner, "s", time.time() + 60, extra=extra))
    got = work_wt.active_run("gh-10-fix", temp_git_repo, here)
    assert got is not None and got.take_id == "tk9"


def test_a_chat_take_in_this_worktree_counts_after_parent_dir_changed(
    temp_git_repo, monkeypatch, tmp_path
):
    """The take's worktree is where git has it, not where a new worktree
    would go under the current `worktrees.parent_dir`."""
    real = tmp_path / "old-parent" / "gh-10-fix"
    extra = {"mode": "chat", "worktree": str(real)}
    owner = work_chat.chat_owner("tk9")
    _gh_claims(monkeypatch, Claim(owner, "s", time.time() + 60, extra=extra))
    monkeypatch.setenv("HIVE_WORKTREES_PARENT_DIR", str(tmp_path / "new" / "{branch}"))
    reset_settings()
    got = work_wt.active_run("gh-10-fix", temp_git_repo, real)
    assert got is not None and got.take_id == "tk9"


def test_github_claims_reads_the_ticket_issue(temp_git_repo):
    claims = work_wt.github_claims("gh:o/r#10", temp_git_repo)
    assert claims.number == 10


class Pid:
    """A pid that dies after `stops` checks."""

    def __init__(self, stops=None):
        self.stops, self.checks = stops, 0

    def __call__(self, pid):
        self.checks += 1
        return self.stops is None or self.checks <= self.stops


def test_end_run_stops_and_waits():
    stopped = []
    alive = Pid(stops=3)
    work_wt.end_run(
        ActiveRun("local:1", "b", "s", 42, None),
        None,
        alive=alive,
        sleep=lambda s: None,
        stop=lambda ref, repo: stopped.append(ref),
    )
    assert stopped == ["local:1"]
    assert alive.checks == 4


def test_end_run_signals_a_github_runner_directly():
    kills = []
    work_wt.end_run(
        ActiveRun("gh:o/r#1", "b", "", 42, None),
        None,
        alive=Pid(stops=0),
        sleep=lambda s: None,
        stop=lambda *a: pytest.fail("no forge call"),
        kill=lambda pid, sig: kills.append(pid),
    )
    assert kills == [42]


def test_end_run_times_out_with_an_error():
    with pytest.raises(HiveError) as exc:
        work_wt.end_run(
            ActiveRun("local:1", "b", "s", 42, None),
            None,
            wait_s=1.0,
            alive=Pid(),
            sleep=lambda s: None,
            stop=lambda ref, repo: None,
        )
    assert "did not stop within 1 s" in str(exc.value)
    assert "\n" not in str(exc.value)


def test_end_run_releases_a_chat_take():
    released = []
    work_wt.end_run(
        ActiveRun("local:1", "b", "s", None, "tk1"),
        "repo",
        release=lambda ref, repo, take: released.append((ref, take)),
        stop=lambda *a: pytest.fail("not a runner"),
    )
    assert released == [("local:1", "tk1")]


def test_claims_of_this_mac_before_a_rename_are_active(
    temp_git_repo, root, renamed_mac
):
    """Ticket local:27: claims written under the Mac's old gethostname()."""
    _claims(root).acquire("mac.local:chat:tk1", "planning", 60)
    got = work_wt.active_run("local-1-add-greeting", temp_git_repo, WT)
    assert got is not None and got.take_id == "tk1"
    _claims(root).release(_claims(root).read())
    _claims(root).acquire(f"mac.local:{os.getpid()}:r1", "implement", 60)
    got = work_wt.active_run("local-1-add-greeting", temp_git_repo, WT)
    assert got is not None and got.pid == os.getpid()
