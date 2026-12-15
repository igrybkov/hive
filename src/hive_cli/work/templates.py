"""Jinja for workflows: sandboxed, strict, shell-quoting, checked at load time.

Every templated field (prompts, shell lines, env values, context paths, PR
title/body, the preamble) goes through here. `check()` runs before anything
executes: syntax, unknown variables and attributes, and includes that do not
resolve all fail at load time, with a "did you mean" hint.
"""

from __future__ import annotations

import difflib
import shlex
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from jinja2 import (
    FileSystemLoader,
    StrictUndefined,
    TemplateNotFound,
    TemplateSyntaxError,
    meta,
    nodes,
)
from jinja2.exceptions import SecurityError, UndefinedError
from jinja2.sandbox import SandboxedEnvironment

from ..core import paths

# Variable -> its fixed attributes (None: a mapping or list keyed by data).
VARIABLES: dict[str, tuple[str, ...] | None] = {
    "ticket": ("id", "ref", "title", "body", "url", "labels", "slug", "source"),
    "repo": ("root", "default_branch", "worktree"),
    "pr": ("url", "number", "head_sha"),
    "workflow": ("name", "path"),
    "step": ("name", "agent", "model", "effort", "mode", "resumed"),
    "loop": ("round", "max"),
    "artifacts": None,
    "findings": None,
    "feedback": None,
    "threads": None,  # `hive work fix`: the PR's review threads
    "state": ("name", "visit", "moves", "comments"),
}


def global_partials_dir() -> Path:
    return paths.xdg_config_home() / "hive" / "workflows" / "_partials"


class Unquoted(str):
    """Marks a value the shell finalizer must leave as is (`| unquoted`)."""


def _shell_finalize(value: Any) -> str:
    if isinstance(value, Unquoted):
        return str(value)
    return shlex.quote("" if value is None else str(value))


def make_env(search_paths: Sequence[Path], *, shell: bool) -> SandboxedEnvironment:
    """The environment for one workflow. `shell=True` quotes every `{{ }}`."""
    env = SandboxedEnvironment(
        undefined=StrictUndefined,
        loader=FileSystemLoader([str(p) for p in search_paths]),
        autoescape=False,
        keep_trailing_newline=True,
        finalize=_shell_finalize if shell else None,
    )
    env.filters["unquoted"] = Unquoted
    return env


def search_paths(workflow_dir: Path | None) -> list[Path]:
    """`{% include %}` looks in the workflow folder, then the global partials."""
    found = [workflow_dir] if workflow_dir else []
    return [*found, global_partials_dir()]


@dataclass(frozen=True)
class TemplateProblem:
    """One template issue. `line` is 1-based within the template text."""

    message: str
    line: int | None = None
    allowed: tuple[str, ...] = ()
    hint: str | None = None


def did_you_mean(word: str, choices: Sequence[str]) -> str | None:
    close = difflib.get_close_matches(word, list(choices), n=1, cutoff=0.5)
    return f'did you mean "{close[0]}"?' if close else None


def _attribute_problems(ast: nodes.Template) -> list[TemplateProblem]:
    # Inside `{% for %}`, `loop` is Jinja's own loop object, not ours.
    in_for = {id(n) for f in ast.find_all(nodes.For) for n in f.find_all(nodes.Getattr)}
    problems = []
    for node in ast.find_all(nodes.Getattr):
        target = node.node
        if not isinstance(target, nodes.Name):
            continue
        if target.name == "loop" and id(node) in in_for:
            continue
        fields = VARIABLES.get(target.name)
        if fields is None or node.attr in fields:
            continue
        problems.append(
            TemplateProblem(
                f'"{target.name}" has no attribute "{node.attr}"',
                line=node.lineno,
                allowed=fields,
                hint=did_you_mean(node.attr, fields),
            )
        )
    return problems


def _include_problems(
    env: SandboxedEnvironment, ast: nodes.Template
) -> list[TemplateProblem]:
    problems = []
    for node in ast.find_all(nodes.Include):
        if not isinstance(node.template, nodes.Const):
            continue  # a computed name can only be checked when rendering
        name = node.template.value
        try:
            env.loader.get_source(env, name)
        except TemplateNotFound:
            problems.append(
                TemplateProblem(
                    f'include "{name}" not found in the workflow folder or '
                    "$XDG_CONFIG_HOME/hive/workflows/_partials",
                    line=node.lineno,
                )
            )
    return problems


def check(source: str, *, shell: bool, search: Sequence[Path]) -> list[TemplateProblem]:
    """All problems in one template, without rendering it."""
    env = make_env(search, shell=shell)
    try:
        ast = env.parse(source)
    except TemplateSyntaxError as exc:
        return [TemplateProblem(f"template syntax: {exc.message}", line=exc.lineno)]
    problems = []
    names = sorted(VARIABLES)
    for var in sorted(meta.find_undeclared_variables(ast)):
        if var in VARIABLES:
            continue
        line = next((n.lineno for n in ast.find_all(nodes.Name) if n.name == var), None)
        problems.append(
            TemplateProblem(
                f'unknown template variable "{var}"',
                line=line,
                allowed=tuple(names),
                hint=did_you_mean(var, names),
            )
        )
    problems += _attribute_problems(ast)
    problems += _include_problems(env, ast)
    return problems


class RenderError(Exception):
    pass


def render(
    source: str, context: dict[str, Any], *, shell: bool, search: Sequence[Path]
) -> str:
    """Render one template. Raises RenderError with Jinja's message."""
    env = make_env(search, shell=shell)
    try:
        return env.from_string(source).render(**context)
    except (UndefinedError, SecurityError, TemplateSyntaxError) as exc:
        raise RenderError(str(exc)) from exc
    except TemplateNotFound as exc:
        raise RenderError(f"include not found: {exc.name}") from exc
