"""Startup checks for `hive work`: fail fast before any step runs."""

from __future__ import annotations

import shutil
from collections.abc import Mapping

from ..agents import run_codex, run_copilot
from ..core import proc
from ..core.errors import HiveError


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
    if "claude" in agents and parent_env.get("ANTHROPIC_API_KEY"):
        warnings.append(
            "ANTHROPIC_API_KEY is set. hive does not pass it to Claude, so the "
            "run uses your subscription."
        )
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
