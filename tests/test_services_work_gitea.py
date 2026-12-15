"""Gitea tickets, claims and the forge's push, PR, WIP draft and ready.

FakeGitea stands in for the server (no network); git runs for real
against a bare origin.
"""

from __future__ import annotations

import subprocess

import pytest
from gitea_fake import install

from hive_cli.core.errors import HiveError
from hive_cli.services import work_gitea, work_github_claims, work_github_states
from hive_cli.services.work_gitea_api import GiteaApi
from hive_cli.work.ports import ClaimTaken

REPO = "acme/widgets"


@pytest.fixture
def fake(monkeypatch):
    return install(monkeypatch)


def client() -> GiteaApi:
    return GiteaApi("https://g.test", "dummy-token")


def tickets() -> work_gitea.GiteaTickets:
    return work_gitea.GiteaTickets(client(), REPO)


class TestWip:
    @pytest.mark.parametrize(
        ("title", "wip"),
        [("WIP: x", True), ("wip: x", True), ("[WIP] x", True), ("[wip]x", True),
         ("x WIP:", False), ("feat: x", False)],
    )  # fmt: skip
    def test_is_wip(self, title, wip):
        assert work_gitea.is_wip(title) is wip

    def test_strip_wip(self):
        assert work_gitea.strip_wip("WIP: feat: x") == "feat: x"
        assert work_gitea.strip_wip("[WIP] feat: x") == "feat: x"
        assert work_gitea.strip_wip("feat: x") == "feat: x"

    def test_ticket_ref(self):
        assert work_gitea.ticket_ref("acme/widgets", 7) == "gitea:acme/widgets#7"


class TestTickets:
    def test_get(self, fake):
        fake.add_label(7, "hive:in-progress")
        fake.add_label(7, "bug")
        t = tickets().get("7")
        assert t.ref == "gitea:acme/widgets#7"
        assert t.id == "7"
        assert t.source == "gitea"
        assert t.title == "Add greeting"
        assert t.status == "in-progress"
        assert t.labels == ("hive:in-progress", "bug")
        assert t.url == "https://g.test/acme/widgets/issues/7"

    def test_get_issue_says_whether_it_is_open(self, fake):
        fake.issues[7]["state"] = "closed"
        assert tickets().get_issue("7")[1] is False

    def test_a_pull_request_is_refused(self, fake):
        fake.issues[7]["pull_request"] = {"merged": False, "draft": False}
        with pytest.raises(HiveError, match="pull request") as info:
            tickets().get("7")
        assert info.value.hint

    def test_a_missing_issue(self, fake):
        with pytest.raises(HiveError, match="no issue 99 in acme/widgets"):
            tickets().get("99")

    def test_set_status_swaps_only_hives_label(self, fake):
        fake.add_label(7, "hive:in-progress")
        fake.add_label(7, "bug")
        fake.add_label(7, "hive:triage")
        in_progress = next(
            x["id"] for x in fake.issues[7]["labels"] if x["name"] == "hive:in-progress"
        )
        tickets().set_status("7", "needs-input")
        assert fake.labels(7) == ["bug", "hive:triage", "hive:needs-input"]
        deletes = [p for m, p in fake.calls if m == "DELETE"]
        assert deletes == [f"repos/acme/widgets/issues/7/labels/{in_progress}"]
        (created,) = [b for m, p, b in fake.bodies_sent if p.endswith("/labels")
                      and m == "POST" and "name" in b]  # fmt: skip
        assert created == {"name": "hive:needs-input", "color": "#5319e7",
                           "description": "hive work"}  # fmt: skip

    def test_set_status_again_only_reads(self, fake):
        t = tickets()
        t.set_status("7", "needs-input")
        before = len(fake.writes())
        t.set_status("7", "needs-input")
        assert len(fake.writes()) == before

    def test_a_label_someone_else_made_meanwhile(self, fake):
        t = tickets()
        t._repo_labels()  # cached before the other runner made it
        fake._new_label("hive:done", "5319e7")
        t.set_status("7", "done")
        assert fake.labels(7) == ["hive:done"]
        assert fake.count("POST", r"repos/acme/widgets/labels$") == 1

    def test_list_filters_by_status_and_asks_for_issues(self, fake):
        fake.add_label(7, "hive:ready")
        issue = dict(fake.issues[7], number=8, labels=[], title="Other")
        fake.issues[8] = issue
        assert [t.id for t in tickets().list("ready")] == ["7", "8"]
        assert [t.id for t in tickets().list("done")] == []
        (query,) = [q for (m, p), q in zip(fake.calls, fake.queries, strict=True)
                    if p == "repos/acme/widgets/issues"][:1]  # fmt: skip
        assert query["type"] == ["issues"]
        assert query["state"] == ["open"]

    def test_bind_states_refuses_before_any_write(self, fake):
        with pytest.raises(HiveError, match="states") as info:
            tickets().bind_states(["dev", "review"])
        assert "steps" in (info.value.hint or "")
        assert fake.writes() == []


class TestClaims:
    def claims(self, host="h1"):
        return work_github_claims.GitHubClaims(
            client(), REPO, 7, host=host, sleep=lambda s: None
        )

    def test_acquire_read_renew_release(self, fake):
        c = self.claims()
        claim = c.acquire("h1:1:r", "implement", 600)
        assert c.read().owner == "h1:1:r"
        with pytest.raises(ClaimTaken):
            self.claims("h2").acquire("h2:2:r", "implement", 600)
        before = fake.count("PATCH", r"issues/comments/\d+$")
        c.renew(claim, 600, step="review")
        assert fake.count("PATCH", r"issues/comments/\d+$") == before + 1
        assert c.read().step == "review"
        c.release(claim)
        assert c.read() is None

    def test_only_hives_own_comments_count(self, fake):
        c = self.claims()
        claim = c.acquire("h1:1:r", "implement", 600)
        body = fake.bodies(7)[-1].replace("h1:1:r", "mallory")
        fake.comment(7, body, "alice")
        assert c.read().owner == claim.owner


class TestAccess:
    def test_owner_and_write_count_read_does_not(self, fake):
        access = work_github_states.Access(client(), REPO, work_gitea.GITEA_WRITE)
        assert access.writer("alice")
        assert access.writer("owner")
        assert not access.writer("bob")
        assert not access.writer("nobody")


@pytest.fixture
def repo(repo_with_origin, monkeypatch):
    subprocess.run(["git", "config", "commit.gpgsign", "false"],
                   cwd=repo_with_origin, check=True)  # fmt: skip
    return repo_with_origin


def origin_of(repo) -> str:
    out = subprocess.run(["git", "remote", "get-url", "origin"], cwd=repo,
                         capture_output=True, text=True, check=True)  # fmt: skip
    return out.stdout.strip()


def branch_with_commit(repo, name="gitea-7-add-greeting") -> None:
    subprocess.run(["git", "checkout", "-qb", name], cwd=repo, check=True)
    (repo / "feature.py").write_text("print('hi')\n")
    subprocess.run(["git", "add", "feature.py"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "feat"], cwd=repo, check=True)


class TestForge:
    @pytest.fixture
    def forge(self, fake, repo):
        fake.origin = origin_of(repo)
        branch_with_commit(repo)
        f = work_gitea.GiteaForge(client(), REPO)
        f.push(repo, "gitea-7-add-greeting")
        return f

    def test_open_a_draft_with_the_wip_prefix(self, fake, forge):
        pr = forge.open_pr("gitea-7-add-greeting", "main", "feat: x", "body", True)
        assert pr.draft
        assert pr.number == 12
        assert pr.repo == REPO
        assert pr.head_sha
        assert pr.url == "https://g.test/acme/widgets/pulls/12"
        (sent,) = [b for m, p, b in fake.bodies_sent if p == "repos/acme/widgets/pulls"]
        assert sent["title"] == "WIP: feat: x"
        assert "draft" not in sent

    def test_open_a_ready_pr(self, fake, forge):
        pr = forge.open_pr("gitea-7-add-greeting", "main", "feat: x", "body", False)
        assert not pr.draft
        assert fake.pulls[0]["title"] == "feat: x"

    def test_find_pr_ignores_other_branches_and_closed_ones(self, fake, forge):
        forge.open_pr("gitea-7-add-greeting", "main", "feat: x", "", True)
        fake.pulls[0]["state"] = "closed"
        other = dict(fake.pulls[0], number=13, state="open")
        other["head"] = dict(other["head"], ref="someone-else")
        fake.pulls.append(other)
        fresh = work_gitea.GiteaForge(client(), REPO)
        assert fresh.find_pr("gitea-7-add-greeting") is None
        assert [p.number for p in fresh.prs("gitea-7-add-greeting")] == [12]

    def test_a_pr_from_a_fork_with_the_same_branch_name_is_not_ours(self, fake, forge):
        forge.open_pr("gitea-7-add-greeting", "main", "feat: x", "", True)
        fork = dict(fake.pulls[0], number=13)
        fork["head"] = dict(fork["head"], repo={"full_name": "mallory/widgets"})
        fake.pulls.append(fork)
        gone = dict(fake.pulls[0], number=14)
        gone["head"] = dict(gone["head"], repo=None)  # a deleted fork
        fake.pulls.append(gone)
        fresh = work_gitea.GiteaForge(client(), REPO)
        assert [p.number for p in fresh.prs("gitea-7-add-greeting")] == [12]

    @pytest.mark.parametrize("prefix", ["WIP: ", "[WIP] "])
    def test_mark_ready_strips_the_prefix(self, fake, forge, prefix):
        forge.open_pr("gitea-7-add-greeting", "main", "feat: x", "", False)
        fake.pulls[0]["title"] = prefix + "feat: x"
        fake.pulls[0]["draft"] = True
        fresh = work_gitea.GiteaForge(client(), REPO)
        pr = fresh.find_pr("gitea-7-add-greeting")
        assert pr is not None and pr.draft
        fresh.mark_ready(pr)
        assert fake.pulls[0]["title"] == "feat: x"
        assert fresh.find_pr("gitea-7-add-greeting").draft is False
        patches = [b for m, p, b in fake.bodies_sent if m == "PATCH"]
        assert patches == [{"title": "feat: x"}]

    def test_mark_ready_on_a_ready_pr_does_nothing(self, fake, forge):
        pr = forge.open_pr("gitea-7-add-greeting", "main", "feat: x", "", False)
        before = len(fake.calls)
        forge.mark_ready(pr)
        assert fake.calls[before:] == []

    def test_push_is_guarded(self, fake, repo):
        fake.origin = origin_of(repo)
        branch_with_commit(repo)
        api = client()
        forge = work_gitea.GiteaForge(api, REPO)

        def stop():
            raise HiveError("claim lost")

        api.guard = stop
        with pytest.raises(HiveError, match="claim lost"):
            forge.push(repo, "gitea-7-add-greeting")
        out = subprocess.run(
            ["git", "-C", fake.origin, "rev-parse", "--verify", "-q",
             "refs/heads/gitea-7-add-greeting"], capture_output=True,
        )  # fmt: skip
        assert out.returncode != 0
