"""Done when (ticket local:22): a full run as a GitHub App, against recorded
responses. Every gh call carries an installation token in its env (never
on argv), one token serves the whole run, steps get check runs with
annotations instead of commit statuses, hive's bot threads are retired,
and neither agents nor shell steps see the app's key.

Real git (a worktree, commits, pushes to a bare `origin`); GitHub is
FakeGitHub behind `gh api` plus FakeAppApi behind the app's transport. No
network, no real agent.
"""

from __future__ import annotations

import os

import pytest
from gh_fake import install
from github_app_fake import APP_ID, BOT, KEY_ENV, FakeAppApi, rsa_key
from test_work_github_reviews_run import (
    ROUND_1,
    ReviewingAgent,
    origin_of,
    run,
    setup,
    thread_of,
)
from test_work_github_reviews_run import repo as repo  # noqa: F401 - a fixture
from test_work_run import _env_names

from hive_cli.config import reset_settings
from hive_cli.services import work_github_app

# The gate fails while the app's key's NAME is in a shell step's env, set
# or empty (escaped quotes: it sits in a double-quoted YAML string).
GATE = f'test -z \\"${{{KEY_ENV}+set}}\\" && test -f fixed.txt'


@pytest.fixture
def app(monkeypatch):
    api = FakeAppApi()
    monkeypatch.setattr(work_github_app, "default_transport", api)
    monkeypatch.setenv(KEY_ENV, rsa_key()[0])
    monkeypatch.delenv("GH_TOKEN", raising=False)
    return api


@pytest.fixture
def gh(monkeypatch, repo, app):  # noqa: F811 - the fixture above
    fake = install(monkeypatch)
    fake.origin = origin_of(repo)
    fake.app, fake.me = app, BOT["login"]
    return fake


def app_setup(repo, gate: str) -> None:
    setup(repo, gate)
    cfg = repo / ".hive.local.yml"
    cfg.write_text(
        cfg.read_text()
        + f"  forge_identity:\n    mode: github_app\n    app_id: {APP_ID}\n"
        f"    private_key_env: {KEY_ENV}\n"
    )
    reset_settings()


def runs(gh, name: str) -> list[dict]:
    return [r for r in gh.check_runs if r["name"] == name]


def test_a_full_run_as_a_github_app(repo, gh, app):  # noqa: F811
    app_setup(repo, GATE)

    def alice_comments():
        gh.thread(12, "feature.py", 1, "Please rename this.", "alice")

    agent = ReviewingAgent(
        findings={"verify/review": lambda n: ROUND_1 if n == 1 else []},
        on_call={("verify/review", 2): alice_comments},
    )
    report = run(repo, agent)
    assert report.finished == "done"
    assert [c["step"] for c in agent.calls] == [
        "implement", "verify/review", "verify/fix", "verify/review",
    ]  # fmt: skip

    # Every gh call acted as the app: a token in its env, none on argv.
    assert gh.envs and all(env and "GH_TOKEN" in env for env in gh.envs)
    assert all(KEY_ENV not in env for env in gh.envs)
    secrets = app.secrets()
    assert not [a for argv in gh.argvs for a in argv for s in secrets if s in a]
    assert gh.count("GET", "^user$") == 0
    assert app.count("POST", "app/installations/") == 1  # one token, whole run
    assert "GH_TOKEN" not in os.environ

    # Check runs, not statuses: the review's findings are annotations.
    assert gh.statuses == []
    review_runs = runs(gh, "hive/verify/review")
    # The review step passes; its findings fail the gate.
    assert [r["conclusion"] for r in review_runs] == ["success", "success"]
    notes = review_runs[0]["annotations"]
    assert [(a["path"], a["start_line"]) for a in notes] == [
        ("feature.py", 1), ("feature.py", 40), ("other.py", 3),
    ]  # fmt: skip
    gate = runs(gh, "hive/verify/gate")
    assert [r["conclusion"] for r in gate] == ["failure", "success"]

    # Ready only after the passing gate's check run.
    ready = gh.calls.index(("GRAPHQL", "markPullRequestReadyForReview"))
    assert ready > gate[-1]["at"]
    assert gh.pulls[0]["draft"] is False

    # hive's bot threads from round 1 are retired; alice's is untouched.
    f1, f2 = thread_of(gh, "F1"), thread_of(gh, "F2")
    assert set(gh.resolved()) == {f1["id"], f2["id"]}
    assert set(gh.minimized()) == {
        f1["comments"]["nodes"][0]["id"],
        f2["comments"]["nodes"][0]["id"],
    }
    alice = [
        t
        for t in gh.all_threads(12)
        if t["comments"]["nodes"][0]["author"]["login"] == "alice"
    ]
    assert alice and not any(t["isResolved"] for t in alice)

    # Agents never see the token or the key.
    assert not _env_names(agent) & {"GH_TOKEN", "GITHUB_TOKEN", KEY_ENV}


def test_a_stopped_step_gets_its_cancelled_check_run_before_the_run_ends(
    repo,  # noqa: F811
    gh,
):
    """`hive work stop --step` cuts the review short: the loop returns right
    after that batch, and its result still reaches the PR, with no later
    run needed."""
    from hive_cli.agents.runner import StepResult

    app_setup(repo, GATE)
    stopped = StepResult(exit_code=124, failed=True, error_kind="stopped")
    agent = ReviewingAgent(results={"verify/review": stopped})
    report = run(repo, agent)
    assert report.finished != "done"
    review = runs(gh, "hive/verify/review")
    assert [r["conclusion"] for r in review] == ["cancelled"]
    assert runs(gh, "hive/verify/gate") == []


def test_a_run_stop_still_reports_the_steps_that_finished(repo, gh):  # noqa: F811
    from hive_cli.core.cancel import Cancel

    app_setup(repo, GATE)
    cancel = Cancel()
    agent = ReviewingAgent(on_call={("verify/review", 1): cancel.set})
    run(repo, agent, cancel=cancel)
    assert [r["conclusion"] for r in runs(gh, "hive/verify/review")] == ["success"]
