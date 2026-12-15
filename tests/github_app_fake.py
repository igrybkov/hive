"""A fake GitHub App API (`api.github.com`) behind work_github_app's
transport. No network.

It serves the four calls hive makes as an app, from recorded REST shapes
in fixtures/github/: `GET app`, `GET repos/{o}/{r}/installation` and
`POST app/installations/{id}/access_tokens` (each with a JWT the fake
checks against the test key), and `GET users/{slug}%5Bbot%5D` (with an
installation token the fake issued). Test keys are made at test time: a
committed PEM would trip secret scanners.
"""

from __future__ import annotations

import functools
import json
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit

from hive_cli.services.work_gitea_api import HttpRequest, HttpResponse

FIXTURES = Path(__file__).parent / "fixtures" / "github"
API = "https://api.github.com/"
APP_ID = 123456
INSTALLATION = 77001
BOT = {"login": "hive-app[bot]", "id": 6, "type": "Bot"}


def recorded(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text())


@functools.cache
def rsa_key() -> tuple[str, object]:
    """(private PEM text, public key), one per test session."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()
    return pem, key.public_key()


def iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class FakeAppApi:
    """A `Transport`: (HttpRequest, timeout) -> HttpResponse."""

    def __init__(self, clock: Callable[[], float] = time.time):
        self.clock = clock
        self.public = rsa_key()[1]
        self.requests: list[tuple[str, str, str]] = []  # (method, path, scheme)
        self.urls: list[str] = []
        self.jwts: list[str] = []
        self.tokens: list[str] = []  # issued, oldest first
        self.claims: list[dict] = []  # each JWT's verified claims
        self.fail: dict[tuple[str, str], int] = {}  # (method, path) -> HTTP
        self.lifetime = 3600.0  # seconds a token lives
        self.permissions = dict(recorded("installation_token.json")["permissions"])
        self.installed = {"acme"}  # owners the app is installed on

    # -- helpers for tests ----------------------------------------------

    def count(self, method: str, prefix: str) -> int:
        return sum(
            1 for m, p, _ in self.requests if m == method and p.startswith(prefix)
        )

    def secrets(self) -> list[str]:
        """Every JWT and token this fake saw or issued."""
        return [*self.jwts, *self.tokens]

    # -- the transport ----------------------------------------------------

    def __call__(self, req: HttpRequest, timeout: float) -> HttpResponse:
        assert req.url.startswith(API), req.url
        assert timeout > 0
        path = urlsplit(req.url).path.removeprefix("/")
        scheme, _, cred = req.headers.get("Authorization", "").partition(" ")
        self.urls.append(req.url)
        self.requests.append((req.method, path, scheme))
        assert scheme == "Bearer", req.headers
        assert req.headers["Accept"] == "application/vnd.github+json"
        assert req.headers["X-GitHub-Api-Version"] == "2022-11-28"
        status = self.fail.pop((req.method, path), None)
        if status:
            return _json(status, {"message": "Fake failure"})
        return self._route(req.method, path, cred)

    def _route(self, method: str, path: str, cred: str) -> HttpResponse:
        parts = path.split("/")
        match method, parts:
            case "GET", ["app"]:
                self._jwt(cred)
                return _json(200, recorded("app.json"))
            case "GET", ["repos", owner, _name, "installation"]:
                self._jwt(cred)
                if owner not in self.installed:
                    return _json(404, {"message": "Not Found"})
                return _json(200, recorded("installation.json"))
            case "POST", ["app", "installations", iid, "access_tokens"]:
                self._jwt(cred)
                assert int(iid) == INSTALLATION
                return _json(201, self._token())
            case "GET", ["users", "hive-app%5Bbot%5D"]:
                if cred not in self.tokens:
                    return _json(401, {"message": "Bad credentials"})
                return _json(200, recorded("bot_user.json"))
        raise AssertionError(f"FakeAppApi has no route for {method} {path}")

    def _jwt(self, token: str) -> None:
        import jwt

        assert jwt.get_unverified_header(token)["alg"] == "RS256"
        claims = jwt.decode(
            token,
            self.public,
            algorithms=["RS256"],
            issuer=str(APP_ID),
            # The tests' clocks are fake: iat and exp are checked by hand.
            options={"verify_exp": False, "verify_iat": False},
        )
        assert claims["exp"] - claims["iat"] == 600, claims
        self.jwts.append(token)
        self.claims.append(claims)

    def _token(self) -> dict:
        out = recorded("installation_token.json")
        token = f"ghs_fake_{len(self.tokens) + 1}"
        self.tokens.append(token)
        out.update(
            token=token,
            expires_at=iso(self.clock() + self.lifetime),
            permissions=dict(self.permissions),
        )
        return out


def _json(status: int, data) -> HttpResponse:
    body = json.dumps(data).encode()
    return HttpResponse(status, body, {"content-type": "application/json"})


KEY_ENV = "HIVE_WORK_APP_KEY"


def app_gh(github, cwd=None, repo: str = "acme/widgets", clock=time.time):
    """A Gh acting as the app, against FakeGitHub `github` (switched to app
    mode: hive's own objects are the bot's, gh calls need an issued token)."""
    from hive_cli.services import work_github, work_github_app

    api = FakeAppApi(clock)
    github.app, github.me = api, BOT["login"]
    auth = work_github_app.AppAuth(
        APP_ID, KEY_ENV, {KEY_ENV: rsa_key()[0]}, transport=api, clock=clock
    )
    return work_github.Gh(cwd, identity=work_github_app.AppIdentity(auth, repo))
