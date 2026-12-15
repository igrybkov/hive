"""Gitea's REST client: transport, errors, guard, pagination, version.

A scripted transport stands in for the network; the real one
(urllib_transport) is only checked to hit the conftest network guard.
"""

from __future__ import annotations

import json

import pytest

from hive_cli.core.errors import HiveError
from hive_cli.services import work_checks, work_gitea_api, work_github
from hive_cli.services.work_gitea_api import (
    GiteaApi,
    GiteaError,
    HttpRequest,
    HttpResponse,
    can_resolve,
    parse_version,
)
from hive_cli.work.ports import ForgeApiError

TOKEN = "s3cr3t-token-value"


def ok(data, status: int = 200, headers=None) -> HttpResponse:
    body = b"" if data is None else json.dumps(data).encode()
    return HttpResponse(status, body, dict(headers or {}))


class Scripted:
    """Answers each request with the next response; records requests."""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.requests: list[HttpRequest] = []

    def __call__(self, req: HttpRequest, timeout: float) -> HttpResponse:
        self.requests.append(req)
        out = self.responses.pop(0)
        if isinstance(out, BaseException):
            raise out
        return out(req) if callable(out) else out


def api(*responses, base: str = "https://g.test/sub") -> tuple[GiteaApi, Scripted]:
    t = Scripted(*responses)
    return GiteaApi(base, TOKEN, transport=t), t


class TestTransport:
    def test_the_real_transport_is_refused_in_tests(self):
        req = HttpRequest("GET", "https://g.test/api/v1/version", {}, None)
        with pytest.raises(RuntimeError, match="network in tests"):
            work_gitea_api.urllib_transport(req, 1.0)

    @pytest.mark.parametrize(
        ("new", "followed"),
        [
            ("https://g.test/api/v1/repos/acme/renamed", True),
            ("https://G.TEST:443/api/v1/x", True),
            ("https://login.example.com/sso", False),
            ("http://g.test/api/v1/x", False),  # a downgrade
            ("https://g.test:8443/api/v1/x", False),
        ],
    )
    def test_a_redirect_carries_the_token_only_to_the_same_origin(self, new, followed):
        import email.message
        import urllib.request

        req = urllib.request.Request(
            "https://g.test/api/v1/repos/acme/widgets",
            headers={"Authorization": "token secret"},
        )
        headers = email.message.Message()
        headers["Location"] = new
        handler = work_gitea_api.redirect_handler()
        out = handler.redirect_request(req, None, 301, "Moved", headers, new)
        if followed:
            assert out is not None and out.full_url == new
        else:
            assert out is None

    def test_a_refused_redirect_is_an_error(self):
        client, _ = api(HttpResponse(302, b"", {"location": "https://evil.test/"}))
        with pytest.raises(GiteaError, match="HTTP 302: redirected") as err:
            client.api("GET", "repos/acme/widgets")
        assert err.value.status == 302
        assert "evil.test" not in str(err.value)

    def test_default_transport_is_looked_up_when_the_client_is_made(self, monkeypatch):
        t = Scripted(ok({"version": "1.27.0"}))
        monkeypatch.setattr(work_gitea_api, "default_transport", t)
        assert GiteaApi("https://g.test", TOKEN).version().number == (1, 27, 0)

    def test_url_headers_and_body(self):
        client, t = api(ok({"id": 5}, 201))
        assert client.api("POST", "repos/a/b/issues/1/comments", {"body": "hi"}) == {
            "id": 5
        }
        (req,) = t.requests
        assert req.method == "POST"
        assert req.url == "https://g.test/sub/api/v1/repos/a/b/issues/1/comments"
        assert req.headers["Authorization"].startswith("token ")
        assert req.headers["Accept"] == "application/json"
        assert req.headers["Content-Type"] == "application/json"
        assert req.headers["User-Agent"] == "hive-cli"
        assert json.loads(req.body or b"") == {"body": "hi"}

    def test_get_sends_no_body(self):
        client, t = api(ok([]))
        client.api("GET", "repos/a/b/labels")
        assert t.requests[0].body is None
        assert "Content-Type" not in t.requests[0].headers

    def test_no_content_is_none(self):
        client, _ = api(ok(None, 204))
        assert client.api("POST", "repos/a/b/pulls/comments/3/resolve") is None

    def test_an_error_names_the_call_and_never_the_token(self):
        client, _ = api(ok({"message": "not found"}, 404))
        with pytest.raises(GiteaError) as info:
            client.api("GET", "repos/a/b/issues/9")
        assert info.value.status == 404
        assert "not found" in str(info.value)
        assert "GET repos/a/b/issues/9" in str(info.value)
        assert TOKEN not in str(info.value)
        assert isinstance(info.value, ForgeApiError)

    def test_an_error_without_json(self):
        client, _ = api(HttpResponse(502, b"<html>bad gateway</html>", {}))
        with pytest.raises(GiteaError) as info:
            client.api("GET", "version")
        assert info.value.status == 502

    def test_unreachable(self):
        client, _ = api(GiteaError("cannot reach g.test: refused"))
        with pytest.raises(GiteaError, match="cannot reach g.test"):
            client.api("GET", "version")

    def test_not_json(self):
        client, _ = api(HttpResponse(200, b"<html>", {}))
        with pytest.raises(GiteaError, match="not JSON"):
            client.api("GET", "version")

    def test_text_returns_the_raw_body(self):
        client, t = api(HttpResponse(200, b"diff --git a/x b/x\n", {}))
        assert client.text("repos/a/b/pulls/1.diff").startswith("diff --git")
        assert t.requests[0].url.endswith("/api/v1/repos/a/b/pulls/1.diff")


class TestGuard:
    @pytest.mark.parametrize("method", ["POST", "PATCH", "PUT", "DELETE"])
    def test_writes_are_guarded(self, method):
        seen = []
        client, _ = api(ok(None, 204))
        client.guard = lambda: seen.append(method)
        client.api(method, "repos/a/b/x")
        assert seen == [method]

    def test_reads_are_not(self):
        client, _ = api(ok([]))
        client.guard = lambda: pytest.fail("guarded a GET")
        client.api("GET", "repos/a/b/x")

    def test_a_guard_that_raises_stops_the_request(self):
        client, t = api(ok(None))

        def stop():
            raise HiveError("claim lost")

        client.guard = stop
        with pytest.raises(HiveError, match="claim lost"):
            client.api("POST", "repos/a/b/x", {})
        assert t.requests == []


def items(start: int, n: int) -> list[dict]:
    return [{"id": i} for i in range(start, start + n)]


class TestPages:
    def test_page_and_limit_and_a_short_page_ends_it(self):
        client, t = api(ok(items(0, 50)), ok(items(50, 3)))
        assert len(client.pages("repos/a/b/issues?state=open")) == 53
        assert t.requests[0].url.endswith("issues?state=open&page=1&limit=50")
        assert t.requests[1].url.endswith("issues?state=open&page=2&limit=50")

    def test_total_count_ends_it(self):
        client, t = api(ok(items(0, 50), headers={"x-total-count": "50"}))
        assert len(client.pages("repos/a/b/pulls")) == 50
        assert len(t.requests) == 1
        assert "?page=1&limit=50" in t.requests[0].url

    def test_an_endpoint_that_ignores_page_ends_at_the_repeat(self):
        same = items(0, 50)
        client, t = api(ok(same), ok(same))
        assert len(client.pages("repos/a/b/issues/1/comments")) == 50
        assert len(t.requests) == 2

    def test_commits_dedupe_by_sha(self):
        page = [{"sha": f"c{i}"} for i in range(50)]
        client, _ = api(ok(page), ok(page))
        assert len(client.pages("repos/a/b/pulls/1/commits")) == 50

    def test_an_endless_server_stops_at_the_cap(self, monkeypatch):
        monkeypatch.setattr(work_gitea_api, "MAX_PAGES", 4)
        counter = iter(range(10_000))

        def page(req):
            n = next(counter)
            return ok(items(n * 50, 50))

        client, t = api(*[page] * 10)
        assert len(client.pages("repos/a/b/x")) == 200
        assert len(t.requests) == 4


class TestIdentityAndVersion:
    def test_viewer_is_asked_once(self):
        client, t = api(ok({"id": 1, "login": "hive"}))
        assert client.viewer_id() == 1
        assert client.viewer_login() == "hive"
        assert client.viewer_id() == 1
        assert [r.url.rsplit("/", 1)[1] for r in t.requests] == ["user"]

    def test_version_is_asked_once(self):
        client, t = api(ok({"version": "17.0.3+gitea-1.22.0"}))
        assert client.version().forgejo
        assert client.version().forgejo
        assert len(t.requests) == 1


@pytest.mark.parametrize(
    ("text", "forgejo", "resolve"),
    [
        ("1.27.0", False, True),
        ("1.26.0", False, True),
        ("1.25.4", False, False),
        ("1.27.0+dev-12-gabc", False, True),
        ("29.0.0+dev-444-gb6f232087a", False, True),
        ("17.0.3+gitea-1.22.0", True, False),
        ("17.0.0-166-9de2751+gitea-1.22.0", True, False),
        ("11.0.1-forgejo", True, False),
        ("", False, False),
        ("garbage", False, False),
    ],
)
def test_parse_version_and_resolve(text, forgejo, resolve):
    v = parse_version(text)
    assert v.text == text
    assert v.forgejo is forgejo
    assert can_resolve(v) is resolve


def test_parse_version_number():
    assert parse_version("1.27.0+dev-12-gabc").number == (1, 27, 0)
    assert parse_version("1.26").number == (1, 26, 0)
    assert parse_version("garbage").number is None


class TestFromConfig:
    def test_no_token_names_the_variable(self):
        with pytest.raises(HiveError, match="HIVE_GITEA_TOKEN"):
            work_gitea_api.from_config("https://g.test", {})

    def test_a_token(self):
        client = work_gitea_api.from_config(
            "https://g.test", {"HIVE_GITEA_TOKEN": TOKEN}
        )
        assert client.base == "https://g.test/api/v1"


def test_gh_error_is_a_forge_api_error():
    exc = work_github.GhError("m", 404)
    assert isinstance(exc, ForgeApiError)
    assert exc.status == 404


def test_shell_steps_never_get_the_gitea_token():
    deny = work_checks.shell_deny(object())
    assert "HIVE_GITEA_TOKEN" in deny
    env = work_checks.shell_env({"HIVE_GITEA_TOKEN": "x", "PATH": "p"}, deny)
    assert "HIVE_GITEA_TOKEN" not in env
    assert "PATH" in env
