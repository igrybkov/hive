"""Resolve `/name` slash-command prompts to skills, per agent.

`/name` is the one form workflow files use; the runner translates it per
agent. Here we only answer "can this agent see a skill called name?", from
the folders each agent loads skills from (verified 2026-12-10).
Claude's personal folders follow $CLAUDE_CONFIG_DIR when it is set.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from pathlib import Path

from ..core.errors import HiveError

SLASH = re.compile(r"^\s*/(?P<name>[A-Za-z0-9][\w.-]*(?::[\w.-]+)?)(?=\s|$)")

CLAUDE_CONFIG_ENV = "CLAUDE_CONFIG_DIR"

# Folders relative to the repo root, then to $HOME (claude: claude_config_dir).
_REPO_DIRS: dict[str, tuple[str, ...]] = {
    "claude": (".claude/skills", ".claude/commands"),
    "copilot": (".claude/skills", ".agents/skills", ".github/skills"),
    "codex": (".agents/skills", ".codex/skills"),
}
_HOME_DIRS: dict[str, tuple[str, ...]] = {
    "copilot": (".agents/skills", ".copilot/skills"),
    "codex": (".agents/skills",),
}


def expand_dir(var: str, value: str) -> Path:
    """`value` of the variable `var` with `~` expanded. HiveError when it
    names a user this machine does not have."""
    try:
        return Path(value).expanduser()
    except RuntimeError as exc:
        raise HiveError(f"cannot expand {var}={value}: {exc}") from exc


def claude_config_dir(
    environ: Mapping[str, str] | None = None, home: Path | None = None
) -> Path:
    """Claude Code's config dir: $CLAUDE_CONFIG_DIR (`~` expanded) when set
    and not blank, else <home>/.claude."""
    env = os.environ if environ is None else environ
    value = env.get(CLAUDE_CONFIG_ENV, "")
    if value.strip():  # only the blank check strips: a path may end in a space
        return expand_dir(CLAUDE_CONFIG_ENV, value)
    return (home or Path.home()) / ".claude"


def slash_name(prompt: str) -> str | None:
    """The skill a prompt starts with (`/plan-ticket args` -> plan-ticket)."""
    match = SLASH.match(prompt)
    return match["name"] if match else None


def _has(folder: Path, name: str) -> bool:
    return (folder / name / "SKILL.md").is_file() or (folder / f"{name}.md").is_file()


def search_dirs(
    agent: str,
    *,
    workflow_dir: Path | None,
    repo_root: Path | None,
    home: Path,
    environ: Mapping[str, str] | None = None,
) -> list[Path]:
    dirs = [workflow_dir / "skills"] if workflow_dir else []
    if repo_root:
        dirs += [repo_root / d for d in _REPO_DIRS.get(agent, ())]
    if agent == "claude":
        cfg = claude_config_dir(environ, home)
        if repo_root:  # steps run there: a relative value starts from it
            cfg = repo_root / cfg
        return [*dirs, cfg / "skills", cfg / "commands"]
    dirs += [home / d for d in _HOME_DIRS.get(agent, ())]
    return dirs


def resolves(
    name: str,
    agent: str,
    *,
    workflow_dir: Path | None,
    repo_root: Path | None,
    home: Path | None = None,
    environ: Mapping[str, str] | None = None,
) -> bool:
    """True when `agent` can see skill `name`. A `plugin:skill` name (Claude
    plugins) cannot be checked without running Claude, so it passes."""
    if ":" in name:
        return True
    home = home or Path.home()
    dirs = search_dirs(
        agent,
        workflow_dir=workflow_dir,
        repo_root=repo_root,
        home=home,
        environ=environ,
    )
    return any(_has(d, name) for d in dirs)


def known_names(
    agent: str,
    *,
    workflow_dir: Path | None,
    repo_root: Path | None,
    home: Path,
    environ: Mapping[str, str] | None = None,
) -> list[str]:
    """Skill names an agent can see, for "did you mean" hints."""
    names: set[str] = set()
    for d in search_dirs(
        agent,
        workflow_dir=workflow_dir,
        repo_root=repo_root,
        home=home,
        environ=environ,
    ):
        if d.is_dir():
            names.update(p.parent.name for p in d.glob("*/SKILL.md"))
            names.update(p.stem for p in d.glob("*.md"))
    return sorted(names)


def skill_body(name: str, dirs: list[Path]) -> str | None:
    """The SKILL.md text without its frontmatter (Copilot's -p can't expand
    `/name`, so the runner sends the body as the prompt)."""
    for folder in dirs:
        path = folder / name / "SKILL.md"
        if path.is_file():
            text = path.read_text(encoding="utf-8")
            if text.startswith("---\n") and "\n---\n" in text[4:]:
                text = text[4:].partition("\n---\n")[2]
            return text.strip()
    return None


def translate_slash(prompt: str, agent: str, skill_dirs: list[Path]) -> str:
    """`/name args` in the form each agent understands."""
    name = slash_name(prompt)
    if not name:
        return prompt
    rest = prompt.strip()[len(name) + 1 :]
    if agent == "codex":
        return f"${name}{rest}"
    if agent == "copilot":
        body = skill_body(name, skill_dirs)
        return f"{body}\n{rest.strip()}" if body else prompt
    return prompt
