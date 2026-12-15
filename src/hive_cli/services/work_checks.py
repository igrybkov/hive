"""Startup checks for `hive work`: fail fast before any step runs."""

from __future__ import annotations

import fnmatch
import shutil
from collections.abc import Mapping

from ..agents import run_codex, run_copilot, runner
from ..config import get_settings
from ..core import proc
from ..core.errors import HiveError
from . import work_gitea_api

# work.agent_auth: what to do when a granted name is not set.
_AUTH_HINTS = {
    "claude": "run `claude setup-token`, or set work.agent_auth.claude to login",
    "codex": "set CODEX_API_KEY, or set work.agent_auth.codex to login",
}


def _mode(agent: str) -> str:
    auth = get_settings().work.checked().agent_auth
    return getattr(auth, agent, "login")


def auth_grants(agent: str) -> tuple[str, ...]:
    """The login names `agent` may get on this host (work.agent_auth)."""
    return runner.auth_grants(agent, _mode(agent))


def shell_deny(store) -> tuple[str, ...]:
    """Env names shell steps never get: the store's runner-only prefixes
    (s3: AWS_), every agent login work.agent_auth lets through, and
    work.shell_env_deny. The Gitea token never goes to a shell step."""
    prefixes = tuple(f"{p}*" for p in getattr(store, "runner_only_env", ()))
    logins = tuple(name for agent in runner.AUTH_ENV for name in auth_grants(agent))
    cfg = get_settings().work.checked()
    return (*prefixes, *logins, work_gitea_api.TOKEN_ENV, *cfg.shell_env_deny)


def shell_env(parent: Mapping[str, str], deny: tuple[str, ...]) -> dict[str, str]:
    """A shell step's copy of `parent`, without the names `deny` matches."""
    return {
        k: v
        for k, v in parent.items()
        if not any(fnmatch.fnmatchcase(k, p) for p in deny)
    }


def _auth_problems(agents: set[str], parent_env: Mapping[str, str]) -> list[str]:
    """Each granted login name must be set. Returns warnings; raises HiveError."""
    for agent in sorted(agents):
        for name in auth_grants(agent):
            if not parent_env.get(name):
                raise HiveError(
                    f"work.agent_auth.{agent} is {_mode(agent)}, but {name} is "
                    "not set in the environment of the shell that runs hive",
                    hint=_AUTH_HINTS.get(agent, f"set {name}"),
                )
    if (
        "claude" in agents
        and parent_env.get("ANTHROPIC_API_KEY")
        and _mode("claude") != "api_key"
    ):
        return [
            "ANTHROPIC_API_KEY is set. hive does not pass it to Claude, so the "
            "run uses your subscription."
        ]
    return []


def startup_checks(
    agents: set[str], parent_env: Mapping[str, str], which=shutil.which
) -> list[str]:
    """Fail fast before any step runs. Returns warnings; raises HiveError."""
    warnings = []
    for agent in sorted(agents):
        if not which(agent):
            raise HiveError(
                f"{agent} is not on PATH, and this workflow uses it",
                hint=f"install {agent}, or pick a workflow without it",
            )
    warnings += _auth_problems(agents, parent_env)
    if "copilot" in agents:
        problem = run_copilot.token_problem(parent_env)
        if problem:
            raise HiveError(
                problem,
                hint="unset it to use `copilot login`, or make a fine-grained "
                'PAT with only the "Copilot Requests" permission',
            )
    if "codex" in agents:
        warnings += _codex_version()
    return warnings


def _codex_version() -> list[str]:
    result = proc.run(["codex", "--version"], timeout=15)
    version = run_codex.parse_version(result.stdout)
    shown = ".".join(map(str, version)) if version else "unknown"
    if version and version < run_codex.SUPPORTED_MIN:
        raise HiveError(
            f"codex {shown} is too old for hive work",
            hint="need 0.169.0 or newer: exec must skip untrusted .codex/ config",
        )
    if version != run_codex.TESTED:
        return [f"codex {shown} is not the tested version (0.175.0); continuing"]
    return []
