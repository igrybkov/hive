"""Which adapters a `hive work` run on a Gitea or Forgejo issue uses
(`gitea:owner/repo#N`; `gitea:#N` and `gitea:N` mean origin's repo when
origin is on the configured server).

    tickets   GiteaTickets (steps workflows only)
    claims    hive's marker comments on the issue (GitHubClaims on GiteaApi)
    forge     GiteaReviewForge: push, WIP drafts, reviews, threads, statuses
    store     the local run folder, runs/gitea-<owner>--<repo>-<N>

Needs `work.gitea.url` and a token in HIVE_GITEA_TOKEN. The `forge` and
`s3` artifact stores and `forge_identity.mode: github_app` are refused:
on Gitea an app-style identity is a bot user's token in HIVE_GITEA_TOKEN.
work_sources calls in here for `gitea:` refs (and imports this module
inside its functions only: this one imports work_sources at the top).
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from urllib.parse import urlsplit

from ..config import get_settings
from ..core import proc
from ..core.errors import HiveError
from . import (
    work_gitea,
    work_gitea_api,
    work_gitea_reviews,
    work_github_claims,
    work_github_states,
    work_local,
    work_sources,
)

_REF = re.compile(r"^gitea:(?:(?P<repo>[\w.-]+/[\w.-]+)#|#?)(?P<number>\d+)$")
_SCP = re.compile(r"^(?:[\w.-]+@)?(?P<host>[\w.-]+):(?P<path>[^/].*)$")
REF_HINT = "use gitea:owner/repo#N, or gitea:#N in a clone of a repo on that server"


def parse(ref: str, origin: str | None) -> tuple[str, int]:
    """(repo, number) of a `gitea:` ref; the repo lowercased."""
    match = _REF.match(ref.strip())
    if not match:
        raise HiveError(f"not a Gitea ticket reference: {ref!r}", hint=REF_HINT)
    repo = match["repo"] or origin
    if not repo:
        raise HiveError(
            f"{ref}: origin is not a repository on the configured Gitea server",
            hint="name the repo: gitea:owner/repo#N",
        )
    return work_sources.canonical(repo), int(match["number"])


def _repo_path(path: str, sub: str) -> str | None:
    path = path.strip("/").removesuffix(".git")
    if sub:
        if not path.startswith(sub + "/"):
            return None
        path = path[len(sub) + 1 :]
    parts = path.split("/")
    return "/".join(parts) if len(parts) == 2 and all(parts) else None


def repo_of_url(remote: str, url: str) -> str | None:
    """owner/repo of a remote URL on the server at `url`; None elsewhere.
    http(s) URLs keep the server's subpath; ssh URLs have none."""
    server = urlsplit(url)
    sub = server.path.strip("/")
    parts = urlsplit(remote)
    if parts.scheme in ("http", "https"):
        if parts.hostname != server.hostname:
            return None
        found = _repo_path(parts.path, sub)
    elif parts.scheme == "ssh":
        if parts.hostname != server.hostname:
            return None
        found = _repo_path(parts.path, "")
    elif (scp := _SCP.match(remote)) and "://" not in remote:
        if scp["host"] != server.hostname:
            return None
        found = _repo_path(scp["path"], "")
    else:
        return None
    return work_sources.canonical(found) if found else None


def origin_repo(main_repo: Path, url: str) -> str | None:
    """origin's repo when origin is on the Gitea server at `url`."""
    result = proc.run(
        ["git", "-C", str(main_repo), "remote", "get-url", "origin"], timeout=10
    )
    return repo_of_url(result.stdout.strip(), url) if result.ok else None


def run_name(repo: str, number: int | str) -> str:
    """A Gitea ticket's run folder name: never meets local:N or gh-…."""
    return f"gitea-{work_sources.repo_key(repo)}-{number}"


def _origin(main_repo: Path) -> str | None:
    cfg = get_settings().work.checked()
    return origin_repo(main_repo, cfg.gitea.url) if cfg.gitea else None


def run_dir_of(ref: str, main_repo: Path) -> Path:
    """The run folder, with no Gitea call."""
    repo, number = parse(ref, _origin(main_repo))
    cfg = get_settings().work.checked()
    root = work_local.work_root(main_repo, cfg.artifacts.local_dir)
    return root / "runs" / run_name(repo, number)


def scope(ref: str, main_repo: Path) -> str:
    """An issue from a repo other than origin names that repo in its branch."""
    origin = _origin(main_repo)
    try:
        repo, _ = parse(ref, origin)
    except HiveError:
        return ""
    return work_sources.repo_scope(repo) if origin and repo != origin else ""


def _checked_config():
    cfg = get_settings().work.checked()
    if cfg.gitea is None:
        raise HiveError(
            "gitea: tickets need work.gitea.url",
            hint="set work.gitea.url in .hive.yml (https://your-gitea-host)",
        )
    if cfg.forge_identity.mode == "github_app":
        raise HiveError(
            "work.forge_identity mode github_app does not apply to Gitea tickets",
            hint="on Gitea the app-style identity is a bot user's token: put it "
            f"in {work_gitea_api.TOKEN_ENV} and use mode: token",
        )
    if cfg.artifacts.backend != "local":
        raise HiveError(
            f"Gitea tickets take the local artifact store only, not "
            f"{cfg.artifacts.backend!r}",
            hint="set work.artifacts.backend: local",
        )
    return cfg


def sources(ref: str, main_repo: Path) -> work_sources.Sources:
    cfg = _checked_config()
    url = cfg.gitea.url
    api = work_gitea_api.from_config(url, os.environ)
    origin = origin_repo(main_repo, url)
    repo, number = parse(ref, origin)
    tickets = work_gitea.GiteaTickets(api, repo)
    access = work_github_states.Access(api, repo, work_gitea.GITEA_WRITE)
    forge = work_gitea_reviews.GiteaReviewForge(api, origin or repo, access)
    root = work_local.work_root(main_repo, cfg.artifacts.local_dir)
    run_dir = root / "runs" / run_name(repo, number)
    return work_sources.Sources(
        ticket=tickets.get(str(number)),
        tickets=tickets,
        # Claims have their own client: renewing a claim is never guarded.
        claims=work_github_claims.GitHubClaims(
            work_gitea_api.from_config(url, os.environ), repo, number
        ),  # type: ignore[arg-type]
        forge=forge,
        store=lambda wt, branch: (work_local.LocalStore(run_dir), run_dir),
        guard=lambda fn: setattr(api, "guard", fn),
        shared=False,
    )
