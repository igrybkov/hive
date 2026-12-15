"""GitHub App identity for `hive work` (work.forge_identity.mode: github_app),
and the one factory for every `Gh` client of a `hive work` run.

The app's private key is read from the env var `private_key_env` names. A
JWT (RS256, iat -60 s, exp +540 s, iss app_id) signed with it mints
installation tokens over HTTP, through work_gitea_api's transport (no
redirect to another origin keeps the Authorization header). The JWT and
the token go only into an Authorization header, and the token goes to `gh`
only in its env (Gh._env). Neither is ever on argv, in os.environ, in an
error or in a trace. Tokens are cached per process until 5 minutes before
they expire; every client of one app shares them (`app_auth`).

One installation per client: the ticket's repo picks it, and the other
repos a client touches (origin) must have the same owner.
"""

from __future__ import annotations

import json
import os
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote

from ..config import get_settings
from ..core import trace
from ..core.errors import HiveError
from ..work.ports import ForgeApiError
from . import work_gitea_api, work_github
from .work_gitea_api import HttpRequest, HttpResponse, Transport

API = "https://api.github.com"
TIMEOUT = 30.0
BACKDATE = 60  # seconds iat lies in the past (clock skew)
LIFETIME = 540  # seconds a JWT lives after now (GitHub allows 10 minutes)
MARGIN = 300  # renew a token this many seconds before it expires
WRITE = ("issues", "pull_requests")  # grants hive's writes need
# hive is installed from Git only (never from a package index).
INSTALL_SPEC = "hive-cli[github-app] @ git+https://github.com/igrybkov/hive.git"
INSTALL_HINT = (
    f"reinstall hive with the extra: uv tool install --force '{INSTALL_SPEC}'"
)
default_transport: Transport = work_gitea_api.urllib_transport  # tests swap this


class AppAuthError(ForgeApiError):
    """A GitHub App API call failed; `status` is the HTTP code."""


def read_key(env: Mapping[str, str], name: str) -> str:
    """The PEM text in `name`. A one-line value with literal `\\n` (as CI
    and k8s secrets often keep it) gets real newlines."""
    value = (env.get(name) or "").strip()
    if not value:
        raise HiveError(
            f"work.forge_identity mode github_app: {name} is not set",
            hint=f"export {name} with the GitHub App's private key (the .pem "
            "file's content)",
        )
    if "\n" not in value and "\\n" in value:
        value = value.replace("\\n", "\n")
    return value


def sign_jwt(app_id: int, key: str, now: float, name: str) -> str:
    """The app's JWT; `name` (the key's variable) is only for errors. An
    error never holds any part of the key."""
    try:
        import jwt
    except ImportError:
        raise HiveError(
            "work.forge_identity mode github_app needs PyJWT, which is not installed",
            hint=INSTALL_HINT,
        ) from None
    claims = {
        "iat": int(now) - BACKDATE,
        "exp": int(now) + LIFETIME,
        "iss": str(app_id),
    }
    try:
        return jwt.encode(claims, key, algorithm="RS256")
    except Exception:  # any part of the key in a message would leak it
        raise HiveError(
            f"the key in {name} is not a valid RSA private key (PEM)",
            hint=f"paste the GitHub App's .pem file content into {name}",
        ) from None


def _message(resp: HttpResponse) -> str:
    """Only the JSON `message` field: never a header or the request."""
    try:
        data = json.loads(resp.body or b"null")
    except ValueError:
        data = None
    if isinstance(data, dict) and data.get("message"):
        return str(data["message"])
    return "no message"


def _expiry(text: str) -> float:
    return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()


@dataclass(frozen=True)
class _Grant:
    token: str
    renew_at: float
    permissions: Mapping[str, str]


class AppAuth:
    """One GitHub App's JWTs, installations and tokens (thread-safe: the
    claim renewer asks for a token from its own thread)."""

    def __init__(
        self,
        app_id: int,
        key_env: str,
        env: Mapping[str, str],
        transport: Transport | None = None,
        clock: Callable[[], float] = time.time,
    ):
        self.app_id = app_id
        self.key_env = key_env
        self.env = env
        self.transport = transport
        self.clock = clock
        self._lock = threading.Lock()
        self._installations: dict[str, int] = {}  # repo -> installation id
        self._grants: dict[int, _Grant] = {}  # installation id -> token
        self._slug: str | None = None
        self._bot: dict[str, Any] | None = None

    def _jwt(self) -> str:
        key = read_key(self.env, self.key_env)
        return sign_jwt(self.app_id, key, self.clock(), self.key_env)

    def _call(self, method: str, path: str, auth: str) -> Any:
        """One request to the API with `Authorization: Bearer <auth>`."""
        headers = {
            "Authorization": f"Bearer {auth}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "hive-cli",
        }
        req = HttpRequest(method, f"{API}/{path}", headers, None)
        send = self.transport or default_transport
        with trace.span("http", f"{method} {path}"):
            resp = send(req, TIMEOUT)
        if resp.status >= 300:
            raise AppAuthError(
                f"GitHub App call failed: {method} {path}: HTTP {resp.status}: "
                f"{_message(resp)}",
                resp.status,
            )
        try:
            return json.loads(resp.body)
        except ValueError:
            raise AppAuthError(
                f"GitHub sent something that is not JSON for {method} {path}"
            ) from None

    def _installation(self, repo: str) -> int:
        if repo not in self._installations:
            try:
                data = self._call("GET", f"repos/{repo}/installation", self._jwt())
            except AppAuthError as exc:
                if exc.status != 404:
                    raise
                raise HiveError(
                    f"GitHub App {self.app_id} is not installed on {repo}",
                    hint="install the app on the repo, or use "
                    "work.forge_identity mode: token",
                ) from None
            self._installations[repo] = int(data["id"])
        return self._installations[repo]

    def _mint(self, installation: int) -> _Grant:
        path = f"app/installations/{installation}/access_tokens"
        try:
            data = self._call("POST", path, self._jwt())
        except AppAuthError as exc:
            if exc.status != 401:
                raise
            raise HiveError(
                "GitHub refused the app's token request (HTTP 401)",
                hint="check work.forge_identity.app_id, the key in "
                f"{self.key_env}, and this machine's clock",
            ) from None
        return _Grant(
            str(data["token"]),
            _expiry(str(data["expires_at"])) - MARGIN,
            dict(data.get("permissions") or {}),
        )

    def _grant(self, repo: str) -> _Grant:
        with self._lock:
            installation = self._installation(repo)
            grant = self._grants.get(installation)
            if grant is None or self.clock() >= grant.renew_at:
                grant = self._grants[installation] = self._mint(installation)
            return grant

    def installation(self, repo: str) -> int:
        with self._lock:
            return self._installation(repo)

    def token(self, repo: str) -> str:
        """A valid installation token for `repo`'s installation."""
        return self._grant(repo).token

    def writes(self, repo: str) -> bool:
        """Its grants let hive write issues and pull requests."""
        perms = self._grant(repo).permissions
        return all(perms.get(name) == "write" for name in WRITE)

    def viewer(self, repo: str) -> dict[str, Any]:
        """The app's bot user: {"login": "<slug>[bot]", "id", "type": "Bot"}."""
        token = self.token(repo)
        with self._lock:
            if self._bot is None:
                if self._slug is None:
                    self._slug = str(self._call("GET", "app", self._jwt())["slug"])
                name = quote(f"{self._slug}[bot]", safe="")
                data = self._call("GET", f"users/{name}", token)
                self._bot = {
                    "login": str(data["login"]),
                    "id": int(data["id"]),
                    "type": "Bot",
                }
            return dict(self._bot)


@dataclass(frozen=True)
class AppIdentity:
    """work_github.GhIdentity for one repo's installation."""

    auth: AppAuth
    repo: str

    @property
    def hidden(self) -> tuple[str, ...]:
        return (self.auth.key_env,)

    def token(self) -> str:
        return self.auth.token(self.repo)

    def viewer(self) -> dict[str, Any]:
        return self.auth.viewer(self.repo)

    def writes(self) -> bool:
        return self.auth.writes(self.repo)


_APPS: dict[tuple[int, str], AppAuth] = {}
_APPS_LOCK = threading.Lock()


def app_auth(app_id: int, key_env: str) -> AppAuth:
    """The process's one AppAuth per app (the key is read when needed)."""
    with _APPS_LOCK:
        key = (app_id, key_env)
        if key not in _APPS:
            _APPS[key] = AppAuth(app_id, key_env, os.environ)
        return _APPS[key]


def forget() -> None:
    """Drop every cached app and token (tests)."""
    with _APPS_LOCK:
        _APPS.clear()


def _one_owner(repo: str, others: tuple[str | None, ...]) -> None:
    owner = repo.partition("/")[0]
    for other in others:
        if other and other.lower().partition("/")[0] != owner:
            raise HiveError(
                f"work.forge_identity mode github_app: {repo} and {other.lower()} "
                "have different owners; one app installation covers one owner",
                hint="use mode: token for an issue of another owner's repo",
            )


def gh(cwd: Path | None, repo: str, *others: str | None) -> work_github.Gh:
    """The Gh for `repo` with the configured identity: gh's own login
    (token mode: exactly `Gh(cwd)`), or the app's installation on `repo`.
    `others`: repos this client also touches (origin); in app mode they
    must have `repo`'s owner (one installation)."""
    ident = get_settings().work.checked().forge_identity
    if ident.mode != "github_app" or ident.app_id is None or not ident.private_key_env:
        return work_github.Gh(cwd)
    repo = repo.lower()  # as work_sources.canonical (it imports this module)
    _one_owner(repo, others)
    auth = app_auth(ident.app_id, ident.private_key_env)
    return work_github.Gh(cwd, identity=AppIdentity(auth, repo))
