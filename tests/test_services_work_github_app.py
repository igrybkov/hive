"""work_github_app: the GitHub App's JWT, installation tokens, their cache,
and the one factory for `Gh` clients. Recorded responses behind a fake
transport; no network."""

from __future__ import annotations

import sys

import jwt
import pytest
from github_app_fake import APP_ID, INSTALLATION, FakeAppApi, rsa_key

from hive_cli.config import reset_settings
from hive_cli.core.errors import HiveError
from hive_cli.services import work_github, work_github_app

KEY_ENV = "HIVE_WORK_APP_KEY"
NOW = 1_800_000_000.0


class Clock:
    def __init__(self, now: float = NOW):
        self.now = now

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def api(clock, monkeypatch):
    fake = FakeAppApi(clock)
    monkeypatch.setattr(work_github_app, "default_transport", fake)
    return fake


def _auth(clock, env=None) -> work_github_app.AppAuth:
    env = {KEY_ENV: rsa_key()[0]} if env is None else env
    return work_github_app.AppAuth(APP_ID, KEY_ENV, env, clock=clock)


def _app_config(repo, monkeypatch) -> None:
    (repo / ".hive.local.yml").write_text(
        "work:\n  forge_identity:\n    mode: github_app\n"
        f"    app_id: {APP_ID}\n    private_key_env: {KEY_ENV}\n"
    )
    monkeypatch.chdir(repo)
    monkeypatch.setenv(KEY_ENV, rsa_key()[0])
    reset_settings()


# -- the JWT ----------------------------------------------------------------


def test_sign_jwt_is_rs256_with_backdated_iat_and_a_short_exp():
    pem, public = rsa_key()
    token = work_github_app.sign_jwt(APP_ID, pem, NOW, KEY_ENV)
    assert jwt.get_unverified_header(token)["alg"] == "RS256"
    claims = jwt.decode(
        token,
        public,
        algorithms=["RS256"],
        options={"verify_exp": False, "verify_iat": False},
    )
    assert claims == {"iss": str(APP_ID), "iat": NOW - 60, "exp": NOW + 540}


def test_a_one_line_key_with_literal_newlines_signs():
    pem = rsa_key()[0]
    one_line = pem.strip().replace("\n", "\\n")
    key = work_github_app.read_key({KEY_ENV: one_line}, KEY_ENV)
    assert key == pem.strip()
    work_github_app.sign_jwt(APP_ID, key, NOW, KEY_ENV)


def test_a_missing_key_names_the_variable():
    with pytest.raises(HiveError, match=KEY_ENV):
        work_github_app.read_key({}, KEY_ENV)
    with pytest.raises(HiveError, match=KEY_ENV):
        work_github_app.read_key({KEY_ENV: "  "}, KEY_ENV)


@pytest.mark.parametrize(
    "value",
    [
        "not-a-key-secret-value",
        "-----BEGIN PRIVATE KEY-----\nc2VjcmV0LXZhbHVl\n-----END PRIVATE KEY-----",
    ],
)
def test_an_invalid_key_says_so_without_its_value(value):
    with pytest.raises(HiveError) as info:
        work_github_app.sign_jwt(APP_ID, value, NOW, KEY_ENV)
    text = f"{info.value} {info.value.hint}"
    assert KEY_ENV in text
    assert "secret" not in text and "c2Vjcm" not in text
    assert info.value.__cause__ is None and info.value.__suppress_context__


def test_without_pyjwt_the_error_names_the_extra(monkeypatch):
    monkeypatch.setitem(sys.modules, "jwt", None)
    with pytest.raises(HiveError, match="PyJWT") as info:
        work_github_app.sign_jwt(APP_ID, rsa_key()[0], NOW, KEY_ENV)
    hint = info.value.hint
    assert "'hive-cli[github-app] @ git+https://github.com/igrybkov/hive.git'" in hint


# -- tokens -----------------------------------------------------------------


def test_a_token_is_minted_once_then_cached(api, clock):
    auth = _auth(clock)
    first = auth.token("acme/widgets")
    assert api.requests == [
        ("GET", "repos/acme/widgets/installation", "Bearer"),
        ("POST", f"app/installations/{INSTALLATION}/access_tokens", "Bearer"),
    ]
    assert [c["iat"] for c in api.claims] == [NOW - 60, NOW - 60]
    assert auth.token("acme/widgets") == first
    assert len(api.requests) == 2


def test_a_token_is_renewed_five_minutes_before_it_expires(api, clock):
    auth = _auth(clock)
    first = auth.token("acme/widgets")
    expires = NOW + api.lifetime
    clock.now = expires - 301
    assert auth.token("acme/widgets") == first
    clock.now = expires - 299
    second = auth.token("acme/widgets")
    assert second != first
    assert api.count("POST", "app/installations/") == 2
    assert api.count("GET", "repos/") == 1  # the installation is kept


def test_two_clients_in_app_mode_share_one_token(api, temp_git_repo, monkeypatch):
    tmp_path = temp_git_repo
    _app_config(tmp_path, monkeypatch)
    a = work_github_app.gh(tmp_path, "acme/widgets")
    b = work_github_app.gh(tmp_path, "acme/widgets", "acme/widgets")
    assert a.identity.token() == b.identity.token()
    assert api.count("POST", "app/installations/") == 1


def test_an_app_not_installed_on_the_repo_names_it(api, clock):
    api.installed = set()
    with pytest.raises(HiveError, match="not installed on other/thing") as info:
        _auth(clock).token("other/thing")
    assert "mode: token" in info.value.hint


def test_a_refused_token_request_points_at_the_clock_and_the_key(api, clock):
    api.fail[("POST", f"app/installations/{INSTALLATION}/access_tokens")] = 401
    with pytest.raises(HiveError, match="HTTP 401") as info:
        _auth(clock).token("acme/widgets")
    assert "clock" in info.value.hint and KEY_ENV in info.value.hint


def test_no_error_or_url_holds_a_jwt_or_a_token(api, clock):
    auth = _auth(clock)
    auth.token("acme/widgets")
    errors = []
    api.fail[("GET", "app")] = 500
    with pytest.raises(HiveError) as info:
        auth.viewer("acme/widgets")
    errors.append(info.value)
    clock.now += 4000
    api.fail[("POST", f"app/installations/{INSTALLATION}/access_tokens")] = 403
    with pytest.raises(HiveError) as info:
        auth.token("acme/widgets")
    errors.append(info.value)
    assert api.secrets()
    for secret in api.secrets():
        for exc in errors:
            assert secret not in f"{exc} {getattr(exc, 'hint', '')}"
        for url in api.urls:
            assert secret not in url
    assert all(url.startswith("https://api.github.com/") for url in api.urls)


def test_the_viewer_is_the_apps_bot_user_asked_once(api, clock):
    auth = _auth(clock)
    want = {"login": "hive-app[bot]", "id": 6, "type": "Bot"}
    assert auth.viewer("acme/widgets") == want
    assert auth.viewer("acme/widgets") == want
    assert api.count("GET", "app") == 1
    assert api.requests[-1] == ("GET", "users/hive-app%5Bbot%5D", "Bearer")
    assert api.count("GET", "users/") == 1


def test_writes_needs_issues_and_pull_requests_write(api, clock):
    assert _auth(clock).writes("acme/widgets")
    work_github_app.forget()
    api.permissions["issues"] = "read"
    assert not _auth(clock).writes("acme/widgets")


# -- the factory ------------------------------------------------------------


def test_in_token_mode_the_factory_is_a_plain_gh(api, temp_git_repo, monkeypatch):
    tmp_path = temp_git_repo
    monkeypatch.chdir(tmp_path)
    reset_settings()
    gh = work_github_app.gh(tmp_path, "acme/widgets", "other/widgets")
    assert type(gh) is work_github.Gh
    assert gh.identity is None and gh.cwd == tmp_path
    assert api.requests == []


def test_in_app_mode_the_repos_must_share_an_owner(api, temp_git_repo, monkeypatch):
    tmp_path = temp_git_repo
    _app_config(tmp_path, monkeypatch)
    with pytest.raises(HiveError, match="different owners") as info:
        work_github_app.gh(tmp_path, "acme/widgets", "other/widgets")
    assert "mode: token" in info.value.hint
    assert api.requests == []
    gh = work_github_app.gh(tmp_path, "Acme/Widgets", None, "acme/tools")
    assert gh.identity.repo == "acme/widgets"
    assert gh.identity.hidden == (KEY_ENV,)
