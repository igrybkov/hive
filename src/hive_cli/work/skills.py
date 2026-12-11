"""Resolve `/name` slash-command prompts to skills, per agent.

`/name` is the one form workflow files use; the runner translates it per
agent. Here we only answer "can this agent see a skill called name?", from
the folders each agent loads skills from (verified 2026-12-10).
"""

from __future__ import annotations

import re
from pathlib import Path

SLASH = re.compile(r"^\s*/(?P<name>[A-Za-z0-9][\w.-]*(?::[\w.-]+)?)(?=\s|$)")

# Folders relative to the repo root, then to $HOME.
_REPO_DIRS: dict[str, tuple[str, ...]] = {
    "claude": (".claude/skills", ".claude/commands"),
    "copilot": (".claude/skills", ".agents/skills", ".github/skills"),
    "codex": (".agents/skills", ".codex/skills"),
}
_HOME_DIRS: dict[str, tuple[str, ...]] = {
    "claude": (".claude/skills", ".claude/commands"),
    "copilot": (".agents/skills", ".copilot/skills"),
    "codex": (".agents/skills",),
}


def slash_name(prompt: str) -> str | None:
    """The skill a prompt starts with (`/plan-ticket args` -> plan-ticket)."""
    match = SLASH.match(prompt)
    return match["name"] if match else None


def _has(folder: Path, name: str) -> bool:
    return (folder / name / "SKILL.md").is_file() or (folder / f"{name}.md").is_file()


def search_dirs(
    agent: str, *, workflow_dir: Path | None, repo_root: Path | None, home: Path
) -> list[Path]:
    dirs = [workflow_dir / "skills"] if workflow_dir else []
    if repo_root:
        dirs += [repo_root / d for d in _REPO_DIRS.get(agent, ())]
    dirs += [home / d for d in _HOME_DIRS.get(agent, ())]
    return dirs


def resolves(
    name: str,
    agent: str,
    *,
    workflow_dir: Path | None,
    repo_root: Path | None,
    home: Path | None = None,
) -> bool:
    """True when `agent` can see skill `name`. A `plugin:skill` name (Claude
    plugins) cannot be checked without running Claude, so it passes."""
    if ":" in name:
        return True
    home = home or Path.home()
    dirs = search_dirs(agent, workflow_dir=workflow_dir, repo_root=repo_root, home=home)
    return any(_has(d, name) for d in dirs)


def known_names(
    agent: str, *, workflow_dir: Path | None, repo_root: Path | None, home: Path
) -> list[str]:
    """Skill names an agent can see, for "did you mean" hints."""
    names: set[str] = set()
    for d in search_dirs(
        agent, workflow_dir=workflow_dir, repo_root=repo_root, home=home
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
