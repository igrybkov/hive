"""`gitea:` refs in `hive work`: which adapters a run gets, what is refused,
short forms against origin, branch scope and the run folder.

A real temp git repo; FakeGitea stands in for the server. No network:
origin's URL is only read, never fetched.
"""

from __future__ import annotations

import subprocess

import pytest
from gitea_fake import install

from hive_cli.config import reset_settings
from hive_cli.core.errors import HiveError
from hive_cli.services import work_gitea_sources, work_ops, work_sources

REF = "gitea:acme/widgets#7"


@pytest.fixture
def repo(repo_with_origin, monkeypatch):
    monkeypatch.chdir(repo_with_origin)
    return repo_with_origin


def config(repo, extra: str = "", url: str = "https://g.test") -> None:
    gitea = f"  gitea:\n    url: {url}\n" if url else ""
    (repo / ".hive.local.yml").write_text(f"work:\n{gitea}{extra}")
    reset_settings()


def set_origin(repo, url: str) -> None:
    subprocess.run(["git", "remote", "set-url", "origin", url], cwd=repo, check=True)


@pytest.fixture
def fake(monkeypatch, repo):
    config(repo)
    return install(monkeypatch)


def test_open_ticket(fake, repo):
    s = work_sources.open_ticket(REF, repo)
    assert s.ticket.ref == REF
    assert s.tickets.name == "gitea"
    assert s.forge is not None and s.forge.name == "gitea"
    assert s.forge.capabilities.thread_resolve
    assert not s.shared
    store, run_dir = s.store(repo, "gitea-7-add-greeting")
    assert run_dir.name == "gitea-acme--widgets-7"
    assert run_dir.parent.name == "runs"
    assert store.path_of("implement", 1, 1).is_relative_to(run_dir)


def test_the_guard_goes_on_the_runs_client_not_the_claims(fake, repo):
    s = work_sources.open_ticket(REF, repo)

    def stop():
        raise HiveError("claim lost")

    s.guard(stop)
    claim = s.claims.acquire("h:1:r", "implement", 600)  # unguarded
    with pytest.raises(HiveError, match="claim lost"):
        s.tickets.set_status("7", "in-progress")
    s.claims.release(claim)


@pytest.mark.parametrize(
    ("extra", "url", "match"),
    [
        ("", "", "work.gitea.url"),
        ("  artifacts:\n    backend: forge\n", "https://g.test", "local"),
        ("  artifacts:\n    backend: s3\n    s3:\n      bucket: b\n",
         "https://g.test", "local"),
        ("  forge_identity:\n    mode: github_app\n    app_id: 1\n"
         "    private_key_env: K\n", "https://g.test", "github_app"),
    ],
)  # fmt: skip
def test_refusals(monkeypatch, repo, extra, url, match):
    install(monkeypatch)
    config(repo, extra, url)
    with pytest.raises(HiveError, match=match) as info:
        work_sources.open_ticket(REF, repo)
    assert info.value.hint


def test_no_token_names_the_variable(monkeypatch, fake, repo):
    monkeypatch.delenv("HIVE_GITEA_TOKEN")
    with pytest.raises(HiveError, match="HIVE_GITEA_TOKEN"):
        work_sources.open_ticket(REF, repo)
    assert fake.calls == []


def test_a_bad_ref(fake, repo):
    with pytest.raises(HiveError, match="gitea:bad") as info:
        work_sources.open_ticket("gitea:bad", repo)
    assert "gitea:owner/repo#N" in (info.value.hint or "")


def test_short_form_needs_origin_on_the_host(fake, repo):
    with pytest.raises(HiveError) as info:
        work_sources.open_ticket("gitea:#7", repo)
    assert "gitea:owner/repo#N" in (info.value.hint or "")


@pytest.mark.parametrize(
    "url",
    [
        "https://g.test/acme/widgets.git",
        "https://g.test/Acme/Widgets",
        "git@g.test:acme/widgets.git",
        "ssh://git@g.test:2222/acme/widgets.git",
    ],
)
def test_short_forms_with_origin_on_the_host(fake, repo, url):
    set_origin(repo, url)
    for ref in ("gitea:#7", "gitea:7"):
        s = work_sources.open_ticket(ref, repo)
        assert s.ticket.ref == REF


@pytest.mark.parametrize(
    ("url", "origin"),
    [
        ("https://g.test/acme/widgets.git", "acme/widgets"),
        ("https://g.test/sub/acme/widgets.git", None),
        ("https://other.test/acme/widgets.git", None),
        ("git@other.test:acme/widgets.git", None),
        ("/tmp/origin.git", None),
    ],
)
def test_origin_repo(repo, url, origin):
    set_origin(repo, url)
    assert work_gitea_sources.origin_repo(repo, "https://g.test") == origin


def test_origin_repo_under_a_subpath(repo):
    set_origin(repo, "https://g.test/sub/acme/widgets.git")
    assert work_gitea_sources.origin_repo(repo, "https://g.test/sub") == "acme/widgets"


def test_branch_scope(fake, repo):
    set_origin(repo, "https://g.test/acme/widgets.git")
    other = work_sources.ticket_branch("gitea", "gitea:other/repo#7", "7", "T", repo)
    assert other.startswith("gitea-r")
    assert "-7-" in other
    same = work_sources.ticket_branch("gitea", REF, "7", "T", repo)
    assert same == "gitea-7-t"


def test_run_dir_needs_no_server(fake, repo):
    run_dir = work_ops.run_dir_for(REF, repo)
    assert run_dir.name == "gitea-acme--widgets-7"
    assert run_dir == work_sources.run_dir_of(REF, repo)
    assert fake.calls == []


def test_parse():
    assert work_gitea_sources.parse("gitea:Acme/Widgets#7", None) == ("acme/widgets", 7)
    assert work_gitea_sources.parse("gitea:#7", "acme/widgets") == ("acme/widgets", 7)
    assert work_gitea_sources.parse("gitea:7", "acme/widgets") == ("acme/widgets", 7)
    for bad in ("gitea:acme/widgets7", "gitea:", "gitea:a/b#x", "gitea:a#1"):
        with pytest.raises(HiveError):
            work_gitea_sources.parse(bad, "acme/widgets")
