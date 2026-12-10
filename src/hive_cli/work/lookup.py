"""Find workflows by name. The first match wins, whole; workflows never merge.

    <repo>/.hive/workflows/<name>.local.yml | <name>.local/   git-ignored, per machine
    <repo>/.hive/workflows/<name>.yml | <name>/               the repo
    $XDG_CONFIG_HOME/hive/workflows/<name>.yml | <name>/      the user
    <package>/work/workflows/<name>.yml                       shipped fallback

A folder holds `workflow.yml` plus optional prompts/, skills/, partials/ and
preamble.md.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from ..core import paths

DEFAULT_NAME = "default"
FOLDER_FILE = "workflow.yml"
BUILTIN_DIR = Path(__file__).parent / "workflows"
LEVELS = ("local", "repo", "user", "builtin")


@dataclass(frozen=True)
class WorkflowSource:
    name: str
    level: str  # one of LEVELS
    path: Path  # the .yml file or the folder

    @property
    def is_folder(self) -> bool:
        return self.path.is_dir()

    @property
    def file(self) -> Path:
        return self.path / FOLDER_FILE if self.is_folder else self.path

    @property
    def folder(self) -> Path:
        """Where prompt_file, partials and skills resolve from."""
        return self.path if self.is_folder else self.path.parent


def user_dir() -> Path:
    return paths.xdg_config_home() / "hive" / "workflows"


def repo_dir(repo_root: Path) -> Path:
    return repo_root / ".hive" / "workflows"


def _roots(repo_root: Path | None) -> list[tuple[str, Path, str]]:
    """(level, folder, suffix) in precedence order."""
    roots = []
    if repo_root:
        roots += [
            ("local", repo_dir(repo_root), ".local"),
            ("repo", repo_dir(repo_root), ""),
        ]
    roots += [("user", user_dir(), ""), ("builtin", BUILTIN_DIR, "")]
    return roots


def candidates(name: str, repo_root: Path | None) -> Iterator[WorkflowSource]:
    """Every source for `name`, highest precedence first."""
    for level, root, suffix in _roots(repo_root):
        file = root / f"{name}{suffix}.yml"
        folder = root / f"{name}{suffix}"
        if file.is_file():
            yield WorkflowSource(name, level, file)
        if level != "builtin" and (folder / FOLDER_FILE).is_file():
            yield WorkflowSource(name, level, folder)


def find(name: str, repo_root: Path | None) -> WorkflowSource | None:
    return next(candidates(name, repo_root), None)


def _entry_stem(entry: Path) -> str | None:
    """The workflow name an entry provides (`x.yml` or `x/workflow.yml`)."""
    if entry.is_file():
        stem = entry.name.removesuffix(".yml") if entry.suffix == ".yml" else None
    else:
        stem = entry.name if (entry / FOLDER_FILE).is_file() else None
    if stem is None or stem.startswith("_"):
        return None  # not a workflow, or _partials and other shared folders
    return stem


def _names_in(root: Path, suffix: str) -> set[str]:
    if not root.is_dir():
        return set()
    stems = {s for s in map(_entry_stem, root.iterdir()) if s}
    if suffix:
        return {s.removesuffix(suffix) for s in stems if s.endswith(suffix)}
    return {s for s in stems if not s.endswith(".local")}


def list_all(repo_root: Path | None) -> dict[str, list[WorkflowSource]]:
    """name -> all its sources, winner first."""
    names: set[str] = set()
    for _level, root, suffix in _roots(repo_root):
        names |= _names_in(root, suffix)
    return {name: list(candidates(name, repo_root)) for name in sorted(names)}


@dataclass(frozen=True)
class Choice:
    name: str
    reason: str


def choose(
    explicit: str | None,
    labels: Sequence[str],
    by_label: Mapping[str, str],
) -> Choice:
    """--workflow wins; else the first `work.workflow_by_label` entry (in
    config order) whose label the ticket has; else `default`."""
    if explicit:
        return Choice(explicit, "--workflow")
    for label, name in by_label.items():
        if label in labels:
            return Choice(name, f'label "{label}" (work.workflow_by_label)')
    return Choice(DEFAULT_NAME, "no label matched work.workflow_by_label")
