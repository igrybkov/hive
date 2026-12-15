"""Gitea's (and Forgejo's) REST API for `hive work`: one HTTP request per
call, through an injectable transport (stdlib urllib by default).

`GiteaApi` has `work_github.Gh`'s shape (`api`, `pages`, `viewer_id`,
`viewer_login`, `guard`). Gitea's issue comment, comment edit and delete,
and collaborator permission endpoints match GitHub's REST shapes, so
`work_github.Comments`, `work_github_claims.GitHubClaims` and
`work_github_states.Access` run on it unchanged.

The token comes from HIVE_GITEA_TOKEN and goes only into the
`Authorization` header: never into a URL, an error message or a trace.
For an app-style identity, put a bot user's token there.

The server version decides how review threads are retired
(`can_resolve`). Forgejo reports `<major>.x.y+gitea-<compat>` (17.0.3
today): its major number is above Gitea's 1.26, so never decide by the
number alone.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from ..core import trace
from ..core.errors import HiveError
from ..work.ports import ForgeApiError

TOKEN_ENV = "HIVE_GITEA_TOKEN"
TIMEOUT = 30.0
PAGE = 50  # Gitea's default MAX_RESPONSE_ITEMS
MAX_PAGES = 200
RESOLVE_FROM = (1, 26, 0)  # POST pulls/comments/{id}/resolve
_VERSION = re.compile(r"^v?(\d+)\.(\d+)(?:\.(\d+))?")


@dataclass(frozen=True)
class HttpRequest:
    method: str
    url: str
    headers: Mapping[str, str]
    body: bytes | None


@dataclass(frozen=True)
class HttpResponse:
    status: int
    body: bytes
    headers: Mapping[str, str]  # lower-cased names


Transport = Callable[[HttpRequest, float], HttpResponse]


class GiteaError(ForgeApiError):
    """A Gitea API call failed; `status` is the HTTP code when there is one."""


def _origin(url: str) -> tuple[str, str, int | None]:
    parts = urlsplit(url)
    default = {"http": 80, "https": 443}.get(parts.scheme)
    return parts.scheme, (parts.hostname or "").lower(), parts.port or default


def same_origin(old: str, new: str) -> bool:
    """A redirect keeps the scheme, host and port (no https -> http)."""
    return _origin(old) == _origin(new)


def redirect_handler() -> Any:
    """urllib's redirect handler, but one that follows a redirect only to
    the same origin. urllib copies every header to the new URL, the
    Authorization header too: a redirect elsewhere becomes the 3xx
    response (an error) instead, so the token never leaves the server."""
    import urllib.request

    class SameOrigin(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            if not same_origin(req.full_url, newurl):
                return None
            return super().redirect_request(req, fp, code, msg, headers, newurl)

    return SameOrigin()


def urllib_transport(req: HttpRequest, timeout: float) -> HttpResponse:
    """One request with urllib. An HTTP error status is a response; a
    connection failure is a GiteaError naming the host only. urllib is
    imported here: work_checks imports this module for TOKEN_ENV."""
    import urllib.error
    import urllib.request

    request = urllib.request.Request(
        req.url, data=req.body, headers=dict(req.headers), method=req.method
    )
    host = urlsplit(req.url).hostname or req.url
    opener = urllib.request.build_opener(redirect_handler())
    try:
        with opener.open(request, timeout=timeout) as resp:
            headers = {k.lower(): v for k, v in resp.headers.items()}
            return HttpResponse(resp.status, resp.read(), headers)
    except urllib.error.HTTPError as exc:
        headers = {k.lower(): v for k, v in (exc.headers or {}).items()}
        return HttpResponse(exc.code, exc.read() or b"", headers)
    except urllib.error.URLError as exc:
        raise GiteaError(f"cannot reach {host}: {exc.reason}") from None
    except (TimeoutError, OSError) as exc:
        raise GiteaError(f"cannot reach {host}: {exc}") from None


default_transport: Transport = urllib_transport  # tests swap this name


@dataclass(frozen=True)
class ServerVersion:
    text: str
    forgejo: bool
    number: tuple[int, int, int] | None


def parse_version(text: str) -> ServerVersion:
    """What `GET version` says: Gitea's `1.27.0`, or Forgejo's
    `17.0.3+gitea-1.22.0` (`forgejo` set, by the suffix or the name)."""
    lower = text.lower()
    forgejo = "+gitea-" in lower or "forgejo" in lower
    match = _VERSION.match(text.strip())
    number = (int(match[1]), int(match[2]), int(match[3] or 0)) if match else None
    return ServerVersion(text, forgejo, number)


def can_resolve(v: ServerVersion) -> bool:
    """Gitea 1.26 and later resolve review threads. No Forgejo release does
    yet (up to 17): those, and versions hive cannot read, fall back to a
    won't-fix review (work_gitea_reviews)."""
    return not v.forgejo and v.number is not None and v.number >= RESOLVE_FROM


def _message(resp: HttpResponse) -> str:
    try:
        data = json.loads(resp.body or b"null")
    except ValueError:
        data = None
    if isinstance(data, dict) and data.get("message"):
        return str(data["message"])
    if 300 <= resp.status < 400:
        return "redirected to another host or scheme; hive does not follow it"
    return "no message"


def _item_key(item: Any) -> str:
    if isinstance(item, dict):
        for name in ("id", "sha"):
            if name in item:
                return f"{name}:{item[name]}"
    return json.dumps(item, sort_keys=True, default=str)


class GiteaApi:
    """Gh's shape (api, pages, viewer_id, viewer_login, guard) over the
    Gitea REST API. One instance per run: the viewer and the server
    version are asked once."""

    def __init__(self, base_url: str, token: str, transport: Transport | None = None):
        self.base = base_url.rstrip("/") + "/api/v1"
        self._token = token
        self.transport = transport or default_transport
        self._viewer: dict[str, Any] | None = None
        self._version: ServerVersion | None = None
        # Called before every write; raises to stop it (see work_run).
        self.guard: Callable[[], None] | None = None

    def _headers(self, body: bytes | None) -> dict[str, str]:
        headers = {
            "Authorization": f"token {self._token}",
            "Accept": "application/json",
            "User-Agent": "hive-cli",
        }
        if body is not None:
            headers["Content-Type"] = "application/json"
        return headers

    def _send(self, method: str, path: str, body: Any = None) -> HttpResponse:
        if self.guard and method != "GET":
            self.guard()  # e.g. the runner: is the ticket's claim still ours?
        data = None if body is None else json.dumps(body).encode()
        req = HttpRequest(method, f"{self.base}/{path}", self._headers(data), data)
        with trace.span("http", f"{method} {path}"):
            resp = self.transport(req, TIMEOUT)
        if resp.status >= 300:  # a 3xx here is a redirect hive refused
            raise GiteaError(
                f"Gitea call failed: {method} {path}: HTTP {resp.status}: "
                f"{_message(resp)}",
                resp.status,
            )
        return resp

    def api(self, method: str, path: str, body: Any = None) -> Any:
        """JSON in, JSON out; no content is None."""
        resp = self._send(method, path, body)
        if not resp.body.strip():
            return None
        try:
            return json.loads(resp.body)
        except ValueError:
            raise GiteaError(
                f"Gitea sent something that is not JSON for {method} {path}"
            ) from None

    def text(self, path: str) -> str:
        """A raw GET (a pull request's .diff)."""
        return self._send("GET", path).body.decode("utf-8", "replace")

    def _page(self, path: str, page: int) -> tuple[list[Any], int | None]:
        sep = "&" if "?" in path else "?"
        resp = self._send("GET", f"{path}{sep}page={page}&limit={PAGE}")
        data = json.loads(resp.body or b"[]") if resp.body.strip() else []
        total = resp.headers.get("x-total-count")
        return (data if isinstance(data, list) else []), (
            int(total) if total and total.isdigit() else None
        )

    def pages(self, path: str) -> list[Any]:
        """Every item of a list endpoint. Stops on a short page, at
        X-Total-Count, on a page with nothing new (an endpoint that ignores
        `page`, like issue comments), or after MAX_PAGES."""
        out: list[Any] = []
        seen: set[str] = set()
        for page in range(1, MAX_PAGES + 1):
            items, total = self._page(path, page)
            fresh = [i for i in items if _item_key(i) not in seen]
            seen.update(_item_key(i) for i in fresh)
            out += fresh
            if _last(len(items), len(fresh), len(out), total):
                break
        return out

    def _user(self) -> dict[str, Any]:
        if self._viewer is None:
            self._viewer = dict(self.api("GET", "user") or {})
        return self._viewer

    def viewer_id(self) -> int:
        """The account the token belongs to: hive's own comments."""
        return int(self._user()["id"])

    def viewer_login(self) -> str:
        return str(self._user().get("login") or "")

    def version(self) -> ServerVersion:
        if self._version is None:
            data = self.api("GET", "version") or {}
            self._version = parse_version(str(data.get("version") or ""))
        return self._version


def _last(got: int, fresh: int, total_so_far: int, total: int | None) -> bool:
    if got < PAGE or fresh == 0:
        return True
    return total is not None and total_so_far >= total


def from_config(url: str, env: Mapping[str, str]) -> GiteaApi:
    """A client for the configured server, with the token from the env."""
    token = env.get(TOKEN_ENV, "").strip()
    if not token:
        raise HiveError(
            f"gitea: tickets need a token in {TOKEN_ENV}",
            hint=f"export {TOKEN_ENV} with a token of the account hive acts as "
            "(a bot user's token for an app-style identity)",
        )
    return GiteaApi(url, token)
